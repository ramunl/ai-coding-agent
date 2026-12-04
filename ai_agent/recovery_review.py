"""Owner review of interrupted attempts, using only application observations."""

import re
import subprocess

from ai_agent.context_attempts import unfinished
from ai_agent.context_models import Scope
from ai_agent.context_recovery import _observe, _recovery_lease, _restore_attempt
from ai_agent.context_store import ContextStore
from ai_agent.shell import run


def rejected_line(output: str, branch: str) -> bool:
    """Recognize Git's explicit rejection of the exact source and target ref."""
    ref = re.escape(branch)
    return bool(
        re.search(
            rf"^ ! \[rejected\]\s+{ref} -> {ref} \((?:fetch first|non-fast-forward)\)$",
            output,
            re.MULTILINE,
        )
    )


def _rejected(state: dict) -> bool:
    events = list(state["events"].values())
    stages = [event["stage"] for event in events]
    if (
        state.get("handoff")
        or not {"commit", "push_intent", "crash"} <= set(stages)
        or set(stages) & {"push", "pr_intent", "pr"}
        or stages.count("push_intent") != 1
    ):
        return False
    if "push_rejected" in stages:
        commit = next(e["facts"] for e in events if e["stage"] == "commit")
        return any(
            e["stage"] == "push_rejected"
            and e["facts"].get("sha") == commit.get("sha")
            and e["facts"].get("branch") == state["branch"]
            for e in events
        )
    # Older journals stored only the exception class. Accept the exact backend
    # failure from the service journal near this attempt's crash, or fail closed.
    branch = state["branch"]
    repo = state["spec"]["scope"]["repository"]["github_repository"]
    crash = next(e for e in events if e["stage"] == "crash")
    when = int(crash["observed_at"])
    try:
        log = subprocess.run(
            [
                "journalctl",
                "-u",
                "ai-coding-agent.service",
                "--since",
                f"@{when - 2}",
                "--until",
                f"@{when + 3}",
                "-o",
                "cat",
                "--no-pager",
                "-n",
                "60",
            ],
            capture_output=True,
            timeout=5,
            text=True,
            check=True,
        ).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    prefix = (
        "ERROR ai_agent.bot.work_actions: Work started from the dashboard failed: "
        f"Command failed (1): git push origin {branch}\nTo https://github.com/{repo}.git\n"
    )
    _, found, tail = log.partition(prefix)
    return bool(found and rejected_line(tail.split("\n", 1)[0], branch))


def _summary(state: dict) -> dict:
    events = list(state["events"].values())
    commits = {e["facts"].get("sha") for e in events if e["stage"] == "commit"}
    sha = next(iter(commits)) if len(commits) == 1 else ""
    return {
        "attempt": state["attempt_id"],
        "task": state["spec"]["task_id"],
        "branch": state["branch"],
        "sha": sha,
        "stage": max(events, key=lambda e: e["observed_at"])["stage"]
        if events
        else "start",
        "rejected": bool(re.fullmatch("[0-9a-f]{40}", sha or "") and _rejected(state)),
    }


def review_action(data: dict, owner: int, action: str, args: dict) -> str:
    """Inspect pending attempts or resolve the exact attempt reviewed by the owner."""
    from ai_agent.context_recovery import recovery_lock

    store = ContextStore(Scope(str(owner)))
    with recovery_lock:
        rows = unfinished(store)
        if not data.get("context_recovery_pending"):
            raise ValueError("No context recovery is pending.")
        if action != "review_recovery":
            attempt_id = args["attempt"]
            if not any(
                r["attempt"] == attempt_id for r in data.get("recovery_review", [])
            ):
                raise ValueError("Review recovery again before choosing an attempt.")
            state = next((s for s in rows if s["attempt_id"] == attempt_id), None)
            if state is None:
                raise ValueError("This attempt is no longer pending.")
            identity = state["spec"]["scope"]["repository"]
            with _recovery_lease(identity) as root:
                current = next(
                    (s for s in unfinished(store) if s["attempt_id"] == attempt_id),
                    None,
                )
                if current != state:
                    raise ValueError("The attempt changed. Review recovery again.")
                if action == "record_failed_push":
                    summary = _summary(state)
                    if not any(
                        r["attempt"] == attempt_id
                        and r["rejected"]
                        and r["sha"] == summary["sha"]
                        for r in data["recovery_review"]
                    ):
                        raise ValueError("Review the rejected push before archiving.")
                    head = run(
                        [
                            "git",
                            "rev-parse",
                            "--verify",
                            "refs/heads/" + state["branch"],
                        ],
                        cwd=root,
                    ).output.strip()
                    if not summary["rejected"] or head != summary["sha"]:
                        raise ValueError(
                            "Cannot verify the rejected push at this commit."
                        )
                    # A later run may already have published this task's handoff.
                    archive_data = {
                        **data,
                        "tasks": [
                            t
                            for t in data.get("tasks", [])
                            if not t.get("context_handoff")
                        ],
                    }
                    attempt = _restore_attempt(state, archive_data)
                    attempt.finish("failed")
                    if attempt.failed or attempt.state["terminal"] != "failed":
                        raise ValueError("Could not archive this failed attempt.")
                elif action == "recheck_recovery":
                    if state.get("handoff"):
                        _restore_attempt(state, data).finish(
                            state["handoff"]["outcome"]
                        )
                    else:
                        _observe(state, data, root)
                else:
                    raise ValueError("Unknown recovery action.")
            rows = unfinished(store)
        data["recovery_review"] = [_summary(s) for s in rows]
        data["context_recovery_pending"] = bool(rows)
        return (
            f"{len(rows)} attempt(s) still awaiting recovery."
            if rows
            else "Recovery complete."
        )
