"""Tests for BugfixStore: bugs, stage runs, activity events, artifacts."""
from __future__ import annotations

from bugfix_factory.db import BugfixStore


def _bug(store, ado_id=12982066):
    return store.upsert_bug(
        ado_id=ado_id, title="[TEST ONLY] ShellServices Cleanup Factory ADO bug pickup validation",
        description="Doc typo fixes (documentation\\*.md)", tags="ShellServicesFactory",
        assigned_to="sdoneria@microsoft.com", project="OC",
    )


def test_upsert_bug_creates_then_updates_same_row(tmp_path):
    store = BugfixStore(tmp_path / "b.db")
    bid1 = _bug(store)
    bugs = store.list_bugs()
    assert len(bugs) == 1 and bugs[0]["id"] == bid1 and bugs[0]["status"] == "picked_up"

    bid2 = store.upsert_bug(ado_id=12982066, title="updated title", description="", tags="ShellServicesFactory",
                            assigned_to="sdoneria@microsoft.com", project="OC")
    assert bid2 == bid1
    assert store.list_bugs()[0]["title"] == "updated title"


def test_set_bug_status_and_branch(tmp_path):
    store = BugfixStore(tmp_path / "b.db")
    bid = _bug(store)
    store.set_bug_status(bid, "in_progress")
    store.set_bug_branch(bid, branch="bff/bugfix/12982066", worktree_path="C:\\bugfix-worktrees\\12982066")
    bug = store.get_bug(bid)
    assert bug["status"] == "in_progress"
    assert bug["branch"] == "bff/bugfix/12982066"
    assert bug["worktree_path"] == "C:\\bugfix-worktrees\\12982066"


def test_get_bug_by_ado_id(tmp_path):
    store = BugfixStore(tmp_path / "b.db")
    bid = _bug(store)
    found = store.get_bug_by_ado_id(12982066)
    assert found["id"] == bid
    assert store.get_bug_by_ado_id(999999) is None


def test_stage_run_lifecycle_and_rounds(tmp_path):
    store = BugfixStore(tmp_path / "b.db")
    bid = _bug(store)
    assert store.next_round(bid, "planner") == 1

    sr1 = store.create_stage_run(bid, "planner", round_=1)
    assert store.get_stage_run(sr1)["status"] == "running"
    store.finish_stage_run(sr1, status="done", summary="Plan written.", credits=12.5, files_modified=[])
    done = store.get_stage_run(sr1)
    assert done["status"] == "done" and done["summary"] == "Plan written." and done["credits"] == 12.5

    assert store.next_round(bid, "planner") == 2
    sr2 = store.create_stage_run(bid, "planner", round_=2)
    assert sr2 != sr1
    latest = store.latest_stage_run(bid, "planner")
    assert latest["id"] == sr2


def test_finish_stage_run_rejects_unknown_status(tmp_path):
    store = BugfixStore(tmp_path / "b.db")
    bid = _bug(store)
    sr = store.create_stage_run(bid, "coder")
    try:
        store.finish_stage_run(sr, status="not_a_real_status")
        assert False, "should have raised"
    except AssertionError:
        pass


def test_list_stage_runs_ordered_by_start(tmp_path):
    store = BugfixStore(tmp_path / "b.db")
    bid = _bug(store)
    sr1 = store.create_stage_run(bid, "planner")
    store.finish_stage_run(sr1, status="done")
    sr2 = store.create_stage_run(bid, "coder")
    store.finish_stage_run(sr2, status="done")
    runs = store.list_stage_runs(bid)
    assert [r["stage"] for r in runs] == ["planner", "coder"]


def test_recent_stage_runs_for_stage_joins_bug_fields(tmp_path):
    store = BugfixStore(tmp_path / "b.db")
    bid = _bug(store)
    sr = store.create_stage_run(bid, "coder")
    store.finish_stage_run(sr, status="done", summary="4 files - 1 tests - checks 6/6 ok")
    recent = store.recent_stage_runs_for_stage("coder")
    assert len(recent) == 1
    assert recent[0]["bug_ado_id"] == 12982066
    assert "4 files" in recent[0]["summary"]


def test_activity_events_are_ordered_and_incremental(tmp_path):
    store = BugfixStore(tmp_path / "b.db")
    bid = _bug(store)
    sr = store.create_stage_run(bid, "planner")
    store.add_activity_event(sr, {"type": "session.start", "data": {}})
    store.add_activity_event(sr, {"type": "tool.execution_start", "data": {"name": "view"}})
    store.add_activity_event(sr, {"type": "result", "exitCode": 0})

    all_events = store.list_activity_events(sr)
    assert [e["seq"] for e in all_events] == [1, 2, 3]
    assert [e["event_type"] for e in all_events] == ["session.start", "tool.execution_start", "result"]

    since_1 = store.list_activity_events(sr, since_seq=1)
    assert [e["seq"] for e in since_1] == [2, 3]


def test_artifacts_round_trip(tmp_path):
    store = BugfixStore(tmp_path / "b.db")
    bid = _bug(store)
    sr = store.create_stage_run(bid, "planner")
    store.add_artifact(sr, kind="plan", text="## Root cause\n...", extra={"files": 7})
    artifacts = store.list_artifacts(sr)
    assert len(artifacts) == 1
    assert artifacts[0]["kind"] == "plan"
    assert artifacts[0]["extra"]["files"] == 7


def test_multiple_bugs_isolated_independently(tmp_path):
    store = BugfixStore(tmp_path / "b.db")
    bid1 = _bug(store, ado_id=111)
    bid2 = _bug(store, ado_id=222)
    assert bid1 != bid2
    sr1 = store.create_stage_run(bid1, "planner")
    sr2 = store.create_stage_run(bid2, "planner")
    store.finish_stage_run(sr1, status="done")
    store.finish_stage_run(sr2, status="failed", error="copilot exited 1")
    assert store.get_stage_run(sr1)["status"] == "done"
    assert store.get_stage_run(sr2)["status"] == "failed"
    assert store.get_stage_run(sr2)["error"] == "copilot exited 1"
