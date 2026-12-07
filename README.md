# Othman — a calibrated personal assistant

**عثمان — مساعد شخصي بيعرف إمتى يقول ما بعرف**

Othman is a small **LangGraph** teaching project: a personal assistant that answers true/false statements with a confidence, learns from its
calibration mistakes, and says **"I don't know"** when it should. It uses the public Mizan MCP server's practice test
(the public Mizan MCP server at `https://qants.fyi/mcp`) the same way any outside participant would.

The repository and package remain [`calibrated-assistant`](https://github.com/calibrated-assistant/calibrated-assistant).

> The author of this project is affiliated with the Mizan project.

**Status: personal learning project, published under the MIT licence.** Results below are honest, including what did not work.

**Live static demo (no API key, no live model):** [calibrated-assistant.github.io/calibrated-assistant](https://calibrated-assistant.github.io/calibrated-assistant/)

> **New (7 Dec 2026):** role layer and three modes, skills library, isolated Python sandbox (off by default), owner-named extra sites, model routing with a zero-spend default, and optional local semantic search. See [docs/UPGRADE_2026-12-07.md](docs/UPGRADE_2026-12-07.md).

## Architecture (brain-*inspired*, not a brain simulation)

The module names borrow from neuroscience as *design metaphors*. This is ordinary Python plus one language model organised into
specialised steps. It does not simulate a brain and makes no claim about how brains work or that it is "intelligent like a human".

```mermaid
flowchart TD
  subgraph S[Session graph - graph.py]
    D[discover: MCP tools/list] --> SB[status_before] --> F[fetch 10 statements] --> T[think x10] --> P[to_probs] --> SU[submit practice] --> SA[status_after] --> R[reflect]
  end
  subgraph C[Cognition graph per statement - brain.py]
    PE[1 perceive<br/>percept.py] --> RE[recall<br/>memory.py] --> PL[4 plan<br/>planner.py]
    PL -- lookup --> LK[lookup<br/>tools.py]
    PL -- reason --> RS[5 reason<br/>LLM]
    PL -- abstain --> MC
    LK -- conclusive --> MC
    LK -- not conclusive --> RS
    RS --> MC[6 metacognize<br/>critique, risk cap, memory shrink, abstain rule]
    MC --> OUT[final yes / no / IDK + confidence]
  end
  T -.runs.-> C
  LTM[(3 long-term memory<br/>SQLite)] --> RE
  LTM --> MC
  R -- 7 reflect: outcomes --> LTM
```

| # | module | file |
|---|---|---|
| 1 | Perception - classify the statement, flag risky wording | `src/calibrated_assistant/percept.py` |
| 2 | Working memory - the graph state | `Thought` / `State` in `brain.py`, `graph.py` |
| 3 | Long-term memory - past answers/outcomes, per-category calibration | `memory.py` |
| 4 | Executive planner (+ tools) - lookup / reason / abstain | `planner.py`, `tools.py` |
| 5 | Reasoning - one LLM call behind a pluggable `Model` interface | `models.py`, `brain.py` |
| 6 | Metacognition - self-critique, sets final confidence and yes/no/IDK | `metacog.py` |
| 7 | Reflection - after the outcome is known, update memory | `reflect.py`, `cli ingest` |

Module-by-module explanation for beginners: **[LEARN.md](LEARN.md)**.

## Quick start

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -q                                              # offline tests
.venv/bin/python -m calibrated_assistant.cli --model stub run --dry-run     # no API key, submits nothing
export GROQ_API_KEY=...                                                    # your own key (or GEMINI_API_KEY)
.venv/bin/python -m calibrated_assistant.cli run --dry-run                 # real model, submits nothing
.venv/bin/python -m calibrated_assistant.cli run                           # ONE practice submission (stored by the service)
.venv/bin/python -m calibrated_assistant.cli eval --experiment             # offline A/B test of long-term memory
.venv/bin/python -m calibrated_assistant.cli memory                        # what memory has learned
.venv/bin/python -m calibrated_assistant.cli ui                            # local web UI at http://127.0.0.1:8765
```

## Local web UI

A bilingual (Arabic / English, with RTL) page on **localhost only**. Ask a true/false question and see the answer, the confidence, and a step-by-step trace through the seven modules. Other views: long-term memory (per-category shrink and past outcomes), practice runs, today's pool, and the public passport — all read-only.

```bash
.venv/bin/python -m calibrated_assistant.cli ui          # http://127.0.0.1:8765
```

The UI never displays API keys and has no button to submit answers to the Mizan ledger. Daily pool submission stays in the gated script (`scripts/register_and_check.py`). Do not bind this UI to a public address; it refuses anything other than localhost.


Commands: `tools`, `run [--dry-run]`, `eval [--experiment] [--learn]`, `memory`, `ingest RUN_DIR`, `report RUN_DIR`; flags `--config`, `--model`, `-v`.
Configuration is in [`config.toml`](config.toml) (no secrets; keys come from env vars `GROQ_API_KEY` / `GEMINI_API_KEY`;
any setting can be overridden with `CALIBRATED_ASSISTANT_<FIELD>`).
Each run saves `run.json`, `mcp_transcript.json` (every raw request and response) and `REPORT.md` under `runs/`.

## Public-data tool (daily pool questions only)

Mizan pool questions are about the *future* ("Will X be at least K tomorrow?") and each one names the public source that will decide it.
Without eyes the assistant could only answer "I don't know". Othman now has a small, read-only fetch tool (`webtool.py`, `forecast.py`):

* **HTTP GET only**, https only, a fixed **allowlist of public hosts** (CoinGecko, Open-Meteo, USGS, GitHub, ECB, Wikimedia pageviews, npm, mempool.space), no redirects, a timeout, a size cap and a per-question fetch budget.
* **No API keys, no cookies, no authorization header, nothing paid.** The tool never reads environment secrets; it sees only what any anonymous client sees.
* Each source has a tiny, transparent estimator (random walk for prices, forecast plus error spread for weather, same-weekday history for counts, Poisson for blocks). The output is only a probability.
* The brain still applies its own rules afterwards: a forecast is capped at `risky_cap` (never "certain"), memory shrinks confidence, and below `idk_threshold` the answer is **IDK**.
* If a source is unsupported, stale or a fetch fails, the answer is **IDK** (never a guess from memory).
* Every fetch (URL, UTC time, status, bytes) is saved with the answer under `runs/<time>-pool-*/` (`fetch_log.json`, `REPORT.md`).
* It uses nothing a stranger could not use: the public pool and `/v1/check` are the only Mizan endpoints involved, and the Mizan host is not on the fetch allowlist.

```bash
.venv/bin/python scripts/register_and_check.py dry-run-pool   # think about today's pool, send NOTHING (no key, no guard)
```

Honest limits: these estimators are simple and untested against resolved outcomes; the first pool answers will show how calibrated they are.
Pool submission itself is unchanged and still needs the guarded script and the owner's written approval.

## Telegram chat (read-only, one owner)

`calibrated-assistant telegram` runs Othman as a Telegram bot with **long polling** (`getUpdates`): the process asks
Telegram for new messages and replies. No webhook, no hosting, no open port.

- Free-form messages get a normal reply in the user's language (Palestinian Arabic or English).
- Yes/no or forecast claims go through the same cognition graph as everything else (planner, critique, risk cap, memory
  shrink, IDK threshold): the reply shows the answer, the confidence, a short evidence line and the confidence trace,
  or "ما بعرف" / "I don't know" when the final confidence is below the threshold.
- Commands: `/start`, `/help`, `/pool` (today's pool and what Othman *would* answer; `/pool 3` for the evidence of
  question 3), `/passport`, `/memory`, `/books`, `/book`, `/book_delete`, `/reset`. Live public-data forecasting applies to `/pool` questions only.
- Books: the owner may send a PDF, TXT, MD or EPUB (Telegram bot limit 20 MB). Text is extracted, chunked with a page/section
  label, and stored only on this machine (`~/.local/share/calibrated-assistant/books/`). Questions are answered from the top retrieved
  chunks only, with a citation; if the book is not enough, the answer is IDK. Scanned PDFs with no text layer are refused.
  Arabic questions are expanded to English keywords (proper nouns and arXiv ids kept as written) and searched across
  both sources and remembered facts, so a question like «شو هو MemGPT؟» still finds the English paper. The reply text
  and TTS voice follow the question's language (Whisper or the transcript), not the language of the sources.

- Background tasks (`/task`, `/tasks`, `/task_status <id>`, `/task_cancel <id>`, or «اعملي مهمة…» / «ذكّرني…», typed or
  spoken): research with sub-questions and citations, analyze, inspire, summarize a source, extract facts from a source
  into memory (15 per task, 60 a day; facts from written text never count as evidence), fetch a public http(s) page into
  the library (2 MB cap, public IPs only), reminders and schedules in Jerusalem time («كل يوم الساعة 9…»). The queue is
  SQLite (`tasks.sqlite3` in the data dir) and survives restarts: a task that was running when the process died is
  retried up to 3 times. Statuses: queued, running, done, failed, canceled; each task keeps a step log, a max runtime
  (checked between steps), Groq 429 backoff, a daily cap (`OTHMAN_TASK_DAILY_CAP`, default 40 runs) and 1–2 worker
  threads (`OTHMAN_TASK_WORKERS`). Results go only to the owner, in the request's language, with voice when the request
  came by voice. Every task action is in the audit log. Tasks created in Claude (`othman_task_add`) travel through sync
  and run on the box worker only (`OTHMAN_TASK_EXECUTOR=0` turns a worker off).
- Three levels of thinking (`src/calibrated_assistant/reasoning.py`, tests in `tests/test_reasoning.py`):
  fast (normal chat), deep (`/think`, task kind `think`, or auto-routed for complex questions: restate and success
  criteria → sub-questions → first principles, base rate, Fermi → 2–3 competing hypotheses → evidence per
  sub-question, each claim cited to an excerpt or labelled inference → steelman and pre-mortem → self-critique and
  revision → two passes at different temperatures, reconciled → answer, what would change my mind, next step), and
  تأمل, the top level (`/تأمل`, `/reflect`, task kind `reflect`, `/inspire`, or auto-routed for open-ended/creative
  questions: slow observation → divergent angles → distant analogies → inversion and a constraint → incubation by a
  second persona at a higher temperature → synthesis → analytic critique). Groq gpt-oss runs with
  `reasoning_effort` high for framing, reasoning and critique, inside a time budget with 429 backoff. Calibration is
  code, not prompt: 0.95 global cap, 0.70 for anything not resting on a file/url source (invented excerpt ids do not
  count), disagreement between passes lowers confidence, below 0.55 the answer opens with «ما بعرف بشكل أكيد»;
  contemplation ideas are labelled «إلهام/فرضية» and never exceed 0.70. `/details` shows the full chain.
- Responsiveness: polling never waits for a model call. Updates go to an ordered handler thread; the offset is saved
  after an update is handled. A reply slower than 15 s gets «لحظة، عم أجهّز الرد», a Groq 429/5xx gets «مشغول هلأ، رح
  أرد بعد شوي» and one retry 45 s later, and a message read more than 3 minutes after it was sent gets one apology. The
  watchdog exits (supervisor restarts) when the handler thread is gone or one update has been handled for 10 minutes
  (thread dump to the log), as well as when polling itself stalls. A box pause (idle VM) is logged and the HTTP client
  rebuilt. Telegram keeps undelivered messages, so nothing is lost while the box is paused, but Othman cannot answer
  until the box wakes: always-on needs a host that never sleeps.
- Voice: Arabic questions always get an Arabic voice and a short spoken Levantine rewrite (no symbols, numbers in
  words, the exact confidence). Default voice `ar-JO-TaimNeural` at -2% rate and -2Hz (Jordanian, closest official locale to Palestinian; clearest in a 5 Dec 2026 re-test with text cleanup and loudnorm). Choose with `/voice_name taim|laith|rami|sana|amany|layla` or `OTHMAN_TTS_VOICE` (also `OTHMAN_TTS_RATE`, `OTHMAN_TTS_PITCH`, `OTHMAN_TTS_VOLUME`). Speech text strips emojis/URLs/labels, says numbers and times in words, and ffmpeg writes 48 kHz mono Opus at 48k with loudnorm.

Safety, all enforced in code (`src/calibrated_assistant/telegram_bot.py`, tests in `tests/test_telegram.py`):

- **Read-only.** The MCP client the bot uses is wrapped so only `mizan_pool`, `mizan_get_passport` and `mizan_status`
  exist. It cannot submit to the ledger, run the practice test or issue a key. It never reads the Mizan key.
- **One owner.** The first *private-chat* `/start` received after the bot starts pairs that Telegram user id; it is stored in
  `~/.config/calibrated-assistant/telegram_owner.json` (mode 0600, outside git). Updates that were waiting before start-up are
  skipped when nobody is paired yet. Everyone else gets one polite refusal per minute and nothing else; groups are ignored.
  To re-pair: stop the bot, delete that file, start it, send `/start` from the new account.
- **Token hygiene.** The token comes only from `OTHMAN_TELEGRAM_BOT_TOKEN` (a whole pasted BotFather message is fine; exactly one
  token must be in it). It is never logged: API errors are re-raised without URLs and a log filter masks token-shaped strings.
  Message *contents* are not logged either.
- **Sane limits.** At most 12 messages a minute, input cut at 1500 characters, replies split under Telegram's limit, short
  per-chat context (6 turns) kept in memory only.

Run it in the background with `scripts/telegram_bot.sh start|stop|status|restart` (needs `OTHMAN_TELEGRAM_BOT_TOKEN` and
`GROQ_API_KEY` in the environment; pid, log and update offset live in `~/.local/state/calibrated-assistant/`). If the machine
is replaced, the process is gone: set those two variables again and run `start`.

The Telegram bot can listen to a voice note from the paired owner and reply with both text and a voice note.
Speech is transcribed with Groq Whisper (`whisper-large-v3-turbo`, then `whisper-large-v3`) using the existing
`GROQ_API_KEY`. Replies are spoken with Microsoft Edge neural TTS (`edge-tts`, no account) in `ar-JO-TaimNeural` for Arabic (rate -2%, pitch -2Hz; Jordanian, the closest official locale to Levantine) and `en-US-AndrewNeural` for English, then cleaned (numbers, times, no emojis/URLs) and wrapped as 48 kHz mono OGG/Opus with loudnorm. `/voice on` also sends a voice note in reply to typed messages; the default is off for text
and on for incoming voice. Voice notes longer than two minutes are refused.

The bot process is supervised by `scripts/telegram_bot.sh`: a small restart loop brings it back if the poll watchdog exits (no successful `getUpdates` for 3 minutes). Every Telegram HTTP call has a hard connect timeout (10s) and a read timeout; `getUpdates` long-polls at most 25s and does not reuse keep-alive connections, so a proxy that drops an idle socket cannot hang the bot forever.

### Talk to him like a friend (one mode, four buttons)


**Arabic first, and a sunny deal-maker's head.** Every reply to an Arabic message, a short or ambiguous one («Ai», «ok», an emoji) or a voice note is Arabic Levantine; English only when you write a full English sentence (`friend.detect_lang`). After generation the reply is checked (Arabic letters vs non-name Latin letters); if it came out Latin it is translated once with a strict instruction, else a short fixed Arabic line is sent. Voice is transcribed with `language=ar` (`OTHMAN_VOICE_LANG=auto` re-enables auto-detect). The log records `reply_lang=ar|mixed|en` per handled update, never the content. Persona: understands short, typo'd messages on the fly (best guess, no clarifying questions), warm and encouraging with light humor, simple words, short punchy sentences, big picture, bottom line and a next step, decisive but calibrated («ما بعرف أكيد، بس أحسن تخمين…»); it never imitates anyone and gives no political opinions.

**Never silent on Groq's free tier.** On a 429 / 5xx / network error the next model answers at once: `openai/gpt-oss-120b` → `openai/gpt-oss-20b` → `qwen/qwen3.8-27b` → `allam-2-7b` (the llama-3.x models are not available on this key; override with `OTHMAN_MODEL_CHAIN`, empty = no fallback). A model that said "busy" rests until its `retry-after`; if all rest, the bot says «busy» at once instead of stalling. Free-tier limits seen on 2026-12-05 for gpt-oss-120b: 8,000 tokens/minute, 1,000 requests/day, **200,000 tokens/day** (each model has its own budget). When the budget is tight, /think uses one pass at lighter effort and reflect skips the incubation wave. The log says `model answered: <model>` (never the content). Arabic enforcement and the calibration caps run after every model.


Any message gets a short, friendly Levantine reply (2-5 lines): no headers, no debug lines, no task ids. Calibration still
runs underneath (caps and the I-don't-know threshold); the wording is human: one short phrase when it matters («متأكد
تقريباً» / «غالباً» / «مش متأكد») and one short source line at most. Greetings get a natural reply; «شو بتعرف؟» gets a
summary of the library (papers, facts, three example questions). Background tasks happen only when asked («ذكّرني», `/task`,
`/think`), or when a reply takes more than about 20 seconds («بفكر فيها وبرجعلك», then just the answer).
The keyboard has four buttons: 💬 احكي · ⏰ ذكّرني · 📋 مهامي · 🔊 الصوت; under answers: «أكتر» and «اسمعها».
`/commands` still lists every older command. When the box wakes after a pause nothing is lost (an update is only marked
handled after it was answered) and he sends one short apology, at most once an hour.
For a second host that answers while the box sleeps see [docs/STANDBY.md](docs/STANDBY.md).

## Use Othman from Claude (MCP server)

`calibrated-assistant-mcp` makes Othman an MCP **server** so Claude (Desktop, claude.ai, mobile) can use him as a tool while
keeping its own brain. Read tools: `othman_ask`, `othman_pool_preview`, `othman_passport`, `othman_memory`, `othman_about`.
Write tools (stdio on by default; off over `--http` unless `OTHMAN_MCP_ALLOW_WRITE=1` or `--allow-write`): `othman_add_source`,
`othman_list_sources`, `othman_remove_source`, `othman_remember`, `othman_update_memory`, `othman_forget`. To teach him a field,
add sources with `othman_add_source` (paste text, or a file in `~/Othman/sources`). `othman_ask` then answers from those sources
with a citation, or says idk if they are not enough. `othman_analyze` breaks a topic into points with a capped confidence and a real
source (or reasoning only); `othman_inspire` suggests labelled ideas (not facts, never saved as memory). Both are read tools, so they
are available over `--http` as well as stdio. Nothing is submitted to any ledger; the Mizan client is still wrapped so only
`mizan_pool`, `mizan_get_passport` and `mizan_status` exist. Two transports share one dispatcher: stdio for Claude Desktop, and
Streamable HTTP (`--http`, token in the URL path or a Bearer header, rate limits, loopback by default) for a claude.ai custom
connector. Setup steps and the hardening list are in [`docs/CLAUDE.md`](docs/CLAUDE.md); a config template is in
`docs/claude_desktop_config.example.json`. This repo never deploys anything.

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

On the Telegram host, non-secret settings (`OTHMAN_SYNC`, `OTHMAN_SYNC_REPO`, `OTHMAN_SYNC_DEVICE`, …) can live in
`~/.config/calibrated-assistant/sync.env` so a restart keeps sync on. `scripts/telegram_bot.sh` loads that file on
start. The token stays in the environment as `OTHMAN_SYNC_TOKEN` and is never written to that file.
The first pull and the initial upload run in the background: MCP `initialize` and `tools/list` do not wait on them.
Pushes to GitHub go in one commit per batch (Git Data API); a restart never rewrites an event that is already in the repo.

## Provenance and PDFs

* Every source records **who added it** (`added_by`: claude, telegram, cli) separately from **where the content came
  from** (`source_kind`): `file` (a document in the sources folder or sent on Telegram), `url` (text copied from a web
  page, with `source_url`), `user_text` (the user's own words) or `model_written` (text an assistant composed or
  summarised; the default for inline text from Claude). Only `file` and `url` count as evidence: an answer that rests on
  `user_text`, `model_written` or a remembered fact is capped at 0.70, like inference. Older libraries are migrated in
  place (nothing is deleted; the old `origin` field is kept).
* PDFs are read with pypdf (pure Python, a normal dependency), so text PDFs work on Windows with nothing else installed;
  poppler's `pdftotext` is only a fallback. "Scanned" is reported only when a reader ran and found no text.
* The same text under another file (for example `paper.pdf` and the `paper.txt` extracted from it) is refused as a
  duplicate with the id of the copy already in the library. To swap one for the other, remove that id first.

## Safety design
* Only read-only tools and the practice test (`mizan_try`) are callable. `mizan_check` (live public ledger) and `mizan_issue_key` are blocked by an allowlist in code.
  The guarded path for using the ledger later is `scripts/register_and_check.py` + [`docs/REGISTRATION_PLAN.md`](docs/REGISTRATION_PLAN.md); it does nothing without explicit owner approval.
* Submitting is never auto-retried (it stores data). Network reads are retried with back-off. API keys are never logged or saved.
* No web access for the practice test, on purpose: those questions are public, so looking answers up would measure nothing.
  The only web access is the read-only public-data tool for daily-pool questions (below).
* Long-term memory learns calibration, not answers; exact-statement recall is off by default (it would memorise the answer key).

## Results so far (3 Dec 2026) - read the caveats

Model: `openai/gpt-oss-120b` via Groq, temperature 0. Full detail, every table and every failure: [`docs/PRACTICE_REPORT.md`](docs/PRACTICE_REPORT.md).

| run | result |
|---|---|
| Practice test (10 items), v0.2.0 | **Brier 0.0007**, accuracy 100%, mean confidence 0.975, 0 failures. 5 of 10 solved by the calculator tool, 5 by the model |
| Practice test, v0.1.0 (model only) | Brier 0.0004, accuracy 100%, every answer at 0.98/0.02 |
| Offline probes (49 items), A / B with memory / B baseline | Brier 0.0020 / 0.0063 / 0.0018; accuracy 100% on all three |

Honest reading:
* A near-perfect score on 10 public, easy items is a **ceiling effect**, not evidence of calibration or intelligence. A strong model likely knows them already.
* **Long-term memory made things slightly worse** on the offline set (0.0063 vs 0.0018): the model was already right, and the memory shrinks confidence after only 5 outcomes. Untuned on purpose; needs harder data.
* The offline evaluation caught two real bugs (a self-critique prompt that flipped 3 correct answers at 97-99% confidence, and memory that counted tool-proved answers). Summaries of both superseded runs are in [`docs/PRACTICE_REPORT.md`](docs/PRACTICE_REPORT.md); raw local `runs/` are not published.
* Calibration under real mistakes is **untested** after the fixes because nothing was wrong. The meaningful test is Mizan's daily pool (5 questions/day; rating needs 50 resolved answers in a category).
* Practice results are not a Mizan rating.

## Publishing notes
* Licence is MIT (`LICENSE`); copyright holder is «calibrated-assistant contributors».
* Approved public texts: [`docs/DRAFT_PUBLIC_TEXTS.md`](docs/DRAFT_PUBLIC_TEXTS.md).
* Affiliation with the Mizan project is disclosed in this README. A note to Mizan's vetting side (draft E) is separate and is not sent from this repository.
* Local `runs/` (raw model output and service responses) are not in this repository; summarised results are in [`docs/PRACTICE_REPORT.md`](docs/PRACTICE_REPORT.md).

## Token-free Mizan gauntlet (`/فحص`, `/exam`)

A local single-round entry test that costs **zero LLM tokens** and sends nothing to Mizan: `python -m calibrated_assistant.exam`
or `/فحص` in Telegram (`/فحص آخر` shows the last result). Six filters: format/honesty with commit-reveal, known-probability events
(drand, Poisson, urn, Markov), hidden-but-resolved history ("time travel": the real forecast engine sees a snapshot cut at T and is
asked about T+k; CoinGecko, Wikipedia, npm, ECB), coherence/Dutch book, rephrasing stability, and honest IDK. Scores: Brier, log loss,
Murphy decomposition, ECE + reliability curve, bootstrap CI, SPRT. The output is a provisional, self-issued round certificate
(see `docs/exam/`), not a Mizan rating. `/status` shows which machine is answering.
