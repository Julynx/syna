"""Profile the Syna web UI under a realistic mobile chat workload.

The benchmark serves the real bundled ``chat.html`` with a deterministic mock
backend, emulates a phone viewport with CPU throttling, and records Chrome
DevTools Protocol CPU profiles, traces, and performance metrics. It replays a
large multi-turn transcript, measures idle load, streams live events, and
scrolls the transcript. Diagnostic CSS variants isolate rendering costs.

Usage:
    python scripts/profile_webui_mobile.py --label current --out result.json
    python scripts/profile_webui_mobile.py --label current --variants current
"""

import argparse
import asyncio
import itertools
import json
import os
import random
import socket
import subprocess
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "src" / "syna" / "assets"

VIEWPORT = {"width": 412, "height": 915}
DEVICE_SCALE_FACTOR = 2.625
CPU_THROTTLE_RATE = 4
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
)

DEFAULT_TURNS = 40
DEFAULT_TOOL_CALLS_PER_TURN = 16
LIVE_TOOL_CALLS = 36
LIVE_TURNS = 8

VARIANTS: dict[str, dict[str, Any]] = {
    "current": {},
    "no-ambient": {"css": ".ambient{display:none!important}"},
    "no-glow": {"css": ".ambient .glow{display:none!important}"},
    "no-grain": {"css": ".ambient .grain{display:none!important}"},
    "no-backdrop": {
        "css": (
            ".glass,.bubble,header,#banner,.composer,"
            ".sessions-modal-backdrop,.settings-modal-backdrop,"
            ".rewind-modal-backdrop,.bg-modal-backdrop{"
            "backdrop-filter:none!important;-webkit-backdrop-filter:none!important}"
        )
    },
    "reduced-motion": {"reduced_motion": True},
    "no-body-transition": {"css": "body{transition:none!important}"},
    "no-composer-spin": {"css": ".composer::before{animation:none!important}"},
    "no-body-transition-no-spin": {
        "css": (
            "body{transition:none!important}.composer::before{animation:none!important}"
        )
    },
    "no-css-anim": {
        "css": (
            "*,*::before,*::after{animation:none!important;transition:none!important}"
        )
    },
    "ambient-js-paused": {"pause_ambient": True},
    "ambient-js-paused-no-spin": {
        "pause_ambient": True,
        "css": ".composer::before{animation:none!important}",
    },
    "ambient-js-paused-no-anim": {
        "pause_ambient": True,
        "css": (
            "*,*::before,*::after{animation:none!important;transition:none!important}"
        ),
    },
    "no-waapi-css-anim": {
        "no_waapi": True,
        "css": (
            "body{transition:none!important}"
            "*,*::before,*::after{animation:none!important;"
            "transition:none!important}"
        ),
    },
    "no-waapi-css-anim-ambient-paused": {
        "no_waapi": True,
        "pause_ambient": True,
        "css": (
            "body{transition:none!important}"
            "*,*::before,*::after{animation:none!important;"
            "transition:none!important}"
        ),
    },
    "no-waapi-css-anim-ambient-paused-no-backdrop": {
        "no_waapi": True,
        "pause_ambient": True,
        "css": (
            "body{transition:none!important}"
            "*,*::before,*::after{animation:none!important;"
            "transition:none!important}"
            ".glass,.bubble,header,#banner,.composer{"
            "backdrop-filter:none!important;-webkit-backdrop-filter:none!important}"
        ),
    },
    "no-ambient-js-paused": {
        "css": ".ambient{display:none!important}",
        "pause_ambient": True,
    },
    "no-ambient-no-backdrop": {
        "css": (
            ".ambient{display:none!important}"
            ".glass,.bubble,header,#banner,.composer,"
            ".sessions-modal-backdrop,.settings-modal-backdrop,"
            ".rewind-modal-backdrop,.bg-modal-backdrop{"
            "backdrop-filter:none!important;-webkit-backdrop-filter:none!important}"
        )
    },
}

INIT_SCRIPT = r"""
(() => {
  const state = { longTasks: [], loaf: [] };
  window.__profileState = state;
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        state.longTasks.push({
          startTime: entry.startTime,
          duration: entry.duration,
          name: entry.name,
        });
      }
    }).observe({ type: "longtask", buffered: true });
  } catch (err) {}
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        state.loaf.push({
          startTime: entry.startTime,
          duration: entry.duration,
          blockingDuration: entry.blockingDuration || 0,
          renderStart: entry.renderStart || 0,
          styleAndLayoutStart: entry.styleAndLayoutStart || 0,
        });
      }
    }).observe({ type: "longanimationframe", buffered: true });
  } catch (err) {}
  window.__profileResetObservers = () => {
    state.longTasks = [];
    state.loaf = [];
  };
})();
"""


def pick_tool_name(rng: random.Random) -> str:
    """Choose a tool name from the mix observed in real Syna sessions."""
    roll = rng.random()
    if roll < 0.54:
        return "execute_command"
    if roll < 0.70:
        return "web_search"
    if roll < 0.80:
        return "read_file"
    if roll < 0.88:
        return "browser"
    if roll < 0.94:
        return "inspect_image"
    if roll < 0.98:
        return "share_file"
    return "review_work"


def tool_event_payload(rng: random.Random, name: str, call_id: str) -> dict[str, Any]:
    """Build matching arguments, signature, and output for one tool call."""
    if name == "execute_command":
        command = rng.choice(
            [
                "ls -la /workspace && find /workspace -maxdepth 2 -type f | head -40",
                "python3 scripts/analyze.py --input data.csv --output report.json",
                'grep -R "total" -n /workspace/src | head -30',
                "curl -sS https://example.org/data.json | head -c 2000",
                "git status --short && git diff --stat",
            ]
        )
        arguments = {"command": command}
        signature = f"execute_command(command={command!r})"
        lines = [
            f"exit_code=0 elapsed=1.24s lines={rng.randint(8, 90)}",
            "output sample: " + ("result " * rng.randint(12, 80)),
            "warning: sample row " + str(rng.randint(1, 9)) + " missing optional field",
        ]
        output = "\n".join(lines)
    elif name == "web_search":
        query = rng.choice(
            [
                "history of the institute founding 1942",
                "space debris mitigation guidelines 2024",
                "cryogenic propellant boil-off measurements",
                "open source browser profiling tools",
            ]
        )
        arguments = {"query": query}
        signature = f"web_search(query={query!r})"
        output = (
            "Result 1: https://example.org/reference\n"
            "Result 2: https://example.net/archive\n"
            + ("Excerpt text for the selected search result. " * rng.randint(4, 14))
        )
    elif name == "read_file":
        path = rng.choice(
            [
                "/workspace/notes/plan.md",
                "/workspace/data/measurements.csv",
                "/workspace/src/config.py",
                "/workspace/shared/guide.md",
            ]
        )
        arguments = {"file_path": path}
        signature = f"read_file(file_path={path!r})"
        output = f"[{rng.randint(40, 240)} lines] " + (
            "line content for the inspected source file\n" * rng.randint(5, 18)
        )
    elif name == "browser":
        action = rng.choice(["visit", "snapshot", "read", "scroll"])
        arguments = {"command": action, "args": {"url": "https://example.org/page"}}
        signature = (
            f"browser(command={action!r}, args={{'url': 'https://example.org/page'}})"
        )
        output = "URL: https://example.org/page\nTitle: Example page\n" + (
            "Visible page text extracted from the DOM. " * rng.randint(3, 10)
        )
    elif name == "inspect_image":
        path = f"/workspace/renders/page_{rng.randint(1, 9)}.png"
        arguments = {"file_path": path}
        signature = f"inspect_image(file_path={path!r})"
        output = f"Image {path}: {rng.randint(700, 2400)}x{rng.randint(900, 3200)}"
    elif name == "share_file":
        name_value = rng.choice(
            ["report.pdf", "summary.md", "chart.png", "dataset.csv", "slides.pptx"]
        )
        arguments = {"path": f"/workspace/out/{name_value}"}
        signature = f"share_file(path={arguments['path']!r})"
        output = f"Shared /workspace/out/{name_value} ({rng.randint(20, 2400)} KB)"
    else:
        arguments = {"summary": "Checked calculations and layout against source data."}
        signature = f"review_work(summary={arguments['summary']!r})"
        output = "Review passed with 2 minor suggestions."
    return {
        "name": name,
        "arguments": arguments,
        "signature": signature,
        "output": output,
    }


def model_response_text(rng: random.Random, turn: int) -> str:
    """Create a realistic markdown assistant response with mixed block types."""
    topic = rng.choice(
        [
            "the historical timeline",
            "the measurement results",
            "the rendering pipeline",
            "the comparison table",
            "the deployment notes",
        ]
    )
    paragraphs = [
        f"## Findings for turn {turn + 1}\n\n"
        f"I reviewed {topic} and checked the supporting files. "
        + ("The main result is stable across the sampled runs. " * rng.randint(2, 4)),
        "\n\n- First observation with a **bold** phrase and `inline code`.\n"
        "- Second observation with a [reference link](https://example.org/docs).\n"
        "- Third observation tied to the saved data.\n",
        "\n\n| Metric | Value | Notes |\n| --- | --- | --- |\n"
        f"| latency | {rng.randint(10, 450)} ms | measured |\n"
        f"| size | {rng.randint(2, 90)} MB | estimated |\n",
    ]
    if turn % 4 == 0:
        paragraphs.append(
            "\n\n```python\ndef summarize(rows):\n"
            "    return {row['name']: row['value'] for row in rows}\n```\n"
        )
    if turn % 5 == 0:
        paragraphs.append("\n\nThe ratio $r = a / b$ stays near 1.25 in the sample.\n")
    paragraphs.append(
        "\n\n"
        + ("This closing note repeats context for the reader. " * rng.randint(2, 5))
    )
    return "".join(paragraphs)


def build_dataset(
    seed: int = 20261223,
    turns: int = DEFAULT_TURNS,
    tool_calls_per_turn: int = DEFAULT_TOOL_CALLS_PER_TURN,
) -> dict[str, Any]:
    """Generate deterministic history and live event streams."""
    rng = random.Random(seed)
    history: list[dict[str, Any]] = [
        {"type": "info", "text": "Loaded 1 file from syna shared."}
    ]
    for turn in range(turns):
        history.append(
            {
                "type": "user_message",
                "id": f"user-{turn}",
                "content": f"Continue the analysis for part {turn + 1} and summarize what changed.",
                "queued": False,
            }
        )
        history.append({"type": "status", "text": "Thinking..."})
        for call_index in range(tool_calls_per_turn):
            name = pick_tool_name(rng)
            payload = tool_event_payload(rng, name, f"{turn}-{call_index}")
            call_id = f"h{turn}-{call_index}"
            history.append(
                {
                    "type": "tool_call",
                    "id": call_id,
                    "status": "started",
                    "name": name,
                    "arguments": payload["arguments"],
                    "signature": payload["signature"],
                }
            )
            finished: dict[str, Any] = {
                "type": "tool_call",
                "id": call_id,
                "status": "finished",
                "name": name,
                "arguments": payload["arguments"],
                "signature": payload["signature"],
                "output_preview": payload["output"][:600],
                "failed": rng.random() < 0.03,
            }
            history.append(finished)
            if call_index and call_index % 5 == 0:
                history.append({"type": "status", "text": "Thinking..."})
        history.append(
            {"type": "model_message", "content": model_response_text(rng, turn)}
        )
        history.append(
            {
                "type": "usage",
                "context_tokens": 8000 + turn * 2300,
                "context_window": 200000,
                "cost": round(0.01 + turn * 0.014, 4),
            }
        )
        if turn % 3 == 0:
            history.append(
                {
                    "type": "file",
                    "name": f"deliverable_{turn + 1}.pdf",
                    "size": rng.randint(20000, 1800000),
                    "url": f"/api/image/profile-file-{turn}",
                }
            )

    live_schedule: list[dict[str, Any]] = []

    def schedule(delay_ms: int, event: dict[str, Any]) -> None:
        """Append one live event with a delivery delay before it."""
        live_schedule.append({"delay_ms": delay_ms, "event": event})

    for turn in range(LIVE_TURNS):
        schedule(350, {"type": "busy"})
        schedule(
            120,
            {
                "type": "user_message",
                "id": f"live-user-{turn}",
                "content": f"Live follow-up {turn + 1}: inspect the latest output too.",
                "queued": False,
            },
        )
        calls_this_turn = LIVE_TOOL_CALLS // LIVE_TURNS
        for call_index in range(calls_this_turn):
            name = pick_tool_name(rng)
            payload = tool_event_payload(rng, name, f"live-{turn}-{call_index}")
            call_id = f"l{turn}-{call_index}"
            schedule(
                120 + rng.randint(0, 90),
                {
                    "type": "tool_call",
                    "id": call_id,
                    "status": "started",
                    "name": name,
                    "arguments": payload["arguments"],
                    "signature": payload["signature"],
                },
            )
            schedule(
                180 + rng.randint(0, 160),
                {
                    "type": "tool_call",
                    "id": call_id,
                    "status": "finished",
                    "name": name,
                    "arguments": payload["arguments"],
                    "signature": payload["signature"],
                    "output_preview": payload["output"][:600],
                    "failed": rng.random() < 0.03,
                },
            )
            if call_index % 3 == 0:
                schedule(140, {"type": "status", "text": "Thinking..."})
        schedule(
            420,
            {
                "type": "model_message",
                "content": model_response_text(rng, turns + turn),
            },
        )
        schedule(
            100,
            {
                "type": "usage",
                "context_tokens": 90000 + turn * 3000,
                "context_window": 200000,
                "cost": round(0.6 + turn * 0.05, 4),
            },
        )
    schedule(200, {"type": "ready"})
    return {
        "history": history,
        "live_schedule": live_schedule,
        "stats": {
            "history_events": len(history),
            "history_bytes": len(json.dumps(history)),
            "live_events": len(live_schedule),
            "live_duration_ms": sum(item["delay_ms"] for item in live_schedule),
            "turns": turns,
            "tool_calls": turns * tool_calls_per_turn,
            "chat_messages": turns * 2,
            "live_tool_calls": LIVE_TOOL_CALLS,
            "live_turns": LIVE_TURNS,
        },
    }


def build_mock_app(dataset: dict[str, Any], ui_html_path: str | None = None):
    """Create the FastAPI app that serves the real UI and mock events."""
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect
    from fastapi.responses import HTMLResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles

    app = FastAPI()
    app.mount("/vendor", StaticFiles(directory=str(ASSETS / "vendor")), name="vendor")
    ui_source = Path(ui_html_path) if ui_html_path else ASSETS / "chat.html"
    history = dataset["history"]
    schedule = dataset["live_schedule"]
    live_state = {
        "delivered": 0,
        "total": len(schedule),
        "done": True,
        "running": False,
    }

    @app.get("/health")
    def health():
        """Liveness probe for the parent benchmark process."""
        return {"status": "ok"}

    @app.get("/")
    def index():
        """Serve the bundled chat shell with runtime configuration injected."""
        html = ui_source.read_text(encoding="utf-8")
        config_payload = {
            "max_visible_tool_calls": 3,
            "voice": {
                "voice_enabled": True,
                "stt_available": False,
                "tts_available": False,
                "voice_mode_on": False,
                "silence_timeout_ms": 2000,
                "silence_threshold_dbfs": -45,
                "max_recording_ms": 60000,
                "narration_reveal_timeout_ms": 30000,
                "continuous_conversation": True,
            },
            "auth_token": None,
            "version": "profile",
            "unleashed": False,
        }
        payload = json.dumps(config_payload).replace("</", "<\\/")
        script = f"<script>window.SYNA_CONFIG = {payload};</script>"
        return HTMLResponse(html.replace("</head>", script + "</head>"))

    @app.get("/api/sessions/{client_id}/chats")
    def chats(client_id: str):
        """Return one active session so the client can initialize."""
        return {
            "chats": [
                {"id": "profile-chat", "title": "Profile session", "active": True}
            ],
            "active_chat_id": "profile-chat",
        }

    @app.post("/api/sessions/{client_id}/tab/acquire")
    def tab_acquire(client_id: str):
        """Grant the tab lease to the profiling page."""
        return {"active": True}

    @app.get("/api/background/{client_id}/list")
    def background_list(client_id: str):
        """Report no background processes or subagents."""
        return {"processes": [], "subagents": []}

    @app.get("/api/settings")
    def settings():
        """Return minimal settings for reconnect probes."""
        return {}

    @app.get("/api/profile/status")
    def profile_status():
        """Report how many live events the server has delivered."""
        return JSONResponse(dict(live_state))

    @app.websocket("/ws/{client_id}")
    async def websocket_endpoint(websocket: WebSocket, client_id: str):
        """Replay the transcript and stream live events on request."""
        await websocket.accept()
        for event in history:
            await websocket.send_json(event)
        await websocket.send_json({"type": "history_done"})
        await websocket.send_json({"type": "ready"})
        stream_task: asyncio.Task | None = None
        try:
            while True:
                message = await websocket.receive_json()
                if message.get("type") == "__profile_stream__":
                    if stream_task and not stream_task.done():
                        stream_task.cancel()
                    live_state.update(
                        {
                            "delivered": 0,
                            "total": len(schedule),
                            "done": False,
                            "running": True,
                        }
                    )

                    async def stream_events() -> None:
                        """Deliver scheduled live events with realistic pacing."""
                        try:
                            for item in schedule:
                                await asyncio.sleep(item["delay_ms"] / 1000)
                                await websocket.send_json(item["event"])
                                live_state["delivered"] += 1
                        except Exception as exc:
                            live_state["error"] = str(exc)
                        finally:
                            live_state["running"] = False
                            live_state["done"] = True

                    stream_task = asyncio.create_task(stream_events())
        except WebSocketDisconnect:
            if stream_task and not stream_task.done():
                stream_task.cancel()

    return app


def serve_main(dataset_path: str, port: int, ui_html_path: str | None = None) -> None:
    """Run the mock backend in a subprocess."""
    import uvicorn

    dataset = json.loads(Path(dataset_path).read_text(encoding="utf-8"))
    app = build_mock_app(dataset, ui_html_path)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="error")


def find_free_port() -> int:
    """Reserve and return an unused local TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_server(base_url: str, timeout_s: float = 20.0) -> None:
    """Wait until the mock backend answers its health check."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base_url + "/health", timeout=1) as response:
                if response.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("Mock server did not start in time")


def get_metrics(cdp) -> dict[str, float]:
    """Read Chrome performance counters as a plain mapping."""
    result = cdp.send("Performance.getMetrics")["metrics"]
    return {item["name"]: item["value"] for item in result}


def metric_delta(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    """Return the difference for numeric performance counters."""
    keys = (
        "TaskDuration",
        "ScriptDuration",
        "ThreadTime",
        "LayoutDuration",
        "RecalcStyleDuration",
        "LayoutCount",
        "RecalcStyleCount",
        "JSHeapUsedSize",
        "Nodes",
        "JSEventListeners",
        "Documents",
    )
    return {
        key: round(after.get(key, 0) - before.get(key, 0), 6)
        for key in keys
        if key in after or key in before
    }


def parse_cpu_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Aggregate a V8 CPU profile into self time by function."""
    nodes = {node["id"]: node for node in profile["nodes"]}
    self_time_us: dict[tuple[str, int], int] = defaultdict(int)
    samples = profile.get("samples") or []
    deltas = profile.get("timeDeltas") or []
    for sample, delta in zip(samples, deltas):
        node = nodes.get(sample)
        if node is None:
            continue
        frame = node["callFrame"]
        name = frame.get("functionName") or "(anonymous)"
        self_time_us[(name, int(frame.get("lineNumber", 0)))] += int(delta or 0)
    idle_names = {"(idle)", "(root)"}
    active_us = sum(
        value for (name, _), value in self_time_us.items() if name not in idle_names
    )
    total_us = sum(self_time_us.values())
    top = sorted(
        (item for item in self_time_us.items() if item[0][0] not in idle_names),
        key=lambda item: item[1],
        reverse=True,
    )[:20]
    return {
        "total_seconds": round(total_us / 1e6, 4),
        "active_seconds": round(active_us / 1e6, 4),
        "top_functions": [
            {
                "function": name,
                "line": line,
                "seconds": round(value / 1e6, 4),
                "percent_active": round(value / active_us * 100, 2) if active_us else 0,
            }
            for (name, line), value in top
        ],
    }


def parse_trace(raw: str) -> dict[str, Any]:
    """Aggregate main-thread task and rendering events from a trace."""
    events = json.loads(raw).get("traceEvents", [])
    main_candidates: Counter[tuple[int, int]] = Counter()
    for event in events:
        if event.get("name") == "thread_name":
            args = event.get("args") or {}
            if args.get("name") == "CrRendererMain":
                main_candidates[(event.get("pid", 0), event.get("tid", 0))] += 1
    if not main_candidates:
        return {"main_thread_tasks": 0}
    script_activity: Counter[tuple[int, int]] = Counter()
    for event in events:
        if event.get("name") in ("FunctionCall", "FireAnimationFrame"):
            key = (event.get("pid", 0), event.get("tid", 0))
            if key in main_candidates:
                script_activity[key] += 1
    if script_activity:
        pid, tid = script_activity.most_common(1)[0][0]
    else:
        pid, tid = main_candidates.most_common(1)[0][0]
    totals: dict[str, float] = defaultdict(float)
    counts: Counter[str] = Counter()
    long_tasks = 0
    for event in events:
        if event.get("pid") != pid or event.get("tid") != tid:
            continue
        if event.get("ph") != "X":
            continue
        name = event.get("name", "")
        duration_us = float(event.get("dur", 0) or 0)
        totals[name] += duration_us
        counts[name] += 1
        if name == "RunTask" and duration_us > 50000:
            long_tasks += 1
    tracked = (
        "RunTask",
        "FireAnimationFrame",
        "FunctionCall",
        "EvaluateScript",
        "TimerFire",
        "EventDispatch",
        "UpdateLayoutTree",
        "Layout",
        "PrePaint",
        "Paint",
        "Layerize",
        "Commit",
        "Decode Image",
    )
    summary = {
        name: {
            "count": counts.get(name, 0),
            "seconds": round(totals.get(name, 0) / 1e6, 4),
        }
        for name in tracked
        if counts.get(name)
    }
    summary["long_tasks_over_50ms"] = long_tasks
    commit_times = sorted(
        float(event.get("ts", 0))
        for event in events
        if event.get("pid") == pid
        and event.get("tid") == tid
        and event.get("name") == "Commit"
        and event.get("ph") == "X"
    )
    main_times = [
        float(event.get("ts", 0))
        for event in events
        if event.get("pid") == pid and event.get("tid") == tid and event.get("ts")
    ]
    durations_ms = [(b - a) / 1000.0 for a, b in itertools.pairwise(commit_times)]
    sorted_intervals = sorted(durations_ms)
    trace_duration = (max(main_times) - min(main_times)) / 1e6 if main_times else 0.0

    def percentile(values: list[float], fraction: float) -> float:
        """Return a nearest-rank percentile from sorted values."""
        if not values:
            return 0.0
        index = min(len(values) - 1, max(0, int((len(values) - 1) * fraction)))
        return values[index]

    summary["frames"] = {
        "commits": len(commit_times),
        "trace_duration_s": round(trace_duration, 3),
        "fps": round(len(commit_times) / trace_duration, 2) if trace_duration else 0,
        "mean_interval_ms": round(sum(durations_ms) / len(durations_ms), 2)
        if durations_ms
        else 0,
        "p95_interval_ms": round(percentile(sorted_intervals, 0.95), 2),
        "max_interval_ms": round(percentile(sorted_intervals, 1.0), 2),
        "frames_over_33ms": sum(1 for value in durations_ms if value > 33.34),
        "frames_over_50ms": sum(1 for value in durations_ms if value > 50),
    }
    return summary


def collect_long_tasks(page) -> dict[str, Any]:
    """Read long-task and long-animation-frame observations from the page."""
    data = page.evaluate(
        """() => {
          const s = window.__profileState;
          const lt = s.longTasks || [];
          const loaf = s.loaf || [];
          return {
            long_tasks: lt.length,
            long_task_seconds: lt.reduce((a, e) => a + e.duration, 0) / 1000,
            long_task_max_ms: lt.reduce((a, e) => Math.max(a, e.duration), 0),
            loaf: loaf.length,
            loaf_max_ms: loaf.reduce((a, e) => Math.max(a, e.duration), 0),
            loaf_blocking_seconds: loaf.reduce((a, e) => a + (e.blockingDuration || 0), 0) / 1000,
          };
        }"""
    )
    return {
        key: round(value, 4) if isinstance(value, float) else value
        for key, value in data.items()
    }


def reset_observers(page) -> None:
    """Clear long-task observers before the measurement window."""
    page.evaluate("() => window.__profileResetObservers()")


def extract_frames(profile: dict[str, Any]) -> dict[str, Any]:
    """Return trace-derived frame pacing statistics."""
    return profile.get("trace", {}).get("frames", {})


def page_stats(page) -> dict[str, Any]:
    """Collect DOM and resource size details from the page."""
    return page.evaluate(
        """() => {
          const resources = performance.getEntriesByType("resource")
            .filter((entry) => !entry.name.includes("/api/"));
          const byType = {};
          for (const entry of resources) {
            const name = entry.name.split("/").pop() || entry.name;
            byType[name] = {
              transfer: entry.transferSize || 0,
              decoded: entry.decodedBodySize || 0,
            };
          }
          const html = performance.getEntriesByType("navigation")[0];
          return {
            dom_nodes: document.querySelectorAll("*").length,
            chat_children: document.getElementById("chat").children.length,
            bubbles: document.querySelectorAll(".bubble").length,
            tool_rows: document.querySelectorAll(".tool-row").length,
            resources: byType,
            html_transfer: html ? html.transferSize : 0,
            html_decoded: html ? html.decodedBodySize : 0,
            time_to_dom_content_loaded_ms: html ? html.domContentLoadedEventEnd : 0,
            time_to_load_ms: html ? html.loadEventEnd : 0,
          };
        }"""
    )


def start_profile(cdp) -> None:
    """Start V8 sampling and a timeline trace."""
    cdp.send("Profiler.enable")
    cdp.send("Profiler.setSamplingInterval", {"interval": 1000})
    cdp.send("Profiler.start")
    cdp.send(
        "Tracing.start",
        {
            "categories": (
                "devtools.timeline,"
                "disabled-by-default-devtools.timeline,"
                "disabled-by-default-devtools.timeline.frame,"
                "blink.user_timing"
            ),
            "transferMode": "ReturnAsStream",
        },
    )


def stop_profile(cdp, page, artifacts: dict[str, Path] | None) -> dict[str, Any]:
    """Stop profiling and return parsed CPU and trace summaries."""
    profile = cdp.send("Profiler.stop")["profile"]
    done: list[dict[str, Any]] = []
    cdp.on("Tracing.tracingComplete", lambda event: done.append(event))
    cdp.send("Tracing.end")
    deadline = time.time() + 30
    while not done and time.time() < deadline:
        page.wait_for_timeout(50)
    if not done:
        raise RuntimeError("Timing trace did not complete")
    stream = done[0].get("stream")
    chunks: list[str] = []
    while True:
        part = cdp.send("IO.read", {"handle": stream, "size": 5_000_000})
        chunks.append(part["data"])
        if part.get("eof"):
            break
    raw = "".join(chunks)
    if artifacts is not None:
        artifacts["cpuprofile"].parent.mkdir(parents=True, exist_ok=True)
        artifacts["cpuprofile"].write_text(json.dumps(profile), encoding="utf-8")
        artifacts["trace"].write_text(raw, encoding="utf-8")
    return {"cpu_profile": parse_cpu_profile(profile), "trace": parse_trace(raw)}


def wait_for_history(page, dataset: dict[str, Any], timeout_ms: int = 90000) -> None:
    """Wait until the full history has been inserted and replay has ended."""
    expected_tool_rows = dataset["stats"]["tool_calls"]
    expected_bubbles = dataset["stats"]["chat_messages"]
    page.wait_for_function(
        """({ toolRows, bubbles }) => {
          const chat = document.getElementById("chat");
          return chat && !chat.classList.contains("replaying") &&
            document.querySelectorAll(".bubble").length >= bubbles &&
            document.querySelectorAll(".tool-row").length >= toolRows;
        }""",
        arg={"toolRows": expected_tool_rows, "bubbles": expected_bubbles},
        timeout=timeout_ms,
    )
    page.wait_for_timeout(400)


def open_page(browser, base_url: str, variant: dict[str, Any]):
    """Open a fresh phone-emulated page for one variant."""
    context_kwargs: dict[str, Any] = {
        "viewport": VIEWPORT,
        "device_scale_factor": DEVICE_SCALE_FACTOR,
        "is_mobile": True,
        "has_touch": True,
        "user_agent": USER_AGENT,
    }
    if variant.get("reduced_motion"):
        context_kwargs["reduced_motion"] = "reduce"
    context = browser.new_context(**context_kwargs)
    page = context.new_page()
    page.add_init_script(INIT_SCRIPT)
    if variant.get("pause_ambient"):
        page.add_init_script(
            "(() => {"
            "const original = window.requestAnimationFrame.bind(window);"
            "window.requestAnimationFrame = (callback) => {"
            "if (callback && callback.name === 'frame') return 0;"
            "return original(callback);"
            "};"
            "})();"
        )
    if variant.get("no_waapi"):
        page.add_init_script(
            "(() => {"
            "Element.prototype.animate = function () {"
            "const anim = {"
            "finished: Promise.resolve(),"
            "cancel() {},"
            "finish() {},"
            "_finish: null,"
            "set onfinish(fn) { anim._finish = fn; setTimeout(fn, 0); },"
            "get onfinish() { return anim._finish; },"
            "set oncancel(fn) {},"
            "get oncancel() { return null; },"
            "};"
            "return anim;"
            "};"
            "})();"
        )
    if variant.get("css"):
        page.add_init_script(
            "document.addEventListener('DOMContentLoaded', () => {"
            "const style = document.createElement('style');"
            f"style.textContent = {json.dumps(variant['css'])};"
            "document.head.appendChild(style);"
            "});"
        )
    cdp = context.new_cdp_session(page)
    cdp.send("Performance.enable")
    cdp.send("Emulation.setCPUThrottlingRate", {"rate": CPU_THROTTLE_RATE})
    return context, page, cdp


def scenario_replay(
    browser,
    base_url: str,
    dataset: dict[str, Any],
    variant: dict[str, Any],
    artifacts_dir: Path | None,
):
    """Measure initial load and full transcript replay."""
    context, page, cdp = open_page(browser, base_url, variant)
    try:
        start_profile(cdp)
        started = time.perf_counter()
        before = get_metrics(cdp)
        page.goto(base_url + "/", wait_until="domcontentloaded", timeout=30000)
        wait_for_history(page, dataset)
        after = get_metrics(cdp)
        wall = time.perf_counter() - started
        step_metrics = metric_delta(before, after)
        long_tasks = collect_long_tasks(page)
        stats = page_stats(page)
        artifacts = (
            {
                "cpuprofile": artifacts_dir / "replay.cpuprofile",
                "trace": artifacts_dir / "replay.trace.json",
            }
            if artifacts_dir
            else None
        )
        profile = stop_profile(cdp, page, artifacts)
        return {
            "wall_seconds": round(wall, 3),
            "metrics": step_metrics,
            "frames": extract_frames(profile),
            "long_tasks": long_tasks,
            "page_stats": stats,
            **profile,
        }
    finally:
        context.close()


def load_and_settle(
    browser, base_url: str, dataset: dict[str, Any], variant: dict[str, Any]
):
    """Open a page, load the full transcript, and leave it at the bottom."""
    context, page, cdp = open_page(browser, base_url, variant)
    page.goto(base_url + "/", wait_until="domcontentloaded", timeout=30000)
    wait_for_history(page, dataset)
    page.evaluate(
        "() => { const chat = document.getElementById('chat'); chat.scrollTop = chat.scrollHeight; }"
    )
    page.wait_for_timeout(250)
    return context, page, cdp


def scenario_idle(
    browser,
    base_url: str,
    dataset: dict[str, Any],
    variant: dict[str, Any],
    artifacts_dir: Path | None,
):
    """Measure a visible, settled chat for eight seconds while idle."""
    context, page, cdp = load_and_settle(browser, base_url, dataset, variant)
    try:
        reset_observers(page)
        started = time.perf_counter()
        before = get_metrics(cdp)
        start_profile(cdp)
        page.wait_for_timeout(8000)
        after = get_metrics(cdp)
        wall = time.perf_counter() - started
        long_tasks = collect_long_tasks(page)
        artifacts = (
            {
                "cpuprofile": artifacts_dir / "idle.cpuprofile",
                "trace": artifacts_dir / "idle.trace.json",
            }
            if artifacts_dir
            else None
        )
        profile = stop_profile(cdp, page, artifacts)
        return {
            "wall_seconds": round(wall, 3),
            "metrics": metric_delta(before, after),
            "frames": extract_frames(profile),
            "long_tasks": long_tasks,
            "page_stats": page_stats(page),
            **profile,
        }
    finally:
        context.close()


def wait_for_live_done(base_url: str, timeout_s: float = 90.0) -> None:
    """Wait until the mock server has delivered every live event."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        with urllib.request.urlopen(
            base_url + "/api/profile/status", timeout=2
        ) as response:
            status = json.loads(response.read().decode("utf-8"))
        if status.get("done") and status.get("delivered") == status.get("total"):
            return
        time.sleep(0.05)
    raise RuntimeError("Live event stream did not finish in time")


def scenario_live(
    browser,
    base_url: str,
    dataset: dict[str, Any],
    variant: dict[str, Any],
    artifacts_dir: Path | None,
    sound: bool = True,
):
    """Measure live events streaming into a chat with a large existing history."""
    context, page, cdp = load_and_settle(browser, base_url, dataset, variant)
    try:
        if sound:
            page.click("#input")
        else:
            page.evaluate("() => localStorage.setItem('syna-sound', 'off')")
        page.evaluate(
            "() => { const chat = document.getElementById('chat'); chat.scrollTop = chat.scrollHeight; }"
        )
        page.wait_for_timeout(200)
        reset_observers(page)
        before = get_metrics(cdp)
        start_profile(cdp)
        started = time.perf_counter()
        page.evaluate("() => ws.send(JSON.stringify({type: '__profile_stream__'}))")
        wait_for_live_done(base_url)
        page.wait_for_timeout(750)
        wall = time.perf_counter() - started
        after = get_metrics(cdp)
        long_tasks = collect_long_tasks(page)
        artifacts = (
            {
                "cpuprofile": artifacts_dir / "live.cpuprofile",
                "trace": artifacts_dir / "live.trace.json",
            }
            if artifacts_dir
            else None
        )
        profile = stop_profile(cdp, page, artifacts)
        return {
            "wall_seconds": round(wall, 3),
            "metrics": metric_delta(before, after),
            "frames": extract_frames(profile),
            "long_tasks": long_tasks,
            "page_stats": page_stats(page),
            **profile,
        }
    finally:
        context.close()


def scenario_scroll(
    browser,
    base_url: str,
    dataset: dict[str, Any],
    variant: dict[str, Any],
    artifacts_dir: Path | None,
):
    """Measure continuous touch-style scrolling through the large transcript."""
    context, page, cdp = load_and_settle(browser, base_url, dataset, variant)
    try:
        page.evaluate(
            "() => { const chat = document.getElementById('chat'); chat.scrollTop = chat.scrollHeight; }"
        )
        page.wait_for_timeout(200)
        reset_observers(page)
        before = get_metrics(cdp)
        start_profile(cdp)
        started = time.perf_counter()
        scroll_position = page.evaluate(
            """() => new Promise((resolve) => {
              const chat = document.getElementById("chat");
              chat.scrollTop = chat.scrollHeight;
              chat.dispatchEvent(new Event("touchstart", { bubbles: true }));
              const maxSteps = 240;
              const start = performance.now();
              let steps = 0;
              const step = () => {
                if (steps >= maxSteps) {
                  chat.dispatchEvent(new Event("touchend", { bubbles: true }));
                  resolve({
                    steps,
                    elapsed_ms: performance.now() - start,
                    scrollTop: chat.scrollTop,
                    scrollHeight: chat.scrollHeight,
                  });
                  return;
                }
                chat.dispatchEvent(new Event("touchmove", { bubbles: true }));
                chat.scrollTop = Math.max(0, chat.scrollTop - 140);
                steps += 1;
                requestAnimationFrame(step);
              };
              requestAnimationFrame(step);
            })"""
        )
        wall = time.perf_counter() - started
        after = get_metrics(cdp)
        long_tasks = collect_long_tasks(page)
        artifacts = (
            {
                "cpuprofile": artifacts_dir / "scroll.cpuprofile",
                "trace": artifacts_dir / "scroll.trace.json",
            }
            if artifacts_dir
            else None
        )
        profile = stop_profile(cdp, page, artifacts)
        return {
            "wall_seconds": round(wall, 3),
            "metrics": metric_delta(before, after),
            "frames": extract_frames(profile),
            "long_tasks": long_tasks,
            "scroll_position": scroll_position,
            "page_stats": page_stats(page),
            **profile,
        }
    finally:
        context.close()


def find_chromium_executable() -> str | None:
    """Return a Chromium executable path when Playwright's version is absent."""
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright",
    ]
    for base in candidates:
        if not base.exists():
            continue
        versions = sorted(base.glob("chromium-*"), reverse=True)
        for version in versions:
            for name in (
                "chrome-win64/chrome.exe",
                "chrome-linux/chrome",
                "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
            ):
                candidate = version / name
                if candidate.exists():
                    return str(candidate)
    return None


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    """Run the requested scenarios and variants and return the result bundle."""
    from playwright.sync_api import sync_playwright

    dataset = build_dataset(
        seed=args.seed,
        turns=args.turns,
        tool_calls_per_turn=args.tool_calls_per_turn,
    )
    dataset_path = Path(args.dataset_cache) if args.dataset_cache else None
    if dataset_path is not None:
        dataset_path.parent.mkdir(parents=True, exist_ok=True)
        dataset_path.write_text(json.dumps(dataset), encoding="utf-8")
    else:
        dataset_path = Path(os.environ.get("TEMP", ".")) / "syna_profile_dataset.json"
        dataset_path.write_text(json.dumps(dataset), encoding="utf-8")
    port = find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    serve_command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--serve",
        str(dataset_path),
        "--port",
        str(port),
    ]
    if args.ui_html:
        serve_command.extend(["--ui-html", str(Path(args.ui_html).resolve())])
    server = subprocess.Popen(
        serve_command,
        cwd=str(ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    results: dict[str, Any] = {
        "meta": {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "label": args.label,
            "commit": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
            ).strip(),
            "git_dirty": bool(
                subprocess.check_output(
                    ["git", "status", "--porcelain"], cwd=ROOT, text=True
                ).strip()
            ),
            "viewport": VIEWPORT,
            "device_scale_factor": DEVICE_SCALE_FACTOR,
            "cpu_throttle_rate": CPU_THROTTLE_RATE,
            "dataset": dataset["stats"],
            "scenarios": args.scenarios,
            "variants": args.variants,
            "sound": not args.no_sound,
        },
        "runs": [],
    }
    try:
        wait_for_server(base_url)
        executable = args.chromium or find_chromium_executable()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                executable_path=executable,
                args=["--disable-gpu-sandbox"],
            )
            try:
                for scenario in args.scenarios:
                    for variant_name in args.variants:
                        variant = VARIANTS[variant_name]
                        condition = f"{scenario}:{variant_name}"
                        print(f"[profile] {condition}", flush=True)
                        artifacts_dir = (
                            Path(args.artifacts_dir)
                            / args.label
                            / variant_name
                            / scenario
                            if args.artifacts_dir
                            else None
                        )
                        if scenario == "replay":
                            result = scenario_replay(
                                browser, base_url, dataset, variant, artifacts_dir
                            )
                        elif scenario == "idle":
                            result = scenario_idle(
                                browser, base_url, dataset, variant, artifacts_dir
                            )
                        elif scenario == "live":
                            result = scenario_live(
                                browser,
                                base_url,
                                dataset,
                                variant,
                                artifacts_dir,
                                sound=not args.no_sound,
                            )
                        elif scenario == "scroll":
                            result = scenario_scroll(
                                browser, base_url, dataset, variant, artifacts_dir
                            )
                        else:
                            raise ValueError(f"Unknown scenario: {scenario}")
                        result.update({"scenario": scenario, "variant": variant_name})
                        results["runs"].append(result)
                        summary = {
                            "wall": result["wall_seconds"],
                            "task": result["metrics"].get("TaskDuration", 0),
                            "script": result["metrics"].get("ScriptDuration", 0),
                            "long_tasks": result["long_tasks"].get("long_tasks", 0),
                            "fps": result["frames"].get("fps", 0),
                        }
                        print(f"[profile]   {summary}", flush=True)
            finally:
                browser.close()
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
    return results


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse benchmark command-line options."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", help="Internal mode: run the mock backend.")
    parser.add_argument("--port", type=int, help="Port for internal serve mode.")
    parser.add_argument(
        "--ui-html",
        help="Optional alternate UI HTML file (for baseline comparisons).",
    )
    parser.add_argument(
        "--label", default="run", help="Label stored in result metadata."
    )
    parser.add_argument("--out", help="Write the result bundle JSON to this path.")
    parser.add_argument(
        "--scenarios",
        default="replay,idle,live,scroll",
        help="Comma-separated scenarios: replay,idle,live,scroll.",
    )
    parser.add_argument(
        "--variants",
        default="current",
        help="Comma-separated variant names from VARIANTS.",
    )
    parser.add_argument("--seed", type=int, default=20261223)
    parser.add_argument("--turns", type=int, default=DEFAULT_TURNS)
    parser.add_argument(
        "--tool-calls-per-turn", type=int, default=DEFAULT_TOOL_CALLS_PER_TURN
    )
    parser.add_argument(
        "--dataset-cache", help="Optional path to cache generated dataset JSON."
    )
    parser.add_argument(
        "--artifacts-dir", help="Directory for raw CPU profiles and traces."
    )
    parser.add_argument("--chromium", help="Explicit Chromium executable path.")
    parser.add_argument(
        "--no-sound", action="store_true", help="Disable sound in live scenario."
    )
    args = parser.parse_args(argv)
    args.scenarios = [
        item.strip() for item in args.scenarios.split(",") if item.strip()
    ]
    args.variants = [item.strip() for item in args.variants.split(",") if item.strip()]
    for name in args.variants:
        if name not in VARIANTS:
            raise SystemExit(f"Unknown variant: {name}")
    return args


def main(argv: list[str] | None = None) -> None:
    """Run the mock server or the profiling benchmark."""
    args = parse_args(argv or sys.argv[1:])
    if args.serve:
        if not args.port:
            raise SystemExit("--port is required with --serve")
        serve_main(args.serve, args.port, args.ui_html)
        return
    results = run_benchmark(args)
    output = json.dumps(results, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output, encoding="utf-8")
        print(f"[profile] wrote {out_path}", flush=True)
    else:
        print(output)


if __name__ == "__main__":
    main()
