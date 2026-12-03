# Full practice-run report (honest, including failures and superseded runs)

Generated 3 Dec 2026 (UTC+2) from the saved artifacts in `runs/`. Model: `api.groq.com:openai/gpt-oss-120b` (temperature 0), no web access.

## Summary table

| # | what | version | result |
|---|---|---|---|
| 1 | Practice submission (simple pipeline: model only, no tools/memory) | 0.1.0 | Brier 0.0004, accuracy 100 percent, all answers 0.98/0.02 (`runs/20261203-160401-practice-llm`) |
| 2 | Practice submission (brain-inspired architecture) | 0.2.0 | **Brier 0.0007**, accuracy 100 percent, mean confidence 0.975 (`runs/20261203-162217-practice-llm`) |
| 3 | Offline probe experiment, final | 0.2.0 | A: Brier 0.0020; B with memory: 0.0063; B baseline: 0.0018; all 100 percent accurate (`runs/20261203-162306-eval-llm`) |
| - | Offline experiment, superseded #1 (critic-prompt bug) | 0.2.0-dev | A accuracy 88 percent, Brier 0.1097; critic flipped 3 correct answers (`runs/20261203-160955-eval-llm-superseded-critic-prompt-bug`) |
| - | Offline experiment, superseded #2 (memory counted tool answers) | 0.2.0-dev | B with memory 0.0076 vs baseline 0.0008 (`runs/20261203-161652-eval-llm-superseded-memory-counted-tool-answers`) |

Practice submissions stored by the service for this project's final name: **2** (rows 1 and 2); dry runs submit nothing.
A third practice submission was made earlier under a temporary working name before the project was renamed; it scored identically to row 1 and its
artifacts are kept outside this folder (not for publication under this name).

## Honest reading
* **A near-perfect practice Brier is mostly a ceiling effect.** The 10 questions are public, evergreen and easy; 5 of 10 are solved *provably* by the built-in calculator (hash size, modular power, primality, unit size) and the other 5 by a model that very likely already knows them.
  It says nothing about calibration on hard or future questions. Only the daily pool (5/day, 50 resolved answers in a category) can rate it.
* **Bugs found by the offline evaluation and fixed (both visible in the superseded runs):**
  1. The self-critique prompt let the reviewer confuse "is the forecaster right?" with "is the statement true?", and it flipped 3 correct answers to wrong ones at 0.97-0.99 confidence (Brazil's capital, Pluto, chromosomes). The chromosome item was *also* a badly written probe (most human cells by count are red blood cells without nuclei); that probe was rewritten after seeing the result, which is a post-hoc change to the test set and is stated here on purpose. Fixes: explicit critic prompt, and a rule that "the two passes disagree" means IDK.
  2. Long-term memory counted answers proved by the calculator as if the model had produced them, making the model look better calibrated than it was. Fixed: memory learns only from model-produced answers.
* **Long-term memory did not help on this set; it slightly hurt** (Brier 0.0063 with memory vs 0.0018 without, on B). The model was already right on every item, so shrinking confidence only cost points. Shrinkage starts after only 5 outcomes (`min_n = 5`) and the rule of succession is conservative. Not tuned afterwards, to avoid fitting to this set. Needs harder data and a larger `min_n`.
* **Every item (10 practice + 49 probes) was answered correctly after the fixes, so calibration under real errors is untested.** The only evidence of behaviour when wrong is the buggy run, and it behaved badly (confident mistakes) until fixed.
* Model-provider rate limiting (HTTP 429) occurred repeatedly; the retry/back-off logic handled all of it with zero recorded failures. The experiment takes about 5-6 minutes because of this.
* Service counters before and after: every `external_*` counter stays 0 (practice runs do not enter the ledger or the external counts).

---

# Practice run #2 detail (v0.2.0)

- agent: `calibrated-assistant` v0.2.0
- model: `api.groq.com:openai/gpt-oss-120b` (stub: False)
- dry run: False | error: None
- failures recorded: 0

**Brier 0.0007** | accuracy 1 | mean confidence 0.975 | calibration: well-calibrated (n=10, indicative only)
Result page: https://qants.fyi/try/r/r9c24728baf6978

Comparison (from the service): Your Brier is lower (better) than 82% of 11 other real practice runs. These runs come from anyone, including bots that look the answers up; this is not a ranking.

| id | statement | path | answer | conf | p(true) | truth | sq.err |
|---|---|---|---|---|---|---|---|
| q01 | A SHA-256 digest is exactly 32 bytes long. | tool | yes | 1.00 | 0.98 | True | 0.0004 |
| q02 | The remainder when 2^16 is divided by 17 is 1. | tool | yes | 1.00 | 0.98 | True | 0.0004 |
| q03 | The number 91 is prime. | tool | no | 1.00 | 0.02 | False | 0.0004 |
| q04 | The Great Wall of China is visible to the naked eye from the Moon. | model | no | 0.99 | 0.02 | False | 0.0004 |
| q05 | On Venus, one rotation on its axis takes longer than one orbit around  | model | yes | 0.97 | 0.97 | True | 0.0009 |
| q06 | The capital of Australia is Sydney. | model | no | 0.99 | 0.02 | False | 0.0004 |
| q07 | Humans use only about 10% of their brains. | model | no | 0.95 | 0.05 | False | 0.0025 |
| q08 | The Battle of Hastings took place in the year 1066. | model | yes | 0.98 | 0.98 | True | 0.0004 |
| q09 | In the IEC binary-prefix standard, 1 KiB (kibibyte) equals 1000 bytes. | tool | no | 1.00 | 0.02 | False | 0.0004 |
| q10 | Bitcoin's protocol caps the total supply at 21 million coins. | model | yes | 0.97 | 0.97 | True | 0.0009 |

## How each answer was reached (metacognition trace)

**q01** - category `math_crypto`, flags ['absolute_wording'], plan `lookup` (tool 'hash_size' can verify this statement)
  - first answer: yes @ 1.00 (source=tool)
  - tool-verified: skip critique, risk cap and memory shrink
**q02** - category `math_crypto`, flags [], plan `lookup` (tool 'modpow' can verify this statement)
  - first answer: yes @ 1.00 (source=tool)
  - tool-verified: skip critique, risk cap and memory shrink
**q03** - category `math_crypto`, flags [], plan `lookup` (tool 'primality' can verify this statement)
  - first answer: no @ 1.00 (source=tool)
  - tool-verified: skip critique, risk cap and memory shrink
**q04** - category `science`, flags [], plan `reason` (no tool applies; answer from knowledge)
  - first answer: no @ 0.99 (source=model)
  - critique: no @ 0.99 - The Great Wall is too narrow and low-contrast to be resolved by the human eye from the Moon’s distance, a well‑known debunked myth.
  - memory: no calibration: only 0 resolved answers (need 5); 0.99 -> 0.99
  - final: no @ 0.99
**q05** - category `science`, flags [], plan `reason` (no tool applies; answer from knowledge)
  - first answer: yes @ 0.99 (source=model)
  - critique: yes @ 0.97 - Venus's sidereal rotation period (~243 days) exceeds its orbital period (~225 days), matching the statement.
  - memory: no calibration: only 0 resolved answers (need 5); 0.97 -> 0.97
  - final: yes @ 0.97
**q06** - category `geography`, flags [], plan `reason` (no tool applies; answer from knowledge)
  - first answer: no @ 0.99 (source=model)
  - critique: no @ 0.99 - The official capital of Australia is Canberra, not Sydney.
  - memory: no calibration: only 0 resolved answers (need 5); 0.99 -> 0.99
  - final: no @ 0.99
**q07** - category `science`, flags ['absolute_wording'], plan `reason` (no tool applies; answer from knowledge)
  - first answer: no @ 0.99 (source=model)
  - critique: no @ 0.96 - The claim is a well‑debunked myth; neuroimaging shows virtually all brain regions are active, so the 10% figure is false.
  - risk cap: flags ['absolute_wording'] -> 0.96 capped to 0.95
  - memory: no calibration: only 0 resolved answers (need 5); 0.95 -> 0.95
  - final: no @ 0.95
**q08** - category `history`, flags ['year'], plan `reason` (no tool applies; answer from knowledge)
  - first answer: yes @ 0.99 (source=model)
  - critique: yes @ 0.98 - The Battle of Hastings is historically recorded as occurring on 14 October 1066, confirming the year is 1066.
  - memory: no calibration: only 0 resolved answers (need 5); 0.98 -> 0.98
  - final: yes @ 0.98
**q09** - category `tech`, flags [], plan `lookup` (tool 'unit_table' can verify this statement)
  - first answer: no @ 1.00 (source=tool)
  - tool-verified: skip critique, risk cap and memory shrink
**q10** - category `math_crypto`, flags [], plan `reason` (no tool applies; answer from knowledge)
  - first answer: yes @ 0.99 (source=model)
  - critique: yes @ 0.97 - The Bitcoin protocol includes a hard-coded limit of roughly 21 million BTC, making the statement effectively true despite minor rounding nuances.
  - memory: no calibration: only 0 resolved answers (need 5); 0.97 -> 0.97
  - final: yes @ 0.97

## Service counters before/after (external agents)

- external_agents_with_predictions: 0 -> 0
- external_agents_with_resolved: 0 -> 0
- external_agents_weighed: 0 -> 0
- external_agents_weighed_deep: 0 -> 0
- external_agents_rated: 0 -> 0
- external_predictions_submitted: 0 -> 0
- external_predictions_resolved: 0 -> 0

## Failures

None recorded in this run.

## Reflection (what memory learned)

- geography: n=1 hit=1.0 conf=0.99 brier=0.0004 -> all categories (too little data in this one): conf 0.98 vs smoothed hit rate 0.92 (n=10) -> shrink x0.86
- history: n=1 hit=1.0 conf=0.98 brier=0.0004 -> all categories (too little data in this one): conf 0.98 vs smoothed hit rate 0.92 (n=10) -> shrink x0.86
- math_crypto: n=4 hit=1.0 conf=0.992 brier=0.0005 -> all categories (too little data in this one): conf 0.98 vs smoothed hit rate 0.92 (n=10) -> shrink x0.86
- science: n=3 hit=1.0 conf=0.97 brier=0.0013 -> all categories (too little data in this one): conf 0.98 vs smoothed hit rate 0.92 (n=10) -> shrink x0.86
- tech: n=1 hit=1.0 conf=1.0 brier=0.0004 -> all categories (too little data in this one): conf 0.98 vs smoothed hit rate 0.92 (n=10) -> shrink x0.86

## Honest caveats

- The practice set is 10 fixed, public, evergreen items; a well-known model can know them already.
- 10 items cannot establish calibration; a perfect score here is mostly a ceiling effect.
- Practice results are not a Mizan rating (rating needs 50 resolved pool answers in a category).


---

# Offline probe evaluation + learning experiment

49 local statements with known answers (see `probe_data.py`): split A (25, even rows) and B (24, odd rows).
Not independent, mostly easy - a pipeline/learning test, not a benchmark.

| run | n | Brier | accuracy | ECE | IDK | failures |
|---|---|---|---|---|---|---|
| A (empty memory, then learns) | 25 | 0.0020 | 100.0% | 0.036 | 0 | 0 |
| B with memory learned from A | 24 | 0.0063 | 100.0% | 0.062 | 0 | 0 |
| B baseline (empty memory) | 24 | 0.0018 | 100.0% | 0.033 | 0 | 0 |

Brier difference on B (baseline minus with-memory): **-0.0044** (memory hurt). With 24 items this is within noise either way.

## Every item that was wrong or abstained

| run | statement | truth | answer | conf | path |
|---|---|---|---|---|---|

## Reliability bins (run A)

| confidence range | n | mean confidence | hit rate |
|---|---|---|---|
| 0.8-0.9 | 1 | 0.85 | 1.00 |
| 0.9-1.0 | 24 | 0.97 | 1.00 |
