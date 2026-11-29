"""Application-observed checks required before publishing a merge resolution."""

import json
import subprocess
from pathlib import Path

from ai_agent.config import WORKER_ISOLATION_ENABLED, redact_sensitive
from ai_agent.provider_process import grouped_run
from ai_agent.verification import commands_for
from ai_agent.verification_environment import (
    command_environment,
    python_environment,
    verification_argv,
)


class MergeVerificationError(RuntimeError):
    """A repository check ran and rejected the candidate merge."""


def _failure_detail(stdout: str, stderr: str) -> str:
    """Keep failed test names and diagnostics from both streams in the message."""
    streams = [
        (name, output)
        for name, output in (("stdout", stdout), ("stderr", stderr))
        if output and output.strip()
    ]
    details = []
    for name, output in streams:
        limit = 1440 // len(streams)
        lines = redact_sensitive(output).splitlines()
        failures = [line for line in lines if line.startswith(("FAILED ", "ERROR "))]
        if failures:
            summary = "\n".join(line[:240] for line in failures[:6])[:limit]
        else:
            summary = "\n".join(lines[-12:])[-limit:]
        details.append(f"{name}\n{summary}")
    return "\n".join(details) or "No output."


def check_merge(checkout: Path, project: str) -> None:
    """Run fixed repository checks; unknown checks or any failure block the push."""
    try:
        commands = commands_for(f"{project}:baseline-v1")
    except ValueError:
        package = checkout / "package.json"
        if package.is_file() and json.loads(package.read_text()).get("scripts", {}).get(
            "test"
        ):
            commands = (("npm", "test"),)
        elif (checkout / "pytest.ini").exists() or (
            checkout / "pyproject.toml"
        ).exists():
            commands = (("python", "-m", "pytest", "-q"),)
        else:
            raise RuntimeError(
                "No supported verification profile for this project."
            ) from None

    def checked(
        command: tuple[str, ...],
        python: Path | None = None,
        *,
        failure: type[RuntimeError] = MergeVerificationError,
    ) -> None:
        result = grouped_run(
            verification_argv(command, python),
            cwd=checkout,
            env=command_environment(python),
            isolated=WORKER_ISOLATION_ENABLED,
            timeout=1800,
            stdin=subprocess.DEVNULL,
            text=True,
            max_output_chars=8192,
        )
        if result.returncode:
            raise failure(
                f"Merge verification failed: {' '.join(command)}\n"
                f"{_failure_detail(result.stdout, result.stderr)}"
            )

    if any(command[0] == "npm" for command in commands):
        checked(("npm", "ci", "--ignore-scripts"), failure=RuntimeError)
    with python_environment(checkout, commands) as python:
        for command in commands:
            checked(command, python)
