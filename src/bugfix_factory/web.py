"""Local web UI/API for the ShellServices bug-fix factory: a Capacity-board
style dashboard (Planner/Coder/Reviewer/Tester/Draft-PR cards) plus a bugs
queue and a live per-stage activity/plan/review detail panel."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import Settings
from .db import STAGES, BugfixStore
from .orchestrator import Orchestrator
from .runner import ConcurrentRunner

STAGE_LABELS = {
    "planner": "Planner",
    "coder": "Coder",
    "reviewer": "Reviewer",
    "tester": "Tester",
    "draft_pr": "Draft PR & Pipeline",
    "pr_feedback": "PR Feedback",
}


def create_app(settings: Settings, *, db_path: str | Path):
    try:
        from fastapi import FastAPI, HTTPException, Query
        from fastapi.responses import HTMLResponse, JSONResponse
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("FastAPI/uvicorn is not installed. Run: pip install -e .[web]") from exc

    store = BugfixStore(db_path)
    orchestrator = Orchestrator(settings, store)
    runner = ConcurrentRunner(settings, store, orchestrator=orchestrator)
    app = FastAPI(title="ShellServices Bug-fix Factory", version="0.1.0")

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return _INDEX_HTML

    @app.get("/api/summary")
    def summary() -> dict[str, Any]:
        cards = []
        for stage in STAGES:
            recent = store.recent_stage_runs_for_stage(stage, limit=25)
            cards.append({
                "stage": stage,
                "label": STAGE_LABELS[stage],
                "working": any(r["status"] == "running" for r in recent),
                "recent": recent[:10],
                "recent_count": len(recent),
            })
        bugs = store.list_bugs(limit=200)
        return {
            "cards": cards,
            "runner": runner.status(),
            "bugs_summary": {
                "total": len(bugs),
                "in_progress": sum(1 for b in bugs if b["status"] == "in_progress"),
                "done": sum(1 for b in bugs if b["status"] == "done"),
                "blocked": sum(1 for b in bugs if b["status"] == "blocked"),
                "failed": sum(1 for b in bugs if b["status"] == "failed"),
            },
        }

    @app.get("/api/bugs")
    def list_bugs(status: str | None = Query(default=None)) -> list[dict[str, Any]]:
        return store.list_bugs(status=status)

    @app.get("/api/bugs/{bug_id}")
    def bug_detail(bug_id: str) -> dict[str, Any]:
        bug = store.get_bug(bug_id)
        if not bug:
            raise HTTPException(status_code=404, detail="Bug not found")
        stage_runs = store.list_stage_runs(bug_id)
        for sr in stage_runs:
            sr["artifacts"] = store.list_artifacts(sr["id"])
        return {"bug": bug, "stage_runs": stage_runs, "feedback": store.list_feedback(bug_id)}

    @app.get("/api/stage_runs/{stage_run_id}")
    def stage_run_detail(stage_run_id: str) -> dict[str, Any]:
        sr = store.get_stage_run(stage_run_id)
        if not sr:
            raise HTTPException(status_code=404, detail="Stage run not found")
        sr["artifacts"] = store.list_artifacts(stage_run_id)
        return sr

    @app.get("/api/stage_runs/{stage_run_id}/activity")
    def stage_run_activity(stage_run_id: str, since_seq: int = Query(default=0)) -> list[dict[str, Any]]:
        return store.list_activity_events(stage_run_id, since_seq=since_seq)

    @app.post("/api/bugs/poll")
    def poll_now() -> dict[str, Any]:
        new_ids = orchestrator.poll_and_pickup()
        return {"new_bug_ids": new_ids, "count": len(new_ids)}

    @app.post("/api/bugs/{bug_id}/run")
    def run_bug(bug_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if not store.get_bug(bug_id):
            raise HTTPException(status_code=404, detail="Bug not found")
        authorize = settings.orchestrator.always_authorize or bool((payload or {}).get("authorize", False))
        import threading
        threading.Thread(target=runner.run_one_bug_now, args=(bug_id,),
                         kwargs={"authorize": authorize}, daemon=True).start()
        return {"started": True, "bug_id": bug_id, "authorize": authorize}

    @app.get("/api/runner")
    def runner_status() -> dict[str, Any]:
        return runner.status()

    @app.post("/api/runner/start")
    def runner_start(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        authorize = settings.orchestrator.always_authorize or bool((payload or {}).get("authorize", False))
        interval = (payload or {}).get("poll_interval_seconds")
        return runner.start(authorize=authorize, poll_interval_seconds=interval)

    @app.post("/api/runner/stop")
    def runner_stop() -> dict[str, Any]:
        return runner.stop()

    @app.exception_handler(Exception)
    async def on_error(_request, exc: Exception):  # type: ignore[no-untyped-def]
        return JSONResponse(status_code=500, content={"error": str(exc)})

    return app


_INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>ShellServices Bug-fix Factory</title>
<style>
body{font-family:Segoe UI,Arial,sans-serif;margin:0;background:#0f172a;color:#e2e8f0}
.top{padding:12px 18px;background:#111827;border-bottom:1px solid #334155;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
button{background:#2563eb;color:#fff;border:0;border-radius:6px;padding:7px 10px;cursor:pointer;font-size:12px}
button.secondary{background:#475569}
button.warn{background:#dc2626}
input{background:#0b1220;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:6px;font-size:12px}
.cards{display:grid;grid-template-columns:repeat(5,minmax(180px,1fr));gap:10px;padding:12px}
.card{background:#111827;border:1px solid #334155;border-radius:10px;padding:10px;cursor:pointer}
.card:hover{border-color:#60a5fa}
.card-head{display:flex;justify-content:space-between;align-items:center;font-weight:600;font-size:13px}
.dot{width:8px;height:8px;border-radius:50%;display:inline-block;margin-right:6px}
.dot-idle{background:#475569}
.dot-working{background:#22c55e}
.card-last{font-size:11px;color:#94a3b8;margin-top:8px}
.card-last .result{display:inline-block;margin-top:2px;padding:1px 6px;border-radius:999px;font-size:10px}
.result-done{background:#166534}
.result-failed{background:#7f1d1d}
.result-changes_requested{background:#854d0e}
.result-running{background:#1e3a5f}
.result-skipped{background:#334155}
.card-foot{font-size:10px;color:#64748b;margin-top:8px}
.wrap{display:grid;grid-template-columns:420px 1fr;gap:0;height:calc(100vh - 230px)}
.left{border-right:1px solid #334155;overflow:auto}
.right{overflow:auto;padding:12px}
.bug-row{padding:10px 14px;border-bottom:1px solid #1f2937;cursor:pointer;font-size:12px}
.bug-row:hover{background:#111827}
.bug-row.selected{background:#1e293b;border-left:3px solid #60a5fa}
.bug-title{font-weight:600}
.bug-meta{color:#94a3b8;font-size:11px;margin-top:4px;display:flex;gap:8px}
.status-pill{display:inline-block;padding:1px 7px;border-radius:999px;font-size:10px;background:#1f2937}
.status-done{background:#166534}
.status-blocked{background:#854d0e}
.status-failed{background:#7f1d1d}
.status-in_progress{background:#1e3a5f}
.status-picked_up{background:#334155}
.stage-pill{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;margin:2px;background:#1f2937;cursor:pointer}
.stage-pill.selected{border:1px solid #60a5fa}
pre{white-space:pre-wrap;background:#0b1220;border:1px solid #334155;border-radius:8px;padding:10px;font-size:11px;max-height:50vh;overflow:auto}
.muted{color:#94a3b8}
h4{margin-bottom:4px}
a{color:#93c5fd}
.policy-note{padding:0 18px 10px 18px;font-size:11px;color:#94a3b8}
/* Product layout: compact overview cards, queue on the left, focused
   selected-bug workspace on the right. Long artifacts stay in tabs. */
body{background:#f5f7fb;color:#172033}
.top{background:#fff;border-bottom:1px solid #d9e0ea;color:#172033}
button{border-radius:7px}
button.secondary{background:#e8edf5;color:#24324a}
input{background:#fff;color:#172033;border:1px solid #cbd5e1}
.policy-note{background:#fff;color:#64748b;border-bottom:1px solid #e4e9f1}
.cards{background:#fff;border-bottom:1px solid #e4e9f1;grid-template-columns:repeat(5,minmax(150px,1fr));padding:14px 18px}
.card{background:#fff;border:1px solid #dbe3ee;box-shadow:0 2px 8px #1720330b}
.card:hover{border-color:#4f86d9}
.card-last,.muted{color:#64748b}
.wrap{grid-template-columns:350px 1fr;height:calc(100vh - 245px);background:#fff}
.left{border-right:1px solid #e4e9f1}
.right{background:#fff;padding:22px 26px}
.bug-row{border-bottom:1px solid #e8edf3}
.bug-row:hover{background:#f5f8fc}
.bug-row.selected{background:#edf4ff;border-left:3px solid #3978d4}
.status-pill{background:#eef2f7;color:#475569}
.status-done{background:#dcfce7;color:#166534}
.status-blocked,.status-failed{background:#fee2e2;color:#991b1b}
.status-in_progress{background:#dbeafe;color:#1d4ed8}
.status-picked_up{background:#f1f5f9;color:#475569}
.stage-pill{background:#eef2f7;color:#475569}
.stage-pill.selected{border-color:#3978d4;background:#edf4ff;color:#1d4ed8}
pre{background:#f8fafc;border:1px solid #dbe3ee;color:#26344b;max-height:none}
.detail-header{display:flex;justify-content:space-between;gap:12px;align-items:flex-start;border-bottom:1px solid #e4e9f1;padding-bottom:15px}
.detail-header h3{margin:0 0 6px}
.detail-summary{color:#64748b;font-size:12px;line-height:1.55;max-width:760px}
.tabs{display:flex;gap:4px;border-bottom:1px solid #e4e9f1;margin:16px 0}
.tab{border:0;background:transparent;color:#64748b;border-bottom:2px solid transparent;border-radius:0;padding:9px 12px}
.tab.active{color:#1d4ed8;border-bottom-color:#3978d4;font-weight:600}
.tab-panel{display:none}.tab-panel.active{display:block}
.stage-list{display:grid;grid-template-columns:repeat(5,minmax(100px,1fr));gap:7px;margin:14px 0}
.stage-box{border:1px solid #dbe3ee;border-radius:8px;padding:8px;background:#fbfcfe;font-size:11px}
.stage-box strong{display:block;font-size:12px;margin-bottom:5px}
@media(max-width:1000px){.cards{grid-template-columns:repeat(2,1fr)}.wrap{grid-template-columns:1fr}.right{min-height:500px}.stage-list{grid-template-columns:repeat(2,1fr)}}
</style>
</head>
<body>
<div class="top">
  <strong>ShellServices Bug-fix Factory</strong>
  <button onclick="pollNow()">Poll Azure DevOps now</button>
  <input id="interval" type="number" min="15" value="60" style="width:70px" title="Poll interval seconds"/>
  <button id="runnerBtn" class="secondary" onclick="toggleRunner()">Start automation (dry-run)</button>
  <label style="font-size:11px;display:flex;align-items:center;gap:4px"><input type="checkbox" id="authorize"/> authorize (real push/PR)</label>
  <span id="runnerStatus" class="muted"></span>
  <span id="msg" class="muted"></span>
</div>
<div class="policy-note">
  Bug workflow: Planner → Coder → Reviewer → Tester → Draft PR. Planner and Reviewer are read-only;
  Coder uses an isolated branch; Tester runs the configured ShellServiceCore solution build.
</div>
<div class="cards" id="cards"></div>
<div class="wrap">
  <div class="left" id="bugs"></div>
  <div class="right" id="detail"><h3>Select a bug</h3></div>
</div>
<script>
let selectedBugId = null;
let selectedStageRunId = null;
let activeTab = 'summary';
let pollTimer = null;
const msg = (t)=>document.getElementById('msg').textContent=t;
async function j(url, opt){ const r = await fetch(url,opt); const d = await r.json(); if(!r.ok) throw new Error(d.detail||d.error||r.statusText); return d; }
function escapeHtml(s){ return (s||'').replace(/[&<>"]/g, c=>({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;' }[c])); }
function fmtCredits(sr){ return (sr.credits||0).toFixed(1); }

async function loadSummary(){
  const s = await j('/api/summary');
  const cards = document.getElementById('cards');
  cards.innerHTML = s.cards.map(c => `
    <div class="card" onclick="showAgent('${c.stage}')">
      <div class="card-head"><span><span class="dot ${c.working?'dot-working':'dot-idle'}"></span>${c.label}</span><span class="muted">${c.working?'Working':'Idle'}</span></div>
      <div class="card-last">
        ${c.recent[0] ? `Last: ${c.recent[0].bug_ado_id?('AB#'+c.recent[0].bug_ado_id):''} round ${c.recent[0].round}<br/><span class="result result-${c.recent[0].status}">${c.recent[0].status}</span> ${c.recent[0].verdict||''}` : 'Nothing yet'}
      </div>
      <div class="card-foot">${c.recent_count} recent run(s)</div>
    </div>`).join('');

  const rs = s.runner;
  document.getElementById('runnerStatus').textContent = rs.running
    ? `Automation: ON (poll #${rs.poll_count}, ${rs.in_flight_bug_ids.length} in flight, every ${rs.poll_interval_seconds}s)`
    : 'Automation: OFF';
  document.getElementById('runnerBtn').textContent = rs.running ? 'Stop automation' : 'Start automation';
  window.__runnerRunning = rs.running;
}

async function loadBugs(){
  const bugs = await j('/api/bugs');
  const el = document.getElementById('bugs');
  el.innerHTML = bugs.map(b => `
    <div class="bug-row ${b.id===selectedBugId?'selected':''}" onclick="pickBug('${b.id}')">
      <div class="bug-title">AB#${b.ado_id}: ${escapeHtml(b.title)}</div>
      <div class="bug-meta"><span class="status-pill status-${b.status}">${b.status}</span><span>${b.tags}</span><span>${b.updated_at}</span></div>
    </div>`).join('') || '<div style="padding:16px" class="muted">No bugs picked up yet. Click "Poll Azure DevOps now".</div>';
}

async function showAgent(stage){
  const s = await j('/api/summary');
  const card = s.cards.find(c=>c.stage===stage);
  const el = document.getElementById('detail');
  el.innerHTML = `<h3>${card.label} — recent work</h3>
    <table style="width:100%;font-size:11px;border-collapse:collapse">
      <thead><tr><th style="text-align:left">Bug</th><th>Round</th><th>Status</th><th>Verdict</th><th>Credits</th><th>When</th></tr></thead>
      <tbody>${card.recent.map(r=>`<tr style="cursor:pointer;border-bottom:1px solid #1f2937" onclick="openStageRun('${r.id}')">
        <td>AB#${r.bug_ado_id}</td><td style="text-align:center">${r.round}</td>
        <td><span class="result result-${r.status}">${r.status}</span></td><td>${r.verdict||''}</td>
        <td style="text-align:right">${fmtCredits(r)}</td><td class="muted">${r.started_at}</td></tr>`).join('')}</tbody>
    </table>`;
}

async function pickBug(bugId){
  selectedBugId = bugId;
  await loadBugs();
  const d = await j('/api/bugs/'+bugId);
  renderBugDetail(d);
}

function renderBugDetail(d){
  const b = d.bug;
  const el = document.getElementById('detail');
  window.__selectedBugData = d;
  const stageBoxes = ['planner','coder','reviewer','tester','draft_pr'].map(stage => {
    const runs = d.stage_runs.filter(sr=>sr.stage===stage);
    const latest = runs[runs.length-1];
    return `<div class="stage-box" ${latest?`onclick="selectStageRun('${latest.id}')"`:''}><strong>${stage.replace('_',' ')}</strong><span class="status-pill status-${latest?latest.status:'picked_up'}">${latest?latest.status:'queued'}</span>${latest?`<div class="muted">round ${latest.round}</div>`:''}</div>`;
  }).join('');
  el.innerHTML = `
    <div class="detail-header"><div><h3>AB#${b.ado_id}: ${escapeHtml(b.title)}</h3><div class="detail-summary">${escapeHtml(b.description).slice(0,500)}</div></div><div><span class="status-pill status-${b.status}">${b.status}</span><div class="muted" style="margin-top:7px">${b.branch||'no branch'}</div></div></div>
    <div class="stage-list">${stageBoxes}</div>
    <div style="margin:10px 0">
      <button onclick="runBugNow(true)">Run / resume pipeline</button>
      <button class="secondary" onclick="pollNow()">Refresh ADO</button>
    </div>
    <div class="tabs"><button class="tab ${activeTab==='summary'?'active':''}" onclick="showTab('summary')">Summary</button><button class="tab ${activeTab==='plan'?'active':''}" onclick="showTab('plan')">Plan</button><button class="tab ${activeTab==='activity'?'active':''}" onclick="showTab('activity')">Activity</button><button class="tab ${activeTab==='review'?'active':''}" onclick="showTab('review')">Review</button><button class="tab ${activeTab==='feedback'?'active':''}" onclick="showTab('feedback')">PR Feedback</button><button class="tab ${activeTab==='tests'?'active':''}" onclick="showTab('tests')">Tests / PR</button></div>
    <div id="tab-summary" class="tab-panel ${activeTab==='summary'?'active':''}"></div><div id="tab-plan" class="tab-panel ${activeTab==='plan'?'active':''}"></div><div id="tab-activity" class="tab-panel ${activeTab==='activity'?'active':''}"></div><div id="tab-review" class="tab-panel ${activeTab==='review'?'active':''}"></div><div id="tab-feedback" class="tab-panel ${activeTab==='feedback'?'active':''}"></div><div id="tab-tests" class="tab-panel ${activeTab==='tests'?'active':''}"></div>`;
  const rows = d.stage_runs.map(sr=>`<div style="padding:7px 0;border-bottom:1px solid #e4e9f1"><strong>${sr.stage}</strong> · round ${sr.round} · <span class="status-pill status-${sr.status}">${sr.status}</span> ${sr.verdict?`· ${sr.verdict}`:''}<div class="muted">${escapeHtml(sr.summary||'')}</div></div>`).join('');
  document.getElementById('tab-summary').innerHTML = `<h4>Pipeline summary</h4><div class="muted">AB#${b.ado_id} · ${b.status} · ${b.branch||'No branch yet'}</div><div style="margin-top:12px">${rows||'<p class="muted">No stages have run yet.</p>'}</div>`;
  if (d.stage_runs.length) {
    selectStageRun(selectedStageRunId || d.stage_runs[d.stage_runs.length-1].id);
  }
}

function showTab(name){
  activeTab=name;
  document.querySelectorAll('.tab-panel').forEach(p=>p.classList.remove('active'));
  document.querySelectorAll('.tab').forEach(p=>p.classList.remove('active'));
  const panel=document.getElementById('tab-'+name); if(panel) panel.classList.add('active');
  if(event && event.target) event.target.classList.add('active');
}

async function openStageRun(stageRunId){
  const sr = await j('/api/stage_runs/'+stageRunId);
  const bugs = await j('/api/bugs');
  const bug = bugs.find(b=>b.id===sr.bug_id);
  if (bug) await pickBug(bug.id);
  selectStageRun(stageRunId);
}

async function selectStageRun(stageRunId){
  selectedStageRunId = stageRunId;
  const sr = await j('/api/stage_runs/'+stageRunId);
  const activity = await j(`/api/stage_runs/${stageRunId}/activity`);
  const allRuns=(window.__selectedBugData&&window.__selectedBugData.stage_runs)||[sr];
  const latest=(stage)=>allRuns.filter(r=>r.stage===stage).slice(-1)[0];
  const planRun=latest('planner'), reviewRun=latest('reviewer'), testRun=latest('tester'), prRun=latest('draft_pr');
  const plan=planRun?(planRun.artifacts.filter(a=>a.kind==='plan').map(a=>`<pre>${escapeHtml(a.text)}</pre>`).join('')||'<p class="muted">Plan artifact is empty.</p>'):'<p class="muted">Planner has not completed.</p>';
  const defaultReviewProcess='1. Compared the actual diff with the Planner plan.\\n2. Checked requested requirements and acceptance criteria.\\n3. Looked for unrelated edits or generated artifacts.\\n4. Checked surrounding context and regression risks.\\n5. Reported findings by severity and issued an approved/changes_requested verdict.\\n\\nRaw Copilot events are available in Activity.';
  const reviewProcess=reviewRun?(reviewRun.artifacts.filter(a=>a.kind==='review_process').map(a=>a.text).join('\\n')||defaultReviewProcess):'';
  const review=reviewRun?(
    `<h4>Review process</h4><pre>${escapeHtml(reviewProcess)}</pre>`+
    reviewRun.artifacts.filter(a=>a.kind==='review').map(a=>`<h4>Reviewer result</h4><pre>${escapeHtml(a.text)}</pre>`).join('')+
    `<div class="muted">The Activity tab contains the raw Copilot CLI event stream for this review run.</div>`
  ||'<p class="muted">Review artifact is empty.</p>'):'<p class="muted">Reviewer has not completed.</p>';
  const testArtifacts=(testRun?testRun.artifacts:[]).concat(prRun?prRun.artifacts:[]);
  const tests=testArtifacts.filter(a=>a.kind==='test_output'||a.kind==='pr'||a.kind==='note').map(a=>`<div class="muted">${a.kind}</div><pre>${escapeHtml(a.text)}</pre>`).join('')||'<p class="muted">No test or PR artifact yet.</p>';
  document.getElementById('tab-plan').innerHTML=plan;
  document.getElementById('tab-review').innerHTML=review;
  const feedbackRuns=allRuns.filter(r=>r.stage==='pr_feedback');
  const feedbackRows=(window.__selectedBugData.feedback||[]).map(f=>`<section style="border:1px solid #dbe3ee;border-radius:8px;padding:12px;margin:10px 0"><div><strong>Comment ${f.comment_id}</strong> · ${escapeHtml(f.author||'unknown')} · <span class="status-pill">${escapeHtml(f.classification)}</span></div><h4>Extracted comment</h4><pre>${escapeHtml(f.content)}</pre><h4>Agent response / fix explanation</h4><pre>${escapeHtml(f.response||'Not processed yet')}</pre><div class="muted">Processed: ${f.processed_at||'pending'} · PR #${f.pr_id} · thread ${f.thread_id}</div></section>`).join('')||'<p class="muted">No PR comments have been recorded for this bug.</p>';
  document.getElementById('tab-feedback').innerHTML=`<h4>PR feedback audit</h4><p class="muted">Shows the exact comment extracted, classification, analysis/response, and processing state. Select the corresponding PR Feedback stage in Activity for raw Copilot events and files changed.</p>${feedbackRows}<h4>Feedback stage runs</h4>${feedbackRuns.map(r=>`<div style="padding:6px 0;border-bottom:1px solid #e4e9f1">${r.status} · round ${r.round} · ${escapeHtml(r.summary||'')} · files: ${JSON.parse(r.files_modified_json||'[]').join(', ')||'none'}</div>`).join('')||'<p class="muted">No feedback stage run yet.</p>'}`;
  document.getElementById('tab-tests').innerHTML=`<div class="muted">Tester: ${testRun?testRun.status:'queued'} · Draft PR: ${prRun?prRun.status:'queued'}</div>${tests}`;
  const activityText=activity.map(e=>{
    const d=e.data||{}; const name=d.name||d.toolName||''; const content=d.content||d.message||'';
    return `[${e.seq}] ${e.event_type}${name?' · '+name:''}${content?'\\n'+String(content).slice(0,600):''}`;
  }).join('\\n')||'No activity yet';
  document.getElementById('tab-activity').innerHTML=`<div class="muted">Selected stage: ${sr.stage} · round ${sr.round} · credits: ${fmtCredits(sr)} · files: ${JSON.parse(sr.files_modified_json||'[]').join(', ')||'none'}</div><pre>${escapeHtml(activityText)}</pre>${sr.error?`<pre>${escapeHtml(sr.error)}</pre>`:''}`;
}

async function runBugNow(authorize){
  if(!selectedBugId){ msg('Select a bug first'); return; }
  await j(`/api/bugs/${selectedBugId}/run`, {method:'POST', headers:{'content-type':'application/json'}, body: JSON.stringify({authorize})});
  msg(authorize ? 'Pipeline started (authorized: real push/PR allowed).' : 'Pipeline started (dry-run: no push/PR).');
}

async function pollNow(){ msg('Polling Azure DevOps...'); const r = await j('/api/bugs/poll', {method:'POST'}); msg(`Found ${r.count} new bug(s).`); await reload(); }

async function toggleRunner(){
  if (window.__runnerRunning) {
    await j('/api/runner/stop', {method:'POST'});
    msg('Automation stopped.');
  } else {
    const interval = parseInt(document.getElementById('interval').value || '60', 10);
    const authorize = document.getElementById('authorize').checked;
    await j('/api/runner/start', {method:'POST', headers:{'content-type':'application/json'}, body: JSON.stringify({authorize, poll_interval_seconds: interval})});
    msg(authorize ? 'Automation started WITH authorize: real pushes/PRs will happen.' : 'Automation started in dry-run: no push/PR.');
  }
  await loadSummary();
}

async function reload(){ await loadSummary(); await loadBugs(); if (selectedBugId) await pickBug(selectedBugId); }
reload().catch(e=>msg(e.message));
pollTimer = setInterval(()=>{ loadSummary(); if(selectedBugId) pickBug(selectedBugId); }, 5000);
</script>
</body>
</html>"""
