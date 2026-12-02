"""Unit tests for :mod:`forge.agent.loop` — the real Pydantic AI turn handler.

ADR-001 §1-4: the loop drives ``agent.iter()`` as the harness
:data:`~forge.harness.runner.TurnHandler`. It streams model nodes into
:mod:`forge.entities.events`, yields the ``MODEL_REQUEST`` / ``WOULD_STOP`` boundaries the
:class:`~forge.harness.runner.Runner` expects, drains steering into ``message_history``
before each model request, and carries ``message_history`` across turns. Task 005 adds the
deferred-tool legs: when a leg resolves to ``DeferredToolRequests`` the loop emits
``PermissionRequested``, resolves each gated call through the gate + the async resolver,
builds ``DeferredToolResults`` (approve / ``ToolDenied``), drains steering at the resume
boundary, and resumes until the output is a plain ``str``.

No network: every test runs the agent against ``TestModel`` / ``FunctionModel`` and asserts
on the events the loop emitted and the boundaries it yielded. The agent is built once with a
dummy key and the model is swapped per test via ``agent.override(model=...)``.
"""

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic import SecretStr
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from support.noop_helper import register_noop

from forge.agent.deps import AgentDeps, PermissionResolver, UserQuestionResolver
from forge.agent.factory import build_agent
from forge.agent.loop import AgentTurnHandler
from forge.entities import events
from forge.entities.permissions import PermissionDecision, PermissionRequest
from forge.harness.runner import Boundary, Runner, TurnContext
from forge.permissions.gate import PermissionGate
from forge.tools.askuser import NoInteractiveUserError
from forge.tui.app import InputIntent


async def _deny_resolver(request: PermissionRequest) -> PermissionDecision:
    """Default resolver for tests that don't exercise the gate: always deny."""
    return PermissionDecision.deny(reason="test default deny")


async def _no_user_resolver(question: str) -> str:
    """Default ask_user resolver for tests that don't exercise it: raise (no interactive user)."""
    raise NoInteractiveUserError("no interactive user in this test")


def _deps(
    emit,
    *,
    resolve_permission: PermissionResolver = _deny_resolver,
    resolve_user_question: UserQuestionResolver = _no_user_resolver,
) -> AgentDeps:
    """Build AgentDeps with the task-005 gate + resolvers wired (defaults to deny / no user)."""
    return AgentDeps(
        cwd=Path("."),
        emit=emit,
        gate=PermissionGate(),
        resolve_permission=resolve_permission,
        resolve_user_question=resolve_user_question,
    )


@pytest.fixture
def agent(mocker):
    """A real `forge` agent built with a dummy key (never used: tests override the model)."""
    mocker.patch("forge.agent.factory.settings.gemini_api_key", SecretStr("test-key"), create=False)
    return build_agent()


@pytest.fixture
def gated_agent(agent):
    """The production agent plus the TEST-ONLY gated ``noop`` (support.noop_helper.register_noop).

    The permission/loop tests drive a minimal gated flow with the scaffolding ``noop`` tool,
    which is intentionally NOT in the production registry (task 016) and lives under
    ``tests/support``. Registering it here on the test agent keeps those tests independent of the
    production tool set.
    """
    register_noop(agent)
    return agent


def _stream_words(*words: str):
    """A FunctionModel stream that yields ``words`` as successive text deltas, then stops."""

    async def stream_function(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        for word in words:
            yield word

    return stream_function


def _drive_collecting(handler: AgentTurnHandler, ctx: TurnContext):
    """Drive a handler generator to completion, collecting the boundaries it yields.

    Mimics the runner: always drains nothing (sends ``[]`` back) at each boundary.
    """

    async def _run() -> list[Boundary]:
        boundaries: list[Boundary] = []
        agen = handler(ctx)
        boundary = await agen.asend(None)
        while True:
            boundaries.append(boundary)
            try:
                boundary = await agen.asend([])
            except StopAsyncIteration:
                break
        await agen.aclose()
        return boundaries

    return _run


def _ctx(turn_id: int, prompt: str, sink: list[events.Event]) -> TurnContext:
    return TurnContext(turn_id, prompt, sink.append)


async def test_streamed_text_becomes_assistant_text_deltas(agent):
    emitted: list[events.Event] = []
    handler = AgentTurnHandler(agent, deps=_deps(emitted.append))

    with agent.override(model=FunctionModel(stream_function=_stream_words("Hello, ", "world"))):
        boundaries = await _drive_collecting(handler, _ctx(0, "hi", emitted))()

    text = "".join(e.text for e in emitted if isinstance(e, events.AssistantTextDelta))
    assert text == "Hello, world"
    # The loop hits a model-request boundary and then a would-stop boundary.
    assert Boundary.MODEL_REQUEST in boundaries
    assert boundaries[-1] is Boundary.WOULD_STOP


async def test_first_boundary_is_model_request(agent):
    emitted: list[events.Event] = []
    handler = AgentTurnHandler(agent, deps=_deps(emitted.append))

    with agent.override(model=TestModel(call_tools=[], custom_output_text="ok")):
        boundaries = await _drive_collecting(handler, _ctx(0, "hi", emitted))()

    assert boundaries[0] is Boundary.MODEL_REQUEST


async def test_message_history_carries_across_turns(agent):
    emitted: list[events.Event] = []
    handler = AgentTurnHandler(agent, deps=_deps(emitted.append))

    with agent.override(model=TestModel(call_tools=[], custom_output_text="first")):
        await _drive_collecting(handler, _ctx(0, "turn one", emitted))()
    after_first = len(handler.message_history)
    assert after_first > 0  # the first turn populated history

    with agent.override(model=TestModel(call_tools=[], custom_output_text="second")):
        await _drive_collecting(handler, _ctx(1, "turn two", emitted))()

    # The second turn appended to the *same* history rather than starting fresh.
    assert len(handler.message_history) > after_first
    # The very first message is still the first turn's user prompt.
    first_request = handler.message_history[0]
    assert isinstance(first_request, ModelRequest)
    assert any("turn one" in str(getattr(p, "content", "")) for p in first_request.parts)


async def test_steering_is_appended_before_the_model_request(agent):
    """ADR-001 §4: steering drained at the model-request boundary lands in the history.

    The handler receives the drained steering messages back from the runner *at* the
    model-request boundary and must append them as user messages to ``message_history``
    before issuing the request, so the model sees them on this leg.
    """
    emitted: list[events.Event] = []
    handler = AgentTurnHandler(agent, deps=_deps(emitted.append))

    captured: list[list[ModelMessage]] = []

    async def capturing_stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        captured.append(list(messages))
        yield "done"

    async def _run() -> None:
        agen = handler(_ctx(0, "please do X", emitted))
        boundary = await agen.asend(None)
        assert boundary is Boundary.MODEL_REQUEST
        # The runner injects steering at the model-request boundary, then drains nothing
        # at the remaining boundaries until the handler finishes.
        with contextlib.suppress(StopAsyncIteration):
            await agen.asend(["actually do Y"])
            while True:
                await agen.asend([])
        await agen.aclose()

    with agent.override(model=FunctionModel(stream_function=capturing_stream)):
        await _run()

    # The steering message reached the model on the request it preceded.
    flat = " ".join(
        str(getattr(p, "content", "")) for msgs in captured for m in msgs for p in m.parts
    )
    assert "actually do Y" in flat


async def test_handler_plugs_into_the_runner_end_to_end(agent):
    """The handler is a real TurnHandler: the Runner can drive it to completion."""
    emitted: list[events.Event] = []
    handler = AgentTurnHandler(agent, deps=_deps(emitted.append))

    with agent.override(model=TestModel(call_tools=[], custom_output_text="all good")):
        runner = Runner(handler, on_event=emitted.append)
        await runner.submit("hello", InputIntent.STEER)
        await runner.wait_idle()

    kinds = [e.kind for e in emitted]
    assert kinds[0] == "turn_started"
    assert kinds[-1] == "turn_finished"
    assert "assistant_text_delta" in kinds


async def test_model_error_propagates_so_runner_surfaces_it(agent, mocker):
    """A model failure must raise out of the handler so the Runner emits an AgentError."""
    emitted: list[events.Event] = []
    handler = AgentTurnHandler(agent, deps=_deps(emitted.append))

    async def boom_stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        raise RuntimeError("model exploded")
        yield ""  # pragma: no cover - generator marker

    with agent.override(model=FunctionModel(stream_function=boom_stream)):
        runner = Runner(handler, on_event=emitted.append)
        await runner.submit("hello", InputIntent.STEER)
        await runner.wait_idle()

    errors = [e for e in emitted if isinstance(e, events.AgentError)]
    assert errors and "model exploded" in errors[-1].message


async def test_thinking_deltas_become_thinking_events(agent):
    """A model that emits thinking content streams ThinkingDelta events, kept separate."""
    from pydantic_ai.models.function import DeltaThinkingPart

    emitted: list[events.Event] = []
    handler = AgentTurnHandler(agent, deps=_deps(emitted.append))

    async def thinking_stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[object]:
        yield {0: DeltaThinkingPart(content="let me think")}
        yield "the answer"

    with agent.override(model=FunctionModel(stream_function=thinking_stream)):
        await _drive_collecting(handler, _ctx(0, "hi", emitted))()

    thinking = "".join(e.text for e in emitted if isinstance(e, events.ThinkingDelta))
    answer = "".join(e.text for e in emitted if isinstance(e, events.AssistantTextDelta))
    assert "let me think" in thinking
    assert "the answer" in answer


# --- task 016: tool-call panels (ToolCallStarted / ToolResult) emitted from the loop --------


async def test_tool_call_emits_started_and_result_events_and_renders_a_panel(agent):
    """ADR-001 §6: a tool-calling turn emits ToolCallStarted + ToolResult and renders a panel.

    A non-gated tool call streams through the call-tools node; the loop must emit a
    ``ToolCallStarted`` (name + args summary) when the call begins and a ``ToolResult`` (the
    tool's output) when it returns, so the live REPL renders a tool panel on completion. The
    rendered ``ToolResult`` is the bordered Rich panel the user actually sees.
    """
    from rich.console import Console
    from rich.panel import Panel

    from forge.tui.render import render_event

    @agent.tool_plain
    def echo_tool(text: str) -> str:
        return f"echo: {text}"

    emitted: list[events.Event] = []
    handler = AgentTurnHandler(agent, deps=_deps(emitted.append))

    with agent.override(model=TestModel(call_tools=["echo_tool"], custom_output_text="done")):
        await _drive_collecting(handler, _ctx(0, "use the tool", emitted))()

    started = [e for e in emitted if isinstance(e, events.ToolCallStarted)]
    results = [e for e in emitted if isinstance(e, events.ToolResult)]
    assert len(started) == 1, "the tool call must be announced exactly once"
    assert started[0].name == "echo_tool"
    assert "text" in started[0].args  # the args summary carries the call arguments
    assert len(results) == 1, "the tool result must be emitted exactly once"
    assert results[0].name == "echo_tool"
    assert results[0].ok is True
    assert "echo:" in results[0].output
    # The started and result events correlate by tool_call_id.
    assert started[0].tool_call_id == results[0].tool_call_id

    # The ToolResult renders as the bordered Rich panel the user sees in the REPL.
    panel = render_event(results[0])
    assert isinstance(panel, Panel)
    buf = Console(width=80, file=__import__("io").StringIO())
    buf.print(panel)
    rendered = buf.file.getvalue()
    assert "echo_tool" in rendered  # the panel title names the tool
    assert "echo:" in rendered  # the panel body carries the tool output


async def test_gated_tool_is_announced_once_across_the_deferred_resume(gated_agent):
    """A gated call is replayed on the resume leg, but ToolCallStarted is emitted only once.

    The deferred-pause leg streams the call event; the approved resume leg streams it again
    plus the result. The loop dedupes the started event per ``tool_call_id`` so the user sees a
    single announce and a single result panel (no flicker, ADR-001 §6).
    """
    emitted: list[events.Event] = []

    async def approving_resolver(request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision.allow()

    handler = AgentTurnHandler(
        gated_agent, deps=_deps(emitted.append, resolve_permission=approving_resolver)
    )

    with gated_agent.override(model=_noop_then_text(final_text="finished")):
        await _drive_collecting(handler, _ctx(0, "please noop", emitted))()

    started = [e for e in emitted if isinstance(e, events.ToolCallStarted) and e.name == "noop"]
    results = [e for e in emitted if isinstance(e, events.ToolResult) and e.name == "noop"]
    assert len(started) == 1, "a gated call must be announced exactly once across both legs"
    assert len(results) == 1, "the gated call's result lands once on the resume leg"
    assert results[0].ok is True
    assert "noop: hi" in results[0].output


# --- task 005: the permission gate via the deferred-tool flow -------------------------------


def _noop_then_text(
    final_text: str = "all done", *, captured: list[list[ModelMessage]] | None = None
):
    """A streaming FunctionModel that calls ``noop`` on the first leg, then returns text.

    The loop streams every model node, so the model must stream. First model request →
    a streamed ``noop`` tool call (which raises ``ApprovalRequired`` until the call is
    approved, so the leg resolves to ``DeferredToolRequests``). Every later request (the
    approved/denied resume leg) → streamed text, so the turn terminates. If ``captured`` is
    given, each leg's incoming messages are recorded into it (for steering/denial assertions).
    """
    state = {"calls": 0}

    async def stream_function(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[object]:
        state["calls"] += 1
        if captured is not None:
            captured.append(list(messages))
        if state["calls"] == 1:
            yield {0: DeltaToolCall(name="noop", json_args='{"text": "hi"}')}
        else:
            yield final_text

    return FunctionModel(stream_function=stream_function)


def _user_messages_seen(messages: list[ModelMessage]) -> list[str]:
    """Every user-prompt content string in a message list (for steering assertions)."""
    seen: list[str] = []
    for message in messages:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, UserPromptPart):
                    seen.append(str(part.content))
    return seen


async def test_gated_tool_pauses_and_emits_permission_requested(gated_agent):
    """ADR-001 §3: a gated call pauses the run and surfaces a PermissionRequested event."""
    emitted: list[events.Event] = []
    asked: list[PermissionRequest] = []

    async def approving_resolver(request: PermissionRequest) -> PermissionDecision:
        asked.append(request)
        return PermissionDecision.allow()

    handler = AgentTurnHandler(
        gated_agent, deps=_deps(emitted.append, resolve_permission=approving_resolver)
    )

    with gated_agent.override(model=_noop_then_text()):
        await _drive_collecting(handler, _ctx(0, "please noop", emitted))()

    perms = [e for e in emitted if isinstance(e, events.PermissionRequested)]
    assert perms, "a gated tool must emit a PermissionRequested event"
    assert perms[0].name == "noop"
    # The gate's ASK was routed to the resolver with a faithful request.
    assert asked and asked[0].tool_name == "noop"
    assert asked[0].read_only is False
    assert asked[0].tool_call_id == perms[0].tool_call_id


async def test_approval_resumes_and_executes_the_tool(gated_agent):
    """An APPROVE resumes the run; the tool executes and the turn ends with text."""
    emitted: list[events.Event] = []

    async def approving_resolver(request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision.allow()

    handler = AgentTurnHandler(
        gated_agent, deps=_deps(emitted.append, resolve_permission=approving_resolver)
    )

    with gated_agent.override(model=_noop_then_text(final_text="finished after approve")):
        await _drive_collecting(handler, _ctx(0, "please noop", emitted))()

    # The tool actually ran: its echoed return is in history as a ToolReturnPart.
    returns = [
        p.content
        for m in handler.message_history
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    ]
    assert "noop: hi" in returns
    # The turn terminated with plain assistant text (output is a str, not deferred).
    answer = "".join(e.text for e in emitted if isinstance(e, events.AssistantTextDelta))
    assert "finished after approve" in answer


async def test_denial_feeds_a_tooldenied_result_back_to_the_model(gated_agent):
    """A DENY returns a denial tool-result the model sees on the next leg (ADR-001 §3)."""
    emitted: list[events.Event] = []

    async def denying_resolver(request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision.deny(reason="nope, not allowed")

    captured: list[list[ModelMessage]] = []

    handler = AgentTurnHandler(
        gated_agent, deps=_deps(emitted.append, resolve_permission=denying_resolver)
    )

    with gated_agent.override(
        model=_noop_then_text(final_text="ok, understood", captured=captured)
    ):
        await _drive_collecting(handler, _ctx(0, "please noop", emitted))()

    # The denial message reached the model on the resume leg as a tool result.
    resume_leg = captured[-1]
    denial_returns = [
        str(p.content)
        for m in resume_leg
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    ]
    assert any("nope, not allowed" in d for d in denial_returns)
    # The tool did NOT execute: its echo is never returned.
    assert not any("noop: hi" in d for d in denial_returns)


async def test_denied_tool_emits_a_failed_result_and_renders_a_red_panel(gated_agent):
    """A DENY must surface as ToolResult(ok=False) and render the RED "(failed)" panel.

    pydantic-ai returns a gate deny as a ``ToolReturnPart`` with ``outcome == "denied"`` (content
    = the denial reason), NOT a ``RetryPromptPart``. The loop must key ``ok`` off ``outcome`` so a
    denial does not masquerade as a green success panel (events.py: "ok is False … or was
    denied"; render.py: ok=False → red "(failed)" panel). This is the regression gap the existing
    message-history-only denial test never covered.
    """
    from rich.console import Console
    from rich.panel import Panel

    from forge.tui.render import render_event

    emitted: list[events.Event] = []

    async def denying_resolver(request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision.deny(reason="nope, not allowed")

    handler = AgentTurnHandler(
        gated_agent, deps=_deps(emitted.append, resolve_permission=denying_resolver)
    )

    with gated_agent.override(model=_noop_then_text(final_text="ok, understood")):
        await _drive_collecting(handler, _ctx(0, "please noop", emitted))()

    # The denied tool emits exactly one ToolResult, and it is NOT ok.
    results = [e for e in emitted if isinstance(e, events.ToolResult) and e.name == "noop"]
    assert len(results) == 1, "the denied gated call still emits a single ToolResult"
    assert results[0].ok is False, "a denied tool must emit ToolResult(ok=False), not a success"
    # The tool body never ran, so its echo is absent from the rendered outcome.
    assert "noop: hi" not in results[0].output

    # render_event of that result is the RED "(failed)" panel the user must see for a denial.
    panel = render_event(results[0])
    assert isinstance(panel, Panel)
    assert panel.border_style == "red"  # denial → red border (not green success)
    buf = Console(width=80, file=__import__("io").StringIO())
    buf.print(panel)
    rendered = buf.file.getvalue()
    assert "noop (failed)" in rendered  # the title flags the failure, not a bare success title


async def test_steering_message_reaches_the_model_at_the_deferred_resume(gated_agent):
    """Closes task 004's carryover: steering appended at a real deferred resume is seen.

    A gated call pauses the run; before the resume leg the runner drains steering at the
    model-request boundary. That steering must be appended to history as a user message so
    the model sees it on the resume leg (ADR-001 §4).
    """
    emitted: list[events.Event] = []

    async def approving_resolver(request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision.allow()

    captured: list[list[ModelMessage]] = []

    handler = AgentTurnHandler(
        gated_agent, deps=_deps(emitted.append, resolve_permission=approving_resolver)
    )

    async def _run() -> None:
        agen = handler(_ctx(0, "please noop", emitted))
        boundary = await agen.asend(None)
        # Leg 1: model-request boundary, drains nothing, runs the gated leg (pauses).
        assert boundary is Boundary.MODEL_REQUEST
        # The deferred resume goes back through a MODEL_REQUEST boundary; inject steering
        # there, exactly as the runner would after draining its steering queue.
        sent: list[str] = []
        with contextlib.suppress(StopAsyncIteration):
            while True:
                boundary = await agen.asend(sent)
                sent = ["STEER-AT-RESUME-123"] if boundary is Boundary.MODEL_REQUEST else []
        await agen.aclose()

    with gated_agent.override(model=_noop_then_text(final_text="done", captured=captured)):
        await _run()

    # The steering message reached the model on the resume leg (the second model request).
    assert len(captured) >= 2, "expected a resume leg after the deferred pause"
    resume_user_messages = _user_messages_seen(captured[-1])
    assert any("STEER-AT-RESUME-123" in m for m in resume_user_messages)


async def test_single_flight_lock_spans_the_whole_multi_leg_deferred_turn(gated_agent):
    """ADR-001 §4: the single-flight lock spans the full deferred (multi-leg) turn.

    Driven through the *real* Runner: a gated tool makes the turn fragment into a request
    leg + a deferred resume leg. While the turn is in flight a second submit must enqueue
    (steering), never start a parallel turn; the lock holds until the resume leg finishes.
    """
    emitted: list[events.Event] = []

    async def approving_resolver(request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision.allow()

    handler = AgentTurnHandler(
        gated_agent, deps=_deps(emitted.append, resolve_permission=approving_resolver)
    )

    with gated_agent.override(model=_noop_then_text(final_text="multi-leg done")):
        runner = Runner(handler, on_event=emitted.append)
        await runner.submit("please noop", InputIntent.STEER)
        # Exactly one turn in flight across the whole multi-leg (deferred) turn.
        assert runner.active_turns == 1
        await runner.wait_idle()

    kinds = [e.kind for e in emitted]
    assert kinds[0] == "turn_started"
    assert "permission_requested" in kinds
    assert kinds[-1] == "turn_finished"
    answer = "".join(e.text for e in emitted if isinstance(e, events.AssistantTextDelta))
    assert "multi-leg done" in answer


# --- task 011: the blocking ask_user tool (NOT gated; rides the decision channel) -----------


def _ask_user_then_text(
    question: str, final_text: str = "thanks", *, captured: list[list[ModelMessage]] | None = None
):
    """A streaming FunctionModel that calls ``ask_user`` on the first leg, then returns text.

    First model request → a streamed ``ask_user`` tool call with ``question``. Unlike ``noop``,
    ``ask_user`` is NOT gated (it never raises ``ApprovalRequired``); it blocks the run inside
    the tool body on ``ctx.deps.resolve_user_question`` and returns the human's answer as the
    tool result. Every later request → streamed ``final_text`` so the turn terminates. If
    ``captured`` is given, each leg's incoming messages are recorded (to inspect the tool result).
    """
    state = {"calls": 0}

    async def stream_function(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[object]:
        state["calls"] += 1
        if captured is not None:
            captured.append(list(messages))
        if state["calls"] == 1:
            yield {0: DeltaToolCall(name="ask_user", json_args=f'{{"question": "{question}"}}')}
        else:
            yield final_text

    return FunctionModel(stream_function=stream_function)


async def test_ask_user_answer_reaches_the_model_as_the_tool_result(agent):
    """ADR-001 §2,7: a forced ask_user call surfaces the question and the typed answer.

    A fake ``resolve_user_question`` supplies the answer; it must (a) be emitted as an
    ``AskUserRequested`` event so the TUI renders the question, and (b) come back to the model
    as the ``ask_user`` tool result on the next leg. ask_user is NOT gated, so there is no
    ``PermissionRequested`` event for it.
    """
    emitted: list[events.Event] = []
    asked: list[str] = []

    async def answering_resolver(question: str) -> str:
        asked.append(question)
        return "use the staging database"

    captured: list[list[ModelMessage]] = []
    handler = AgentTurnHandler(
        agent, deps=_deps(emitted.append, resolve_user_question=answering_resolver)
    )

    model = _ask_user_then_text("which database?", final_text="ok", captured=captured)
    with agent.override(model=model):
        await _drive_collecting(handler, _ctx(0, "set up the db", emitted))()

    # The question was surfaced to the TUI as an AskUserRequested event.
    asks = [e for e in emitted if isinstance(e, events.AskUserRequested)]
    assert asks and asks[0].question == "which database?"
    assert asked == ["which database?"]  # the tool routed the question to the resolver

    # ask_user is NOT gated: no PermissionRequested event was emitted for it.
    assert not [e for e in emitted if isinstance(e, events.PermissionRequested)]

    # The typed answer reached the model as the ask_user tool result on the resume leg.
    resume_leg = captured[-1]
    returns = [
        str(part.content)
        for message in resume_leg
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]
    assert any("use the staging database" in r for r in returns)


async def test_ask_user_model_retries_headless_and_the_turn_still_finishes(agent):
    """Headless (no interactive user): ask_user ModelRetries, the model recovers, turn ends.

    With the headless resolver the tool raises a ``ModelRetry`` ("no interactive user");
    Pydantic AI feeds that back to the model, which then answers with plain text. The turn must
    finish cleanly (never hang) — the headless-safety guarantee.
    """
    emitted: list[events.Event] = []

    async def headless_resolver(question: str) -> str:
        raise NoInteractiveUserError("no interactive user is attached")

    handler = AgentTurnHandler(
        agent, deps=_deps(emitted.append, resolve_user_question=headless_resolver)
    )

    model = _ask_user_then_text("are you there?", final_text="proceeding without you")
    with agent.override(model=model):
        runner = Runner(handler, on_event=emitted.append)
        await runner.submit("do the thing", InputIntent.STEER)
        await runner.wait_idle()

    kinds = [e.kind for e in emitted]
    assert kinds[0] == "turn_started"
    assert kinds[-1] == "turn_finished"  # the turn finished, no hang
    answer = "".join(e.text for e in emitted if isinstance(e, events.AssistantTextDelta))
    assert "proceeding without you" in answer


# --- task 014: session-log persistence (append each turn's new messages) --------------------


async def test_handler_persists_each_turn_to_the_session_log(agent, tmp_path):
    """ADR-001 §9: when a SessionLog is wired, each turn appends its new messages.

    The handler is given a real :class:`~forge.context.session_log.SessionLog`; after a turn
    finishes, the session file must carry that turn's messages so a later ``--resume`` replays
    them. Two turns produce a replay equal to the handler's accumulated ``message_history``.
    """
    from uuid import UUID

    from forge.context import session_log
    from forge.context.session_log import SessionLog

    emitted: list[events.Event] = []
    log = SessionLog.create(
        tmp_path,
        cwd=tmp_path,
        now=__import__("datetime").datetime(2026, 6, 19, 12, 0, tzinfo=__import__("datetime").UTC),
        session_id=UUID("00000000-0000-0000-0000-0000000000aa"),
    )
    handler = AgentTurnHandler(agent, deps=_deps(emitted.append), session_log=log)

    with agent.override(model=TestModel(call_tools=[], custom_output_text="first")):
        await _drive_collecting(handler, _ctx(0, "turn one", emitted))()
    with agent.override(model=TestModel(call_tools=[], custom_output_text="second")):
        await _drive_collecting(handler, _ctx(1, "turn two", emitted))()

    # The replayed history equals what the handler accumulated across both turns.
    replayed = session_log.load(log.path)
    assert replayed == handler.message_history


async def test_handler_works_without_a_session_log(agent):
    """The session log is optional: with none wired, the handler runs unchanged (no crash)."""
    emitted: list[events.Event] = []
    handler = AgentTurnHandler(agent, deps=_deps(emitted.append))  # no session_log

    with agent.override(model=TestModel(call_tools=[], custom_output_text="ok")):
        await _drive_collecting(handler, _ctx(0, "hi", emitted))()

    assert handler.message_history  # the turn still populated history


async def test_session_log_persists_only_new_messages_per_turn(agent, tmp_path):
    """Each appended batch is that turn's *new* messages, not the whole history re-dumped.

    The file is append-only and a turn's line carries only the messages added on that turn, so
    the second turn's batch does not contain the first turn's user prompt.
    """
    import json
    from uuid import UUID

    from forge.context.session_log import SessionLog

    emitted: list[events.Event] = []
    log = SessionLog.create(
        tmp_path,
        cwd=tmp_path,
        now=__import__("datetime").datetime(2026, 6, 19, 12, 0, tzinfo=__import__("datetime").UTC),
        session_id=UUID("00000000-0000-0000-0000-0000000000bb"),
    )
    handler = AgentTurnHandler(agent, deps=_deps(emitted.append), session_log=log)

    with agent.override(model=TestModel(call_tools=[], custom_output_text="one")):
        await _drive_collecting(handler, _ctx(0, "ALPHA-PROMPT", emitted))()
    with agent.override(model=TestModel(call_tools=[], custom_output_text="two")):
        await _drive_collecting(handler, _ctx(1, "BETA-PROMPT", emitted))()

    lines = [ln for ln in log.path.read_text(encoding="utf-8").splitlines() if ln]
    assert len(lines) == 3  # header + two turn batches
    second_turn_raw = json.dumps(json.loads(lines[2]))
    assert "BETA-PROMPT" in second_turn_raw
    assert "ALPHA-PROMPT" not in second_turn_raw  # only this turn's new messages


# --- automatic continuation on transient 503 / rate-limit errors ----------------------------


async def test_retries_503_automatically_and_completes_turn(agent):
    """A 503 ModelUnavailableError retries automatically without dropping back to the prompt."""
    from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError

    emitted: list[events.Event] = []
    handler = AgentTurnHandler(
        agent, deps=_deps(emitted.append), max_retries=3, retry_initial_delay_s=0.0
    )

    calls = 0

    async def flaky_stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ModelHTTPError.for_category(
                ModelUnavailableError, status_code=503, model_name="gemini", body="overloaded"
            )
        yield "recovered answer"

    with agent.override(model=FunctionModel(stream_function=flaky_stream)):
        runner = Runner(handler, on_event=emitted.append)
        await runner.submit("hello", InputIntent.STEER)
        await runner.wait_idle()

    assert calls == 2
    assert not [e for e in emitted if isinstance(e, events.AgentError)]
    notices = [e for e in emitted if isinstance(e, events.ModelRetryNotice)]
    assert len(notices) == 1
    assert notices[0].attempt == 1
    assert "503" in notices[0].reason
    answer = "".join(e.text for e in emitted if isinstance(e, events.AssistantTextDelta))
    assert answer == "recovered answer"
    finished = [e for e in emitted if isinstance(e, events.TurnFinished)]
    assert finished and finished[-1].aborted is False


async def test_retries_rate_limit_429_and_honors_retry_after(agent, mocker):
    """A 429 ModelRateLimitError retries automatically and honors ``retry_after``."""
    from pydantic_ai.exceptions import ModelHTTPError, ModelRateLimitError

    emitted: list[events.Event] = []
    handler = AgentTurnHandler(
        agent,
        deps=_deps(emitted.append),
        max_retries=2,
        retry_initial_delay_s=1.0,
        retry_max_delay_s=30.0,
    )
    sleep_mock = mocker.patch("forge.agent.loop._sleep_until_retry", return_value=None)

    calls = 0

    async def rate_limited_stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ModelHTTPError.for_category(
                ModelRateLimitError,
                status_code=429,
                model_name="gemini",
                body="rate limit",
                retry_after=12.5,
            )
        yield "after rate limit"

    with agent.override(model=FunctionModel(stream_function=rate_limited_stream)):
        runner = Runner(handler, on_event=emitted.append)
        await runner.submit("go", InputIntent.STEER)
        await runner.wait_idle()

    assert calls == 2
    sleep_mock.assert_awaited_once()
    assert sleep_mock.call_args.args[0] == 12.5
    notices = [e for e in emitted if isinstance(e, events.ModelRetryNotice)]
    assert len(notices) == 1
    assert notices[0].delay_s == 12.5
    assert "429" in notices[0].reason
    answer = "".join(e.text for e in emitted if isinstance(e, events.AssistantTextDelta))
    assert answer == "after rate limit"


async def test_preserves_tool_calls_across_mid_leg_503_without_reexecuting(agent):
    """A mid-leg 503 after tool calls (and partial stream) resumes without re-running tools."""
    from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError

    tool_runs = 0

    @agent.tool_plain
    def read_once() -> str:
        nonlocal tool_runs
        tool_runs += 1
        return f"tool-output-{tool_runs}"

    emitted: list[events.Event] = []
    handler = AgentTurnHandler(
        agent, deps=_deps(emitted.append), max_retries=3, retry_initial_delay_s=0.0
    )

    calls = 0
    seen_last_parts: list[list[str]] = []

    async def stream_fn(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[object]:
        nonlocal calls
        calls += 1
        seen_last_parts.append([type(p).__name__ for p in messages[-1].parts])
        if calls == 1:
            yield {0: DeltaToolCall(name="read_once", json_args="{}")}
        elif calls == 2:
            yield "partial "
            raise ModelHTTPError.for_category(
                ModelUnavailableError,
                status_code=503,
                model_name="gemini",
                body="unavailable",
                in_stream=True,
            )
        else:
            yield "final after tool"

    with agent.override(model=FunctionModel(stream_function=stream_fn)):
        runner = Runner(handler, on_event=emitted.append)
        await runner.submit("run tool", InputIntent.STEER)
        await runner.wait_idle()

    assert tool_runs == 1
    assert calls == 3
    assert seen_last_parts[-1] == ["ToolReturnPart"]
    assert not [e for e in emitted if isinstance(e, events.AgentError)]
    answer = "".join(e.text for e in emitted if isinstance(e, events.AssistantTextDelta))
    assert "final after tool" in answer


async def test_deferred_resume_503_after_tool_execution_does_not_reexecute_gated_tool(
    gated_agent,
):
    """A 503 on the model request after an approved gated tool resumes without re-running it."""
    from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError

    emitted: list[events.Event] = []

    async def approving_resolver(request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision.allow()

    handler = AgentTurnHandler(
        gated_agent,
        deps=_deps(emitted.append, resolve_permission=approving_resolver),
        max_retries=2,
        retry_initial_delay_s=0.0,
    )

    calls = 0

    async def stream_fn(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[object]:
        nonlocal calls
        calls += 1
        if calls == 1:
            yield {0: DeltaToolCall(name="noop", json_args='{"text": "hi"}')}
        elif calls == 2:
            raise ModelHTTPError.for_category(
                ModelUnavailableError, status_code=503, model_name="gemini", body="unavailable"
            )
        else:
            yield "done after deferred 503"

    with gated_agent.override(model=FunctionModel(stream_function=stream_fn)):
        runner = Runner(handler, on_event=emitted.append)
        await runner.submit("please noop", InputIntent.STEER)
        await runner.wait_idle()

    assert calls == 3
    results = [e for e in emitted if isinstance(e, events.ToolResult) and e.name == "noop"]
    assert len(results) == 1
    assert results[0].ok is True
    assert not [e for e in emitted if isinstance(e, events.AgentError)]
    answer = "".join(e.text for e in emitted if isinstance(e, events.AssistantTextDelta))
    assert answer == "done after deferred 503"


async def test_exhausted_503_retries_surfaces_agent_error(agent):
    """When consecutive 503s exceed ``max_retries``, Runner surfaces AgentError."""
    from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError

    emitted: list[events.Event] = []
    handler = AgentTurnHandler(
        agent, deps=_deps(emitted.append), max_retries=2, retry_initial_delay_s=0.0
    )

    calls = 0

    async def always_503(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        nonlocal calls
        calls += 1
        raise ModelHTTPError.for_category(
            ModelUnavailableError, status_code=503, model_name="gemini", body="still down"
        )
        yield ""  # pragma: no cover - generator marker

    with agent.override(model=FunctionModel(stream_function=always_503)):
        runner = Runner(handler, on_event=emitted.append)
        await runner.submit("hello", InputIntent.STEER)
        await runner.wait_idle()

    assert calls == 3  # 1 initial attempt + 2 retries
    notices = [e for e in emitted if isinstance(e, events.ModelRetryNotice)]
    assert len(notices) == 2
    errors = [e for e in emitted if isinstance(e, events.AgentError)]
    assert errors and "503" in errors[-1].message


async def test_progress_between_503s_resets_consecutive_retry_budget(agent):
    """A successful model step resets the consecutive retry counter for later steps."""
    from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError

    @agent.tool_plain
    def step_tool() -> str:
        return "step-ok"

    emitted: list[events.Event] = []
    handler = AgentTurnHandler(
        agent, deps=_deps(emitted.append), max_retries=1, retry_initial_delay_s=0.0
    )

    calls = 0

    async def flaky_multi_step(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[object]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ModelHTTPError.for_category(
                ModelUnavailableError, status_code=503, model_name="gemini", body="blip-1"
            )
        if calls == 2:
            yield {0: DeltaToolCall(name="step_tool", json_args="{}")}
            return
        if calls == 3:
            raise ModelHTTPError.for_category(
                ModelUnavailableError, status_code=503, model_name="gemini", body="blip-2"
            )
        yield "completed both steps"

    with agent.override(model=FunctionModel(stream_function=flaky_multi_step)):
        runner = Runner(handler, on_event=emitted.append)
        await runner.submit("do two steps", InputIntent.STEER)
        await runner.wait_idle()

    assert calls == 4
    assert not [e for e in emitted if isinstance(e, events.AgentError)]
    answer = "".join(e.text for e in emitted if isinstance(e, events.AssistantTextDelta))
    assert answer == "completed both steps"


async def test_abort_during_retry_wait_stops_at_boundary(agent):
    """Pressing Esc while waiting to retry wakes the sleep and aborts cleanly."""
    import asyncio

    from pydantic_ai.exceptions import ModelHTTPError, ModelUnavailableError

    emitted: list[events.Event] = []
    retry_started = asyncio.Event()

    def sink(event: events.Event) -> None:
        emitted.append(event)
        if isinstance(event, events.ModelRetryNotice):
            retry_started.set()

    handler = AgentTurnHandler(
        agent, deps=_deps(sink), max_retries=3, retry_initial_delay_s=60.0, retry_max_delay_s=60.0
    )

    async def slow_503(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        raise ModelHTTPError.for_category(
            ModelUnavailableError, status_code=503, model_name="gemini", body="down"
        )
        yield ""  # pragma: no cover - generator marker

    with agent.override(model=FunctionModel(stream_function=slow_503)):
        runner = Runner(handler, on_event=sink)
        await runner.submit("hello", InputIntent.STEER)
        await asyncio.wait_for(retry_started.wait(), timeout=2.0)
        runner.abort()
        await asyncio.wait_for(runner.wait_idle(), timeout=2.0)

    finished = [e for e in emitted if isinstance(e, events.TurnFinished)]
    assert finished and finished[-1].aborted is True
    assert not [e for e in emitted if isinstance(e, events.AgentError)]
