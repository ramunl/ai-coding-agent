"""Follow each task's pull request on GitHub: open, merged or closed.

Every few minutes this asks GitHub about the branch of each task in the "pr"
or "ended" stage: merged -> "done", closed or confirmed absent -> "stopped",
open -> "pr". Failed or malformed lookups leave the task unchanged.
Read-only requests.

Each lookup is classified into an explicit evidence state (see
task_pull_evidence): absent, verified, mismatched or unavailable. Only an
absent answer (GitHub confirmed no pull request) may settle a task; a failed
lookup or an unmatched PR is left for the next pass or owner reconciliation.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import MutableMapping
from datetime import datetime
from typing import Any

from ai_agent.github import github_request
from ai_agent.projects import get_project
from ai_agent.task_pull_evidence import EvidenceStatus, PullEvidence
from ai_agent.tasks import set_stage, tasks_of

logger = logging.getLogger(__name__)

POLL_SECONDS = 300
# A run that just ended unseen is settled sooner: the owner is likely watching.
ENDED_POLL_SECONDS = 30


def _epoch(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def pull_state(repository: str, branch: str) -> dict | None:
    """The newest pull request from branch in repository, or None if there is none."""
    owner = repository.split("/", 1)[0]
    pulls = github_request(
        "GET",
        f"/repos/{repository}/pulls",
        query={"head": f"{owner}:{branch}", "state": "all", "per_page": "5"},
    )
    if not isinstance(pulls, list):
        raise ValueError("Invalid GitHub pull request list")
    if not pulls:
        return None
    pull = pulls[0]  # GitHub lists the newest first
    if not isinstance(pull, dict) or pull.get("state") not in ("open", "closed"):
        raise ValueError("Invalid GitHub pull request state")
    if not isinstance(pull.get("html_url"), str) or not pull["html_url"]:
        raise ValueError("Invalid GitHub pull request URL")
    merged_at = _epoch(pull.get("merged_at"))
    if pull.get("merged_at") is not None and merged_at is None:
        raise ValueError("Invalid GitHub pull request merge timestamp")
    return {
        "url": pull.get("html_url"),
        "head_sha": (pull.get("head") or {}).get("sha"),
        "state": "merged" if merged_at is not None else pull.get("state"),
        "merged_at": merged_at,
        "merge_commit": pull.get("merge_commit_sha") if merged_at is not None else None,
    }


def apply_pull(task: dict, pull: dict | None) -> bool:
    """Move a task by its pull request's state; True if anything changed.

    Accepts both the branch-search shape (``state`` in open/closed/merged) and
    the exact-PR facts shape (``merged`` bool plus ``state`` open/closed), so a
    verified archived PR can be applied without weakening its identity checks.
    """
    before = dict(task)
    if pull is None:
        if task.get("stage") not in ("pr", "ended"):
            return False
        for key in ("pr_url", "merged_at", "merge_commit"):
            task.pop(key, None)
        set_stage(
            task,
            "stopped",
            "the run ended without a pull request; GitHub confirmed none",
        )
        return True
    if not isinstance(pull, dict):
        raise ValueError("Invalid pull request state")
    state = pull.get("state")
    merged = pull.get("merged")
    if isinstance(merged, bool) and state in ("open", "closed"):
        state = "merged" if merged else state
    if state not in ("open", "closed", "merged"):
        raise ValueError("Invalid pull request state")
    if pull.get("url"):
        task["pr_url"] = pull["url"]
    if state == "merged":
        task["merged_at"] = pull.get("merged_at")
        task["merge_commit"] = pull.get("merge_commit")
        set_stage(task, "done")
    elif state == "closed":
        set_stage(task, "stopped", "the pull request was closed without merging")
    elif state == "open" and task.get("stage") in {"ended", "stopped"}:
        set_stage(task, "pr")
    return task != before


def archived_attempt(task: dict) -> tuple[Any, Any]:
    """Decode and re-read the pinned attempt; raises on ownership mismatch."""
    if not task.get("context_handoff"):
        raise ValueError("No archived attempt")
    from ai_agent.context_models import AttemptSnapshot
    from ai_agent.context_store import ContextStore
    from ai_agent.context_validation import decode_dependency
    from ai_agent.dependency_evidence import CHAT_ID

    ref = task["context_handoff"]
    dependency = decode_dependency(
        {"task_id": task["id"], "scope": ref["scope"], "attempt": ref},
        str(CHAT_ID),
    )
    record = ContextStore(dependency.scope).get(
        "attempt", dependency.attempt.record_id, dependency.attempt.revision
    )
    if not isinstance(record, AttemptSnapshot):
        raise ValueError("Attempt record missing or invalid")
    if record.task_id != task["id"]:
        raise ValueError("Attempt task identity mismatch")
    if record.attempt_id != dependency.attempt.record_id:
        raise ValueError("Attempt ownership mismatch")
    return dependency.scope.repository, record


def attempt_pull(task: dict, repository: str, pull: dict | None) -> dict | None:
    """Bind modern task tracking to archived work, never just a reused branch."""
    if pull is None:
        return None
    if not task.get("context_handoff"):
        # Modern runs require their own archived result. A branch-only lookup
        # cannot establish completion while that result is missing.
        return None if (task.get("run") or {}).get("context_spec") else pull
    archived_repository, record = archived_attempt(task)
    if (
        archived_repository is None
        or archived_repository.github_repository != repository
    ):
        raise ValueError("Attempt repository mismatch")
    commits = {e.locator for e in record.evidence if e.source == "commit"}
    urls = {e.locator for e in record.evidence if e.source == "pull_request"}
    if pull.get("head_sha") not in commits or (urls and pull["url"] not in urls):
        return None
    return pull


def evidence_for(task: dict, repository: str) -> PullEvidence:
    """Classify this task's PR lookup into one explicit evidence state.

    An archived PR URL is authoritative: that exact PR is re-checked. Branch
    searches only discover a candidate when no archived URL is recorded, and a
    discovered PR still has to match the archived attempt before it may apply.
    """
    if task.get("context_handoff"):
        try:
            archived_repository, record = archived_attempt(task)
        except Exception as error:
            return PullEvidence(EvidenceStatus.UNAVAILABLE, reason=str(error))
        if (
            archived_repository is None
            or archived_repository.github_repository != repository
        ):
            return PullEvidence(
                EvidenceStatus.MISMATCHED, reason="Attempt repository mismatch"
            )
        commits = {e.locator for e in record.evidence if e.source == "commit"}
        urls = {e.locator for e in record.evidence if e.source == "pull_request"}
        if urls:
            url = next(iter(urls))
            try:
                facts = pull_facts(repository, url)
            except Exception as error:
                return PullEvidence(EvidenceStatus.UNAVAILABLE, reason=str(error))
            if not commits:
                return PullEvidence(
                    EvidenceStatus.MISMATCHED,
                    pull=facts,
                    reason=(
                        "archived attempt lacks commit evidence; "
                        "owner reconciliation required"
                    ),
                )
            if facts["head"] not in commits:
                return PullEvidence(
                    EvidenceStatus.MISMATCHED,
                    pull=facts,
                    reason=(
                        "PR head differs from the archived attempt; "
                        "use reconcile_task for owner review of the repaired head"
                    ),
                )
            return PullEvidence(
                EvidenceStatus.VERIFIED,
                pull=facts,
                reason="exact archived PR verified",
            )
    try:
        discovered = pull_state(repository, task["branch"])
    except Exception as error:
        return PullEvidence(EvidenceStatus.UNAVAILABLE, reason=str(error))
    if discovered is None:
        return PullEvidence(
            EvidenceStatus.ABSENT, reason="GitHub confirmed no pull request"
        )
    try:
        bound = attempt_pull(task, repository, discovered)
    except Exception as error:
        return PullEvidence(EvidenceStatus.UNAVAILABLE, reason=str(error))
    if bound is None:
        return PullEvidence(
            EvidenceStatus.MISMATCHED,
            pull=discovered,
            reason="existing PR does not match the archived attempt",
        )
    return PullEvidence(
        EvidenceStatus.VERIFIED,
        pull=bound,
        reason="branch-discovered PR bound to the attempt",
    )


async def check_once(data: MutableMapping) -> bool:
    """Ask GitHub about every task waiting on its pull request; True if any moved."""
    changed = False
    for task, identity in [
        (t, (t.get("attempt", 1), t["branch"], t["stage"]))
        for t in tasks_of(data)
        if (
            t.get("stage") in ("pr", "ended")
            or (t.get("stage") == "stopped" and t.get("context_handoff"))
        )
        and t.get("branch")
    ]:
        try:
            repository = (
                await asyncio.to_thread(get_project, task["repo"])
            ).github_repository
            evidence = await asyncio.to_thread(evidence_for, task, repository)
        except Exception as error:  # one repo failing must not stop the others
            logger.warning(
                "Task %s: pull request check failed: %s", task.get("id"), error
            )
            continue
        if not any(t is task for t in tasks_of(data)) or identity != (
            task.get("attempt", 1),
            task.get("branch"),
            task.get("stage"),
        ):
            continue
        pull = evidence.pull
        if pull and task.get("pr_url") and pull.get("url") == task["pr_url"]:
            state = "merged" if pull.get("merged") is True else pull.get("state")
            if state in {"merged", "closed"}:
                observation = {"url": pull["url"], "state": state}
                if task.get("closed_pr") != observation:
                    task["closed_pr"] = observation
                    changed = True
            elif state == "open" and task.pop("closed_pr", None) is not None:
                changed = True
        if evidence.status is EvidenceStatus.VERIFIED:
            changed |= apply_pull(task, evidence.pull)
        elif evidence.status is EvidenceStatus.ABSENT:
            changed |= apply_pull(task, None)
        else:
            logger.warning(
                "Task %s: PR evidence %s: %s",
                task.get("id"),
                evidence.status.value,
                evidence.reason,
            )
    return changed


async def track_forever(
    ptb_app: Any,
    owner_id: int,
    interval: float = POLL_SECONDS,
    *,
    wakeup: asyncio.Event | None = None,
) -> None:
    """Check pull requests until cancelled; a failing pass is logged and retried."""
    signal = wakeup if wakeup is not None else asyncio.Event()
    while True:
        signal.clear()
        try:
            data = ptb_app.user_data.get(owner_id)
            if data is not None and await check_once(data):
                ptb_app.mark_data_for_update_persistence(user_ids=owner_id)
        except Exception as error:
            logger.warning("Pull request tracking failed (will retry): %s", error)
        data = ptb_app.user_data.get(owner_id) or {}
        waiting = any(task.get("stage") == "ended" for task in data.get("tasks") or [])
        delay = min(interval, ENDED_POLL_SECONDS) if waiting else interval
        try:
            await asyncio.wait_for(signal.wait(), timeout=delay)
        except TimeoutError:
            pass


def pull_facts(repository: str, url: str) -> dict:
    """Fresh exact-PR facts by number/URL/repository; no archived-head binding."""
    match = re.fullmatch(
        r"https://github\.com/" + re.escape(repository) + r"/pull/([1-9][0-9]*)", url
    )
    if not match:
        raise ValueError("Missing identity-bound PR evidence")
    number = int(match[1])
    pull = github_request(
        "GET", f"/repos/{repository}/pulls/{number}", timeout=10, max_bytes=256 * 1024
    )
    if (
        pull.get("number") != number
        or pull.get("html_url") != url
        or pull.get("base", {}).get("repo", {}).get("full_name") != repository
        or pull.get("head", {}).get("repo", {}).get("full_name") != repository
        or not isinstance(pull.get("head", {}).get("sha"), str)
        or not re.fullmatch(r"[0-9a-f]{40}", pull["head"]["sha"])
        or pull.get("state") not in {"open", "closed"}
        or type(pull.get("draft")) is not bool
        or type(pull.get("merged")) is not bool
    ):
        raise ValueError("PR identity or state is incomplete")
    merged_at = _epoch(pull.get("merged_at"))
    merged = pull["merged"] and pull["state"] == "closed" and merged_at is not None
    if pull["merged"] != (merged_at is not None) or (
        pull["merged"] and (not merged or merged_at > time.time())
    ):
        raise ValueError("Invalid merge evidence")
    return {
        "reviewable": pull["state"] == "open"
        and not pull["draft"]
        and not pull["merged"],
        "merged": merged,
        "merge_commit": pull.get("merge_commit_sha"),
        "merged_at": merged_at,
        "state": pull["state"],
        "head": pull["head"]["sha"],
        "url": url,
        "checked_at": time.time(),
    }


def verified_pull(repository: str, url: str, head_sha: str | set[str]) -> dict:
    """Fresh exact-PR facts; branch names and cached display stages are insufficient.

    Reviewable means open, explicitly non-draft, and bound to the archived
    attempt head in the captured repository. It does not claim CI or approval.
    A merged PR may have received repairs after archival. In that case GitHub
    must confirm that its final head descends from every archived commit.
    """
    heads = {head_sha} if isinstance(head_sha, str) else head_sha
    if (
        not isinstance(heads, set)
        or not heads
        or not all(
            isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in heads
        )
    ):
        raise ValueError("Missing identity-bound PR evidence")
    facts = pull_facts(repository, url)
    if facts["head"] in heads:
        return facts
    if not facts["merged"]:
        raise ValueError("PR head does not match the archived identity")
    for commit in sorted(heads):
        # Page two omits the first page's file patches. Comparison metadata
        # covers the full pair of pinned SHAs even when this page is empty.
        comparison = github_request(
            "GET",
            f"/repos/{repository}/compare/{commit}...{facts['head']}",
            query={"page": "2", "per_page": "1"},
            timeout=10,
            max_bytes=256 * 1024,
        )
        if (
            not isinstance(comparison, dict)
            or comparison.get("status") != "ahead"
            or (comparison.get("base_commit") or {}).get("sha") != commit
            or (comparison.get("merge_base_commit") or {}).get("sha") != commit
        ):
            raise ValueError("Merged PR head does not contain the archived identity")
    return facts
