#!/usr/bin/env python3
"""
GPU + LLM slot activity dashboard for the local llama-server stack.

Serves a small dependency-free web page that polls /api/stats once per second:

  - GPU panel   utilization, VRAM, temperature, power (nvidia-smi) plus a
                ~3-minute utilization sparkline
  - Slot cards  one card per llama-server slot:
                  prefilling -> prompt progress as a percentage (+ speed/ETA)
                  generating -> tokens/sec (rolling 3s rate + task average)
                  idle       -> stats from the last completed output

Slot activity is parsed from the llama-server log file, NOT scraped out of the
screen session (`screen -X hardcopy` is unreliable from a non-TTY shell and only
ever captures the visible region). start_llama_server.sh tees the server's
output into .runtime/logs/llama-server.log (truncated on each launch), and this
app tails that file, so stats stay live across dashboard restarts.

Stdlib only — no pip installs. Run:

    python3 scripts/dashboard.py [--port 4100] [--bind 0.0.0.0] [--log PATH]
"""

import argparse
import json
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOG = REPO_ROOT / ".runtime" / "logs" / "llama-server.log"
INITIAL_SCAN_BYTES = 256 * 1024  # on first contact, only scan the tail of an existing log

# --- llama-server log line patterns (real examples in .runtime/logs/) ----------
RE_INIT        = re.compile(r'n_slots\s*=\s*(\d+),\s*n_ctx_slot\s*=\s*(\d+)')
RE_SLOT_HEAD   = re.compile(r'\bid\s+(\d+)\s*\|\s*task\s+(-?\d+)')
RE_PROGRESS    = re.compile(
    r'prompt processing,\s*n_tokens\s*=\s*(\d+),\s*progress\s*=\s*([\d.]+)'
    r'(?:.*?t\s*=\s*[\d.]+\s*s\s*/\s*([\d.]+)\s*tokens per second)?')
RE_PROMPT_DONE = re.compile(
    r'prompt eval time\s*=\s*([\d.]+)\s*ms\s*/\s*(\d+)\s*tokens.*?([\d.]+)\s*tokens per second')
RE_NGEN        = re.compile(r'n_gen\s*=\s*(\d+),\s*tg\s*=\s*([\d.]+)\s*t/s,\s*tg_3s\s*=\s*([\d.]+)\s*t/s')
RE_RELEASE_CTX = re.compile(r'stop processing:\s*n_tokens\s*=\s*(\d+)')


def new_slot(sid):
    return {
        "id": sid,
        "state": "idle",            # idle | prefill | decode
        "task": None,               # current task id (from the log)
        "prompt_tokens": None,      # total prompt size of the current task
        "progress": 0.0,            # last prefill milestone, 0..1
        "prefill_tps": None,        # rate from the latest progress line
        "prefill_ms": None,         # final prefill duration
        "gen_tokens": 0,            # tokens generated so far this task
        "tps_rolling": None,        # tg_3s — rolling rate (the display value)
        "tps_avg": None,            # tg — task average so far
        "decode_started_at": None,  # wall time the prefill finished
        "last": None,               # last completed task's stats (idle display)
    }


class LogMonitor:
    """Tails the llama-server log and maintains per-slot state.

    Keeps (inode, offset) between polls and only reads new data. A replaced or
    truncated file means a server restart (start_llama_server.sh truncates on
    each launch), so all state resets. On first contact with an existing log,
    only the last INITIAL_SCAN_BYTES are scanned — enough to pick up in-flight
    activity without replaying days of history.
    """

    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.reset_state()
        self._inode = None
        self._offset = 0
        self._pending = b""

    def reset_state(self):
        self.slots = {}
        self.n_slots = None
        self.ctx_slot = None
        self.last_line_at = None

    # -- polling ---------------------------------------------------------------

    def poll(self):
        """Read new log data since the last call. True if anything was read."""
        with self._lock:
            return self._poll_locked()

    def _poll_locked(self):
        try:
            st = self.path.stat()
        except (FileNotFoundError, OSError):
            return False
        if self._inode is not None and (st.st_ino != self._inode or st.st_size < self._offset):
            # replaced, or truncated in place -> server restart
            self.reset_state()
            self._pending = b""
            self._inode, self._offset = st.st_ino, 0
        if self._inode is None:
            self._inode = st.st_ino
            # first contact: start near the end of any pre-existing log
            self._offset = max(0, st.st_size - INITIAL_SCAN_BYTES)
        if st.st_size <= self._offset:
            return False
        with open(self.path, "rb") as f:
            f.seek(self._offset)
            chunk = f.read()
        self._offset += len(chunk)
        data = self._pending + chunk
        cut = data.rfind(b"\n")
        if cut < 0:
            self._pending = data          # no complete line yet
            return False
        self._pending = data[cut + 1:]
        for line in data[:cut].decode("utf-8", "replace").split("\n"):
            self._handle_line(line)
        return True

    # -- parsing ---------------------------------------------------------------

    def _handle_line(self, line):
        if not line.strip():
            return
        now = time.time()
        self.last_line_at = now

        m = RE_SLOT_HEAD.search(line)
        if not m:
            mi = RE_INIT.search(line)
            if mi:
                n_slots, ctx_slot = int(mi.group(1)), int(mi.group(2))
                if (self.n_slots, self.ctx_slot) != (n_slots, ctx_slot):
                    # (re)start of the server with a new slot table
                    self.reset_state()
                    self.last_line_at = now
                self.n_slots, self.ctx_slot = n_slots, ctx_slot
            return

        sid, tid = int(m.group(1)), int(m.group(2))
        slot = self.slots.setdefault(sid, new_slot(sid))

        if "launch_slot_" in line and "processing task" in line:
            if slot["state"] != "idle":
                self._finalize(slot)      # previous task ended without a release line
            fresh = new_slot(sid)
            fresh.update(state="prefill", task=tid)
            slot.clear()
            slot.update(fresh)
            return

        if slot["task"] != tid:
            return                        # stale line from an older task on this slot

        pm = RE_PROGRESS.search(line)
        if pm and slot["state"] == "prefill":
            slot["prompt_tokens"] = int(pm.group(1))
            slot["progress"] = min(float(pm.group(2)), 1.0)
            if pm.group(3):
                slot["prefill_tps"] = float(pm.group(3))
            return

        dm = RE_PROMPT_DONE.search(line)
        if dm and slot["state"] == "prefill":
            slot.update(state="decode", progress=1.0, prefill_ms=float(dm.group(1)),
                        prompt_tokens=int(dm.group(2)), prefill_tps=float(dm.group(3)),
                        decode_started_at=time.time())
            return

        gm = RE_NGEN.search(line)
        if gm and slot["state"] in ("prefill", "decode"):
            if slot["state"] == "prefill":     # first n_gen marks the decode start
                slot.update(state="decode", progress=1.0, decode_started_at=time.time())
            slot.update(gen_tokens=int(gm.group(1)), tps_avg=float(gm.group(2)),
                        tps_rolling=float(gm.group(3)))
            return

        if "release" in line:                   # stop-processing / abort variants
            rm = RE_RELEASE_CTX.search(line)
            self._finalize(slot, context_tokens=int(rm.group(1)) if rm else None)

    def _finalize(self, slot, context_tokens=None):
        now = time.time()
        gen = slot["gen_tokens"]
        decode_s = (now - slot["decode_started_at"]) if slot["decode_started_at"] else 0.0
        avg_tps = slot["tps_avg"]
        if not avg_tps and gen and decode_s > 0.5:
            avg_tps = gen / decode_s
        slot.update(state="idle", task=None, last={
            "ended_at": now,
            "prompt_tokens": slot["prompt_tokens"],
            "prefill_ms": slot["prefill_ms"],
            "gen_tokens": gen,
            "avg_tps": avg_tps,
            "context_tokens": context_tokens,
        })


# -- data sources ---------------------------------------------------------------

def gpu_stats():
    """One nvidia-smi query for the (single) local GPU. None on any failure."""
    try:
        out = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5)
        if out.returncode != 0:
            return None
        util, mem_used, mem_total, temp, power, limit = (
            x.strip() for x in out.stdout.splitlines()[0].split(","))
        return {
            "util_pct": int(util),
            "mem_used_mib": int(mem_used),
            "mem_total_mib": int(mem_total),
            "temp_c": int(temp),
            "power_w": float(power),
            "power_limit_w": float(limit),
        }
    except Exception:
        return None


def build_payload(monitor):
    monitor.poll()
    ids = set(monitor.slots)
    if monitor.n_slots:
        ids |= set(range(monitor.n_slots))     # show cards for slots not yet active
    slots = []
    for sid in sorted(ids):
        slot = monitor.slots.get(sid, new_slot(sid))
        s = dict(slot)
        if slot["state"] == "idle":
            s["ctx_used"] = (slot["last"] or {}).get("context_tokens")
            s["decode_elapsed_s"] = None
        else:
            s["ctx_used"] = (slot["prompt_tokens"] or 0) + slot["gen_tokens"]
            s["decode_elapsed_s"] = (round(time.time() - slot["decode_started_at"], 1)
                                     if slot["state"] == "decode" and slot["decode_started_at"]
                                     else None)
        slots.append(s)
    return {
        "ts": time.time(),
        "server": {
            "n_slots": monitor.n_slots,
            "ctx_slot": monitor.ctx_slot,
            "log_file": str(monitor.path),
            "log_age_s": (round(time.time() - monitor.last_line_at, 1)
                          if monitor.last_line_at else None),
        },
        "gpu": gpu_stats(),
        "slots": slots,
    }


# -- web server ------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    monitor = None   # set in main()

    def log_message(self, *args):              # keep the console quiet
        pass

    def _send(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/stats":
            try:
                payload = build_payload(Handler.monitor)
            except Exception as e:             # never take the page down on a bad poll
                self._send(500, json.dumps({"error": str(e)}), "application/json")
                return
            self._send(200, json.dumps(payload), "application/json")
        elif self.path in ("/", "/index.html"):
            self._send(200, PAGE_HTML, "text/html; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain")


PAGE_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LLM Dashboard</title>
<link rel="icon" href="data:,">
<style>
:root {
  --bg: #0d1117; --card: #161b22; --border: #30363d; --text: #e6edf3;
  --muted: #8b949e; --green: #3fb950; --amber: #d29922; --red: #f85149; --blue: #58a6ff;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text); padding: 20px 24px 40px;
       font: 15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
header { display: flex; align-items: baseline; gap: 12px; margin-bottom: 18px; flex-wrap: wrap; }
header h1 { font-size: 20px; margin: 0; }
#meta { color: var(--muted); font-size: 13px; }
.card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px 18px; }
h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .08em; color: var(--muted); margin: 0 0 14px; }
.gpu-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 14px; margin-bottom: 12px; }
.stat .label { color: var(--muted); font-size: 12px; }
.stat .value { font-size: 26px; font-weight: 600; font-variant-numeric: tabular-nums; }
.stat .unit { font-size: 13px; color: var(--muted); font-weight: 400; }
.bar { height: 8px; background: #21262d; border-radius: 4px; overflow: hidden; margin-top: 6px; }
.bar > div { height: 100%; border-radius: 4px; background: var(--blue); transition: width .4s; }
#spark { width: 100%; height: 52px; display: block; }
.slots { display: grid; grid-template-columns: repeat(auto-fill, minmax(340px, 1fr)); gap: 14px; margin-top: 16px; }
.slot-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
.badge { font-size: 12px; font-weight: 700; letter-spacing: .05em; padding: 3px 10px; border-radius: 999px; }
.badge.idle    { background: #21262d; color: var(--muted); }
.badge.prefill { background: rgba(210,153,34,.15); color: var(--amber); }
.badge.decode  { background: rgba(63,185,80,.15); color: var(--green); }
.big { font-size: 34px; font-weight: 700; font-variant-numeric: tabular-nums; margin: 2px 0 6px; }
.sub { color: var(--muted); font-size: 13px; min-height: 18px; }
.ctx-row { display: flex; justify-content: space-between; font-size: 12px; color: var(--muted); margin-top: 14px; }
.warn { color: var(--red); }
</style>
</head>
<body>
<header>
  <h1>LLM Dashboard</h1>
  <span id="meta">connecting&hellip;</span>
</header>

<div class="card">
  <h2>GPU &mdash; Tesla V100 32GB</h2>
  <div class="gpu-grid" id="gpu"></div>
  <canvas id="spark" height="52"></canvas>
</div>

<div class="slots" id="slots"></div>

<script>
const $ = (id) => document.getElementById(id);
let sparkData = [];                 // recent GPU utilization samples
const SPARK_MAX = 180;              // ~3 minutes at 1 Hz polling

function fmtTok(n) {
  if (n == null) return "\u2014";
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e4) return (n / 1e3).toFixed(1) + "K";
  return String(n);
}
function fmtAgo(ts) {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return Math.floor(s) + "s ago";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  return Math.floor(s / 3600) + "h ago";
}

function gpuPanel(g) {
  const el = $("gpu");
  if (!g) { el.innerHTML = '<span class="sub">nvidia-smi unavailable</span>'; drawSpark(); return; }
  const memPct = g.mem_used_mib / g.mem_total_mib * 100;
  el.innerHTML = `
    <div class="stat"><div class="label">Utilization</div>
      <div class="value">${g.util_pct}<span class="unit"> %</span></div>
      <div class="bar"><div style="width:${g.util_pct}%;background:${g.util_pct > 90 ? "var(--red)" : "var(--blue)"}"></div></div></div>
    <div class="stat"><div class="label">VRAM</div>
      <div class="value">${(g.mem_used_mib / 1024).toFixed(1)}<span class="unit"> / ${(g.mem_total_mib / 1024).toFixed(0)} GiB</span></div>
      <div class="bar"><div style="width:${memPct}%;background:var(--blue)"></div></div></div>
    <div class="stat"><div class="label">Temperature</div>
      <div class="value">${g.temp_c}<span class="unit"> \u00b0C</span></div></div>
    <div class="stat"><div class="label">Power</div>
      <div class="value">${Math.round(g.power_w)}<span class="unit"> / ${Math.round(g.power_limit_w)} W</span></div></div>`;
}

function slotCard(s, ctxLimit) {
  const head = `<div class="slot-head"><strong>Slot ${s.id}</strong><span class="badge ${s.state}">${s.state.toUpperCase()}</span></div>`;
  let body;
  if (s.state === "prefill") {
    const pct = Math.round(s.progress * 100);
    let extra = "";
    if (s.prefill_tps > 2) extra += ` \u00b7 ${s.prefill_tps.toFixed(0)} t/s`;
    if (s.prefill_tps > 2 && s.prompt_tokens) {
      const remain = s.prompt_tokens * (1 - s.progress);
      extra += ` \u00b7 ETA ${(remain / s.prefill_tps).toFixed(1)}s`;
    }
    body = `<div class="big">${pct}%</div>
      <div class="bar"><div style="width:${pct}%;background:var(--amber)"></div></div>
      <div class="sub">prompt ${fmtTok(s.prompt_tokens)} tok${extra}</div>`;
  } else if (s.state === "decode") {
    const tps = s.tps_rolling != null ? s.tps_rolling.toFixed(1) : "\u2014";
    body = `<div class="big">${tps}<span style="font-size:16px;color:var(--muted)"> t/s</span></div>
      <div class="sub">${fmtTok(s.gen_tokens)} tok generated${s.tps_avg ? ` \u00b7 task avg ${s.tps_avg.toFixed(1)} t/s` : ""}${s.decode_elapsed_s != null ? ` \u00b7 ${Math.round(s.decode_elapsed_s)}s` : ""}</div>`;
  } else {
    const L = s.last;
    if (L) {
      body = `<div class="big" style="color:var(--muted);font-size:20px">idle</div>
        <div class="sub">last output: ${fmtTok(L.gen_tokens)} tok @ ${L.avg_tps ? L.avg_tps.toFixed(1) : "\u2014"} t/s${L.prefill_ms != null ? ` \u00b7 prefill ${(L.prefill_ms / 1000).toFixed(1)}s` : ""}</div>
        <div class="sub">ended ${fmtAgo(L.ended_at)}</div>`;
    } else {
      body = `<div class="big" style="color:var(--muted);font-size:20px">idle</div><div class="sub">no activity yet</div>`;
    }
  }
  let ctx = "";
  if (s.ctx_used != null) {
    const pct = ctxLimit ? Math.min(100, s.ctx_used / ctxLimit * 100) : null;
    ctx = `<div class="ctx-row"><span>context</span><span>${fmtTok(s.ctx_used)}${ctxLimit ? ` / ${fmtTok(ctxLimit)}` : ""}</span></div>
      <div class="bar"><div style="width:${pct != null ? pct : 100}%;background:${pct != null && pct > 95 ? "var(--red)" : "var(--green)"}"></div></div>`;
  }
  return `<div class="card">${head}${body}${ctx}</div>`;
}

function drawSpark() {
  const c = $("spark"), dpr = window.devicePixelRatio || 1, H = 52;
  const W = c.clientWidth || 600;
  if (c.width !== Math.round(W * dpr)) { c.width = Math.round(W * dpr); c.height = H * dpr; }
  const x = c.getContext("2d");
  x.setTransform(dpr, 0, 0, dpr, 0, 0);
  x.clearRect(0, 0, W, H);
  x.strokeStyle = "#30363d"; x.lineWidth = 1;
  x.beginPath(); x.moveTo(0, 2.5); x.lineTo(W, 2.5); x.stroke();   // 100% gridline
  const n = sparkData.length;
  if (n < 2) return;
  x.beginPath();
  for (let i = 0; i < n; i++) {
    const px = i / (n - 1) * W;
    const py = H - 3 - (sparkData[i] / 100) * (H - 8);
    i ? x.lineTo(px, py) : x.moveTo(px, py);
  }
  x.strokeStyle = "#58a6ff"; x.lineWidth = 1.5; x.stroke();
}

async function tick() {
  try {
    const r = await fetch("/api/stats", { cache: "no-store" });
    const d = await r.json();
    if (d.gpu) sparkData.push(d.gpu.util_pct);
    while (sparkData.length > SPARK_MAX) sparkData.shift();
    gpuPanel(d.gpu);

    $("slots").innerHTML = d.slots.length
      ? d.slots.map(s => slotCard(s, d.server.ctx_slot)).join("")
      : '<div class="card"><div class="sub">No slot data yet \u2014 slot activity is parsed from the llama-server log; cards appear once the server has processed a request (or after its next start, if logging was just enabled).</div></div>';

    let meta = `server: ${d.server.n_slots ?? "?"} slots${d.server.ctx_slot ? ` \u00b7 ${fmtTok(d.server.ctx_slot)} ctx/slot` : ""}`;
    if (d.server.log_age_s == null) meta += ' \u00b7 <span class="warn">no server log found</span>';
    else if (d.server.log_age_s > 15) meta += ` \u00b7 <span class="warn">log silent ${Math.round(d.server.log_age_s)}s</span>`;
    $("meta").innerHTML = meta + " \u00b7 updated " + new Date(d.ts * 1000).toLocaleTimeString();
  } catch (e) {
    $("meta").textContent = "dashboard backend unreachable";
  }
}
setInterval(tick, 1000); tick();
</script>
</body>
</html>
"""


def main():
    ap = argparse.ArgumentParser(
        description="GPU + LLM slot activity dashboard (stdlib only)")
    ap.add_argument("--port", type=int, default=4100)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--log", default=str(DEFAULT_LOG),
                    help="llama-server log file to tail (default: %(default)s)")
    args = ap.parse_args()

    monitor = LogMonitor(args.log)
    Handler.monitor = monitor
    httpd = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(f"> Dashboard:  http://localhost:{args.port}   (bound on {args.bind})")
    print(f"> Slot data:  tailing {args.log}")
    if not Path(args.log).exists():
        print("> NOTE: log file missing — GPU stats work now; slot stats appear after the "
              "next llama-server start (start_llama_server.sh tees logs there)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
