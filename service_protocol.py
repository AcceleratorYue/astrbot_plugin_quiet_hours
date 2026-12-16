"""QuietHours 官方插件间服务协议（AstrBot 4.30.4+）。"""

from __future__ import annotations

from typing import Any, Protocol

try:
    from .service_compat import service_contract
except ImportError:  # pragma: no cover
    from service_compat import service_contract  # type: ignore[no-redef]


@service_contract("quiet-status")
class QuietStatusService(Protocol):
    """供内生生活空间等插件查询精确的群/私聊定时静默、临时豁免、临时静默与宵禁状态。"""

    async def is_quiet_for_target(
        self, target_umo: str, caller_actor_id: str = ""
    ) -> dict[str, Any]:
        """查询目标会话 UMO 与可选触发者 ID 当前的静默状态详情。"""
        ...

    async def summary(self) -> dict[str, Any]:
        """返回全局静默时段配置与运行状态摘要。"""
        ...
