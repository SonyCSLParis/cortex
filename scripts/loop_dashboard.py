#!/usr/bin/env python3
"""Live, read-only dashboard for a teacher/student auto-research loop.

Reads only on-disk Cortex state (no agent calls, no writes):
  agents/{teacher,student}/  status, heartbeat, working (live model output),
                                log.md, info, loop_state.json, research_notes.md,
                                inbox+archive message envelopes, evals/
  <project>/runs/<prefix>*       config, metrics.jsonl, metadata.json, frozen_eval.json
  nvidia-smi, ps, screen -ls     GPU use and which run owns which GPU

  python3 scripts/loop_dashboard.py --project projects/<project> [--port 8787] [--host 127.0.0.1]
  then open http://localhost:8787 (from a laptop: ssh -L 8787:localhost:8787 <host>)
"""
import argparse
import glob
import json
import os
import re
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CORTEX = Path(__file__).resolve().parents[1]
MISSION = CORTEX / "agents" / "teacher" / "mission"  # active mission folder (symlink)
AGENTS = ("teacher", "student")


def read(path, limit=None):
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return ""
    return text[-limit:] if limit and len(text) > limit else text


def sh(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def info_field(text, key):
    m = re.search(rf"^{key}:\s*(.*)$", text, re.M)
    return m.group(1).strip() if m else ""


def claude_live(name):
    """Live view of a running `claude --print` worker: its stdout stays empty
    until the end, so render the session transcript the CLI writes meanwhile
    (usage stage dir /tmp/tmp.*/<session-id>.jsonl)."""
    for pid in sh(["pgrep", "-f", "claude --print"]).split():
        try:
            args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        args = [a.decode(errors="replace") for a in args]
        if not any(f"agents/{name}/" in a or f"**{name}**" in a for a in args) or "--session-id" not in args:
            continue
        sid = args[args.index("--session-id") + 1]
        files = glob.glob(f"/tmp/tmp.*/{sid}.jsonl") + glob.glob(str(Path.home() / ".claude/projects/*" / f"{sid}.jsonl"))
        if not files:
            return f"(session {sid} started; no transcript yet)"
        out = []
        for line in read(files[0]).splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            msg = e.get("message") or {}
            content = msg.get("content")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            for c in content or []:
                kind = c.get("type")
                if kind == "text" and msg.get("role") == "assistant":
                    out.append("» " + c["text"].strip())
                elif kind == "tool_use":
                    inp = c.get("input", {})
                    arg = inp.get("command") or inp.get("file_path") or inp.get("query") or inp.get("url") or json.dumps(inp)[:300]
                    out.append(f"→ {c.get('name')}: {str(arg)[:600]}")
                elif kind == "tool_result":
                    r = c.get("content")
                    if isinstance(r, list):
                        r = " ".join(x.get("text", "") for x in r if isinstance(x, dict))
                    r = re.sub(r"<system-reminder>.*?(</system-reminder>|$)", "", str(r), flags=re.S).strip()
                    line_out = "   ↳ " + r.replace("\n", "\n     ")[:700]
                    if not out or out[-1] != line_out:
                        out.append(line_out)
        return "\n".join(out)[-15000:] or "(transcript empty so far)"
    return ""


def agent_state(name, screens):
    d = CORTEX / "agents" / name
    info = read(d / "info")
    hb = read(d / "heartbeat").strip()
    hb_age = int(time.time() - int(hb)) if hb.isdigit() else None
    working = d / "working"
    working_text = read(working, 12000)
    status = read(d / "status").strip() or "unknown"
    if status != "idle" and not working_text.strip() and info_field(info, "PROVIDER") == "claude":
        working_text = claude_live(name)
    interval = info_field(info, "WORKER_CHECK_INTERVAL")
    last_review = read(d / "worker_review_last_ts").strip()
    next_wake = None
    if interval.isdigit() and int(interval) > 0 and last_review.isdigit():
        next_wake = int(last_review) + int(interval)
    requested = read(d / "worker_next_wake_at").strip()
    wake_reason = read(d / "worker_next_wake_reason").strip() if requested.isdigit() and int(requested) > 0 else ""
    if requested.isdigit() and int(requested) > 0:
        next_wake = int(requested)
    alive = f"worker_{name}" in screens or bool(
        sh(["pgrep", "-f", f"scripts/start_agent.sh --role worker --name {name}( |$)"]).strip())
    return {
        "name": name, "status": status, "alive": alive, "heartbeat_age": hb_age,
        "provider": info_field(info, "PROVIDER"),
        "model": info_field(info, "CLAUDE_MODEL") if info_field(info, "PROVIDER") == "claude" else info_field(info, "CODEX_MODEL"),
        "effort": info_field(info, "CLAUDE_EFFORT") if info_field(info, "PROVIDER") == "claude" else info_field(info, "CODEX_REASONING_EFFORT"),
        "interval": int(interval) if interval.isdigit() else 0,
        "next_wake": next_wake, "wake_reason": wake_reason,
        "working": working_text if status not in ("idle",) else "",
        "working_mtime": working.stat().st_mtime if working.exists() else None,
        "unread": len(glob.glob(str(d / "inbox" / "*.msg"))),
        "log": read(d / "log.md", 30000),
    }


def parse_msg(path):
    text = read(path)
    head, _, body = text.partition("\n---\n")
    fields = dict(re.findall(r"^([A-Z_]+):\s*(.*)$", head, re.M))
    t = fields.get("TIME", "")
    return {"id": fields.get("MSG_ID", Path(path).stem), "from": fields.get("FROM", "?"),
            "to": fields.get("TO", "?"), "type": fields.get("TYPE", "?"),
            "time": int(t) if t.isdigit() else int(Path(path).stat().st_mtime),
            "read": "/archive/" in str(path), "body": body.strip()[:20000]}


def messages(since):
    out, seen = [], set()
    for name in AGENTS + ("conductor",):
        for sub in ("inbox", "archive"):
            for p in glob.glob(str(CORTEX / "agents" / name / sub / "*.msg")):
                if os.path.getmtime(p) < since - 60:
                    continue
                m = parse_msg(p)
                if m["time"] < since or m["id"] in seen:
                    continue
                if name == "conductor" and m["from"] not in AGENTS:
                    continue
                if {m["from"], m["to"]} & set(AGENTS):
                    seen.add(m["id"])
                    out.append(m)
    return sorted(out, key=lambda m: m["time"])


def gpus():
    rows = []
    for line in sh(["nvidia-smi", "--query-gpu=index,uuid,memory.used,memory.total,utilization.gpu",
                    "--format=csv,noheader,nounits"]).strip().splitlines():
        idx, uuid, used, total, util = [x.strip() for x in line.split(",")]
        rows.append({"index": int(idx), "uuid": uuid, "mem_used": int(used), "mem_total": int(total),
                     "util": int(util), "procs": []})
    by_uuid = {g["uuid"]: g for g in rows}
    for line in sh(["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,used_memory",
                    "--format=csv,noheader,nounits"]).strip().splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 3 or parts[0] not in by_uuid:
            continue
        cmd = sh(["ps", "-o", "user=,args=", "-p", parts[1]]).strip()
        run = re.search(r"--run-dir\s+\S*?runs/([^\s/]+)", cmd)
        by_uuid[parts[0]]["procs"].append({"pid": parts[1], "mem": parts[2], "user": cmd.split(" ")[0] if cmd else "?",
                                           "run": run.group(1) if run else None, "cmd": cmd[:200]})
    for g in rows:
        g.pop("uuid")
    return rows


def run_state(run_dir, screens, evals_dir, metric):
    metrics = run_dir / "metrics.jsonl"
    curve, last_train, sps = [], None, None
    for line in read(metrics).splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") == "validation" and metric in r:
            curve.append([r["global_step"], r[metric]])
        elif r.get("kind") == "train":
            last_train = r.get("global_step")
            sps = r.get("train/steps_per_second", sps)
    config = {}
    try:
        config = json.loads(read(run_dir / "config.json") or "{}")
    except ValueError:
        pass
    meta = {}
    try:
        meta = json.loads(read(run_dir / "metadata.json") or "{}")
    except ValueError:
        pass
    frozen = None
    for p in (evals_dir / f"{run_dir.name}.json", run_dir / "frozen_eval.json"):
        try:
            frozen = json.loads(p.read_text())
            break
        except (OSError, ValueError):
            continue
    mtime = metrics.stat().st_mtime if metrics.exists() else run_dir.stat().st_mtime
    cfg = run_dir / "config.json"
    started = cfg.stat().st_mtime if cfg.exists() else run_dir.stat().st_mtime
    log_tail = read(str(run_dir) + ".log", 3000)
    running = f"ar_{run_dir.name}" in screens or (time.time() - mtime < 180)
    failed = (not running) and bool(re.search(r"Traceback|Error", log_tail)) and "done" not in log_tail[-200:]
    return {"name": run_dir.name, "running": running, "failed": failed, "mtime": mtime, "started": started,
            "step": last_train, "max_steps": config.get("training", {}).get("max_steps"),
            "steps_per_second": sps, "curve": curve, "best": min((v for _, v in curve), default=None),
            "last": curve[-1][1] if curve else None, "frozen": frozen,
            "wandb": meta.get("wandb_run_url"), "log_tail": log_tail[-1500:], "config": config}


def state(args):
    # "Dead ???" entries are stale sockets of exited sessions, not live runs.
    screens = "\n".join(l for l in sh(["screen", "-ls"]).splitlines() if "Dead" not in l)
    project = CORTEX / args.project
    evals_dir = CORTEX / "agents" / "teacher" / "evals"
    runs = []
    prefixes = [p for p in args.prefix.split(",") if p]
    for d in sorted((project / "runs").glob("*")):
        if d.is_dir() and (d.name.startswith(tuple(prefixes)) or d.name in args.reference):
            r = run_state(d, screens, evals_dir, args.metric)
            r["phase"] = next((p for p in prefixes if d.name.startswith(p)), None)
            cfg = r.pop("config")
            if r["phase"] and args.phase_config:
                # Split a prefix phase further by config values (e.g. a changed data setup).
                for key in args.phase_config:
                    v = cfg
                    for part in key.split("."):
                        v = v.get(part) if isinstance(v, dict) else None
                    r["phase"] += f"[{key.rsplit('.', 1)[-1]}={v}]"
            runs.append(r)
    runs.sort(key=lambda r: r["mtime"])
    loop_state = read(MISSION / "loop_state.json")
    try:
        loop_state = json.loads(loop_state)
    except ValueError:
        pass
    return {"now": time.time(), "since": args.since, "metric": args.metric, "frozen_metric": args.frozen_metric, "project": args.project,
            "agents": [agent_state(n, screens) for n in AGENTS],
            "loop_state": loop_state,
            "notes": read(MISSION / "research_notes.md", 60000),
            "mission_active": bool(read(MISSION / "mission.md").strip()),
            "messages": messages(args.since), "gpus": gpus(), "runs": runs}


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Auto-research loop</title>
<style>
:root{--bg:#f6f6f3;--panel:#fff;--ink:#1d1d1b;--muted:#6b6b66;--line:#e2e1dc;--sup:#3b5bdb;--stu:#c2410c;
--ok:#2f9e44;--warn:#e8a317;--bad:#c92a2a;--code:#f1f0ec}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--panel:#1e1e1c;--ink:#ecebe6;--muted:#9a9993;--line:#33332f;
--sup:#7c94ff;--stu:#ff8a4c;--code:#262623}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,sans-serif}
header{padding:14px 20px;border-bottom:1px solid var(--line);display:flex;gap:16px;align-items:baseline;flex-wrap:wrap}
h1{font-size:18px;margin:0}h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:0 0 10px}
.muted{color:var(--muted)}main{padding:16px 20px;display:grid;gap:16px;grid-template-columns:repeat(12,1fr)}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px;min-width:0}
.s12{grid-column:span 12}.s6{grid-column:span 6}.s4{grid-column:span 4}.s8{grid-column:span 8}
@media(max-width:900px){.s6,.s4,.s8{grid-column:span 12}}
.cards{display:flex;gap:12px;flex-wrap:wrap}.card{flex:1 1 240px;border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}
.pill{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;border:1px solid var(--line)}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:5px 6px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:500}td.num{font-variant-numeric:tabular-nums;text-align:right}
pre{background:var(--code);padding:10px;border-radius:6px;overflow:auto;max-height:420px;white-space:pre-wrap;word-break:break-word;font-size:12px;margin:0}
.chat{display:flex;flex-direction:column;gap:10px;max-height:720px;overflow:auto}
.msg{border-left:4px solid var(--line);padding:6px 10px;border-radius:4px;background:var(--code)}
.msg.teacher{border-color:var(--sup)}.msg.student{border-color:var(--stu)}
.msg summary{cursor:pointer}.who-teacher{color:var(--sup);font-weight:600}.who-student{color:var(--stu);font-weight:600}
.tabs button{background:none;border:1px solid var(--line);color:var(--ink);border-radius:6px;padding:3px 10px;margin:0 6px 8px 0;cursor:pointer}
.tabs button.on{background:var(--ink);color:var(--bg)}svg text{fill:var(--muted);font-size:11px}
a{color:var(--sup)}
.scroll{max-height:440px;overflow:auto}.scroll th{position:sticky;top:0;background:var(--panel);z-index:1}
.ctl{display:flex;gap:14px;flex-wrap:wrap;align-items:center;margin-bottom:8px;font-size:13px}
.ctl select,.ctl button{background:var(--panel);color:var(--ink);border:1px solid var(--line);border-radius:6px;padding:2px 6px}
.ctl button{cursor:pointer}tr.plotted .run-name{font-weight:600}
</style></head><body>
<header><h1>Auto-research loop</h1><span class="muted" id="proj"></span><span class="muted" id="upd"></span></header>
<main>
<section class="panel s12"><h2>Agents</h2><div class="cards" id="agents"></div></section>
<section class="panel s4"><h2>GPUs (this host)</h2><div id="gpus"></div></section>
<section class="panel s8"><h2>Experiments</h2><div class="ctl">
<label>order <select id="order"><option value="started">newest started</option><option value="mtime">last updated</option>
<option value="best">best val</option><option value="last">last val</option><option value="frozen">frozen selection</option><option value="name">name</option></select></label>
<label>auto-plot <select id="limit"><option>5</option><option>10</option><option>15</option><option>20</option><option value="0">all</option></select> runs</label>
<label><input type="checkbox" id="runonly"> running only</label>
<button type="button" id="resetplot" title="Clear checkbox choices and use the auto-plot settings">Reset selection</button>
<span class="muted" id="plotinfo"></span></div>
<div class="scroll" id="runs"></div></section>
<section class="panel s12"><h2 id="charttitle">Validation curve</h2><div id="chart"></div></section>
<section class="panel s12"><h2>Optimization progress: best score so far over experiments</h2><div class="ctl">
<label>score <select id="pscore"><option value="frozen">frozen selection (official)</option><option value="best">best val (train.py log)</option></select></label>
<span class="muted">x = experiment number in launch order · dots = each experiment · step line = best so far, one line per phase (phases use different test sets, so they are not comparable)</span></div>
<div id="progress"></div></section>
<section class="panel s6"><h2>Teacher ↔ student messages</h2><div class="chat" id="chat"></div></section>
<section class="panel s6"><h2>Logs &amp; notes</h2><div class="tabs" id="tabs"></div><pre id="logview"></pre></section>
<section class="panel s12"><h2>Loop state (agents/teacher/mission/loop_state.json)</h2><pre id="loopstate"></pre></section>
</main>
<script>
const $=id=>document.getElementById(id);let S=null,tab=localStorageGet('tab')||'research notes';
function localStorageGet(k){try{return localStorage.getItem(k)}catch(e){return null}}
function localStorageSet(k,v){try{localStorage.setItem(k,v)}catch(e){}}
let plotChoices=new Map(),plotStorageKey=null;
function loadPlotChoices(){
  const key='validation_plot_'+JSON.stringify([S.project,S.metric]);
  if(key===plotStorageKey)return;
  plotStorageKey=key;plotChoices=new Map();
  try{const saved=JSON.parse(localStorageGet(key)||'[]');
    if(Array.isArray(saved))for(const entry of saved){
      if(Array.isArray(entry)&&typeof entry[0]==='string'&&typeof entry[1]==='boolean')plotChoices.set(entry[0],entry[1]);
    }}catch(e){}
}
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const ago=t=>{if(t==null)return'–';let s=Math.round(t);if(s<60)return s+'s';if(s<3600)return Math.round(s/60)+'m';return (s/3600).toFixed(1)+'h'};
const clock=e=>new Date(e*1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'});
const fmt=v=>v==null?'–':(+v).toFixed(4);
const frz=r=>r.frozen&&r.frozen.selection?r.frozen.selection[S.frozen_metric]??null:null;
const KEYS={started:r=>-r.started,mtime:r=>-r.mtime,best:r=>r.best,last:r=>r.last,
  frozen:frz,name:r=>r.name};
function ordered(){const k=KEYS[$('order').value]||KEYS.started;
  let rs=S.runs.filter(r=>!$('runonly').checked||r.running);
  return rs.slice().sort((a,b)=>{const x=k(a),y=k(b);if(x==null&&y==null)return 0;if(x==null)return 1;if(y==null)return -1;
    return typeof x==='string'?x.localeCompare(y):x-y})}
function plotted(){const lim=+$('limit').value,rs=ordered().filter(r=>r.curve.length);
  const automatic=new Set((lim?rs.slice(0,lim):rs).map(r=>r.name));
  return rs.filter(r=>plotChoices.has(r.name)?plotChoices.get(r.name):automatic.has(r.name))}
$('runs').addEventListener('change',e=>{
  const box=e.target.closest('input[data-plot-run]');if(!box||!S)return;
  plotChoices.set(box.dataset.plotRun,box.checked);
  localStorageSet(plotStorageKey,JSON.stringify([...plotChoices]));render();
});
$('resetplot').onclick=()=>{plotChoices.clear();
  if(plotStorageKey)localStorageSet(plotStorageKey,'[]');S&&render()};
for(const id of ['order','limit','runonly','pscore']){const el=$(id),v=localStorageGet('ctl_'+id);
  if(v!=null){if(el.type==='checkbox')el.checked=v==='1';else el.value=v}
  el.onchange=()=>{localStorageSet('ctl_'+id,el.type==='checkbox'?(el.checked?'1':'0'):el.value);S&&render()}}
function agentCard(a){
  const busy=a.status!=='idle'&&a.status!=='unknown';
  let col=!a.alive?'var(--bad)':busy?'var(--warn)':'var(--ok)';
  let what=!a.alive?'not running':busy?'working ('+esc(a.status)+')':'sleeping';
  let wake=a.next_wake?`next periodic wake ${clock(a.next_wake)} (in ${ago(a.next_wake-S.now)})${a.wake_reason?' — self-scheduled: '+esc(a.wake_reason):''}`:'wakes only on a message';
  return `<div class="card"><div><span class="dot" style="background:${col}"></span><b>${a.name}</b>
  <span class="pill">${esc(a.provider)} · ${esc(a.model)} · ${esc(a.effort)}</span></div>
  <div>${what}</div><div class="muted">${wake}</div>
  <div class="muted">heartbeat ${ago(a.heartbeat_age)} ago · unread inbox ${a.unread}</div>
  ${busy&&a.working?`<details><summary>live output</summary><pre>${esc(a.working.slice(-4000))}</pre></details>`:''}</div>`}
function render(){
  loadPlotChoices();
  $('proj').textContent=S.project+(S.mission_active?' · mission active':' · mission EMPTY (idle)');
  $('upd').textContent='updated '+clock(S.now);
  $('agents').innerHTML=S.agents.map(agentCard).join('');
  $('gpus').innerHTML='<table><tr><th>GPU</th><th>mem</th><th>util</th><th>owner</th></tr>'+S.gpus.map(g=>
    `<tr><td>${g.index}</td><td class="num">${(g.mem_used/1024).toFixed(1)} / ${(g.mem_total/1024).toFixed(0)}G</td><td class="num">${g.util}%</td>
    <td>${g.procs.length?g.procs.map(p=>esc(p.run||p.user+' pid '+p.pid)).join('<br>'):'<span class="muted">free</span>'}</td></tr>`).join('')+'</table>';
  const runs=ordered(),shown=new Set(plotted().map(r=>r.name));
  $('plotinfo').textContent=`${shown.size} of ${runs.length} plotted (bold); checkboxes override auto-plot`;
  $('runs').innerHTML='<table><tr><th>plot</th><th>run</th><th>state</th><th>step</th><th>val (last)</th><th>val (best)</th><th>frozen selection</th><th></th></tr>'+runs.map(r=>{
    const st=r.running?'<span style="color:var(--warn)">running</span>':r.failed?'<span style="color:var(--bad)">failed</span>':'done/stopped';
    const fr=r.frozen?`${fmt(frz(r))} <span class="muted">@${r.frozen.checkpoint_step}</span>`:'–';
    const checked=plotChoices.has(r.name)?plotChoices.get(r.name):shown.has(r.name);
    return `<tr class="${shown.has(r.name)?'plotted':''}"><td><input type="checkbox" data-plot-run="${esc(r.name)}" aria-label="Plot ${esc(r.name)} in Validation Curve" ${checked?'checked':''}></td><td class="run-name">${esc(r.name)}</td><td>${st}</td><td class="num">${r.step??'–'}${r.max_steps?' / '+r.max_steps:''}${r.steps_per_second?'<br><span class="muted">'+r.steps_per_second.toFixed(1)+' it/s</span>':''}</td>
    <td class="num">${fmt(r.last)}</td><td class="num">${fmt(r.best)}</td><td class="num">${fr}</td>
    <td>${r.wandb?`<a href="${esc(r.wandb)}" target="_blank">W&amp;B</a>`:''}<details><summary class="muted">log</summary><pre>${esc(r.log_tail)}</pre></details></td></tr>`}).join('')+'</table>';
  chart();progress();
  $('chat').innerHTML=S.messages.length?S.messages.slice().reverse().map(m=>{
    const first=(m.body.match(/ROUND_ID:.*|SUMMARY:.*/)||[''])[0];
    return `<div class="msg ${m.from}"><details><summary><span class="who-${m.from}">${esc(m.from)}</span> → ${esc(m.to)}
    <span class="muted">${esc(m.type)} · ${clock(m.time)}${m.read?'':' · unread'}</span><br>${esc(first)}</summary><pre>${esc(m.body)}</pre></details></div>`}).join('')
    :'<span class="muted">no messages yet</span>';
  const views={'research notes':S.notes,'teacher log':S.agents[0].log,'student log':S.agents[1].log,
    'teacher live':S.agents[0].working||'(idle)','student live':S.agents[1].working||'(idle)'};
  if(!(tab in views))tab='research notes';
  $('tabs').innerHTML=Object.keys(views).map(k=>`<button class="${k===tab?'on':''}" data-k="${k}">${k}</button>`).join('');
  $('tabs').querySelectorAll('button').forEach(b=>b.onclick=()=>{tab=b.dataset.k;localStorageSet('tab',tab);render()});
  const lv=$('logview');const atBottom=lv.scrollTop+lv.clientHeight>=lv.scrollHeight-20;
  lv.textContent=(views[tab]||'(empty)').slice(-40000);if(atBottom||tab.includes('log'))lv.scrollTop=lv.scrollHeight;
  $('loopstate').textContent=typeof S.loop_state==='string'?(S.loop_state||'(not written yet)'):JSON.stringify(S.loop_state,null,2);
}
function chart(){
  const rs=plotted();$('charttitle').textContent='Validation curve: '+S.metric+' (train.py log, test split; lower is better)';
  if(!rs.length){$('chart').innerHTML='<span class="muted">'+(S.runs.some(r=>r.curve.length)?'No runs selected. Use the experiment checkboxes to show curves.':'no validation points yet')+'</span>';return}
  const W=Math.max(320,$('chart').clientWidth),H=Math.max(300,rs.length*15+40),L=56,R=200,T=10,B=28;
  const xs=rs.flatMap(r=>r.curve.map(p=>p[0])),ys=rs.flatMap(r=>r.curve.map(p=>p[1]));
  const x0=0,x1=Math.max(...xs),y0=Math.min(...ys)*0.95,y1=Math.min(Math.max(...ys),Math.min(...ys)*4);
  const X=x=>L+(x-x0)/(x1-x0||1)*(W-L-R),Y=y=>T+(1-(Math.min(y,y1)-y0)/(y1-y0||1))*(H-T-B);
  const pal=['#3b5bdb','#c2410c','#2f9e44','#9c36b5','#e8a317','#0c8599','#c92a2a','#5c940d','#868e96','#d6336c'];
  let g='';for(let i=0;i<=4;i++){const y=y0+(y1-y0)*i/4;g+=`<line x1="${L}" x2="${W-R}" y1="${Y(y)}" y2="${Y(y)}" stroke="var(--line)"/><text x="${L-6}" y="${Y(y)+4}" text-anchor="end">${y.toFixed(3)}</text>`}
  for(let i=0;i<=4;i++){const x=x0+(x1-x0)*i/4;g+=`<text x="${X(x)}" y="${H-8}" text-anchor="middle">${Math.round(x/1000)}k</text>`}
  // running runs: thick, opaque and drawn last (on top); finished runs: thin and faded
  let lines='';const top=[];
  rs.forEach((r,i)=>{const c=pal[i%pal.length];
    const pl=`<polyline fill="none" stroke="${c}" stroke-width="${r.running?3.4:1.2}" stroke-opacity="${r.running?1:0.55}" stroke-linejoin="round" points="${r.curve.map(p=>X(p[0])+','+Y(p[1])).join(' ')}"/>`;
    if(r.running)top.push(pl);else lines+=pl;
    g+=`<text x="${W-R+8}" y="${T+14+i*15}" style="fill:${c};font-weight:${r.running?700:400};opacity:${r.running?1:0.7}">${r.running?'● ':''}${esc(r.name.slice(0,30))} ${fmt(r.best)}</text>`});
  g+=lines+top.join('');
  $('chart').innerHTML=`<svg width="${W}" height="${H}">${g}</svg>`}
function progress(){
  const key=$('pscore').value,score=r=>key==='frozen'?frz(r):r.best;
  const exps=S.runs.filter(r=>r.phase).slice().sort((a,b)=>a.started-b.started);
  const pts=exps.map((r,i)=>({i:i+1,r,v:score(r)})).filter(p=>p.v!=null);
  if(!pts.length){$('progress').innerHTML='<span class="muted">no scored experiments yet</span>';return}
  const phases=[...new Set(exps.map(r=>r.phase))],pal=['#3b5bdb','#c2410c','#2f9e44','#9c36b5','#0c8599'];
  const col=ph=>pal[phases.indexOf(ph)%pal.length];
  const W=Math.max(320,$('progress').clientWidth),H=320,L=56,R=230,T=10,B=30;
  const ys=pts.map(p=>p.v),ymin=Math.min(...ys),y0=ymin*0.95,y1=Math.min(Math.max(...ys),ymin*2.5)*1.02;
  const X=i=>L+(i-1)/Math.max(1,exps.length-1)*(W-L-R),Y=y=>T+(1-(Math.min(y,y1)-y0)/(y1-y0||1))*(H-T-B);
  let g='';for(let k=0;k<=4;k++){const y=y0+(y1-y0)*k/4;g+=`<line x1="${L}" x2="${W-R}" y1="${Y(y)}" y2="${Y(y)}" stroke="var(--line)"/><text x="${L-6}" y="${Y(y)+4}" text-anchor="end">${y.toFixed(3)}</text>`}
  const step=Math.max(1,Math.ceil(exps.length/10));
  for(let i=1;i<=exps.length;i+=step)g+=`<text x="${X(i)}" y="${H-10}" text-anchor="middle">${i}</text>`;
  g+=`<text x="${(L+W-R)/2}" y="${H}" text-anchor="middle">experiment #</text>`;
  phases.forEach((ph,k)=>{const pp=pts.filter(p=>p.r.phase===ph);if(!pp.length)return;
    let best=Infinity,line=[],last=null,lastBest=null;
    pp.forEach(p=>{if(p.v<best){if(last!=null)line.push([X(p.i),Y(best)]);best=p.v;line.push([X(p.i),Y(best)]);lastBest=p}last=p});
    line.push([X(last.i),Y(best)]);
    g+=`<polyline fill="none" stroke="${col(ph)}" stroke-width="2.2" points="${line.map(q=>q.join(',')).join(' ')}"/>`;
    pp.forEach(p=>{const nb=p===lastBest;g+=`<circle cx="${X(p.i)}" cy="${Y(p.v)}" r="${nb?5:3.2}" fill="${col(ph)}" fill-opacity="${nb?1:0.45}"><title>#${p.i} ${esc(p.r.name)}: ${fmt(p.v)}${p.v>y1?' (clipped)':''}</title></circle>`});
    g+=`<text x="${W-R+10}" y="${T+16+k*34}" style="fill:${col(ph)};font-weight:600">${esc(ph)}* best ${fmt(best)}</text>`;
    g+=`<text x="${W-R+10}" y="${T+30+k*34}">${esc(lastBest.r.name.slice(0,30))} (#${lastBest.i})</text>`});
  $('progress').innerHTML=`<svg width="${W}" height="${H}">${g}</svg>`}
async function poll(){try{S=await (await fetch('api/state')).json();render()}catch(e){$('upd').textContent='update failed: '+e}}
poll();setInterval(poll,15000);window.addEventListener('resize',()=>S&&(chart(),progress()));
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True, help="project dir, e.g. projects/<project>")
    ap.add_argument("--prefix", default="ar-", help="run-dir prefix(es) of loop runs, comma-separated")
    ap.add_argument("--reference", nargs="*", default=[], help="extra run-dir names to show as references")
    ap.add_argument("--phase-config", action="append", default=[],
                    help="dotted config.json key that splits phases by value (repeatable), e.g. data.distinct_classes")
    ap.add_argument("--metric", default="validation/loss", help="metrics.jsonl key to plot (lower is better)")
    ap.add_argument("--frozen-metric", default=None,
                    help="key in frozen_eval.json selection block (default: last part of --metric)")
    ap.add_argument("--since", type=float, default=None, help="epoch; messages before are hidden")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    args = ap.parse_args()
    args.frozen_metric = args.frozen_metric or args.metric.rsplit("/", 1)[-1]
    if args.since is None:
        marker = MISSION / "mission.md"
        args.since = marker.stat().st_mtime if marker.exists() else time.time() - 86400

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/api/state"):
                body, ctype = json.dumps(state(args)).encode(), "application/json"
            elif self.path in ("/", "/index.html"):
                body, ctype = PAGE.encode(), "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    print(f"loop dashboard on http://{args.host}:{args.port}  (project {args.project})", flush=True)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
