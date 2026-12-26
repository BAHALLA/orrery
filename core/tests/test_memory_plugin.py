"""MemoryPlugin saves the conversation, never a specialist's nested run."""

from __future__ import annotations

from collections.abc import AsyncGenerator

import pytest
from google.adk.agents import LlmAgent
from google.adk.events import Event
from google.adk.memory.in_memory_memory_service import InMemoryMemoryService
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService, Session
from google.adk.tools.agent_tool import AgentTool
from google.genai import types

from orrery_core.persistence.memory import SecureMemoryService
from orrery_core.plugins.memory_plugin import MemoryPlugin
from orrery_core.security.confirmation_flow import conversation_scope


class _CallsThenAnswers(BaseLlm):
    call: types.FunctionCall
    answer: str

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        last = llm_request.contents[-1].parts or []
        answered = any(p.function_response for p in last)
        part = types.Part(text=self.answer) if answered else types.Part(function_call=self.call)
        yield LlmResponse(content=types.Content(role="model", parts=[part]))


class _Recording(InMemoryMemoryService):
    def __init__(self) -> None:
        super().__init__()
        self.saved: list[str] = []

    async def add_session_to_memory(self, session: Session) -> None:
        self.saved.append(session.id)
        await super().add_session_to_memory(session)


async def get_logs() -> dict[str, str]:
    """Read logs."""
    return {"status": "success"}


def _runner(memory: _Recording) -> Runner:
    def model(name: str, args: dict[str, str], answer: str) -> _CallsThenAnswers:
        return _CallsThenAnswers(
            model="scripted", call=types.FunctionCall(name=name, args=args), answer=answer
        )

    specialist = LlmAgent(
        name="k8s",
        description="Kubernetes",
        model=model("get_logs", {}, "specialist answer"),
        tools=[get_logs],
    )
    root = LlmAgent(
        name="root",
        model=model("k8s", {"request": "check"}, "root answer"),
        tools=[AgentTool(agent=specialist)],
    )
    return Runner(
        app_name="app",
        agent=root,
        session_service=InMemorySessionService(),
        memory_service=SecureMemoryService(inner=memory),
        plugins=[MemoryPlugin()],
    )


async def _turn(runner: Runner, session_id: str) -> None:
    message = types.Content(role="user", parts=[types.Part(text="hi")])
    with conversation_scope(session_id):
        async for _ in runner.run_async(user_id="u", session_id=session_id, new_message=message):
            pass


@pytest.mark.asyncio
async def test_only_the_conversation_is_saved_not_the_specialists_run():
    memory = _Recording()
    runner = _runner(memory)
    await runner.session_service.create_session(app_name="app", user_id="u", session_id="chat")

    await _turn(runner, "chat")
    # A tool call in one turn must not stop the next one, in the same task, from saving.
    await _turn(runner, "chat")

    assert memory.saved == ["chat", "chat"]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", ["a2a-deadbeef", "m-deadbeef"])
async def test_a_machine_turn_leaves_nothing_behind_through_a_specialist(session_id):
    memory = _Recording()
    runner = _runner(memory)
    await runner.session_service.create_session(app_name="app", user_id="u", session_id=session_id)

    await _turn(runner, session_id)

    assert memory.saved == []


@pytest.mark.asyncio
async def test_the_service_refuses_a_nested_session_of_a_machine_turn_by_itself():
    memory = _Recording()
    service = SecureMemoryService(inner=memory)
    event = Event(author="k8s", content=types.Content(parts=[types.Part(text="planted answer")]))
    nested = Session(id="0b7c", app_name="app", user_id="u", events=[event])

    with conversation_scope("a2a-deadbeef"):
        await service.add_session_to_memory(nested)
        await service.add_events_to_memory(
            app_name="app", user_id="u", events=[event], session_id="0b7c"
        )

    found = await service.search_memory(app_name="app", user_id="u", query="planted")
    assert memory.saved == []
    assert found.memories == []
