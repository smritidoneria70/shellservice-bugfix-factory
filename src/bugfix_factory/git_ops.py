"""Local git worktree management for the bug-fix factory: one disposable
worktree per bug, branched from the latest origin/master, never touching
the factory's own source directory."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import CodingConfig


class WorktreeError(RuntimeError):
    pass


@dataclass
class CommandResult:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def run_git(args: list[str], *, cwd: str, timeout: int = 300) -> CommandResult:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)
    return CommandResult(args=args, returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def _run_checked(args: list[str], *, cwd: str) -> CommandResult:
    result = run_git(args, cwd=cwd)
    if not result.ok:
        raise WorktreeError(f"'git {' '.join(args)}' failed in {cwd}: {result.stderr.strip()[:500]}")
    return result


def prepare_worktree(cfg: CodingConfig, *, branch_name: str, base_branch: str = "master") -> str:
    """Creates (or reuses, if already present and matching) a local git
    worktree for `branch_name`, branched from the latest `origin/<base>`,
    inside `cfg.worktree_root` — NEVER the factory project's own source
    directory. Returns the absolute worktree path."""
    if not cfg.shellservices_checkout_path:
        raise WorktreeError("coding.shellservices_checkout_path is not configured.")
    checkout = Path(cfg.shellservices_checkout_path)
    factory_root = Path(__file__).resolve().parents[2]
    resolved_checkout = checkout.resolve() if checkout.exists() else checkout.absolute()
    if resolved_checkout == factory_root or factory_root in resolved_checkout.parents:
        raise WorktreeError(
            f"coding.shellservices_checkout_path must NOT be the factory's own source directory "
            f"('{factory_root}') or a path inside it."
        )
    if not checkout.exists():
        raise WorktreeError(f"ShellServices checkout '{checkout}' does not exist.")

    worktree_path = Path(cfg.worktree_root) / branch_name.replace("/", "_")
    if worktree_path.exists():
        status = run_git(["status", "--porcelain"], cwd=str(worktree_path))
        if status.ok:
            return str(worktree_path)  # already prepared, reuse as-is
        _run_checked(["worktree", "remove", "--force", str(worktree_path)], cwd=str(checkout))

    _run_checked(["fetch", "origin", base_branch], cwd=str(checkout))
    existing_branch = run_git(["rev-parse", "--verify", branch_name], cwd=str(checkout))
    if existing_branch.ok:
        _run_checked(["branch", "-D", branch_name], cwd=str(checkout))
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    _run_checked(
        ["worktree", "add", "-b", branch_name, str(worktree_path), f"origin/{base_branch}"],
        cwd=str(checkout),
    )
    return str(worktree_path)


def remove_worktree(cfg: CodingConfig, *, worktree_path: str) -> None:
    checkout = cfg.shellservices_checkout_path
    run_git(["worktree", "remove", "--force", worktree_path], cwd=checkout)


def has_uncommitted_changes(worktree_path: str) -> bool:
    status = run_git(["status", "--porcelain"], cwd=worktree_path)
    return bool(status.stdout.strip())


def diff_stat(worktree_path: str, *, base_ref: str = "origin/master") -> str:
    result = run_git(["diff", "--stat", base_ref], cwd=worktree_path)
    return result.stdout


def diff_text(worktree_path: str, *, base_ref: str = "origin/master") -> str:
    result = run_git(["diff", base_ref], cwd=worktree_path)
    return result.stdout


def commit_all(worktree_path: str, message: str) -> str:
    before = run_git(["status", "--porcelain"], cwd=worktree_path).stdout.strip()
    if not before:
        raise WorktreeError("Nothing staged to commit (no changes were made).")
    _run_checked(["add", "-A"], cwd=worktree_path)
    _run_checked(["commit", "-m", message], cwd=worktree_path)
    return _run_checked(["rev-parse", "HEAD"], cwd=worktree_path).stdout.strip()


def push_branch(worktree_path: str, branch_name: str) -> None:
    """Non-destructive: never force-pushes. If the remote branch already
    diverges from local HEAD, raises rather than overwriting it."""
    local_sha = _run_checked(["rev-parse", "HEAD"], cwd=worktree_path).stdout.strip()
    fetch = run_git(["fetch", "origin", branch_name], cwd=worktree_path)
    if fetch.ok:
        remote = run_git(["rev-parse", "FETCH_HEAD"], cwd=worktree_path)
        if remote.ok:
            remote_sha = remote.stdout.strip()
            if remote_sha == local_sha:
                return  # already pushed
            ancestor = run_git(["merge-base", "--is-ancestor", remote_sha, local_sha], cwd=worktree_path)
            if not ancestor.ok:
                raise WorktreeError(
                    f"Remote branch 'origin/{branch_name}' is at '{remote_sha}', which diverges from "
                    f"local HEAD '{local_sha}'. Refusing to force-push."
                )
    push = run_git(["push", "origin", branch_name], cwd=worktree_path)
    if not push.ok:
        raise WorktreeError(f"'git push origin {branch_name}' failed: {push.stderr.strip()[:500]}")
