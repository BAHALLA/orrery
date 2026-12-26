"""MemoryPlugin — auto-saves sessions to long-term memory after the root agent runs."""

from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

logger = logging.getLogger("orrery.plugins")

#: True inside a tool call. ADK runs each call in its own task, so a value set in
#: ``before_tool_callback`` reaches the runs that call starts and nothing else.
_in_tool_call: ContextVar[bool] = ContextVar("orrery_memory_in_tool_call", default=False)


class MemoryPlugin(BasePlugin):
    """Auto-saves sessions to long-term memory after root agent completes.

    Only saves sessions with at least ``min_events`` events to avoid
    polluting memory with trivial single-turn interactions.

    An ``AgentTool`` specialist is the root of its own nested run, and since ADK
    2.14 that run holds the app's memory service. Its session is a scratch copy
    under a random id, so it is never saved: its answer is already in the
    caller's session.

    Requires a ``memory_service`` to be configured on the Runner.

    Args:
        min_events: Minimum event count before a session is worth saving.
    """

    def __init__(self, min_events: int = 4) -> None:
        super().__init__(name="memory")
        self._min_events = min_events

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> None:
        """Mark whatever this call runs as nested."""
        _in_tool_call.set(True)

    async def after_agent_callback(
        self, *, agent: BaseAgent, callback_context: CallbackContext
    ) -> None:
        """Save session to memory after the root agent finishes."""
        inv = callback_context._invocation_context  # noqa: SLF001

        # Only fire for the root agent. In ADK 2.0 inv.agent is typed
        # BaseNode | None, so guard before comparing names.
        if inv.agent is None or agent.name != inv.agent.name:
            return
        if _in_tool_call.get():
            return

        memory_service = inv.memory_service
        if memory_service is None:
            return

        session = inv.session
        if len(session.events) < self._min_events:
            logger.debug(
                "Skipping memory save for session %s (%d events < %d min)",
                session.id,
                len(session.events),
                self._min_events,
            )
            return

        await memory_service.add_session_to_memory(session)
        logger.debug(
            "Saved session %s to memory (%d events)",
            session.id,
            len(session.events),
        )
        return
