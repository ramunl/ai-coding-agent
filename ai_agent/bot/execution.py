"""Run queued implementations and repair pull requests."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial

from telegram import Update
from telegram.ext import ContextTypes

from ai_agent.bot.ci_monitor import (
    build_ci_repair_prompt,
    build_fix_pr_repair_prompt,
    choose_pull_request,
    failed_ci_exhausted_message,
    final_ci_status_message,
    watch_ci,
)
from ai_agent.bot.context_execution import lifecycle_execution
from ai_agent.bot.image_intake import report_missing
from ai_agent.bot.state import (
    active_execution_text,
    current_implementation_agent,
    enqueue_pending_implementation,
    get_verbosity,
    last_execution,
    set_active_execution,
    set_pending_from_plan,
    task_queue,
    update_last_execution,
)
from ai_agent.bot.transport import reply_chunks, require_authorized
from ai_agent.ci import CiResult, build_failure_context
from ai_agent.config import CI_FIX_ATTEMPTS
from ai_agent.context_attempts import checkpoint, current_attempt
from ai_agent.context_lifecycle import (
    recovery_refusal,
    require_plan_approval,
    require_run,
)
from ai_agent.denial_loop import DenialLoopBlockedError
from ai_agent.git_recovery import (
    bind_checkpoint,
    cleanup_recovery,
    mark_complete,
    mark_published,
    recovery_details,
    serialized_execution,
    set_aside_notice,
)
from ai_agent.github import PullRequest, ensure_github_configured, github_request
from ai_agent.image_delivery import invoke
from ai_agent.plan_state import Verbosity, render_completion, repository_mismatch
from ai_agent.preflight import PreflightBlockedError
from ai_agent.projects import active_project
from ai_agent.run_outcomes import (
    NoCodeOutcomeError,
    discard_empty_branch,
    record_outcome,
)
from ai_agent.task_progress import clear_progress_state
from ai_agent.workflow import (
    ImplementationResult,
    create_pull_request,
    implement,
    implementation_agent_label,
    normalize_implementation_agent,
    push,
    repair_implementation,
    repair_pull_request_branch,
    resume_implementation,
    return_to_base_branch,
    validate_branch_name,
)

logger = logging.getLogger(__name__)


def _preflight_reply(blocked: PreflightBlockedError) -> str:
    """Route a preflight blocker to the Ops controls, with a retry note."""
    return (
        f"{blocked}\n\n"
        "Ops-routed blocker: complete the Ops action, then retry. "
        "Use the Ops dashboard or Ops bot for server actions."
    )


def _denial_loop_reply(denial: DenialLoopBlockedError) -> str:
    """Surface a precise denial-loop blocker with a retry note, not an Ops route."""
    return (
        f"{denial}\n\n"
        "No further paid runs will be made for this attempt. Approve the denied "
        "tool/operation in the plan or allow-list, or change the command, then "
        "retry the task to start a fresh attempt."
    )


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Enqueue approved work and start the queue when idle."""
    if not require_authorized(update):
        return

    pending = context.user_data.get("pending_implementation")
    plan_state = context.user_data.get("pending_plan")
    if not pending and plan_state and plan_state.approved:
        set_pending_from_plan(context, plan_state)
        pending = context.user_data.get("pending_implementation")
    if not pending and plan_state and not plan_state.approved:
        await reply_chunks(
            update, "Plan is not approved yet. Use /approve before /confirm."
        )
        return
    if not pending:
        restored = task_queue(context)
        if restored and not context.user_data.get("queue_runner_active"):
            await reply_chunks(update, f"Resuming {len(restored)} queued task(s).")
            await run_task_queue(update, context)
            return
        await reply_chunks(
            update,
            (
                "No pending implementation. Use /implement <feature> or /bugfix "
                "<bug> first."
            ),
        )
        return

    if plan_state:
        require_plan_approval(plan_state)
    require_run(pending)
    refusal = repository_mismatch(pending.get("repository_identity"))
    if refusal:
        await reply_chunks(update, refusal)
        return

    task = enqueue_pending_implementation(context, pending)
    context.user_data.pop("pending_implementation", None)
    if plan_state:
        context.user_data.pop("pending_plan", None)

    position = len(task_queue(context))
    await reply_chunks(
        update,
        (
            f"Queued task #{task['id']} at position "
            f"{position}.\n\nBranch:\n{task['branch_name']}"
        ),
    )

    if context.user_data.get("queue_runner_active"):
        return

    await run_task_queue(update, context)


async def run_task_queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Drain queued tasks in FIFO order and release the runner flag."""
    if context.user_data.get("merge_conflict_active"):
        await reply_chunks(update, "Wait for the merge conflict fix to finish.")
        return
    if context.user_data.get("queue_runner_active"):
        return
    context.user_data["queue_runner_active"] = True
    try:
        while task_queue(context):
            reason = recovery_refusal(context.user_data)
            if reason:
                await reply_chunks(update, reason)
                return
            task = task_queue(context)[0]
            refusal = repository_mismatch(task.get("repository_identity"))
            if refusal:
                await reply_chunks(update, refusal)
                return
            require_run(task)
            task_queue(context).pop(0)
            await run_queued_implementation(update, context, task)
    finally:
        context.user_data.pop("queue_runner_active", None)


@serialized_execution
@lifecycle_execution
async def run_queued_implementation(
    update: Update, context: ContextTypes.DEFAULT_TYPE, task: dict
) -> None:
    """Implement one queued task and restore the base branch afterward."""
    refusal = repository_mismatch(task.get("repository_identity"))
    if refusal:
        if task not in task_queue(context):
            task_queue(context).insert(0, task)
        await reply_chunks(update, refusal)
        return
    branch_name = task["branch_name"]
    implementation_agent = normalize_implementation_agent(
        task.get("implementation_agent")
    )
    confirmation_label = task.get("confirmation_label", "implementation")
    owner_task = next(
        (
            item
            for item in context.user_data.get("tasks", [])
            if item.get("id") == task.get("checkpoint_task")
            and item.get("repo")
            == (task.get("repository_identity") or {}).get("project_name")
            and item.get("branch") == branch_name
        ),
        None,
    )
    if owner_task is not None:
        from ai_agent.tasks import set_stage

        set_stage(owner_task, "implementing")
    checkpoint_task = str(owner_task["id"]) if owner_task else ""
    bind_checkpoint(
        checkpoint_task, branch_name, task.get("execution_mode") == "resume"
    )
    from ai_agent.implementation_stop import (
        ImplementationStoppedError,
        stopping_cleanup,
    )

    no_code = False
    stopped = False
    published = False
    preflight_blocked: PreflightBlockedError | None = None
    try:
        if task.get("verification_profile"):
            from ai_agent.verification import run_verification

            if owner_task is None:
                raise RuntimeError("Verification requires a task-bound approved plan")
            set_active_execution(context, branch_name, "Running verification checks")
            await reply_chunks(
                update, "Running approved verification checks; no model invocation."
            )
            try:
                summary = await asyncio.to_thread(
                    run_verification, task["verification_profile"]
                )
            except (ImplementationStoppedError, NoCodeOutcomeError):
                raise
            except (OSError, RuntimeError, ValueError) as error:
                from ai_agent.run_outcomes import blocked_report

                raise NoCodeOutcomeError(blocked_report(str(error))) from error
            await reply_chunks(
                update, summary or "Checks passed; recording the verification result."
            )
            return
        pull_request, commit_sha = await _publish_queued_implementation(
            update, context, task
        )
        published = True
        await asyncio.to_thread(mark_published, pull_request.url)
        set_active_execution(context, branch_name, "Polling CI")
        ci_result = await _watch_ci(update, commit_sha)

        request = _RepairRequest(
            branch_name=branch_name,
            pull_request=pull_request,
            implementation_agent=implementation_agent,
            prompt=partial(build_ci_repair_prompt, task["codex_prompt"]),
            run=partial(invoke, task.get("images", []), repair_implementation),
            images=task.get("images", []),
            commit_message=f"{task['change']} CI repair",
        )
        ci_result, repair_attempt = await _repair_failed_ci(
            update, context, request, ci_result
        )
        if ci_result.state in {"passed", "not_configured"}:
            await asyncio.to_thread(mark_complete)
        if await _report_execution(update, context, ci_result, repair_attempt):
            return
        await reply_chunks(
            update,
            f"Done with {confirmation_label}.\nBranch: {branch_name}\nPR: "
            f"{pull_request.url}",
        )
    except ImplementationStoppedError:
        stopped = True
        raise
    except DenialLoopBlockedError as denial:
        no_code = True
        checkpoint("no_code", outcome="blocked", model_report="unverified")
        record_outcome(context.user_data, branch_name, denial)
        context.application.mark_data_for_update_persistence(
            user_ids=[update.effective_user.id]
        )
        await reply_chunks(update, _denial_loop_reply(denial))
    except NoCodeOutcomeError as outcome:
        no_code = True
        checkpoint("no_code", outcome=outcome.status, model_report="unverified")
        record_outcome(context.user_data, branch_name, outcome)
        context.application.mark_data_for_update_persistence(
            user_ids=[update.effective_user.id]
        )
        if task.get("verification_profile"):
            message = (
                "Verification blocked.\n"
                + outcome.report
                + "\n\nResolve the failed check, then retry verification."
            )
        else:
            message = (
                str(outcome)
                + "\n\nUse the Ops dashboard or Ops bot for server actions. "
                "After resolving the blocker, retry the task."
            )
        await reply_chunks(update, message)
    except PreflightBlockedError as blocked:
        preflight_blocked = blocked
        if not published:
            record_outcome(context.user_data, branch_name, blocked)
            context.application.mark_data_for_update_persistence(
                user_ids=[update.effective_user.id]
            )
        if not blocked.reported:
            await reply_chunks(update, _preflight_reply(blocked))
    except Exception as error:
        if owner_task is not None:
            from ai_agent.tasks import implementation_stop_reason

            phase = (context.user_data.get("active_execution") or {}).get("phase")
            owner_task["stop_reason"] = implementation_stop_reason(error, phase)
        raise
    finally:
        if stopped:
            set_active_execution(
                context, branch_name, "Stopping; preserving saved work"
            )
        else:
            context.user_data.pop("active_execution", None)
        refusal = repository_mismatch(task.get("repository_identity"))
        if refusal:
            if task not in task_queue(context):
                task_queue(context).insert(0, task)
            await reply_chunks(update, refusal)
        elif stopped:
            with stopping_cleanup(context.user_data["active_execution"]):
                restored = await reset_to_base_branch(update)
        else:
            restored = await reset_to_base_branch(update)
        if task.get("verification_profile") and (refusal or not restored):
            from ai_agent.context_sources import ContextBlockedError

            raise ContextBlockedError("Verification cleanup failed; completion refused")
        if owner_task is not None:
            owner_task.pop("stop_requested", None)
        if stopped and owner_task is not None and not refusal and restored:
            from ai_agent.tasks import set_stage

            owner_task["autopilot"] = False
            owner_task["worker_failed"] = True
            set_stage(owner_task, "stopped", "Stopped by owner; saved work preserved.")
        if stopped:
            context.user_data.pop("active_execution", None)
        # The run is terminal on every path (success, failure, timeout or
        # cancellation): forget its notifier slot so a stale attempt id cannot
        # suppress the next run's first progress update.
        clear_progress_state()
        discard_empty = no_code or (preflight_blocked is not None and not published)
        if discard_empty and not refusal and restored:
            try:
                await asyncio.to_thread(discard_empty_branch, branch_name)
            except RuntimeError:
                logger.warning("Could not remove empty branch %s", branch_name)


async def _publish_queued_implementation(
    update: Update, context: ContextTypes.DEFAULT_TYPE, task: dict
) -> tuple[PullRequest, str]:
    """Implement a queued change and publish its pull request."""
    change = task["change"]
    codex_prompt = task["codex_prompt"]
    branch_name = task["branch_name"]
    commit_type = task.get("commit_type", "feat")
    pr_body_label = task.get("pr_body_label", "Plan")
    implementation_agent = normalize_implementation_agent(
        task.get("implementation_agent")
    )
    implementation_agent_name = implementation_agent_label(implementation_agent)
    set_active_execution(context, branch_name, "Checking GitHub configuration")
    await asyncio.to_thread(ensure_github_configured)

    set_active_execution(context, branch_name, f"Running {implementation_agent_name}")
    await reply_chunks(
        update,
        (f"Task #{task['id']} started.\n\nBranch:\n{branch_name}\n\nStatus:\nRUNNING"),
    )
    await report_missing(update, task.get("images", []))
    implementation_result = await asyncio.to_thread(
        invoke,
        task.get("images", []),
        resume_implementation if task.get("execution_mode") == "resume" else implement,
        codex_prompt,
        branch_name,
        implementation_agent,
    )
    notice = set_aside_notice()
    if notice:
        await reply_chunks(update, notice)

    await report_missing(update, task.get("images", []))
    set_active_execution(context, branch_name, "Committing and pushing branch")
    await reply_chunks(update, "Committing and pushing branch...")
    commit_sha = await asyncio.to_thread(push, branch_name, change, commit_type)

    set_active_execution(context, branch_name, "Opening GitHub PR")
    await reply_chunks(update, "Opening GitHub PR...")
    pull_request = await asyncio.to_thread(
        create_pull_request,
        branch_name,
        change,
        codex_prompt,
        commit_type,
        pr_body_label,
    )
    update_last_execution(
        context,
        branch_name,
        implementation_result,
        pull_request.url,
    )

    if get_verbosity(context) != Verbosity.CONCISE:
        await reply_chunks(
            update,
            (
                f"PR opened: {pull_request.url}\nHead: "
                f"{pull_request.head_sha or commit_sha}"
            ),
        )
    return pull_request, commit_sha


async def _watch_ci(update: Update, sha: str) -> CiResult:
    """Capture the application result even when a custom polling adapter is used."""
    result = await watch_ci(update, sha)
    checkpoint("ci", sha=sha, state=result.state, url=getattr(result, "url", None))
    return result


async def reset_to_base_branch(update: Update) -> bool:
    """Report recovery and cleanup failures without replacing the run error."""
    restored = False
    messages = []
    try:
        if await asyncio.to_thread(cleanup_recovery):
            await asyncio.to_thread(return_to_base_branch)
            restored = True
    except Exception:
        messages.append(
            "Cleanup failed; checkout was not safely restored. New runs "
            "require a clean checkout and resolution of any recovery block. "
            "Inspect local recovery refs and preserve remaining edits manually."
        )
    details = recovery_details()
    if details:
        messages.append(details)
    for message in messages:
        # A Telegram failure during cleanup must not replace the provider error.
        logger.warning("%s", message)
        try:
            await reply_chunks(update, message)
        except Exception:
            logger.warning("Could not deliver the repository recovery report")
    return restored


@serialized_execution
@lifecycle_execution
async def fixpr(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Repair failing CI for an open pull request in the active repository."""
    if not require_authorized(update):
        return

    active_text = active_execution_text(context)
    if active_text:
        await reply_chunks(
            update, f"An implementation is already running.\n\n{active_text}"
        )
        return

    if not context.args:
        await choose_pull_request(update, context, "fixpr")
        return
    if not context.args[0].isdigit():
        await reply_chunks(update, "Usage: /fixpr <pr-number>")
        return

    pr_number = int(context.args[0])
    branch_name = ""
    pr_url = ""
    try:
        set_active_execution(
            context, f"PR #{pr_number}", "Checking GitHub configuration"
        )
        await asyncio.to_thread(ensure_github_configured)

        request = await _load_pr_repair(update, context, pr_number)
        if request is None:
            return
        branch_name = request.branch_name
        pr_url = request.pull_request.url
        head_sha = request.pull_request.head_sha

        set_active_execution(context, branch_name, "Polling PR CI")
        await reply_chunks(
            update, f"Checking CI for PR #{pr_number}.\n\nBranch:\n{branch_name}"
        )
        ci_result = await _watch_ci(update, head_sha)

        ci_result, repair_attempt = await _repair_failed_ci(
            update, context, request, ci_result
        )
        if repair_attempt and await _report_execution(
            update, context, ci_result, repair_attempt
        ):
            return

        if ci_result.state == "passed":
            await reply_chunks(
                update, f"PR #{pr_number} CI is already passing.\n{pr_url}"
            )
        elif ci_result.state == "not_configured":
            await reply_chunks(update, f"{ci_result.summary}\n{pr_url}")
        else:
            await reply_chunks(
                update,
                f"PR #{pr_number} CI did not fail within the polling window.\n{pr_url}",
            )
    except DenialLoopBlockedError as denial:
        await reply_chunks(update, _denial_loop_reply(denial))
    except PreflightBlockedError as blocked:
        if not blocked.reported:
            await reply_chunks(update, _preflight_reply(blocked))
    finally:
        context.user_data.pop("active_execution", None)
        clear_progress_state()
        await reset_to_base_branch(update)


async def _load_pr_repair(
    update: Update, context: ContextTypes.DEFAULT_TYPE, pr_number: int
) -> _RepairRequest | None:
    """Validate an open same-repository PR and build its repair request."""
    repository = active_project().github_repository
    pull_data = await asyncio.to_thread(
        github_request, "GET", f"/repos/{repository}/pulls/{pr_number}"
    )
    if pull_data.get("state") != "open":
        await reply_chunks(update, f"PR #{pr_number} is not open.")
        return None

    head = pull_data.get("head") or {}
    head_repo = (head.get("repo") or {}).get("full_name")
    branch_name = str(head.get("ref") or "")
    validate_branch_name(branch_name)
    if head_repo != repository:
        await reply_chunks(
            update,
            f"PR #{pr_number} is from {head_repo or 'an unknown repository'}.\n"
            f"/fixpr can only push to branches in {repository}.",
        )
        return None

    pr_url = str(pull_data.get("html_url") or "")
    head_sha = str(head.get("sha") or "")
    attempt = current_attempt.get()
    if attempt:
        attempt.state["branch"] = branch_name
        attempt.save()
    checkpoint("pr", number=pr_number, url=pr_url, sha=head_sha)
    title = str(pull_data.get("title") or f"PR #{pr_number}")
    body = str(pull_data.get("body") or "")
    implementation_agent = current_implementation_agent(context)
    return _RepairRequest(
        branch_name=branch_name,
        pull_request=PullRequest(pr_number, pr_url, head_sha),
        implementation_agent=implementation_agent,
        prompt=partial(build_fix_pr_repair_prompt, pr_number, title, body),
        run=repair_pull_request_branch,
        commit_message=f"PR #{pr_number} CI repair",
        is_existing_pr=True,
    )


@dataclass(frozen=True)
class _RepairRequest:
    """Hold branch and provider details for one CI repair sequence."""

    branch_name: str
    pull_request: PullRequest
    implementation_agent: str
    prompt: Callable[[str], str]
    run: Callable[[str, str, str], ImplementationResult]
    commit_message: str
    is_existing_pr: bool = False
    images: list[dict] | None = None


async def _repair_failed_ci(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    request: _RepairRequest,
    ci_result: CiResult,
) -> tuple[CiResult, int]:
    """Repair failed builds up to the budget, polling each pushed commit."""
    repair_attempt = 0
    label = "PR repair" if request.is_existing_pr else "repair"
    failure_label = "PR CI failure" if request.is_existing_pr else "CI failure"
    push_label = "PR repair" if request.is_existing_pr else "CI repair"
    while ci_result.state == "failed" and repair_attempt < CI_FIX_ATTEMPTS:
        repair_attempt += 1
        attempt = f"{repair_attempt}/{CI_FIX_ATTEMPTS}"
        set_active_execution(
            context,
            request.branch_name,
            f"Repairing {failure_label} (attempt {attempt})",
        )
        await reply_chunks(update, f"CI failed. Running {label} attempt {attempt}...")
        failure_context = await asyncio.to_thread(
            build_failure_context, request.pull_request.number, ci_result
        )
        await report_missing(update, request.images or [])
        try:
            result = await asyncio.to_thread(
                request.run,
                request.prompt(failure_context),
                request.branch_name,
                request.implementation_agent,
            )
        except PreflightBlockedError as blocked:
            await reply_chunks(update, _preflight_reply(blocked))
            blocked.reported = True
            raise
        await report_missing(update, request.images or [])
        set_active_execution(
            context, request.branch_name, f"Pushing {push_label} (attempt {attempt})"
        )
        commit_sha = await asyncio.to_thread(
            push, request.branch_name, request.commit_message, "fix"
        )
        update_last_execution(
            context, request.branch_name, result, request.pull_request.url
        )
        set_active_execution(
            context,
            request.branch_name,
            f"Polling CI after {label} (attempt {attempt})",
        )
        ci_result = await _watch_ci(update, commit_sha)
    return ci_result, repair_attempt


async def _report_execution(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    ci_result: CiResult,
    repair_attempt: int,
) -> bool:
    """Update the captured test result and report completion when output exists."""
    execution = last_execution(context)
    if execution is None:
        return False
    tests = {"passed": "PASS", "failed": "FAIL"}.get(ci_result.state, "UNKNOWN")
    execution = replace(execution, tests=tests)
    context.user_data["last_execution"] = execution
    if ci_result.state in {"passed", "not_configured"}:
        await reply_chunks(update, final_ci_status_message(ci_result))
    if ci_result.state == "failed":
        await reply_chunks(
            update, failed_ci_exhausted_message(ci_result, repair_attempt)
        )
    await reply_chunks(update, render_completion(execution, get_verbosity(context)))
    return True
