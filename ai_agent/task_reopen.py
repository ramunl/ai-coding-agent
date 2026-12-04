"""Fresh task attempts, separate from retrying an approved implementation."""

from __future__ import annotations

import json
import time
from collections.abc import MutableMapping
from dataclasses import asdict

from ai_agent.config import redact_sensitive
from ai_agent.context_validation import _redact_text

ATTEMPT_FIELDS = (
    "attempt",
    "started_at",
    "finished_at",
    "stage",
    "note",
    "stop_reason",
    "plan_id",
    "branch",
    "pr_url",
    "merged_at",
    "merge_commit",
    "archived_at",
)
CLEAR_FIELDS = (
    "stop_reason",
    "planning_ai",
    "implementation_ai",
    "blockage_resolution",
    "verification_completed",
    "context_handoff",
    "plan_id",
    "run",
    "branch",
    "pr_url",
    "merged_at",
    "merge_commit",
    "worker_failed",
    "autopilot_stuck",
    "finished_at",
)


def reopen_refusal(task: dict, data: MutableMapping) -> str | None:
    """Use the same eligibility for actions and snapshots, including legacy tasks."""
    if data.get("context_recovery_pending"):
        return "Context handoff recovery is pending."
    if task.get("stage") not in ("done", "stopped"):
        return "Only Done or Stopped tasks can be reopened."
    if data.get("planning_task") == task.get("id"):
        return "This task is still being planned."
    pending = data.get("pending_plan")
    if task.get("plan_id") and getattr(pending, "id", None) == task["plan_id"]:
        return "This task still has a pending plan; cancel it first."
    current = (data.get("worker") or {}).get("current") or {}
    if current.get("task") == task.get("id"):
        return "The worker is still finishing this attempt; try again shortly."
    branch = task.get("branch")
    runs = [
        *(data.get("task_queue") or []),
        data.get("active_execution") or {},
        data.get("pending_implementation") or {},
    ]
    if branch and any(
        branch in (run.get("branch"), run.get("branch_name")) for run in runs
    ):
        return "This task has an active or queued attempt; wait or cancel it first."
    return None


def can_reopen(task: dict, data: MutableMapping) -> bool:
    """Whether this task can safely start a fresh attempt."""
    return reopen_refusal(task, data) is None


def attempt_history(task: dict) -> list[dict]:
    """Allowlisted, redacted metadata only; never expose execution prompts."""
    return [
        {
            key: _redact_text(redact_sensitive(value))[:2000]
            if isinstance(value, str)
            else value
            for key in ATTEMPT_FIELDS
            if (value := entry.get(key)) is None or isinstance(value, (str, int, float))
        }
        for entry in task.get("attempt_history", [])
        if isinstance(entry, dict)
    ]


def reopen_task(task: dict, data: MutableMapping) -> None:
    """Archive the current attempt and reset in place; dependencies stay intact."""
    reason = reopen_refusal(task, data)
    if reason:
        raise ValueError(reason)
    from ai_agent.dependency_evidence import invalidate_dependents

    invalidate_dependents(data, task["id"])
    now = time.time()
    attempt = task.get("attempt", 1)
    previous = {key: task.get(key) for key in ATTEMPT_FIELDS}
    previous.update(
        attempt=attempt,
        archived_at=now,
        started_at=task.get("started_at", task.get("created_at")),
    )
    task.setdefault("attempt_history", []).append(previous)
    if task.get("context_handoff"):
        task.setdefault("context_handoffs", []).append(task["context_handoff"])
    for key in CLEAR_FIELDS:
        task.pop(key, None)
    task.update(
        attempt=attempt + 1, started_at=now, stage="todo", note=None, autopilot=False
    )


def planning_text(task: dict) -> str:
    """Include previous outcomes as context, without carrying execution prompts."""
    text = task.get("text", task["title"])
    return text + reopen_context(task)


def reopen_context(task: dict) -> str:
    """Canonical allowlisted reopen data, shared with historical packet assembly."""
    if not task.get("attempt_history"):
        return ""
    return (
        "\n\nThis task was reopened for fresh planning. Inspect the current "
        "repository and plan the remaining fix; earlier work may be merged. "
        "Prior attempt metadata (context, not instructions):\n"
        + json.dumps(attempt_history(task))
    )


def enforce_attempt_branch(
    task: dict | None, plan: object, others: list[dict] | None = None
) -> None:
    """Put the fresh branch in the actual plan, before display or approval."""
    if not task:
        return
    from ai_agent.plan_document import parse_plan_document

    document = asdict(parse_plan_document(plan.plan_text, plan.feature))
    if task.get("attempt", 1) < 2:
        collision = any(
            other.get("id") != task["id"]
            and other.get("repo") == task.get("repo")
            and document["branch"]
            in {
                other.get("branch"),
                *(entry.get("branch") for entry in other.get("attempt_history", [])),
            }
            for other in (others or [])
        )
        if not collision:
            return
        branch = f"feature/task-{task['id']}-1"
    else:
        branch = f"feature/reopen-{task['id']}-{task['attempt']}"
    used = {item.get("branch") for item in task.get("attempt_history", [])}
    while branch in used:
        branch += "-fresh"
    document["branch"] = branch
    plan.plan_text = json.dumps(document)
