"""Wrapper around the local GitHub Copilot CLI (`copilot`), run headlessly
(`-p/--prompt`, exits after completion) against a real working directory.

Validated manually before use (2026-12-11, copilot 1.0.124):
  * `-p "<prompt>" --allow-all-tools -C <dir> --output-format json
     --usage-output-file <path> --log-dir <dir>` runs one agentic turn,
    streaming newline-delimited JSON events, and exits 0 on success.
  * Event types seen: session.start, user.message, assistant.message(_start/
    _delta), tool.execution_start/complete, model.call_*, session.usage_*,
    and a final `result` event with `exitCode` and `usage` (including
    `codeChanges.filesModified`).
  * `--usage-output-file` writes real AI-credit/token accounting
    (`totalPremiumRequestCost`, `tokenDetails`, `codeChanges`) — this is
    the real source for the UI's "credits" column; nothing is estimated.

This module makes NO claim about what the invoked prompt will do beyond
what `--allow-all-tools` grants; callers are responsible for scoping the
prompt and working directory (e.g. a disposable git worktree) sensibly.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import CopilotCliConfig


class CopilotNotFoundError(RuntimeError):
    pass


@dataclass
class CopilotRunResult:
    exit_code: int
    final_message: str
    events: list[dict[str, Any]]
    usage: dict[str, Any]
    files_modified: list[str]
    session_id: str | None
    log_dir: str
    timed_out: bool = False
    error: str | None = None


def resolve_copilot_executable(cfg: CopilotCliConfig) -> str:
    if cfg.executable:
        return cfg.executable
    found = shutil.which("copilot")
    if not found:
        raise CopilotNotFoundError(
            "`copilot` was not found on PATH and copilot.executable is not set in config.yaml. "
            "Install GitHub Copilot CLI or set the explicit path."
        )
    return found


def run_copilot(
    cfg: CopilotCliConfig,
    *,
    prompt: str,
    cwd: str | Path,
    run_dir: str | Path,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> CopilotRunResult:
    """Runs one non-interactive Copilot CLI turn. `run_dir` is where this
    specific run's usage.json/log files are written (NOT the git working
    directory — that's `cwd`, typically a disposable worktree)."""
    executable = resolve_copilot_executable(cfg)
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    usage_path = run_dir / "usage.json"
    log_dir = run_dir / "copilot-logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    args = [
        executable,
        "-p", prompt,
        "--allow-all-tools",
        "-C", str(cwd),
        "--output-format", "json",
        "--usage-output-file", str(usage_path),
        "--log-dir", str(log_dir),
        "--no-color",
    ]
    if cfg.model:
        args += ["--model", cfg.model]
    if cfg.reasoning_effort:
        args += ["--reasoning-effort", cfg.reasoning_effort]
    if cfg.max_ai_credits:
        args += ["--max-ai-credits", str(cfg.max_ai_credits)]

    events: list[dict[str, Any]] = []
    final_message_parts: list[str] = []
    session_id: str | None = None
    exit_code = -1
    timed_out = False
    error: str | None = None

    try:
        proc = subprocess.Popen(
            args, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                events.append(obj)
                if on_event:
                    on_event(obj)
                if obj.get("type") == "assistant.message":
                    content = obj.get("data", {}).get("content")
                    if content:
                        final_message_parts.append(str(content))
                if obj.get("sessionId"):
                    session_id = obj["sessionId"]
            proc.wait(timeout=cfg.timeout_seconds)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            proc.kill()
            timed_out = True
            error = f"copilot run exceeded timeout of {cfg.timeout_seconds}s and was killed."
    except Exception as exc:  # noqa: BLE001 - surfaced to caller, never silently swallowed
        error = f"Failed to launch copilot CLI: {exc}"

    # The final `result` event (if present) is the authoritative exit code.
    for obj in reversed(events):
        if obj.get("type") == "result":
            exit_code = obj.get("exitCode", exit_code)
            break

    usage: dict[str, Any] = {}
    if usage_path.exists():
        try:
            usage = json.loads(usage_path.read_text(encoding="utf-8"))
        except ValueError:
            usage = {}
    files_modified = list(usage.get("codeChanges", {}).get("filesModified", []))

    return CopilotRunResult(
        exit_code=exit_code,
        final_message="\n\n".join(final_message_parts).strip(),
        events=events,
        usage=usage,
        files_modified=files_modified,
        session_id=session_id,
        log_dir=str(log_dir),
        timed_out=timed_out,
        error=error,
    )
