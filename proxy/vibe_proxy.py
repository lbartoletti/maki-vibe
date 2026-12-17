#!/usr/bin/env python3
"""Loopback proxy that serves maki's OpenAI chat requests with `vibe -p`.

Mistral Vibe's models answer requests made by the vibe program with the
Vibe allowance, not the Mistral API allowance, so this proxy does not call
a model API: each chat request becomes one `vibe -p` turn, and Vibe's own
agent and tools do the work in the working directory maki sends. maki's
tools are never called; the answer comes back as plain assistant text,
with Vibe's thinking and tool effects shown as reasoning.

Conversation state lives in Vibe sessions. The proxy maps a hash of the
conversation maki sends (user and assistant text, oldest first) to the
Vibe session that produced it, so the next request continues that session
with only the new user text (`vibe --resume <id> -p`). A request whose
history it does not know (another model answered earlier, maki compacted,
the map was lost) starts a new session with the transcript as context.

Every maki on the machine starts this proxy. The first one binds the port
and serves all of them; the others wait and one of them takes the port
over when the maki that holds it exits.

In plan mode the proxy drops `--auto-approve`, so Vibe denies every tool
call that needs approval and only reads and searches; in build mode it
passes `--auto-approve`, and Vibe edits files and runs commands without
asking, outside maki's permission prompts.
"""

import argparse
import errno
import hashlib
import json
import os
import queue
import re
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VIBE = os.environ.get("MAKI_VIBE_BIN", "vibe")
DEFAULT_MODEL = "mistral-vibe-cli-latest"
KEEPALIVE_S = 10
BIND_RETRY_S = 2
HOLD_S = 5
MAP_LIMIT = 2000
PLAN_MARKER = "Plan mode ACTIVE"
PLAN_END_MARKER = "Plan mode ended"
MAKI_BLOCKS = re.compile(r"<(context-update|system-reminder)>.*?</\1>", re.S)
INSTRUCTION_BLOCK = re.compile(
    r"^(?:Project|Global) instructions \([^\n]*\):\n.*?(?=^(?:Project|Global) instructions \(|Memory tags \(|\Z)",
    re.M | re.S,
)

state_lock = threading.Lock()


def log(msg):
    print(f"maki-vibe proxy: {msg}", file=sys.stderr, flush=True)


def text_of(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for part in content:
        if isinstance(part, dict):
            if part.get("type") == "text":
                parts.append(part.get("text", ""))
            elif part.get("type") in ("image_url", "input_image"):
                parts.append("[image omitted]")
    return "\n".join(parts)


def strip_maki_blocks(text):
    return MAKI_BLOCKS.sub("", text).strip()


def conversation(messages):
    """The user and assistant turns as (role, text), without maki's reminders."""
    turns = []
    for msg in messages:
        role = msg.get("role")
        if role not in ("user", "assistant", "tool"):
            continue
        text = strip_maki_blocks(text_of(msg.get("content")))
        if role == "assistant" and msg.get("tool_calls"):
            calls = ", ".join(c.get("function", {}).get("name", "?") for c in msg["tool_calls"])
            text = (text + f"\n[called tools: {calls}]").strip()
        if role == "tool":
            role, text = "user", f"[tool result]\n{text}"
        if text:
            turns.append((role, text))
    return turns


def history_key(turns):
    h = hashlib.sha256()
    for role, text in turns:
        h.update(role.encode())
        h.update(b"\0")
        h.update(text.strip().encode())
        h.update(b"\0")
    return h.hexdigest()


def split_new(turns):
    """History up to the last assistant turn, and the user text after it."""
    last = max((i for i, (role, _) in enumerate(turns) if role == "assistant"), default=-1)
    return turns[: last + 1], "\n\n".join(text for _, text in turns[last + 1 :])


def maki_instructions(messages):
    """The project and global instruction blocks of maki's system prompt.

    maki quotes each AGENTS.md it loaded under a header such as
    "Project instructions (/path/AGENTS.md):". A new vibe session gets them
    first, so it follows the same rules as maki in that project.
    """
    system = "\n".join(text_of(m.get("content")) for m in messages if m.get("role") in ("system", "developer"))
    blocks = [m.group(0).strip() for m in INSTRUCTION_BLOCK.finditer(system)]
    if not blocks:
        return ""
    return "Instructions the user set for this project and for every project:\n\n" + "\n\n".join(blocks)


def wants_plan(messages):
    """Whether maki is in plan mode: its last mode reminder says so.

    maki adds the plan reminder as a user message when plan mode starts and
    "Plan mode ended" when it stops; both stay in the history.
    """
    plan = False
    for msg in messages:
        if msg.get("role") == "assistant":
            continue
        text = text_of(msg.get("content"))
        start, end = text.rfind(PLAN_MARKER), text.rfind(PLAN_END_MARKER)
        if start > end:
            plan = True
        elif end > start:
            plan = False
    return plan


class SessionMap:
    def __init__(self, path):
        self.path = path
        self.map = {}
        if path and os.path.exists(path):
            try:
                with open(path) as f:
                    self.map = json.load(f)
            except (OSError, ValueError) as err:
                log(f"ignoring unreadable session map {path}: {err}")

    def get(self, key):
        with state_lock:
            return self.map.get(key)

    def put(self, key, session):
        with state_lock:
            self.map[key] = session
            if len(self.map) > MAP_LIMIT:
                for old in list(self.map)[: len(self.map) - MAP_LIMIT]:
                    del self.map[old]
            if self.path:
                tmp = self.path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self.map, f)
                os.replace(tmp, self.path)


def effect_line(entry):
    detail = entry.get("detail") or {}
    display = (detail.get("display") or {})
    state = entry.get("state") or {}
    tool = detail.get("toolName") or entry.get("title") or "tool"
    summary = re.sub(r"\s+", " ", str(display.get("summary") or entry.get("title") or ""))[:160]
    return f"[vibe {tool}] {summary} ({state.get('status')})\n"


def events(proc):
    """Yield (kind, value) for each NDJSON entry `vibe -p --output streaming` prints.

    kind is session, text, think, tool, or raw for a line that is not JSON.
    """
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            yield "raw", line
            continue
        if not isinstance(entry, dict):
            yield "raw", line
            continue
        if entry.get("sessionId"):
            yield "session", entry["sessionId"]
        kind = entry.get("type")
        if kind == "message":
            if entry.get("role") != "assistant":
                continue
            for part in entry.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                    yield "text", part["text"]
        elif kind == "reasoning":
            text = entry.get("text")
            if text:
                yield "think", text
        elif kind == "effect":
            yield "tool", effect_line(entry)
        else:
            yield "raw", json.dumps(entry)[:300]


# Runs in its own session next to each vibe run. It blocks on a pipe whose
# write end only the proxy holds; when the proxy exits, even by SIGKILL with
# maki, the pipe closes and the reaper kills vibe's process group.
REAPER = (
    "import os, signal, sys\n"
    "sys.stdin.buffer.read()\n"
    "try:\n"
    "    os.killpg(int(sys.argv[1]), signal.SIGKILL)\n"
    "except OSError:\n"
    "    pass\n"
)


def start_run(vibe_bin, model, prompt, session, cwd, approve):
    argv = [vibe_bin]
    if session:
        argv += ["--resume", session]
    argv += ["-p", prompt]
    if model and model != DEFAULT_MODEL:
        argv += ["--model", model]
    argv += ["--output", "streaming"]
    if approve:
        argv += ["--auto-approve"]
    errlog = tempfile.TemporaryFile(mode="w+")
    proc = subprocess.Popen(
        argv,
        cwd=cwd if cwd and os.path.isdir(cwd) else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=errlog,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    proc.errlog = errlog
    proc.events = queue.Queue()
    proc.pump = threading.Thread(target=pump, args=(proc,), daemon=True)
    proc.pump.start()
    proc.reaper = subprocess.Popen(
        [sys.executable, "-c", REAPER, str(proc.pid)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return proc


def pump(proc):
    """Move vibe's entries to proc.events, then None once it exits."""
    for item in events(proc):
        proc.events.put(item)
    proc.events.put(None)


def stderr_tail(proc, n=800):
    proc.errlog.seek(0)
    return proc.errlog.read().strip()[-n:]


def kill(proc):
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
    proc.wait()
    proc.pump.join(timeout=5)
    proc.stdout.close()
    proc.reaper.stdin.close()
    proc.reaper.wait()
    proc.errlog.close()


def error_status(message):
    """HTTP status for a vibe failure, from its message.

    Quota and free-allowance errors last longer than maki's retries, so they
    are reported as client errors that maki does not retry. Other limits are
    reported as 429, which maki retries.
    """
    message = (message or "").lower()
    if "usage limit" in message or "allowance" in message or "quota" in message or "payment" in message:
        return 400
    if "rate" in message or "too many" in message:
        return 429
    return 502


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    sessions = None
    vibe_bin = VIBE

    def log_message(self, fmt, *args):
        pass

    def send_json(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status, message, kind="vibe_error"):
        self.send_json(status, {"error": {"message": message, "type": kind, "code": status}})

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            data = [{"id": DEFAULT_MODEL, "object": "model", "owned_by": "mistral"}]
            self.send_json(200, {"object": "list", "data": data})
        else:
            self.send_error_json(404, "not found")

    def do_POST(self):
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self.send_error_json(404, "only /v1/chat/completions is served")
            return
        try:
            length = int(self.headers.get("content-length") or 0)
            req = json.loads(self.rfile.read(length) or b"{}")
        except ValueError as err:
            self.send_error_json(400, f"bad JSON: {err}")
            return
        if os.environ.get("MAKI_VIBE_DUMP"):
            with open(os.environ["MAKI_VIBE_DUMP"], "a") as f:
                f.write(json.dumps(req) + "\n")

        messages = req.get("messages") or []
        turns = conversation(messages)
        history, new_text = split_new(turns)
        if not new_text:
            self.send_error_json(400, "no user text after the last assistant turn")
            return
        session = self.sessions.get(history_key(history)) if history else None
        prompt = new_text
        if history and not session:
            transcript = "\n\n".join(f"## {role}\n{text}" for role, text in history)
            prompt = (
                "Earlier conversation, for context (it took place before this session):\n\n"
                f"{transcript}\n\n---\n\nNew message:\n\n{new_text}"
            )
        if not session:
            instructions = maki_instructions(messages)
            if instructions:
                prompt = f"{instructions}\n\n---\n\n{prompt}"
        model = req.get("model") or DEFAULT_MODEL
        approve = not wants_plan(messages)
        cwd = req.get("maki_cwd")
        log(f"{model} approve={approve} session={session or 'new'} cwd={cwd}")

        try:
            proc = start_run(self.vibe_bin, model, prompt, session, cwd, approve)
        except OSError as err:
            self.send_error_json(502, f"cannot start vibe (set VIBE_BIN to its path): {err}")
            return
        # One request per connection: maki may drop it mid-turn.
        self.close_connection = True
        try:
            self.relay(req, proc, turns)
        except OSError:
            pass  # the client went away; kill() below stops vibe
        finally:
            kill(proc)

    def relay(self, req, proc, turns):
        stream = bool(req.get("stream"))
        # Hold the response until vibe prints text, thinking or a tool effect,
        # or for HOLD_S at most, so that a failure it reports first (no vibe
        # binary, refused sign-in) reaches maki as an HTTP error. A turn that
        # only runs a long tool gets its headers and keepalives after HOLD_S.
        early = []
        session = None
        exited = False
        deadline = time.time() + HOLD_S
        while True:
            try:
                item = proc.events.get(timeout=max(0.0, deadline - time.time()))
            except queue.Empty:
                break
            if item is None:
                exited = True
                break
            kind, value = item
            if kind == "raw":
                log(f"vibe: {value}")
                continue
            early.append(item)
            if kind in ("text", "think", "tool"):
                break
        if exited and proc.wait() != 0 and not any(kind in ("text", "think", "tool") for kind, _ in early):
            self.send_error_json(
                error_status(stderr_tail(proc)),
                f"vibe exited with {proc.returncode} without output: {stderr_tail(proc)}",
            )
            return

        cid = "chatcmpl-" + uuid.uuid4().hex
        created = int(time.time())
        model = req.get("model") or DEFAULT_MODEL
        text_parts = []
        errors = []

        if stream:
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("cache-control", "no-cache")
            self.send_header("connection", "close")
            self.end_headers()
            self.close_connection = True

        lock = threading.Lock()
        done = threading.Event()

        def chunk(delta, finish=None, extra=None):
            obj = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            if extra:
                obj.update(extra)
            with lock:
                self.wfile.write(f"data: {json.dumps(obj)}\n\n".encode())
                self.wfile.flush()

        def client_gone():
            try:
                readable, _, _ = select.select([self.connection], [], [], 0)
                return bool(readable) and self.connection.recv(1, socket.MSG_PEEK) == b""
            except OSError:
                return True

        def keepalive():
            # maki going away (Esc, exit) stops vibe; the main thread then
            # sees EOF on vibe's output and cleans up.
            ticks = 0
            while not done.wait(1):
                ticks += 1
                try:
                    if client_gone():
                        raise BrokenPipeError
                    if stream and ticks % KEEPALIVE_S == 0:
                        chunk({"content": ""})
                except OSError:
                    log("client went away, stopping vibe")
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    return

        if stream:
            chunk({"role": "assistant", "content": ""})
        threading.Thread(target=keepalive, daemon=True).start()

        def handle(kind, value):
            nonlocal session
            if kind == "session":
                session = value
            elif kind == "text":
                sep = "\n\n" if text_parts else ""
                text_parts.append(value)
                if stream:
                    chunk({"content": sep + value})
            elif kind == "think":
                if stream:
                    chunk({"reasoning_content": value + "\n"})
            elif kind == "tool":
                if stream:
                    chunk({"reasoning_content": value})

        try:
            for kind, value in early:
                handle(kind, value)
            while not exited:
                item = proc.events.get()
                if item is None:
                    break
                if item[0] == "raw":
                    log(f"vibe: {item[1]}")
                    continue
                handle(*item)
            proc.wait()
        finally:
            done.set()

        if proc.returncode != 0:
            note = f"[vibe error] exit {proc.returncode}: {stderr_tail(proc)}"
            text_parts.append(note)
            if stream:
                chunk({"content": "\n\n" + note})
        answer = "\n\n".join(text_parts)
        if session and proc.returncode == 0:
            self.sessions.put(history_key(turns + [("assistant", answer)]), session)

        usage_obj = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        if stream:
            chunk({}, finish="stop")
            chunk({}, extra={"choices": [], "usage": usage_obj})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        else:
            self.send_json(
                200,
                {
                    "id": cid,
                    "object": "chat.completion",
                    "created": created,
                    "model": model,
                    "choices": [
                        {"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}
                    ],
                    "usage": usage_obj,
                },
            )


def bind(port):
    """Bind 127.0.0.1:port, waiting while another proxy holds it."""
    waiting = False
    while True:
        try:
            return ThreadingHTTPServer(("127.0.0.1", port), Handler)
        except OSError as err:
            if err.errno != errno.EADDRINUSE:
                raise
            if not waiting:
                log(f"port {port} is taken, another maki serves it; waiting to take it over")
                waiting = True
            time.sleep(BIND_RETRY_S)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=51125)
    ap.add_argument("--state", help="file that keeps the conversation to session map")
    ap.add_argument("--bin", default=VIBE, help="path to the vibe program")
    args = ap.parse_args()
    server = bind(args.port)
    # Read the map once the port is ours: the proxy that held it before may
    # have written to it.
    Handler.sessions = SessionMap(args.state)
    Handler.vibe_bin = args.bin
    server.daemon_threads = True
    log(f"listening on 127.0.0.1:{args.port}")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
