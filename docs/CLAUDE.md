# Using Othman from Claude (MCP)

Othman is an MCP **server**; Claude is the client and keeps its own brain. Five read-only tools:

| tool | what it does |
|---|---|
| `othman_ask` | a true/false claim or forecast -> `yes` / `no` / `idk`, confidence, evidence, trace, public URLs fetched |
| `othman_pool_preview` | today's Mizan pool and what Othman WOULD answer (dry run, nothing is submitted) |
| `othman_passport` | his public Mizan passport, summarised |
| `othman_memory` | what his long-term memory has learned (calibration by category) |
| `othman_about` | version, model, thresholds, the public hosts he may read, what he cannot do |

There is no tool that writes anywhere: no ledger submission, no practice test, no key issuing. The Mizan client is wrapped so
only `mizan_pool`, `mizan_get_passport` and `mizan_status` exist for this server (tests enforce it), and every output is scrubbed
of secret-shaped strings.

## A. Claude Desktop (local, stdio)

Claude Desktop starts the server on your computer (`claude_desktop_config.json`). It does not use your shell PATH, so give the
absolute path to `uvx` (`which uvx` on macOS, `where uvx` on Windows; install uv first from https://docs.astral.sh/uv/).
See `docs/claude_desktop_config.example.json`. The language model needs your own Groq key (free at console.groq.com) in the
`env` block, which is plain text on disk; without it Othman still runs but answers `idk` unless a calculation tool or a
Mizan-style public-source forecast applies. Fully quit and reopen Claude Desktop after editing.

Config file: macOS `~/Library/Application Support/Claude/claude_desktop_config.json`, Windows `%APPDATA%\Claude\claude_desktop_config.json`.
Logs: macOS `~/Library/Logs/Claude/mcp*.log`, Windows `%APPDATA%\Claude\logs\mcp*.log`.

## B. claude.ai, Desktop and mobile through a remote custom connector (Streamable HTTP)

Claude reaches a remote connector from Anthropic's cloud, so the server must be on the public internet at an HTTPS URL on port 443.
A connector added once (Settings -> Connectors -> Add custom connector) is available in claude.ai, Desktop and the mobile apps.

```
OTHMAN_MCP_TOKEN='<at least 32 random characters>' GROQ_API_KEY='<key>' calibrated-assistant-mcp --http --host 0.0.0.0 --port 8780
```

Connector URL: `https://<your-host>/mcp/<OTHMAN_MCP_TOKEN>` (the URL is the secret). `Authorization: Bearer <token>` on `/mcp` is also accepted.
Hardening built in: POST only, stateless, token compared in constant time, wrong guesses throttled per client (10 a minute),
120 requests a minute overall, tool limits (10 a minute / 100 an hour / 400 a day for the expensive ones), 64 KB body cap, an
Origin check, no access log (the path is the secret) and log masking. It binds to 127.0.0.1 unless told otherwise.
Not built: OAuth (Claude supports it with dynamic client registration and `https://claude.ai/api/mcp/auth_callback`); it would
replace the secret URL if the connector ever needs per-user sign-in.

A `Dockerfile` is included for hosts that build from one. Nothing in this repo deploys anything.

## C. Hosting (Render, later a custom domain)

A `render.yaml` Blueprint names the service `othman-mcp` (free plan, Docker, binds `0.0.0.0:$PORT`).
Set `OTHMAN_MCP_TOKEN` and `GROQ_API_KEY` as Render secrets (`sync: false`). Optionally set
`OTHMAN_PUBLIC_BASE_URL` to the public origin (first `https://othman-mcp.onrender.com`, later a custom
domain) so `othman_about` can report it. This repo never deploys anything; connecting a Render account
and creating the service is a separate, approved step. The connector URL stays `https://<host>/mcp/<token>`.
