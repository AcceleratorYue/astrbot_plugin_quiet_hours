from typing import Any, Protocol

class QuietStatusService(Protocol):
    async def is_quiet_for_target(
        self, target_umo: str, caller_actor_id: str = ""
    ) -> dict[str, Any]: ...
    async def summary(self) -> dict[str, Any]: ...
