-- maki-vibe: hand a task to the Mistral Vibe CLI (`vibe -p`) and return its
-- answer. Vibe answers with the Vibe allowance, not the Mistral API
-- allowance, so this plugin drives the vibe binary instead of calling the
-- API; the built-in provider may refuse the same key (402, 403).

local VIBE_BIN_ENV = "VIBE_BIN"
local DEFAULT_VIBE_BIN = "vibe"
local DEFAULT_TIMEOUT_S = 900
local SLICE_MS = 30000
local MAX_OUTPUT_BYTES = 60000

-- The package directory, from this file's chunk name (plugin/<file>.lua).
local function package_root()
	local source = debug.info(1, "s")
	source = source:match('^%[string "(.-)"%]$') or source:gsub("^[=@]", "")
	local dir = maki.fs.dirname(source)
	return dir and maki.fs.dirname(dir)
end

local function vibe_bin()
	return maki.uv.os_getenv(VIBE_BIN_ENV) or DEFAULT_VIBE_BIN
end

local function short(s, n)
	s = tostring(s or ""):gsub("%s+", " ")
	if #s > n then
		return s:sub(1, n) .. "..."
	end
	return s
end

local function now_ms()
	return maki.uv.gettimeofday() * 1000
end

-- Fold one `vibe -p --output streaming` NDJSON entry into the run summary.
local function fold(run, line)
	local entry = maki.json.decode(line)
	if type(entry) ~= "table" then
		run.raw[#run.raw + 1] = line
		return
	end
	run.session = entry.sessionId or run.session
	local kind = entry.type
	if kind == "message" and entry.role == "assistant" then
		for _, part in ipairs(entry.content or {}) do
			if part.type == "text" and part.text then
				run.texts[#run.texts + 1] = part.text
			end
		end
	elseif kind == "reasoning" and entry.text then
		run.tools[#run.tools + 1] = "thinking " .. short(entry.text, 160)
	elseif kind == "effect" then
		local detail = entry.detail or {}
		local display = detail.display or {}
		local state = entry.state or {}
		run.tools[#run.tools + 1] = string.format(
			"%s %s [%s]",
			tostring(detail.toolName or entry.title or "tool"),
			short(display.summary or entry.title or "", 120),
			tostring(state.status)
		)
	end
end

local function report(run, exit_code, note)
	local out = {}
	if #run.texts > 0 then
		out[#out + 1] = table.concat(run.texts, "\n\n")
	else
		out[#out + 1] = "(vibe returned no text)"
	end
	out[#out + 1] = ""
	out[#out + 1] = "---"
	out[#out + 1] = "mode: " .. run.mode
	out[#out + 1] = "session: " .. tostring(run.session or "?") .. " (pass it as `session` to continue)"
	out[#out + 1] = "exit: " .. tostring(exit_code)
	if #run.tools > 0 then
		out[#out + 1] = "vibe steps:"
		for _, t in ipairs(run.tools) do
			out[#out + 1] = "  - " .. t
		end
	end
	for _, e in ipairs(run.errors) do
		out[#out + 1] = "error: " .. e
	end
	if #run.raw > 0 then
		out[#out + 1] = "non-JSON output: " .. short(table.concat(run.raw, " | "), 800)
	end
	if note then
		out[#out + 1] = note
	end
	local text = table.concat(out, "\n")
	if #text > MAX_OUTPUT_BYTES then
		text = text:sub(1, MAX_OUTPUT_BYTES) .. "\n[output cut at " .. MAX_OUTPUT_BYTES .. " bytes]"
	end
	return text
end

maki.api.register_tool({
	name = "vibe",
	permission = "run",
	timeout = 0,
	description = [[Delegate a task to the Mistral Vibe CLI (`vibe -p`), which runs its own agent loop with its own tools in a working directory, and return its final answer, the steps it took and a session id.

Use it to get a second opinion or offload work to the Vibe allowance, which works even when the Mistral API provider refuses the key.

- mode "review" (default) leaves tool calls that need approval denied, so Vibe only reads, globs and greps. Mode "build" passes --auto-approve: Vibe edits files and runs commands without asking, outside maki's permission prompts.
- The prompt must be self-contained: Vibe does not see this conversation. It reads the AGENTS.md of the working directory and its own configured instructions.
- The session id an earlier call returned can be passed back as `session` to continue that conversation.]],
	schema = {
		type = "object",
		properties = {
			prompt = { type = "string", description = "Self-contained task for Vibe" },
			model = { type = "string", description = "Vibe model alias (default: the model Vibe has configured)" },
			mode = {
				type = "string",
				enum = { "review", "build" },
				description = "review: approval-needing tool calls denied, read-only (default); build: --auto-approve, edits and shell",
			},
			session = {
				type = "string",
				description = "Vibe session id (UUID) returned by an earlier call, to continue it",
			},
			cwd = { type = "string", description = "Working directory for Vibe (default: maki's working directory)" },
			timeout_secs = {
				type = "integer",
				description = "Stop Vibe after this many seconds (default " .. DEFAULT_TIMEOUT_S .. ")",
			},
		},
		required = { "prompt" },
	},

	header = function(input)
		local buf = maki.ui.buf()
		buf:line({
			{ (input.model or "vibe default"), "tool" },
			{ " " .. (input.mode or "review") .. " ", "dim" },
			{ short(input.prompt, 80), "dim" },
		})
		return buf
	end,

	handler = function(input, _ctx)
		if type(input.prompt) ~= "string" or input.prompt == "" then
			return { llm_output = "error: prompt is required", is_error = true }
		end
		local mode = input.mode or "review"
		local prompt = input.prompt
		local new_session = not input.session or input.session == ""

		local argv = { vibe_bin() }
		if not new_session then
			argv[#argv + 1] = "--resume"
			argv[#argv + 1] = input.session
		end
		argv[#argv + 1] = "-p"
		argv[#argv + 1] = prompt
		if input.model then
			argv[#argv + 1] = "--model"
			argv[#argv + 1] = input.model
		end
		argv[#argv + 1] = "--output"
		argv[#argv + 1] = "streaming"
		if mode == "build" then
			argv[#argv + 1] = "--auto-approve"
		end

		local run = {
			mode = mode,
			session = new_session and nil or input.session,
			texts = {},
			tools = {},
			errors = {},
			raw = {},
		}
		local id, err = maki.fn.jobstart(argv, {
			cwd = input.cwd,
			tail = 0,
			on_stdout = function(_, line)
				if line ~= "" then
					fold(run, line)
				end
			end,
			on_stderr = function(_, line)
				if line ~= "" then
					run.raw[#run.raw + 1] = line
				end
			end,
			on_exit = function(_, code)
				run.exit = code
			end,
		})
		if not id then
			return {
				llm_output = "error: could not start vibe (is it on PATH? brew install mistral-vibe): "
					.. tostring(err),
				is_error = true,
			}
		end
		maki.async.on_cancel(function()
			maki.fn.jobstop(id)
		end)

		-- jobwait returns nil when its own wait ends and the job still runs, so
		-- wait in slices until the job exits or timeout_secs has passed.
		local deadline = now_ms() + (tonumber(input.timeout_secs) or DEFAULT_TIMEOUT_S) * 1000
		local result
		while true do
			local remaining = deadline - now_ms()
			if remaining <= 0 then
				maki.fn.jobstop(id)
				return {
					llm_output = report(
						run,
						"killed",
						"vibe was stopped after timeout_secs; any text above is partial"
					),
					is_error = true,
				}
			end
			result = maki.fn.jobwait(id, math.min(SLICE_MS, remaining))
			if result then
				break
			end
			local info = maki.fn.jobinfo(id)
			if not info then
				break
			end
		end

		local code = (result and result.exit_code) or run.exit
		local failed = (code ~= 0) or #run.errors > 0
		return { llm_output = report(run, code), is_error = failed, format = "markdown" }
	end,
})
