"""Manage pending plans, task queues, and execution snapshots.

Every function accepts either a Telegram context (uses _data(context)) or
the user_data mapping itself. That makes state readable from code that has no
Telegram update in hand — e.g. application.user_data[CHAT_ID] in a future
Mini App API — without changing any existing handler call.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator, MutableMapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from telegram.ext import ContextTypes

from ai_agent.config import CHAT_ID, redact_sensitive
from ai_agent.context_lifecycle import (
    current_context,
    packet_receipt,
    planning_request,
    recovery_refusal,
    request_from_spec,
    require_plan_approval,
    require_run,
    run_binding,
)
from ai_agent.context_projection import initiative_statuses
from ai_agent.finish_estimate import current_timing_key, estimate
from ai_agent.plan_scope import assess_scope
from ai_agent.plan_state import (
    ExecutionState,
    PlanState,
    Verbosity,
    parse_plan_document,
    parse_verbosity,
    plan_outline,
    render_diff_summary,
)
from ai_agent.planner import normalize_planning_agent
from ai_agent.provider_capabilities import resolved_model
from ai_agent.task_progress import progress
from ai_agent.tasks import remember_run
from ai_agent.tasks import view as task_view
from ai_agent.worker import view as worker_view
from ai_agent.workflow import ImplementationResult, normalize_implementation_agent

# Context confirmations intentionally use no user_data keys: their durable bindings
# and consumption markers live in context-confirmations.sqlite3 beside STATE_FILE.
# Saved across restarts. Allowlist on purpose: a key nobody classified is
# forgotten on restart (harmless) rather than restored (possibly harmful).
PERSISTENT_KEYS = frozenset(
    {
        "context_recovery_pending",
        "context_sources",
        "run_duration_history",
        "pending_plan",
        "pending_implementation",
        "pending_merge_conflict",  # Pinned base/head refs+SHAs survive a restart.
        "pending_bugfix_clarification",  # Includes owned bug-report image references.
        "task_queue",
        "next_task_id",
        "verbosity",
        "planning_agent",
        "planner_model",
        "implementation_agent",
        "implementer_model",
        "last_execution",
        "last_run_outcome",
        "tasks",
        "worker",
        "log_scan",
        "auto_todos",
    }
)

# Describe THIS process only. Restoring them after a restart would lie:
# queue_runner_active=True would stop the queue from ever running again, and
# active_execution would report work that died with the old process.
TRANSIENT_KEYS = frozenset(
    {
        "merge_conflict_active",
        "active_execution",
        "queue_runner_active",
        "argument_prompt",
        "recovery_review",
        "planning_task",
        "planning_active",
        "thinking",
        "worker_status",
        "last_work_error",
    }
)


def _data(source: Any) -> MutableMapping:
    """Return the user-data mapping from a context or from the mapping itself."""
    return source.user_data if hasattr(source, "user_data") else source


@contextmanager
def planning_guard(
    context: Any, *, identity: dict | None = None, context_spec: dict | None = None
) -> Iterator[None]:
    """Block project switches across the whole planning flow, including replies."""
    data = _data(context)
    if data.get("merge_conflict_active"):
        raise RuntimeError("A merge conflict fix is running; wait for it to finish.")
    token = None
    receipt_token = None
    if current_context.get() is None and identity is not None:
        reason = recovery_refusal(data)
        if reason:
            raise RuntimeError(reason)
        request = (
            request_from_spec(context_spec)
            if context_spec
            else planning_request(data, str(CHAT_ID), identity)
        )
        token = current_context.set(request)
        receipt_token = packet_receipt.set({})
    data["planning_active"] = data.get("planning_active", 0) + 1
    try:
        yield
    finally:
        if token is not None:
            packet_receipt.reset(receipt_token)
            current_context.reset(token)
        remaining = data["planning_active"] - 1
        if remaining:
            data["planning_active"] = remaining
        else:
            data.pop("planning_active", None)


def get_verbosity(context: ContextTypes.DEFAULT_TYPE) -> Verbosity:
    """Read the reply verbosity, falling back to concise output."""
    value = _data(context).get("verbosity", Verbosity.CONCISE.value)
    return parse_verbosity(str(value)) or Verbosity.CONCISE


def set_pending_from_plan(
    context: ContextTypes.DEFAULT_TYPE, plan_state: PlanState
) -> None:
    """Convert an approved plan into pending implementation data."""
    require_plan_approval(plan_state)
    document = parse_plan_document(plan_state.plan_text, plan_state.feature)
    from ai_agent.verification import approved_profile

    profile = approved_profile(document, plan_state.repository_identity)
    _data(context)["pending_implementation"] = {
        "repository_identity": (
            dict(plan_state.repository_identity)
            if plan_state.repository_identity
            else None
        ),
        "plan_id": plan_state.id,
        "context_spec": plan_state.context_spec,
        "context_packet": plan_state.context_packet,
        "packet_metadata": plan_state.packet_metadata,
        "approval_binding": plan_state.approval_binding,
        "change": plan_state.feature,
        "images": list(plan_state.images),
        "codex_prompt": document.codex_prompt,
        "branch_name": document.branch,
        "commit_type": "feat",
        "pr_body_label": f"Plan revision {plan_state.revision}",
        "confirmation_label": "implementation",
    }

    pending = _data(context)["pending_implementation"]
    if profile:
        pending["verification_profile"] = profile
    pending["run_binding"] = run_binding(pending)


def next_task_id(context: ContextTypes.DEFAULT_TYPE) -> int:
    """Allocate the next task identifier for this user."""
    task_id = int(_data(context).get("next_task_id", 1))
    _data(context)["next_task_id"] = task_id + 1
    return task_id


def task_queue(context: ContextTypes.DEFAULT_TYPE) -> list[dict]:
    """Return the user queue, initializing it when absent."""
    queue = _data(context).get("task_queue")
    if not isinstance(queue, list):
        queue = []
        _data(context)["task_queue"] = queue
    return queue


def enqueue_pending_implementation(
    context: ContextTypes.DEFAULT_TYPE, pending: dict
) -> dict:
    """Snapshot pending work and append it to the FIFO queue."""
    reason = recovery_refusal(_data(context))
    if reason:
        raise RuntimeError(reason)
    require_run(pending)
    data = _data(context)
    agent = pending.get("implementation_agent") or current_implementation_agent(context)
    # A retry reuses the saved run's provider, but its model must come from the
    # current selection, not the previous attempt's snapshot.
    if pending.get("checkpoint_task"):
        model = resolved_model(agent, "executor", data)
    else:
        model = pending.get("implementation_model") or resolved_model(
            agent, "executor", data
        )
    from ai_agent.task_ai import capture

    task = {
        "implementation_ai": capture(agent, "executor"),
        "context_spec": pending.get("context_spec"),
        "context_packet": pending.get("context_packet"),
        "packet_metadata": pending.get("packet_metadata"),
        "dependency_task": pending.get("dependency_task"),
        "approval_binding": pending.get("approval_binding"),
        "run_binding": pending.get("run_binding"),
        "id": next_task_id(context),
        "execution_mode": pending.get("execution_mode", "fresh"),
        "checkpoint_task": pending.get("checkpoint_task"),
        "plan_id": pending.get("plan_id"),
        "repository_identity": (
            dict(pending["repository_identity"])
            if pending.get("repository_identity")
            else None
        ),
        "change": pending["change"],
        "images": list(pending.get("images") or []),
        "codex_prompt": pending["codex_prompt"],
        "branch_name": pending["branch_name"],
        "commit_type": pending.get("commit_type", "feat"),
        "pr_body_label": pending.get("pr_body_label", "Plan"),
        "confirmation_label": pending.get("confirmation_label", "implementation"),
        "implementation_agent": agent,
        "implementation_model": model,
    }
    if pending.get("verification_profile"):
        task["verification_profile"] = pending["verification_profile"]
    task_queue(context).append(task)
    remember_run(data, task)
    return task


def render_task_queue(context: ContextTypes.DEFAULT_TYPE) -> str:
    """Describe the running task and pending queue in order."""
    queue = task_queue(context)
    active_text = active_execution_text(context)
    if not queue and not active_text:
        return "Task queue is empty."

    lines = ["Task queue:"]
    if active_text:
        active = _data(context).get("active_execution") or {}
        lines.extend(
            [
                "",
                f"Running: {active.get('branch', 'unknown')}",
                f"Phase: {active.get('phase', 'working')}",
            ]
        )
    if queue:
        lines.append("")
        lines.append("Pending:")
        for index, task in enumerate(queue, 1):
            lines.append(
                (
                    f"{index}. #{task['id']} {task['branch_name']} "
                    f"({task.get('confirmation_label', 'implementation')})"
                )
            )
    return "\n".join(lines)


def forget_pending_implementation(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Discard the pending implementation without changing queued tasks."""
    _data(context).pop("pending_implementation", None)


def last_execution(context: ContextTypes.DEFAULT_TYPE) -> ExecutionState | None:
    """Return the most recent captured execution, if available."""
    execution = _data(context).get("last_execution")
    return execution if isinstance(execution, ExecutionState) else None


def set_active_execution(
    context: ContextTypes.DEFAULT_TYPE,
    branch: str,
    phase: str,
    status_text: str = "RUNNING",
) -> None:
    """Record the branch, phase, status, and progress clocks of running work.

    The record is bound to the current attempt's task and attempt identities so
    the progress projection can report them without re-reading the journal. It
    stays transient: after a restart there is no active execution, so the
    snapshot reports no live run instead of a stale heartbeat.
    """
    from ai_agent.context_attempts import current_attempt
    from ai_agent.task_progress import stage_label

    attempt = current_attempt.get()
    data = _data(context)
    previous = data.get("active_execution")
    now = time.time()
    started_at = attempt.state.get("started_at") if attempt is not None else None
    if started_at is None and isinstance(previous, dict):
        started_at = previous.get("started_at")
    if started_at is None:
        started_at = now
    data["active_execution"] = {
        "branch": branch,
        "phase": phase,
        "status": status_text,
        "stage": stage_label(phase),
        "timing_key": current_timing_key.get(),
        "task_id": attempt.request.task_id if attempt is not None else None,
        "attempt_id": attempt.state["attempt_id"] if attempt is not None else None,
        "started_at": started_at,
        "last_activity": now,
    }


def active_execution_text(context: ContextTypes.DEFAULT_TYPE) -> str | None:
    """Describe running work, or return None when idle."""
    execution = _data(context).get("active_execution")
    if not isinstance(execution, dict):
        return None
    branch = execution.get("branch") or "unknown"
    phase = execution.get("phase") or "working"
    status_text = execution.get("status") or "RUNNING"
    return (
        f"Implementation status:\n{status_text}\n\nBranch:\n{branch}\n\nPhase:\n{phase}"
    )


def update_last_execution(
    context: ContextTypes.DEFAULT_TYPE,
    branch_name: str,
    result: ImplementationResult,
    pr_url: str,
    tests: str = "PENDING",
) -> None:
    """Capture implementation output for later inspection."""
    _data(context)["last_execution"] = ExecutionState(
        branch=branch_name,
        files_changed=result.files_changed,
        diff_summary=render_diff_summary(result.diff, result.files_changed),
        full_diff=result.diff,
        logs=result.output,
        pr_url=pr_url,
        tests=tests,
    )


def current_implementation_agent(context: ContextTypes.DEFAULT_TYPE) -> str:
    """Resolve the user-selected implementation provider."""
    return normalize_implementation_agent(
        str(_data(context).get("implementation_agent", "")) or None
    )


def current_planning_agent(context: ContextTypes.DEFAULT_TYPE) -> str:
    """Resolve the user-selected planning provider."""
    return normalize_planning_agent(
        str(_data(context).get("planning_agent", "")) or None
    )


THINKING_ABOUT_LENGTH = 200


async def think(
    context: Any, kind: str, about: str, work: Callable[..., Any], *args: Any
) -> Any:
    """Run a slow AI call in a thread, marked as in progress while it runs.

    The mark ("thinking") is what the dashboard shows as "Planning…". It is not
    in PERSISTENT_KEYS, so a restart never restores a mark for work that died.
    """
    data = _data(context)
    data["thinking"] = {
        "kind": kind,
        "about": redact_sensitive(about)[:THINKING_ABOUT_LENGTH],
        "started_at": time.time(),
    }
    try:
        return await asyncio.to_thread(work, *args)
    finally:
        data.pop("thinking", None)


BUGFIX_TEXT_LENGTH = 2000


def _bugfix_questions(data: Any) -> dict | None:
    """The bug report and the open questions about it, bounded and redacted."""
    pending = data.get("pending_bugfix_clarification")
    if not isinstance(pending, dict) or not pending.get("questions"):
        return None
    return {
        "bug": redact_sensitive(str(pending.get("bug", "")))[:BUGFIX_TEXT_LENGTH],
        "questions": redact_sensitive(str(pending["questions"]))[:BUGFIX_TEXT_LENGTH],
    }


def snapshot(context: Any) -> dict:
    """Plain, JSON-serializable view of the agent state for non-chat clients.

    This is the read model a Mini App or HTTP API would serve. It exposes what
    a UI needs to render and deliberately omits bulky or sensitive fields
    (full diffs, logs, generated prompts).
    """
    from ai_agent.implementation_stop import current_status, running_snapshot

    data = _data(context)
    merge_conflict = dict(data.get("pending_merge_conflict") or {})
    if merge_conflict.get("status") == "running" and not data.get(
        "merge_conflict_active"
    ):
        merge_conflict.update(
            status="interrupted",
            message="Agent restarted during this fix. Check the PR before retrying.",
        )
    plan = data.get("pending_plan")
    pending = data.get("pending_implementation")
    execution = data.get("active_execution")
    stop_status = current_status(execution if isinstance(execution, dict) else None)
    last = last_execution(context)
    now = int(time.time())
    live_progress = progress(execution, now=now)
    if live_progress is not None:
        live_progress["finish_estimate"] = estimate(
            data.get("run_duration_history"),
            execution.get("timing_key"),
            live_progress.get("elapsed"),
        )
    return {
        "recovery_review": data.get("recovery_review", []),
        "initiatives": initiative_statuses(data, now=now),
        "context_recovery_pending": bool(data.get("context_recovery_pending")),
        "running": running_snapshot(execution, stop_status),
        "implementation_stop": stop_status,
        "progress": live_progress,
        "queue": [
            {
                "id": task.get("id"),
                "branch": task.get("branch_name"),
                "label": task.get("confirmation_label", "implementation"),
                "agent": task.get("implementation_agent"),
                "model": task.get("implementation_model"),
            }
            for task in task_queue(context)
        ],
        "pending_plan": (
            {
                "id": plan.id,
                "feature": plan.feature,
                "revision": plan.revision,
                "approved": plan.approved,
                **plan_outline(plan),
            }
            if isinstance(plan, PlanState)
            else None
        ),
        "pending_scope_assessment": assess_scope(
            pending.get("scope_assessment"), [], []
        )
        if isinstance(pending, dict)
        else None,
        "pending_branch": pending.get("branch_name")
        if isinstance(pending, dict)
        else None,
        "awaiting_bugfix_answer": isinstance(
            data.get("pending_bugfix_clarification"), dict
        ),
        "bugfix_questions": _bugfix_questions(data),
        "tasks": [task_view(task, data, now=now) for task in data.get("tasks") or []],
        "worker": worker_view(data, time.time()),
        "merge_conflict": merge_conflict,
        "thinking": dict(data["thinking"])
        if isinstance(data.get("thinking"), dict)
        else None,
        "planning_agent": current_planning_agent(context),
        "implementation_agent": current_implementation_agent(context),
        "verbosity": get_verbosity(context).value,
        "last_run_outcome": data.get("last_run_outcome"),
        "last_execution": (
            {
                "branch": last.branch,
                "pr_url": last.pr_url,
                "tests": last.tests,
                "files_changed": list(last.files_changed),
            }
            if last
            else None
        ),
    }
