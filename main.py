"""AstrBot 静默时段插件（astrbot_plugin_quiet_hours）。

在每天的固定时间段内暂停非管理员的 Bot 回复（用于规避 API 价格峰值），
管理员不受限制；非管理员尝试触发时会收到一条可在配置里修改的提醒，
并告知下一次开放使用的时间。

拦截分三层，确保“不回复、不烧 token”：
1. 消息入口：静默期内非管理员的唤醒消息直接拦下（可选严格模式拦下所有消息）；
2. LLM 请求入口：其他触发路径（戳一戳、正则触发、插件主动 request_llm）在
   on_llm_request 处拦截，不会真正发出模型请求；
3. 发送前：兜底清空其他插件生成的回复内容（针对不经过 LLM 的直接回复插件）。

作者：AcceleratorYue
版本：1.5.2
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time as time_module
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Plain
from astrbot.api.star import Context, Star

try:
    from .service_compat import provide_services
    from .service_protocol import QuietStatusService
except ImportError:  # pragma: no cover
    from service_compat import provide_services  # type: ignore[no-redef]
    from service_protocol import QuietStatusService  # type: ignore[no-redef]
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter

try:
    from astrbot.core.pipeline.context_utils import call_handler as _call_handler
except Exception:  # pragma: no cover - 兼容旧版本
    _call_handler = None  # type: ignore[assignment]

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover - 兼容旧版本
    get_astrbot_plugin_data_path = None  # type: ignore[assignment]

try:  # Python 3.9+；Windows 上需要 tzdata（AstrBot 环境通常已自带）
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

    class ZoneInfoNotFoundError(Exception):  # type: ignore[no-redef]
        pass


PLUGIN_VERSION = "1.5.2"
LOG_PREFIX = "[静默时段]"

STATUS_COMMANDS = ("静默状态", "免打扰状态", "静默查询")
TEST_COMMANDS = ("静默测试",)
ADMIN_COMMANDS = ("豁免", "解除豁免", "静默", "解除静默")
ALL_OWN_COMMANDS = set(STATUS_COMMANDS) | set(TEST_COMMANDS) | set(ADMIN_COMMANDS)

WEEKDAY_LABELS = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}

DEFAULT_NOTICE = (
    "⏰ 现在是 Bot 的休息时间，暂时不能回复消息。\n"
    "下次开放时间：{next_open}\n"
    "到时候再来找我吧～"
)

DEFAULT_TEMP_NOTICE = "本群当前处于单独静默，剩余 {remaining}。"

DEFAULT_FEEDBACK = {
    "feedback_exempt_on": "已为本群开启临时静默豁免。",
    "feedback_exempt_off": "已解除本群的临时静默豁免。",
    "feedback_exempt_none": "本群当前没有临时静默豁免。",
    "feedback_exempt_blocked": "本群当前处于单独静默，无法使用豁免。",
    "feedback_silence_on": "已为本群设置单独静默，持续 {duration}，至 {until}。",
    "feedback_silence_off": "已解除本群的单独静默。",
    "feedback_silence_none": "本群当前没有单独静默。",
    "feedback_silence_invalid": "静默时长格式无效。请使用 1d 12h 30m 格式，例如 3d 12h、2h 30m、30m。",
    "feedback_silence_usage": "用法：/静默 <时长>，例如 /静默 2h 30m。",
    "feedback_admin_only": "该指令仅限管理员使用。",
    "feedback_group_only": "该指令仅限群聊使用。",
}

DEFAULT_OPTIONS: dict[str, Any] = {
    "enabled": True,
    # 多方案配置（template_list）
    "schemes": [],
    "holiday_enabled": True,
    "holiday_auto_update": True,
    "holiday_update_url": "",
    "timezone": "",
    "scope": "all",
    # 拦截模式：
    #   full         = 完全关闭：静默期其他插件一律不执行（内置高优先级历史持久化除外）
    #   keep_context = 保留上下文/缓存：只允许 context_plugins 白名单里的插件处理消息，
    #                  其余插件一律拦停；所有回复仍然阻止
    "block_mode": "full",
    "context_plugins": [],
    "notice_enabled": True,
    "notice_message": DEFAULT_NOTICE,
    "temp_silence_notice": DEFAULT_TEMP_NOTICE,
    "notice_cooldown_seconds": 300,
    "notice_group_cooldown_seconds": 600,
    "bypass_admins": True,
    "extra_admin_ids": [],
    "natural_silence_enabled": True,
    "natural_silence_keywords": ["安静", "闭嘴"],
    **DEFAULT_FEEDBACK,
}

HOLIDAY_DATA_FILE = "holidays_cn.json"
HOLIDAY_CACHE_FILE = "holidays_cache.json"
STATE_FILE = "quiet_hours_state.json"
MAX_TEMP_SILENCE = timedelta(days=7)
DEFAULT_HOLIDAY_URL = (
    "https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json"
)

# 窗口字符串支持的分隔符（允许把多个时段写在一个配置项里）
_WINDOW_SPLIT_RE = re.compile(r"[,;，；、\n]+")
_WINDOW_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2})\s*[-~—–至]\s*(\d{1,2}):(\d{2})\s*$"
)
_STRICT_DURATION_RE = re.compile(
    r"^\d+[dhm](?: \d+[dhm]){0,2}$",
    re.IGNORECASE,
)
_NATURAL_DURATION_RE = re.compile(
    r"(?P<num>\d+(?:\.\d+)?|[零一二两三四五六七八九十百]+|半)\s*"
    r"(?P<unit>天|日|d(?:ays?)?|小时|时|h(?:rs?|ours?)?|分钟|分|m(?:in(?:ute)?s?)?|秒钟?|s(?:ec(?:ond)?s?)?)",
    re.IGNORECASE,
)

_CN_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


def _parse_natural_number(token: str) -> float | None:
    text = token.strip()
    if not text:
        return None
    if text == "半":
        return 0.5
    try:
        return float(text)
    except ValueError:
        pass
    if any(ch not in _CN_DIGITS and ch not in {"十", "百"} for ch in text):
        return None
    total = 0
    current = 0
    for ch in text:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
        elif ch == "百":
            total += (current or 1) * 100
            current = 0
    return float(total + current)


def _duration_from_seconds(seconds: float) -> timedelta | None:
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    duration = timedelta(seconds=seconds)
    if duration > MAX_TEMP_SILENCE:
        return None
    return duration


def parse_duration(raw: Any) -> timedelta | None:
    """解析 /静默 的固定时长格式 *_d_h_m*。

    单位按天、小时、分钟顺序排列，单位之间必须用一个空格分隔，例如：
    1d 12h 30m、3d 12h、2h 30m、1d、30m。
    其他格式（3d12h、2h30m、90、1:30、30分钟、1.5h）一律拒绝。
    """

    text = str(raw or "").strip()
    if not _STRICT_DURATION_RE.fullmatch(text):
        return None
    parts = text.split(" ")
    totals = {"d": 0, "h": 0, "m": 0}
    last_order = -1
    for part in parts:
        unit = part[-1].lower()
        order = "dhm".index(unit)
        if order <= last_order:
            return None
        last_order = order
        totals[unit] += int(part[:-1])
    if totals["d"] == 0 and totals["h"] == 0 and totals["m"] == 0:
        return None
    return _duration_from_seconds(
        totals["d"] * 86400 + totals["h"] * 3600 + totals["m"] * 60
    )


def parse_natural_duration(text: Any) -> timedelta | None:
    """从自然语言里提取时长，支持中文数字和单位。

    示例：五分钟、一天、半小时、1小时30分钟、3d12h。
    """

    content = str(text or "").strip()
    if not content:
        return None
    total_seconds = 0.0
    found = False
    for match in _NATURAL_DURATION_RE.finditer(content):
        number = _parse_natural_number(match.group("num"))
        if number is None:
            continue
        unit = match.group("unit").lower()
        if unit in {"天", "日"} or unit.startswith("d"):
            multiplier = 86400
        elif unit in {"小时", "时"} or unit.startswith("h"):
            multiplier = 3600
        elif unit in {"分钟", "分"} or unit.startswith("m"):
            multiplier = 60
        else:
            multiplier = 1
        total_seconds += number * multiplier
        found = True
    if not found:
        return None
    return _duration_from_seconds(total_seconds)


def format_hhmm(seconds: float) -> str:
    """把剩余秒数格式化为 hh:mm（向上取整到分钟，避免结束前显示 00:00）。"""

    total_minutes = max(0, math.ceil(max(0.0, seconds) / 60.0))
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours:02d}:{minutes:02d}"


# ---------------------------------------------------------------------------
# 时间段解析与计算
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QuietWindow:
    """一个每日重复的静默时段。start == end 表示全天。"""

    start: time
    end: time
    raw: str = ""

    @property
    def full_day(self) -> bool:
        return self.start == self.end

    def label(self) -> str:
        if self.full_day:
            return "全天"
        return f"{self.start:%H:%M}-{self.end:%H:%M}"

    def contains(self, moment: datetime) -> bool:
        start_dt, end_dt = self.to_interval(moment)
        return start_dt <= moment < end_dt

    def to_interval(self, anchor: datetime) -> tuple[datetime, datetime]:
        """以 anchor 所在日期为“开始日”，返回这个窗口的绝对起止时间。"""

        start_dt = datetime.combine(anchor.date(), self.start, anchor.tzinfo)
        if self.full_day:
            return start_dt, start_dt + timedelta(days=1)
        end_dt = datetime.combine(anchor.date(), self.end, anchor.tzinfo)
        if self.end <= self.start:
            end_dt += timedelta(days=1)
        return start_dt, end_dt


def parse_time_token(token: str) -> time | None:
    """解析 HH:MM。支持 24:00（等价于次日 00:00）。"""

    match = re.fullmatch(r"(\d{1,2}):(\d{2})", token.strip())
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour == 24 and minute == 0:
        return time(0, 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return time(hour, minute)


def parse_windows(raw: Any) -> list[QuietWindow]:
    """把配置里的时段列表解析成 QuietWindow 列表（非法项忽略）。"""

    items: list[str] = []
    if isinstance(raw, str):
        items = _WINDOW_SPLIT_RE.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        for element in raw:
            if isinstance(element, str):
                items.extend(_WINDOW_SPLIT_RE.split(element))
    windows: list[QuietWindow] = []
    seen: set[tuple[time, time]] = set()
    for item in items:
        text = item.strip()
        if not text:
            continue
        match = _WINDOW_RE.match(text)
        if not match:
            logger.warning(f"{LOG_PREFIX} 忽略无法解析的时段：{text!r}（应为 HH:MM-HH:MM）")
            continue
        start = parse_time_token(f"{match.group(1)}:{match.group(2)}")
        end = parse_time_token(f"{match.group(3)}:{match.group(4)}")
        if start is None or end is None:
            logger.warning(f"{LOG_PREFIX} 忽略非法时段：{text!r}")
            continue
        key = (start, end)
        if key in seen:
            continue
        seen.add(key)
        windows.append(QuietWindow(start=start, end=end, raw=text))
    return windows


def parse_weekdays(raw: Any) -> set[int]:
    """把 "1,2,3,4,5" 或列表解析成 ISO 星期集合；非法/空返回全集。"""

    values: list[str] = []
    if isinstance(raw, str):
        values = re.split(r"[,;，；、\s]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        values = [str(v) for v in raw]
    days: set[int] = set()
    for value in values:
        value = value.strip()
        if not value:
            continue
        try:
            day = int(value)
        except ValueError:
            continue
        if 1 <= day <= 7:
            days.add(day)
    if not days:
        return {1, 2, 3, 4, 5, 6, 7}
    return days


def build_intervals(
    now: datetime,
    windows: list[QuietWindow],
    active_days: set[int],
    *,
    days_back: int = 1,
    days_ahead: int = 8,
) -> list[tuple[datetime, datetime]]:
    """生成 now 附近若干天内所有静默区间，并合并重叠/相邻区间。"""

    if not windows:
        return []
    intervals: list[tuple[datetime, datetime]] = []
    today = now.date()
    for offset in range(-days_back, days_ahead):
        day = today + timedelta(days=offset)
        if day.isoweekday() not in active_days:
            continue
        anchor = now.replace(
            year=day.year, month=day.month, day=day.day, hour=0, minute=0, second=0, microsecond=0
        )
        for window in windows:
            intervals.append(window.to_interval(anchor))
    intervals.sort(key=lambda item: item[0])
    merged: list[tuple[datetime, datetime]] = []
    for start_dt, end_dt in intervals:
        if merged and start_dt <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end_dt))
        else:
            merged.append((start_dt, end_dt))
    return merged


@dataclass
class QuietState:
    """某一时刻的静默状态。"""

    active: bool = False
    interval: tuple[datetime, datetime] | None = None
    next_open: datetime | None = None
    next_quiet: tuple[datetime, datetime] | None = None


def query_quiet_state(
    now: datetime, windows: list[QuietWindow], active_days: set[int]
) -> QuietState:
    """计算当前是否静默、下次开放时间、下一次静默开始时间。"""

    intervals = build_intervals(now, windows, active_days)
    current = next(((s, e) for s, e in intervals if s <= now < e), None)
    future = [(s, e) for s, e in intervals if s > now]
    return QuietState(
        active=current is not None,
        interval=current,
        next_open=current[1] if current else None,
        next_quiet=future[0] if future else None,
    )


def format_day_label(target: date, today: date) -> str:
    """今天 / 明天 / 后天 / 几月几日。"""

    delta = (target - today).days
    if delta == 0:
        return "今天"
    if delta == 1:
        return "明天"
    if delta == 2:
        return "后天"
    return f"{target.month}月{target.day}日"


def format_moment(moment: datetime, now: datetime) -> str:
    return f"{format_day_label(moment.date(), now.date())} {moment:%H:%M}"


def format_weekdays(days: set[int]) -> str:
    if days >= {1, 2, 3, 4, 5, 6, 7}:
        return "每天"
    return "、".join(WEEKDAY_LABELS[d] for d in sorted(days))


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, _ = divmod(remainder, 60)
    if hours and minutes:
        return f"{hours} 小时 {minutes} 分钟"
    if hours:
        return f"{hours} 小时"
    if minutes:
        return f"{minutes} 分钟"
    return "不到 1 分钟"


# ---------------------------------------------------------------------------
# 多静默方案与法定节假日
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QuietScheme:
    """一个静默方案：静默时间段 + 每周重复 + 法定节假日行为 + 会话过滤名单。"""

    name: str
    enabled: bool
    weekdays: frozenset[int]  # 空集合 / 1-7 = 每天
    windows: tuple[QuietWindow, ...]
    holidays: str  # skip = 法定节假日跳过；run = 法定节假日也启用
    whitelist: frozenset[str] = frozenset()
    exempt_sessions: frozenset[str] = frozenset()
    filter_mode: str = "whitelist"

    def applies_on(
        self,
        day: date,
        holidays: dict[date, tuple[str, bool]],
        holiday_enabled: bool,
    ) -> bool:
        if not self.enabled or not self.windows:
            return False
        info = holidays.get(day) if holiday_enabled else None
        if info is not None and info[1]:
            # 法定节假日（休息日）：由方案自己决定是否启用
            return self.holidays == "run"
        if self.weekdays and day.isoweekday() not in self.weekdays:
            return False
        return True

    def window_text(self) -> str:
        return "、".join(window.label() for window in self.windows)

    def weekday_text(self) -> str:
        return "每天" if len(self.weekdays) >= 7 else format_weekdays(set(self.weekdays))

    def holiday_text(self) -> str:
        return "法定节假日也启用" if self.holidays == "run" else "法定节假日跳过"

    def filter_text(self, scope_text: str = "全局范围") -> str:
        """当前方案过滤模式下的名单描述；空名单表示跟随全局范围。"""

        if self.filter_mode == "exempt":
            label = "豁免名单"
            items = self.exempt_sessions
        else:
            label = "白名单"
            items = self.whitelist
        if not items:
            return f"{label}：跟随全局范围（{scope_text}）"
        return f"{label}：" + "、".join(sorted(items))

    def whitelist_text(self, scope_text: str = "全局范围") -> str:
        """兼容旧调用：白名单描述。"""

        if not self.whitelist:
            return f"白名单：跟随全局范围（{scope_text}）"
        return "白名单：" + "、".join(sorted(self.whitelist))


def _as_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "开", "开启"}
    if value is None:
        return default
    return bool(value)


def _normalize_filter_mode(value: Any) -> str:
    """方案会话过滤模式：whitelist / exempt，未知值回退白名单。"""

    raw = str(value or "").strip().lower()
    if raw in {"exempt", "exemption", "blacklist", "exclude", "豁免", "豁免名单"}:
        return "exempt"
    return "whitelist"


_WHITELIST_SPLIT_RE = re.compile(r"[\s,，;；]+")


def parse_whitelist(raw: Any) -> frozenset[str]:
    """解析方案白名单：支持列表或逗号/空白分隔字符串。"""

    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        items = _WHITELIST_SPLIT_RE.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        items = []
        for item in raw:
            if isinstance(item, str):
                items.extend(_WHITELIST_SPLIT_RE.split(item))
            elif item is not None:
                items.append(str(item))
    else:
        items = [str(raw)]
    return frozenset(item.strip() for item in items if item and item.strip())


def _parse_scheme_item(item: Any, index: int) -> QuietScheme | None:
    if not isinstance(item, dict):
        logger.warning(f"{LOG_PREFIX} 忽略第 {index} 个静默方案：不是 JSON 对象")
        return None
    name = str(item.get("name") or f"方案{index}").strip() or f"方案{index}"
    windows = parse_windows(item.get("windows") or [])
    weekdays = parse_weekdays(item.get("weekdays", ""))
    holiday_mode = str(item.get("holidays", item.get("holiday", "skip"))).strip().lower()
    if holiday_mode in {"run", "on", "true", "1", "启用", "开启", "是"}:
        holiday_mode = "run"
    else:
        holiday_mode = "skip"
    if not windows:
        logger.warning(
            f"{LOG_PREFIX} 忽略静默方案「{name}」：windows 为空或格式不正确（应形如 09:00-12:00）"
        )
        return None
    whitelist = parse_whitelist(item.get("whitelist"))
    exempt_sessions = parse_whitelist(
        item.get("exempt_sessions") or item.get("exempt")
    )
    filter_mode = _normalize_filter_mode(item.get("session_filter_mode"))
    if whitelist and exempt_sessions:
        logger.warning(
            f"{LOG_PREFIX} 方案「{name}」同时填写了白名单和豁免名单；"
            f"当前过滤模式为 {filter_mode}，只读取对应的名单，另一份不参与判断"
        )
    return QuietScheme(
        name=name,
        enabled=_as_bool(item.get("enabled", True)),
        weekdays=frozenset(weekdays),
        windows=tuple(windows),
        holidays=holiday_mode,
        whitelist=whitelist,
        exempt_sessions=exempt_sessions,
        filter_mode=filter_mode,
    )


def parse_schemes(raw: Any) -> list[QuietScheme]:
    """解析 schemes（template_list 列表，兼容旧 JSON 字符串迁移）。"""

    items: list[Any] = []
    if isinstance(raw, str) and raw.strip():
        parsed: Any = None
        try:
            parsed = json.loads(raw)
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} schemes 不是合法 JSON，已忽略：{exc}")
        if isinstance(parsed, dict):
            parsed = parsed.get("schemes") or [parsed]
        if isinstance(parsed, list):
            items = parsed
        elif parsed is not None:
            logger.warning(f"{LOG_PREFIX} schemes 应为 JSON 数组，已忽略")
    elif isinstance(raw, list):
        items = raw

    schemes: list[QuietScheme] = []
    for index, item in enumerate(items, start=1):
        scheme = _parse_scheme_item(item, index)
        if scheme is not None:
            schemes.append(scheme)
    return schemes


def event_session_targets(event: AstrMessageEvent | None) -> set[str]:
    """返回当前事件可匹配的会话标识：完整 UMO、群号或私聊 QQ 号。"""

    if event is None:
        return set()
    targets: set[str] = set()

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text:
            targets.add(text)

    try:
        add(getattr(event, "unified_msg_origin", ""))
    except Exception:
        pass
    try:
        add(getattr(event, "session_id", ""))
    except Exception:
        pass
    try:
        group_id = str(event.get_group_id() or "").strip()
    except Exception:
        group_id = ""
    if group_id:
        # 群会话只匹配群号/群 UMO，不能拿群成员的 QQ 号误匹配。
        add(group_id)
    else:
        try:
            add(event.get_sender_id())
        except Exception:
            pass
    return targets


def scope_matches_event(event: AstrMessageEvent | None, scope: str) -> bool:
    if event is None:
        return True
    scope = str(scope or "all").strip().lower()
    if scope == "groups":
        try:
            return bool(event.get_group_id())
        except Exception:
            return False
    if scope == "private":
        try:
            return bool(event.is_private_chat())
        except Exception:
            return False
    return True


def scheme_matches_event(
    scheme: QuietScheme,
    event: AstrMessageEvent | None,
    scope: str,
) -> bool:
    """方案对该事件是否适用。

    whitelist：有白名单时只按白名单，否则跟随全局范围。
    exempt：先跟随全局范围，命中豁免名单的会话不适用，其余照常适用；
    豁免名单为空时等同跟随全局范围。
    """

    if not scheme.enabled:
        return False
    if scheme.filter_mode == "exempt":
        if not scope_matches_event(event, scope):
            return False
        if scheme.exempt_sessions and (
            event_session_targets(event) & set(scheme.exempt_sessions)
        ):
            return False
        return True
    if scheme.whitelist:
        return bool(event_session_targets(event) & set(scheme.whitelist))
    return scope_matches_event(event, scope)


def schemes_for_event(
    schemes: list[QuietScheme],
    event: AstrMessageEvent | None,
    scope: str,
) -> list[QuietScheme]:
    return [
        scheme
        for scheme in schemes
        if scheme_matches_event(scheme, event, scope)
    ]


def _holiday_entries(payload: Any) -> list[tuple[date, str, bool]]:
    """解析节假日数据，兼容 holiday-cn、timor.tech 与精简数组格式。"""

    entries: list[tuple[date, str, bool]] = []
    days: Any = payload
    if isinstance(payload, dict):
        days = payload.get("days")
        if not isinstance(days, list):
            # timor.tech 格式：{"holiday": {"01-01": {"date": "...", "holiday": true, ...}}}
            holiday_map = payload.get("holiday")
            if isinstance(holiday_map, dict):
                for item in holiday_map.values():
                    if not isinstance(item, dict):
                        continue
                    raw_date = item.get("date")
                    name = item.get("name", "")
                    is_off = item.get("holiday", item.get("isOffDay"))
                    try:
                        day = date.fromisoformat(str(raw_date)[:10])
                    except Exception:
                        continue
                    entries.append((day, str(name or ""), bool(is_off)))
            return entries
    if not isinstance(days, list):
        return entries
    for item in days:
        if isinstance(item, (list, tuple)) and len(item) >= 3:
            raw_date, name, is_off = item[0], item[1], item[2]
        elif isinstance(item, dict):
            raw_date = item.get("date")
            name = item.get("name", "")
            is_off = item.get("isOffDay", item.get("holiday"))
        else:
            continue
        try:
            day = date.fromisoformat(str(raw_date)[:10])
        except Exception:
            continue
        entries.append((day, str(name or ""), bool(is_off)))
    return entries


def load_bundled_holidays() -> dict[date, tuple[str, bool]]:
    """读取插件内置的节假日数据（离线可用）。"""

    path = Path(__file__).with_name(HOLIDAY_DATA_FILE)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"{LOG_PREFIX} 读取内置节假日数据失败：{exc}")
        return {}
    data: dict[date, tuple[str, bool]] = {}
    years = payload.get("years") if isinstance(payload, dict) else None
    if isinstance(years, dict):
        for days in years.values():
            for day, name, is_off in _holiday_entries({"days": days}):
                data[day] = (name, is_off)
    return data


def merge_holiday_payload(
    data: dict[date, tuple[str, bool]], payload: Any
) -> int:
    entries = _holiday_entries(payload)
    for day, name, is_off in entries:
        data[day] = (name, is_off)
    return len(entries)


def _window_contains(window: QuietWindow, now: datetime) -> bool:
    for offset in (0, -1):
        day = (now + timedelta(days=offset)).date()
        start_dt = datetime.combine(day, window.start).replace(tzinfo=now.tzinfo)
        end_dt = datetime.combine(day, window.end).replace(tzinfo=now.tzinfo)
        if end_dt <= start_dt:
            end_dt += timedelta(days=1)
        if start_dt <= now < end_dt:
            return True
    return False


def active_scheme_names(
    now: datetime,
    schemes: list[QuietScheme],
    holidays: dict[date, tuple[str, bool]] | None = None,
    holiday_enabled: bool = True,
) -> list[str]:
    holidays = holidays or {}
    names: list[str] = []
    for scheme in schemes:
        if not scheme.enabled:
            continue
        active = False
        for offset in (0, -1):
            day = (now + timedelta(days=offset)).date()
            if not scheme.applies_on(day, holidays, holiday_enabled):
                continue
            if any(_window_contains(window, now) for window in scheme.windows):
                active = True
                break
        if active:
            names.append(scheme.name)
    return names


def build_scheme_intervals(
    now: datetime,
    schemes: list[QuietScheme],
    holidays: dict[date, tuple[str, bool]] | None = None,
    holiday_enabled: bool = True,
    max_days: int = 4,
) -> list[tuple[datetime, datetime]]:
    """把各方案展开成绝对时间区间（覆盖前后几天，处理跨天窗口）。"""

    holidays = holidays or {}
    start_day = (now - timedelta(days=2)).date()
    intervals: list[tuple[datetime, datetime]] = []
    for offset in range(max_days + 3):
        day = start_day + timedelta(days=offset)
        for scheme in schemes:
            if not scheme.applies_on(day, holidays, holiday_enabled):
                continue
            for window in scheme.windows:
                start_dt = datetime.combine(day, window.start).replace(tzinfo=now.tzinfo)
                end_dt = datetime.combine(day, window.end).replace(tzinfo=now.tzinfo)
                if end_dt <= start_dt:
                    end_dt += timedelta(days=1)
                intervals.append((start_dt, end_dt))
    intervals.sort(key=lambda item: item[0])
    merged: list[tuple[datetime, datetime]] = []
    for start_dt, end_dt in intervals:
        if merged and start_dt <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end_dt))
        else:
            merged.append((start_dt, end_dt))
    return merged


def query_scheme_state(
    now: datetime,
    schemes: list[QuietScheme],
    holidays: dict[date, tuple[str, bool]] | None = None,
    holiday_enabled: bool = True,
) -> QuietState:
    """按多个方案计算静默状态；方案之间取并集。"""

    holidays = holidays or {}
    intervals = build_scheme_intervals(
        now, schemes, holidays, holiday_enabled, max_days=4
    )
    current = next(((s, e) for s, e in intervals if s <= now < e), None)
    future = next(((s, e) for s, e in intervals if s > now), None)
    if current is None and future is None:
        # 方案可能很稀疏（例如只在法定节假日启用），扩大搜索范围
        intervals = build_scheme_intervals(
            now, schemes, holidays, holiday_enabled, max_days=400
        )
        current = next(((s, e) for s, e in intervals if s <= now < e), None)
        future = next(((s, e) for s, e in intervals if s > now), None)
    return QuietState(
        active=current is not None,
        interval=current,
        next_open=current[1] if current else None,
        next_quiet=future,
    )


def holiday_text(holidays: dict[date, tuple[str, bool]], day: date) -> str:
    info = holidays.get(day)
    if not info:
        return ""
    name, is_off = info
    label = name or "节假日"
    return f"{label}（{'休' if is_off else '调休上班'}）"


# ---------------------------------------------------------------------------
# 插件主体
# ---------------------------------------------------------------------------


class QuietHoursPlugin(Star):
    """固定时段静默：非管理员不回复，管理员照常使用。"""

    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self._config = config
        self._migrate_schemes_config()
        self._notified: dict[str, float] = {}
        self._notified_group: dict[str, float] = {}
        self._snapshot_key: tuple | None = None
        self._snapshot_value: tuple | None = None
        self._holidays: dict[date, tuple[str, bool]] = load_bundled_holidays()
        self._holiday_cache_path = self._resolve_cache_path()
        self._state_path = self._resolve_state_path()
        self._exempt_groups: set[str] = set()
        self._temp_silences: dict[str, float] = {}
        self._load_holiday_cache()
        self._load_state()
        self._holiday_refresh_task: asyncio.Task | None = None
        logger.info(f"{LOG_PREFIX} 插件 v{PLUGIN_VERSION} 已加载")

    async def initialize(self) -> None:
        """插件启用后发布官方 quiet-status 服务并后台更新法定节假日数据。"""
        provide_services(self.context, (QuietStatusService, _QuietStatusServiceImpl(self)))

        if not self._bool_opt("holiday_enabled"):
            return
        if not self._bool_opt("holiday_auto_update"):
            return
        self._holiday_refresh_task = asyncio.create_task(self._refresh_holidays())

    def _resolve_cache_path(self) -> Path | None:
        try:
            if get_astrbot_plugin_data_path is not None:
                base = Path(get_astrbot_plugin_data_path()) / "astrbot_plugin_quiet_hours"
            else:  # pragma: no cover - 兼容旧版本
                base = Path(__file__).with_name("data")
            base.mkdir(parents=True, exist_ok=True)
            return base / HOLIDAY_CACHE_FILE
        except Exception:
            return None

    def _load_holiday_cache(self) -> None:
        path = self._holiday_cache_path
        if path is None or not path.is_file():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 读取节假日缓存失败：{exc}")
            return
        count = merge_holiday_payload(self._holidays, payload)
        logger.debug(f"{LOG_PREFIX} 已从缓存合入 {count} 条节假日记录")

    def _resolve_state_path(self) -> Path | None:
        try:
            if self._holiday_cache_path is not None:
                return self._holiday_cache_path.with_name(STATE_FILE)
            if get_astrbot_plugin_data_path is not None:
                base = Path(get_astrbot_plugin_data_path()) / "astrbot_plugin_quiet_hours"
                base.mkdir(parents=True, exist_ok=True)
                return base / STATE_FILE
            return Path(__file__).with_name("data") / STATE_FILE
        except Exception:
            return None

    def _load_state(self) -> None:
        path = self._state_path
        if path is None or not path.is_file():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 读取临时状态失败：{exc}")
            return
        if not isinstance(payload, dict):
            return
        raw_exempt = payload.get("exempt_groups")
        if isinstance(raw_exempt, list):
            self._exempt_groups = {
                str(group_id).strip()
                for group_id in raw_exempt
                if str(group_id).strip()
            }
        raw_temp = payload.get("temp_silences")
        if isinstance(raw_temp, dict):
            now = time_module.time()
            self._temp_silences = {}
            for group_id, until in raw_temp.items():
                try:
                    until_ts = float(until)
                except (TypeError, ValueError):
                    continue
                if until_ts > now and str(group_id).strip():
                    self._temp_silences[str(group_id).strip()] = until_ts
        logger.debug(
            f"{LOG_PREFIX} 已载入状态：豁免 {len(self._exempt_groups)} 个群，"
            f"单独静默 {len(self._temp_silences)} 个群"
        )

    def _save_state(self) -> None:
        path = self._state_path
        if path is None:
            return
        payload = {
            "exempt_groups": sorted(self._exempt_groups),
            "temp_silences": {
                group_id: until for group_id, until in sorted(self._temp_silences.items())
            },
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = path.with_name(f"{path.name}.tmp")
            temp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temp_path.replace(path)
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 写入临时状态失败：{exc}")

    async def _refresh_holidays(self) -> None:
        """插件启用后自动更新当年/次年法定节假日数据（后台，失败不影响使用）。"""

        template = str(self._opt("holiday_update_url") or "").strip() or DEFAULT_HOLIDAY_URL
        current_year = self._now().year
        merged: dict[date, tuple[str, bool]] = {}
        for year in (current_year - 1, current_year, current_year + 1):
            url = template.format(year=year) if "{year}" in template else template
            payload = await self._fetch_holiday_payload(url)
            if payload is None:
                continue
            count = merge_holiday_payload(merged, payload)
            if count:
                logger.info(f"{LOG_PREFIX} 已获取 {year} 年节假日数据（{count} 条）")
        if not merged:
            logger.debug(f"{LOG_PREFIX} 节假日自动更新失败，继续使用内置数据")
            return
        self._holidays.update(merged)
        path = self._holiday_cache_path
        if path is not None:
            try:
                payload = {
                    "updated": self._now().isoformat(timespec="seconds"),
                    "days": [
                        [day.isoformat(), name, is_off]
                        for day, (name, is_off) in sorted(merged.items())
                    ],
                }
                path.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            except Exception as exc:
                logger.warning(f"{LOG_PREFIX} 写入节假日缓存失败：{exc}")

    @staticmethod
    async def _fetch_holiday_payload(url: str) -> Any:
        def _fetch():
            request = urllib.request.Request(
                url, headers={"User-Agent": "astrbot_plugin_quiet_hours"}
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            return await asyncio.to_thread(_fetch)
        except Exception as exc:
            logger.debug(f"{LOG_PREFIX} 拉取节假日数据失败（{url}）：{exc}")
            return None

    # -- 配置读取 --------------------------------------------------------

    def _opt(self, key: str) -> Any:
        default = DEFAULT_OPTIONS.get(key)
        if self._config is None:
            return default
        try:
            value = self._config.get(key, default)
        except Exception:
            return default
        return default if value is None else value

    def _bool_opt(self, key: str) -> bool:
        value = self._opt(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on", "开", "开启"}
        return bool(value)

    def _int_opt(self, key: str) -> int:
        try:
            return int(self._opt(key))
        except (TypeError, ValueError):
            return int(DEFAULT_OPTIONS[key])  # type: ignore[arg-type]

    def _list_opt(self, key: str) -> list[str]:
        value = self._opt(key)
        if isinstance(value, str):
            return [item for item in re.split(r"[,;，；、\s]+", value) if item]
        if isinstance(value, (list, tuple, set)):
            return [str(item) for item in value if str(item).strip()]
        return []

    def _migrate_schemes_config(self) -> None:
        """把旧版 schemes JSON 字符串迁移为 WebUI template_list 的列表。"""

        config = self._config
        if not isinstance(config, dict):
            return
        legacy_keys = ("time_windows", "active_weekdays")
        legacy_present = any(key in config for key in legacy_keys)
        legacy_filter_present = "session_filter_mode" in config
        legacy_filter_mode = _normalize_filter_mode(
            config.get("session_filter_mode")
        )
        try:
            raw = config.get("schemes")
        except Exception:
            return

        items: list[Any] | None = None
        if isinstance(raw, str):
            if not raw.strip():
                items = []
            else:
                try:
                    parsed = json.loads(raw)
                except Exception as exc:
                    logger.warning(f"{LOG_PREFIX} 旧 schemes JSON 无法迁移：{exc}")
                    return
                if isinstance(parsed, dict):
                    parsed = parsed.get("schemes") or [parsed]
                if isinstance(parsed, list):
                    items = parsed
                else:
                    logger.warning(f"{LOG_PREFIX} 旧 schemes 不是数组，跳过迁移")
                    return
        elif isinstance(raw, list):
            items = raw
        elif not legacy_present and not legacy_filter_present:
            return

        normalized: list[dict[str, Any]] = []
        for index, item in enumerate(items or [], start=1):
            if not isinstance(item, dict):
                logger.warning(
                    f"{LOG_PREFIX} 忽略第 {index} 个静默方案：不是 JSON 对象"
                )
                continue
            data = dict(item)
            data.pop("__template_key", None)
            data.setdefault("name", f"方案{index}")
            data["enabled"] = _as_bool(data.get("enabled"), True)

            windows = data.get("windows", [])
            if isinstance(windows, str):
                windows = [
                    part.strip()
                    for part in _WINDOW_SPLIT_RE.split(windows)
                    if part.strip()
                ]
            elif isinstance(windows, (list, tuple, set)):
                windows = [str(part).strip() for part in windows if str(part).strip()]
            else:
                windows = []
            data["windows"] = windows

            weekdays = data.get("weekdays", "")
            if isinstance(weekdays, (list, tuple, set)):
                weekdays = ",".join(str(day) for day in weekdays)
            data["weekdays"] = str(weekdays or "").strip()

            data["whitelist"] = sorted(
                parse_whitelist(data.get("whitelist", []))
            )
            data["exempt_sessions"] = sorted(
                parse_whitelist(data.get("exempt_sessions", []))
            )
            data["session_filter_mode"] = _normalize_filter_mode(
                data.get("session_filter_mode") or legacy_filter_mode
            )

            holiday_mode = str(data.get("holidays", "skip")).strip().lower()
            data["holidays"] = (
                "run"
                if holiday_mode
                in {"run", "on", "true", "1", "启用", "开启", "是", "也启用"}
                else "skip"
            )
            normalized.append({"__template_key": "scheme", **data})

        if normalized == items and not legacy_present and not legacy_filter_present:
            return
        try:
            config["schemes"] = normalized
            for key in legacy_keys:
                config.pop(key, None)
            config.pop("session_filter_mode", None)
            save_config = getattr(config, "save_config", None)
            if callable(save_config):
                save_config()
            logger.info(f"{LOG_PREFIX} 已将旧 schemes 配置迁移为 template_list")
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 保存 schemes 迁移结果失败：{exc}")

    # -- 时间与状态 ------------------------------------------------------

    def _timezone(self) -> tzinfo | None:
        name = str(self._opt("timezone") or "").strip()
        if not name:
            return None  # 跟随系统本地时区
        if ZoneInfo is None:
            logger.warning(f"{LOG_PREFIX} 当前环境没有 zoneinfo，改用系统本地时区")
            return None
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            logger.warning(f"{LOG_PREFIX} 无法识别的时区：{name}，改用系统本地时区")
            return None

    def _now(self) -> datetime:
        tz = self._timezone()
        if tz is not None:
            return datetime.now(tz)
        return datetime.now().astimezone()

    def _config_snapshot(
        self,
    ) -> tuple[bool, str, list[QuietScheme], str, tuple[str, ...]]:
        """解析并缓存静默方案；配置变化后自动重新解析（避免每条消息重复解析）。"""

        raw_schemes = self._opt("schemes")
        raw_scope = self._opt("scope")
        raw_context = self._opt("context_plugins")
        enabled = self._bool_opt("enabled")
        mode = str(self._opt("block_mode") or "keep_context").strip().lower()
        if mode not in {"full", "keep_context"}:
            mode = "keep_context"
        key = (
            enabled,
            repr(raw_schemes),
            repr(raw_scope),
            mode,
            repr(raw_context),
        )
        if key == self._snapshot_key and self._snapshot_value is not None:
            return self._snapshot_value

        schemes = parse_schemes(raw_schemes)
        scope = str(raw_scope or "all").strip().lower()
        context_plugins = tuple(self._list_opt("context_plugins"))
        value = (enabled, mode, schemes, scope, context_plugins)
        self._snapshot_key = key
        self._snapshot_value = value
        return value

    def _quiet_now(self, event: AstrMessageEvent | None = None) -> QuietState:
        enabled, _mode, schemes, scope, _context = self._config_snapshot()
        holidays_enabled = self._bool_opt("holiday_enabled")
        if not enabled or not any(scheme.enabled for scheme in schemes):
            return QuietState()
        applicable = schemes_for_event(schemes, event, scope)
        if not applicable:
            return QuietState()
        return query_scheme_state(
            self._now(),
            applicable,
            self._holidays,
            holidays_enabled,
        )

    @staticmethod
    def _group_id(event: AstrMessageEvent) -> str:
        try:
            return str(event.get_group_id() or "").strip()
        except Exception:
            return ""

    def _is_group_exempt(self, event: AstrMessageEvent) -> bool:
        group_id = self._group_id(event)
        return bool(group_id and group_id in self._exempt_groups)

    def _temp_silence_until(self, event: AstrMessageEvent) -> datetime | None:
        group_id = self._group_id(event)
        if not group_id:
            return None
        until_ts = self._temp_silences.get(group_id)
        if until_ts is None:
            return None
        now = self._now()
        if until_ts <= now.timestamp():
            self._temp_silences.pop(group_id, None)
            self._save_state()
            return None
        return datetime.fromtimestamp(until_ts, tz=now.tzinfo)

    def _effective_quiet(
        self, event: AstrMessageEvent
    ) -> tuple[QuietState, datetime | None]:
        """返回当前会话的真实静默状态。

        单独静默优先于群豁免和定时静默；群豁免只影响所在群。
        第二个返回值仅在“单独静默”生效时非空，用于选择单独静默提示模板。
        """

        temp_until = self._temp_silence_until(event)
        if temp_until is not None:
            now = self._now()
            return (
                QuietState(
                    active=True,
                    interval=(now, temp_until),
                    next_open=temp_until,
                ),
                temp_until,
            )
        if self._is_group_exempt(event):
            return QuietState(), None
        return self._quiet_now(event), None

    def query_target_status(
        self, target_umo: str, caller_actor_id: str = ""
    ) -> dict[str, Any]:
        """纯只读查询指定 UMO 与触发者的真实静默状态，供插件间服务调用。"""
        umo = str(target_umo or "").strip()
        actor = str(caller_actor_id or "").strip()
        parts = umo.split(":", 2)
        platform_name = parts[0] if len(parts) >= 1 else ""
        msg_type = parts[1] if len(parts) >= 2 else ""
        session_id = parts[2].strip() if len(parts) >= 3 else umo
        is_group = any(
            k in msg_type.lower() for k in ("group", "channel", "guild", "supergroup")
        )

        class _ProbeEvent:
            def __init__(self) -> None:
                self.unified_msg_origin = umo
                self.message_obj = SimpleNamespace(
                    session_id=session_id,
                    group_id=session_id if is_group else "",
                )

            def get_platform_name(self) -> str:
                return platform_name

            def get_group_id(self) -> str:
                return session_id if is_group else ""

            def get_sender_id(self) -> str:
                return actor

            def is_private_chat(self) -> bool:
                return not is_group

            def is_admin(self) -> bool:
                return False

        probe_ev: Any = _ProbeEvent()
        enabled, _mode, schemes, scope, _ctx = self._config_snapshot()
        now = self._now()
        holidays_enabled = self._bool_opt("holiday_enabled")

        curfew_active = False
        if enabled:
            for sc in schemes:
                if not sc.enabled:
                    continue
                nm = sc.name.lower()
                has_night = any(
                    w.start > w.end or w.start.hour >= 22 or w.end.hour <= 9
                    for w in sc.windows
                )
                if has_night or any(k in nm for k in ("宵禁", "夜间", "sleep", "curfew")):
                    st_c = query_scheme_state(now, [sc], self._holidays, holidays_enabled)
                    if st_c.active:
                        curfew_active = True
                        break

        admin_exempt = False
        if enabled and self._bool_opt("bypass_admins") and actor:
            if actor in set(self._list_opt("extra_admin_ids")):
                admin_exempt = True
            else:
                try:
                    cfg = self.context.get_config() if self.context else None
                    if isinstance(cfg, dict):
                        admins = {str(x).strip() for x in (cfg.get("admins_id") or []) if str(x).strip()}
                        admin_exempt = actor in admins
                except Exception:
                    pass

        if not enabled:
            return {
                "target_umo": umo,
                "target_id": session_id,
                "is_group": is_group,
                "active_for_target": False,
                "admin_exempt": admin_exempt,
                "is_group_exempt": False,
                "is_temp_silence": False,
                "is_nocturnal_curfew": False,
                "matched_schemes": [],
                "next_open_str": "",
                "reason": "quiet_hours 未启用",
            }
        if admin_exempt:
            return {
                "target_umo": umo,
                "target_id": session_id,
                "is_group": is_group,
                "active_for_target": False,
                "admin_exempt": True,
                "is_group_exempt": False,
                "is_temp_silence": False,
                "is_nocturnal_curfew": curfew_active,
                "matched_schemes": [],
                "next_open_str": "",
                "reason": "管理员不受静默时段限制",
            }
        if not self._in_scope(probe_ev):
            return {
                "target_umo": umo,
                "target_id": session_id,
                "is_group": is_group,
                "active_for_target": False,
                "admin_exempt": False,
                "is_group_exempt": False,
                "is_temp_silence": False,
                "is_nocturnal_curfew": curfew_active,
                "matched_schemes": [],
                "next_open_str": "",
                "reason": "不在静默时段作用域内",
            }

        state, temp_until = self._effective_quiet(probe_ev)
        is_exempt = is_group and self._is_group_exempt(probe_ev) and temp_until is None
        open_str = state.next_open.strftime("%H:%M") if state.next_open else ""
        matched = (active_scheme_names(now, schemes_for_event(schemes, probe_ev, scope), self._holidays, holidays_enabled) if (state.active and temp_until is None) else [])
        if temp_until is not None:
            reason = f"群 {session_id} 处于临时单独静默（至 {open_str}）"
        elif is_exempt:
            reason = f"群 {session_id} 已临时豁免定时静默"
        elif state.active:
            reason = f"命中静默方案：{', '.join(matched)}（{open_str} 结束）"
        else:
            reason = "当前可正常对话"
        return {
            "target_umo": umo,
            "target_id": session_id,
            "is_group": is_group,
            "active_for_target": bool(state.active),
            "admin_exempt": False,
            "is_group_exempt": is_exempt,
            "is_temp_silence": temp_until is not None,
            "is_nocturnal_curfew": curfew_active,
            "matched_schemes": matched,
            "next_open_str": open_str,
            "reason": reason,
        }


    def _in_scope(self, event: AstrMessageEvent) -> bool:
        """事件是否进入插件处理范围。

        白名单方案可以突破全局范围，把特定会话单独纳入；
        豁免方案只做减法，不把全局范围外的会话拉进来。
        """

        enabled, _mode, schemes, scope, _context = self._config_snapshot()
        if not enabled:
            return False
        if scope_matches_event(event, scope):
            return True
        return any(
            scheme.enabled
            and scheme.filter_mode != "exempt"
            and scheme.whitelist
            and scheme_matches_event(scheme, event, scope)
            for scheme in schemes
        )

    # -- 身份判断 --------------------------------------------------------

    def _is_bot_admin(self, event: AstrMessageEvent) -> bool:
        """是否是 AstrBot 管理员（或配置里额外的管理员 ID）。"""

        try:
            if event.is_admin():
                return True
        except Exception:
            pass
        sender = ""
        try:
            sender = str(event.get_sender_id() or "").strip()
        except Exception:
            pass
        return bool(sender) and sender in set(self._list_opt("extra_admin_ids"))

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        """静默期是否豁免：管理员 + 开关。"""

        if not self._bool_opt("bypass_admins"):
            return False
        return self._is_bot_admin(event)

    @staticmethod
    def _is_wake_attempt(event: AstrMessageEvent) -> bool:
        """是否是用户主动唤醒（@ / 唤醒词 / 引用回复 / 私聊）。

        注意：不能用 ``event.is_wake``。AstrBot 的唤醒阶段会对**每个通过了
        过滤器**的 handler 都把 ``event.is_wake`` 置为 True，普通群消息也会
        变成 True，用它判断会导致“群里任何人说话都收到静默提醒”。
        只有 ``is_at_or_wake_command`` 是在真正检测到 @ / 唤醒词时才会设置。
        """

        return bool(getattr(event, "is_at_or_wake_command", False))

    @staticmethod
    def _is_at_bot(event: AstrMessageEvent) -> bool:
        """是否在消息段里明确 @ 了 bot。"""

        try:
            messages = event.get_messages() or []
        except Exception:
            return False
        try:
            bot_id = str(event.get_self_id() or "")
        except Exception:
            return False
        for comp in messages:
            if isinstance(comp, At) and str(getattr(comp, "qq", "") or "") == bot_id:
                return True
        return False

    @staticmethod
    def _is_own_command(event: AstrMessageEvent) -> bool:
        text = (getattr(event, "message_str", "") or "").strip()
        if not text:
            return False
        first = re.split(r"\s+", text, maxsplit=1)[0].lstrip("/")
        return first in ALL_OWN_COMMANDS

    @staticmethod
    def _is_poke_event(event: AstrMessageEvent) -> bool:
        """是否是“戳了 bot 自己”的戳一戳事件。

        OneBot v11 的 notify/poke 事件里，``target_id`` 才是被戳的人；
        群友之间互戳也会产生 poke 事件，不能一律当成在戳 bot。
        拿不到 target_id 时保守放行（不提醒、不拦截）。
        """

        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if not isinstance(raw, dict):
            return False
        if not (
            raw.get("post_type") == "notice"
            and raw.get("notice_type") == "notify"
            and raw.get("sub_type") == "poke"
        ):
            return False
        target = raw.get("target_id", raw.get("target"))
        if target is None:
            return False
        try:
            return str(target) == str(event.get_self_id())
        except Exception:
            return False

    # -- 提醒 -------------------------------------------------------------

    def _render_feedback(self, key: str, **values: Any) -> str:
        """渲染指令反馈模板；支持 {name} 占位符和 \n 换行。"""

        template = str(
            self._opt(key) or DEFAULT_OPTIONS.get(key) or DEFAULT_FEEDBACK.get(key, "")
        )
        for name, value in values.items():
            template = template.replace("{" + name + "}", str(value))
        return template.replace("\\n", "\n").strip()

    def _render_notice(
        self,
        state: QuietState,
        now: datetime,
        temp_until: datetime | None = None,
    ) -> str:
        if temp_until is not None:
            template = str(self._opt("temp_silence_notice") or DEFAULT_TEMP_NOTICE)
            remaining_seconds = (temp_until - now).total_seconds()
            values = {
                "remaining": format_hhmm(remaining_seconds),
                "until": format_moment(temp_until, now),
                "window": "单独静默",
                "window_end": f"{temp_until:%H:%M}",
            }
            text = template
            for key, value in values.items():
                text = text.replace("{" + key + "}", value)
            return text.replace("\\n", "\n").strip()

        template = str(self._opt("notice_message") or DEFAULT_NOTICE)
        interval = state.interval
        if state.next_open is not None:
            next_open = format_moment(state.next_open, now)
            next_open_time = f"{state.next_open:%H:%M}"
            next_open_day = format_day_label(state.next_open.date(), now.date())
        else:
            next_open = "另行通知"
            next_open_time = "待定"
            next_open_day = "待定"
        window_text = "静默时段"
        window_end = next_open_time
        if interval is not None:
            window_text = f"{interval[0]:%H:%M}-{interval[1]:%H:%M}"
            window_end = f"{interval[1]:%H:%M}"
        values = {
            "next_open": next_open,
            "next_open_time": next_open_time,
            "next_open_day": next_open_day,
            "window": window_text,
            "window_end": window_end,
        }
        text = template
        for key, value in values.items():
            text = text.replace("{" + key + "}", value)
        # 配置界面里写 \n 也能换行
        return text.replace("\\n", "\n").strip()

    def _notice_allowed(self, event: AstrMessageEvent) -> bool:
        if not self._bool_opt("notice_enabled"):
            return False
        user_cooldown = max(0, self._int_opt("notice_cooldown_seconds"))
        group_cooldown = max(0, self._int_opt("notice_group_cooldown_seconds"))
        try:
            umo = str(event.unified_msg_origin or "")
            sender = str(event.get_sender_id() or "")
        except Exception:
            umo, sender = "", ""
        now = time_module.monotonic()
        user_key = f"{umo}|{sender}"
        if user_cooldown > 0 and now - self._notified.get(user_key, 0.0) < user_cooldown:
            return False
        if group_cooldown > 0 and now - self._notified_group.get(umo, 0.0) < group_cooldown:
            return False
        if user_cooldown > 0:
            self._notified[user_key] = now
        if group_cooldown > 0:
            self._notified_group[umo] = now
        if len(self._notified) > 2000:  # 防止长时间运行无限增长
            cutoff = now - max(user_cooldown, group_cooldown, 3600) * 2
            self._notified = {
                k: v for k, v in self._notified.items() if v >= cutoff
            }
            self._notified_group = {
                k: v for k, v in self._notified_group.items() if v >= cutoff
            }
        return True

    async def _send_notice(
        self,
        event: AstrMessageEvent,
        state: QuietState,
        temp_until: datetime | None = None,
    ) -> None:
        if not self._notice_allowed(event):
            return
        text = self._render_notice(state, self._now(), temp_until)
        if not text:
            return
        # 如果已经装上了“禁止直接发送”的保护，这里用原始 send 发提醒
        sender = event.get_extra("_quiet_hours_original_send") or event.send
        try:
            await sender(MessageChain([Plain(text)]))
        except Exception as exc:  # pragma: no cover - 平台发送失败不影响拦截
            logger.warning(f"{LOG_PREFIX} 发送静默提醒失败：{exc}")

    @staticmethod
    def _install_send_guard(event: AstrMessageEvent) -> None:
        """把当前事件的 send / send_streaming 换成静默版本。

        有些插件（表情包、图片搜索、签到等）不经过事件结果、直接调用
        ``event.send()`` 发消息，光靠 decorating 阶段拦不住。这里在静默期
        把非管理员事件的直接发送全部屏蔽掉；我们自己的提醒使用原始 send。
        """

        if event.get_extra("_quiet_hours_send_guard", False):
            return
        original_send = getattr(event, "send", None)
        if not callable(original_send):
            return

        async def _blocked_send(message_chain, *args, **kwargs):
            try:
                umo = event.unified_msg_origin
                sender = event.get_sender_id()
            except Exception:
                umo, sender = "", ""
            logger.debug(
                f"{LOG_PREFIX} 已拦截静默期的直接发送：sender={sender} umo={umo}"
            )
            return None

        async def _blocked_send_streaming(generator, *args, **kwargs):
            logger.debug(f"{LOG_PREFIX} 已拦截静默期的流式发送")
            return None

        event.set_extra("_quiet_hours_original_send", original_send)
        event.set_extra("_quiet_hours_send_guard", True)
        try:
            event.send = _blocked_send  # type: ignore[method-assign]
        except Exception:
            return
        if callable(getattr(event, "send_streaming", None)):
            try:
                event.send_streaming = _blocked_send_streaming  # type: ignore[method-assign]
            except Exception:
                pass

    # -- 静默模式与白名单 --------------------------------------------------

    @staticmethod
    def _module_root(module_path: str | None) -> str:
        """从 handler 的模块路径推导插件根名。

        常见形态：``data.plugins.<目录>.main``（第三方插件）与
        ``astrbot.builtin_stars.<目录>.main``（内置插件）。为兼容其他加载
        布局，若路径以 ``main`` 结尾则取它前面一段作为插件名。
        """

        path = module_path or ""
        for prefix in ("data.plugins.", "astrbot.builtin_stars."):
            if path.startswith(prefix):
                rest = path[len(prefix) :]
                return rest.split(".")[0] if rest else ""
        parts = [part for part in path.split(".") if part]
        if len(parts) >= 2 and parts[-1] == "main":
            return parts[-2]
        return parts[-1] if parts else ""

    def _select_context_handlers(self, event: AstrMessageEvent) -> list:
        """在“保留上下文/缓存”模式下，挑出白名单插件的被动消息处理器。"""

        _enabled, mode, _schemes, _scope, context_plugins = self._config_snapshot()
        if mode != "keep_context" or not context_plugins:
            return []
        allowed = set(context_plugins)
        try:
            activated = event.get_extra("activated_handlers") or []
        except Exception:
            activated = []
        selected = []
        for handler in activated:
            module_path = getattr(handler, "handler_module_path", "") or ""
            if self._module_root(module_path) not in allowed:
                continue
            # 白名单插件的指令不在静默期执行，只让它做被动记录/缓存
            if any(
                isinstance(event_filter, (CommandFilter, CommandGroupFilter))
                for event_filter in getattr(handler, "event_filters", []) or []
            ):
                continue
            selected.append(handler)
        return selected

    async def _run_context_handlers(
        self, event: AstrMessageEvent, handlers: list
    ) -> None:
        """手动执行白名单插件的被动处理器，并丢弃它们可能产生的回复。"""

        if not handlers or _call_handler is None:
            return
        try:
            params_map = event.get_extra("handlers_parsed_params") or {}
        except Exception:
            params_map = {}
        for handler in handlers:
            params = params_map.get(getattr(handler, "handler_full_name", ""), {})
            try:
                async for _ in _call_handler(event, handler.handler, **params):
                    pass  # 绝不外发
            except Exception as exc:
                logger.warning(f"{LOG_PREFIX} 运行白名单插件处理器失败：{exc}")

    # -- 多层拦截 ---------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1000000)
    async def guard_message(self, event: AstrMessageEvent) -> None:
        """第一层：消息入口拦下静默期的非管理员消息。"""

        if self._is_admin(event):
            return
        if not self._in_scope(event):
            return
        if self._is_own_command(event):
            return
        state, temp_until = self._effective_quiet(event)
        if not state.active:
            return

        _enabled, mode, _schemes, _scope, _context_plugins = (
            self._config_snapshot()
        )
        context_handlers = self._select_context_handlers(event)
        is_trigger = self._is_wake_attempt(event) or self._is_poke_event(event)

        if is_trigger:
            await self._send_notice(event, state, temp_until)
            # 保留上下文时，连唤醒消息也交给白名单插件记录
            await self._run_context_handlers(event, context_handlers)
            event.stop_event()
            self._install_send_guard(event)
            return

        if mode == "keep_context":
            # 只放行白名单插件做被动记录/缓存，其余插件全部拦停
            await self._run_context_handlers(event, context_handlers)
            event.stop_event()
            self._install_send_guard(event)
            return

        # full：完全关闭，其他插件一律不执行
        event.stop_event()
        self._install_send_guard(event)

    @filter.on_llm_request(priority=1000000)
    async def guard_llm_request(self, event: AstrMessageEvent, req: Any) -> None:
        """第二层：兜住戳一戳、正则触发、插件主动 request_llm 等路径。

        这里的请求通常来自“自动回复”（AstrBot 主动回复、正则触发等），
        并不是用户主动唤醒，所以**静默拦截，不发提醒**，避免群里多人聊天时
        被动触发的 LLM 请求反复刷提醒。
        """

        if self._is_admin(event):
            return
        if not self._in_scope(event):
            return
        state, _temp_until = self._effective_quiet(event)
        if not state.active:
            return
        self._install_send_guard(event)
        try:
            event.set_extra("agent_stop_requested", True)
        except Exception:
            pass
        event.stop_event()

    @filter.on_llm_response(priority=1000000)
    async def guard_llm_response(self, event: AstrMessageEvent, resp: Any) -> None:
        """兜底：万一 LLM 请求还是跑完了，清空响应并拦住发送。"""

        if self._is_admin(event):
            return
        if not self._in_scope(event):
            return
        state, _temp_until = self._effective_quiet(event)
        if not state.active:
            return
        try:
            if hasattr(resp, "completion_text"):
                resp.completion_text = ""
        except Exception:
            pass
        try:
            chain = getattr(resp, "result_chain", None)
            if chain is not None and hasattr(chain, "chain"):
                chain.chain = []
        except Exception:
            pass
        self._install_send_guard(event)
        try:
            event.set_extra("agent_stop_requested", True)
        except Exception:
            pass
        event.stop_event()

    @filter.on_decorating_result(priority=1000000)
    async def guard_result(self, event: AstrMessageEvent) -> None:
        """第三层：兜底清空其他插件产生的回复（不经过 LLM 的直接回复）。"""

        if self._is_admin(event):
            return
        if not self._in_scope(event):
            return
        try:
            if event.get_extra("_quiet_hours_allow_result", False):
                return
        except Exception:
            pass
        state, _temp_until = self._effective_quiet(event)
        if not state.active:
            return
        result = event.get_result()
        if result is not None:
            try:
                result.chain = []
            except Exception:
                pass
        event.stop_event()

    # -- 指令 -------------------------------------------------------------

    @filter.command(
        STATUS_COMMANDS[0],
        alias=[name for name in STATUS_COMMANDS[1:]],
    )
    async def cmd_status(self, event: AstrMessageEvent):
        """查看静默时段状态与下一次开放时间。"""

        event.set_extra("_quiet_hours_allow_result", True)
        enabled, mode, schemes, scope, context_plugins = self._config_snapshot()
        now = self._now()
        holidays_enabled = self._bool_opt("holiday_enabled")
        scope_text = {"all": "所有会话", "groups": "仅群聊", "private": "仅私聊"}.get(
            scope, scope
        )
        applicable_schemes = schemes_for_event(schemes, event, scope)
        state = query_scheme_state(
            now, applicable_schemes, self._holidays, holidays_enabled
        )
        tz_name = str(self._opt("timezone") or "").strip() or "系统本地时区"

        if not enabled:
            yield event.plain_result("静默时段：已关闭（enabled=false）")
            return
        if not any(scheme.enabled for scheme in schemes):
            yield event.plain_result(
                "静默时段：未配置静默方案。请在 WebUI 插件配置的「静默方案」卡片里添加方案。"
            )
            return

        mode_text = "完全关闭" if mode == "full" else "保留上下文/缓存"
        lines = ["静默时段状态"]
        today_holiday = holiday_text(self._holidays, now.date()) if holidays_enabled else ""
        if today_holiday:
            lines.append(f"· 今天：{today_holiday}")
        if holidays_enabled:
            auto_text = "开" if self._bool_opt("holiday_auto_update") else "关"
            lines.append(
                f"· 法定节假日识别：开（内置 {len(self._holidays)} 天数据；自动更新：{auto_text}）"
            )
            for offset in range(1, 121):
                day = now.date() + timedelta(days=offset)
                info = self._holidays.get(day)
                if info is not None and info[1]:
                    lines.append(
                        f"· 下个法定节假日：{format_day_label(day, now.date())}（{info[0]}）"
                    )
                    break
        else:
            lines.append("· 法定节假日识别：关（仅按星期判断）")
        for scheme in schemes:
            if not scheme.enabled:
                continue
            lines.append(
                f"· 方案「{scheme.name}」：{scheme.weekday_text()}；"
                f"{scheme.window_text()}；{scheme.holiday_text()}；"
                f"{scheme.filter_text(scope_text)}"
            )
        lines.append(
            f"· 范围：{scope_text}；静默强度：{mode_text}；时区：{tz_name}"
        )
        lines.append(f"· 管理员豁免：{'开' if self._bool_opt('bypass_admins') else '关'}")
        group_id = self._group_id(event)
        temp_until = self._temp_silence_until(event) if group_id else None
        if group_id:
            if temp_until is not None:
                remaining = (temp_until - now).total_seconds()
                lines.append(
                    f"· 本群单独静默：至 {format_moment(temp_until, now)}，"
                    f"剩余 {format_hhmm(remaining)}"
                )
            lines.append(
                f"· 本群临时豁免：{'开' if group_id in self._exempt_groups else '关'}"
            )
        if mode == "keep_context":
            lines.append(
                "· 保留插件：" + ("、".join(context_plugins) if context_plugins else "无")
            )
        if temp_until is not None:
            remaining = (temp_until - now).total_seconds()
            lines.append(
                f"· 当前：单独静默中，至 {format_moment(temp_until, now)}，"
                f"还剩 {format_duration(remaining)}"
            )
            lines.append(f"· 下次开放：{format_moment(temp_until, now)}")
        elif group_id and group_id in self._exempt_groups:
            lines.append("· 当前：本群临时豁免中，正常回复")
            if state.next_quiet is not None:
                start_dt, _end_dt = state.next_quiet
                lines.append(f"· 下次静默开始：{format_moment(start_dt, now)}")
        elif state.active and state.interval is not None:
            start_dt, end_dt = state.interval
            remaining = (end_dt - now).total_seconds()
            active_names = active_scheme_names(
                now, applicable_schemes, self._holidays, holidays_enabled
            )
            current = "静默中"
            if active_names:
                current += f"（{'、'.join(active_names)}）"
            lines.append(
                f"· 当前：{current}，本次静默至 {format_moment(end_dt, now)}，还剩 {format_duration(remaining)}"
            )
            lines.append(f"· 下次开放：{format_moment(end_dt, now)}")
        else:
            lines.append("· 当前：正常回复")
            if state.next_quiet is not None:
                start_dt, _end_dt = state.next_quiet
                lines.append(f"· 下次静默开始：{format_moment(start_dt, now)}")
        yield event.plain_result("\n".join(lines))

    @filter.command(TEST_COMMANDS[0], alias=["免打扰测试"])
    async def cmd_test_notice(self, event: AstrMessageEvent):
        """（管理员）预览静默提醒的最终文案。"""

        event.set_extra("_quiet_hours_allow_result", True)
        if not self._is_bot_admin(event):
            yield event.plain_result("该指令需要管理员权限。")
            return
        now = self._now()
        temp_until = self._temp_silence_until(event)
        if temp_until is not None:
            state = QuietState(
                active=True,
                interval=(now, temp_until),
                next_open=temp_until,
            )
        else:
            _enabled, _mode, schemes, scope, _context = self._config_snapshot()
            applicable = schemes_for_event(schemes, event, scope)
            state = query_scheme_state(
                now, applicable, self._holidays, self._bool_opt("holiday_enabled")
            )
            if state.interval is None:
                # 不在静默时段也给出一个示例时间，方便预览模板
                state = QuietState(
                    active=True,
                    interval=(now, now + timedelta(hours=1)),
                    next_open=now + timedelta(hours=1),
                )
        text = self._render_notice(state, now, temp_until)
        yield event.plain_result(f"静默提醒预览：\n——\n{text}\n——")

    # -- 管理员临时控制 ----------------------------------------------------

    @staticmethod
    def _command_arg(event: AstrMessageEvent) -> str:
        text = str(getattr(event, "message_str", "") or "").strip()
        parts = text.split(maxsplit=1)
        return parts[1].strip() if len(parts) > 1 else ""

    def _admin_command_rejection(self, event: AstrMessageEvent) -> str | None:
        if not self._is_bot_admin(event):
            return "feedback_admin_only"
        if not self._group_id(event):
            return "feedback_group_only"
        return None

    def _set_temp_silence(
        self, event: AstrMessageEvent, duration: timedelta
    ) -> datetime:
        group_id = self._group_id(event)
        now = self._now()
        until = now + duration
        self._temp_silences[group_id] = until.timestamp()
        self._save_state()
        return until

    @filter.event_message_type(
        filter.EventMessageType.ALL,
        priority=1000001,
    )
    async def natural_silence_trigger(self, event: AstrMessageEvent):
        """（管理员，@bot）从自然语言中识别“安静 / 闭嘴 + 时长”。"""

        if not self._bool_opt("natural_silence_enabled"):
            return
        if not self._is_bot_admin(event):
            return
        if not self._is_at_bot(event):
            return
        group_id = self._group_id(event)
        if not group_id:
            return
        keywords = self._list_opt("natural_silence_keywords")
        text = str(getattr(event, "message_str", "") or "")
        lowered = text.lower()
        if not keywords or not any(keyword.lower() in lowered for keyword in keywords):
            return
        duration = parse_natural_duration(text)
        if duration is None:
            return
        until = self._set_temp_silence(event, duration)
        event.set_extra("_quiet_hours_allow_result", True)
        event.stop_event()
        yield event.plain_result(
            self._render_feedback(
                "feedback_silence_on",
                duration=format_duration(duration.total_seconds()),
                until=format_moment(until, self._now()),
                remaining=format_hhmm(duration.total_seconds()),
            )
        )

    @filter.command("豁免")
    async def cmd_exempt(self, event: AstrMessageEvent):
        """（管理员，群聊）为当前群临时豁免静默。"""

        event.set_extra("_quiet_hours_allow_result", True)
        rejection = self._admin_command_rejection(event)
        if rejection is not None:
            yield event.plain_result(self._render_feedback(rejection))
            return
        group_id = self._group_id(event)
        if self._temp_silence_until(event) is not None:
            yield event.plain_result(self._render_feedback("feedback_exempt_blocked"))
            return
        self._exempt_groups.add(group_id)
        self._save_state()
        yield event.plain_result(self._render_feedback("feedback_exempt_on"))

    @filter.command("解除豁免")
    async def cmd_unexempt(self, event: AstrMessageEvent):
        """（管理员，群聊）解除当前群的临时静默豁免。"""

        event.set_extra("_quiet_hours_allow_result", True)
        rejection = self._admin_command_rejection(event)
        if rejection is not None:
            yield event.plain_result(self._render_feedback(rejection))
            return
        group_id = self._group_id(event)
        if group_id not in self._exempt_groups:
            yield event.plain_result(self._render_feedback("feedback_exempt_none"))
            return
        self._exempt_groups.discard(group_id)
        self._save_state()
        yield event.plain_result(self._render_feedback("feedback_exempt_off"))

    @filter.command("静默")
    async def cmd_temp_silence(self, event: AstrMessageEvent):
        """（管理员，群聊）为当前群设置一次性单独静默，例如 /静默 30m。"""

        event.set_extra("_quiet_hours_allow_result", True)
        rejection = self._admin_command_rejection(event)
        if rejection is not None:
            yield event.plain_result(self._render_feedback(rejection))
            return
        raw = self._command_arg(event)
        if not raw:
            yield event.plain_result(self._render_feedback("feedback_silence_usage"))
            return
        duration = parse_duration(raw)
        if duration is None:
            yield event.plain_result(self._render_feedback("feedback_silence_invalid"))
            return
        now = self._now()
        until = self._set_temp_silence(event, duration)
        yield event.plain_result(
            self._render_feedback(
                "feedback_silence_on",
                duration=format_duration(duration.total_seconds()),
                until=format_moment(until, now),
                remaining=format_hhmm(duration.total_seconds()),
            )
        )

    @filter.command("解除静默")
    async def cmd_clear_temp_silence(self, event: AstrMessageEvent):
        """（管理员，群聊）只解除当前群的单独静默，不影响定时静默。"""

        event.set_extra("_quiet_hours_allow_result", True)
        rejection = self._admin_command_rejection(event)
        if rejection is not None:
            yield event.plain_result(self._render_feedback(rejection))
            return
        group_id = self._group_id(event)
        if group_id not in self._temp_silences:
            yield event.plain_result(self._render_feedback("feedback_silence_none"))
            return
        self._temp_silences.pop(group_id, None)
        self._save_state()
        yield event.plain_result(self._render_feedback("feedback_silence_off"))

    async def terminate(self) -> None:
        task = self._holiday_refresh_task
        if task is not None and not task.done():
            task.cancel()
        logger.info(f"{LOG_PREFIX} 插件已卸载")


class _QuietStatusServiceImpl:
    def __init__(self, plugin: "QuietHoursPlugin") -> None:
        self._plugin = plugin

    async def is_quiet_for_target(
        self, target_umo: str, caller_actor_id: str = ""
    ) -> dict[str, Any]:
        return self._plugin.query_target_status(target_umo, caller_actor_id)

    async def summary(self) -> dict[str, Any]:
        enabled, mode, schemes, scope, _ctx = self._plugin._config_snapshot()
        probe = self._plugin.query_target_status("napcat:FriendMessage:__summary_probe__", "")
        return {
            "enabled": enabled,
            "block_mode": mode,
            "scope": scope,
            "schemes": len([s for s in schemes if s.enabled]),
            "exempt_groups": sorted(self._plugin._exempt_groups),
            "temp_silences": len(self._plugin._temp_silences),
            "holidays_loaded": len(self._plugin._holidays),
            "nocturnal_curfew_active": bool(probe.get("is_nocturnal_curfew", False)),
        }
