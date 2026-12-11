"""Tests for Orchestrator: the 5-stage pipeline, with every git/copilot/ADO
side effect injected as a fake via PipelineDeps (same DI shape as the
cleanup factory's full_run.py). Real `copilot`/git/ADO are never invoked
here — see test_real_integration.py for the few real, manual-only checks."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from typing import Any

import pytest

from bugfix_factory.config import load_settings
from bugfix_factory.copilot_cli import CopilotRunResult
from bugfix_factory.db import BugfixStore
from bugfix_factory.orchestrator import MAX_REVIEW_ROUNDS, Orchestrator, PipelineDeps


def _settings(tmp_path):
    import dataclasses
    s = load_settings()
    return dataclasses.replace(
        s,
        coding=dataclasses.replace(s.coding, worktree_root=str(tmp_path / "worktrees")),
    )


def _result(message: str, *, exit_code: int = 0, credits: float = 1.0, files_modified=None) -> CopilotRunResult:
    return CopilotRunResult(
        exit_code=exit_code, final_message=message, events=[],
        usage={"totalPremiumRequestCost": credits, "codeChanges": {"filesModified": files_modified or []}},
        files_modified=files_modified or [], session_id="s1", log_dir="",
    )


@dataclass
class FakePullRequest:
    url: str
    pull_request_id: int = 1


@dataclass
class FakeDeps:
    """Scriptable fakes for every PipelineDeps callable, plus a call log."""
    planner_result: CopilotRunResult
    coder_results: list[CopilotRunResult] = field(default_factory=list)
    reviewer_results: list[CopilotRunResult] = field(default_factory=list)
    build_returncode: int = 0
    existing_pr: Any = None
    uncommitted_after_coder: bool = True
    calls: list[tuple] = field(default_factory=list)
    _coder_i: int = 0
    _reviewer_i: int = 0

    def _run_copilot_stage(self, *, prompt: str, cwd: str, run_dir: str, on_event=None) -> CopilotRunResult:
        # Match on each prompt's unique opening sentence, not a bare keyword:
        # the planner's own "READY_FOR_CODER" marker gets quoted back into
        # later stages' prompts (they include the plan text), so a bare
        # "CODER" substring check would misfire on the embedded plan.
        if "the PLANNER stage" in prompt:
            self.calls.append(("copilot:planner", cwd))
            return self.planner_result
        if "the CODER stage" in prompt:
            self.calls.append(("copilot:coder", cwd))
            result = self.coder_results[min(self._coder_i, len(self.coder_results) - 1)]
            self._coder_i += 1
            return result
        if "the REVIEWER stage" in prompt:
            self.calls.append(("copilot:reviewer", cwd))
            result = self.reviewer_results[min(self._reviewer_i, len(self.reviewer_results) - 1)]
            self._reviewer_i += 1
            return result
        raise AssertionError("unrecognized prompt")

    def _prepare_worktree(self, *, branch_name: str) -> str:
        self.calls.append(("worktree", branch_name))
        return f"/wt/{branch_name}"

    def _has_uncommitted_changes(self, cwd: str) -> bool:
        return self.uncommitted_after_coder

    def _diff_text(self, cwd: str) -> str:
        return "diff --git a/X.md b/X.md\n-old\n+new\n"

    def _commit_all(self, cwd: str, message: str) -> str:
        self.calls.append(("commit", message))
        return "a" * 40

    def _push_branch(self, cwd: str, branch: str) -> None:
        self.calls.append(("push", branch))

    def _find_existing_pr(self, branch: str) -> Any:
        self.calls.append(("find_pr", branch))
        return self.existing_pr

    def _create_pr(self, branch: str, title: str, description: str) -> Any:
        self.calls.append(("create_pr", branch, title))
        return FakePullRequest(url=f"https://pr/{branch}")

    def _run_build(self, cwd: str) -> subprocess.CompletedProcess:
        self.calls.append(("build", cwd))
        return subprocess.CompletedProcess(args=["dotnet", "build"], returncode=self.build_returncode,
                                           stdout="Build succeeded." if self.build_returncode == 0 else "Build FAILED.",
                                           stderr="")

    def as_pipeline_deps(self) -> PipelineDeps:
        return PipelineDeps(
            run_copilot_stage=self._run_copilot_stage,
            prepare_worktree=self._prepare_worktree,
            has_uncommitted_changes=self._has_uncommitted_changes,
            diff_text=self._diff_text,
            commit_all=self._commit_all,
            push_branch=self._push_branch,
            find_existing_pr=self._find_existing_pr,
            create_pr=self._create_pr,
            run_build=self._run_build,
        )


def _bug(store, ado_id=12982066):
    return store.upsert_bug(ado_id=ado_id, title="Fix spelling mistakes", description="typos",
                            tags="ShellServicesFactory", assigned_to="sdoneria@microsoft.com", project="OC")


def test_planner_not_ready_blocks_immediately_no_worktree_created(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    bid = _bug(store)
    fake = FakeDeps(planner_result=_result("some analysis\nREADY_FOR_CODER: no"))
    orch = Orchestrator(_settings(tmp_path), store, deps=fake.as_pipeline_deps())
    orch.run_pipeline_for_bug(bid, authorize=True)

    assert store.get_bug(bid)["status"] == "blocked"
    assert not any(c[0] == "worktree" for c in fake.calls)
    plan_run = store.latest_stage_run(bid, "planner")
    assert plan_run["verdict"] == "not_ready"


def test_planner_failed_exit_code_blocks(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    bid = _bug(store)
    fake = FakeDeps(planner_result=_result("crashed", exit_code=1))
    orch = Orchestrator(_settings(tmp_path), store, deps=fake.as_pipeline_deps())
    orch.run_pipeline_for_bug(bid, authorize=True)
    assert store.get_bug(bid)["status"] == "blocked"
    assert store.latest_stage_run(bid, "planner")["status"] == "failed"


def test_coder_makes_no_changes_blocks(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    bid = _bug(store)
    fake = FakeDeps(
        planner_result=_result("the analysis\nREADY_FOR_CODER: yes"),
        coder_results=[_result("coding done nothing")],
        uncommitted_after_coder=False,
    )
    orch = Orchestrator(_settings(tmp_path), store, deps=fake.as_pipeline_deps())
    orch.run_pipeline_for_bug(bid, authorize=True)
    assert store.get_bug(bid)["status"] == "blocked"
    coder_run = store.latest_stage_run(bid, "coder")
    assert coder_run["status"] == "failed"
    assert "no changes" in coder_run["error"]
    assert not any(c[0] == "copilot:reviewer" for c in fake.calls)  # reviewer never ran


def test_reviewer_requests_changes_then_approves_second_round(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    bid = _bug(store)
    fake = FakeDeps(
        planner_result=_result("the analysis\nREADY_FOR_CODER: yes"),
        coder_results=[_result("coding round 1"), _result("coding round 2")],
        reviewer_results=[_result("issues found\nVERDICT: changes_requested"),
                          _result("looks good\nVERDICT: approved")],
    )
    orch = Orchestrator(_settings(tmp_path), store, deps=fake.as_pipeline_deps())
    orch.run_pipeline_for_bug(bid, authorize=False)

    coder_runs = [r for r in store.list_stage_runs(bid) if r["stage"] == "coder"]
    reviewer_runs = [r for r in store.list_stage_runs(bid) if r["stage"] == "reviewer"]
    assert len(coder_runs) == 2 and len(reviewer_runs) == 2
    assert reviewer_runs[0]["verdict"] == "changes_requested"
    assert reviewer_runs[1]["verdict"] == "approved"
    # Build (tester) still ran since review was eventually approved.
    assert store.get_bug(bid)["status"] == "done"


def test_reviewer_never_approves_blocks_after_max_rounds(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    bid = _bug(store)
    fake = FakeDeps(
        planner_result=_result("the analysis\nREADY_FOR_CODER: yes"),
        coder_results=[_result(f"coding round {i}") for i in range(1, MAX_REVIEW_ROUNDS + 1)],
        reviewer_results=[_result("changes requested\nVERDICT: changes_requested")] * MAX_REVIEW_ROUNDS,
    )
    orch = Orchestrator(_settings(tmp_path), store, deps=fake.as_pipeline_deps())
    orch.run_pipeline_for_bug(bid, authorize=True)

    reviewer_runs = [r for r in store.list_stage_runs(bid) if r["stage"] == "reviewer"]
    assert len(reviewer_runs) == MAX_REVIEW_ROUNDS
    assert store.get_bug(bid)["status"] == "blocked"
    assert not any(c[0] == "build" for c in fake.calls)  # never reached tester


def test_tester_build_failure_blocks_before_pr(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    bid = _bug(store)
    fake = FakeDeps(
        planner_result=_result("the analysis\nREADY_FOR_CODER: yes"),
        coder_results=[_result("coding done")],
        reviewer_results=[_result("looks fine\nVERDICT: approved")],
        build_returncode=1,
    )
    orch = Orchestrator(_settings(tmp_path), store, deps=fake.as_pipeline_deps())
    orch.run_pipeline_for_bug(bid, authorize=True)
    assert store.get_bug(bid)["status"] == "blocked"
    assert store.latest_stage_run(bid, "tester")["status"] == "failed"
    assert not any(c[0] in ("push", "create_pr") for c in fake.calls)


def test_authorize_false_stops_before_commit_push_or_pr(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    bid = _bug(store)
    fake = FakeDeps(
        planner_result=_result("the analysis\nREADY_FOR_CODER: yes"),
        coder_results=[_result("coding done")],
        reviewer_results=[_result("looks fine\nVERDICT: approved")],
    )
    orch = Orchestrator(_settings(tmp_path), store, deps=fake.as_pipeline_deps())
    orch.run_pipeline_for_bug(bid, authorize=False)

    assert store.get_bug(bid)["status"] == "done"
    pr_run = store.latest_stage_run(bid, "draft_pr")
    assert pr_run["status"] == "skipped"
    assert not any(c[0] in ("commit", "push", "create_pr") for c in fake.calls)


def test_full_happy_path_creates_real_draft_pr_when_authorized(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    bid = _bug(store)
    fake = FakeDeps(
        planner_result=_result("the analysis\nREADY_FOR_CODER: yes"),
        coder_results=[_result("coding done", files_modified=["TeamDocuments/AzSec.md"])],
        reviewer_results=[_result("looks fine\nVERDICT: approved")],
        existing_pr=None,
    )
    orch = Orchestrator(_settings(tmp_path), store, deps=fake.as_pipeline_deps())
    orch.run_pipeline_for_bug(bid, authorize=True)

    assert store.get_bug(bid)["status"] == "done"
    pr_run = store.latest_stage_run(bid, "draft_pr")
    assert pr_run["status"] == "done"
    assert pr_run["summary"].startswith("https://pr/")
    assert any(c[0] == "commit" for c in fake.calls)
    assert any(c[0] == "push" for c in fake.calls)
    assert any(c[0] == "create_pr" for c in fake.calls)


def test_existing_pr_is_reused_not_duplicated(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    bid = _bug(store)
    fake = FakeDeps(
        planner_result=_result("the analysis\nREADY_FOR_CODER: yes"),
        coder_results=[_result("coding done")],
        reviewer_results=[_result("looks fine\nVERDICT: approved")],
        existing_pr=FakePullRequest(url="https://pr/existing", pull_request_id=42),
    )
    orch = Orchestrator(_settings(tmp_path), store, deps=fake.as_pipeline_deps())
    orch.run_pipeline_for_bug(bid, authorize=True)

    pr_run = store.latest_stage_run(bid, "draft_pr")
    assert pr_run["summary"] == "https://pr/existing"
    assert not any(c[0] in ("push", "create_pr") for c in fake.calls)  # reused, never re-pushed/re-created


def test_bug_status_transitions_through_stages(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    bid = _bug(store)
    fake = FakeDeps(
        planner_result=_result("the analysis\nREADY_FOR_CODER: yes"),
        coder_results=[_result("coding done")],
        reviewer_results=[_result("looks fine\nVERDICT: approved")],
    )
    orch = Orchestrator(_settings(tmp_path), store, deps=fake.as_pipeline_deps())
    assert store.get_bug(bid)["status"] == "picked_up"
    orch.run_pipeline_for_bug(bid, authorize=True)
    assert store.get_bug(bid)["status"] == "done"
