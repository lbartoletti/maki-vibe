-- The `vibe` provider: models picked as vibe/<id> are served by a loopback
-- proxy that turns each chat request into a `vibe -p` turn. Vibe's own agent
-- and tools do the work in maki's working directory; maki's tools are not
-- offered to it. It stays on the Vibe allowance, not the Mistral API
-- allowance, which is the point: the API provider built into maki may refuse
-- the key (402, 403) where vibe works.

local SLUG = "vibe"
local PORT = 51125
local PROXY_SCRIPT = "proxy/vibe_proxy.py"

local VIBE_BIN_ENV = "VIBE_BIN"
local DEFAULT_VIBE_BIN = "vibe"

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

maki.provider.register({
	slug = SLUG,
	display_name = "Mistral Vibe (vibe -p)",
	codec = "openai",
	base_url = "http://127.0.0.1:" .. PORT .. "/v1",
	default_model = "mistral-vibe-cli-latest",
	family = "generic",
	context_window = 128000,
	max_output_tokens = false,
	docs = {
		features = "Runs `vibe -p` for each turn; Vibe's own agent and tools do the work. Stays on the Vibe allowance, not the Mistral API allowance.",
		discovery_note = "The proxy serves one model, mistral-vibe-cli-latest, which uses the model Vibe has configured; any other id is passed to `vibe --model` as an alias.",
	},
	-- The proxy needs maki's working directory to start vibe there.
	build_body = function(_, body)
		body.maki_cwd = maki.uv.cwd()
		return body
	end,
})

-- Every maki starts the proxy. The first one to bind the port serves all of
-- them; the others wait and take the port over when that maki exits.
local function start_proxy()
	local root = package_root()
	if not root then
		return nil, "package directory not found"
	end
	return maki.fn.jobstart({
		"python3",
		maki.fs.joinpath(root, PROXY_SCRIPT),
		"--port",
		tostring(PORT),
		"--state",
		maki.fs.joinpath(maki.env.state_dir(), "maki-vibe-sessions.json"),
		"--bin",
		vibe_bin(),
	}, {
		scope = "plugin",
		on_stderr = function(_, line)
			maki.log.info(line)
		end,
		on_exit = function(_, code)
			if code ~= 0 then
				maki.log.warn("maki-vibe: the proxy exited with code " .. tostring(code))
			end
		end,
	})
end

local job, err = start_proxy()
if not job then
	maki.log.error("maki-vibe: cannot start the proxy: " .. tostring(err))
end
