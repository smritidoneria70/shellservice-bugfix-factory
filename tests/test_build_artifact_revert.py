"""Tests for real_deps' build wrapper: the known SetupGenevaLogsAccount/
build-artifact drift must be reverted around every real build, using a
real temporary git repo that simulates the quirk (a fake build command
that modifies a tracked binary-ish file as a side effect)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from bugfix_factory.ado_client import AdoClient
from bugfix_factory.config import load_settings
from bugfix_factory.orchestrator import real_deps


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _settings(tmp_path, build_command):
    import dataclasses
    s = load_settings()
    return dataclasses.replace(s, coding=dataclasses.replace(s.coding, build_command=build_command))


def test_real_deps_build_reverts_known_artifact_drift_around_the_build(tmp_path):
    """A real temp repo with a file at the exact known-flaky path. The 'build
    command' is a tiny Python script that mutates that file (simulating the
    real ShellServiceCore.sln repackaging quirk) — real_deps.run_build must
    leave it unchanged on disk relative to origin/master afterwards."""
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    artifact_rel = "sources/Tools/ServiceManagement/Ev2ActionGroupDefinition/SetupGenevaLogsAccount/ConsumerSuiteService.zip"

    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(remote))
    _git(tmp_path, "clone", "-q", str(remote), str(repo))
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "t")
    artifact_path = repo / artifact_rel
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_bytes(b"original-zip-bytes")
    (repo / "docs.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "push", "-q", "origin", "master")

    mutate_script = tmp_path / "mutate_build.py"
    mutate_script.write_text(
        "import pathlib, sys\n"
        f"p = pathlib.Path(sys.argv[1]) / '{artifact_rel}'\n"
        "p.write_bytes(b'repackaged-different-bytes')\n"
        "print('Build succeeded.')\n",
        encoding="utf-8",
    )
    build_command = [sys.executable, str(mutate_script), str(repo)]

    settings = _settings(tmp_path, build_command)
    deps = real_deps(settings, ado=AdoClient.__new__(AdoClient))  # never called by run_build
    result = deps.run_build(str(repo))

    assert result.returncode == 0
    # The build "ran" (mutated the file on disk)...
    assert artifact_path.read_bytes() == b"original-zip-bytes"  # ...but run_build reverted it after.
    status = _git(repo, "status", "--porcelain")
    assert artifact_rel not in status  # no drift left for the diff/PR to ever see


def test_real_deps_build_reverts_pre_existing_drift_before_building_too(tmp_path):
    """If the Coder stage already left drift in the known-flaky path before
    Tester even runs, run_build must clean it up BEFORE building, not just
    after — otherwise a stale repackaged file could still leak into a PR if
    the build command itself fails before reaching its own mutation step."""
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    artifact_rel = "sources/Tools/ServiceManagement/Ev2ActionGroupDefinition/SetupGenevaLogsAccount/ConsumerSuiteService.zip"

    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(remote))
    _git(tmp_path, "clone", "-q", str(remote), str(repo))
    _git(repo, "config", "user.email", "t@e.com")
    _git(repo, "config", "user.name", "t")
    artifact_path = repo / artifact_rel
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_bytes(b"original-zip-bytes")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "push", "-q", "origin", "master")

    # Simulate pre-existing drift from an earlier Coder run.
    artifact_path.write_bytes(b"stale-drift-from-coder")

    settings = _settings(tmp_path, ["python", "--version"])  # build command irrelevant here
    deps = real_deps(settings, ado=AdoClient.__new__(AdoClient))
    deps.run_build(str(repo))

    assert artifact_path.read_bytes() == b"original-zip-bytes"
