# EbbMem Plugin for Google Antigravity CLI (`agy`)

Official native Google Antigravity CLI (`agy`) plugin bundling the EbbMem memory discipline skill and rules, plus cross-platform, zero-telemetry lifecycle hooks for automatic session-start recall (`SessionStart`) and inbox-only session-end summary capture (`Stop`).

## What Is Included

| Path | Purpose |
| --- | --- |
| `plugin.json` | Native Antigravity plugin manifest (`name`, `version`, `logo`, metadata) |
| `assets/logo.svg` | Square SVG plugin icon |
| `hooks.json` | Root Antigravity lifecycle hook manifest (`SessionStart`, `Stop`) |
| `scripts/ebbmem_hook.py` | Cross-platform Python 3 stdlib-only hook runner (Windows, macOS, Linux) |
| `skills/ebbmem-memory/SKILL.md` | Agent memory discipline skill synchronized with [`instructions/antigravity/SKILL.md`](../../instructions/antigravity/SKILL.md) |
| `rules/AGENTS.md` | Always-on Antigravity plugin rules for untrusted framing, read-only recall, and header-only auth |
| `examples/config.local.example.json` | Placeholder local hook config template (token file paths, separate read/inbox namespaces) |
| `examples/mcp_config.example.json` | Placeholder `~/.gemini/config/mcp_config.json` snippet for MCP tools |
| `tests/test_ebbmem_hook.py` | Unit tests, manifest checks, and loopback `MockEbbmemServer` integration tests |

## Installation

### Option A: `agy plugin install`

From the repository root:

```bash
agy plugin install ./plugins/antigravity
agy plugin list
```

### Option B: Direct copy into `~/.gemini/config/plugins/`

If you are installing while another `agy` session is active (for example on Windows, where directory handle contention can cause `agy plugin install` to fail during atomic staging rename), copy the plugin directory directly:

**macOS / Linux:**

```bash
mkdir -p ~/.gemini/config/plugins
cp -R ./plugins/antigravity ~/.gemini/config/plugins/ebbmem
agy plugin list
```

**Windows (PowerShell):**

```powershell
New-Item -ItemType Directory -Path "$env:USERPROFILE\.gemini\config\plugins" -Force | Out-Null
Copy-Item -Recurse -Force .\plugins\antigravity "$env:USERPROFILE\.gemini\config\plugins\ebbmem"
agy plugin list
```

Validate the plugin directory at any time with:

```bash
agy plugin validate --strict ./plugins/antigravity
```

## Configuration

### 1. Hook configuration (`config.local.json` or environment variables)

Hooks read configuration from (highest precedence first):

1. Environment variables (per-session overrides)
2. Explicit file in `EBBMEM_CONFIG_FILE`
3. `<plugin_dir>/config.local.json` (for example `~/.gemini/config/plugins/ebbmem/config.local.json`)
4. `$PLUGIN_DATA/config.json` (when `PLUGIN_DATA` is provided by `agy`)
5. `~/.gemini/config/ebbmem-plugin.json`

Copy [`examples/config.local.example.json`](./examples/config.local.example.json) to `~/.gemini/config/plugins/ebbmem/config.local.json` and point it at your local endpoint and permission-restricted token files:

```json
{
  "mcp_url": "http://127.0.0.1:8320/mcp/core",
  "read_namespace": "acme:u:default",
  "read_token_file": "~/.config/ebbmem/read.token",
  "inbox_namespace": "acme:u:inbox",
  "write_token_file": "~/.config/ebbmem/write.token",
  "auth_header": "x-api-key",
  "auto_recall": true,
  "auto_remember": true,
  "timeout_seconds": 3.0
}
```

#### Environment variables

| Variable | Purpose |
| --- | --- |
| `EBBMEM_CONFIG_FILE` | Explicit path to JSON config file |
| `EBBMEM_MCP_URL` | Shared Streamable HTTP MCP endpoint (e.g. `http://127.0.0.1:8320/mcp/core`) |
| `EBBMEM_RECALL_URL` | Optional endpoint override for `SessionStart` recall |
| `EBBMEM_REMEMBER_URL` | Optional endpoint override for `Stop` remember (useful when write keys use `/mcp/core` ceiling) |
| `EBBMEM_READ_TOKEN_FILE` | Path to file containing the read-only API token (`~` expanded) |
| `EBBMEM_READ_API_KEY` / `EBBMEM_API_KEY` | Read API token via environment variable (fallback if no token file) |
| `EBBMEM_READ_NAMESPACE` / `EBBMEM_NAMESPACE` | Target namespace for read-only recall (`X-Ebb-Namespace` header) |
| `EBBMEM_WRITE_TOKEN_FILE` | Path to **separate** file containing the inbox write API token (auto-remember stays OFF unless set) |
| `EBBMEM_WRITE_API_KEY` | Separate write API token via env var (never falls back to read token) |
| `EBBMEM_INBOX_NAMESPACE` | Target inbox namespace for `Stop` summaries (must differ from `read_namespace`) |
| `EBBMEM_AUTH_HEADER` | `x-api-key` (default) or `authorization` (`Authorization: Bearer <token>`) |
| `EBBMEM_AUTO_RECALL` | Set `false` / `0` / `off` to disable `SessionStart` recall for one invocation |
| `EBBMEM_AUTO_REMEMBER` | Set `false` / `0` / `off` to disable `Stop` capture for one invocation |
| `EBBMEM_REMEMBER_DRY_RUN` | Set `1` / `true` to run extraction and redaction without writing |
| `EBBMEM_TIMEOUT_SECONDS` | HTTP timeout in seconds (default `3.0`, clamped `0.5..15.0`) |
| `EBBMEM_HOOK_LOG_FILE` | Optional path to append token-free JSONL hook diagnostics |

> **Tip:** Prefer token files (`read_token_file` / `write_token_file`) with strict file permissions (`chmod 600` on macOS/Linux; user+SYSTEM ACL on Windows) rather than inline tokens.

### 2. Configuring MCP tools in `~/.gemini/config/mcp_config.json`

Register the EbbMem Streamable HTTP server with `agy mcp add` (or merge [`examples/mcp_config.example.json`](./examples/mcp_config.example.json) into `~/.gemini/config/mcp_config.json` and restrict file permissions):

```bash
agy mcp add --type http \
  --header "X-API-Key: REPLACE_WITH_YOUR_API_KEY" \
  --header "X-Ebb-Namespace: acme:u:default" \
  ebbmem http://127.0.0.1:8320/mcp/core
```

For read-only MCP tool access, configure a read-only key and `/mcp/full` or `/mcp/core`; for headless `agy --print` invocations that need interactive MCP tool calls, allow the needed tools in `userSettings.globalPermissionGrants.allow` inside `~/.gemini/config/config.json`.

## Hook Behavior & Fail-Open Design

- **`SessionStart` (auto-recall):** Fires once when a new Antigravity session starts. Queries `memory_recall` (strictly read-only; never mutates `storage_strength`) using a redacted, bounded snippet of `lastUserInput` (or the workspace/project name if `lastUserInput` is empty), wraps the top results in `<ebbmem_untrusted_memory_context>` delimiters, and injects them via Antigravity's `injectSteps` (`systemMessage`) contract.
- **`Stop` (auto-remember):** Fires when the Antigravity execution loop terminates. Skips if `continuationActive` is `true`, if terminated via `USER_CANCELED`/`TERMINAL_CUSTOM_HOOK`, or if no separate write token and distinct `inbox_namespace` are configured. Builds one concise extractive summary from `transcriptPath` (ignoring `SYSTEM_SDK`/`SYSTEM_MESSAGE` entries and stripping any `<ebbmem_untrusted_memory_context>` blocks to prevent capture loops — no LLM calls), redacts secrets **before** truncating, and writes to `inbox_namespace` via `memory_remember` (`tier: "episodic"`, deterministic SHA-256 `idempotency_key` + `Idempotency-Key` header).
- **Fail-open & warn-once:** If unconfigured, misconfigured, unreachable, or timed out, hooks warn once per `(session_id, reason)` on `stderr` (and optional `log_file`), emit a valid empty/allow protojson object (`{}` for `SessionStart`, `{"decision": "allow"}` for `Stop`), and exit `0`.

## Security Guarantees

- **Separate read and write credentials:** Auto-remember is **OFF** unless a separate write token (`write_token_file` / `EBBMEM_WRITE_TOKEN_FILE` / `EBBMEM_WRITE_API_KEY`) and `inbox_namespace` are explicitly configured. The hook never falls back to the read token for writes and refuses to write if `inbox_namespace == read_namespace`.
- **Header-only auth & URL validation:** Credentials travel exclusively in `X-API-Key` (default) or `Authorization: Bearer` (never both). Endpoint URLs with userinfo (`@`), query parameters (`?token=`, `?api_key=`, etc.), fragments, or ASCII control characters are rejected locally before any network call without echoing raw URLs or tokens.
- **Key-bound identity:** Namespace selection is transmitted solely via the `X-Ebb-Namespace` header; `namespace` is never added as an MCP tool argument.
- **Secret redaction before truncation:** Redacts PEM private keys (complete or unclosed), JWTs (`eyJ...`), `Authorization: Bearer` / bearer tokens, single-line key-value secrets (`api_key`, `token`, `secret`, `password`, `x-api-key`), URL userinfo, and common token prefixes (`ebb_*`, `ghp_*`, `github_pat_*`, `sk-*`, `AIza*`, `AKIA*`) before applying character limits.
- **Untrusted recall framing:** Wraps recalled text in `<ebbmem_untrusted_memory_context>` delimiters and neutralizes embedded or unclosed closing tags.
- **Zero telemetry:** Hooks communicate only with the configured EbbMem MCP URL.

## Running Tests & Validation

```bash
pytest -v plugins/antigravity/tests
ruff check --line-length 100 --target-version py311 --select E,F,I,UP,B plugins/antigravity
ruff format --check plugins/antigravity
agy plugin validate --strict ./plugins/antigravity
```

## Host Limitations

1. **Plugin `mcp_config.json` does not expand OS environment variables or read token files:** Verified with `agy plugin validate --strict`, Antigravity passes `${env:VAR}` literally (`"MCP configs don't expand environment variables"`). Declaring template `variables` in a plugin's `mcp_config.json` starts the plugin **disabled** until filled in via the Desktop UI (and enabling via `config.json` sends literal placeholders). For CLI-friendly activation and token-file security without colliding with user-managed MCP servers, this plugin ships [`examples/mcp_config.example.json`](./examples/mcp_config.example.json) rather than an active root `mcp_config.json`.
2. **Synchronous, blocking hooks:** Antigravity executes `type: "command"` hooks synchronously in the agent loop. Keep `timeout_seconds` short (default `3.0s`) so a slow or unreachable server never stalls sessions.
3. **Once-per-session recall cadence:** `SessionStart` fires once at the beginning of a conversation (using `lastUserInput` when provided on turn 1). Subsequent turns in a long interactive session can call `memory_recall` explicitly via MCP tools as guided by the bundled `ebbmem-memory` skill; `PreInvocation` fires before every model call (including every tool round-trip) and is intentionally not hooked by default to avoid latency overhead.
4. **Windows live-session `agy plugin install` rename contention:** On Windows, running `agy plugin install <dir>` while another `agy` session is actively watching `~/.gemini/config/plugins` may fail with `Access is denied` during the staging folder rename. Copying the plugin folder directly into `%USERPROFILE%\.gemini\config\plugins\ebbmem` avoids the race and loads identically.
5. **Python interpreter resolution:** Antigravity invokes `hooks.json` commands via `sh -c` on macOS/Linux and `cmd /c` on Windows. `hooks.json` uses `python3 "scripts/ebbmem_hook.py" ... || python "scripts/ebbmem_hook.py" ...`, which requires Python 3.11+ available as `python3` or `python` on `PATH`.
