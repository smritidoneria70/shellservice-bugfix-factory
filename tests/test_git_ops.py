"""Tests for git_ops: real temporary git repos (remote + checkout), no
network, no real ShellServices checkout touched."""
from __future__ import annotations

import subprocess

import pytest

from bugfix_factory.config import CodingConfig
from bugfix_factory.git_ops import (
    WorktreeError,
    commit_all,
    diff_stat,
    has_uncommitted_changes,
    prepare_worktree,
    push_branch,
    remove_worktree,
)


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo_setup(tmp_path):
    """A bare remote + a 'checkout' clone with one commit on master."""
    remote = tmp_path / "remote.git"
    checkout = tmp_path / "checkout"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(remote))
    _git(tmp_path, "clone", "-q", str(remote), str(checkout))
    _git(checkout, "config", "user.email", "t@e.com")
    _git(checkout, "config", "user.name", "t")
    (checkout / "README.md").write_text("hello\n", encoding="utf-8")
    _git(checkout, "add", "-A")
    _git(checkout, "commit", "-q", "-m", "init")
    _git(checkout, "push", "-q", "origin", "master")
    return remote, checkout


def _cfg(checkout, worktree_root):
    return CodingConfig(shellservices_checkout_path=str(checkout), worktree_root=str(worktree_root),
                        branch_prefix="bff/bugfix", build_command=["dotnet", "build"])


def test_prepare_worktree_creates_branch_from_origin_master(repo_setup, tmp_path):
    _remote, checkout = repo_setup
    cfg = _cfg(checkout, tmp_path / "worktrees")
    wt = prepare_worktree(cfg, branch_name="bff/bugfix/123")
    assert (tmp_path / "worktrees" / "bff_bugfix_123").exists()
    assert (checkout.parent / "worktrees" / "bff_bugfix_123" / "README.md").exists() or \
           (tmp_path / "worktrees" / "bff_bugfix_123" / "README.md").exists()
    branch = _git(wt, "rev-parse", "--abbrev-ref", "HEAD")
    assert branch == "bff/bugfix/123"


def test_prepare_worktree_is_idempotent(repo_setup, tmp_path):
    _remote, checkout = repo_setup
    cfg = _cfg(checkout, tmp_path / "worktrees")
    wt1 = prepare_worktree(cfg, branch_name="bff/bugfix/123")
    with open(f"{wt1}/scratch.txt", "w") as f:
        f.write("x")
    wt2 = prepare_worktree(cfg, branch_name="bff/bugfix/123")
    assert wt1 == wt2
    # Reused, not recreated -> the scratch file survives.
    import os
    assert os.path.exists(f"{wt2}/scratch.txt")


def test_prepare_worktree_refuses_factory_own_source_dir(tmp_path):
    cfg = CodingConfig(shellservices_checkout_path=str(__import__("pathlib").Path(__file__).resolve().parents[1]),
                       worktree_root=str(tmp_path / "wt"))
    with pytest.raises(WorktreeError, match="own source directory"):
        prepare_worktree(cfg, branch_name="bff/bugfix/1")


def test_commit_all_and_has_uncommitted_changes(repo_setup, tmp_path):
    _remote, checkout = repo_setup
    cfg = _cfg(checkout, tmp_path / "worktrees")
    wt = prepare_worktree(cfg, branch_name="bff/bugfix/456")
    assert not has_uncommitted_changes(wt)
    with open(f"{wt}/Fixed.md", "w", encoding="utf-8") as f:
        f.write("fixed typo\n")
    assert has_uncommitted_changes(wt)
    sha = commit_all(wt, "[Bugfix] Fix typo\n\nFixes AB#999")
    assert len(sha) == 40
    assert not has_uncommitted_changes(wt)


def test_commit_all_raises_when_nothing_changed(repo_setup, tmp_path):
    _remote, checkout = repo_setup
    cfg = _cfg(checkout, tmp_path / "worktrees")
    wt = prepare_worktree(cfg, branch_name="bff/bugfix/789")
    with pytest.raises(WorktreeError, match="Nothing staged"):
        commit_all(wt, "empty commit attempt")


def test_push_branch_succeeds_and_is_idempotent(repo_setup, tmp_path):
    _remote, checkout = repo_setup
    cfg = _cfg(checkout, tmp_path / "worktrees")
    wt = prepare_worktree(cfg, branch_name="bff/bugfix/push1")
    with open(f"{wt}/Fixed.md", "w", encoding="utf-8") as f:
        f.write("x\n")
    commit_all(wt, "fix")
    push_branch(wt, "bff/bugfix/push1")
    assert _git(wt, "ls-remote", "origin", "refs/heads/bff/bugfix/push1").split()[0] == _git(wt, "rev-parse", "HEAD")
    push_branch(wt, "bff/bugfix/push1")  # idempotent, no error


def test_push_branch_refuses_to_overwrite_diverged_remote(repo_setup, tmp_path):
    _remote, checkout = repo_setup
    cfg = _cfg(checkout, tmp_path / "worktrees")
    wt = prepare_worktree(cfg, branch_name="bff/bugfix/diverge")
    with open(f"{wt}/A.md", "w", encoding="utf-8") as f:
        f.write("a\n")
    commit_all(wt, "a")
    push_branch(wt, "bff/bugfix/diverge")

    _git(wt, "reset", "--hard", "HEAD~1")
    with open(f"{wt}/B.md", "w", encoding="utf-8") as f:
        f.write("b\n")
    commit_all(wt, "b (diverged)")
    with pytest.raises(WorktreeError, match="diverges"):
        push_branch(wt, "bff/bugfix/diverge")


def test_diff_stat_reflects_real_changes(repo_setup, tmp_path):
    _remote, checkout = repo_setup
    cfg = _cfg(checkout, tmp_path / "worktrees")
    wt = prepare_worktree(cfg, branch_name="bff/bugfix/diffstat")
    with open(f"{wt}/New.md", "w", encoding="utf-8") as f:
        f.write("new file\n")
    commit_all(wt, "add file")
    stat = diff_stat(wt)
    assert "New.md" in stat


def test_remove_worktree_cleans_up(repo_setup, tmp_path):
    _remote, checkout = repo_setup
    cfg = _cfg(checkout, tmp_path / "worktrees")
    wt = prepare_worktree(cfg, branch_name="bff/bugfix/remove1")
    remove_worktree(cfg, worktree_path=wt)
    import os
    assert not os.path.exists(wt)
