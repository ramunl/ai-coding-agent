"""Setup and work requests from the dashboard, delivered as files and run by the agent.

The dashboard never changes this agent's state itself: it drops a request in
INBOX_DIR, and this loop validates it and runs the same code as the Telegram
command (ai_agent.actions for setup; the command handlers themselves for
work on plans and the queue, see ai_agent/bot/work_actions.py). Results go
to a small file the snapshot publishes, so the dashboard shows them, also
across the restart a model switch causes.

Only known actions with well-formed arguments run. A request older than
MAX_AGE_SECONDS is reported as expired instead of run: a model switch tapped
long ago must not happen when the agent comes back.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, MutableMapping
from pathlib import Path
from typing import Any

from ai_agent import image_uploads
from ai_agent.actions import (
    ActionError,
    add_repository,
    set_implementer,
    set_planner,
    switch_model,
    use_project,
)
from ai_agent.bot.atomic_file import write_json_atomic
from ai_agent.config import redact_sensitive
from ai_agent.context_controls import CONTEXT_ACTIONS
from ai_agent.provider_capabilities import (
    MODEL_PATTERN,
    enabled_manageable_tools,
    enabled_tools_for_role,
)
from ai_agent.task_images import ImageError, references_in
from ai_agent.task_images import remove as remove_images

logger = logging.getLogger(__name__)

POLL_SECONDS = 2.0
MAX_AGE_SECONDS = 120
KEEP_RESULTS = 20

_ID = re.compile(r"^[0-9a-f]{8,32}$")
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_REPOSITORY = re.compile(r"^[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100}$")
_MODEL = MODEL_PATTERN
_TASK = re.compile(r"^[0-9]{1,9}$")
# Free text for a plan or bug report: one line, something visible in it.
_TEXT = re.compile(r"^(?=.*\S)[^\x00-\x1f\x7f]{1,4000}$")
_KINDS = ("plan", "implement", "bugfix")
_TASK_ID = re.compile(r"^[0-9a-f]{8}$")
_COUNT = re.compile(r"^([0-9]|[1-4][0-9]|50)$")  # runs per day, 0 = no cap
_REVIEWS = re.compile(r"^([0-9]|10)$")  # proposals per code review, 0 = off
_PERCENT = re.compile(r"^([0-9]|[1-8][0-9]|90)$")  # reserve, 0-90 %
# Where a task came from: "<todo project>:<todo id>", or "-" for none.
_TODO_REF = re.compile(r"^(-|[A-Za-z0-9._-]{1,64}:[A-Za-z0-9]{1,64})$")
WorkRunner = Callable[[str, dict[str, Any]], Awaitable[str]]


class _RegistryValues:
    """A value set resolved from the ai_tools registry at validation time."""

    def __init__(self, kind: str) -> None:
        self.kind = kind


_PLANNERS = _RegistryValues("planner")
_IMPLEMENTERS = _RegistryValues("executor")
_MODEL_TOOLS = _RegistryValues("manageable")


def _resolve_allowed(allowed: Any) -> Any:
    """Resolve a registry allow-list, leaving regexes and static tuples alone."""
    if not isinstance(allowed, _RegistryValues):
        return allowed
    if allowed.kind == "planner":
        return tuple(enabled_tools_for_role("planner"))
    if allowed.kind == "executor":
        return tuple(enabled_tools_for_role("executor"))
    if allowed.kind == "manageable":
        return tuple(enabled_manageable_tools())
    return allowed


# action -> {argument: allowed pattern or values}
ACTIONS: dict[str, dict[str, Any]] = {
    **CONTEXT_ACTIONS,
    "use_project": {"name": _NAME},
    "add_repository": {"repository": _REPOSITORY},
    "set_planner": {"value": _PLANNERS},
    "set_implementer": {"value": _IMPLEMENTERS},
    "switch_model": {"tool": _MODEL_TOOLS, "model": _MODEL},
    "fix_merge_conflicts": {
        "url": re.compile(
            r"https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/pull/[1-9][0-9]*\Z"
        )
    },
    "approve_plan": {},
    "confirm_work": {},
    "cancel_pending": {},
    "stop_run": {"token": re.compile(r"[a-f0-9]{32}")},
    "stop_work": {"token": re.compile(r"[a-f0-9]{32}")},
    "remove_queued": {"task": _TASK},
    "start_work": {"kind": _KINDS, "text": _TEXT},
    "discuss_plan": {"text": _TEXT},
    "answer_bugfix": {"text": _TEXT},
    "create_task": {"repo": _NAME, "text": _TEXT, "todo": _TODO_REF},
    "create_autopilot_task": {"repo": _NAME, "text": _TEXT, "todo": _TODO_REF},
    "set_autopilot": {"task": _TASK_ID, "value": ("on", "off")},
    "start_task": {"task": _TASK_ID},
    "reopen_task": {"task": _TASK_ID},
    "fix_task_conflicts": {"task": _TASK_ID},
    "reconcile_task": {"task": _TASK_ID},
    "review_recovery": {},
    "recheck_recovery": {"attempt": re.compile(r"[a-f0-9]{32}")},
    "record_failed_push": {"attempt": re.compile(r"[a-f0-9]{32}")},
    "resolve_task_blockage": {"task": _TASK_ID},
    "cancel_start": {"task": _TASK_ID},
    "stop_task": {"task": _TASK_ID, "token": re.compile(r"[a-f0-9]{32}")},
    "remove_task": {"task": _TASK_ID},
    "accept_task": {"task": _TASK_ID},
    "dismiss_task": {"task": _TASK_ID},
    "split_plan": {},
    "retry_task": {"task": _TASK_ID, "tool": _IMPLEMENTERS},
    "resume_task": {"task": _TASK_ID, "tool": _IMPLEMENTERS},
    "worker_scan": {},
    "worker_switch": {"value": ("on", "off")},
    "worker_settings": {"max_runs": _COUNT, "reserve": _PERCENT},
    "worker_tools": {"value": ("auto", "fixed")},
    "worker_reviews": {"value": _REVIEWS},
    "worker_review": {},
}
WORK_ACTIONS = (
    "fix_merge_conflicts",
    "approve_plan",
    "confirm_work",
    "cancel_pending",
    "stop_work",
    "stop_run",
    "remove_queued",
    "start_work",
    "discuss_plan",
    "answer_bugfix",
    "fix_task_conflicts",
    "create_task",
    "start_task",
    "reopen_task",
    "reconcile_task",
    "review_recovery",
    "recheck_recovery",
    "record_failed_push",
    "resolve_task_blockage",
    "remove_task",
    "accept_task",
    "dismiss_task",
    "split_plan",
    "retry_task",
    "resume_task",
    "create_autopilot_task",
    "set_autopilot",
    "cancel_start",
    "stop_task",
    "worker_switch",
    "worker_settings",
    "worker_tools",
    "worker_scan",
    "worker_reviews",
    "worker_review",
)


def validate(request: dict) -> tuple[str, str, dict[str, Any]]:
    """Return (id, action, args) or raise ActionError; unknown keys are refused."""
    request_id = request.get("id")
    if not isinstance(request_id, str) or not _ID.match(request_id):
        raise ActionError("Malformed request id.")
    action = request.get("action")
    spec = ACTIONS.get(action) if isinstance(action, str) else None
    if spec is None:
        raise ActionError(f"Unknown action '{action}'.")
    if action in CONTEXT_ACTIONS and set(request) != {
        "id",
        "action",
        "args",
        "requested_at",
    }:
        raise ActionError(
            "Context requests require exactly id, action, args, requested_at."
        )
    if action in CONTEXT_ACTIONS and (
        not _ID.fullmatch(request_id)
        or type(request.get("requested_at")) not in (int, float)
        or not 0 < request["requested_at"] <= 1_000_000_000_000
    ):
        raise ActionError("Invalid context request id or timestamp.")
    args = request.get("args")
    expected = set(spec)
    supports_images = action == "create_task" or (
        action == "start_work"
        and isinstance(args, dict)
        and args.get("kind") == "bugfix"
    )
    if supports_images and isinstance(args, dict) and "images" in args:
        expected.add("images")
        try:
            image_uploads.validate_names(args["images"])
        except ImageError as error:
            raise ActionError(str(error)) from error
    if not isinstance(args, dict) or set(args) != expected:
        raise ActionError(f"{action} expects exactly: {', '.join(sorted(spec))}.")
    for key, allowed in spec.items():
        value = args[key]
        allowed = _resolve_allowed(allowed)
        valid = isinstance(value, str) and (
            value in allowed if isinstance(allowed, tuple) else allowed.fullmatch(value)
        )
        if not valid:
            raise ActionError(f"Invalid {key} for {action}.")
    return request_id, action, args


async def execute(
    action: str,
    args: dict[str, Any],
    user_data: MutableMapping,
    rename_bot: Callable[[str], Awaitable[None]] | None = None,
    work: WorkRunner | None = None,
) -> str:
    """Run one validated action through the shared core; return its message."""
    if action in CONTEXT_ACTIONS:
        raise ActionError("Context requests require an owner confirmation binding.")
    if action in WORK_ACTIONS:
        if work is None:
            raise ActionError("Work actions are not available here.")
        return await work(action, args)
    if action == "use_project":
        project = await use_project(args["name"], user_data)
        if rename_bot:
            await rename_bot(project.name)
        return f"Active project: {project.name} ({project.github_repository})"
    if action == "add_repository":
        _project, summary = await add_repository(args["repository"])
        return summary
    if action == "set_planner":
        return set_planner(args["value"], user_data)
    if action == "set_implementer":
        return set_implementer(args["value"], user_data)
    return await switch_model(args["tool"], args["model"], user_data)


class ResultLog:
    """The last results, kept in a file so they survive a restart."""

    def __init__(self, path: Path) -> None:
        """Load earlier results from path, if any."""
        self.path = path
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            self.results: list[dict] = loaded if isinstance(loaded, list) else []
        except (OSError, ValueError):
            self.results = []

    def record(self, request_id: str, action: str, status: str, message: str) -> None:
        """Add or replace the result for request_id, newest first, and save."""
        entry = {
            "id": request_id,
            "action": action,
            "status": status,
            "message": message,
            "at": time.time(),
        }
        others = [result for result in self.results if result.get("id") != request_id]
        ordered = [entry, *others]
        self.results = ordered[:KEEP_RESULTS]
        # Keep the last model switch even after unrelated actions rotate out.
        last_switch = next(
            (item for item in ordered if item.get("action") == "switch_model"), None
        )
        if last_switch and last_switch not in self.results:
            self.results[-1] = last_switch
        write_json_atomic(self.path, self.results)


def _claim(path: Path) -> Path | None:
    """Rename a request before handling it, so it can never run twice."""
    working = path.with_suffix(".working")
    try:
        path.rename(working)
    except OSError:
        return None
    return working


def _remove_unowned(refs: list[dict], user_data: MutableMapping) -> None:
    """Rejected dispatch must not delete images already owned by retryable work."""
    try:
        retained = references_in(user_data)
    except ValueError:
        # Uncertain ownership: let the storage retention sweep handle these.
        return
    remove_images([ref for ref in refs if ref not in retained])


async def process_inbox(
    inbox: Path,
    log: ResultLog,
    user_data: MutableMapping,
    rename_bot: Callable[[str], Awaitable[None]] | None = None,
    now: float | None = None,
    work: WorkRunner | None = None,
    notify_context: Callable[[str], Awaitable[None]] | None = None,
) -> int:
    """Handle every waiting request, oldest first; return how many."""
    image_uploads.expire(inbox, now)
    handled = 0
    for path in sorted(inbox.glob("*.json"), key=lambda item: item.stat().st_mtime):
        working = _claim(path)
        if working is None:
            continue
        handled += 1
        try:
            if working.stat().st_size > 32_768:
                raise ValueError("request too large")
            request = json.loads(working.read_text(encoding="utf-8"))
            if not isinstance(request, dict):
                raise ValueError("not an object")
        except (OSError, ValueError):
            log.record(working.stem, "unknown", "rejected", "Unreadable request.")
            image_uploads.cleanup(inbox, working.stem)
            working.unlink(missing_ok=True)
            continue
        try:
            request_id, action, args = validate(request)
        except ActionError as error:
            safe_id = request.get("id") if isinstance(request.get("id"), str) else ""
            log.record(safe_id[:32] or working.stem, "unknown", "rejected", str(error))
            image_uploads.cleanup(inbox, working.stem)
            working.unlink(missing_ok=True)
            continue
        if args.get("images") and request_id != working.stem:
            log.record(
                request_id, action, "rejected", "Request id must match filename."
            )
            image_uploads.cleanup(inbox, working.stem)
            working.unlink(missing_ok=True)
            continue
        try:
            age = (time.time() if now is None else now) - float(
                request.get("requested_at") or 0
            )
        except (TypeError, ValueError):
            age = float("inf")
        if not 0 <= age <= MAX_AGE_SECONDS:
            log.record(
                request_id, action, "expired", "Not run: the request is too old."
            )
            image_uploads.cleanup(inbox, request_id)
            working.unlink(missing_ok=True)
            continue
        log.record(request_id, action, "running", "Working…")
        refs = []
        try:
            if action in CONTEXT_ACTIONS:
                if notify_context is None:
                    raise ActionError(
                        "Owner confirmation delivery unavailable; no archive access."
                    )
                from ai_agent.bot.context_management import request_confirmation

                prompt = await asyncio.to_thread(
                    request_confirmation,
                    request_id,
                    action,
                    args,
                    request["requested_at"],
                )
                await notify_context(prompt)
                log.record(
                    request_id,
                    action,
                    "pending",
                    "Awaiting Telegram owner confirmation.",
                )
                continue
            if args.get("images"):
                # An exclusive durable marker prevents replay even after result
                # rotation or restart. Mark before consuming any bytes.
                try:
                    image_uploads.mark_request(inbox, request_id)
                except FileExistsError as error:
                    raise ActionError("Image request was already consumed.") from error
                refs = await asyncio.to_thread(
                    image_uploads.claim, inbox, request_id, args["images"]
                )
                args = {**args, "images": refs}
            message = await execute(action, args, user_data, rename_bot, work)
            log.record(request_id, action, "done", message)
        except (ActionError, ImageError) as error:
            logger.info(
                "Inbox action %s rejected: %s", action, redact_sensitive(str(error))
            )
            _remove_unowned(refs, user_data)
            log.record(request_id, action, "failed", str(error))
        except Exception as error:  # never let one request stop the inbox
            _remove_unowned(refs, user_data)
            logger.warning("Inbox action %s failed (%s)", action, type(error).__name__)
            log.record(
                request_id,
                action,
                "failed",
                (
                    "Context request unavailable or already claimed. Inspect before "
                    "explicitly resubmitting; no automatic retry."
                )
                if action in CONTEXT_ACTIONS
                else "Unexpected error while handling action.",
            )
        finally:
            image_uploads.cleanup(inbox, request_id)
            working.unlink(missing_ok=True)
    return handled


async def inbox_forever(
    ptb_app: Any, owner_id: int, inbox: Path, results_file: Path
) -> None:
    """Poll the inbox until cancelled; a failing pass is logged and retried."""
    inbox.mkdir(parents=True, exist_ok=True)
    log = ResultLog(results_file)

    async def rename_bot(project_name: str) -> None:
        try:
            await ptb_app.bot.set_my_name(name=f"Coding AI Agent - {project_name}"[:64])
        except Exception as error:  # cosmetic; Telegram rate-limits renames
            logger.info("Could not update bot name (ignored): %s", error)

    # Imported here: the handlers pull in the whole bot, which imports this
    # module's caller.
    work: WorkRunner | None = None
    try:
        from ai_agent.bot.task_actions import TASK_ACTIONS, run_task_action
        from ai_agent.bot.work_actions import run_work_action
        from ai_agent.bot.worker_commands import WORKER_ACTIONS, run_worker_action
    except ImportError as error:  # setup requests must keep working regardless
        logger.warning("Work actions unavailable: %s", error)
    else:

        async def work(action: str, args: dict[str, Any]) -> str:
            if action == "worker_scan":
                from ai_agent.bot.worker_loop import scan_logs

                found = await scan_logs(ptb_app, owner_id)
                return (
                    f"Proposed {len(found)} task(s) from the logs."
                    if found
                    else ("No new recurring errors in the last 24 hours.")
                )
            if action == "worker_review":
                from ai_agent.bot.worker_loop import review_next

                return (await review_next(ptb_app, owner_id))[:300]
            if action in WORKER_ACTIONS:
                return run_worker_action(ptb_app.user_data[owner_id], action, args)
            if action in TASK_ACTIONS:
                return await run_task_action(ptb_app, owner_id, action, args)
            return await run_work_action(ptb_app, owner_id, action, args)

    async def notify_context(message: str) -> None:
        await ptb_app.bot.send_message(chat_id=owner_id, text=message, parse_mode=None)

    while True:
        try:
            handled = await process_inbox(
                inbox,
                log,
                ptb_app.user_data[owner_id],
                rename_bot,
                work=work,
                notify_context=notify_context,
            )
            if handled:
                # PTB saves state only for users it just handled an update for;
                # these changes came from the inbox, so mark them explicitly or
                # they would be lost on the next restart.
                ptb_app.mark_data_for_update_persistence(user_ids=owner_id)
        except Exception as error:
            logger.warning("Inbox pass failed (will retry): %s", error)
        await asyncio.sleep(POLL_SECONDS)
