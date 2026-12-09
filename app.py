from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Mapping

from flask import Flask, jsonify

from scripts.provision_service import run_provisioning_service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
LOG = logging.getLogger("oc_box.web")

app = Flask(__name__)
_state_lock = threading.Lock()
_worker_thread: threading.Thread | None = None
_state: dict[str, object] = {
    "state": "not_started",
    "message": "Waiting for the first web request.",
    "start_time": time.time(),
    "attempts": 0,
    "fails": 0,
    "false_starts": 0,
    "success": 0,
    "details": {},
    "logs": [],
}

_DASHBOARD = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>OC_BOX Provisioning Dashboard</title>
  <style>
    :root { color-scheme: dark; font-family: system-ui, sans-serif; background: #10151d; color: #e7edf5; }
    body { margin: 0 auto; max-width: 1000px; padding: 28px 18px; }
    h1 { margin: 0 0 6px; font-size: 1.7rem; }
    .subtle, .label { color: #9eacbd; }
    .status { margin: 20px 0; padding: 15px 18px; border: 1px solid #293747; border-radius: 10px; background: #171f2a; }
    .status strong { color: #8bd5a7; text-transform: uppercase; }
    .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 12px; }
    .card, .panel { border: 1px solid #293747; border-radius: 10px; background: #171f2a; padding: 16px; }
    .number { display: block; margin-top: 6px; font-size: 1.7rem; font-weight: 700; }
    .panel { margin-top: 16px; }
    .terminal { height: 340px; overflow: auto; font: 13px/1.55 ui-monospace, monospace; }
    .log { padding: 3px 0; border-bottom: 1px solid #25303d; overflow-wrap: anywhere; }
    .time { color: #8292a6; }
    .error { color: #ff8585; }
    .warning { color: #f4c76b; }
    .info { color: #c4d2e3; }
    .success { color: #8bd5a7; }
  </style>
</head>
<body>
  <h1>OC_BOX Provisioning Dashboard</h1>
  <div class="subtle">Oracle Cloud · Hyderabad · Ubuntu 24.04 · Ampere A1 Flex</div>
  <section class="status">
    Status: <strong id="state">connecting</strong>
    <div id="message" class="subtle">Loading service status…</div>
  </section>
  <section class="cards">
    <div class="card"><span class="label">Launch attempts</span><span id="attempts" class="number">0</span></div>
    <div class="card"><span class="label">Capacity / transient errors</span><span id="fails" class="number">0</span></div>
    <div class="card"><span class="label">OCI false starts</span><span id="false_starts" class="number">0</span></div>
    <div class="card"><span class="label">VM found or created</span><span id="success" class="number">0</span></div>
    <div class="card"><span class="label">Service uptime</span><span id="uptime" class="number">0s</span></div>
  </section>
  <section class="panel">
    <h2>Provisioning details</h2>
    <pre id="details" class="subtle">No VM details yet.</pre>
  </section>
  <section class="panel">
    <h2>Live activity</h2>
    <div id="logs" class="terminal" role="log" aria-live="polite"></div>
  </section>
  <script>
    async function refresh() {
      try {
        const response = await fetch('/api/state', { cache: 'no-store' });
        if (!response.ok) throw new Error(`Status request failed: ${response.status}`);
        const data = await response.json();
        document.getElementById('state').textContent = data.state;
        document.getElementById('message').textContent = data.message;
        document.getElementById('attempts').textContent = data.attempts;
        document.getElementById('fails').textContent = data.fails;
        document.getElementById('false_starts').textContent = data.false_starts;
        document.getElementById('success').textContent = data.success;
        document.getElementById('uptime').textContent = data.uptime;
        const details = data.details || {};
        document.getElementById('details').textContent = Object.keys(details).length
          ? Object.entries(details).map(([key, value]) => `${key}: ${value || 'not available'}`).join('\\n')
          : 'No VM details yet.';
        const logs = document.getElementById('logs');
        logs.replaceChildren(...data.logs.map((entry) => {
          const line = document.createElement('div');
          line.className = `log ${entry.level}`;
          const time = document.createElement('span');
          time.className = 'time';
          time.textContent = `[${entry.time}] `;
          line.append(time, document.createTextNode(entry.message));
          return line;
        }));
        logs.scrollTop = logs.scrollHeight;
      } catch (error) {
        document.getElementById('message').textContent = error.message;
      }
    }
    refresh();
    setInterval(refresh, 2000);
  </script>
</body>
</html>"""


def _record_progress(
    event: str,
    message: str,
    details: Mapping[str, str] | None = None,
) -> None:
    level = "info"
    with _state_lock:
        if event == "running":
            _state["state"] = "running"
        elif event == "attempt":
            _state["state"] = "launching"
            _state["attempts"] = int(_state["attempts"]) + 1
        elif event in {"capacity", "capacity_exhausted", "retry"}:
            _state["state"] = "retrying"
            if event == "capacity":
                _state["fails"] = int(_state["fails"]) + 1
            level = "warning"
        elif event == "false_start":
            _state["state"] = "retrying"
            _state["false_starts"] = int(_state["false_starts"]) + 1
            level = "error"
        elif event == "complete":
            _state["state"] = "complete"
            if details and details.get("instance_id"):
                _state["success"] = 1
                _state["details"] = dict(details)
            level = "success"
        elif event == "launch_accepted":
            _state["state"] = "waiting"
        elif event == "error":
            _state["state"] = "error"
            level = "error"

        _state["message"] = message
        logs = _state["logs"]
        if isinstance(logs, list):
            logs.append(
                {
                    "time": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
                    "level": level,
                    "message": message,
                }
            )
            del logs[:-100]

    LOG.info("%s: %s", event, message)


def _worker_main() -> None:
    try:
        run_provisioning_service(os.environ, progress_fn=_record_progress)
    except Exception:
        LOG.exception("Provisioning stopped because of an error.")
        _record_progress("error", "Provisioning stopped; check the Render service logs.")


def _start_worker() -> None:
    global _worker_thread
    with _state_lock:
        if _worker_thread is not None:
            return
        _worker_thread = threading.Thread(
            target=_worker_main,
            name="oci-provisioner",
            daemon=True,
        )
        _worker_thread.start()


def _state_snapshot() -> dict[str, object]:
    with _state_lock:
        snapshot = dict(_state)
        snapshot["details"] = dict(_state["details"])
        snapshot["logs"] = list(_state["logs"])
    elapsed = max(0, int(time.time() - float(snapshot["start_time"])))
    days, remainder = divmod(elapsed, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    snapshot["uptime"] = (
        f"{days}d {hours}h {minutes}m {seconds}s"
        if days
        else f"{hours}h {minutes}m {seconds}s"
    )
    snapshot.pop("start_time", None)
    return snapshot


@app.get("/")
def index():
    _start_worker()
    return _DASHBOARD


@app.get("/api/state")
def api_state():
    _start_worker()
    return jsonify(_state_snapshot())


@app.get("/healthz")
def health_check():
    _start_worker()
    return jsonify({"service": "ok", "provisioning": _state_snapshot()["state"]})
