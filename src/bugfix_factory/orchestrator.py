"""5-stage pipeline orchestrator: Planner -> Coder -> Reviewer (loop) ->
Tester -> Draft PR, for one bug at a time, with injectable dependencies so
the real logic can be tested without invoking the real Copilot CLI/git/ADO
on every test run."""
from __future__ import annotations

import html
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import prompts
from .ado_client import AdoClient
from .config import Settings
from .copilot_cli import CopilotRunResult, run_copilot
from .db import BugfixStore
from .git_ops import (
    commit_all,
    diff_text,
    has_uncommitted_changes,
    prepare_worktree,
    push_branch,
    remove_worktree,
    run_git,
)

# Building sources/ShellServiceCore.sln repackages these files every single
# run (non-deterministic byte-level repacking in the Ev2 packaging step),
# even with zero source changes — confirmed by reproducing it twice on
# 2026-12-11. They must never leak into a diff or a PR, so the real build
# wrapper reverts them immediately before AND after every build.
_BUILD_ARTIFACT_PATHS_TO_IGNORE = (
    "sources/Tools/ServiceManagement/Ev2ActionGroupDefinition/SetupGenevaLogsAccount/",
)

MAX_REVIEW_ROUNDS = 3

CopilotRunner = Callable[..., CopilotRunResult]


def _strip_html(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def _first_line(text: str, limit: int = 300) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return line[:limit]


def _needs_analyzer_evidence(bug: dict[str, Any]) -> bool:
    text = f"{bug.get('title', '')}\n{bug.get('description', '')}".lower()
    return any(token in text for token in ("ide0005", "unused using", "unused usings", "analyzer warning"))


def _collect_analyzer_evidence(settings: Settings, bug: dict[str, Any]) -> tuple[str, str]:
    """Run the configured targeted solution only for analyzer-backed bugs.

    This is evidence collection, not a source edit. Build outputs are
    disposable, and the known non-deterministic packaging artifacts are
    restored before returning so the Planner cannot accidentally turn them
    into a proposed fix.
    """
    if not _needs_analyzer_evidence(bug):
        return "", settings.coding.shellservices_checkout_path
    checkout = settings.coding.shellservices_checkout_path
    if not checkout:
        return "Analyzer evidence unavailable: coding.shellservices_checkout_path is empty.", ""
    analysis_branch = f"{settings.coding.branch_prefix}/planner/{bug['ado_id']}"
    analysis_cwd = prepare_worktree(settings.coding, branch_name=analysis_branch)
    command = [
        *settings.coding.build_command,
        "-p:TreatWarningsAsErrors=false",
        "-p:WarningsAsErrors=IDE0005",
        "-p:EnforceCodeStyleInBuild=true",
        "-p:RunAnalyzers=true",
    ]
    try:
        proc = subprocess.run(command, cwd=analysis_cwd, capture_output=True, text=True, timeout=3600)
        _revert_known_build_artifacts(analysis_cwd)
        output = ((proc.stdout or "") + "\n" + (proc.stderr or ""))[-20000:]
        evidence = (
            f"Command: {' '.join(command)}\n"
            f"Exit code: {proc.returncode}\n"
            "The following is raw build/analyzer output. Use only diagnostics that "
            "are present in this evidence:\n" + output
        )
        return evidence, analysis_cwd
    except Exception as exc:  # noqa: BLE001 - surfaced in the Planner evidence
        _revert_known_build_artifacts(analysis_cwd)
        return f"Analyzer evidence collection failed: {exc}", analysis_cwd
    finally:
        # Cleanup is performed by run_pipeline_for_bug after Copilot has read
        # the same fresh analysis worktree. Do not remove it here.
        pass


@dataclass
class PipelineDeps:
    """Every side-effecting operation the pipeline performs. Production
    wiring uses the real copilot/git/ADO calls; tests inject fakes — same
    shape as full_run.py's FullRunDeps / factory_workflow's injected seams
    in the other factory project."""

    run_copilot_stage: CopilotRunner
    prepare_worktree: Callable[..., str]
    has_uncommitted_changes: Callable[[str], bool]
    diff_text: Callable[..., str]
    commit_all: Callable[[str, str], str]
    push_branch: Callable[[str, str], None]
    find_existing_pr: Callable[[str], Any]
    create_pr: Callable[..., Any]
    run_build: Callable[..., subprocess.CompletedProcess]


def _revert_known_build_artifacts(cwd: str, base_ref: str = "origin/master") -> None:
    for path in _BUILD_ARTIFACT_PATHS_TO_IGNORE:
        run_git(["checkout", base_ref, "--", path], cwd=cwd)


def real_deps(settings: Settings, ado: AdoClient) -> PipelineDeps:
    def run_build(cwd: str) -> subprocess.CompletedProcess:
        # Revert first in case a prior Coder run already left drift, then
        # build, then revert again — the build itself regenerates them.
        _revert_known_build_artifacts(cwd)
        result = subprocess.run(settings.coding.build_command, cwd=cwd, capture_output=True, text=True, timeout=3600)
        _revert_known_build_artifacts(cwd)
        return result

    def find_existing_pr(branch: str) -> Any:
        found = ado.find_pull_requests_by_source_branch(branch)
        return found[0] if found else None

    def create_pr(branch: str, title: str, description: str) -> Any:
        return ado.create_pull_request(branch, settings.azure_devops.default_branch, title, description, is_draft=True)

    return PipelineDeps(
        run_copilot_stage=lambda **kw: run_copilot(settings.copilot, **kw),
        prepare_worktree=lambda **kw: prepare_worktree(settings.coding, **kw),
        has_uncommitted_changes=has_uncommitted_changes,
        diff_text=diff_text,
        commit_all=commit_all,
        push_branch=push_branch,
        find_existing_pr=find_existing_pr,
        create_pr=create_pr,
        run_build=run_build,
    )


class Orchestrator:
    def __init__(self, settings: Settings, store: BugfixStore, deps: PipelineDeps | None = None,
                ado: AdoClient | None = None) -> None:
        self.settings = settings
        self.store = store
        self._ado = ado
        self.deps = deps or real_deps(settings, self.ado())

    def ado(self) -> AdoClient:
        if self._ado is None:
            self._ado = AdoClient(self.settings)
        return self._ado

    # ----- pickup -----

    def poll_and_pickup(self) -> list[str]:
        """Finds bugs matching the configured pickup query, upserts them,
        and returns the bug IDs that are newly picked up (not seen before)."""
        ado_ids = self.ado().query_pickup_bugs()
        newly_picked_up: list[str] = []
        for ado_id in ado_ids:
            already_known = self.store.get_bug_by_ado_id(ado_id) is not None
            work_item = self.ado().get_work_item(ado_id)
            fields = work_item.get("fields", {})
            bug_id = self.store.upsert_bug(
                ado_id=ado_id,
                title=fields.get("System.Title") or "",
                description=_strip_html(fields.get("System.Description") or ""),
                tags=fields.get("System.Tags") or "",
                assigned_to=(fields.get("System.AssignedTo") or {}).get("uniqueName", ""),
                project=fields.get("System.TeamProject") or "",
            )
            if not already_known:
                newly_picked_up.append(bug_id)
        return newly_picked_up

    # ----- one stage -----

    def _run_stage(self, bug: dict[str, Any], stage: str, prompt: str, *, cwd: str) -> tuple[CopilotRunResult, str]:
        round_ = self.store.next_round(bug["id"], stage)
        stage_run_id = self.store.create_stage_run(bug["id"], stage, round_=round_)
        run_dir = str(Path(self.settings.coding.worktree_root) / "_runs" / stage_run_id)

        def on_event(evt: dict[str, Any]) -> None:
            self.store.add_activity_event(stage_run_id, evt)

        result = self.deps.run_copilot_stage(prompt=prompt, cwd=cwd, run_dir=run_dir, on_event=on_event)
        return result, stage_run_id

    def _credits(self, result: CopilotRunResult) -> float:
        return float(result.usage.get("totalPremiumRequestCost", 0) or 0)

    # ----- full pipeline for one bug -----

    def run_pipeline_for_bug(self, bug_id: str, *, authorize: bool) -> None:
        bug = self.store.get_bug(bug_id)
        if bug is None:
            raise KeyError(bug_id)
        self.store.set_bug_status(bug_id, "in_progress")

        # 1. Planner — read-only, against the real checkout (no worktree yet).
        analyzer_evidence, planner_cwd = _collect_analyzer_evidence(self.settings, bug)
        try:
            plan_result, plan_run = self._run_stage(
                bug, "planner",
                prompts.planner_prompt(
                    ado_id=bug["ado_id"],
                    title=bug["title"],
                    description=bug["description"],
                    analyzer_evidence=analyzer_evidence,
                ),
                cwd=planner_cwd,
            )
        finally:
            if planner_cwd != self.settings.coding.shellservices_checkout_path:
                try:
                    remove_worktree(self.settings.coding, worktree_path=planner_cwd)
                    run_git(
                        ["branch", "-D", f"{self.settings.coding.branch_prefix}/planner/{bug['ado_id']}"],
                        cwd=self.settings.coding.shellservices_checkout_path,
                    )
                except Exception:
                    pass
        ready = "READY_FOR_CODER: yes" in plan_result.final_message
        self.store.add_artifact(plan_run, kind="plan", text=plan_result.final_message)
        self.store.finish_stage_run(
            plan_run, status="done" if plan_result.exit_code == 0 else "failed",
            summary=_first_line(plan_result.final_message), verdict="ready" if ready else "not_ready",
            credits=self._credits(plan_result), error=plan_result.error or "",
        )
        if plan_result.exit_code != 0 or not ready:
            self.store.set_bug_status(bug_id, "blocked")
            return
        plan_text = plan_result.final_message

        # 2. Coder — needs its own worktree/branch.
        branch = f"{self.settings.coding.branch_prefix}/{bug['ado_id']}"
        worktree = self.deps.prepare_worktree(branch_name=branch)
        self.store.set_bug_branch(bug_id, branch=branch, worktree_path=worktree)

        for attempt in range(1, MAX_REVIEW_ROUNDS + 1):
            coder_result, coder_run = self._run_stage(
                bug, "coder",
                prompts.coder_prompt(ado_id=bug["ado_id"], title=bug["title"], plan_text=plan_text,
                                     build_command=self.settings.coding.build_command),
                cwd=worktree,
            )
            self.store.finish_stage_run(
                coder_run, status="done" if coder_result.exit_code == 0 else "failed",
                summary=_first_line(coder_result.final_message), credits=self._credits(coder_result),
                files_modified=coder_result.files_modified, error=coder_result.error or "",
            )
            if coder_result.exit_code != 0:
                self.store.set_bug_status(bug_id, "blocked")
                return
            if not self.deps.has_uncommitted_changes(worktree):
                self.store.finish_stage_run(coder_run, status="failed", error="Coder made no changes to the working tree.")
                self.store.set_bug_status(bug_id, "blocked")
                return

            # 3. Reviewer — independent, read-only, against the real diff.
            diff = self.deps.diff_text(worktree)
            review_result, review_run = self._run_stage(
                bug, "reviewer",
                prompts.reviewer_prompt(ado_id=bug["ado_id"], title=bug["title"], plan_text=plan_text, diff_text=diff),
                cwd=worktree,
            )
            approved = "VERDICT: approved" in review_result.final_message
            self.store.add_artifact(
                review_run,
                kind="review_process",
                text=(
                    "Reviewer process used:\n"
                    "1. Compared the actual git diff against the Planner's approved plan.\n"
                    "2. Checked whether every requested bug requirement was implemented.\n"
                    "3. Looked for unrelated files, unrelated edits, generated artifacts, and formatting drift.\n"
                    "4. Inspected surrounding source context and searched for regression risks where needed.\n"
                    "5. Recorded findings by severity (high/medium/low), or recorded 'no findings'.\n"
                    "6. Issued a final verdict: approved or changes_requested.\n\n"
                    "Evidence source: the Reviewer ran read-only against the actual worktree diff; "
                    "the raw Copilot activity events are available in the Activity tab."
                ),
            )
            self.store.add_artifact(review_run, kind="review", text=review_result.final_message)
            self.store.finish_stage_run(
                review_run, status="done" if review_result.exit_code == 0 else "failed",
                summary=_first_line(review_result.final_message),
                verdict="approved" if approved else "changes_requested",
                credits=self._credits(review_result), error=review_result.error or "",
            )
            if approved:
                break
            if attempt == MAX_REVIEW_ROUNDS:
                self.store.set_bug_status(bug_id, "blocked")
                return
            plan_text = (
                f"{plan_text}\n\n## Reviewer feedback (round {attempt}) — address this before continuing:\n"
                f"{review_result.final_message}"
            )

        # 4. Tester — a real, deterministic build (not self-reported by an LLM).
        tester_run = self.store.create_stage_run(bug_id, "tester", round_=self.store.next_round(bug_id, "tester"))
        proc = self.deps.run_build(worktree)
        tail = (proc.stdout or "")[-4000:] + "\n" + (proc.stderr or "")[-1000:]
        self.store.add_artifact(tester_run, kind="test_output", text=tail)
        self.store.finish_stage_run(tester_run, status="done" if proc.returncode == 0 else "failed",
                                    summary=f"Build exit code {proc.returncode}")
        if proc.returncode != 0:
            self.store.set_bug_status(bug_id, "blocked")
            return

        # 5. Draft PR — only with explicit authorize.
        pr_run = self.store.create_stage_run(bug_id, "draft_pr", round_=self.store.next_round(bug_id, "draft_pr"))
        if not authorize:
            self.store.finish_stage_run(pr_run, status="skipped",
                                        summary="authorize=False; nothing committed, pushed, or PR'd.")
            self.store.set_bug_status(bug_id, "done")
            return

        commit_message = (
            f"[Bugfix] {bug['title']}\n\nFixes AB#{bug['ado_id']}\n\n"
            "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>"
        )
        self.deps.commit_all(worktree, commit_message)
        existing = self.deps.find_existing_pr(branch)
        if existing is not None:
            pr = existing
        else:
            self.deps.push_branch(worktree, branch)
            pr = self.deps.create_pr(branch, f"[Bugfix] {bug['title']}",
                                     f"Fixes AB#{bug['ado_id']}\n\n{_first_line(plan_text)}")
        self.store.add_artifact(pr_run, kind="pr", text=pr.url, extra={"pr_id": pr.pull_request_id})
        self.store.finish_stage_run(pr_run, status="done", summary=pr.url)
        self.store.set_bug_status(bug_id, "done")

    def process_pr_feedback(self, bug_id: str, *, authorize: bool, max_rounds: int = 3) -> dict[str, Any]:
        """Process new human comments on the bug's latest draft PR.

            Every comment is recorded by `(pr_id, thread_id, comment_id)` before
            analysis, so polling/retries cannot reply twice. Actionable comments
            get a bounded coder -> ShellServiceCore build -> commit/push cycle;
            every classification receives a reply in its original thread.
            """
        bug = self.store.get_bug(bug_id)
        if not bug:
            raise KeyError(bug_id)
        pr_artifacts = []
        for sr in reversed(self.store.list_stage_runs(bug_id)):
            if sr["stage"] == "draft_pr":
                pr_artifacts = self.store.list_artifacts(sr["id"])
                break
        pr_extra = next((a["extra"] for a in pr_artifacts if a["kind"] == "pr"), {})
        pr_id = int(pr_extra.get("pr_id") or 0)
        if not pr_id:
            return {"processed": 0, "reason": "No PR id recorded."}

        threads = self.ado().list_pr_threads(pr_id)
        pending: list[dict[str, Any]] = []
        for thread in threads:
            thread_id = int(thread.get("id") or 0)
            for comment in thread.get("comments") or []:
                comment_id = int(comment.get("id") or 0)
                content = (comment.get("content") or "").strip()
                if not thread_id or not comment_id or not content:
                    continue
                author = (comment.get("author") or {}).get("uniqueName", "")
                if author == bug.get("assigned_to"):
                    continue
                if self.store.add_pr_feedback(
                    bug_id=bug_id, pr_id=pr_id, thread_id=thread_id,
                    comment_id=comment_id, author=author, content=content
                ):
                    pending.append({"thread_id": thread_id, "comment_id": comment_id,
                                    "author": author, "content": content})

        # A previous poll may have recorded more comments than its bounded
        # feedback round processed. Re-queue those existing unprocessed
        # records here; the old implementation only considered newly
        # inserted records, which permanently stranded overflow comments.
        existing_pending = self.store.list_unprocessed_feedback(bug_id, pr_id=pr_id)
        seen = {(item["thread_id"], item["comment_id"]) for item in pending}
        for item in existing_pending:
            key = (item["thread_id"], item["comment_id"])
            if key not in seen:
                pending.append({
                    "thread_id": item["thread_id"],
                    "comment_id": item["comment_id"],
                    "author": item["author"],
                    "content": item["content"],
                })

        processed = 0
        for item in pending[:max_rounds]:
            worktree = bug.get("worktree_path") or ""
            diff = diff_text(worktree)
            result, feedback_run = self._run_stage(
                bug, "pr_feedback",
                prompts.feedback_prompt(ado_id=bug["ado_id"], title=bug["title"],
                                        diff_text=diff, comment=item["content"]),
                cwd=worktree,
            )
            classification = (
                "actionable" if "CLASSIFICATION: actionable" in result.final_message
                else "no_change_needed" if "CLASSIFICATION: no_change_needed" in result.final_message
                else "unclear"
            )
            response = result.final_message
            if classification == "actionable" and authorize:
                coder_prompt = (
                    f"Implement the smallest safe change requested by this PR comment for AB#{bug['ado_id']}.\n"
                    f"Comment:\n{item['content']}\nCurrent diff:\n{diff}\n"
                    "Edit only the necessary files, then leave changes uncommitted."
                )
                coder, coder_run = self._run_stage(bug, "pr_feedback", coder_prompt, cwd=worktree)
                self.store.finish_stage_run(
                    coder_run, status="done" if coder.exit_code == 0 else "failed",
                    summary="Feedback coder pass",
                    credits=float(coder.usage.get("totalPremiumRequestCost", 0) or 0),
                    files_modified=coder.files_modified, error=coder.error or "",
                )
                response += "\n\nImplementation result:\n" + coder.final_message
                if coder.exit_code == 0 and has_uncommitted_changes(worktree):
                    tester = self.deps.run_build(worktree)
                    if tester.returncode == 0:
                        commit_all(worktree, f"[Bugfix] Address PR feedback for AB#{bug['ado_id']}")
                        push_branch(worktree, bug["branch"])
                        response += "\n\nBuild passed and the feedback fix was pushed."
                    else:
                        response += "\n\nBuild failed; no feedback fix was pushed."
            elif classification == "actionable":
                response += "\n\nAuthorization is disabled; no code was changed."

            if authorize:
                self.ado().reply_to_pr_thread(pr_id, item["thread_id"], response, item["comment_id"])
            self.store.finish_feedback(
                self._feedback_id(bug_id, pr_id, item["thread_id"], item["comment_id"]),
                classification=classification, response=response,
            )
            self.store.finish_stage_run(
                feedback_run, status="done", verdict=classification,
                summary=f"Processed PR comment {item['comment_id']}",
                credits=float(result.usage.get("totalPremiumRequestCost", 0) or 0),
            )
            processed += 1
        return {"processed": processed, "pr_id": pr_id}

    def _feedback_id(self, bug_id: str, pr_id: int, thread_id: int, comment_id: int) -> str:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT id FROM pr_feedback WHERE bug_id=? AND pr_id=? AND thread_id=? AND comment_id=?",
                (bug_id, pr_id, thread_id, comment_id),
            ).fetchone()
        if not row:
            raise KeyError("feedback record disappeared before completion")
        return str(row["id"])
