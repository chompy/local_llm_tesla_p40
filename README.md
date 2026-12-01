# My Local Agentic LLM Setup

This repo contains scripts and configuration files I use to run LLMs locally for agentic coding. The stack is:

- **llama.cpp** — serves the model (built from source, CUDA), launched directly as a single `llama-server` instance on port 5800
- **OpenCode web server** — agentic coding UI pointed at llama-server

My setup has a Nvidia Tesla V100 (32GB VRAM, sm_70 / Volta — FP16 tensor cores) GPU with 32GB of system memory.

The stack serves `mradermacher/Swift-1.5-Qwen3.8-27b-i1-GGUF:Q4_K_M` (~17GB). Since only one model is used there is no multiplexer in front of the server (llama-swap was dropped for that reason); everything about the launch lives in `config/models/`: one YAML per serving mode (`single.yaml` — one agent, full 131K context; `longctx.yaml` — one agent with a 256K window via q8_0 KV, experimental; `multi.yaml` — two concurrent agents on parallel slots; `multi-long.yaml` — same, 128K per slot), each merged on top of a shared `_global.yaml`. The args are tuned for the V100 and verified to fit: Swift 1.5 Qwen3.8 is a hybrid SSM/full-attention model (only ~1/4 of layers hold KV), so even an f16 KV cache at 131K context keeps the single-agent server around ~27GiB under load — comfortable headroom on the card's 32GB alongside the weights. Speculative decoding uses the MTP layer shipped inside the GGUF itself (`--spec-type draft-mtp`), no separate draft model needed; the optimal `--spec-draft-n-max` for this GPU and context size was found with `scripts/bench_draft_max.sh`.

## Dependencies

| Component | Requirement | Used by |
|---|---|---|
| C++ toolchain (gcc/g++) + `cmake` (≥ 3.20) | required | building llama.cpp from source |
| git | required | cloning llama.cpp |
| CUDA toolkit with cuBLAS dev libraries (`nvcc`, `libcublas.so` + headers, e.g. Ubuntu's `nvidia-cuda-toolkit`) | required | llama.cpp CUDA build (`-DGGML_CUDA=ON`) |
| GNU screen (`screen` package) | required | running both services in detached sessions |
| Node.js + npm | required | installing OpenCode (`npm install @opencode/cli`, pinned to ^2.0.27 in `lib/opencode/package.json`) |
| Python 3 + PyYAML (`pip install pyyaml`) | required | `scripts/generate_llama_server_cmd.py` (builds the llama-server command line from a model YAML) and `scripts/generate_opencode_json.py` (builds `.runtime/opencode/.config/opencode/opencode.json` from the OpenCode config template and the model YAML), both via the shared `scripts/model_config.py` loader |

## Usage

There are two serving modes, both launched from the repo root through one entry point. Only one model server can run at a time, so switch models with `./stop.sh` first:

```sh
./start.sh               # pick a model config interactively
./start.sh single  # or name it directly (config/models/single.yaml)
```

With no argument, `start.sh` lists every YAML in `config/models/` (files starting with `_`, like `_global.yaml`, are skipped) and prompts for one — a menu number or the config's name both work. An unknown name as an argument is rejected with the list of available configs.

On first run llama.cpp is cloned and compiled with CUDA, which takes a long time. After that it only rebuilds when the `llama-server` binary is missing. Both services then come up in detached screen sessions at the same time and the script returns immediately:

- **llama-server** — the model server on port 5800, launched directly in its own session. The command line is built by `scripts/generate_llama_server_cmd.py` from the selected model YAML merged with `config/models/_global.yaml` (binary + `--port` + `-hf <model>` + args); see those files' comments for the V100-specific reasoning behind them.
- **opencode** — OpenCode web server on 0.0.0.0:4096. On each fresh start its config is rebuilt from `config/opencode.json.tmpl` + the selected model YAML into its own home at `.runtime/opencode/.config/opencode/opencode.json` (syncing the model's display name, token limits and the provider baseURL), which is also passed to it explicitly via `OPENCODE_CONFIG`. The instance also runs fully isolated from the rest of the system: it starts with `HOME` set to `.runtime/opencode/` (gitignored), so OpenCode's entire state — its own config directory, cache, session database and logs — lives under that tree and nothing in your real `~/.config/opencode` or any other OpenCode install on this machine is read or can leak in. The web UI is Basic-auth protected (username `opencode`) — that cannot be disabled, but the server runs with a fixed password generated once into `.runtime/opencode/.server_password`, so the browser only prompts for it the first time and then remembers it; each fresh start prints the effective password

### Model configs

**`config/models/single.yaml`** — single agent: full 131K context with an f16 KV cache; the everyday setup.

**`config/models/longctx.yaml`** — single agent, experimental: **256K context** with a q8_0 KV cache. The hybrid model's effective KV cost is ~half at 8-bit, so 256K/q8_0 reserves the same ~8GiB as 131K/f16 (total footprint matches single mode). q8_0 KV is near-lossless; the main quality risk at this size is position scaling beyond the model's native window, not the KV quantization.

**`config/models/multi.yaml`** — two agents: one llama-server with **two parallel slots** (`-np 2`, q8_0 KV cache) plus the same local OpenCode instance on :4096. `--ctx-size` is the TOTAL token budget across all slots in this llama.cpp build (per-slot = ctx / -np), so its 196608 value gives each agent a true 96K window (~26GiB steady state). The second agent runs remotely from another machine and talks to the same llama-server directly over the network (it binds `0.0.0.0:5800`, OpenAI-compatible API). Both agents generate concurrently; while both are active each gets roughly half the single-agent token rate.

**`config/models/multi-long.yaml`** — two agents, long-context variant: **128K context per slot** (q8_0 KV). `--ctx-size` is the TOTAL budget across slots in this build, so 262144 here buys two independent 131K caches; there is deliberately no `--kv-unified`, which would make the agents share one pool of that total and let a busy agent starve the other. Measured steady state is ~29GiB on the V100 with ~3GiB headroom; the KV is fully preallocated at startup, so filling sessions never grows VRAM and that `nvidia-smi` number IS this mode's ceiling. No system-RAM offloading involved (llama.cpp has no KV-only RAM offload; layer placement via `-ngl` would slow every token for both agents).

```sh
./stop.sh && ./start.sh multi        # or: ./start.sh multi-long
```

Every time the model server is started, `scripts/start_llama_server.sh` also writes a ready-to-copy **`remote-opencode.json` for remote clients** into the repo root (named that way so the local instance does not pick it up as its own project config) — the same provider entry, but with the baseURL pointing at this machine's LAN address (the first `192.168.x.x` found by `ifconfig`) instead of localhost. Copy that file to the remote machine's OpenCode config location as `opencode.json` and it can connect.

llama.cpp's slot model is what makes a separate serving engine unnecessary here: two slots give two independent KV caches and concurrent decoding behind the same API OpenCode already speaks, and MTP speculative decoding keeps working per-slot (an earlier vLLM prototype had to drop its draft model entirely just to fit). The 96K/q8_0 budget in `config/models/multi.yaml` is what fits two conversations plus weights on the 32GB card — f16 KV at two slots would not.

Attach to a session with `screen -r llama-server` or `screen -r opencode`; detach again without killing it using Ctrl-A D. List sessions with `screen -ls`.

To stop everything (either mode), run `stop.sh`:

```sh
./stop.sh
```

It terminates both screen sessions and sweeps up any leftover processes, matching them against this repo's component paths so nothing is left holding VRAM (e.g. a llama-server started outside the sessions). It is idempotent: running it when nothing is up just reports that no sessions were found.

The individual scripts can also be run standalone; they are non-blocking and will not re-create a session that is already running:

- `scripts/start_llama_server.sh <model_yaml>`: start the model server in a detached screen session if one doesn't exist; its output is teed to `.runtime/logs/llama-server.log` (truncated on each launch), which feeds the dashboard's slot stats
- `scripts/start_opencode.sh <model_yaml>`: start the opencode web server in a detached screen session if one doesn't exist

(Both take the full path to a file in `config/models/` — there is no default, so a silent model pick can never happen.)

Note that running `start.sh` while *any* model server is up refuses to start — stop with `./stop.sh` first, so a stale server from another config can never keep serving.

## Monitoring

`scripts/dashboard.py` serves a small dependency-free web dashboard (stdlib only) at **http://localhost:4100**: GPU utilization / VRAM / temperature / power with a ~3-minute sparkline, plus one card per llama-server slot — prompt progress as a percentage while prefilling, tokens/sec while generating (rolling + task average), and the last output's stats when idle. Run it with `python3 scripts/dashboard.py` (foreground; for persistence run it in its own screen session like the other components). Slot activity is parsed from `.runtime/logs/llama-server.log`, which `start_llama_server.sh` tees on every server start — so slot cards populate after the next stack restart.

## Scripts

- `start.sh [model_name]`: build llama.cpp if needed, then start the stack (llama-server + opencode) from the selected `config/models/*.yaml`. With no argument it prompts for a model config interactively; with one it takes the base name of a file in `config/models/`, with or without `.yaml`
- `scripts/build_llama_cpp.sh`: clone/pull llama.cpp and build it with CUDA (`-DGGML_CUDA=ON`). No Pascal-specific flags: on Volta the tensor-core FP16 kernels are the fast path, so `GGML_CUDA_FORCE_MMQ` (DP4A) is deliberately not set
- `scripts/bench_draft_max.sh`: A/B benchmark runner for `--spec-draft-n-max`. Stops the stack and waits for VRAM to release, then cycles bare llama-server instances per draft value (args from `config/models/single.yaml`, only `--spec-draft-n-max` swapped), benchmarks each with a fixed prompt, and restores the single-agent stack via `./start.sh single` — even on Ctrl-C. Run it from a separate terminal while OpenCode is idle: `./scripts/bench_draft_max.sh [value ...]`
- `scripts/fan_guard.sh`: automatic GPU fan control. Watches utilization and runs `~/bin/set_fan 128` as soon as the GPU is above 0%, then `set_fan 0` once it has been idle for 5 straight minutes (any usage spike in between cancels the shutdown). Runs in a detached `fan-guard` screen session: start with `./scripts/fan_guard.sh` (idempotent), watch its log with `screen -r fan-guard`
- `scripts/dashboard.py [--port 4100] [--bind HOST] [--log PATH]`: GPU + LLM slot activity dashboard (stdlib only): nvidia-smi stats plus one card per llama-server slot — prefill progress %, tokens/sec while generating, last output's stats when idle. Tails `.runtime/logs/llama-server.log` for the slot data
- `scripts/fetch_opencode.sh`: install OpenCode via npm into `lib/opencode/`
- `scripts/model_config.py`: shared loader both generators use — merges a model YAML's `args` mapping on top of its directory's `_global.yaml` (model keys override globals, new ones append; a null value is a bare flag) and validates the fields
- `scripts/generate_llama_server_cmd.py <model_yaml>`: read a model YAML (merged with its `_global.yaml`) and print the exact shell-ready command line to run (`llama-server --port <port> -hf <model>` + args, each token quoted so it survives `sh -c`)
- `scripts/generate_opencode_json.py <model_yaml> <template> [-o out] [--host H]`: fill the template's `$PLACEHOLDER`s from a model YAML (merged with its `_global.yaml`) by find-and-replace — ($PROVIDER_KEY, $PROVIDER_BASE_URL from `port`, $MODEL_KEY and $MODEL_NAME from `model_key`, $MODEL_CONTEXT_LENGTH as the PER-SLOT window (`--ctx-size` divided by `-np`, since this build treats `--ctx-size` as the total budget across slots) — required, since the template carries a fixed limit block and OpenCode's schema needs both limit fields — and $MODEL_OUTPUT_LIMIT from `-n`/`--predict`, default 16384). The rendered output is validated as parseable JSON with no leftover placeholders before it is written. The baseURL host defaults to localhost; `start_llama_server.sh` passes the machine's LAN address (`--host`) when it writes the remote-client config to the repo root on every server start. Output lands in the isolated OpenCode home (`.runtime/opencode/.config/opencode/opencode.json`) by default (`-o` overrides)
- `scripts/start_llama_server.sh <model_yaml>`: build the command from the merged model config and start llama-server inside a detached screen session if one doesn't already exist
- `scripts/start_opencode.sh <model_yaml>`: build the runtime config from the template into `.runtime/opencode/.config/opencode/opencode.json`, then start the opencode web server in a detached screen session if one doesn't already exist; it runs with a fixed web app password (generated once into `.runtime/opencode/.server_password`, overridable via `OPENCODE_PASSWORD`) and prints it on each fresh start — launched with that file as an explicit `OPENCODE_CONFIG` plus an isolated `HOME` (`.runtime/opencode/`) so it never touches your real OpenCode state

## Configuration

- `config/models/_global.yaml` — settings shared by every model config: the server `port` plus the args all modes launch with. A model's YAML is merged on top of it, so anything a mode does differently only has to live in that file
- `config/models/single.yaml` — single-agent mode: what is served (`model_key`, `-hf` repo) and the args that differ from `_global.yaml` (full 131K ctx, f16 KV; see the comments in the file for the V100-specific reasoning). Read by both generator scripts via `start.sh`
- `config/models/longctx.yaml` — experimental single-agent mode: same model at 256K context with q8_0 KV (same VRAM footprint as single mode, double the window; see the comments in the file for the tradeoff)
- `config/models/multi.yaml` — two-agent mode: same model, launched with `-np 2` at 196608 total ctx (= 96K per slot) and q8_0 KV so two concurrent conversations fit the card. Read by both generator scripts via `start.sh`
- `config/models/multi-long.yaml` — two-agent long-context variant: same as `multi.yaml` at 262144 total ctx (= 128K per slot), independent per-slot KV caches (measured ~29GiB steady state; see the comments in the file)
- The `args` block in these files is a **mapping** of arg name to value (not a list) — that's what makes the `_global.yaml` merge possible; a null value (`~`) means a bare flag with no argument, and values YAML 1.1 would misparse as booleans (notably unquoted `on`) must be quoted
- `config/chat_template.jinja` — chat template passed to llama-server via `--chat-template-file` together with `--jinja`
- `config/opencode.json.tmpl` — the OpenCode config template (schema, permissions, disabled providers, plugin, compaction, and the local llama-server provider entry). only the `$PLACEHOLDER` values (`$PROVIDER_KEY`, `$PROVIDER_BASE_URL`, `$MODEL_KEY`, `$MODEL_NAME`, `$MODEL_CONTEXT_LENGTH`, `$MODEL_OUTPUT_LIMIT`) are substituted from the selected model YAML at startup; everything else — including the model's `variants` block — comes verbatim from this file, so add new provider or model-level settings here
- `.runtime/opencode/` (gitignored) — runtime state root for the opencode instance: its own config directory, cache, session database and logs. Created automatically on first start; delete it if you want a clean slate
