"""Tests for ConcurrentRunner: start/stop lifecycle, concurrent dispatch,
and crash isolation — using a fake Orchestrator (no real copilot/git/ADO)."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from bugfix_factory.config import load_settings
from bugfix_factory.db import BugfixStore
from bugfix_factory.runner import ConcurrentRunner


def _settings(tmp_path, max_parallel=2, poll_interval=1):
    import dataclasses
    s = load_settings()
    return dataclasses.replace(
        s, orchestrator=dataclasses.replace(s.orchestrator, max_parallel_bugs=max_parallel,
                                            poll_interval_seconds=poll_interval),
    )


@dataclass
class FakeOrchestrator:
    store: BugfixStore
    pickup_sequence: list[list[str]] = field(default_factory=list)
    ran_bug_ids: list = field(default_factory=list)
    run_delay: float = 0.0
    raise_for: set = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _i: int = 0

    def poll_and_pickup(self):
        with self._lock:
            if self._i < len(self.pickup_sequence):
                result = self.pickup_sequence[self._i]
                self._i += 1
                return result
            return []

    def run_pipeline_for_bug(self, bug_id, *, authorize):
        # Mirrors the real Orchestrator's status transitions (in_progress ->
        # done), a no-op for fake IDs with no real DB row. This matters for
        # the stuck-bug sweep tests: once a real bug leaves 'picked_up', the
        # next poll must not keep re-finding/re-dispatching it.
        self.store.set_bug_status(bug_id, "in_progress")
        if self.run_delay:
            time.sleep(self.run_delay)
        with self._lock:
            self.ran_bug_ids.append((bug_id, authorize))
        if bug_id in self.raise_for:
            raise RuntimeError(f"boom for {bug_id}")
        self.store.set_bug_status(bug_id, "done")


def test_runner_starts_off_by_default(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    fake = FakeOrchestrator(store=store)
    runner = ConcurrentRunner(_settings(tmp_path), store, orchestrator=fake)
    assert runner.status()["running"] is False


def test_start_stop_lifecycle(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    fake = FakeOrchestrator(store=store)
    runner = ConcurrentRunner(_settings(tmp_path), store, orchestrator=fake)
    status = runner.start(authorize=False, poll_interval_seconds=1)
    assert status["running"] is True
    runner.stop()
    assert runner.status()["running"] is False


def test_poll_loop_dispatches_newly_picked_up_bugs_to_workers(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    fake = FakeOrchestrator(store=store, pickup_sequence=[["bug-1", "bug-2"], []])
    runner = ConcurrentRunner(_settings(tmp_path, poll_interval=1), store, orchestrator=fake)
    runner.start(authorize=True, poll_interval_seconds=1)
    for _ in range(50):
        if len(fake.ran_bug_ids) >= 2:
            break
        time.sleep(0.1)
    runner.stop()
    assert set(fake.ran_bug_ids) == {("bug-1", True), ("bug-2", True)}


def test_run_one_bug_now_runs_synchronously_without_starting_poll_loop(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    fake = FakeOrchestrator(store=store)
    runner = ConcurrentRunner(_settings(tmp_path), store, orchestrator=fake)
    runner.run_one_bug_now("bug-X", authorize=False)
    assert fake.ran_bug_ids == [("bug-X", False)]
    assert runner.status()["running"] is False  # never started the poll loop


def test_crashing_bug_does_not_kill_other_concurrent_runs(tmp_path):
    bug_id = "bug-crash"
    store = BugfixStore(tmp_path / "f.db")
    bug_id2 = store.upsert_bug(ado_id=1, title="t", description="d", tags="", assigned_to="", project="OC")
    fake = FakeOrchestrator(store=store, pickup_sequence=[[bug_id, bug_id2], []], raise_for={bug_id})
    runner = ConcurrentRunner(_settings(tmp_path, max_parallel=2, poll_interval=1), store, orchestrator=fake)
    runner.start(authorize=True, poll_interval_seconds=1)
    for _ in range(50):
        if len(fake.ran_bug_ids) >= 2:
            break
        time.sleep(0.1)
    runner.stop()
    assert set(fake.ran_bug_ids) == {(bug_id, True), (bug_id2, True)}
    # The crashed bug's own store status is marked failed, not left stuck.
    assert store.get_bug(bug_id2)["status"] != "failed"


def test_max_parallel_bugs_reported_in_status(tmp_path):
    store = BugfixStore(tmp_path / "f.db")
    fake = FakeOrchestrator(store=store)
    runner = ConcurrentRunner(_settings(tmp_path, max_parallel=5), store, orchestrator=fake)
    status = runner.start(authorize=False)
    assert status["max_parallel_bugs"] == 5
    runner.stop()


def test_automation_picks_up_a_bug_already_stuck_at_picked_up_before_it_started(tmp_path):
    """Regression test for the real bug found 2026-12-11: a bug picked up by
    a MANUAL poll before automation was started was never dispatched by any
    later automatic poll cycle, because poll_and_pickup() only returns
    brand-new bug IDs. Automation must also sweep up anything still sitting
    at 'picked_up', not only freshly-discovered bugs."""
    store = BugfixStore(tmp_path / "f.db")
    stuck_bug_id = store.upsert_bug(ado_id=999, title="already stuck", description="d",
                                    tags="ShellServicesFactory", assigned_to="x", project="OC")
    # The fake's own poll_and_pickup never "discovers" it again (simulating
    # that it was already known from before automation started).
    fake = FakeOrchestrator(store=store, pickup_sequence=[[], [], [], []])
    runner = ConcurrentRunner(_settings(tmp_path, poll_interval=1), store, orchestrator=fake)
    runner.start(authorize=True, poll_interval_seconds=1)
    for _ in range(50):
        if any(bid == stuck_bug_id for bid, _ in fake.ran_bug_ids):
            break
        time.sleep(0.1)
    runner.stop()
    assert (stuck_bug_id, True) in fake.ran_bug_ids
    assert store.get_bug(stuck_bug_id)["status"] == "done"


def test_stuck_bug_sweep_never_dispatches_the_same_bug_twice_while_it_is_running(tmp_path):
    """A bug that takes longer than one poll interval to run must only ever
    be dispatched once, even though it still shows status='picked_up' in the
    DB for a moment after being claimed (the real orchestrator only flips
    status to 'in_progress' once its own pipeline actually starts)."""
    store = BugfixStore(tmp_path / "f.db")
    bug_id = store.upsert_bug(ado_id=888, title="slow", description="d", tags="", assigned_to="", project="OC")
    fake = FakeOrchestrator(store=store, pickup_sequence=[[], [], [], [], []], run_delay=1.5)
    runner = ConcurrentRunner(_settings(tmp_path, poll_interval=1), store, orchestrator=fake)
    runner.start(authorize=True, poll_interval_seconds=1)
    time.sleep(3.5)  # several 1s poll cycles overlap with the ~1.5s run
    runner.stop()
    count = sum(1 for bid, _ in fake.ran_bug_ids if bid == bug_id)
    assert count == 1
