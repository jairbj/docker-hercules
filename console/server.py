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
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tn3270 import Tn3270Session

STATIC_DIR = Path(__file__).resolve().parent / "static"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b].*?\x07|\x1b.")
MAX_LINES = 2000
MSGID_RE = re.compile(r"HHC\d{5}[IWEASD]")
HEXDUMP_RE = re.compile(r"^[0-9A-Fa-f]{6,}(?:\s|$)")
LOG_SWITCH_RE = re.compile(r"log switched to (\S+)", re.IGNORECASE)
TIMESTAMP_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}[ T])?\d{2}:\d{2}:\d{2}(?:\.\d+)?\s+")
REPEAT_SUFFIX_RE = re.compile(r"\s+\(repeated \d+ times\)$")


def message_body(line: str) -> str:
    """Message text without the log timestamp or an in-place repeat count."""
    return REPEAT_SUFFIX_RE.sub("", TIMESTAMP_RE.sub("", line.strip(), count=1))


class LineGate:
    """Show a message id immediately, then collapse a per-second flood."""

    def __init__(self, per_sec: int = 2):
        self.per_sec = per_sec
        self.state: dict[str, list] = {}

    def feed(self, line: str, now: float) -> tuple[str | None, str | None]:
        key = self._key(line)
        slot = self.state.get(key)
        if slot is None or now - slot[0] >= 1.0:
            note = f"{key} repeated {slot[2]} times" if slot and slot[2] else None
            self.state[key] = [now, 1, 0]
            return line, note
        slot[1] += 1
        if slot[1] <= self.per_sec:
            return line, None
        slot[2] += 1
        return None, None

    @staticmethod
    def _key(line: str) -> str:
        match = MSGID_RE.search(line)
        if match:
            return match.group(0)
        stripped = line.strip()
        if HEXDUMP_RE.match(stripped):
            return "hexdump"
        return "line:" + stripped[:48]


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
        self._log_thread: threading.Thread | None = None
        self._log_path: str | None = None
        self._lines: deque[str] = deque(maxlen=MAX_LINES)
        self._dirty = False
        self._stdout_buf = ""
        self._gate = LineGate()
        self._repeat_stamp = 0.0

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

    def snapshot(self, since: int | None = None, generation: int | None = None) -> dict:
        with self._lock:
            if self._dirty:
                self.output = "\n".join(self._lines)
                if self.output:
                    self.output += "\n"
                self._dirty = False
            unchanged = generation is not None and generation == self.generation
            if unchanged or (since is not None and since == self.offset):
                text = ""
            else:
                text = self.output
            return {
                "running": self.running,
                "pid": self.pid,
                "exit_code": self.exit_code,
                "argv": self.argv,
                "offset": self.offset,
                "generation": self.generation,
                "unchanged": unchanged,
                "log_path": self._log_path,
                "text": text,
                "output": text,
            }

    def follow_log(self, path: str) -> None:
        with self._lock:
            self._arm_log_locked(path)

    def _arm_log_locked(self, path: str) -> None:
        if not path or path == self._log_path:
            return
        self._log_path = path
        self._push_locked(f"--- following {path} ---")
        if self._log_thread is None:
            self._log_thread = threading.Thread(target=self._tail_loop, name="hercules-log", daemon=True)
            self._log_thread.start()

    def _push_locked(self, line: str, echo: bool = True) -> None:
        self._lines.append(line)
        self._dirty = True
        self.offset += 1
        self.generation += 1
        if echo:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def _note_locked(self, note: str) -> None:
        key, _, _rest = note.partition(" repeated ")
        prefix = key + " repeated "
        for index in range(len(self._lines) - 1, -1, -1):
            if self._lines[index].startswith(prefix):
                if self._lines[index] != note:
                    self._lines[index] = note
                    self._dirty = True
                    self.generation += 1
                return
        self._push_locked(note, echo=False)

    def _absorb_duplicate_locked(self, line: str) -> bool:
        """Keep one row when Hercules writes the same message again.

        The log on a running system replays the startup banner continuously.
        Appending each copy makes the operator console look like it is looping.
        """
        body = message_body(line)
        if not body:
            return False
        for index in range(len(self._lines) - 1, -1, -1):
            current = self._lines[index]
            if message_body(current) != body:
                continue
            match = re.search(r"\(repeated (\d+) times\)$", current)
            count = int(match.group(1)) + 1 if match else 2
            updated = f"{REPEAT_SUFFIX_RE.sub('', current)}  (repeated {count} times)"
            if updated == current:
                return True
            self._lines[index] = updated
            self._dirty = True
            now = time.monotonic()
            if now - self._repeat_stamp >= 1.0:
                self.generation += 1
                self._repeat_stamp = now
            return True
        return False

    def _append_line(self, line: str, source: str) -> None:
        line = line.strip("\r\n")
        if not line:
            return
        # The log is written by many threads and is full of torn hex dumps.
        # Operator messages always carry an HHC id.
        if source == "log" and "HHC" not in line and not line.startswith("---"):
            return
        with self._lock:
            if source == "stdout" and self._log_path:
                return
            if self._absorb_duplicate_locked(line):
                return
            show, note = self._gate.feed(line, time.monotonic())
            if note:
                self._note_locked(note)
            if show:
                self._push_locked(show)
            if source == "stdout":
                match = LOG_SWITCH_RE.search(line)
                if match:
                    self._arm_log_locked(match.group(1))

    def _ingest_stdout(self, chunk: str) -> None:
        clean = ANSI_RE.sub("", chunk).replace("\r\n", "\n").replace("\r", "\n")
        if not clean:
            return
        buf = self._stdout_buf + clean
        parts = buf.split("\n")
        self._stdout_buf = parts.pop()
        for line in parts:
            self._append_line(line, "stdout")

    def _tail_loop(self) -> None:
        path = None
        while not self._stop.is_set():
            with self._lock:
                path = self._log_path
            if not path:
                time.sleep(0.2)
                continue
            try:
                self._tail_file(path)
            except OSError as exc:
                sys.stderr.write(f"hercules log {path}: {exc}\n")
                time.sleep(1.0)

    def _tail_file(self, path: str) -> None:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 262_144))
            if size > 262_144:
                handle.readline()
            pending = ""
            while not self._stop.is_set():
                with self._lock:
                    if self._log_path != path:
                        return
                chunk = handle.readline()
                if not chunk:
                    try:
                        current = os.path.getsize(path)
                    except OSError:
                        return
                    if current < handle.tell():
                        return
                    time.sleep(0.15)
                    continue
                if not chunk.endswith("\n"):
                    pending += chunk
                    time.sleep(0.05)
                    continue
                self._append_line(pending + chunk, "log")
                pending = ""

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
                self._ingest_stdout(data.decode("utf-8", errors="replace"))
            if proc.poll() is not None:
                while True:
                    ready, _, _ = select.select([fd], [], [], 0)
                    if fd not in ready:
                        break
                    data = os.read(fd, 4096)
                    if not data:
                        break
                    self._ingest_stdout(data.decode("utf-8", errors="replace"))
                break
        self.exit_code = proc.poll()
        self.running = False


class ConsoleState:
    def __init__(self, hercules: HerculesConsole, tn3270: Tn3270Session):
        self.hercules = hercules
        self.tn3270 = tn3270
        self.started_at = time.time()


STATE: ConsoleState | None = None
COMMAND_PROXY = ""


def proxy_request(path: str, payload: dict | None = None) -> dict:
    """Talk to the already-running console that still owns herclin."""
    url = COMMAND_PROXY.rstrip("/") + path
    data = None
    headers = {}
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    request = Request(url, data=data, headers=headers, method=method)
    with urlopen(request, timeout=8) as response:
        body = json.loads(response.read().decode("utf-8"))
    if not isinstance(body, dict):
        raise RuntimeError("console proxy returned a non-object")
    return body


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
                running = herc["running"]
                pid = herc["pid"]
                exit_code = herc["exit_code"]
                argv = herc["argv"]
                if COMMAND_PROXY:
                    try:
                        remote = proxy_request("/api/status").get("hercules") or {}
                        running = bool(remote.get("running"))
                        pid = remote.get("pid", pid)
                        exit_code = remote.get("exit_code", exit_code)
                        argv = remote.get("argv") or argv
                    except Exception:
                        pass
                status, body, ctype = json_bytes({
                    "ok": True,
                    "uptime_seconds": round(time.time() - STATE.started_at, 1),
                    "hercules": {
                        "running": running,
                        "pid": pid,
                        "exit_code": exit_code,
                        "argv": argv,
                        "offset": herc["offset"],
                        "log_path": herc.get("log_path"),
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
                generation = qs.get("generation", [None])[0]
                snap = STATE.hercules.snapshot(
                    int(since) if since is not None else None,
                    int(generation) if generation is not None else None,
                )
                status, body, ctype = json_bytes(snap)
                return self._send(status, body, ctype)

            if path in ("/api/3270/screen", "/api/tn3270/screen"):
                generation = qs.get("generation", [None])[0]
                status, body, ctype = json_bytes(
                    STATE.tn3270.status(int(generation) if generation is not None else None)
                )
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
                if COMMAND_PROXY:
                    remote = proxy_request("/api/hercules/command", {"command": command})
                    if remote.get("ok") is False:
                        raise RuntimeError(remote.get("error") or "proxy rejected the command")
                else:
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
    parser.add_argument("--hercules-log", default=os.environ.get("HERCULES_LOG", ""), help="Tail this Hercules log instead of, or in addition to, stdout")
    parser.add_argument("--command-proxy", default=os.environ.get("HERCULES_COMMAND_PROXY", ""), help="Forward Hercules commands to an already running console")
    parser.add_argument("hercules_argv", nargs=argparse.REMAINDER)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    global STATE, COMMAND_PROXY
    args = parse_args(argv if argv is not None else sys.argv[1:])
    COMMAND_PROXY = args.command_proxy.strip()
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

    if args.hercules_log:
        hercules.follow_log(args.hercules_log)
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
