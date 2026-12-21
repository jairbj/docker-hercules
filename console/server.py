#!/usr/bin/env python3
"""Web console and HTTP API for the Hercules operator console and 3270 device."""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tn3270 import Tn3270Session

STATIC_DIR = Path(__file__).resolve().parent / "static"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b].*?\x07|\x1b.")
MAX_OUTPUT = 512_000
TS_RE = re.compile(r"^\d{2}:\d{2}:\d{2}\s+")


def find_config() -> str | None:
    env = os.environ.get("HERCULES_CNF")
    candidates = [
        env,
        "hercules.cnf",
        "/home/hercules/hercules.cnf",
        "/etc/hercules/hercules.cnf",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def default_hercules_argv() -> list[str]:
    binary = os.environ.get("HERCULES_BIN", "herclin")
    cfg = find_config()
    argv = [binary]
    if cfg:
        argv += ["-f", cfg]
    extra = os.environ.get("HERCULES_ARGS", "").strip()
    if extra:
        argv += extra.split()
    return argv


class HerculesConsole:
    """Owns the Hercules process pipes so the operator console stays available.

    herclin accepts panel commands on a pipe, but ignores them when stdin is a
    TTY. stdout is line-buffered with stdbuf so the web console stays live.
    """

    def __init__(self, argv: list[str]):
        self.argv = argv
        self.output = ""
        self.offset = 0
        self.generation = 0
        self.running = False
        self.exit_code: int | None = None
        self.pid: int | None = None
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._raw = ""
        self._logged_keys: set[str] = set()
        self._frame_key: str | None = None
        self._stable_lines: dict[str, str] = {}

    def start(self) -> None:
        launch = list(self.argv)
        if shutil.which("stdbuf"):
            launch = ["stdbuf", "-oL", "-eL", *launch]
        self._proc = subprocess.Popen(
            launch,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        self.pid = self._proc.pid
        self.running = True
        self._thread = threading.Thread(target=self._read_loop, name="hercules-stdout", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(b"quit\n")
                    proc.stdin.flush()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        if proc:
            self.exit_code = proc.poll()
        self.running = False

    def send_command(self, command: str) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or not self.running:
            raise RuntimeError("Hercules console is not running")
        line = command.rstrip("\r\n")
        proc.stdin.write((line + "\n").encode("utf-8", errors="replace"))
        proc.stdin.flush()

    def snapshot(self, since: int | None = None) -> dict:
        with self._lock:
            text = self.output
            offset = self.offset
            generation = self.generation
        # Panel frames replace the whole console view, so a since cursor into an
        # older frame is not meaningful. Return the current frame instead.
        if since is None or since < 0 or since != offset:
            chunk = text
        else:
            chunk = ""
        return {
            "running": self.running,
            "pid": self.pid,
            "exit_code": self.exit_code,
            "argv": self.argv,
            "offset": offset,
            "generation": generation,
            "text": chunk if since is not None else text,
            "output": text,
        }

    def _append(self, chunk: str) -> None:
        clean = ANSI_RE.sub("", chunk).replace("\r\n", "\n").replace("\r", "\n")
        if not clean:
            return
        with self._lock:
            self._raw += clean
            frame = self._stabilize(self._latest_frame(self._raw))
            if self._should_publish(frame):
                self.output = frame[-MAX_OUTPUT:]
                self.offset += 1
                self.generation += 1
                self._emit_new_lines(frame)
            if len(self._raw) > MAX_OUTPUT * 2:
                self._raw = self._latest_frame(self._raw)

    def _should_publish(self, frame: str) -> bool:
        if frame == self.output:
            return False
        if not self.output:
            return True
        prev_lines = [self._line_key(line) for line in self.output.splitlines() if self._line_key(line)]
        new_lines = [self._line_key(line) for line in frame.splitlines() if self._line_key(line)]
        if not prev_lines or not new_lines:
            return True
        # A panel redraw starts over at the first line. Keep showing the last
        # complete view until the redraw has caught up to the previous tail.
        if new_lines[0] == prev_lines[0] and prev_lines[-1] not in new_lines and len(new_lines) < len(prev_lines):
            return False
        return True

    def _line_key(self, line: str) -> str:
        return TS_RE.sub("", line).strip()

    def _latest_frame(self, raw: str) -> str:
        lines = raw.splitlines()
        if self._frame_key is None:
            for line in lines:
                key = self._line_key(line)
                if key:
                    self._frame_key = key
                    break
        if not self._frame_key:
            return raw
        start = 0
        found = False
        for i, line in enumerate(lines):
            if self._line_key(line) == self._frame_key:
                start = i
                found = True
        if not found:
            return raw
        frame = "\n".join(lines[start:])
        if raw.endswith("\n"):
            frame += "\n"
        return frame

    def _stabilize(self, frame: str) -> str:
        # Keep the first timestamp seen for each console line so panel redraws
        # do not rewrite the whole clock every refresh.
        out = []
        seen: dict[str, int] = {}
        for line in frame.splitlines():
            key = self._line_key(line)
            n = seen.get(key, 0)
            seen[key] = n + 1
            stamp_key = f"{n}:{key}"
            if stamp_key not in self._stable_lines:
                self._stable_lines[stamp_key] = line
            out.append(self._stable_lines[stamp_key])
        text = "\n".join(out)
        if frame.endswith("\n"):
            text += "\n"
        return text

    def _emit_new_lines(self, frame: str) -> None:
        fresh = []
        for line in frame.splitlines():
            key = TS_RE.sub("", line)
            if key and key not in self._logged_keys:
                self._logged_keys.add(key)
                fresh.append(line)
        if fresh:
            sys.stdout.write("\n".join(fresh) + "\n")
            sys.stdout.flush()

    def _read_loop(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        fd = proc.stdout.fileno()
        while not self._stop.is_set():
            ready, _, _ = select.select([fd], [], [], 0.25)
            if fd in ready:
                data = os.read(fd, 4096)
                if not data:
                    break
                self._append(data.decode("utf-8", errors="replace"))
            if proc.poll() is not None:
                while True:
                    ready, _, _ = select.select([fd], [], [], 0)
                    if fd not in ready:
                        break
                    data = os.read(fd, 4096)
                    if not data:
                        break
                    self._append(data.decode("utf-8", errors="replace"))
                break
        self.exit_code = proc.poll()
        self.running = False


class ConsoleState:
    def __init__(self, hercules: HerculesConsole, tn3270: Tn3270Session):
        self.hercules = hercules
        self.tn3270 = tn3270
        self.started_at = time.time()


STATE: ConsoleState | None = None


def json_bytes(payload: dict, status: int = 200) -> tuple[int, bytes, str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return status, body, "application/json; charset=utf-8"


def read_json(handler: BaseHTTPRequestHandler) -> dict:
    length = int(handler.headers.get("Content-Length") or 0)
    raw = handler.rfile.read(length) if length else b"{}"
    if not raw:
        return {}
    ctype = handler.headers.get("Content-Type", "")
    if "application/json" in ctype or raw[:1] in (b"{", b"["):
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict):
            return data
        raise ValueError("JSON body must be an object")
    text = raw.decode("utf-8")
    return {"command": text}


class Handler(BaseHTTPRequestHandler):
    server_version = "HerculesConsole/1.0"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        assert STATE is not None
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            return self._serve_static("index.html", "text/html; charset=utf-8")
        if path.startswith("/static/"):
            return self._serve_static(path[len("/static/"):], None)
        if path in ("/app.js", "/style.css"):
            return self._serve_static(path.lstrip("/"), None)

        try:
            if path == "/api/status":
                herc = STATE.hercules.snapshot()
                tn = STATE.tn3270.status()
                status, body, ctype = json_bytes({
                    "ok": True,
                    "uptime_seconds": round(time.time() - STATE.started_at, 1),
                    "hercules": {
                        "running": herc["running"],
                        "pid": herc["pid"],
                        "exit_code": herc["exit_code"],
                        "argv": herc["argv"],
                        "offset": herc["offset"],
                    },
                    "tn3270": {
                        "connected": tn["connected"],
                        "negotiated": tn["negotiated"],
                        "host": tn["host"],
                        "port": tn["port"],
                        "device": tn["device"],
                        "connect_count": tn["connect_count"],
                        "persistent": True,
                        "last_error": tn["last_error"],
                    },
                })
                return self._send(status, body, ctype)

            if path == "/api/hercules/output":
                since = qs.get("since", [None])[0]
                snap = STATE.hercules.snapshot(int(since) if since is not None else None)
                status, body, ctype = json_bytes(snap)
                return self._send(status, body, ctype)

            if path in ("/api/3270/screen", "/api/tn3270/screen"):
                status, body, ctype = json_bytes(STATE.tn3270.status())
                return self._send(status, body, ctype)
        except Exception as exc:
            status, body, ctype = json_bytes({"ok": False, "error": str(exc)}, 500)
            return self._send(status, body, ctype)

        self._send(404, b'{"ok":false,"error":"not found"}', "application/json")

    def do_POST(self) -> None:  # noqa: N802
        assert STATE is not None
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            payload = read_json(self)
        except Exception as exc:
            status, body, ctype = json_bytes({"ok": False, "error": f"invalid body: {exc}"}, 400)
            return self._send(status, body, ctype)

        try:
            if path == "/api/hercules/command":
                command = str(payload.get("command") or payload.get("text") or "")
                if not command.strip():
                    raise ValueError("command is required")
                STATE.hercules.send_command(command)
                status, body, ctype = json_bytes({"ok": True, "command": command})
                return self._send(status, body, ctype)

            if path in ("/api/3270/command", "/api/tn3270/command"):
                if payload.get("aid") and not payload.get("command") and not payload.get("text"):
                    result = STATE.tn3270.send_aid(str(payload["aid"]))
                elif "row" in payload and "col" in payload and not payload.get("command") and not payload.get("text"):
                    result = STATE.tn3270.set_cursor(int(payload["row"]), int(payload["col"]))
                else:
                    text = str(payload.get("command") or payload.get("text") or "")
                    enter = bool(payload.get("enter", True))
                    if payload.get("aid"):
                        if text:
                            STATE.tn3270.type_text(text)
                        result = STATE.tn3270.send_aid(str(payload["aid"]))
                    else:
                        result = STATE.tn3270.send_command(text, enter=enter)
                result["ok"] = True
                status, body, ctype = json_bytes(result)
                return self._send(status, body, ctype)

            if path in ("/api/3270/keys", "/api/tn3270/keys"):
                if "text" in payload:
                    STATE.tn3270.type_text(str(payload["text"]))
                if "aid" in payload:
                    result = STATE.tn3270.send_aid(str(payload["aid"]))
                else:
                    result = STATE.tn3270.status()
                result["ok"] = True
                status, body, ctype = json_bytes(result)
                return self._send(status, body, ctype)
        except Exception as exc:
            status, body, ctype = json_bytes({"ok": False, "error": str(exc)}, 400)
            return self._send(status, body, ctype)

        self._send(404, b'{"ok":false,"error":"not found"}', "application/json")

    def _serve_static(self, name: str, content_type: str | None) -> None:
        safe = Path(name).name
        path = STATIC_DIR / safe
        if not path.is_file():
            self._send(404, b"not found", "text/plain")
            return
        data = path.read_bytes()
        if content_type is None:
            content_type = {
                ".html": "text/html; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".svg": "image/svg+xml",
            }.get(path.suffix, "application/octet-stream")
        self._send(200, data, content_type)


def wait_for_port(host: str, port: int, timeout: float = 30.0) -> bool:
    import socket
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hercules web console")
    parser.add_argument("--host", default=os.environ.get("CONSOLE_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CONSOLE_PORT", "8080")))
    parser.add_argument("--tn3270-host", default=os.environ.get("TN3270_HOST", "127.0.0.1"))
    parser.add_argument("--tn3270-port", type=int, default=int(os.environ.get("TN3270_PORT", "3270")))
    parser.add_argument("--tn3270-device", default=os.environ.get("TN3270_DEVICE", "001F"))
    parser.add_argument("--no-hercules", action="store_true", help="Do not spawn Hercules; attach to an existing instance")
    parser.add_argument("hercules_argv", nargs=argparse.REMAINDER)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    global STATE
    args = parse_args(argv if argv is not None else sys.argv[1:])
    herc_argv = list(args.hercules_argv)
    if herc_argv and herc_argv[0] == "--":
        herc_argv = herc_argv[1:]
    if not herc_argv:
        herc_argv = default_hercules_argv()

    hercules = HerculesConsole(herc_argv)
    tn3270 = Tn3270Session(
        host=args.tn3270_host,
        port=args.tn3270_port,
        device=args.tn3270_device,
    )
    STATE = ConsoleState(hercules, tn3270)

    if not args.no_hercules:
        hercules.start()
        wait_for_port(args.tn3270_host, args.tn3270_port, timeout=20)
    tn3270.start()

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Hercules web console listening on http://{args.host}:{args.port}", flush=True)

    def shutdown(signum, _frame):
        tn3270.stop()
        hercules.stop()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    def watch_hercules():
        while hercules.running and not args.no_hercules:
            time.sleep(0.5)
        if not args.no_hercules:
            shutdown(signal.SIGTERM, None)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    if not args.no_hercules:
        threading.Thread(target=watch_hercules, name="watch-hercules", daemon=True).start()

    try:
        httpd.serve_forever()
    finally:
        tn3270.stop()
        hercules.stop()
        httpd.server_close()

    if hercules.exit_code not in (None, 0) and not args.no_hercules:
        return hercules.exit_code or 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
