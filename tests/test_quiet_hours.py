"""静默时段插件自测脚本（开发用，不参与插件运行）。

覆盖：
1. 时间段解析、静默方案解析（template_list + 旧 JSON 迁移）、法定节假日数据；
2. 多方案状态计算（并集、跨天、节假日 skip/run、下次开放/下次静默）；
3. 两种静默强度：完全关闭 / 保留上下文缓存（白名单插件）；
4. 唤醒判断、戳一戳目标、提醒冷却、回复拦截与管理员豁免；
5. 群级临时豁免、单独静默、时长解析、状态持久化和指令反馈；
6. AstrBot 加载器校验（metadata、插件类探测、配置 schema）。

运行（需要装有 astrbot 的 Python 环境）：

    python tests/test_quiet_hours.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve()
PLUGIN_DIR = HERE.parents[1]
sys.path.insert(0, str(PLUGIN_DIR.parent))

import astrbot_plugin_quiet_hours.main as qh  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
FIXED_NOW = datetime(2026, 10, 21, 10, 0, tzinfo=TZ)  # 周三，非节假日
BOT_ID = "10000"


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class _StubContext:
    """Star.__init__ 只用到这个占位对象。"""


class _FakeResult:
    def __init__(self) -> None:
        self.chain = ["原始回复"]


class FakeEvent:
    """只实现插件用到的 AstrMessageEvent 接口。"""

    def __init__(
        self,
        *,
        admin: bool = False,
        wake: bool = True,
        text: str = "在吗",
        group: str | None = "123456",
        private: bool = False,
        sender: str = "10001",
        umo: str = "test:GroupMessage:123456",
        self_id: str = BOT_ID,
        messages: list | None = None,
    ) -> None:
        self._admin = admin
        self._group = group
        self._private = private
        self._sender = sender
        self._self_id = self_id
        self._messages = messages or []
        self.is_at_or_wake_command = wake
        self.is_wake = wake
        self.message_str = text
        self.unified_msg_origin = umo
        self.sent: list = []
        self.stopped = False
        self.extras: dict = {}
        self.result = None

    def get_messages(self):
        return self._messages

    def is_admin(self) -> bool:
        return self._admin

    def get_group_id(self):
        return self._group

    def is_private_chat(self) -> bool:
        return self._private

    def get_sender_id(self) -> str:
        return self._sender

    def get_self_id(self) -> str:
        return self._self_id

    def is_wake_up(self) -> bool:
        return self.is_wake

    async def send(self, chain) -> None:
        self.sent.append(chain)

    def stop_event(self) -> None:
        self.stopped = True

    def set_extra(self, key, value) -> None:
        self.extras[key] = value

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def set_result(self, result) -> None:
        self.result = result

    def get_result(self):
        return self.result

    def plain_result(self, text):
        return ("plain", text)

    def sent_texts(self) -> list[str]:
        texts = []
        for chain in self.sent:
            for component in getattr(chain, "chain", []) or []:
                text = getattr(component, "text", None)
                if text:
                    texts.append(text)
        return texts


def make_plugin(overrides: dict | None = None):
    plugin = object.__new__(qh.QuietHoursPlugin)
    overrides = dict(overrides or {})
    # 测试仍用旧版 fixture 传时段；转换成当前 template_list 方案
    legacy_windows = overrides.pop("time_windows", None)
    legacy_days = overrides.pop("active_weekdays", None)
    if legacy_windows is not None and "schemes" not in overrides:
        overrides["schemes"] = [
            {
                "__template_key": "scheme",
                "name": "测试方案",
                "enabled": True,
                "weekdays": legacy_days or "",
                "windows": list(legacy_windows or []),
                "holidays": "skip",
            }
        ]
    # 测试默认关闭群级冷却，避免影响单用户提醒相关断言；群级冷却单独测试
    defaults = {
        **qh.DEFAULT_OPTIONS,
        "notice_group_cooldown_seconds": 0,
    }
    plugin._config = {**defaults, **overrides}
    plugin._notified = {}
    plugin._notified_group = {}
    plugin._snapshot_key = None
    plugin._snapshot_value = None
    plugin._now = lambda: FIXED_NOW
    plugin._holidays = qh.load_bundled_holidays()
    plugin._holiday_cache_path = None
    plugin._holiday_refresh_task = None
    plugin._state_path = None
    plugin._exempt_groups = set()
    plugin._temp_silences = {}
    return plugin


def fake_handler(module_path: str, name: str, fn, command: bool = False):
    filters = [qh.CommandFilter("测试指令")] if command else []
    return SimpleNamespace(
        handler_module_path=module_path,
        handler_full_name=f"{module_path}_{name}",
        handler_name=name,
        event_filters=filters,
        handler=fn,
    )


def install_fake_call_handler():
    """把 AstrBot 的 call_handler 换成直接调用处理器（仅测试）。"""

    async def _fake_call_handler(event, handler, **params):
        if False:  # pragma: no cover - 让它成为 async generator
            yield None
        await handler(event)

    qh._call_handler = _fake_call_handler


SCHEMES_JSON = json.dumps(
    [
        {
            "name": "工作日高峰",
            "weekdays": "1,2,3,4,5",
            "windows": ["09:00-12:00", "14:00-18:00"],
            "holidays": "skip",
        },
        {
            "name": "夜间宵禁",
            "weekdays": "",
            "windows": ["23:00-07:00"],
            "holidays": "run",
        },
    ],
    ensure_ascii=False,
)


# ---------------------------------------------------------------------------
# 1. 时间段 / 方案解析
# ---------------------------------------------------------------------------


def test_parse_windows() -> None:
    windows = qh.parse_windows(
        [
            "08:00-12:00",
            "14:00~18:00",
            "23:00-08:00",
            "00:00-00:00",
            "08:00 - 12:00",
            "bad-value",
            "25:00-26:00",
        ]
    )
    labels = [window.label() for window in windows]
    assert "08:00-12:00" in labels
    assert "14:00-18:00" in labels
    assert "23:00-08:00" in labels
    assert "全天" in labels
    assert len(labels) == 4, labels

    combined = qh.parse_windows("08:00-12:00, 14:00-18:00\n19:00-20:00")
    assert len(combined) == 3, [w.label() for w in combined]
    print("✅ 时段解析：", labels, "+ 单字符串多时段")


def test_parse_weekdays() -> None:
    assert qh.parse_weekdays("") == {1, 2, 3, 4, 5, 6, 7}
    assert qh.parse_weekdays("1,3,5") == {1, 3, 5}
    assert qh.parse_weekdays([4, "6"]) == {4, 6}
    assert qh.parse_weekdays("bad") == {1, 2, 3, 4, 5, 6, 7}
    print("✅ 星期解析：按 ISO 星期过滤，空值=每天")


def test_parse_schemes() -> None:
    schemes = qh.parse_schemes(SCHEMES_JSON)
    assert [scheme.name for scheme in schemes] == ["工作日高峰", "夜间宵禁"]
    assert schemes[0].weekdays == frozenset({1, 2, 3, 4, 5})
    assert schemes[0].holidays == "skip"
    assert schemes[1].weekdays == frozenset({1, 2, 3, 4, 5, 6, 7})
    assert schemes[1].holidays == "run"
    assert schemes[0].window_text() == "09:00-12:00、14:00-18:00"

    # 空方案与非法 JSON：不再回退旧版单方案
    assert qh.parse_schemes("") == []
    assert qh.parse_schemes("{not-json") == []

    # 方案里的 enabled=false 也允许保留（只是不生效）
    disabled = qh.parse_schemes(
        json.dumps([{"name": "停用", "windows": ["01:00-02:00"], "enabled": False}])
    )
    assert disabled[0].enabled is False
    print("✅ 方案解析：多方案 / template_list / 空方案 / 非法 JSON")


def test_holiday_data() -> None:
    data = qh.load_bundled_holidays()
    assert len(data) > 100, len(data)
    assert data[date(2026, 10, 1)] == ("国庆节", True)
    assert data[date(2026, 10, 10)] == ("国庆节", False)  # 调休补班
    assert data[date(2025, 1, 1)][0] == "元旦"
    assert data[date(2024, 2, 10)] == ("春节", True)
    print(f"✅ 节假日数据：内置 {len(data)} 天（含调休补班）")


def test_holiday_payload_formats() -> None:
    """自定义数据源兼容 holiday-cn 与 timor.tech 两种格式。"""

    holiday_cn = qh._holiday_entries(
        {"days": [{"date": "2026-01-01", "name": "元旦", "isOffDay": True}]}
    )
    assert holiday_cn == [(date(2026, 1, 1), "元旦", True)]

    timor = qh._holiday_entries(
        {
            "code": 0,
            "holiday": {
                "01-01": {"holiday": True, "name": "元旦", "date": "2026-01-01"},
                "10-10": {"holiday": False, "name": "国庆节后补班", "date": "2026-10-10"},
            },
        }
    )
    assert (date(2026, 1, 1), "元旦", True) in timor
    assert (date(2026, 10, 10), "国庆节后补班", False) in timor

    compact = qh._holiday_entries([["2026-01-02", "元旦", True]])
    assert compact == [(date(2026, 1, 2), "元旦", True)]
    print("✅ 节假日数据源：holiday-cn / timor.tech / 精简数组 均支持")


def test_module_root() -> None:
    """白名单插件名识别：兼容不同模块布局。"""

    root = qh.QuietHoursPlugin._module_root
    assert (
        root("data.plugins.astrbot_plugin_context_aware.main")
        == "astrbot_plugin_context_aware"
    )
    assert root("astrbot.builtin_stars.astrbot.main") == "astrbot"
    assert root("some.other.plugin_dir.main") == "plugin_dir"
    assert root("plain_plugin") == "plain_plugin"
    assert root("") == ""
    print("✅ 白名单插件名：data.plugins / 内置 / 任意布局 均可识别")


# ---------------------------------------------------------------------------
# 2. 多方案状态计算
# ---------------------------------------------------------------------------


def test_scheme_state() -> None:
    schemes = qh.parse_schemes(SCHEMES_JSON)
    holidays = qh.load_bundled_holidays()

    # 普通工作日 10:00：命中工作日高峰
    state = qh.query_scheme_state(FIXED_NOW, schemes, holidays, True)
    assert state.active and state.interval is not None
    assert state.interval[1] == datetime(2026, 10, 21, 12, 0, tzinfo=TZ)
    assert state.next_quiet is not None
    assert state.next_quiet[0] == datetime(2026, 10, 21, 14, 0, tzinfo=TZ)

    # 同一时刻的方案名
    names = qh.active_scheme_names(FIXED_NOW, schemes, holidays, True)
    assert names == ["工作日高峰"], names

    # 国庆假期 10:00：工作日高峰 skip，只剩夜间宵禁（此时未到点）
    holiday_noon = datetime(2026, 10, 1, 10, 0, tzinfo=TZ)
    state = qh.query_scheme_state(holiday_noon, schemes, holidays, True)
    assert not state.active
    assert state.next_quiet is not None and state.next_quiet[0] == datetime(
        2026, 10, 1, 23, 0, tzinfo=TZ
    )

    # 国庆假期 23:30：夜间宵禁 run，跨天到次日 07:00
    holiday_night = datetime(2026, 10, 1, 23, 30, tzinfo=TZ)
    state = qh.query_scheme_state(holiday_night, schemes, holidays, True)
    assert state.active and state.interval is not None
    assert state.interval[1] == datetime(2026, 10, 2, 7, 0, tzinfo=TZ)

    # 周六非节假日：工作日高峰不生效，夜间宵禁照常
    weekend = datetime(2026, 10, 17, 10, 0, tzinfo=TZ)
    state = qh.query_scheme_state(weekend, schemes, holidays, True)
    assert not state.active
    assert state.next_quiet is not None and state.next_quiet[0] == datetime(
        2026, 10, 17, 23, 0, tzinfo=TZ
    )

    # 关闭节假日识别后：国庆 10:00 会被当成普通周四，工作日高峰生效
    state = qh.query_scheme_state(holiday_noon, schemes, holidays, False)
    assert state.active

    # 方案并集：两个方案相邻/重叠时合并成一段
    adjacent = qh.parse_schemes(
        json.dumps(
            [
                {"name": "A", "windows": ["09:00-12:00"]},
                {"name": "B", "windows": ["11:00-14:00"]},
            ]
        )
    )
    state = qh.query_scheme_state(FIXED_NOW, adjacent, holidays, True)
    assert state.interval is not None
    assert state.interval[1] == datetime(2026, 10, 21, 14, 0, tzinfo=TZ)
    print("✅ 多方案状态：并集 / 跨天 / 节假日 skip 与 run / 关闭节假日识别")


def test_scheme_whitelist_overlay() -> None:
    # 白名单解析：列表、逗号/空白字符串、完整 UMO 都保留。
    parsed = qh.parse_schemes(
        [
            {
                "name": "全局",
                "windows": ["08:00-20:00"],
            },
            {
                "name": "会话专属",
                "windows": ["00:00-06:00"],
                "whitelist": ["123456", "aiocqhttp:FriendMessage:10001"],
            },
        ]
    )
    assert parsed[0].whitelist == frozenset()
    assert parsed[1].whitelist == frozenset(
        ["123456", "aiocqhttp:FriendMessage:10001"]
    )
    assert qh.parse_whitelist("123456, 10001\n20002") == frozenset(
        ["123456", "10001", "20002"]
    )

    global_scheme = {"name": "全局", "windows": ["08:00-20:00"]}
    session_scheme = {
        "name": "会话专属",
        "windows": ["00:00-06:00"],
        "whitelist": ["123456"],
    }
    plugin = make_plugin({"schemes": [global_scheme, session_scheme], "scope": "all"})
    night = datetime(2026, 10, 21, 3, 0, tzinfo=TZ)
    plugin._now = lambda: night

    target_event = FakeEvent(group="123456", umo="aiocqhttp:GroupMessage:123456")
    other_group = FakeEvent(group="999999", umo="aiocqhttp:GroupMessage:999999")
    target_state = plugin._quiet_now(target_event)
    assert target_state.active
    assert target_state.interval is not None
    assert target_state.interval[1] == datetime(2026, 10, 21, 6, 0, tzinfo=TZ)
    assert not plugin._quiet_now(other_group).active

    plugin._now = lambda: FIXED_NOW
    assert plugin._quiet_now(target_event).active
    assert plugin._quiet_now(other_group).active
    assert [s.name for s in qh.schemes_for_event(plugin._config_snapshot()[2], target_event, "all")] == [
        "全局",
        "会话专属",
    ]

    # 白名单可以突破全局 groups 范围，只对私聊会话生效。
    private_scheme = {
        "name": "私聊专属",
        "windows": ["00:00-06:00"],
        "whitelist": ["10001"],
    }
    groups_plugin = make_plugin({"schemes": [private_scheme], "scope": "groups"})
    private_event = FakeEvent(
        group=None,
        private=True,
        sender="10001",
        umo="aiocqhttp:FriendMessage:10001",
    )
    groups_plugin._now = lambda: night
    assert groups_plugin._in_scope(private_event)
    assert groups_plugin._quiet_now(private_event).active

    # 白名单为空时仍然严格跟随全局范围。
    empty_whitelist_private = make_plugin(
        {"schemes": [{"name": "全局", "windows": ["00:00-06:00"]}], "scope": "groups"}
    )
    assert not empty_whitelist_private._in_scope(private_event)

    print("✅ 方案白名单：空跟随全局 / 群号 / 私聊 QQ / 完整 UMO / 会话叠加")


def test_scheme_exempt_overlay() -> None:
    # 豁免名单解析：列表与完整 UMO 都保留；模式在方案内。
    parsed = qh.parse_schemes(
        [
            {
                "name": "豁免",
                "windows": ["00:00-06:00"],
                "session_filter_mode": "exempt",
                "exempt_sessions": ["123456", "aiocqhttp:FriendMessage:10001"],
            }
        ]
    )
    assert parsed[0].exempt_sessions == frozenset(
        ["123456", "aiocqhttp:FriendMessage:10001"]
    )
    assert parsed[0].filter_mode == "exempt"

    night = datetime(2026, 10, 21, 3, 0, tzinfo=TZ)
    target_event = FakeEvent(group="123456", umo="aiocqhttp:GroupMessage:123456")
    other_group = FakeEvent(group="999999", umo="aiocqhttp:GroupMessage:999999")
    private_event = FakeEvent(
        group=None,
        private=True,
        sender="10001",
        umo="aiocqhttp:FriendMessage:10001",
    )

    scheme = {
        "name": "夜间豁免",
        "windows": ["00:00-06:00"],
        "session_filter_mode": "exempt",
        "exempt_sessions": ["123456"],
    }
    plugin = make_plugin({"schemes": [scheme], "scope": "all"})
    plugin._now = lambda: night

    assert not plugin._quiet_now(target_event).active
    assert plugin._quiet_now(other_group).active
    assert plugin._quiet_now(private_event).active

    # 空豁免名单跟随全局范围：scope=groups 时私聊不进入静默。
    empty_exempt = make_plugin(
        {
            "schemes": [
                {
                    "name": "全局",
                    "windows": ["00:00-06:00"],
                    "session_filter_mode": "exempt",
                }
            ],
            "scope": "groups",
        }
    )
    empty_exempt._now = lambda: night
    assert not empty_exempt._quiet_now(private_event).active
    assert empty_exempt._quiet_now(other_group).active

    # 同一方案内两种模式互斥：只读取当前模式对应的名单。
    both_scheme = {
        "name": "双名单",
        "windows": ["00:00-06:00"],
        "whitelist": ["123456"],
        "exempt_sessions": ["999999"],
    }
    whitelist_plugin = make_plugin(
        {"schemes": [{**both_scheme, "session_filter_mode": "whitelist"}], "scope": "all"}
    )
    whitelist_plugin._now = lambda: night
    assert whitelist_plugin._quiet_now(target_event).active
    assert not whitelist_plugin._quiet_now(other_group).active

    exempt_plugin = make_plugin(
        {"schemes": [{**both_scheme, "session_filter_mode": "exempt"}], "scope": "all"}
    )
    exempt_plugin._now = lambda: night
    assert exempt_plugin._quiet_now(target_event).active
    assert not exempt_plugin._quiet_now(other_group).active

    # 不同方案可以分别使用白名单/豁免名单，互不影响。
    mixed = make_plugin(
        {
            "schemes": [
                {
                    "name": "只静默 A",
                    "windows": ["00:00-06:00"],
                    "session_filter_mode": "whitelist",
                    "whitelist": ["123456"],
                },
                {
                    "name": "豁免 B",
                    "windows": ["00:00-06:00"],
                    "session_filter_mode": "exempt",
                    "exempt_sessions": ["999999"],
                },
            ],
            "scope": "all",
        }
    )
    mixed._now = lambda: night
    assert mixed._quiet_now(target_event).active       # 命中白名单方案
    assert not mixed._quiet_now(other_group).active    # 被豁免方案排除
    third_group = FakeEvent(group="888888", umo="aiocqhttp:GroupMessage:888888")
    assert mixed._quiet_now(third_group).active        # 不在豁免名单，仍受豁免方案覆盖

    # scope=groups + exempt：豁免名单只做减法，范围外私聊不会被拉进来。
    groups_plugin = make_plugin({"schemes": [scheme], "scope": "groups"})
    groups_plugin._now = lambda: night
    assert groups_plugin._in_scope(other_group)
    assert not groups_plugin._in_scope(private_event)
    assert not groups_plugin._quiet_now(target_event).active
    assert groups_plugin._quiet_now(other_group).active
    assert not groups_plugin._quiet_now(private_event).active

    # 1.5.0 顶层 session_filter_mode 迁移到每个方案，然后删除顶层字段。
    legacy = make_plugin(
        {
            "schemes": [{"name": "旧方案", "windows": ["00:00-06:00"]}],
            "session_filter_mode": "exempt",
        }
    )
    legacy._migrate_schemes_config()
    assert "session_filter_mode" not in legacy._config
    assert legacy._config["schemes"][0]["session_filter_mode"] == "exempt"

    print("✅ 方案豁免名单：空跟随全局 / 名单内豁免 / 方案级模式互斥 / 旧全局模式迁移")


def test_format_helpers() -> None:
    today = date(2026, 10, 20)
    assert qh.format_day_label(today, today) == "今天"
    assert qh.format_day_label(today + timedelta(days=1), today) == "明天"
    assert qh.format_day_label(today + timedelta(days=2), today) == "后天"
    assert qh.format_day_label(today + timedelta(days=5), today) == "10月25日"
    assert qh.format_weekdays({1, 2, 3, 4, 5, 6, 7}) == "每天"
    assert qh.format_weekdays({1, 3}) == "周一、周三"
    moment = datetime(2026, 10, 21, 12, 0, tzinfo=TZ)
    assert qh.format_moment(moment, FIXED_NOW) == "今天 12:00"
    print("✅ 文案格式化：今天/明天/后天/日期、星期、时刻")


# ---------------------------------------------------------------------------
# 3. 触发判断 / 静默强度 / 白名单
# ---------------------------------------------------------------------------


def test_wake_detection() -> None:
    """回归：AstrBot 会给每个通过过滤器的 handler 置 is_wake=True，不能据此提醒。"""

    plugin = make_plugin({"time_windows": ["09:00-12:00"]})

    plain = FakeEvent(wake=False, sender="41004")
    plain.is_wake = True  # 模拟框架副作用
    asyncio.run(plugin.guard_message(plain))
    assert not plain.sent, "普通群消息不应触发静默提醒"
    assert plain.stopped, "静默期普通消息也不应交给其他插件"

    wake = FakeEvent(wake=True, sender="41005")
    asyncio.run(plugin.guard_message(wake))
    assert wake.stopped and len(wake.sent) == 1, (wake.stopped, wake.sent)

    full = make_plugin({"time_windows": ["09:00-12:00"], "block_mode": "full"})
    plain2 = FakeEvent(wake=False, sender="41006")
    plain2.is_wake = True
    asyncio.run(full.guard_message(plain2))
    assert plain2.stopped and not plain2.sent
    print("✅ 唤醒判断：普通消息不提醒，只有 @/唤醒词才提醒")


def test_block_modes() -> None:
    """keep_context 只跑白名单插件的被动处理器；full 一个都不跑。"""

    install_fake_call_handler()
    ran: list[str] = []

    async def _ctx_handler(event):
        ran.append("context")

    async def _meme_handler(event):
        ran.append("meme")

    async def _ctx_command(event):
        ran.append("context_command")

    context_handler = fake_handler(
        "data.plugins.astrbot_plugin_context_aware.main", "on_message", _ctx_handler
    )
    meme_handler = fake_handler(
        "data.plugins.meme_manager.main", "handle_upload_image", _meme_handler
    )
    context_command = fake_handler(
        "data.plugins.astrbot_plugin_context_aware.main",
        "cmd_short_memory",
        _ctx_command,
        command=True,
    )

    def bind(event):
        event.set_extra(
            "activated_handlers", [context_handler, meme_handler, context_command]
        )
        event.set_extra("handlers_parsed_params", {})

    plugin = make_plugin(
        {
            "time_windows": ["09:00-12:00"],
            "block_mode": "keep_context",
            "context_plugins": ["astrbot_plugin_context_aware"],
        }
    )
    event = FakeEvent(wake=False, sender="41501")
    bind(event)
    asyncio.run(plugin.guard_message(event))
    assert ran == ["context"], ran
    assert event.stopped and not event.sent
    assert event.get_extra("_quiet_hours_send_guard") is True

    ran.clear()
    full = make_plugin({"time_windows": ["09:00-12:00"], "block_mode": "full"})
    event2 = FakeEvent(wake=False, sender="41502")
    bind(event2)
    asyncio.run(full.guard_message(event2))
    assert ran == [], ran
    assert event2.stopped and not event2.sent

    ran.clear()
    wake = FakeEvent(wake=True, sender="41503")
    bind(wake)
    asyncio.run(plugin.guard_message(wake))
    assert ran == ["context"], ran
    assert wake.stopped and len(wake.sent) == 1

    print("✅ 静默强度：keep_context 仅放行白名单被动处理器；full 全部拦停")


def test_poke_targets() -> None:
    """只有戳 bot 自己才提醒；群友互戳不提醒。"""

    plugin = make_plugin(
        {"time_windows": ["09:00-12:00"], "notice_cooldown_seconds": 0}
    )

    def poke_event(target, sender="41601", wake=False):
        event = FakeEvent(wake=wake, sender=sender)
        event.message_obj = SimpleNamespace(
            raw_message={
                "post_type": "notice",
                "notice_type": "notify",
                "sub_type": "poke",
                "user_id": sender,
                "target_id": target,
            }
        )
        return event

    to_bot = poke_event(BOT_ID)
    asyncio.run(plugin.guard_message(to_bot))
    assert to_bot.stopped and len(to_bot.sent) == 1

    other = poke_event("123456", sender="41602")
    asyncio.run(plugin.guard_message(other))
    assert other.stopped and not other.sent

    missing = FakeEvent(wake=False, sender="41603")
    missing.message_obj = SimpleNamespace(
        raw_message={"post_type": "notice", "notice_type": "notify", "sub_type": "poke"}
    )
    asyncio.run(plugin.guard_message(missing))
    assert missing.stopped and not missing.sent

    admin = poke_event(BOT_ID, sender="10001")
    admin._admin = True
    asyncio.run(plugin.guard_message(admin))
    assert not admin.stopped and not admin.sent
    print("✅ 戳一戳：只响应戳 bot，群友互戳不提醒")


def test_group_cooldown() -> None:
    """群级冷却：不同群友轮流触发时，一个群只提醒一次。"""

    plugin = make_plugin(
        {
            "time_windows": ["09:00-12:00"],
            "notice_cooldown_seconds": 300,
            "notice_group_cooldown_seconds": 600,
        }
    )

    first = FakeEvent(sender="42001")
    asyncio.run(plugin.guard_message(first))
    assert first.stopped and len(first.sent) == 1

    second = FakeEvent(sender="42002")
    asyncio.run(plugin.guard_message(second))
    assert second.stopped and not second.sent

    other_group = FakeEvent(sender="42003", group="999999", umo="test:GroupMessage:999999")
    asyncio.run(plugin.guard_message(other_group))
    assert other_group.stopped and len(other_group.sent) == 1

    no_group_cd = make_plugin(
        {
            "time_windows": ["09:00-12:00"],
            "notice_cooldown_seconds": 300,
            "notice_group_cooldown_seconds": 0,
        }
    )
    a = FakeEvent(sender="43001")
    b = FakeEvent(sender="43002")
    asyncio.run(no_group_cd.guard_message(a))
    asyncio.run(no_group_cd.guard_message(b))
    assert len(a.sent) == 1 and len(b.sent) == 1
    print("✅ 群级提醒冷却：同群只提醒一次，跨群独立")


# ---------------------------------------------------------------------------
# 4. 回复拦截
# ---------------------------------------------------------------------------


def test_guard_message() -> None:
    install_fake_call_handler()
    plugin = make_plugin({"time_windows": ["09:00-12:00"]})

    event = FakeEvent()
    asyncio.run(plugin.guard_message(event))
    assert event.stopped
    texts = event.sent_texts()
    assert len(texts) == 1 and "下次开放时间" in texts[0] and "今天 12:00" in texts[0], texts

    event2 = FakeEvent()
    asyncio.run(plugin.guard_message(event2))
    assert event2.stopped and not event2.sent

    event3 = FakeEvent(sender="20002")
    asyncio.run(plugin.guard_message(event3))
    assert event3.stopped and len(event3.sent) == 1

    admin = FakeEvent(admin=True)
    asyncio.run(plugin.guard_message(admin))
    assert not admin.stopped and not admin.sent

    passive = FakeEvent(wake=False, sender="30003")
    asyncio.run(plugin.guard_message(passive))
    assert passive.stopped and not passive.sent

    async def _try_direct_send(ev):
        await ev.send("插件直发的消息")

    asyncio.run(_try_direct_send(passive))
    assert passive.sent == [], "静默期插件直接发送应被屏蔽"
    assert passive.get_extra("_quiet_hours_send_guard") is True

    async def _try_send_after_notice(ev):
        await ev.send("其他插件的直发消息")

    asyncio.run(_try_send_after_notice(event))
    assert len(event.sent) == 1, event.sent

    plugin_groups = make_plugin({"time_windows": ["09:00-12:00"], "scope": "groups"})
    private_event = FakeEvent(private=True, group=None, umo="aiocqhttp:FriendMessage:10001")
    asyncio.run(plugin_groups.guard_message(private_event))
    assert not private_event.stopped

    own = FakeEvent(text="静默状态", sender="40004")
    asyncio.run(plugin.guard_message(own))
    assert not own.stopped

    print("✅ 消息入口拦截：提醒/冷却/管理员/范围/自身指令")


def test_guard_llm_and_result() -> None:
    plugin = make_plugin({"time_windows": ["09:00-12:00"]})

    event = FakeEvent(sender="50005")
    asyncio.run(plugin.guard_llm_request(event, None))
    assert event.stopped and not event.sent
    assert event.get_extra("agent_stop_requested") is True

    admin = FakeEvent(admin=True)
    asyncio.run(plugin.guard_llm_request(admin, None))
    assert not admin.stopped

    response_event = FakeEvent(sender="52005")
    response = SimpleNamespace(
        completion_text="不该发出的回复", result_chain=SimpleNamespace(chain=["x"])
    )
    asyncio.run(plugin.guard_llm_response(response_event, response))
    assert response_event.stopped
    assert response.completion_text == "" and response.result_chain.chain == []

    result_event = FakeEvent(sender="60006")
    result_event.result = _FakeResult()
    asyncio.run(plugin.guard_result(result_event))
    assert result_event.stopped and result_event.result.chain == []

    allowed = FakeEvent(text="静默状态", sender="70007")
    allowed.set_extra("_quiet_hours_allow_result", True)
    allowed.result = _FakeResult()
    asyncio.run(plugin.guard_result(allowed))
    assert not allowed.stopped and allowed.result.chain

    admin2 = FakeEvent(admin=True)
    admin2.result = _FakeResult()
    asyncio.run(plugin.guard_result(admin2))
    assert not admin2.stopped and admin2.result.chain
    print("✅ LLM 请求/响应与发送前兜底：均生效")


async def test_commands() -> None:
    plugin = make_plugin(
        {"time_windows": ["09:00-12:00"], "block_mode": "keep_context"}
    )

    status_event = FakeEvent(sender="80008")
    results = [item async for item in plugin.cmd_status(status_event)]
    text = results[0][1]
    assert "静默" in text and "下次开放" in text and "今天 12:00" in text, text
    assert "静默强度" in text and "保留上下文/缓存" in text, text
    assert "方案「测试方案」" in text, text
    assert "保留插件：无" in text, text
    assert "法定节假日识别：开" in text, text

    # 默认配置（full）下的状态文案
    full_plugin = make_plugin({"time_windows": ["09:00-12:00"]})
    full_status = FakeEvent(sender="80009")
    results = [item async for item in full_plugin.cmd_status(full_status)]
    assert "静默强度：完全关闭" in results[0][1], results[0][1]

    denied = FakeEvent(sender="90009")
    results = [item async for item in plugin.cmd_test_notice(denied)]
    assert "管理员" in results[0][1]

    admin = FakeEvent(admin=True)
    results = [item async for item in plugin.cmd_test_notice(admin)]
    assert "静默提醒预览" in results[0][1] and "下次开放时间" in results[0][1]
    print("✅ 指令：状态查询（多方案/节假日） / 提醒预览（权限）")


def test_notice_template() -> None:
    plugin = make_plugin(
        {
            "time_windows": ["09:00-12:00"],
            "notice_message": "休息中，{next_open_day} {next_open_time}（{window}）恢复。",
        }
    )
    schemes = plugin._config_snapshot()[2]
    state = qh.query_scheme_state(FIXED_NOW, schemes, plugin._holidays, True)
    text = plugin._render_notice(state, FIXED_NOW)
    assert text == "休息中，今天 12:00（09:00-12:00）恢复。", text
    print("✅ 提醒模板占位符：", text)


def test_duration_parser() -> None:
    # /静默 只接受 d h m 顺序、单位之间单空格的格式
    cases = {
        "30m": 1800,
        "1h": 3600,
        "2h 30m": 9000,
        "3d 12h": 302400,
        "2d 1h 3m": 176580,
        "1d 12h 30m": 131400,
    }
    for raw, seconds in cases.items():
        parsed = qh.parse_duration(raw)
        assert parsed is not None and parsed.total_seconds() == seconds, (raw, parsed)
    for raw in (
        "",
        "0",
        "90",
        "1:30",
        "30分钟",
        "1.5h",
        "3d12h",
        "2h30m",
        "1h 30m 1d",
        "1d  12h",
        "1d 12h 30m 5m",
        "8d",
    ):
        assert qh.parse_duration(raw) is None, raw
    assert qh.format_hhmm(59) == "00:01"
    assert qh.format_hhmm(3600) == "01:00"
    assert qh.format_hhmm(3661) == "01:02"

    # 自然语言时长
    natural = {
        "五分钟": 300,
        "一天": 86400,
        "半小时": 1800,
        "1小时30分钟": 5400,
        "闭嘴一天": 86400,
        "安静3d12h": 302400,
        "安静 3d 12h": 302400,
    }
    for raw, seconds in natural.items():
        parsed = qh.parse_natural_duration(raw)
        assert parsed is not None and parsed.total_seconds() == seconds, (raw, parsed)
    for raw in ("安静一下", "闭嘴", ""):
        assert qh.parse_natural_duration(raw) is None, raw
    print("✅ 时长格式：/静默 单位单空格；自然语言支持中文数字与单位")


def test_temp_control() -> None:
    async def run() -> None:
        plugin = make_plugin({"time_windows": ["09:00-12:00"]})
        event = FakeEvent(admin=True, text="/静默 30m")
        result = [item async for item in plugin.cmd_temp_silence(event)]
        assert "单独静默" in result[0][1], result

        state, temp_until = plugin._effective_quiet(event)
        assert state.active and temp_until is not None
        notice = plugin._render_notice(state, FIXED_NOW, temp_until)
        assert "剩余 00:30" in notice, notice
        assert "下次开放时间" not in notice, notice  # 单独静默提醒优先

        status = [item async for item in plugin.cmd_status(event)]
        assert "单独静默中" in status[0][1], status
        preview = [item async for item in plugin.cmd_test_notice(event)]
        assert "剩余 00:30" in preview[0][1], preview

        blocked = [item async for item in plugin.cmd_exempt(event)]
        assert "无法使用豁免" in blocked[0][1], blocked

        cleared = [item async for item in plugin.cmd_clear_temp_silence(event)]
        assert "已解除" in cleared[0][1], cleared
        state, temp_until = plugin._effective_quiet(event)
        assert state.active and temp_until is None  # 定时静默仍然生效

        exempt = [item async for item in plugin.cmd_exempt(event)]
        assert "豁免" in exempt[0][1], exempt
        state, _ = plugin._effective_quiet(event)
        assert not state.active  # 群豁免优先于定时静默

        unexempt = [item async for item in plugin.cmd_unexempt(event)]
        assert "解除" in unexempt[0][1], unexempt
        state, _ = plugin._effective_quiet(event)
        assert state.active  # 解除豁免后回到定时静默

        # 单独静默过期后回到定时静默
        plugin._temp_silences["123456"] = (FIXED_NOW - timedelta(seconds=1)).timestamp()
        state, temp_until = plugin._effective_quiet(event)
        assert state.active and temp_until is None
        assert "123456" not in plugin._temp_silences

        # 非管理员 / 私聊拒绝
        denied = [item async for item in plugin.cmd_exempt(FakeEvent(admin=False))]
        assert "管理员" in denied[0][1], denied
        private = [item async for item in plugin.cmd_exempt(FakeEvent(admin=True, private=True, group=None))]
        assert "群聊" in private[0][1], private

        # 自定义反馈模板生效
        custom = make_plugin(
            {
                "time_windows": ["09:00-12:00"],
                "feedback_exempt_on": "CUSTOM-EXEMPT",
            }
        )
        custom_event = FakeEvent(admin=True)
        custom_result = [item async for item in custom.cmd_exempt(custom_event)]
        assert custom_result[0][1] == "CUSTOM-EXEMPT", custom_result

    asyncio.run(run())
    print("✅ 临时控制：单独静默优先 / 豁免互斥 / 定时静默回退 / 权限与模板")


def test_natural_silence_trigger() -> None:
    async def run() -> None:
        plugin = make_plugin({"time_windows": ["09:00-12:00"]})
        at_bot = qh.At(qq=BOT_ID)
        event = FakeEvent(
            admin=True,
            text="闭嘴一天",
            messages=[at_bot, qh.Plain("闭嘴一天")],
        )
        result = [item async for item in plugin.natural_silence_trigger(event)]
        assert result and "单独静默" in result[0][1], result
        assert event.stopped
        state, temp_until = plugin._effective_quiet(event)
        assert state.active and temp_until is not None

        # 非管理员：不触发，也不改状态
        normal_plugin = make_plugin({"time_windows": ["09:00-12:00"]})
        non_admin = FakeEvent(
            admin=False,
            text="安静五分钟",
            messages=[qh.At(qq=BOT_ID), qh.Plain("安静五分钟")],
        )
        result = [item async for item in normal_plugin.natural_silence_trigger(non_admin)]
        assert not result and "123456" not in normal_plugin._temp_silences

        # 管理员但没有 @bot：不触发
        no_at = FakeEvent(admin=True, text="安静五分钟")
        result = [item async for item in normal_plugin.natural_silence_trigger(no_at)]
        assert not result

        # 有 @bot 和关键词，但没有时长：不触发
        no_duration = FakeEvent(
            admin=True,
            text="安静一下",
            messages=[qh.At(qq=BOT_ID), qh.Plain("安静一下")],
        )
        result = [item async for item in normal_plugin.natural_silence_trigger(no_duration)]
        assert not result

        # 自定义关键词
        custom = make_plugin({"natural_silence_keywords": ["小点声"]})
        custom_event = FakeEvent(
            admin=True,
            text="小点声 半小时",
            messages=[qh.At(qq=BOT_ID), qh.Plain("小点声 半小时")],
        )
        result = [item async for item in custom.natural_silence_trigger(custom_event)]
        assert result and "单独静默" in result[0][1], result

    asyncio.run(run())
    print("✅ 自然语言触发：仅管理员 @bot；关键词可配置；非管理员不触发")


def test_state_persistence() -> None:
    import tempfile
    import time

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "quiet_hours_state.json"
        plugin = make_plugin()
        plugin._state_path = path
        plugin._exempt_groups = {"111111", "222222"}
        plugin._temp_silences = {"333333": time.time() + 600}
        plugin._save_state()

        restored = make_plugin()
        restored._state_path = path
        restored._load_state()
        assert restored._exempt_groups == {"111111", "222222"}
        assert "333333" in restored._temp_silences
    print("✅ 状态持久化：群豁免与单独静默写入/恢复")


# ---------------------------------------------------------------------------
# 5. AstrBot 加载器校验
# ---------------------------------------------------------------------------


def test_loader() -> None:
    from astrbot.core.config import AstrBotConfig
    from astrbot.core.star.star_manager import PluginManager

    metadata = PluginManager._load_plugin_metadata(str(PLUGIN_DIR))
    assert metadata is not None
    assert metadata.name == "astrbot_plugin_quiet_hours", metadata.name
    assert metadata.display_name == "静默时段", metadata.display_name
    assert metadata.version == "1.5.1", metadata.version

    classes = PluginManager._get_classes(sys.modules[qh.__name__])
    assert classes == ["QuietHoursPlugin"], classes

    schema = PluginManager._load_plugin_config_schema(str(PLUGIN_DIR / "_conf_schema.json"))
    assert isinstance(schema, dict)
    for key in (
        "schemes",
        "holiday_enabled",
        "holiday_auto_update",
        "block_mode",
        "temp_silence_notice",
        "feedback_exempt_on",
        "feedback_silence_on",
    ):
        assert key in schema, key
    assert schema["block_mode"]["default"] == "full"
    assert "session_filter_mode" not in schema
    assert schema["context_plugins"]["default"] == []
    assert schema["schemes"]["type"] == "template_list"
    assert schema["schemes"]["templates"]["scheme"]["display_item"] == "name"
    scheme_items = schema["schemes"]["templates"]["scheme"]["items"]
    assert scheme_items["windows"]["type"] == "list"
    assert scheme_items["whitelist"]["type"] == "list"
    assert scheme_items["exempt_sessions"]["type"] == "list"
    assert scheme_items["session_filter_mode"]["default"] == "whitelist"

    runtime = PLUGIN_DIR / "_test_runtime"
    runtime.mkdir(exist_ok=True)
    config_path = runtime / "cfg.json"
    if config_path.exists():
        config_path.unlink()
    try:
        config = AstrBotConfig(config_path=str(config_path), schema=schema)
        assert config.get("block_mode") == "full"
        assert config.get("context_plugins") == []
        assert config.get("holiday_enabled") is True
        assert config.get("schemes") == []
        plugin = qh.QuietHoursPlugin(_StubContext(), config)
        assert plugin._quiet_now().active is False

        config["schemes"] = (
            '[{"name":"工作日高峰","weekdays":"1,2,3,4,5",'
            '"windows":["09:00-12:00"],"holidays":"skip"}]'
        )
        migrated = qh.QuietHoursPlugin(_StubContext(), config)
        assert isinstance(config.get("schemes"), list)
        assert config["schemes"][0]["__template_key"] == "scheme"
        assert config["schemes"][0]["enabled"] is True
        assert migrated._config_snapshot()[2][0].name == "工作日高峰"
    finally:
        import shutil

        shutil.rmtree(runtime, ignore_errors=True)

    print("✅ 加载器校验：metadata / 插件类 / 配置 schema / 默认值 / 旧 schemes 迁移")


def main() -> int:
    try:
        test_parse_windows()
        test_parse_weekdays()
        test_parse_schemes()
        test_holiday_data()
        test_holiday_payload_formats()
        test_module_root()
        test_scheme_state()
        test_scheme_whitelist_overlay()
        test_scheme_exempt_overlay()
        test_format_helpers()
        test_wake_detection()
        test_block_modes()
        test_poke_targets()
        test_group_cooldown()
        test_guard_message()
        test_guard_llm_and_result()
        asyncio.run(test_commands())
        test_notice_template()
        test_duration_parser()
        test_temp_control()
        test_natural_silence_trigger()
        test_state_persistence()
        test_loader()
    except AssertionError:
        traceback.print_exc()
        return 1
    print("\n全部测试通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
