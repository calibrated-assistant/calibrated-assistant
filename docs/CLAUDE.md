# Using Othman from Claude (MCP)

Othman is an MCP **server**; Claude is the client and keeps its own brain.

| tool | what it does |
|---|---|
| `othman_ask` | a question or a true/false claim. If local sources cover it, answers only from them (citation; idk if not enough). Else `yes` / `no` / `idk` with a calibrated confidence |
| `othman_pool_preview` | today's Mizan pool and what Othman WOULD answer (dry run, nothing is submitted) |
| `othman_passport` | his public Mizan passport, summarised |
| `othman_memory` | remembered facts (`othman_remember`) plus calibration stats from resolved yes/no answers |
| `othman_about` | version, model, thresholds, sources folder, whether writes are enabled, public hosts, what he cannot do |
| `othman_analyze` | break a topic or text into points; each has a capped confidence (below 0.55 is uncertain; reasoning-only points max 0.70, the conclusion max its weakest basis; global cap 0.95) and a real source, or reasoning only. Replies in the topic's language |
| `othman_inspire` | labelled IDEAS (not facts) about a topic, with novelty/feasibility tags; never saved as memory |
| `othman_add_source` | teach him a field: ingest inline text (with a title) or a PDF/TXT/MD/EPUB from the allowed sources folder |
| `othman_list_sources` | list the local sources |
| `othman_remove_source` | delete one local source by id |
| `othman_remember` | store a short fact in the local notebook |
| `othman_task_add` | queue a background task (research, think, reflect, analyze, inspire, summarize, extract_facts, fetch_url, reminder; optional Jerusalem-time schedule). Runs on the box worker after sync. Write tool: off on `--http` unless allowed |
| (task kinds `think` / `reflect`) | `othman_task_add` with kind `think` runs the deep-reasoning pipeline, `reflect` the تأمل contemplation; the result includes the full chain in `othman_task_status` |
| `othman_task_list` / `othman_task_status` | list tasks / read one task's step log, result and confidence (read-only) |
| `othman_task_cancel` | cancel a task (a running one stops at its next step). Write tool |
| `othman_update_memory` | update a remembered fact by id |
| `othman_forget` | delete a remembered fact by id |

Write tools are **on** over stdio (Claude Desktop) and **off** over `--http` unless `OTHMAN_MCP_ALLOW_WRITE=1` or `--allow-write`.
`othman_analyze` and `othman_inspire` are read tools: they are available on both transports, including `--http`.
Every write is tagged `origin=claude`, timestamped, and appended to an audit log. Secret-shaped strings are refused, not stored.
There is still no tool that submits to the Mizan ledger, runs the practice test or issues a key. The Mizan client is wrapped so
only `mizan_pool`, `mizan_get_passport` and `mizan_status` exist for this server (tests enforce it), and every output is scrubbed
of secret-shaped strings.

### Local sources (how to teach him a field)

Tell Claude to add sources with `othman_add_source`, then ask with `othman_ask`. You can paste text, or drop a file in the
allowed sources folder and give its path:

* default folder: `~/Othman/sources` (Windows: `C:\Users\<you>\Othman\sources`). Created if missing. Override with `OTHMAN_SOURCES_DIR`.
* Paths outside that folder are refused.
* Indexes, notes and the audit log live in the app data dir: Windows `%LOCALAPPDATA%\calibrated-assistant`, Linux `~/.local/share/calibrated-assistant` (or `$XDG_DATA_HOME/calibrated-assistant`).
* Size limits: 20 MB per file, 200,000 characters of inline text, 40 sources / 8 million characters in the library. Write rate: 20/minute, 200/hour.

## Shared knowledge between Claude and Telegram (optional sync, off by default)

By default each copy of Othman keeps its own local library and notebook. Turn on sync to share what you teach
(sources, books, remembered facts) between Claude Desktop on a PC and the Telegram bot on a server.

* **Store:** a PRIVATE GitHub repository used only as data (recommended), or any shared folder.
* **Safe merging:** every change is one new, never-edited event file (`events/<time>-<device>-<id>.json.gz`).
  Records merge per item, newest wins; deletes are tombstones, so a late, older edit cannot bring a deleted item back.
  Two devices writing at once never overwrite each other.
* **Pull before read, push after write.** Offline writes wait in a local outbox and go out on the next pull.
  If the store is unreachable, Othman keeps answering from the local copy.
* **Not synced:** calibration memory (scored outcomes). Nothing here talks to Mizan.
* Othman refuses to run sync against a public repository, and the token is never logged.

| variable | value |
|---|---|
| `OTHMAN_SYNC` | `github` (or `dir`; unset/`off` = local only) |
| `OTHMAN_SYNC_REPO` | `owner/name` of the private repo |
| `OTHMAN_SYNC_TOKEN` | fine-grained token limited to that one repo, Contents: read and write |
| `OTHMAN_SYNC_DEVICE` | a short name, e.g. `pc` or `box` (optional) |
| `OTHMAN_SYNC_DIR` | folder path, for `dir` mode only |
| `OTHMAN_SYNC_INTERVAL` | seconds between pulls (default 15) |

`othman_about` shows the sync status (device, pending pushes, last error).

### Remembered facts that cite a paper

A fact stored with `othman_remember` counts as evidence (confidence may reach 0.95) when it cites a library source
whose `source_kind` is `file` or `url`. The link is stored on the fact (`cites`) and travels with sync.

* Matching: an explicit `source_id` / `cites` argument, an arXiv id in the fact (`2210.03629` or `arXiv:2210.03629`),
  or a distinctive paper title. A fact that cites nothing, cites a paper not in the library, or is marked
  «استنتاج كلود» stays capped at 0.70.
* Existing facts are linked automatically the first time `othman_memory` is called (and after each sync pull).
  `othman_memory` shows `cited_source`, `facts_linked` and `facts_capped`.

### Provenance and PDFs

* Every source records **who added it** (`added_by`: claude, telegram, cli) separately from **where the content came
  from** (`source_kind`): `file` (a document in the sources folder or sent on Telegram), `url` (text copied from a web
  page, with `source_url`), `user_text` (the user's own words) or `model_written` (text an assistant composed or
  summarised; the default for inline text from Claude). Only `file` and `url` count as evidence: an answer that rests on
  `user_text`, `model_written` or a remembered fact is capped at 0.70, like inference.
  A fifth kind, `preprint`, is an arXiv paper saved by the AI radar (`docs/AI_RADAR.md`): it is a claim, not a fact,
  so it is capped at 0.70 too, and the answer opens with «حسب بحث أولي لسا ما انراجع» and the paper's link. Older libraries are migrated in
  place (nothing is deleted; the old `origin` field is kept).
* PDFs are read with pypdf (pure Python, a normal dependency), so text PDFs work on Windows with nothing else installed;
  poppler's `pdftotext` is only a fallback. "Scanned" is reported only when a reader ran and found no text.
* The same text under another file (for example `paper.pdf` and the `paper.txt` extracted from it) is refused as a
  duplicate with the id of the copy already in the library. To swap one for the other, remove that id first.

On the Telegram host, non-secret settings (`OTHMAN_SYNC`, `OTHMAN_SYNC_REPO`, `OTHMAN_SYNC_DEVICE`, …) can live in
`~/.config/calibrated-assistant/sync.env` so a restart keeps sync on. `scripts/telegram_bot.sh` loads that file on
start. The token stays in the environment as `OTHMAN_SYNC_TOKEN` and is never written to that file.
The first pull and the initial upload run in the background: MCP `initialize` and `tools/list` do not wait on them.
Pushes to GitHub go in one commit per batch (Git Data API); a restart never rewrites an event that is already in the repo.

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
