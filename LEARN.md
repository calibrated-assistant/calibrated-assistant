# LEARN.md - LangGraph from zero, using this project

This project is **Othman** (عثمان), a calibrated personal assistant. The package and CLI remain `calibrated-assistant`.

You do not need to know LangGraph, agents or MCP. Read in order, run the commands, change one thing at a time.
Everything runs locally. Nothing here publishes anything.

## 0. Setup (5 minutes)

```bash
cd /workspace/personal-assistant-agent
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -q                       # 50+ tests, all offline
.venv/bin/python -m calibrated_assistant.cli --model stub run --dry-run   # full pipeline, no API key, nothing submitted
```

Key words:

| word | meaning |
|---|---|
| **LLM** | a language model (here GPT-OSS-120B on Groq). We ask it questions over HTTP. |
| **Agent** | a program that decides *what to do next*, not just answers once. |
| **LangGraph** | a library for writing an agent as a **graph**: boxes (nodes) and arrows (edges). |
| **MCP** | a standard way for a program to find and call tools on a server (JSON over HTTP). |
| **Calibration** | when you say "90% sure", you are right about 90% of the time. |
| **Brier score** | `mean((p - outcome)^2)`; 0 is perfect, 0.25 is "50% about everything", 1 is worst. |

## 1. The one idea that matters: why calibration?

A forecaster who is always 99% sure and right 70% of the time is **dangerous**: you cannot tell its good answers from
its bad ones. A calibrated one tells you *when to trust it*. The most valuable sentence an agent can say is sometimes
**"I don't know."** That is why this assistant answers `yes`, `no` or `idk` with a confidence, and why the
"metacognition" module (section 6) is the core of the project.

## 2. LangGraph in 3 ideas (open `src/calibrated_assistant/graph.py`)

1. **State** - one dictionary (`class State(TypedDict)`) that flows through the graph. Think of it as the agent's notepad.
2. **Nodes** - ordinary Python functions. Each reads the state and returns *only the keys it changes*.
3. **Edges** - arrows between nodes. `g.add_edge("fetch", "think")` means "after fetch, run think".

```python
g = StateGraph(State)
g.add_node("fetch", fetch)
g.add_edge(START, "fetch")
app = g.compile()          # checks the graph is well formed
app.invoke({"dry_run": True})   # run it
```

Two things beyond a straight line, both used in `brain.py`:

* **Conditional edges** - a *router function* looks at the state and returns the name of the next node
  (`add_conditional_edges("plan", route_plan, {...})`). This is how an agent "decides".
* **Sub-graphs** - a graph used inside a node. `graph.py`'s `think` node runs the whole *cognition* graph once per question.

**Try it:** run `calibrated-assistant -v --model stub run --dry-run` and watch the nodes execute in order in the log.

## 3. The architecture: brain-*inspired*, not a brain

> **Honesty box.** The names below borrow from neuroscience as *design metaphors*: they help you organise a system and
> reason about it. This is **not** a simulation of a brain, makes no claim about how brains actually work, and does not make the assistant
> "intelligent like a genius human". It is ordinary Python plus one language model, organised into specialised steps.

```
 SESSION GRAPH (graph.py)
 discover -> status_before -> fetch -> THINK x10 -> to_probs -> submit -> status_after -> REFLECT
                                          |                                                  |
                                          v                                                  v
 COGNITION GRAPH (brain.py)  per statement                                    LONG-TERM MEMORY (memory.py)
  perceive -> recall -> plan --lookup--> lookup --(conclusive)--+              SQLite: question, answer,
                         |                   | (not conclusive)  |             confidence, truth, Brier
                         +--reason---------> reason ------------+|                      ^
                         +--abstain------------------------------+|                     | calibration factor
                                                                  v                     | per category
                                                            metacognize ----------------+
                                                       critique -> risk cap -> memory shrink -> abstain rule
                                                                  |
                                                       final: yes / no / IDK + confidence
```

| # | brain metaphor | file | what it really is |
|---|---|---|---|
| 1 | Perception (sensory cortex) | `percept.py` | rules that classify the statement and flag risky wording |
| 2 | Working memory | the `Thought` / `State` dicts | the graph state: what is "in mind" right now |
| 3 | Long-term memory (hippocampus) | `memory.py` | a SQLite table of past answers and outcomes + a calibration factor |
| 4 | Executive planner (prefrontal cortex) | `planner.py` (+ `tools.py`) | rules choosing lookup / reason / abstain |
| 5 | Reasoning | the `reason` node in `brain.py` + `models.py` | one LLM call |
| 6 | Metacognition | `metacog.py` | the self-critique + confidence-setting pipeline (core of calibration) |
| 7 | Reflection (consolidation) | `reflect.py`, `cli ingest` | after the truth is known, update memory and write the lesson |

## 4. Module by module (read the code in this order)

### 4.1 `percept.py` - Perception
Input: the statement text (+ the server's topic label if given). Output: a `Percept(category, risk_flags, has_number)`.
`risk_flags` such as `absolute_wording` ("only", "never", "always", "exactly") matter because statements with absolutes are
where common misconceptions live ("humans use *only* 10% of their brains").
*Why rules and not an LLM?* Free, instant, deterministic, testable (`tests/test_perception_tools.py`).
**Exercise:** add a flag `negation` for "not/no" and a test for it.

### 4.2 Working memory - the state dictionaries
Look at `class Thought(TypedDict)` in `brain.py`. Every node adds to it: `percept`, `plan`, `first`, `final`. When a run ends,
this dict is saved to `runs/<time>/run.json`, so you can read exactly *why* an answer was given. That readability is the point.

### 4.3 `memory.py` - Long-term memory
A SQLite file (`memory/memory.sqlite3`). `reflect` writes each *outcome*. `calibration_for(category)` answers:
"in this category, how overconfident have I been?" and returns a **factor** by which to shrink `(confidence - 0.5)`.
Details worth understanding:
* it learns **calibration**, not answers. Memorising the answer key of a fixed public practice set would make the score meaningless, so
  `recall_exact` is **off** by default;
* it uses `(hits+1)/(n+2)` (Laplace's rule of succession) so a lucky 10/10 does not create blind confidence;
* it only counts answers the **model** gave, not ones proved by the calculator (those are always right and would flatter the model);
* if a category has fewer than `min_n` outcomes it falls back to all categories.
**Exercise:** run `calibrated-assistant memory` after `eval --learn`; then change `min_n` in `config.toml` and see how fast it starts shrinking.

### 4.4 `planner.py` and `tools.py` - Executive planner and tools
The planner does not answer; it chooses *how*. Four ordered rules (docstring at the top of the file):
tool applies -> **lookup**; no real model -> **abstain**; memory says this category is a coin flip -> **abstain**; else -> **reason**.
`tools.py` is a safe verifier: it *computes* primes, modular powers, hash sizes, unit sizes and simple arithmetic.
There is deliberately **no web search**: the practice questions are public, and an agent that looks answers up measures nothing.
**Exercise:** add a tool for "N is divisible by M" and a test; watch the planner start using it with no other change.

### 4.5 Reasoning - the `reason` node and `models.py`
The graph never calls an LLM directly. It calls the tiny `Model` interface (`answer`, `critique`). Backends: `OpenAICompatModel`
(Groq, Gemini) and `StubModel` (always IDK, clearly labelled). `retry.py` handles HTTP 429/5xx with exponential back-off.
The prompt (`SYSTEM_PROMPT`) is the agent's policy: read it, then change one sentence and re-run `eval`.

### 4.6 `metacog.py` - Metacognition (the core)
Reasoning gives a first answer. Metacognition decides how much to trust it, in visible steps (each is a line in the `trace`):
1. **critique** - a second LLM call plays a skeptical reviewer. If it *disagrees* on yes/no -> **IDK** (two passes disagreeing is real uncertainty);
   if it agrees, keep the *lower* confidence.
2. **risk cap** - statements with warning signs are capped at `risky_cap` (0.95).
3. **memory shrink** - apply the learned per-category factor.
4. **abstain rule** - if the final confidence is below `idk_threshold` (0.55) -> **IDK**.
Tool-verified answers skip all four (a proof is not an opinion).
*A real lesson from building it:* the first version of the critique prompt let the reviewer confuse "is the forecaster right?" with
"is the statement true?", so on three offline items it flipped correct answers to wrong ones with 97-99% confidence. The fix is in the prompt, and the
disagreement rule (-> IDK) limits the damage of any future critic mistake. Both runs are kept in `runs/` as evidence (see `docs/PRACTICE_REPORT.md`).
**Exercise:** set `critique = false` in `config.toml`, run `eval --experiment`, compare Brier scores.

### 4.7 `reflect.py` - Reflection
After the outcome is known, write it to memory and produce a lesson per category. For the practice test the outcome is known
immediately (`mizan_try` returns the truth). For real daily-pool questions it arrives 24-72 h later; `calibrated-assistant ingest RUN_DIR`
is the hook for learning from a saved run later.

### 4.8 Plumbing you should skim once
`mcp_client.py` (MCP by hand, allowlist, retries, raw transcript), `config.py` + `config.toml`, `scoring.py` (Brier/ECE written out),
`report.py`, `cli.py`, `evaluate.py` + `probe_data.py` (offline test set and the learning experiment).

## 5. Run each stage yourself

```bash
.venv/bin/python -m calibrated_assistant.cli tools                  # what the server offers (read-only)
.venv/bin/python -m calibrated_assistant.cli --model stub eval      # offline, no key
export GROQ_API_KEY=...                                              # your own key; never paste it into files
.venv/bin/python -m calibrated_assistant.cli run --dry-run          # real model, nothing submitted
.venv/bin/python -m calibrated_assistant.cli eval --experiment      # does memory help? (several minutes: rate limits)
.venv/bin/python -m calibrated_assistant.cli run                    # ONE practice submission (stored by the service)
.venv/bin/python -m calibrated_assistant.cli memory
```

## 6. Reading a result honestly (the real skill)

* Brier 0.0007 on 10 easy public questions is **not** "the agent is brilliant". It is a *ceiling effect*: a strong model already knows
  these, and 5 of the 10 are solved by the calculator. Ten items cannot show calibration.
* Calibration needs **many** answers on **hard, uncertain** questions. That is what the daily pool is for (rating needs 50 resolved answers in a category).
* Always look at *failures* and at what each change did **to the same data**, including when memory made things slightly worse.
  Publishing the bad runs is what makes the good ones believable.

## 7. Exercises, easiest first

1. Run `run --dry-run -v` and find, in `runs/.../REPORT.md`, the trace for one statement. Explain each line to yourself.
2. Change `idk_threshold` to 0.8 and re-run `eval`; count how many answers become IDK and what happens to Brier.
3. Edit `SYSTEM_PROMPT` to make the model more cautious; compare `eval --experiment` before/after.
4. Add a rule to `planner.py`: abstain on `future_event` statements. Write the test first.
5. Swap the model: `--model gemini` (needs `GEMINI_API_KEY`) and compare.
6. Add a new node between `reason` and `metacognize` that asks the model the question *again* with a different wording and abstains if the answers differ (self-consistency).
7. Read `docs/REGISTRATION_PLAN.md`, then explain why `mizan_check` is blocked in code until the owner approves.

## Module 4c/4d - eyes for questions about the future (`webtool.py`, `forecast.py`)

Pool questions ask about tomorrow, so no amount of reasoning from memory helps; you have to *look*. The planner now has a fourth branch,
`forecast`: it reads the public source the question names (GET only, allowlisted hosts, no keys), turns the data into a probability, and hands it to
metacognition like any other answer - so the cap, the memory shrink and the IDK threshold still apply. If the data cannot be read, the answer is IDK.

**Try it:** `.venv/bin/python scripts/register_and_check.py dry-run-pool` and open `runs/<latest>-pool-dryrun-llm/REPORT.md` to see every URL that was fetched.
**Exercise:** change `idk_threshold` in `config.toml` (or `CALIBRATED_ASSISTANT_IDK_THRESHOLD=0.7`) and watch which answers turn into IDK.

## Module 7 - a chat front-end (`telegram_bot.py`)

The brain does not care where a question comes from. The Telegram bot is a thin shell around it: *route* the message
(claim or chat?), *authorise* the sender (one paired user), call the brain or the model, *format* the reply. Notice what is
**not** there: any way to write to the ledger. The MCP client is wrapped so those tools do not exist, which is stronger than
"we promise not to call them". Exercise: add a `/ask` command that forces the claim path, and write the test first.

## Module 8 - Othman as a tool for other AIs (`mcp_server.py`)

Everything so far had Othman as an MCP *client* (talking to Mizan). Flip it: as an MCP *server* he can be one tool inside
Claude. The protocol is the same JSON-RPC, so one small `McpDispatcher` serves two transports: newline-delimited stdio (Claude
Desktop launches the process) and Streamable HTTP (a URL). Notice the design rule again: the write tools simply do not exist
on this server, and the secret is the URL, so there is no access log. Exercise: add a `resource` that exposes the IDK threshold.

## Module 9 - a local bookshelf (`books.py`)

Documents the owner sends (PDF, text, Markdown, EPUB) are extracted, chunked with a page or section label, and stored only on this machine. A BM25 index (Arabic-aware) retrieves the top passages; the model may answer from those passages alone and must say "I don't know" when they are not enough. Exercise: add a `/book <id>` filter so a question searches one book only, and write the test first.
