"""Handle plan revisions and bugfix clarification."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict

from telegram import Update
from telegram.ext import ContextTypes

from ai_agent.bot.image_intake import report_missing
from ai_agent.bot.state import (
    current_planning_agent,
    forget_pending_implementation,
    planning_guard,
    set_pending_from_plan,
    think,
)
from ai_agent.bot.transport import (
    prompt_for_arguments,
    reply_chunks,
    require_authorized,
)
from ai_agent.bugfix_scope import BugfixReview, parse_bugfix_review
from ai_agent.context_lifecycle import (
    approve_plan,
    current_context,
    packet_receipt,
    run_binding,
    spec_from_request,
)
from ai_agent.context_packets import build_packet
from ai_agent.image_delivery import invoke
from ai_agent.plan_scope import scope_warning
from ai_agent.plan_state import (
    PlanState,
    capture_repository_identity,
    new_plan_state,
    parse_plan_document,
    render_history,
    render_plan,
    repository_mismatch,
    revise_plan_state,
    verification_blocker,
)
from ai_agent.planner import (
    assess_bugfix_report,
    build_bugfix_prompt,
    plan_feature,
    planning_agent_label,
    revise_feature_plan,
)
from ai_agent.projects import active_project
from ai_agent.task_ai import capture
from ai_agent.task_reopen import enforce_attempt_branch
from ai_agent.task_split import SplitError, split_pending
from ai_agent.tasks import find_task
from ai_agent.workflow import slugify_branch_name
from ai_agent_common import keyboard

logger = logging.getLogger(__name__)


async def _reply_plan(update: Update, plan: PlanState, text: str) -> None:
    """Offer a revision directly when verification blocks approval."""
    if verification_blocker(plan):
        await reply_chunks(
            update, text, reply_markup=keyboard([("Revise plan", "command:discuss")])
        )
    else:
        await reply_chunks(update, text)


async def plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Create a pending plan from the requested feature."""
    if not require_authorized(update):
        return
    feature = " ".join(context.args).strip()
    if not feature:
        await prompt_for_arguments(
            update, context, "plan", "Describe the feature to plan."
        )
        return

    with planning_guard(context, identity=capture_repository_identity()):
        identity = capture_repository_identity()
        provider = current_planning_agent(context)
        await reply_chunks(update, f"Planning with {planning_agent_label(provider)}...")
        task = find_task(context.user_data, context.user_data.get("planning_task", ""))
        images = (task or {}).get("images", [])
        await report_missing(update, images)
        planning_ai = capture(provider, "planner")
        plan_text = await think(
            context, "plan", feature, invoke, images, plan_feature, feature, provider
        )
        await report_missing(update, images)
        plan_state = new_plan_state(feature, plan_text, identity)
        plan_state.planning_ai = planning_ai
        enforce_attempt_branch(task, plan_state, context.user_data.get("tasks", []))
        plan_state.images = list(images)
        context.user_data["pending_plan"] = plan_state
        forget_pending_implementation(context)
        await _reply_plan(update, plan_state, render_plan(plan_state))


async def discuss(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Revise the pending plan using the supplied feedback."""
    if not require_authorized(update):
        return
    plan_state = context.user_data.get("pending_plan")
    if not plan_state:
        await reply_chunks(update, "No pending plan. Use /plan <feature> first.")
        return

    refusal = repository_mismatch(plan_state.repository_identity)
    if refusal:
        logger.warning("Plan action rejected for %s: %s", plan_state.id, refusal)
        await reply_chunks(update, refusal)
        return

    feedback = " ".join(context.args).strip()
    if not feedback:
        await prompt_for_arguments(
            update, context, "discuss", "Describe the changes to the current plan."
        )
        return

    with planning_guard(
        context,
        identity=plan_state.repository_identity,
        context_spec=plan_state.context_spec,
    ):
        provider = current_planning_agent(context)
        await reply_chunks(
            update, f"Revising plan with {planning_agent_label(provider)}..."
        )
        await report_missing(update, plan_state.images)
        planning_ai = capture(provider, "planner")
        plan_text = await think(
            context,
            "revise",
            plan_state.feature,
            invoke,
            plan_state.images,
            revise_feature_plan,
            plan_state.feature,
            plan_state.plan_text,
            feedback,
            provider,
        )
        await report_missing(update, plan_state.images)
        revised = revise_plan_state(plan_state, plan_text)
        revised.planning_ai = planning_ai
        task = next(
            (
                t
                for t in context.user_data.get("tasks", [])
                if t.get("plan_id") == revised.id
            ),
            None,
        )
        if task is not None:
            task["planning_ai"] = planning_ai
        enforce_attempt_branch(task, revised, context.user_data.get("tasks", []))
        context.user_data["pending_plan"] = revised
        forget_pending_implementation(context)
        await _reply_plan(
            update,
            revised,
            f"Plan updated (Revision {revised.revision})\n\n{render_plan(revised)}",
        )


def _not_here(plan_state: PlanState) -> str | None:
    """Why this plan can't run in the active project, or None if it can."""
    from ai_agent.repository_scope import review

    problems = review(plan_state)
    if problems:
        return (
            "Repository scope review required: "
            + " ".join(problems)
            + " Revise the plan before approval."
        )
    document = parse_plan_document(plan_state.plan_text, plan_state.feature)
    blocker = verification_blocker(plan_state)
    if blocker:
        return blocker
    names = [item["name"] for item in document.repositories]
    if not names:
        return None
    active = active_project().name
    if active in names:
        return None
    return (
        f"This plan does not change {active}, so it can't run here. Use /split "
        "to make one task per repository, or /discuss to revise it."
    )


async def approve(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Approve the current plan revision without starting implementation."""
    if not require_authorized(update):
        return
    plan_state = context.user_data.get("pending_plan")
    if not plan_state:
        await reply_chunks(update, "No pending plan. Use /plan <feature> first.")
        return

    refusal = repository_mismatch(plan_state.repository_identity) or _not_here(
        plan_state
    )
    if refusal:
        logger.warning("Plan approval rejected for %s: %s", plan_state.id, refusal)
        await _reply_plan(update, plan_state, refusal)
        return

    approve_plan(plan_state)
    context.user_data["pending_plan"] = plan_state
    set_pending_from_plan(context, plan_state)
    document = parse_plan_document(plan_state.plan_text, plan_state.feature)
    await reply_chunks(
        update,
        (
            f"Plan approved.\n\nBranch:\n{document.branch}\n\nCommands:\n- /confirm "
            f"to enqueue\n- /cancel"
        ),
    )


async def split(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Turn the pending multi-repository plan into one task per repository."""
    if not require_authorized(update):
        return
    try:
        reply = split_pending(context.user_data)
    except SplitError as error:
        reply = str(error)
    await reply_chunks(update, reply)


async def showplan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the current pending plan."""
    if not require_authorized(update):
        return
    plan_state = context.user_data.get("pending_plan")
    if not plan_state:
        await reply_chunks(update, "No pending plan.")
        return
    await _reply_plan(update, plan_state, render_plan(plan_state))


async def history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the pending plan revision history."""
    if not require_authorized(update):
        return
    plan_state = context.user_data.get("pending_plan")
    if not plan_state:
        await reply_chunks(update, "No pending plan history.")
        return
    await reply_chunks(update, render_history(plan_state))


async def implement_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Create an approved plan and wait for confirmation."""
    if not require_authorized(update):
        return
    feature = " ".join(context.args).strip()
    if not feature:
        await prompt_for_arguments(
            update, context, "implement", "Describe the feature to implement."
        )
        return

    with planning_guard(context, identity=capture_repository_identity()):
        identity = capture_repository_identity()
        provider = current_planning_agent(context)
        await reply_chunks(update, f"Planning with {planning_agent_label(provider)}...")
        planning_ai = capture(provider, "planner")
        plan_text = await think(
            context, "implement", feature, plan_feature, feature, provider
        )
        plan_state = new_plan_state(feature, plan_text, identity)
        plan_state.planning_ai = planning_ai
        refusal = repository_mismatch(plan_state.repository_identity) or _not_here(
            plan_state
        )
        if refusal:
            context.user_data["pending_plan"] = plan_state  # kept for /split
            text = render_plan(plan_state)
            await _reply_plan(
                update, plan_state, text if refusal in text else f"{text}\n\n{refusal}"
            )
            return

        approve_plan(plan_state)
        context.user_data["pending_plan"] = plan_state
        set_pending_from_plan(context, plan_state)
        document = parse_plan_document(plan_state.plan_text, plan_state.feature)

        await reply_chunks(
            update,
            f"{render_plan(plan_state)}\n\n"
            "Plan approved for the existing /implement flow.\n\n"
            f"Pending branch: {document.branch}\n"
            "Send /confirm to enqueue this task, or /cancel to discard this request.",
        )


async def bugfix_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Assess a bug report and request clarification when needed."""
    if not require_authorized(update):
        return
    bug = " ".join(context.args).strip()
    if not bug:
        await prompt_for_arguments(
            update, context, "bugfix", "Describe the bug and the expected behavior."
        )
        return

    with planning_guard(context, identity=capture_repository_identity()):
        identity = capture_repository_identity()
        images = list(getattr(update.message, "images", []) or [])
        # Own the uploads before yielding; failed assessments remain retryable.
        context.user_data["pending_bugfix_clarification"] = {
            "repository_identity": identity,
            "bug": bug,
            "branch_source": bug,
            "questions": "Assessment incomplete. Retry with /answer <details>.",
            "images": images,
        }
        await reply_chunks(update, "Checking whether the bug report is actionable...")
        await report_missing(update, images)
        questions = await think(
            context,
            "bugfix",
            bug,
            invoke,
            images,
            get_bugfix_questions,
            bug,
            current_planning_agent(context),
        )
        await report_missing(update, images)
        review = questions if isinstance(questions, BugfixReview) else None
        questions = review.questions if review else questions
        if questions:
            context.user_data["pending_bugfix_clarification"] = {
                "repository_identity": identity,
                "bug": bug,
                "branch_source": bug,
                "questions": questions,
                "images": images,
            }
            await reply_chunks(
                update,
                f"I need a bit more detail before running Codex:\n{questions}\n\n"
                "Reply with /answer <details>, or /cancel to discard this request.",
            )
            return

        await prepare_bugfix(update, context, bug, bug, identity, images, review)


async def answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Apply answers to pending bugfix clarification questions."""
    if not require_authorized(update):
        return
    pending = context.user_data.get("pending_bugfix_clarification")
    if not pending:
        await reply_chunks(
            update, "No pending bugfix questions. Use /bugfix <bug> first."
        )
        return

    refusal = repository_mismatch(pending.get("repository_identity"))
    if refusal:
        await reply_chunks(update, refusal)
        return

    details = " ".join(context.args).strip()
    if not details:
        await prompt_for_arguments(
            update, context, "answer", "Provide the answers to the bugfix questions."
        )
        return

    with planning_guard(context, identity=capture_repository_identity()):
        images = list(pending.get("images") or [])
        await report_missing(update, images)
        combined_bug = f"{pending['bug']}\n\nUser clarification:\n{details}"
        branch_source = pending.get("branch_source", pending["bug"])
        await reply_chunks(update, "Checking the updated bug report...")
        questions = await think(
            context,
            "answer",
            branch_source,
            invoke,
            images,
            get_bugfix_questions,
            combined_bug,
            current_planning_agent(context),
        )
        await report_missing(update, images)
        review = questions if isinstance(questions, BugfixReview) else None
        questions = review.questions if review else questions
        if questions:
            context.user_data["pending_bugfix_clarification"] = {
                "repository_identity": dict(pending["repository_identity"]),
                "bug": combined_bug,
                "branch_source": branch_source,
                "questions": questions,
                "images": images,
            }
            await reply_chunks(
                update,
                f"I still need more detail:\n{questions}\n\n"
                "Reply with /answer <details>, or /cancel to discard this request.",
            )
            return

        await prepare_bugfix(
            update,
            context,
            combined_bug,
            branch_source,
            pending["repository_identity"],
            images,
            review,
        )


def get_bugfix_questions(bug: str, provider: str | None = None) -> BugfixReview:
    """Return clarification and scope advice from the selected planner."""
    return parse_bugfix_review(assess_bugfix_report(bug, provider), bug)


async def prepare_bugfix(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    bug: str,
    branch_source: str,
    identity: dict[str, str] | None = None,
    images: list[dict] | None = None,
    review: BugfixReview | None = None,
) -> None:
    """Prepare pending implementation data for a bugfix branch."""
    from ai_agent.repository_scope import requested

    if len(requested(bug)) > 1:
        await reply_chunks(
            update,
            "This bug report names several repositories. Use /plan with the same "
            "request so each repository is accounted for and implementation work "
            "can be split before approval. No implementation was queued.",
        )
        return
    with planning_guard(context, identity=capture_repository_identity()):
        identity = (
            dict(identity) if identity is not None else capture_repository_identity()
        )
        bugfix_prompt = await asyncio.to_thread(build_bugfix_prompt, bug)
        branch_name = slugify_branch_name(branch_source, "bugfix")

        receipt = packet_receipt.get() or {}
        context.user_data["pending_implementation"] = {
            "repository_identity": identity,
            "context_spec": spec_from_request(current_context.get()),
            "context_packet": receipt.get("packet"),
            "packet_metadata": receipt.get("packet_metadata"),
            "change": bug,
            "images": list(images or []),
            "codex_prompt": bugfix_prompt,
            "branch_name": branch_name,
            "commit_type": "fix",
            "pr_body_label": "Bug fix prompt",
            "confirmation_label": "bug fix",
        }

        pending = context.user_data["pending_implementation"]
        request = current_context.get()
        if request is not None:
            pending["approval_binding"] = {
                "sources": asdict(build_packet(request).reference)
            }
        pending["run_binding"] = run_binding(pending)
        context.user_data.pop("pending_bugfix_clarification", None)
        scope_text = ""
        if review:
            context.user_data["pending_implementation"]["scope_assessment"] = (
                review.scope_assessment
            )
            warning = scope_warning(review.scope_assessment)
            if warning:
                # Bugfixes await /confirm directly, without a revisable plan.
                warning[-1] = (
                    "To narrow this fix, use /cancel then /plan for one milestone. "
                    "You may also /confirm the full scope. No tasks were split."
                )
                scope_text = "\n".join(warning) + "\n\n"
        await reply_chunks(
            update,
            scope_text + f"Pending bug fix branch: {branch_name}\n"
            "Send /confirm to enqueue this task, or /cancel to discard this request.",
        )
