"""Prompt templates for each pipeline stage. Kept separate from
orchestrator.py so the actual instructions given to Copilot CLI are easy to
read, review, and change without touching orchestration logic."""
from __future__ import annotations


def planner_prompt(*, ado_id: int, title: str, description: str,
                   analyzer_evidence: str = "") -> str:
    return f"""You are the PLANNER stage of an automated bug-fix pipeline for the ShellServices repository.

This is a planning task. Do NOT edit source files, commit, push, or create a pull request. You may read
files and search the repo. For analyzer-backed bugs (IDE0005, compiler warnings, unused usings, etc.),
you may run the targeted build/analyzer command supplied below to gather exact diagnostics. Build outputs
are disposable; do not treat generated/artifact changes as source fixes, and report any source changes
you observe.

## Bug (Azure DevOps #{ado_id})
Title: {title}

Description:
{description}

## Pre-collected analyzer evidence
{analyzer_evidence or "No targeted analyzer evidence was collected for this bug."}

## Your task
Investigate this bug against the CURRENT code in this checkout and write a plan with exactly these sections,
each as a markdown heading. Be concrete: cite real file paths and line numbers you actually read, not guesses.

### What the plan changes
List every file you plan to touch and, for each, exactly what changes (e.g. "fix typo 'accross' -> 'across'
in TeamDocuments/AzSec.md:3"). If the bug description already lists specific files/lines, verify each one by
reading the actual file at that line before including it — if a line number or text doesn't match current
content, say so explicitly rather than assuming the bug report is correct.

### Root cause
Explain why the bug exists, citing the real file/line content you found.

### Fix location
The precise file(s) and line(s) where the fix should be made.

### Acceptance criteria
A short numbered list of what must be true after the fix (e.g. "no remaining instance of the misspelling in
the repo", "build still succeeds", "no other file reference breaks").

### Risk
Anything that could make this fix unsafe or incomplete (e.g. a line number that doesn't match, a file that
doesn't exist, text that appears in a context where changing it would be wrong).

End your response with exactly one line reading either `READY_FOR_CODER: yes` or `READY_FOR_CODER: no`,
depending on whether you found a concrete, safe, fully-specified fix to hand off."""


def coder_prompt(*, ado_id: int, title: str, plan_text: str, build_command: list[str]) -> str:
    build_cmd = " ".join(build_command)
    return f"""You are the CODER stage of an automated bug-fix pipeline for ShellServices. You are working in a
disposable git worktree branched from origin/master — it is safe to edit files and run shell commands here.

## Bug (Azure DevOps #{ado_id})
Title: {title}

## Approved plan from the Planner stage
{plan_text}

## Your task
1. Implement EXACTLY the fix described in the plan above. Do not make unrelated changes.
2. Re-read each file you are about to change immediately before editing it, in case content has moved since
   the plan was written; if something doesn't match, fix it correctly rather than blindly applying the plan.
3. Run `{build_cmd}` (or the most relevant narrower build/test command if this repo's structure makes that
   clearer) to confirm nothing is broken. If it fails, fix the regression before finishing.
4. Do NOT commit, push, or create a pull request — a separate stage does that. Leave the changes uncommitted
   in the working tree when you are done.

End your response with one line reading either `IMPLEMENTATION_COMPLETE: yes` or `IMPLEMENTATION_COMPLETE: no`,
and a one-sentence reason if `no`."""


def reviewer_prompt(*, ado_id: int, title: str, plan_text: str, diff_text: str) -> str:
    diff_excerpt = diff_text[:12000]
    truncated_note = "\n\n[diff truncated for length]" if len(diff_text) > 12000 else ""
    return f"""You are the REVIEWER stage of an automated bug-fix pipeline — an INDEPENDENT reviewer. This is a
READ-ONLY review task. Do NOT edit any file. Do NOT run anything that changes repository state.

## Bug (Azure DevOps #{ado_id})
Title: {title}

## The plan the Coder was asked to follow
{plan_text}

## The actual diff produced (git diff origin/master)
```diff
{diff_excerpt}{truncated_note}
```

## Your task
Review the diff against the plan and the bug. Check:
- Does the diff actually match what the plan said it would do?
- Are there any unrelated or unexplained changes?
- Could this change break anything else (search the repo for other references if needed)?
- Is anything in the diff factually wrong (e.g. "fixing" text that wasn't actually broken)?

Write your findings as a short list (severity: high/medium/low, one line each; "no findings" if none).

End your response with exactly one line reading either `VERDICT: approved` or `VERDICT: changes_requested`."""


def feedback_prompt(*, ado_id: int, title: str, diff_text: str, comment: str) -> str:
    return f"""You are the PR FEEDBACK REVIEWER for ShellServices bug AB#{ado_id}.

Review this new human PR comment against the current diff. Do not edit files in this turn.

Bug title: {title}

Reviewer comment:
{comment}

Current diff:
```diff
{diff_text[:14000]}
```

Classify the comment as exactly one of:
- `actionable`: a code or test change is required
- `no_change_needed`: answer can be given without changing code
- `unclear`: needs a human clarification

Explain the classification and, for actionable comments, describe the smallest safe change.
End with exactly one line: `CLASSIFICATION: actionable`, `CLASSIFICATION: no_change_needed`, or
`CLASSIFICATION: unclear`."""
