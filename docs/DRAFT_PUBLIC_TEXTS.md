# Public texts

The wording of drafts A–D below was approved by the owner for publication. Draft E (a message to Mizan's vetting side) is not sent from this repository.
No personal name, country or account handle appears in any of them, by design.

As of 4 Dec 2026 the assistant's public display name is «عثمان» / Othman. The repository, package, and Mizan `agent_id` remain `calibrated-assistant`. Drafts A–E below are the originally approved texts and are left unchanged.

## A. One-line disclosure (goes in README; already included)
> The author of this project is affiliated with the Mizan project.

## B. Repository description (GitHub "About", 1 line)
> A small LangGraph teaching project: an assistant that answers true/false questions with a confidence, learns from its calibration mistakes, and says "I don't know" when it should.

## C. Short announcement (e.g. for a forum or social post)
> I built a small open-source LangGraph assistant to learn how agents work, and I'm testing its calibration on Mizan's public practice test. It answers yes / no / "I don't know" with a confidence, keeps a local memory of its mistakes, and adjusts its confidence by category. Practice result: Brier 0.0007 on 10 easy questions - which mostly shows a ceiling effect, not skill. I'm publishing every run, including failures and a bug I found in my own self-critique step. Disclosure: I'm affiliated with the Mizan project. Code and raw transcripts: <URL after approval>.

## D. "Lessons so far" post (longer, optional)
> 1. A perfect practice score means little: ten public, easy questions are a ceiling effect.
> 2. My "self-critique" step initially made things worse: the reviewer confused "is the forecaster right?" with "is the statement true?" and flipped correct answers with 97-99% confidence. Fixed the prompt, added a rule that disagreement between the two passes means "I don't know", and kept both runs.
> 3. Learning from outcomes can make you *less* sharp when you were already right: my memory shrank confidence after only a handful of answers and slightly worsened Brier on an easy set. Needs more data and a higher minimum sample.
> 4. The real test is the daily pool: 5 questions a day, 50 resolved answers in a category before a rating. That takes weeks. Results will be posted as they come, good or bad.
> Disclosure: I'm affiliated with the Mizan project.

## E. Message to Mizan's vetting side (to be sent by the owner, if approved)
> Subject: Disclosure: affiliated test agent "calibrated-assistant"
> The agent_id "calibrated-assistant" is a personal learning project whose author is affiliated with the Mizan project. It is not independent. Please vet and report it accordingly.
