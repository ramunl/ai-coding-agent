"""Approval and backup regressions for the fixed Pi verification profile."""

import json

import pytest

from ai_agent import gateway_baseline as gateway
from ai_agent import verification
from ai_agent.plan_document import parse_plan_document
from tests.test_verification_dispatch import npm_plan


def test_gateway_plan_requires_canonical_checkout_and_explicit_selection():
    identity = {
        "project_name": "home-proxy-gateway",
        "repo_path": str(gateway.REPO),
        "github_repository": "ramunl/home-proxy-gateway",
    }
    value = npm_plan()
    for rows in ("repositories", "repository_accounting"):
        value[rows][0]["name"] = identity["project_name"]
    plan = parse_plan_document(json.dumps(value))
    with pytest.raises(ValueError, match=verification.GATEWAY_PROFILE):
        verification.approved_profile(plan, identity)
    value["verification_profile"] = verification.GATEWAY_PROFILE
    plan = parse_plan_document(json.dumps(value))
    outline, blocker = verification.verification_preview(plan, identity)
    assert not blocker
    assert any("private routing and source backup" in step for step in outline)
    with pytest.raises(ValueError, match="registered Pi checkout"):
        verification.approved_profile(plan, {**identity, "repo_path": "/tmp/clone"})
    with pytest.raises(ValueError, match="Unsupported"):
        verification.commands_for("home-proxy-gateway:baseline-v1")


def test_archive_reuses_verified_private_backup_and_detects_corruption(
    tmp_path, monkeypatch
):
    backups = tmp_path / "private"
    monkeypatch.setattr(gateway, "BACKUPS", backups)
    payload = {"state/overrides.json": b'{"youtube":"warp-services"}'}
    name, checksum = gateway.archive(payload)
    archive = backups / name
    assert backups.stat().st_mode & 0o777 == 0o700
    assert archive.stat().st_mode & 0o777 == 0o600
    assert gateway.archive(payload) == (name, checksum)
    assert gateway.archive({"state/overrides.json": b"{}"})[0] != name
    archive.write_bytes(archive.read_bytes()[:-5])
    with pytest.raises(EOFError):
        gateway.archive(payload)


def test_archive_rejects_public_backup_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "BACKUPS", tmp_path)
    tmp_path.chmod(0o755)
    with pytest.raises(gateway.BaselineError, match="0700"):
        gateway.archive({"a": b"b"})


def test_snapshot_rejects_disagreement_across_live_sources(tmp_path, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    monkeypatch.setattr(gateway, "STATE", tmp_path)
    pins = {"youtube": "warp-services"}
    for name in ("overrides.json", "active.json", "maintenance-settings.json"):
        (tmp_path / name).write_text(
            json.dumps(pins if name == "overrides.json" else {})
        )
    status = {
        "routes": dict.fromkeys(gateway.DOMAINS, "warp-services"),
        "stale": False,
        "overrides": pins,
        "strategy": "private strategy",
    }
    dashboard = {
        "byedpi": status,
        "active_profile": "private name",
        "foreign": {"active_profile": "private foreign name"},
    }
    tcp = "warp-services"

    def request(path, data=None):
        if path.endswith("list"):
            return {"obj": [{"port": 1080, "tag": "lan"}]}
        if path.endswith("routeTest"):
            return {
                "obj": {"outboundTag": tcp if data["network"] == "tcp" else "blocked"}
            }
        return {"obj": json.dumps({"xraySetting": {"routing": {"rules": []}}})}

    panel = SimpleNamespace(
        request=request,
        status_url="http://fixture.invalid",
        client=SimpleNamespace(
            open=lambda *a, **k: BytesIO(json.dumps(dashboard).encode())
        ),
    )
    _, facts = gateway.snapshot(panel)
    assert facts["manual"] == ["youtube"]
    assert len(facts["routes"]) == 6
    assert "private" not in json.dumps(facts)
    tcp = "direct"
    with pytest.raises(gateway.BaselineError, match="tcp route test disagrees"):
        gateway.snapshot(panel)
    status["stale"] = True
    with pytest.raises(gateway.BaselineError, match="stale"):
        gateway.snapshot(panel)
