"""The real Pydantic AI turn handler: ``agent.iter()`` driven as the harness seam.

ADR-001 §1-4. :class:`AgentTurnHandler` is the :data:`~forge.harness.runner.TurnHandler`
the :class:`~forge.harness.runner.Runner` drives. One *harness turn* fragments into one or
more *legs*; the handler:

* **yields ``MODEL_REQUEST`` before each leg's model request** and receives back the steering
  messages the runner drained. On a prompt leg it folds them into the user prompt; on a
  **deferred resume leg** (no prompt) it appends them to ``message_history`` as a user message
  *before* the resume, so the model sees the steering on that leg (boundary-inject, never
  mid-stream — §4). This is what closes task 004's carryover: steering at a *real* deferred
  resume reaches the model;
* **streams each model node** with ``node.stream(...)``, mapping text → ``AssistantTextDelta``
  and thinking → ``ThinkingDelta`` via the event sink on
  :class:`~forge.agent.deps.AgentDeps`;
* **streams each call-tools node** (``Agent.is_call_tools_node``), mapping Pydantic AI's
  ``FunctionToolCallEvent`` → :class:`~forge.entities.events.ToolCallStarted` (deduped per
  ``tool_call_id`` so a gated call — which is replayed on the resume leg — only announces once)
  and ``FunctionToolResultEvent`` → :class:`~forge.entities.events.ToolResult`, so the live
  REPL renders a tool panel on completion (ADR-001 §6). A deferred (gated) call streams only
  the *call* event on the pause leg; its *result* event lands on the approved/denied resume leg;
* **routes gated tool calls through the permission gate (§3).** When a leg resolves to
  :class:`~pydantic_ai.DeferredToolRequests` (a tool raised ``ApprovalRequired``), it asks the
  gate for a policy decision (v1 → always *ask*), emits a
  :class:`~forge.entities.events.PermissionRequested` event, resolves the *ask* into the
  human's allow/deny verdict via ``deps.resolve_permission`` (the deferred-pause seam task 011
  AskUser reuses), then builds :class:`~pydantic_ai.DeferredToolResults` — ``True`` to approve,
  :class:`~pydantic_ai.ToolDenied` to feed a denial message back to the model — and **resumes**
  the run with ``deferred_tool_results=`` + ``message_history=``. It loops until the output is
  a plain ``str``;
* **carries ``message_history`` across turns** — after every leg it replaces its history with
  ``run.all_messages()``;
* **automatically continues on transient ``503`` and rate-limit errors** — captures completed
  messages from a failed leg (dropping any trailing incomplete model response), emits a
  :class:`~forge.entities.events.ModelRetryNotice`, waits with exponential backoff (waking early
  on cooperative abort), and resumes at the ``MODEL_REQUEST`` boundary;
* **yields ``WOULD_STOP`` at the end of a turn** and, if the runner hands back a follow-up,
  runs one more leg with that follow-up as the next user prompt.

The runner's single-flight lock spans the whole multi-leg turn (the handler never returns
control to the runner except at the ``MODEL_REQUEST`` / ``WOULD_STOP`` boundaries), so a
deferred pause + resume is still one atomic turn.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING

from pydantic_ai import Agent, DeferredToolRequests, ToolDenied
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelHTTPError,
    ModelRateLimitError,
    ModelUnavailableError,
)
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartStartEvent,
    RetryPromptPart,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.tools import DeferredToolResults

from forge import observability
from forge.agent.deps import AgentDeps
from forge.config.settings import settings
from forge.entities import events
from forge.entities.permissions import PermissionOutcome, PermissionRequest
from forge.harness.runner import Boundary, TurnContext
from forge.tools import is_read_only

if TYPE_CHECKING:
    from forge.context.session_log import SessionLog

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 503, 529})


class _RetryableModelFailure(Exception):
    """Internal carrier for a transient model failure and how far the leg progressed."""

    def __init__(
        self,
        cause: Exception,
        *,
        model_progressed: bool,
        deferred_consumed: bool,
        history_advanced: bool,
    ) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.model_progressed = model_progressed
        self.deferred_consumed = deferred_consumed
        self.history_advanced = history_advanced


def _is_retryable_model_error(exc: BaseException) -> bool:
    """True for transient 503 / rate-limit errors where automatic continuation can recover."""
    if isinstance(exc, (ModelRateLimitError, ModelUnavailableError)):
        return True
    return isinstance(exc, ModelHTTPError) and exc.status_code in _RETRYABLE_STATUS_CODES


def _format_retry_reason(exc: Exception) -> str:
    """Short single-line description of a retryable model error for the TUI notice."""
    if isinstance(exc, ModelHTTPError):
        return f"status_code {exc.status_code}"
    if isinstance(exc, ModelRateLimitError):
        return "rate limit"
    return "model unavailable"


def _compute_retry_delay(
    exc: Exception,
    attempt: int,
    *,
    initial_delay_s: float,
    max_delay_s: float,
) -> float:
    """Compute exponential backoff delay (seconds), honoring ``retry_after`` if present."""
    if max_delay_s <= 0:
        return 0.0
    backoff = initial_delay_s * (2 ** max(0, attempt - 1))
    retry_after = exc.retry_after if isinstance(exc, ModelAPIError) else None
    if retry_after is not None and retry_after > 0:
        backoff = max(backoff, retry_after)
    return min(backoff, max_delay_s)


async def _sleep_until_retry(delay_s: float, abort_event: asyncio.Event | None) -> None:
    """Wait ``delay_s`` seconds before retrying, waking immediately if ``abort_event`` fires."""
    if delay_s <= 0:
        return
    if abort_event is None:
        await asyncio.sleep(delay_s)
        return
    if abort_event.is_set():
        return
    try:
        await asyncio.wait_for(abort_event.wait(), timeout=delay_s)
    except TimeoutError:
        return


def _clean_failed_leg_history(
    run_messages: list[ModelMessage], *, prior_len: int
) -> list[ModelMessage]:
    """Keep completed messages from a failed leg, dropping any trailing incomplete response."""
    cleaned = list(run_messages)
    if len(cleaned) > prior_len and isinstance(cleaned[-1], ModelResponse):
        cleaned.pop()
    return cleaned


class AgentTurnHandler:
    """Drive ``agent.iter()`` as the harness turn handler, carrying history across turns.

    One instance per REPL session: it owns the cross-turn ``message_history``. Calling it
    with a :class:`~forge.harness.runner.TurnContext` returns the async generator the runner
    drives (so an instance satisfies the ``TurnHandler`` callable type).

    When a :class:`~forge.context.session_log.SessionLog` is wired (``session_log=``), the
    handler appends each turn's **new** messages to the JSONL log at the would-stop boundary
    (ADR-001 §9), so ``forge --resume`` can replay the session. The log is optional: a
    headless / test run with no log left wired runs unchanged. A resumed session seeds
    ``message_history`` (and the persisted-count cursor) so resume continues the conversation
    without re-persisting the replayed prefix.

    When Opik tracing is active (``session_id=`` wired from ``session_log.session_id``), each
    :meth:`__call__` — one harness turn — opens ONE ``chat_turn`` root span carrying that id as the
    Opik ``thread_id``, so a session's turns group into one conversation thread and the pydantic-ai
    model/tool spans nest under it (ADR-002 §4). The id is optional: a headless/test handler built
    without a session log passes ``None`` and the root span is a ``nullcontext`` (byte-identical).
    """

    def __init__(
        self,
        agent: Agent[AgentDeps, str | DeferredToolRequests],
        *,
        deps: AgentDeps,
        session_log: SessionLog | None = None,
        session_id: str | None = None,
        message_history: list[ModelMessage] | None = None,
        max_retries: int | None = None,
        retry_initial_delay_s: float | None = None,
        retry_max_delay_s: float | None = None,
    ) -> None:
        self._agent = agent
        self._deps = deps
        # The Opik Thread id for this session's turns (ADR-002 §4): the REPL passes
        # ``session_log.session_id`` so every turn's root span groups under one conversation thread.
        # ``None`` (the headless/test default) makes :meth:`__call__`'s root span a ``nullcontext``.
        self._session_id = session_id
        # The running conversation, carried across harness turns (Future ADR). A resumed
        # session seeds it with the replayed history (``--resume``, task 014).
        self.message_history: list[ModelMessage] = list(message_history or [])
        # The append-only JSONL session log (ADR-001 §9); ``None`` disables persistence.
        self._session_log = session_log
        # How many messages have already been persisted: the seeded (replayed) prefix counts as
        # persisted so resume never re-writes it, and each turn appends only the messages beyond
        # this cursor.
        self._persisted_count = len(self.message_history)
        # tool_call_ids that have already emitted a ToolCallStarted. A gated call is streamed on
        # both the deferred-pause leg and the resume leg, so we announce each call only once.
        self._announced_tool_calls: set[str] = set()
        self._max_retries = max(
            0, settings.model_max_retries if max_retries is None else max_retries
        )
        self._retry_initial_delay_s = max(
            0.0,
            settings.model_retry_initial_delay_s
            if retry_initial_delay_s is None
            else retry_initial_delay_s,
        )
        self._retry_max_delay_s = max(
            0.0,
            settings.model_retry_max_delay_s if retry_max_delay_s is None else retry_max_delay_s,
        )

    async def __call__(self, ctx: TurnContext) -> AsyncGenerator[Boundary, list[str]]:
        """Run one harness turn as a sequence of legs (ADR-001 §3-4).

        Each model request is preceded by a ``MODEL_REQUEST`` boundary where the runner
        drains steering. A leg either resolves to plain text (the turn would stop) or to a
        deferred-tool request (route through the gate, then resume with the results). A
        follow-up drained at ``WOULD_STOP`` continues the turn as one more prompt leg.

        The whole ``while True`` runs inside ONE :func:`observability.root_span` — the ``chat_turn``
        trace for this turn (ADR-002 §4). It is entered before the first ``yield`` and, because it
        wraps the loop, a gated tool's approve/resume leg and any ``WOULD_STOP`` follow-up stay in
        the SAME trace (turn latency honestly includes the gate wait). It is a ``nullcontext`` when
        tracing is off, so a no-key REPL is byte-identical. **Abort safety:** the runner's
        deterministic ``agen.aclose()`` throws ``GeneratorExit`` into the suspended ``yield``, which
        unwinds this ``with`` and closes the span exactly once — on normal ``return``, on an
        exception, and on abort alike (never relying on GC; a test guards this under
        ``filterwarnings=["error"]``).
        """
        next_prompt: str | None = ctx.prompt
        pending_results: DeferredToolResults | None = None
        resume_history_request = False
        consecutive_retries = 0

        with observability.root_span(
            "chat_turn", thread_id=self._session_id, input=ctx.prompt
        ) as span:
            while True:
                # --- model-request boundary: drain steering, then make the request (§4) ---
                steering = yield Boundary.MODEL_REQUEST

                active_prompt: str | None = None
                was_resuming_history = resume_history_request
                try:
                    if pending_results is not None:
                        # Deferred resume leg: there is no new prompt, so append any steering to the
                        # history as a user message *before* the resume (closes task 004's carryover).
                        self._append_steering(steering)
                        output = await self._run_leg(ctx, deferred_results=pending_results)
                        pending_results = None
                        model_executed = True
                    elif resume_history_request:
                        # Continuation leg after a transient 503/rate-limit error: the failed
                        # request is already at the tail of ``message_history``.
                        self._append_steering(steering)
                        resume_history_request = False
                        output = await self._run_leg(ctx)
                        model_executed = True
                    else:
                        active_prompt = self._compose_prompt(next_prompt, steering)
                        next_prompt = None
                        if active_prompt is None:
                            # Nothing to ask the model: stop cleanly (drain follow-up below).
                            output = ""
                            model_executed = False
                        else:
                            output = await self._run_leg(ctx, prompt=active_prompt)
                            model_executed = True
                except _RetryableModelFailure as failure:
                    if failure.model_progressed:
                        consecutive_retries = 0
                    if consecutive_retries >= self._max_retries:
                        raise failure.cause from failure.cause.__cause__

                    consecutive_retries += 1
                    delay_s = _compute_retry_delay(
                        failure.cause,
                        consecutive_retries,
                        initial_delay_s=self._retry_initial_delay_s,
                        max_delay_s=self._retry_max_delay_s,
                    )
                    reason = _format_retry_reason(failure.cause)
                    logger.warning(
                        "transient model error (%s); retrying %d/%d in %.1fs",
                        reason,
                        consecutive_retries,
                        self._max_retries,
                        delay_s,
                    )
                    ctx.emit(
                        events.ModelRetryNotice(
                            attempt=consecutive_retries,
                            max_attempts=self._max_retries,
                            delay_s=delay_s,
                            reason=reason,
                        )
                    )
                    await _sleep_until_retry(delay_s, ctx.abort_event)

                    if pending_results is not None:
                        if failure.deferred_consumed:
                            pending_results = None
                            resume_history_request = True
                    elif was_resuming_history or failure.history_advanced:
                        resume_history_request = True
                    else:
                        next_prompt = active_prompt
                    continue

                consecutive_retries = 0

                if isinstance(output, DeferredToolRequests):
                    # A gated tool paused the run: resolve approvals and loop back to resume.
                    pending_results = await self._resolve_deferred(ctx, output)
                    continue

                # --- would-stop boundary: persist this turn, then drain follow-up (§4, §9) ---
                self._persist_turn()
                # Record the final assistant text as the root span's output (ADR-002 §4) so Opik shows
                # it on the trace + Thread; overwritten by a later leg if a follow-up continues the turn.
                if model_executed:
                    observability.record_output(span, output)
                follow_ups = yield Boundary.WOULD_STOP
                if not follow_ups:
                    return
                next_prompt = "\n".join(follow_ups)

    @staticmethod
    def _compose_prompt(base: str | None, steering: list[str]) -> str | None:
        """Fold drained steering into the prompt for the upcoming model request.

        Steering arrives at the model-request boundary and must reach the model on *this*
        leg (§4). On a prompt leg there is no in-flight run to interrupt, so we prepend the
        steering to the leg's user prompt; ``None`` means there is nothing to send.
        """
        parts = [*steering]
        if base is not None:
            parts.append(base)
        if not parts:
            return None
        return "\n".join(parts)

    def _append_steering(self, steering: list[str]) -> None:
        """Append drained steering to the history as a user message before a deferred resume.

        A deferred resume leg carries ``deferred_tool_results`` and no new ``user_prompt``, so
        steering cannot ride the prompt — it is appended directly to ``message_history`` as a
        :class:`~pydantic_ai.messages.UserPromptPart`, which the model then sees on the resume
        leg (ADR-001 §4; closes the task-004 carryover).
        """
        if not steering:
            return
        content = "\n".join(steering)
        logger.debug("appending steering to history before deferred resume: %r", content)
        self.message_history.append(ModelRequest(parts=[UserPromptPart(content=content)]))

    def _persist_turn(self) -> None:
        """Append the messages added since the last persist to the session log (ADR-001 §9).

        Called at each would-stop boundary: the slice of ``message_history`` beyond the
        persisted-count cursor is *this* turn's new messages, which are appended as one typed
        JSONL line and the cursor advanced. A no-op when no session log is wired or the turn
        produced nothing new (an empty slice writes nothing — the log stays append-only and
        clean). Persistence must never break the turn, so a write failure is logged and
        swallowed rather than propagated.
        """
        if self._session_log is None:
            return
        new_messages = self.message_history[self._persisted_count :]
        if not new_messages:
            return
        try:
            self._session_log.append_turn(new_messages)
        except OSError:
            logger.warning("failed to persist turn to session log", exc_info=True)
            return
        self._persisted_count = len(self.message_history)

    async def _run_leg(
        self,
        ctx: TurnContext,
        *,
        prompt: str | None = None,
        deferred_results: DeferredToolResults | None = None,
    ) -> str | DeferredToolRequests:
        """Run one ``agent.iter()`` leg; return its output and update history.

        A *prompt* leg passes ``user_prompt``; a *deferred resume* leg passes
        ``deferred_tool_results`` and no prompt; a *retry continuation* leg passes neither. Either
        way the model nodes are streamed into events and the whole conversation is carried into
        ``message_history``. On a retryable 503/rate-limit failure, completed messages from the
        leg are preserved (minus any trailing incomplete model response) before raising
        ``_RetryableModelFailure`` so the turn loop can resume automatically.
        """
        prior_len = len(self.message_history)
        model_progressed = False
        deferred_consumed = False
        run_messages: list[ModelMessage] | None = None
        try:
            async with self._agent.iter(
                prompt,
                deps=self._deps,
                message_history=self.message_history,
                deferred_tool_results=deferred_results,
            ) as run:
                try:
                    async for node in run:
                        if Agent.is_model_request_node(node):
                            await self._stream_model_node(ctx, node, run)
                            model_progressed = True
                        elif Agent.is_call_tools_node(node):
                            await self._stream_tool_node(ctx, node, run)
                            if deferred_results is not None:
                                deferred_consumed = True
                finally:
                    run_messages = run.all_messages()
        except Exception as exc:
            if not _is_retryable_model_error(exc):
                raise
            if run_messages is not None:
                self.message_history = _clean_failed_leg_history(run_messages, prior_len=prior_len)
            raise _RetryableModelFailure(
                exc,
                model_progressed=model_progressed,
                deferred_consumed=deferred_consumed,
                history_advanced=len(self.message_history) > prior_len,
            ) from exc
        # Carry the whole conversation (prior history + this leg) into the next turn.
        self.message_history = run.all_messages()
        return run.result.output

    async def _resolve_deferred(
        self, ctx: TurnContext, requests: DeferredToolRequests
    ) -> DeferredToolResults:
        """Turn a deferred pause into ``DeferredToolResults`` via the gate + the resolver (§3).

        For each approval-required call: ask the gate for a policy decision (v1 → always
        *ask*), emit a :class:`~forge.entities.events.PermissionRequested` event, then resolve
        the human's verdict via ``deps.resolve_permission``. An allow maps to ``True``; a deny
        maps to :class:`~pydantic_ai.ToolDenied` so the denial message is returned to the model
        on the resume leg. External-execution calls are not used in v1 (no such tools yet).
        """
        approvals: dict[str, bool | ToolDenied] = {}
        for call in requests.approvals:
            decision = await self._decide(ctx, call)
            if decision == "allow":
                approvals[call.tool_call_id] = True
            else:
                approvals[call.tool_call_id] = ToolDenied(decision)
        return requests.build_results(approvals=approvals)

    async def _decide(self, ctx: TurnContext, call: ToolCallPart) -> str:
        """Decide one gated call; return ``"allow"`` or a denial message string.

        Asks the gate for the policy verdict (v1 → ``ASK``), surfaces the request to the user
        via a ``PermissionRequested`` event, and routes the *ask* to ``deps.resolve_permission``
        for the human's terminal allow/deny.
        """
        args_summary = call.args_as_json_str()
        request = PermissionRequest(
            tool_name=call.tool_name,
            args=args_summary,
            read_only=is_read_only(call.tool_name),
            tool_call_id=call.tool_call_id,
        )
        # The gate is the policy object (v1 always asks); the human resolves the ask.
        self._deps.gate.check(request)
        ctx.emit(
            events.PermissionRequested(
                tool_call_id=call.tool_call_id, name=call.tool_name, args=args_summary
            )
        )
        decision = await self._deps.resolve_permission(request)
        if decision.outcome is PermissionOutcome.ALLOW:
            logger.debug("permission allowed for tool=%s", call.tool_name)
            return "allow"
        reason = decision.reason or "The tool call was denied."
        logger.debug("permission denied for tool=%s reason=%r", call.tool_name, reason)
        return reason

    async def _stream_model_node(self, ctx: TurnContext, node: object, run: object) -> None:
        """Stream one model-request node, emitting text/thinking deltas as they arrive."""
        async with node.stream(run.ctx) as request_stream:  # type: ignore[attr-defined]
            async for event in request_stream:
                self._emit_for_stream_event(ctx, event)

    async def _stream_tool_node(self, ctx: TurnContext, node: object, run: object) -> None:
        """Stream one call-tools node, emitting ToolCallStarted / ToolResult (ADR-001 §6).

        Pydantic AI's call-tools node streams a ``FunctionToolCallEvent`` when a tool call
        begins and a ``FunctionToolResultEvent`` when it returns. We map those to the canonical
        :class:`~forge.entities.events.ToolCallStarted` / :class:`~forge.entities.events.ToolResult`
        so the live REPL renders a tool panel on completion. A gated call is streamed on both
        the deferred-pause leg and the resume leg, so the started event is deduped per
        ``tool_call_id`` (the result only ever lands on the resume leg).
        """
        async with node.stream(run.ctx) as tool_stream:  # type: ignore[attr-defined]
            async for event in tool_stream:
                self._emit_for_tool_event(ctx, event)

    def _emit_for_tool_event(self, ctx: TurnContext, event: object) -> None:
        """Map one Pydantic AI tool-stream event to a canonical forge tool event (or ignore it).

        ``FunctionToolCallEvent`` → :class:`~forge.entities.events.ToolCallStarted` (once per
        ``tool_call_id``); ``FunctionToolResultEvent`` → :class:`~forge.entities.events.ToolResult`.
        ``ok`` is ``False`` whenever the tool did not succeed — i.e. a ``RetryPromptPart`` (the
        tool errored/retried) **or** a ``ToolReturnPart`` whose ``outcome`` is not ``"success"``.
        Crucially, pydantic-ai returns a *gate deny* as a ``ToolReturnPart`` with
        ``outcome == "denied"`` (its content is the denial reason), not a ``RetryPromptPart``; a
        plain return has ``outcome == "success"``. So a bare ``isinstance(result, ToolReturnPart)``
        check would mis-render a denial as a green success panel — we key ``ok`` off ``outcome``
        instead, matching the event contract (``events.py``: "ok is False … or was denied").
        Everything else is irrelevant to the tool panel and skipped.
        """
        if isinstance(event, FunctionToolCallEvent):
            call = event.part
            if call.tool_call_id in self._announced_tool_calls:
                return
            self._announced_tool_calls.add(call.tool_call_id)
            ctx.emit(
                events.ToolCallStarted(
                    tool_call_id=call.tool_call_id,
                    name=call.tool_name,
                    args=call.args_as_json_str(),
                )
            )
        elif isinstance(event, FunctionToolResultEvent):
            result = event.part
            if isinstance(result, ToolReturnPart):
                # outcome ∈ {"success", "failed", "denied"}; only "success" is ok. A gate deny
                # arrives here (not as a RetryPromptPart) with outcome == "denied".
                ok = result.outcome == "success"
                output = result.model_response_str()
            elif isinstance(result, RetryPromptPart):
                ok = False
                output = result.model_response()
            else:  # pragma: no cover - defensive: the union is exhausted above
                ok = False
                output = str(getattr(result, "content", ""))
            ctx.emit(
                events.ToolResult(
                    tool_call_id=result.tool_call_id,
                    name=result.tool_name or "",
                    output=output,
                    ok=ok,
                )
            )

    def _emit_for_stream_event(self, ctx: TurnContext, event: object) -> None:
        """Map one Pydantic AI stream event to a canonical forge event (or ignore it).

        Handles the initial part (``PartStartEvent``) and incremental updates
        (``PartDeltaEvent``) for both text and thinking; everything else (tool-call parts,
        final-result markers) is irrelevant to the streamed text/thinking and skipped.
        """
        if isinstance(event, PartStartEvent):
            part = event.part
            if isinstance(part, TextPart) and part.content:
                ctx.emit(events.AssistantTextDelta(text=part.content))
            elif isinstance(part, ThinkingPart) and part.content:
                ctx.emit(events.ThinkingDelta(text=part.content))
        elif isinstance(event, PartDeltaEvent):
            delta = event.delta
            if isinstance(delta, TextPartDelta) and delta.content_delta:
                ctx.emit(events.AssistantTextDelta(text=delta.content_delta))
            elif isinstance(delta, ThinkingPartDelta) and delta.content_delta:
                ctx.emit(events.ThinkingDelta(text=delta.content_delta))
