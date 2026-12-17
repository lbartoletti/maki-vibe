"""Tests for proxy/vibe_proxy.py. Run: python3 -m unittest discover -s tests"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "proxy"))
os.environ["MAKI_VIBE_BIN"] = os.path.join(HERE, "fake_vibe.py")

import vibe_proxy as proxy  # noqa: E402

PLAN_ON = "<context-update><system-reminder># Plan Mode\n\nCRITICAL: Plan mode ACTIVE. ...</system-reminder></context-update>"
SYSTEM = (
    "You are Maki.\n\nProject instructions (/p/AGENTS.md):\nproject rule\n\n"
    "Global instructions (/g/AGENTS.md):\nglobal rule\n\nMemory tags (memory `read` by `tags`): x"
)
PLAN_OFF = "<context-update>Plan mode ended. You may edit files again.</context-update>"


def user(text):
    return {"role": "user", "content": text}


def assistant(text):
    return {"role": "assistant", "content": text}


class Helpers(unittest.TestCase):
    def test_plan_reminder_holds_until_maki_ends_it(self):
        sysmsg = {"role": "system", "content": "You are Maki"}
        self.assertFalse(proxy.wants_plan([sysmsg, user("go")]))
        on = [sysmsg, user(PLAN_ON), user("a"), assistant("x"), user("b")]
        self.assertTrue(proxy.wants_plan(on))
        self.assertFalse(proxy.wants_plan(on + [assistant("y"), user(PLAN_OFF), user("c")]))

    def test_maki_reminders_are_not_sent_to_vibe(self):
        turns = proxy.conversation([user(PLAN_ON), user("<system-reminder>r</system-reminder>do it")])
        self.assertEqual(turns, [("user", "do it")])

    def test_new_text_is_everything_after_the_last_assistant_turn(self):
        msgs = [
            user("a"),
            {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "bash"}}]},
            {"role": "tool", "content": "out"},
            assistant("done"),
            user("b"),
            user([{"type": "text", "text": "c"}]),
        ]
        history, new = proxy.split_new(proxy.conversation(msgs))
        self.assertEqual(history[-1], ("assistant", "done"))
        self.assertEqual(history[1], ("assistant", "[called tools: bash]"))
        self.assertEqual(new, "b\n\nc")

    def test_images_are_replaced_by_a_marker(self):
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
        turns = proxy.conversation([user([{"type": "text", "text": "see"}, image])])
        self.assertEqual(turns, [("user", "see\n[image omitted]")])


class Server(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = os.path.join(self.tmp.name, "runs.jsonl")
        os.environ["FAKE_VIBE_LOG"] = self.log
        proxy.Handler.sessions = proxy.SessionMap(os.path.join(self.tmp.name, "map.json"))
        proxy.Handler.vibe_bin = os.environ["MAKI_VIBE_BIN"]
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
        self.url = "http://127.0.0.1:%d/v1" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def post(self, body):
        req = urllib.request.Request(
            self.url + "/chat/completions", data=json.dumps(body).encode(), headers={"content-type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.status, res.read().decode()

    def runs(self):
        with open(self.log) as f:
            return [json.loads(line) for line in f]

    def argv_of(self, run):
        return run["argv"]

    def test_models_lists_the_default_model(self):
        with urllib.request.urlopen(self.url + "/models", timeout=30) as res:
            ids = [m["id"] for m in json.load(res)["data"]]
        self.assertEqual(ids, ["mistral-vibe-cli-latest"])

    def test_stream_carries_text_thinking_tools_and_done(self):
        status, body = self.post({"model": "mistral-vibe-cli-latest", "stream": True, "messages": [user("hello")]})
        self.assertEqual(status, 200)
        chunks = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: {")]
        content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
        reasoning = "".join(c["choices"][0]["delta"].get("reasoning_content", "") for c in chunks if c["choices"])
        self.assertEqual(content, "echo: hello")
        self.assertIn("thinking about", reasoning)
        self.assertIn("[vibe file_system.write_file]", reasoning)
        self.assertTrue(body.rstrip().endswith("data: [DONE]"))

    def test_default_model_uses_vibes_own_choice(self):
        self.post({"model": "mistral-vibe-cli-latest", "messages": [user("one")]})
        argv = self.argv_of(self.runs()[0])
        self.assertNotIn("--model", argv)

    def test_other_model_id_is_passed_as_an_alias(self):
        self.post({"model": "mistral-large-2507", "messages": [user("one")]})
        argv = self.argv_of(self.runs()[0])
        self.assertEqual(argv[argv.index("--model") + 1], "mistral-large-2507")

    def test_second_turn_continues_the_session_with_only_the_new_text(self):
        cwd = os.path.realpath(self.tmp.name)
        _, body = self.post({"model": "mistral-vibe-cli-latest", "maki_cwd": cwd, "messages": [user("one")]})
        answer = json.loads(body)["choices"][0]["message"]["content"]
        self.post(
            {"model": "mistral-vibe-cli-latest", "maki_cwd": cwd, "messages": [user("one"), assistant(answer), user("two")]}
        )
        first, second = self.runs()
        self.assertNotIn("--resume", self.argv_of(first))
        self.assertEqual(
            self.argv_of(second)[self.argv_of(second).index("--resume") + 1], first["session"]
        )
        self.assertEqual(self.argv_of(second)[self.argv_of(second).index("-p") + 1], "two")
        self.assertEqual(second["cwd"], cwd)

    def test_build_mode_passes_auto_approve_and_plan_mode_does_not(self):
        self.post({"model": "mistral-vibe-cli-latest", "messages": [user("edit")]})
        self.assertIn("--auto-approve", self.argv_of(self.runs()[0]))
        self.post({"model": "mistral-vibe-cli-latest", "messages": [user(PLAN_ON), user("look")]})
        self.assertNotIn("--auto-approve", self.argv_of(self.runs()[1]))

    def test_unknown_history_starts_a_session_with_the_transcript(self):
        self.post({"model": "mistral-vibe-cli-latest", "messages": [user("one"), assistant("from another model"), user("two")]})
        (run,) = self.runs()
        self.assertNotIn("--resume", self.argv_of(run))
        prompt = self.argv_of(run)[self.argv_of(run).index("-p") + 1]
        self.assertIn("from another model", prompt)
        self.assertTrue(prompt.endswith("two"))

    def test_maki_instructions_open_a_new_session_only(self):
        system = {"role": "system", "content": SYSTEM}
        _, body = self.post({"model": "mistral-vibe-cli-latest", "messages": [system, user("one")]})
        answer = json.loads(body)["choices"][0]["message"]["content"]
        self.post(
            {"model": "mistral-vibe-cli-latest", "messages": [system, user("one"), assistant(answer), user("two")]}
        )
        first, second = self.runs()
        first_prompt = self.argv_of(first)[self.argv_of(first).index("-p") + 1]
        self.assertIn("Project instructions (/p/AGENTS.md):\nproject rule", first_prompt)
        self.assertIn("Global instructions (/g/AGENTS.md):\nglobal rule", first_prompt)
        self.assertNotIn("Memory tags", first_prompt)
        self.assertNotIn("You are Maki", first_prompt)
        self.assertTrue(first_prompt.endswith("one"))
        self.assertEqual(self.argv_of(second)[self.argv_of(second).index("-p") + 1], "two")

    def test_vibe_failure_before_output_is_an_http_error(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post({"model": "missing-free", "stream": True, "messages": [user("hi")]})
        self.assertEqual(caught.exception.code, 502)
        with caught.exception as err:
            self.assertIn("model not found", err.read().decode())

    def test_error_status_of_quota_and_rate_limits(self):
        self.assertEqual(proxy.error_status("free usage limit reached"), 400)
        self.assertEqual(proxy.error_status("rate limit exceeded"), 429)
        self.assertEqual(proxy.error_status("something else"), 502)

    def test_error_after_the_answer_is_appended_to_it(self):
        _, body = self.post({"model": "late-error-free", "messages": [user("hi")]})
        content = json.loads(body)["choices"][0]["message"]["content"]
        self.assertTrue(content.startswith("echo: hi"))
        self.assertIn("[vibe error] exit 1", content)

    def test_failed_turn_is_not_stored_for_continuation(self):
        # A late error is appended to the answer, which maki sees as a normal
        # one, but the session must not be stored: the next turn would resume
        # a session that ended in failure.
        _, body = self.post({"model": "late-error-free", "messages": [user("hi")]})
        self.assertIn("[vibe error]", json.loads(body)["choices"][0]["message"]["content"])
        self.assertEqual(list(proxy.Handler.sessions.map.items()), [])


class PortTakeover(unittest.TestCase):
    def test_waiting_proxy_serves_once_the_port_is_free(self):
        holder = socket.socket()
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        port = holder.getsockname()[1]
        script = os.path.join(os.path.dirname(HERE), "proxy", "vibe_proxy.py")
        waiter = subprocess.Popen(
            [sys.executable, script, "--port", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
        )
        try:
            self.assertIn("waiting to take it over", waiter.stderr.readline())
            self.assertIsNone(waiter.poll())
            holder.close()
            deadline = time.time() + 3 * proxy.BIND_RETRY_S + 5
            while True:
                try:
                    with urllib.request.urlopen("http://127.0.0.1:%d/v1/models" % port, timeout=30) as res:
                        ids = [m["id"] for m in json.load(res)["data"]]
                    break
                except (urllib.error.URLError, ConnectionError):
                    if time.time() > deadline:
                        raise
                    time.sleep(0.2)
            self.assertEqual(ids, ["mistral-vibe-cli-latest"])
        finally:
            holder.close()
            waiter.kill()
            waiter.wait()
            waiter.stderr.close()


if __name__ == "__main__":
    unittest.main()
