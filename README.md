# Othman — a calibrated personal assistant

**عثمان — مساعد شخصي بيعرف إمتى يقول ما بعرف**

Othman is a small **LangGraph** teaching project: a personal assistant that answers true/false statements with a confidence, learns from its
calibration mistakes, and says **"I don't know"** when it should. It uses the public Mizan MCP server's practice test
(`https://qants.fyi/mcp`) the same way any outside user would.

The repository and package remain [`calibrated-assistant`](https://github.com/calibrated-assistant/calibrated-assistant).

> The author of this project is affiliated with the Mizan project.

**Status: personal learning project, published under the MIT licence.** Results below are honest, including what did not work.

**Live static demo (no API key, no live model):** [calibrated-assistant.github.io/calibrated-assistant](https://calibrated-assistant.github.io/calibrated-assistant/)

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
* It uses nothing a stranger could not use: the public pool and `/v1/check` are the only Mizan endpoints involved, and `qants.fyi` is not on the fetch allowlist.

```bash
.venv/bin/python scripts/register_and_check.py dry-run-pool   # think about today's pool, send NOTHING (no key, no guard)
```

Honest limits: these estimators are simple and untested against resolved outcomes; the first pool answers will show how calibrated they are.
Pool submission itself is unchanged and still needs the guarded script and the owner's written approval.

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
