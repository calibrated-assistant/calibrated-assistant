# Othman toolkit (Allan's request, 28 Dec 2026)

Four batches, one report and live tests per batch. A failed batch stops the next one until its cause is fixed or the
failing tool is dropped. Nothing in any batch merges, deploys, deletes, spends, sends in Allan's name outside the
approved templates, sets prices or partnerships, or opens accounts: those stay Allan's gates (`policy.ALLAN_GATES`).

## Batch 1: language, memory, research

| What Allan writes | Tool | Guard (deterministic, no model call) |
|---|---|---|
| «ترجم للإنجليزي: …», «ترجملي للعربي: …», "translate to arabic: …" | `language_tools.translate` | every number survives (Arabic-Indic digits, thousands separators, leading zeros normalised); Latin names stay as written; glossary names (علان عبيد = Allan Obaid) come out in their fixed form; one repair call, then a visible ⚠️ line if anything still differs |
| «دققلي: …» | proofread | no number added or changed, names kept |
| «بسّطلي: …» | simplify | same |
| «لخّصلي: …» | summary | may drop numbers, may not invent one |
| «اكتبلي رسالة / رد / منشور / تقرير …» | draft | marked «مسودة بس، ما انبعتت لحدا»; a number not in the request is flagged |
| «شو يعني "implied volatility"؟», «اشرحلي مصطلح …» | explain | term kept in Latin; «ما بعرف هالمصطلح» instead of inventing |
| «لخّصلي الاجتماع: …» | meeting minutes | decisions / tasks (owner, date) / open questions, each citing transcript lines; an item with no line, or whose number is not in its line, is dropped and counted |
| «افحص أرقام التقرير: …» | `fact_check` | every number gets «مثبت» (file or fetched page), «ادعاء المصدر» (preprint, press, message, memory note), «تعارض» (a source says another number for the same thing) or «بلا مصدر»; any conflict or claim caps the confidence at 70% |
| «شو أصل هالنص: …» | `provenance` | oldest match first in the library, notes, memory files and this chat; numbers that drifted from the origin are listed |
| (before any skill or file is added) | `skill_scan` | refuses secrets (policy.py shapes + password assignments), receive addresses, delete / send / spend / merge / publish / DNS / install / download-and-run commands |
| audio or video file | `media.transcribe_long` | ffmpeg extracts mono audio, long files are cut into 10-minute pieces, timestamps are shifted back; `to_srt` writes subtitles |

Names: `glossary.json` in the data folder adds pairs, e.g. `{"ملاذ مدني": "Malaz Madani"}`. Built in: علان عبيد,
علان, عثمان, ميزان, ديوان الميزان.

Why translation failed before: the chat prompt says «always answer in Arabic script, 2 to 5 short lines, no numbers»,
and `enforce_arabic` translates any Latin reply back to Arabic. A language task now runs before the chat path, with
its own prompt, and skips both.

Acceptance (Allan's criteria): an Arabic text to English and back without changing names or numbers; a numbers
answer with source, date, a conflict line and confidence ≤ 70%. `language_tools.round_trip` runs the first.

## Batch 2: money and commerce

Merchant data stays on the machine: no network call, reports are written as NEW files next to the data, nothing is
published. Money is `Decimal`, so a report adds up to the cent.

| Tool | Files in one folder | What comes out |
|---|---|---|
| cash leak (`commerce.leak`) | orders, deliveries, remittances, payments, returns (CSV or Excel) | money lost per order and per kind, each with its data lines (`orders.csv:4`); a missing file is «ما انفحص», never «clean» |
| margin guard (`commerce.margin`) | invoices, agreements, prices | overcharge vs the agreed price (diff x qty), SKUs below the minimum margin, SKUs with no agreed price |
| reorder (`commerce.reorder`) | sales, stock (on_hand, on_order, lead_days, unit_cost, price, pack) | what to order now, rounded to the pack, ranked by the gross profit a stock-out would lose |
| tables (`commerce.tables`) | any CSV / Excel | read, write (never overwrites), reconcile two tables by key and amount: matched, only-left, only-right, differences, duplicates |
| invoice (`commerce.invoice`) | a text PDF, a photo (JPG/PNG/WEBP/TIFF/BMP/GIF) or a scanned PDF | invoice number, date, item lines, subtotal / tax / total, with qty x unit, line sum and tax checks |

CLI: `calibrated-assistant commerce leak <folder> --currency ₪` (also `margin`, `reorder`, `invoice <file.pdf>`).
Web chat (aao-webapp): `/تسرب <مجلد>`, `/هامش <مجلد>`, `/اطلب <مجلد>`, `/فاتورة <ملف.pdf>` inside Othman's work folder.

Photos and scanned PDFs go through local OCR (`commerce.ocr`): Tesseract with Arabic + English, run on the machine,
nothing sent out. Install `tesseract-ocr tesseract-ocr-ara tesseract-ocr-eng poppler-utils` (the Dockerfile does), or
turn it off with `OTHMAN_OCR=0`. An invoice read by OCR is marked and its report says to check the numbers against the
paper; the line, subtotal and tax checks still run, so a misread digit shows up as a mismatch, not as a silent fix.
Scanned PDFs: the first 10 pages. HEIC photos are refused (send JPG or PNG). Without OCR installed, photos and scans
are refused with that reason, as before.

Acceptance: `tests/fixtures/commerce` holds synthetic files with a known result (`EXPECTED.md`, 510 in 8 findings);
the report matches it number by number, with no false alarm on the cancelled, restocked and fully paid orders.

## Batch 3: code, GitHub, live sites, files

| Tool | What it does | Guard |
|---|---|---|
| scan before code runs (web `/run`) | `skill_scan` on the code first | delete / send / spend / merge / publish / DNS / install / download-and-run / secrets are refused, never run |
| `github_read` (web `/github owner/repo`) | repos, issues, PRs with their CI checks | GET only, api.github.com only; a test fails if the module ever names a write method; merging and deploying stay with Allan |
| `site_guard` (web `/موقع https://…`) | status, time, size, required text per page | `guarded_change`: check, backup, change, check, automatic rollback when a page breaks; nothing runs without Allan's yes or without a backup |
| `site_review` (web `/تقييم https://…` or `/review https://…`) | read-only crawl of homepage + internal pages, extracts title/meta/headings/text/links/HTTP status, detects broken internal links, produces a 5-section Arabic evaluation + 3-line closing | GET/HEAD only, SSRF guard (including redirects), respects `robots.txt`, page/text/rate/timeout caps, flags prompt-injection text as untrusted data without executing, redacts PII, zero memory access |
| `file_tools` (web `/رتب <مجلد>` shows a plan) | organise by type with clean names, undo manifest, backup zip, compress, CSV↔XLSX, text to UTF-8 | never deletes or overwrites; moves only inside the folder and only with Allan's yes |

Known bugs fixed (acceptance: fix a known bug, test it, without breaking the live site):
1. Live reply 28 Dec: «مع فحص حي لجواز ميزان» copied from the memory file into a reply that also says «لم يُفحص مصدر
   حي». A check recorded in memory is now written «فحص مسجّل بالذاكرة»; negated phrases stay as they are.
2. `require_sourced_options` removed decision buttons that carried their own reason and source on each line (the web
   chat's format). They are kept now; bare buttons are still removed.

## Batch 4: content and communication

| Tool | What it does | Guard |
|---|---|---|
| `reels` (web `/ريل <brief>`) | script (4-8 scenes) -> 1080x1920 video with burned-in Arabic subtitles (libass shapes Arabic), `.srt`, thumbnail, 540x960 fast-start preview for the phone | the script may not carry a number that is not in the brief or promise results («مضمون», guaranteed, risk-free); `verify_reel` checks size, duration, audio, fast start and that every subtitle is exactly the script; nothing is published |
| `publishing` | a queue for approved channels only (`channels.json`, verified accounts) | a post is «ready» only after Allan approves that exact text, media and time; any edit resets it; no network code |
| `comms` | mail triage (needs reply / FYI / newsletter / possible scam), approved templates (`templates.json`), a 5-line report for WhatsApp with a daily cap and quiet hours, a relationship log with one next step per person | drafts only; a template with an empty or unknown slot is refused; text outside a template is a draft for Allan; a suspected scam is never answered |

Acceptance: one complete reel (`reel.mp4`, `reel.srt`, `thumbnail.jpg`, `preview.mp4`) rendered and verified, shown to
Allan before anything is published. Voice-over needs the TTS service, which this build environment cannot reach; the
server's existing voice feature (edge-tts) can supply it through `render(..., audio=...)`.

## Web eyes for checking figures (`web_eyes`, 30 Dec 2026)

`افحص أرقام التقرير: …` can also look outside, when `OTHMAN_WEB_EYES=1`:

| Source | Cost | Counts as | Notes |
|---|---|---|---|
| Wikipedia (ar, en) | free, no key | page fetched this turn (`url`) | through the GET allowlist, no redirects, size cap, budget |
| Wikidata | free, no key | `url` | entity label + description |
| Tavily web search | 1,000 free searches a month, then paid | source's claim (`claim`) | only with `TAVILY_API_KEY` set; the one keyed POST, approved by Allan |

Only up to 6 keywords and 2 numbers of each line leave the machine, for at most 3 lines, never a whole report or a
file. A lookup that fails or is refused is skipped; the check still runs on the local sources.

## Linking memory (`graph_memory`, 30 Dec 2026)

A local SQLite file (`<data dir>/graph-memory.sqlite3`, or `OTHMAN_GRAPH_MEMORY`) of entities, dated facts and events.
Every fact keeps its source, whether it is evidence or a claim, and a confidence (claims ≤ 70%). A single-valued fact
(handle, status, price, role, version ...) that gets a newer value is closed with an end date, never erased.

| Command (Telegram / web chat) | What it does |
|---|---|
| `احفظ بذاكرة الربط: <نص>` | the model extracts entities, facts and events (strict JSON schema) and stores them as claims from Allan's message today |
| `اربط بين: A \| B` | the shortest chain linking A and B, through facts and shared events, each step with its date and source |
| `خط زمني: X` | every dated thing about X: events, facts that started, facts that ended |
| `شو تغيّر: X من 15/12` | facts about X (or everything, without X) that started or ended since that date |

These need the colon, so an ordinary question like «شو تغيّر بالسوق؟» stays a chat question. No model call except
for saving.
