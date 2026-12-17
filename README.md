# maki-vibe

A [maki](https://maki.sh) package that gives maki the models of
[Mistral Vibe](https://mistral.ai) by running the `vibe` command-line
program. It adds two things to maki:

- the **`vibe` tool**: the model you chat with in maki hands one task to
  Vibe and gets its answer back, for a second opinion or a review;
- the **`vibe` provider**: pick `vibe/mistral-vibe-cli-latest` with
  `/model`, and every turn of the chat is answered by Vibe.

The package never calls the Mistral API. Each turn is one `vibe -p`
subprocess, which stays on the Vibe allowance; maki's built-in Mistral
provider may refuse the same key (402 no API budget, 403 tier not allowed)
while `vibe` works.

## Requirements

| Component | Version | Notes |
| --- | --- | --- |
| maki | 0.7.0 or newer | tested with 0.7.4 |
| Mistral Vibe | 3.x, `vibe` on `PATH` | tested with 3.2.4. `brew install mistral-vibe`, or `uv tool install --python 3.14 mistral-vibe` |
| A saved Vibe sign-in | `vibe` opens without asking to log in | `vibe --setup` |
| Python | 3.9 or newer, as `python3` on `PATH` | runs the provider's local proxy |
| System | macOS or Linux | the proxy uses POSIX process groups; Windows is not supported |

If maki does not find `vibe`, set `VIBE_BIN` to its full path before
starting maki.

## Installation

Declare the package in `~/.config/maki/init.lua`:

```lua
maki.pack.add({
  { src = "https://github.com/lbartoletti/maki-vibe", version = "main" },
})
```

A local clone works the same way, with its path as `src`. Run `/reload` or
restart maki; maki asks once to approve what the package requests:

- `run`, to start `vibe` and the proxy;
- `net`, limited to `127.0.0.1`, to reach the proxy;
- `fs_read`, to find the package directory, the state directory and the
  working directory;
- `env`, to read `VIBE_BIN`.

To use the provider, allow its model in the `maki.setup` call of the same
file. Without this line maki refuses it with
`model "vibe/..." is not allowed by provider model policy`:

```lua
maki.setup({
  provider = {
    allowed_models = { "vibe/*" },  -- next to your other entries
  },
})
```

## Using the `vibe` tool

Ask the model in maki to call it, for example "ask vibe to review the diff
in /tmp/rev-1234". The tool takes:

| Parameter | Default | Meaning |
| --- | --- | --- |
| `prompt` | required | The task. Vibe does not see the maki conversation, so the prompt must stand on its own. |
| `model` | the model Vibe has configured | Any model alias Vibe accepts with `--model`. |
| `mode` | `review` | `review` leaves approval-needing tool calls denied, so Vibe only reads and searches. `build` passes `--auto-approve`: Vibe edits files and runs commands without asking, outside maki's permission prompts. |
| `session` | a new session | The UUID an earlier call returned, to continue that conversation. |
| `cwd` | maki's working directory | Directory Vibe works in. |
| `timeout_secs` | 900 | Vibe is stopped after this many seconds, and the result says so. |

The result is Vibe's answer, then a summary with the session id, the exit
status and the steps Vibe took (its thinking and its tool effects, for
example `file_system.write_file Writing /tmp/demo.txt [completed]`).

Vibe reads the `AGENTS.md` of its working directory; a copied-away
directory has none, so copy the project's file into it or quote the rules
in the prompt.

## Using the `vibe` provider

Pick the model with `/model` (`vibe/mistral-vibe-cli-latest`) or start maki
with `maki -m vibe/mistral-vibe-cli-latest`. It uses the model Vibe has
configured; the proxy passes any other id to `vibe --model` as an alias.

Each message you send becomes one `vibe -p` in maki's working directory:

- **in build mode**, with `--auto-approve`: Vibe edits files and runs
  commands without asking;
- **in plan mode**, without it: Vibe denies every tool call that needs
  approval, so it only reads and searches.

Vibe's thinking and tool effects appear in the thinking area, for example
`[vibe file_system.write_file] Writing /tmp/demo.txt (completed)`. The next
message continues the same Vibe session. When maki drops the request, on
Esc or on exit, the proxy stops Vibe and the commands it started.

How it works: maki talks to a provider over HTTP, so the package starts
`proxy/vibe_proxy.py` on `127.0.0.1:51125`. The proxy maps each
conversation to the Vibe session that produced it (by a hash of the user
and assistant text), and sends only the new message to that session with
`vibe --resume <id> -p`. The map is kept in `maki-vibe-sessions.json` in
maki's state directory. When the proxy does not know the history (another
model answered before, maki compacted the conversation, the map was
removed), it starts a new session and passes the earlier messages as
context, with the "Project instructions" and "Global instructions" blocks
of maki's system prompt (the `AGENTS.md` files maki loaded) at the head; a
continued session does not get them a second time. Every maki on the
machine starts a proxy: the first one serves all of them, and another takes
the port over when that maki exits.

While Vibe works, the proxy sends an empty chunk every 10 seconds, so keep
both maki stream timeouts above 10 seconds (`provider.low_speed_timeout_secs`
and `stream_timeout_secs`). A retried request runs `vibe -p` again, so in
build mode the edits of the first attempt can happen a second time.

## Limits

- With the provider, maki's tools, permission prompts, plan file, todo list
  and subagents are not used. Vibe's own tools act on the working directory.
- Images in a message are replaced by `[image omitted]`.
- The proxy reports zero token usage: Vibe's `--output streaming` entries
  carry no token counts.
- An error Vibe reports after it has started to answer is appended to the
  answer as `[vibe error] ...`; maki sees a normal answer.

## Troubleshooting

| Message | Cause and fix |
| --- | --- |
| `model "vibe/..." is not allowed by provider model policy` | Add `"vibe/*"` to `provider.allowed_models`. |
| `warning: maki-vibe: permission approval is required for run` | Run `/reload` or restart maki and approve the package. |
| `cannot start vibe (set VIBE_BIN to its path)` | Install Vibe, or set `VIBE_BIN` to its full path before starting maki. |

The proxy writes one line per request to maki's log
(`~/.local/logs/maki/maki.log` on macOS), for example
`maki-vibe proxy: mistral-vibe-cli-latest approve=true session=new cwd=/path`.
To see the requests maki sends, start maki with
`MAKI_VIBE_DUMP=/tmp/requests.jsonl` in the environment: the proxy appends
each request body to that file, system prompt included.

## Files

| Path | Role |
| --- | --- |
| `plugin/maki_vibe.lua` | the `vibe` tool |
| `plugin/vibe_provider.lua` | registers `vibe` and starts the proxy |
| `proxy/vibe_proxy.py` | the proxy between maki and `vibe -p` |
| `tests/` | proxy tests and a stand-in for the `vibe` program |

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests start the proxy with `tests/fake_vibe.py` in place of Vibe
(`MAKI_VIBE_BIN`) and need no network or account. They cover streaming,
session continuation, unknown history, plan mode, maki's instructions,
error statuses and the port takeover. The Lua files have no automated test;
they were checked by running maki with `maki -p`.

## License

MIT, see `LICENSE`.
