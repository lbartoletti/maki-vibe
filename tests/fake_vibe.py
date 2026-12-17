#!/usr/bin/env python3
"""Stand-in for the vibe binary in the proxy tests.

It appends its argv and cwd to $FAKE_VIBE_LOG, then prints the NDJSON entries
`vibe -p --output streaming` prints: the user message, a reasoning entry, a
tool effect and an assistant message that echoes the prompt. The session id
comes from --resume when given, else a fixed one. Some model aliases change
that: missing-free fails at once, limited-free fails after one entry, and
late-error-free fails after its answer.
"""

import json
import os
import sys
import uuid

args = sys.argv[1:]
session = args[args.index("--resume") + 1] if "--resume" in args else "3f2a1111-2222-4333-8444-555566667777"
prompt = args[args.index("-p") + 1]
model = args[args.index("--model") + 1] if "--model" in args else ""

with open(os.environ["FAKE_VIBE_LOG"], "a") as f:
    record = {"argv": args, "cwd": os.getcwd(), "session": session}
    f.write(json.dumps(record) + "\n")


def emit(**fields):
    print(json.dumps(dict(id="e-" + uuid.uuid4().hex[:8], sessionId=session, **fields)), flush=True)


if model == "missing-free":
    sys.stderr.write("Error: model not found: " + model + "\n")
    sys.exit(1)

if model == "limited-free":
    sys.stderr.write("Error: free usage limit reached\n")
    sys.exit(1)

emit(type="message", role="user", content=[{"type": "text", "text": prompt}], source="turn_start", outcome=None)
emit(type="reasoning", text="thinking about: " + prompt[:40], outcome={"type": "committed"})
emit(
    type="effect",
    title="file_system.write_file",
    detail={
        "toolName": "file_system.write_file",
        "display": {"summary": "Writing /tmp/demo.txt"},
    },
    state={"status": "completed"},
)
emit(
    type="message",
    role="assistant",
    content=[{"type": "text", "text": "echo: " + prompt}],
    source="harness",
    outcome={"type": "committed"},
)

if model == "late-error-free":
    sys.stderr.write("Error: free usage limit reached\n")
    sys.exit(1)
