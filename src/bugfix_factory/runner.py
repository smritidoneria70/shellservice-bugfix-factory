"""Concurrent pipeline runner: polls Azure DevOps for new bugs and runs
several bug pipelines in parallel (ThreadPoolExecutor), each isolated in
its own git worktree. OFF by default — must be explicitly started, same
safety posture as the cleanup factory's automation loop."""
from __future__ import annotations

import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .config import Settings
from .db import BugfixStore
from .orchestrator import Orchestrator

DEFAULT_POLL_INTERVAL_SECONDS = 60


@dataclass
class RunnerStatus:
    running: bool = False
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS
    max_parallel_bugs: int = 3
    poll_count: int = 0
    last_poll_at: str = ""
    last_error: str = ""
    in_flight_bug_ids: set = field(default_factory=set)


class ConcurrentRunner:
    def __init__(self, settings: Settings, store: BugfixStore, orchestrator: Orchestrator | None = None) -> None:
        self.settings = settings
        self.store = store
        self.orchestrator = orchestrator or Orchestrator(settings, store)
        self._status = RunnerStatus(max_parallel_bugs=settings.orchestrator.max_parallel_bugs)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._authorize = False
        # Bug IDs claimed for dispatch (submitted to the pool but possibly
        # not yet running, e.g. queued behind max_parallel_bugs). A bug stays
        # claimed from the moment it is submitted until its run finishes —
        # NOT just while its worker thread is actually executing — so the
        # poll loop never submits the same bug twice while it is still
        # queued/running. Separate from in_flight_bug_ids, which reports
        # only bugs whose worker has actually started (UI-facing).
        self._dispatched: set[str] = set()

    def start(self, *, authorize: bool, poll_interval_seconds: int | None = None) -> dict[str, Any]:
        with self._lock:
            if self._poll_thread is not None and self._poll_thread.is_alive():
                return self.status()
            # Explicit policy: automation is always authorized once the
            # Planner/Reviewer/Tester gates pass. The UI checkbox is retained
            # only for compatibility with older clients.
            self._authorize = self.settings.orchestrator.always_authorize or authorize
            interval = poll_interval_seconds or self.settings.orchestrator.poll_interval_seconds
            self._status = RunnerStatus(running=True, poll_interval_seconds=interval,
                                        max_parallel_bugs=self.settings.orchestrator.max_parallel_bugs)
            self._stop.clear()
            self._executor = ThreadPoolExecutor(max_workers=self.settings.orchestrator.max_parallel_bugs,
                                                thread_name_prefix="bugfix-worker")
            self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True, name="bugfix-poller")
            self._poll_thread.start()
            return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop.set()
            self._status.running = False
            executor = self._executor
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._status.running,
                "poll_interval_seconds": self._status.poll_interval_seconds,
                "max_parallel_bugs": self._status.max_parallel_bugs,
                "poll_count": self._status.poll_count,
                "last_poll_at": self._status.last_poll_at,
                "last_error": self._status.last_error,
                "in_flight_bug_ids": sorted(self._status.in_flight_bug_ids),
            }

    def run_one_bug_now(self, bug_id: str, *, authorize: bool) -> None:
        """Runs a single bug's pipeline synchronously (used for manual
        "run this bug now" triggers from the UI, outside the poll loop).
        Claims the bug first so a concurrent automatic poll dispatch can
        never run the same bug a second time while this is in progress."""
        if not self._claim(bug_id):
            return  # already dispatched (running or queued) elsewhere
        self._run_bug_tracked(bug_id, authorize=authorize)

    def _claim(self, bug_id: str) -> bool:
        """Returns True and marks `bug_id` as dispatched, or False if it was
        already claimed (by an earlier poll cycle or a manual run) and not
        yet finished."""
        with self._lock:
            if bug_id in self._dispatched:
                return False
            self._dispatched.add(bug_id)
            return True

    def _dispatch(self, bug_id: str) -> None:
        """Submits `bug_id` to the worker pool, or runs it inline if no pool
        is active (e.g. a manual run outside the poll loop)."""
        if self._executor is not None:
            self._executor.submit(self._run_bug_tracked, bug_id, authorize=self._authorize)
        else:
            self._run_bug_tracked(bug_id, authorize=self._authorize)

    def _run_bug_tracked(self, bug_id: str, *, authorize: bool) -> None:
        with self._lock:
            self._status.in_flight_bug_ids.add(bug_id)
        try:
            self.orchestrator.run_pipeline_for_bug(bug_id, authorize=authorize)
        except Exception:  # noqa: BLE001 - never let one bug's crash kill the pool
            self.store.set_bug_status(bug_id, "failed")
            with self._lock:
                self._status.last_error = traceback.format_exc()[-2000:]
        finally:
            with self._lock:
                self._status.in_flight_bug_ids.discard(bug_id)
                self._dispatched.discard(bug_id)

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                new_bug_ids = self.orchestrator.poll_and_pickup()
                with self._lock:
                    self._status.poll_count += 1
                    self._status.last_poll_at = datetime.now(timezone.utc).isoformat()
                    self._status.last_error = ""
                # Also sweep any bug still sitting at 'picked_up' — e.g. one
                # picked up by a manual poll BEFORE automation was started,
                # or one claimed-but-never-actually-dispatched after a crash
                # — so nothing is permanently stranded once automation is on.
                stuck_bug_ids = [b["id"] for b in self.store.list_bugs(status="picked_up", limit=500)]
                candidates = list(dict.fromkeys([*new_bug_ids, *stuck_bug_ids]))  # de-duplicated, order preserved
                for bug_id in candidates:
                    if self._claim(bug_id):
                        self._dispatch(bug_id)
                # Feedback is a separate, idempotent sweep. It checks bugs
                # that already have a draft PR; comments are deduplicated in
                # SQLite by PR/thread/comment ID, so polling is safe.
                for bug in self.store.list_bugs(status="done", limit=500):
                    bug_id = bug["id"]
                    if self._claim(bug_id):
                        self._dispatch_feedback(bug_id)
            except Exception:  # noqa: BLE001 - the poll loop must never die silently
                with self._lock:
                    self._status.last_error = traceback.format_exc()[-2000:]
            self._stop.wait(self._status.poll_interval_seconds)

    def _dispatch_feedback(self, bug_id: str) -> None:
        if self._executor is not None:
            self._executor.submit(self._run_feedback_tracked, bug_id)
        else:
            self._run_feedback_tracked(bug_id)

    def _run_feedback_tracked(self, bug_id: str) -> None:
        with self._lock:
            self._status.in_flight_bug_ids.add(bug_id)
        try:
            self.orchestrator.process_pr_feedback(bug_id, authorize=self._authorize)
        except Exception:
            with self._lock:
                self._status.last_error = traceback.format_exc()[-2000:]
        finally:
            with self._lock:
                self._status.in_flight_bug_ids.discard(bug_id)
                self._dispatched.discard(bug_id)
