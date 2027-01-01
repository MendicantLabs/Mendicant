"""Per-task live policy center: synchronous emergency stop flag and shared scope."""

from __future__ import annotations

from typing import Any

from mendicant.agents.scope import EngagementScope


class PolicyCenter:
    """Holds mutable policy state shared with PolicyGate contexts.

    Emergency stop is a plain boolean attribute set synchronously with no await
    before any database write, satisfying the immediate-stop invariant.
    """

    def __init__(
        self,
        scope: EngagementScope | None = None,
        *,
        revision: int = 1,
        mode: str = "guided",
        always_ask_categories: list[str] | None = None,
        block_unreviewed_skills: bool = False,
    ) -> None:
        self.scope = scope if scope is not None else EngagementScope()
        self.revision = int(revision)
        self.mode = mode
        self.always_ask_categories = list(always_ask_categories or [])
        self.block_unreviewed_skills = bool(block_unreviewed_skills)
        self.emergency_stop: bool = False
        self.emergency_actor: str | None = None

    def set_emergency_stop(self, actor: str = "operator") -> None:
        self.emergency_stop = True
        self.emergency_actor = actor

    def clear_emergency_stop(self) -> None:
        self.emergency_stop = False
        self.emergency_actor = None

    def update_config(self, config: dict[str, Any] | None, *, mode: str | None = None) -> None:
        if config:
            if "always_ask_categories" in config:
                self.always_ask_categories = list(config.get("always_ask_categories") or [])
            if "block_unreviewed_skills" in config:
                self.block_unreviewed_skills = bool(config.get("block_unreviewed_skills"))
        if mode:
            self.mode = mode

    def apply_revision(self, new_scope: EngagementScope, revision: int) -> None:
        self.scope.replace(
            allowed_networks=list(new_scope.allowed_networks),
            allowed_domains=list(new_scope.allowed_domains),
            denied_targets=list(new_scope.denied_targets),
            allowed_ports=list(new_scope.allowed_ports) if new_scope.allowed_ports is not None else None,
            starts_at=new_scope.starts_at,
            ends_at=new_scope.ends_at,
        )
        self.revision = int(revision)

    def context_for(
        self,
        engagement_id: str | None,
        intent_id: str | None = None,
        *,
        chat: bool = False,
        session_id: str | None = None,
    ) -> Any:
        from mendicant.tools.policy_gate import PolicyContext

        mode = f"chat_{self.mode}" if chat and not self.mode.startswith("chat_") else self.mode
        return PolicyContext(
            engagement_id=engagement_id,
            scope=self.scope,
            mode=mode,
            always_ask_categories=list(self.always_ask_categories),
            revision=self.revision,
            emergency_stop=self.emergency_stop,
            block_unreviewed_skills=self.block_unreviewed_skills,
            intent_id=intent_id,
            # F-05: session-scoped trusted rules apply only to their session.
            session_id=session_id,
        )
