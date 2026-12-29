# Foxclaw Configuration Guide

All secrets are configured in the `.env` file at the project root, never hardcoded. This keeps secrets out of distributed code and gives you a single place to change them.

## Three steps to start

1. **Copy the template**

   Copy `.env.example` from the project root and rename it to `.env`:

   ```powershell
   Copy-Item .env.example .env    # Windows
   cp .env.example .env           # macOS / Linux
   ```

2. **Fill in your key** (open `.env` in a text editor, enter the value after the `=`, without quotes)

3. **Start**

   ```powershell
   foxclaw serve
   foxclaw config check           # read-only check for misspelled keys, wrong types, conflicting combinations
   ```

   Open http://localhost:8000 in your browser (listens on `127.0.0.1:8000` by default; `--host` / `--port` can change this).

Check the startup log to confirm:

- `✓ 已加载配置文件 .env` — `.env` was loaded (not printed when `FOXCLAW_SKIP_DOTENV=1` is set)
- `✓ 模型路由: <provider>（<model>）` — the parentheses show the active model
- If a fallback notice appears — the reason (missing key or library) is included

## Keys

### LLM providers (configure at least one for real operation)

Configure any one and the system detects it automatically. Default detection order: Claude → GPT → DeepSeek → Gemini → Qwen → Local → MiniMax → generic OpenAI-compatible.

To specify explicitly, use `LLM_PROVIDER` (old name `FOXCLAW_PROVIDER` still works) and `LLM_MODEL` (old name `FOXCLAW_MODEL` is deprecated).

| Setting | Model | Get a key at | Notes |
|---------|-------|--------------|-------|
| `DEEPSEEK_API_KEY` | DeepSeek | platform.deepseek.com | |
| `ANTHROPIC_API_KEY` | Claude | console.anthropic.com | |
| `OPENAI_API_KEY` | GPT | platform.openai.com | |
| `GOOGLE_API_KEY` | Gemini | aistudio.google.com | Requires `pip install -e ".[gemini]"` |
| `DASHSCOPE_API_KEY` | Qwen | dashscope.aliyun.com | |
| `LOCAL_LLM_BASE` | Local model | Ollama / vLLM address | e.g. `http://localhost:11434/v1` |
| `MINIMAX_API_KEY` + `MINIMAX_GROUP_ID` | MiniMax | platform.minimaxi.com | Both required |
| `LLM_API_KEY` + `LLM_BASE_URL` | Generic OpenAI-compatible | Self-hosted or third-party compatible endpoint | Both required |

The `openai` and `anthropic` SDKs are installed with the project; no separate install is needed. You can run without any model key, but LLM replies will be placeholder text and some semantic features will be simplified.

Travel distances are estimated as straight lines between coordinates and drawn as a schematic on the frontend; no map key is needed.

### Embedding model (leave blank to use the built-in default)

Semantic search for memory and the knowledge base uses this. When left blank, the built-in default is used, downloaded automatically on first start and available offline afterwards. Changing the model makes stored vectors dimensionally incompatible; the startup warning asks you to rebuild the index.

| Setting | Description | Default |
|---------|-------------|---------|
| `EMBEDDING_MODEL` | Embedding model name | Built-in default |
| `HKC_EMBEDDING` | Vector backend: `auto` local-first / `local` force local / `stub` disable semantics / `tei` remote service | `auto` |
| `HKC_EMBEDDING_URL` | Remote service address in `tei` mode | `http://localhost:8080` |
| `HKC_EMBEDDING_MODEL` | Model used only by HKC; blank follows `EMBEDDING_MODEL` | Blank |

### Runtime settings (optional)

| Setting | Description | Default |
|---------|-------------|---------|
| `FOXCLAW_DATA_DIR` | Data directory | `./foxclaw_data` |
| `HKC_DATA_DIR` | Knowledge base data directory | `./hkc_data` |
| `FOXCLAW_PORT` | HTTP listen port | `8000` |
| `FOXCLAW_CONTEXT_MAX_TOKENS` | Context limit per LLM call; exceeds trigger staged compression; 0 disables compression | `6000` |
| `FOXCLAW_TOOL_TIMEOUT` | Hard timeout per tool call (seconds); timed-out steps are skipped | `45` |
| `FOXCLAW_TOOL_TIER` | Tool schema tiering: `core` sends only core tools up front and loads perception tools on demand; `all` sends everything | `all` |
| `FOXCLAW_UPDATE_CHECK` | Set to 1 to check for a new version once at startup (24h cache); off by default | `0` |

### Knowledge base tuning (usually unchanged)

| Setting | Description | Default |
|---------|-------------|---------|
| `HKC_MAX_CHUNKS_PER_DOC` | Maximum chunks per document; 0 or negative means unlimited | `800` |
| `HKC_EXTRACT_CONCURRENCY` | Extraction concurrency | `4` |
| `HKC_EXTRACT_BATCH` | Items per batch | `1` |
| `HKC_LLM_TIMEOUT` | LLM timeout per extraction (seconds) | `60` |
| `HKC_VECTOR_IVF_THRESHOLD` | Upgrade index Flat → IVF above this vector count; 0 disables | `10000` |
| `HKC_EMB_TORCH_THREADS` | Embedding compute threads | `2` |

### Memory backend

| Setting | Description | Default |
|---------|-------------|---------|
| `FOXCLAW_MEMORY_BACKEND` | `hmr` or `vecrecall`; switching does not migrate old data, and switching back preserves it | `hmr` |
| `FOXCLAW_MEMORY_CHAIN` | 1 = write a sha256 block hash chain per memory (vecrecall only, roughly doubles storage) | `0` |

### Execution mode

Write operations can run locally or be handled by a governed execution service:

| Setting | Description | Default |
|---------|-------------|---------|
| `FOXCLAW_EXECUTION_BACKEND` | Write mode: `local`, `serve` (governed), `auto`; read-only operations always run locally | `local` |
| `FOXCLAW_ADMIN_TOKEN` | Required to switch execution mode at runtime; when blank, runtime mode switching is refused | Blank |
| `FOXCLAW_SERVE_URL` | Governance service address | Blank |
| `FOXCLAW_SERVE_TOKEN` | Credential for the governance service; takes precedence over `FOXCLAW_SERVE_TOKEN_FILE` | Blank |
| `FOXCLAW_SERVE_TOKEN_FILE` | Credential file path; read only when the above is unset, whitespace stripped | Blank |
| `FOXCLAW_SERVE_HEALTH_INTERVAL` | Health check interval (seconds) | `30` |
| `FOXCLAW_SERVE_STRICT_DOWNGRADE` | Set to 1 to enable strict downgrade protection: `auto` refuses local fallback when Serve is unhealthy; blank keeps the default fallback | Blank |

Operations requiring audit never run locally, and unavailability of the governance service does not bypass safety restrictions. Do not put credentials in code, logs, or shared configuration; point `FOXCLAW_SERVE_TOKEN_FILE` to a file readable only by the service account.

### Desktop scope

| Setting | Description | Default |
|---------|-------------|---------|
| `FOXCLAW_TOOL_USE` | Agent tool loop; set `0` to disable, providers without tools fall back automatically | `1` |
| `FOXCLAW_DESKTOP_ROOTS` | Working directories allowed for file and shell operations | User home + system temp |
| `FOXCLAW_OBSERVE_ALLOW` | Screen-awareness allowlist, comma-separated `source:scope`; blank uses defaults | `screen:*`, `windows:*`, `uia:*`, `ocr:*` |
| `FOXCLAW_DESKTOP_ACT_DENY` | High-risk actions denied by default; blank uses defaults | Delete files, run shell |
| `FOXCLAW_BROWSER_HEADLESS` | Headless browser mode; `=0` shows the window | `1` |
| `FOXCLAW_OBSERVE_DENY` | Screen-awareness denylist in `source:scope` form, takes precedence over the allowlist | Blank |
| `FOXCLAW_DESKTOP_ACT_ASK` / `FOXCLAW_DESKTOP_ACT_DENY` | Desktop actions requiring confirmation / denied by default | Built-in defaults |
| `FOXCLAW_BROWSER_ACT_ASK` / `FOXCLAW_BROWSER_ACT_DENY` | Browser actions requiring confirmation / denied by default | Built-in defaults |
| `FOXCLAW_DESKTOP_PROTECT` | Additional protected sensitive paths | Built-in defaults |
| `FOXCLAW_BROWSER_GUARD_REQUESTS` | Browser network request guard | On |

Sensitive directories and credential files remain protected regardless of these settings. Every write operation still requires separate confirmation, valid once.

### Computer-use backends (optional)

| Setting | Description | Default |
|---------|-------------|---------|
| `FOXCLAW_CUA_BACKEND` | Enable pluggable computer-use model backends (`1` = on) | Off |
| `FOXCLAW_CUA_ALLOW_CLOUD` | Allow cloud computer-use backends; off by default | Off |
| `FOXCLAW_CUA_PROVIDER` | Force a specific cloud provider for computer-use; blank chooses automatically | Blank |
| `FOXCLAW_CUA_BACKEND_MODEL` | Override the cloud backend model name | Blank |
| `FOXCLAW_CUA_MASK_REGIONS` | Screen regions to mask before sending screenshots, as a JSON array of `{"x","y","width","height"}` pixel rectangles | Blank |
| `FOXCLAW_CUA_AUTO_MASK` | Automatically mask sensitive input fields before cloud screenshots (`0` = off) | On |

Cloud backends are disabled by default. Screenshots are sent to the selected provider only after you enable cloud access and masking; when masking fails, nothing is sent.

### Security and deployment (optional)

| Setting | Description | Default |
|---------|-------------|---------|
| `FOXCLAW_API_KEY` | When set, non-local API requests require the `X-API-Key` header; local requests are exempt by default | None |
| `FOXCLAW_LOOPBACK_BYPASS` | Set to 0 to require the key even locally (the frontend does not send one, so browser access returns 401) | `1` |
| `FOXCLAW_CORS_ORIGINS` | Comma-separated allowed origins; blank allows loopback only, `*` allows all (dangerous) | Blank |
| `FOXCLAW_ALLOWED_HOSTS` | Comma-separated Host allowlist; use this for custom domains or reverse proxies | Blank |
| `FOXCLAW_BROWSER_ALLOW_PRIVATE` | Set to 1 to allow the agent to access LAN addresses | `0` |

The service listens on localhost only by default; set an access key before exposing it externally.

### Channels

| Setting | Description | Default |
|---------|-------------|---------|
| `FOXCLAW_CHANNEL_TRUSTED_SENDERS` | Only listed senders are treated as instructions; others are wrapped as untrusted data. Supports `sender_id` / `channel:sender_id` / `channel:*` | Blank |
| `FOXCLAW_CHANNEL_TRUST_ALL` | Explicitly trust all senders on all channels; set only if you understand the consequences | Blank |
| `FOXCLAW_CHANNEL_SIGNING_SECRET` | HMAC secret shared with a self-hosted gateway; blank means no signing. Once set, failed signing blocks sending | Blank |
| `FOXCLAW_CHANNEL_SIGNING_KEY_ID` | Key rotation identifier; sent with the signature but not included in its computation | Blank |
| `FOXCLAW_TRUSTED_MODE` | Set to 1 so callers passing `mode="trusted"` may skip confirmation steps | Blank |

### Credential storage (headless deployments)

The custody chain for API keys / MCP headers / chat credentials is **OS keyring → encrypted file vault**; if neither is available, saving is **refused** (fail-closed), with no reversible obfuscation fallback. Desktop environments (Windows, macOS, Linux with a desktop session) are safe by default and need no configuration.

| Setting | Description | Default |
|---------|-------------|---------|
| `FOXCLAW_CRED_VAULT` | Broker vault backend: `keyring` / `file` / `memory` (tests only) | `keyring` |
| `FOXCLAW_CRED_VAULT_KEY` | Encrypted vault master key (32-byte hex). Injecting this on a headless machine enables persistence | None |
| `FOXCLAW_CRED_VAULT_FILE` | Encrypted vault file path | `<data dir>/credential_vault_<ns>.bin` |
| `FOXCLAW_CREDENTIAL_BROKER` | 1 = credential isolation: chat credentials go through a loopback proxy, the SDK holds only a session token, and raw keys stay out of the main process | Off |

The headless master key must come from outside the vault's disk/permission domain: systemd `LoadCredentialEncrypted` or KMS injection is recommended; do not store it in cleartext on the same disk as the data directory. Without a master key and without a keyring, saving credentials returns 503 (with guidance in the error); previously saved features need reconfiguration after restart.

### Content guard

| Setting | Description | Default |
|---------|-------------|---------|
| `FOXCLAW_CONTENT_GUARD_MODE` | `enforce` block / `audit` log only / `off` disabled | `enforce` |
| `FOXCLAW_CONTENT_LEXICON` | External lexicon file paths, comma-separated | None |
| `FOXCLAW_SENSITIVE_WRITE_MODE` | Sensitive memory writes: `audit` / `warn` (log and warn, no block) / `enforce` (send for confirmation) | `warn` |

See [CONTENT_GUARD.md](CONTENT_GUARD.md) / [CONTENT_GUARD_CN.md](CONTENT_GUARD_CN.md).

### Other

| Setting | Description | Default |
|---------|-------------|---------|
| `FOXCLAW_SHADOW_ROUNDS` | Harness shadow calibration rounds; smaller enters blocking mode sooner | `20` |
| `FOXCLAW_UPDATE_CHECK` | Set to 1 to check for a new version once at startup (24h cache) | `0` |
| `FOXCLAW_TRACE_SLOW_MS` / `FOXCLAW_TRACE_SAMPLE` / `FOXCLAW_TRACE_RETAIN` | Slow-request threshold (ms), sampling rate, retained entries | `1000` / `0` / `5000` |
| `FOXCLAW_GATEWAY` / `FOXCLAW_GATEWAY_RATE` / `FOXCLAW_GATEWAY_QUOTA` | Gateway throttle switch, rate, quota | default / `600` / `20000` |
| `FOXCLAW_LLM_COOLDOWN` | Retry cooldown base after a provider failure (seconds) | `20` |
| `FOXCLAW_CLAWHUB_REGISTRY` | ClawHub address used by `foxclaw skills install` | `https://clawhub.ai` |
| `FOXCLAW_IMPORT_ROOTS` | Additional allowed import directories (comma-separated) | Blank (data directory only) |
| `FOXCLAW_MCP_SERVER` | Set to 1 to expose an MCP endpoint at startup for external agents | `0` |
| `HF_HUB_OFFLINE` | Set to 1 to skip online model version checks (do not enable before the model is downloaded) | Unset |

## Security notes

- `.env` is in `.gitignore` and will not be committed or distributed with the code
- Do not share `.env` or upload it to a public repository
- If a key leaks, reset it on the provider's platform (revoke the old one, generate a new one)
- The service listens on localhost only by default; set an access key before exposing it externally

## FAQ

**Q: Startup shows stub fallback even though I configured a key?**

- Check the fallback reason in the log
- Make sure `.env` is at the project root (next to `pyproject.toml`), not inside `foxclaw/`
- Make sure there are no quotes or extra spaces after the `=`
- When forcing a provider, check that `LLM_PROVIDER` does not contain an unsupported value

**Q: The travel map is empty?**

- No coordinates on the itinerary points → a "no coordinates" notice is shown; the schematic is drawn once coordinates are filled in
- Coordinate order is longitude, latitude

**Q: Port already in use (10048)?**

- A previous process is still running. Stop it and restart, or use `--port` to pick another port
