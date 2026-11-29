"""Exercise the complete merge flow against disposable Git repositories."""

from dataclasses import replace

import pytest

from ai_agent import git_recovery, isolation, shell, workflow
from ai_agent import merge_conflict_flow as flow
from ai_agent.merge_conflict import MergeConflictTarget
from ai_agent.projects import Project
from tests.test_merge_conflict_publish import git
from tests.test_merge_conflict_publish import repo as git_repo

repo = git_repo


@pytest.fixture
def wired(repo, monkeypatch):
    project = Project("fixture", repo.source, "owner/repo", "main", "fixture")
    target = MergeConflictTarget(
        1,
        "https://github.com/owner/repo/pull/1",
        "Conflicted PR",
        "main",
        repo.base,
        "feature",
        repo.head,
        "",
    )
    monkeypatch.setattr(git_recovery, "active_project", lambda: project)
    monkeypatch.setattr(shell, "active_project", lambda: project)
    monkeypatch.setattr(flow, "clone_url", lambda _: repo.remote)
    monkeypatch.setattr(flow, "validate_merge_conflict_pr", lambda _: target)
    monkeypatch.setattr(isolation, "_prepare_ownership", lambda _: None)
    checks = []
    monkeypatch.setattr(
        flow, "check_merge", lambda checkout, _: checks.append(checkout)
    )

    def provider(prompt, agent):
        checkout = isolation.current_sandbox().path
        assert checkout != project.repo_path
        assert "shared.txt" in prompt
        assert git(checkout, "rev-parse", "HEAD") == repo.head
        (checkout / "shared.txt").write_text("combined intent\n")
        # Providers may edit files but cannot write the Git index.
        assert "Do not stage files" in prompt

    monkeypatch.setattr(workflow, "run_implementation_agent", provider)
    return project, target, checks


def test_complete_flow_updates_only_pr_head_and_preserves_dirty_checkout(repo, wired):
    project, target, checks = wired
    (repo.source / "local.txt").write_text("owner work\n")
    before = git(repo.source, "status", "--porcelain")
    result = flow.fix_pinned_conflicts(project, target, "codex")
    assert "Updated PR #1" in result
    head = git(repo.source, "ls-remote", repo.remote, "refs/heads/feature").split()[0]
    assert git(repo.source, "rev-parse", f"{head}^1") == repo.head
    assert git(repo.source, "rev-parse", f"{head}^2") == repo.base
    assert git(repo.source, "show", f"{head}:shared.txt") == "combined intent"
    assert (
        git(repo.source, "ls-remote", repo.remote, "refs/heads/main").split()[0]
        == repo.base
    )
    assert git(repo.source, "status", "--porcelain") == before
    assert len(checks) == 1 and not checks[0].exists()


@pytest.mark.parametrize("repair_succeeds", [True, False])
def test_failed_resolution_retries_once_from_original_conflict(
    repo, wired, monkeypatch, repair_succeeds
):
    project, target, checks = wired
    prompts = []
    first_failure = "FAILED tests/test_example.py::test_both_changes"

    def provider(prompt, agent):
        checkout = isolation.current_sandbox().path
        assert git(checkout, "ls-files", "--unmerged", "--", "shared.txt")
        if checks:
            assert not checks[0].exists() and checkout != checks[0]
        prompts.append(prompt)
        (checkout / "shared.txt").write_text(f"resolution {len(prompts)}\n")

    def verify(checkout, _):
        checks.append(checkout)
        if len(checks) == 1:
            raise flow.MergeVerificationError(first_failure)
        if not repair_succeeds:
            raise flow.MergeVerificationError("second failure")

    monkeypatch.setattr(workflow, "run_implementation_agent", provider)
    monkeypatch.setattr(flow, "check_merge", verify)
    if repair_succeeds:
        assert "Updated PR" in flow.fix_pinned_conflicts(project, target)
    else:
        with pytest.raises(flow.MergeVerificationError, match="second failure"):
            flow.fix_pinned_conflicts(project, target)
    assert len(checks) == len(prompts) == 2
    assert first_failure not in prompts[0] and first_failure in prompts[1]
    assert all(not checkout.exists() for checkout in checks)
    head = git(repo.source, "ls-remote", repo.remote, "refs/heads/feature").split()[0]
    if repair_succeeds:
        assert git(repo.source, "show", f"{head}:shared.txt") == "resolution 2"
        assert git(repo.source, "rev-parse", f"{head}^@").splitlines() == [
            target.head_sha,
            target.base_sha,
        ]
    else:
        assert head == target.head_sha


def test_setup_failure_never_retries_or_publishes(repo, wired, monkeypatch):
    project, target, _ = wired
    calls = []

    def fail(checkout, _):
        calls.append(checkout)
        raise RuntimeError("setup failed")

    monkeypatch.setattr(flow, "check_merge", fail)
    with pytest.raises(RuntimeError, match="setup failed"):
        flow.fix_pinned_conflicts(project, target)
    assert len(calls) == 1
    assert (
        git(repo.source, "ls-remote", repo.remote, "refs/heads/feature").split()[0]
        == repo.head
    )


def test_clean_merge_check_failure_has_no_provider_retry(repo, wired, monkeypatch):
    project, target, checks = wired
    # Force a clean merge of the base into its ancestor with --no-ff.
    target = replace(target, head_sha=git(repo.source, "rev-parse", f"{repo.head}^"))

    def fail(checkout, _):
        checks.append(checkout)
        raise flow.MergeVerificationError("clean merge failed")

    monkeypatch.setattr(flow, "check_merge", fail)
    monkeypatch.setattr(workflow, "run_implementation_agent", lambda *_: pytest.fail())
    with pytest.raises(flow.MergeVerificationError, match="clean merge failed"):
        flow.fix_pinned_conflicts(project, target)
    assert len(checks) == 1


def test_moved_target_after_failed_check_aborts_retry(repo, wired, monkeypatch):
    project, target, checks = wired

    def fail(checkout, _):
        checks.append(checkout)
        raise flow.MergeVerificationError("failed check")

    monkeypatch.setattr(flow, "check_merge", fail)
    monkeypatch.setattr(
        flow, "validate_merge_conflict_pr", lambda _: replace(target, base_sha="a" * 40)
    )
    with pytest.raises(RuntimeError, match="branches moved"):
        flow.fix_pinned_conflicts(project, target)
    assert len(checks) == 1


def test_moved_base_never_publishes(repo, wired, monkeypatch):
    project, target, _ = wired
    monkeypatch.setattr(
        flow, "validate_merge_conflict_pr", lambda _: replace(target, base_sha="a" * 40)
    )
    with pytest.raises(RuntimeError, match="branches moved"):
        flow.fix_pinned_conflicts(project, target)
    assert (
        git(repo.source, "ls-remote", repo.remote, "refs/heads/feature").split()[0]
        == repo.head
    )


def test_repository_lease_rejects_another_run(repo, wired):
    project, target, _ = wired
    with git_recovery.repository_lease():
        with pytest.raises(RuntimeError, match="active run"):
            flow.fix_pinned_conflicts(project, target)


def test_provider_checkout_supports_a_clone_git_directory(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    home = tmp_path / "worker-home"
    monkeypatch.setattr(isolation, "WORKER_ISOLATION_ENABLED", True)
    monkeypatch.setattr(isolation, "WORKER_HOME", home)
    monkeypatch.setattr(isolation.os, "geteuid", lambda: 0)
    monkeypatch.setattr(isolation, "_uid", lambda _: 1000)
    monkeypatch.setattr(isolation, "_gid", lambda _: 1000)
    owned = []
    monkeypatch.setattr(isolation, "_chown_tree", lambda path, *_: owned.append(path))
    with isolation.provider_checkout(tmp_path, "a" * 40):
        assert isolation.current_sandbox().path == tmp_path
    assert tmp_path / ".git" in owned
    assert isolation.current_sandbox() is None


def test_stale_pr_base_payload_still_resolves_against_live_main(
    repo, wired, monkeypatch
):
    from ai_agent import merge_conflict

    project, target, checks = wired
    old_base = git(repo.source, "rev-parse", f"{repo.head}^1")
    assert old_base != repo.base
    payload = {
        "state": "open",
        "html_url": target.url,
        "title": target.title,
        "mergeable": False,
        "base": {"ref": "main", "sha": old_base, "repo": {"full_name": "owner/repo"}},
        "head": {
            "ref": "feature",
            "sha": repo.head,
            "repo": {"full_name": "owner/repo"},
        },
    }

    def request(method, path):
        if path.endswith("/pulls/1"):
            return payload
        ref = path.split("/git/ref/heads/", 1)[1]
        return {
            "ref": f"refs/heads/{ref}",
            "object": {
                "type": "commit",
                "sha": repo.base if ref == "main" else repo.head,
            },
        }

    monkeypatch.setattr(merge_conflict, "active_project", lambda: project)
    monkeypatch.setattr(merge_conflict, "ensure_github_configured", lambda: None)
    monkeypatch.setattr(merge_conflict, "github_request", request)
    monkeypatch.setattr(
        flow, "validate_merge_conflict_pr", merge_conflict.validate_merge_conflict_pr
    )
    pinned = merge_conflict.validate_merge_conflict_pr(target.url)
    assert pinned.base_sha == repo.base
    result = flow.fix_pinned_conflicts(project, pinned)
    assert "Updated PR #1" in result
    assert len(checks) == 1
    head = git(repo.source, "ls-remote", repo.remote, "refs/heads/feature").split()[0]
    assert git(repo.source, "rev-parse", f"{head}^2") == repo.base
