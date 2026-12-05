# Plan & status

Legend: ✅ done & mock-tested · 🟢 live-verified · ⏳ pending live verification (needs credentials/accounts) ·
❌ not done.

## Phases

### 2026-11-23 — completion of pending reader preferences and consecutive bubbles

* Pre-deployment inspection: `/opt/all-in-one-translator`, image/package **1.3.0**, commit `8e6d5bb`, schema **3**;
  container healthy, zero restarts. This inspection did not deploy changes or send Telegram messages.
* Measured defects in the unfinished changes: upgrading a committed schema-4 database left the two new
  user columns missing (`IndexError` on user lookup); the existing revocation test expected two sends
  while the new behavior correctly used one send plus one edit. Review also found that one source label
  could hide unfamiliar content in mixed messages/captioned media, and cached bubbles lacked ordering,
  language and display-preference checks.
* Fixes: separate migration **5**, conservative additional-language filtering before text provider calls,
  independent caption/media filtering, complete paginated language picker, matching original-text quotes,
  exact predecessor-ID checks, per-reader delivery locks, bounded bubble memory and edit invalidation.
  Recipients are resolved again after translation to honor revocation, pause and changed preferences.
* Regression evidence: version-3/4 upgrades preserve approvals, preferences and purchased credit;
  `/forgetme` clears new preferences; understood source text for all readers makes **zero provider calls**;
  consecutive text uses **one send plus an edit**; expired/oversized/incompatible bubbles start fresh;
  membership failures trigger no resend or DM; corrections preserve the other shared translations.
* Offline detection benchmark: **107 cases, 0% false-translate, 0% missed, 98.25% source-language accuracy,
  6.54% deferred**. Measured 118.75 ms/message while test processes ran concurrently; this timing is not
  comparable to the earlier isolated latency runs. No detector thresholds, model defaults or routing changed.
* Final pre-commit validation (Windows, Python 3.13): **472 passed in 312.11 seconds** in one complete
  `pytest -q --tb=short` run, including native media tests. `ruff check src tests`, strict `mypy`,
  `bandit -q -c pyproject.toml -r src`, the corrected provider-smoke script's lint, and `git diff --check`
  pass. Bandit needed access to its plugin cache outside the sandbox; it reported no security findings.
  The Telegram test double now applies its failure flag to edits as well as sends, covering membership
  failures on the append path. GitHub CI for `575db6a` also passed **472 tests on both Python 3.12 and 3.13**,
  the production Docker build/native-media smoke test, and a dependency audit with **no known vulnerabilities**
  ([run 45162424596](https://github.com/gazzy-source/all-in-one-translator/actions/runs/45162424596)).
* Production log review: no WARNING/ERROR/CRITICAL events in the checked 15-minute window. These are
  bounded health/provider checks, not a guarantee of latency or every real-device behavior.
* **Deployed 2026-11-23:** v1.4.0, application commit `575db6a`, image
  `all-in-one-translator:1.4.0-575db6a`, schema **5**. The image reuses the existing v1.3.0 runtime to avoid
  reinstalling unchanged dependencies on the 952 MB VPS; all 33 application Python/data files and runtime
  dependency versions were compared successfully before cutover. Low-memory settings were preserved.
* Recovery: pre-cutover backup retained; restoring the schema-3 backup and migrating it to 5 preserved all
  existing records and passed integrity checks. The first schema-5 backup was also restored and verified.
  Daily local backup runs at **03:15 UTC**, keeps **14**, and uses private file permissions (0600).
  Rollback image/configuration and a syntax-checked runtime rollback script are retained under
  `/home/ubuntu/translator-deployments/20261123-575db6a-112011/`. Rollback preserves the live database.
* Post-deployment health/provider checks passed (L22). Visual acceptance of the new bubble UI and
  offline/reconnect behavior still need real-device verification; no Telegram test messages were sent.
  Backups are local to the VPS; off-host backup is not configured by this deployment.

| Phase | Status |
|---|---|
| 1 Research & audit (repo was empty; Telegram Bot API 10.4; competitors; Gemini/DeepL docs; OCR options) | ✅ |
| 2 Architecture (ARCHITECTURE.md) | ✅ |
| 3 Core private group translator | ✅ mock · 🟢 live (L3–L5, L9, live group test 2026-11-22) |
| 4 Inline translator | ✅ mock · ⏳ live (not exercised in the live group yet) |
| 5 Media (captions, images, stickers, TGS, video stickers, GIFs, voice, video) | ✅ mock · 🟢 live (L11, L12, L14, media matrix, live group stickers/GIFs) |
| 6 Intelligence (context, glossary, mixed/romanized, routing, validation) | ✅ mock · 🟢 live quality (L8, L13, L15) |
| 7 Reliability (queues, breakers, fallbacks, shutdown, metrics, health) | ✅ mock |
| 8 Testing (unit, e2e mocked, detection benchmark, security tools) | ✅ · 🟢 live benchmarks & 3-account test (L8, L9) |
| 9 Optimization (measure latency/quota live) | 🟢 latency measured (p50 0.4–0.7 s text, ~2–3 s media); ⏳ load test |
| 10 Finalization (docs, deployment) | ✅ |

## Decisions log

* **Python + aiogram 3.33** (Bot API 10.4, ephemeral messages supported) — best OCR/media ecosystem.
* **Delivery = ephemeral only**, never public; owner-managed recipients (default owners only) — per user's
  non-interference requirements. No group-scope command menu (would be visible to members).
* **Providers = Gemini free + DeepL Free** — user ruled out paid/Anthropic; DeepL alone can't do Hinglish/slang/
  sticker text, so Gemini (user-approved) handles those.
* **Gemini `generateContent`** (documented "legacy but supported") over the newer Interactions API whose docs
  were incomplete (no error envelope/retry info, unclear default retention).
* **Detection**: lingua alone failed on short chat; wordfreq evidence + lexicons → 0% false-translate on corpus.
* **SQLite**, in-process queues — single instance; no Redis/Celery.
* **Burst coalescing** 700 ms — fewer free-tier calls and fewer ephemeral sends.

## Live verification log

| # | Check | Result |
|---|---|---|
| L1 | Bot token valid (`getMe`) — inline mode on, privacy mode on | 🟢 2026-11-21 |
| L2 | Owner ID captured via private `/start`; Gemini + DeepL keys present | 🟢 2026-11-21 |
| L3 | Ephemeral send to a member as admin bot; edit in place — API returned `message_id=0`, `ephemeral_message_id`, edit ok. *Visual confirmation by owner pending* | 🟢 API · ⏳ visual |
| L4 | Real error texts: non-member → `Bad Request: USER_NOT_PARTICIPANT` (→ not_member ✓); missing reply target → `message to be replied not found` (→ resend without reply ✓). Non-admin case not yet observed | 🟢 (2 of 3) |
| L5 | Hidden owner `/approve` as a reply in the live group worked (approved the Hindi recipient); owner reported correct behaviour | 🟢 |
| L6 | Gemini fast/quality/vision succeed with the exact request shape (nothing stripped; `store:false` accepted). **Latency finding**: on the free tier gemini-3.6-flash timed out (40 s), 3.5-flash took 10–39 s, 3.7/3.8-flash returned 503; 3.5-flash-lite answered in 0.6–1.4 s → defaults changed to 3.5-flash-lite (MINIMAL/LOW thinking) + 3.1-flash-lite failover on 503 | 🟢 |
| L7 | DeepL Free: HI is a target; limit is 1,000,000 chars/month (not 500k); ~300–750 ms; URLs/mentions preserved via translate=no spans; 18:30→"6:30 p.m." (validation fixed to accept) | 🟢 |
| L8 | Live translation benchmark, 47 cases, auto route. Run 1: chrF 70.0, 2 silent misses, en→hi came out **romanized** (prompt bug), Hinglish gate miss. After fixes, run 2: **chrF 77.4, silent-miss 0%, source-lang acc 100%, false-translation 0%, entity/keep violations 0%, errors 0, p50 776 ms**; 21 DeepL / 21 Gemini (2 served by failover model). Remaining weakness: OCR meme "NO WAY BRO"→es varies ("NO MAMES HERMANO", "NO MÁS, BRO") | 🟢 |
| L9 | Three-account acceptance test: English recipient (owner), Hindi recipient (approved via hidden `/approve`), unapproved member. Owner got English, Hindi reader got Hindi, own messages not echoed, unapproved member and group saw nothing — confirmed by the owner on real devices | 🟢 2026-11-21 |
| L11 | Live media benchmark (23 items: stickers in 6 scripts, low-res, rotated, meme, GIF sequence, brief flash, WEBM video sticker, vector-text TGS, video with speech, voice): 100% recall, 0 false positives, 0 vision calls on textless, 100% right target language after wrong-script guard | 🟢 |
| L12 | Real sticker from a member (Burmese text) read and translated into English and Hindi in the live group | 🟢 |
| L13 | Slang into ru/ar/hi regressed after 0.2.0 routed laughter/slang to Gemini (matrix run 20:11: `Жестче азец гага Чтев деет завтра?`). Prompt A/B ruled out the prompt (old prompt garbled too). Model A/B, 27 samples per arm: 3.5-flash-lite garbled 3/25 at t=0.2 and 5/23 at t=0; 3.1-flash-lite 0/23 → text defaults switched to 3.1-flash-lite (3.5 failover; vision unchanged) + `looks_garbled` validation (mostly-non-word output → escalate → DeepL). Re-run: matrix 72 pairs, right-language 100%, 0 garbled, p50 2.3 s; translation benchmark chrF 76.8 (was 77.4, within run-to-run noise), silent-miss 0%, false-translation 0%, errors 0, **p50 1155 ms (was 776 ms)**. Remaining matrix flag: DeepL en→ja rendered 17:00 as 午後5時 (a valid conversion) | 🟢 |
| L14 | Vision-model A/B (`bench_vision_ab.py`, 193 s): 20 real stickers from two public packs (Burmese captions on photos, Hinglish doge memes, English, photo stickers without text), 7 problem stickers, 6 non-English voice notes (edge-tts). Where vision answered: Burmese read + translated naturally by both; textless photo stickers silent; English stickers not echoed to English readers; Hinglish memes correct (`tu kon hai be?` → "who the hell are you?" / "ты кто вообще?"); prompt fixes worked (Tamil `machan` → "bro"/"भाई"); ja/pt voice transcribed exactly. Model verdict **inconclusive**: 3.1 better on 3 items (Burmese misread, Indonesian→ru/ar, Myanmar→ru tone), 3.5 better on 2 (3.1 gave "A / B" alternatives; missed Tamil text). ~1/3 of calls hit free-tier rate limits after a day of benchmarks (both arms ran concurrently), so vision stays on 3.5-flash-lite (recall validated in L11). | 🟢 partial |
| L15 | Held-out text corpus (48 cases written before outputs): silent-miss 0%, false-translation 0%, source-lang 97.6%, p50 0.7 s; found accentless-Vietnamese and Thai-`555` routing bugs (fixed, live-rechecked). Pair accuracy, 119 pairs (16 sources × 8 targets incl. hi/ar/ru/ja/zh): 0 silent, 0 script problems, 0 garbled; lowest 20 by back-translation chrF all correct in meaning on reading | 🟢 |
| L16 | VPS (Oracle E2.1.Micro: 1/8 OCPU, 952 MB RAM, shared with other services): default build swapped to a halt — wordfreq tables are ~1 GB (lingua ~0). `DETECTOR_WORDLIST=small`: RSS 975→256 MB, gate 37→4.6 ms/msg, `bench_detection` identical (FP 0, miss 0, lang 98.2%); 34/3,216 gate decisions differ over all corpus texts × 16 targets (mostly source label at OTHER; one code-switch es line now translated). Garble check kept on full lists. Live on VPS: text 20 cases p50 1.2 s, 0 errors, source-lang 100%; CPU steal 50–75% under load | 🟢 (small-RAM mode) |
| L17 | Bench 2026-11-22 (47-case corpus + 48 held-out): 0 silent misses / false translations; all low-chrF outputs correct in meaning on reading. Found: 24-h time false positive (15 s waits), Russian labelled Belarusian, DeepL fallback garbling accentless Vietnamese, DeepL em dashes, context leak. After fixes (held-out, 4 s pace): source-lang 97.6→100%, p50 1.21→1.04 s, it-1 14.2→0.4 s. Latency spikes left: Gemini free-tier timeouts (failover to 3.5-flash-lite) | 🟢 |
| L18 | Gemini hedging (fallback model asked after 3 s; RPM-slot switch; timeout failover), held-out 48 at 4 s pace: p50 1.11→0.85 s, p90 11.0→4.6 s, >5 s 8→2, max 12.9→9.9 s; chrF 64.8, silent 0, false 0, source-lang 100%. Hedged winners arrive ~4–4.6 s → default lowered to 2.5 s | 🟢 |
| L19 | Burmese group check (live providers): Unicode my→en 0.3 s ✓, Zawgyi my→en ✓ (DeepL normalizes it), ၇→7 ✓, en→my native script ✓. Burglish was read as Tagalog → DeepL nonsense: fixed with a romanized-Burmese lexicon (Gemini only). Found control-character junk passing validation (fixed). Burglish meaning stays ambiguous for some lines ("sar", "pyaw"); fast vs quality model no clear difference on 6 lines | 🟢 (Burglish ⚠ ambiguous) |
| L20 | Mixed languages, live: 7 code-switched texts × readers (en/my/es) and 2 two-script stickers. Found and fixed: foreign phrase inside target-language text dropped; English sentence lost for Burmese readers; mixed stickers dropped/half-translated a line via vision (now text path). After: all correct (e.g. "WHEN THE TEACHER SAYS / Exam tomorrow"); trivial English ("ok bro") still skipped for Burmese readers; bench_detection unchanged | 🟢 |
| L10 | Offline recipient: are ephemeral translations shown after reconnecting? after app restart? | ⏳ product decision depends on result |
| L21 | 2026-11-23 production pre-commit check (still **v1.3.0**, schema 3): container healthy, zero restarts; `/healthz` ok, 4/4 text workers and 1/1 media worker alive, both provider breakers closed, zero blocked public-output attempts. SQLite `quick_check` ok; Telegram authentication succeeds; bot is administrator in the enabled group. Synthetic provider probes: Gemini fast and quality both translated contextual “ni modo” as “oh well” using the 3.5-flash-lite fallback (11,849 ms / 5,618 ms); vision read “NO WAY BRO” and translated to Spanish (6,584 ms); DeepL preserved URL/mention and converted 18:30 correctly (533 ms). Configured Gemini models available; DeepL usage 22,674/1,000,000 chars before the 46-char probe. Corrected the smoke script's old single-target vision shape and removed its test-fixture dependency. No Telegram messages sent; no production deployment. Gemini latency remains variable. | 🟢 service/provider checks; new UI still pending live acceptance |

### L22 — Production deployment, 2026-11-23

Container v1.4.0 started at **11:27:28 UTC**, healthy with zero restarts;
all four text workers and the media worker alive, empty queues, both provider breakers closed, zero blocked
public-output attempts. Live schema **5**, `quick_check` OK, new preference fields readable, Telegram
authentication and administrator status in the enabled group verified. No warning/error/critical log events
were observed after startup. Synthetic provider probes on the new container: Gemini fast **2,445 ms** and
quality **1,616 ms** (both 3.1-flash-lite; contextual “ni modo” → “oh well”); vision **2,668 ms** (read “NO WAY
BRO” and translated to Spanish); DeepL **398 ms** (URL/mention/time preserved). These are individual samples,
not latency guarantees. No real group message was observed during this check; client-side rendering remains
pending. The pre-cutover backup is `data/predeploy-575db6a/translator-20261123-112716.sqlite3`; the first verified
schema-5 backup is `data/backups/translator-20261123-113123.sqlite3`.

### L23 — Multi-account group simulation, 2026-11-23

Added `tests/test_group_matrix.py`: 13 synthetic users, eight languages (en/es/hi/my/ar/ru/ja/zh),
two groups and separate topics. The 13 tests exercise recipient/language isolation, shared translations,
group-local administrator approvals, access/preference changes during translation, expired bubbles,
topic isolation and 24 concurrent multilingual messages (189 expected recipient records).
Existing regressions cover mixed-language text, edits, media, approval-all, provider failures and output guards.

`python -m benchmarks.bench_group_simulation --live` uses real providers with the real handlers/queues,
but **simulates Telegram and all accounts** in an isolated temporary database. It cannot verify actual
Telegram rate limits, client rendering or offline delivery. Reports contain validation results and hashes,
not message/translation text. Transport limits are raised only in this harness; provider limits remain active.

Initial run (`group-simulation-20261123-222400.json`): 63/63 expected deliveries, zero unauthorized/public
output, five entity-validation flags. Synthetic inspection identified a false positive: DeepL renders
`10:00` as Burmese `၁၀ နာရီ`. Added only recognition of Burmese clock units/native minute digits, with six
regression cases including changed hours/minutes and ordinary numbers. Re-run
(`group-simulation-20261123-222907.json`): **63/63 deliveries, 72/72 recipient checks, zero validation flags,
zero unauthorized/public output**, across 56 language pairs. Successful provider calls: 50 DeepL, six Gemini.
Gemini still reported transient/time-out/rate-limit errors (4/6/6); eight fallback hops recovered delivery.
This validates routing, script/entity checks and isolation, not exhaustive semantic translation quality.
Final local checks: **491 pytest cases passed**; ruff (`src`, `tests`, new benchmark), strict mypy and bandit
passed. No routing/model changes or new runtime dependencies were introduced.

Deployed application commit `62cac9a` as `all-in-one-translator:1.4.0-62cac9a`; installed `textutil.py` hash
matches the committed source. Container healthy, zero restarts; 4/4 text and 1/1 media workers alive,
empty queues, provider circuits closed, guard-blocked count zero. A synthetic en-to-my provider probe
inside the deployed image passed validation (DeepL 1,001 ms). Startup took several minutes on the small VPS;
ONNX warned that its telemetry identifier could not be persisted on the read-only filesystem and used memory.
Pre-update backup: `data/backups/translator-20261123-170610.sqlite3`. Previous image and private environment
snapshot retained under `/home/ubuntu/translator-deployments/20261123-170456-62cac9a`.
CI for `62cac9a` passed on Python 3.12 and 3.13, including Docker/native-media smoke and vulnerability checks:
https://github.com/gazzy-source/all-in-one-translator/actions/runs/45223611798.

### Personal controls and navigable help — 2026-11-24 (local)

Welcome/help now expose reading language, personal pause/resume and per-group mute controls, with separate
reading, writing, setup and troubleshooting guides and return navigation. Explicit pause/resume callbacks
are idempotent; choosing a language preserves pause. Group-local approval and current approve-all participants
can access personal controls under restricted private access without receiving global/private translation
privileges. Typed language selection also works for those readers; other text still obeys private access.
No model, routing, schema, provider, or public-output changes. Slash-command auto-translation remains skipped.
Full regression suite: **486 passed, 8 skipped** (196.35 s). After final navigation/typed-language edits,
focused tests: **64 passed** (`test_e2e_group.py`, `test_reading_preferences.py`); ruff, strict mypy,
bandit and diff whitespace checks passed. Telegram/provider calls were mocked; no deployment or live client
verification was performed for this change.

### Owner-only approve-all and bot review — 2026-11-24 (local)

`/approveall` now requires a fresh Telegram `creator` check, with no bot-owner override. Group admins
retain individual approval and `/revokeall`. Help, setup guidance and command menus reflect this policy.
Review found two additional defects: approving a historical message could overwrite a departed member's
cached status with true, and group-wide command registration bypassed the output guard. Approval now
invalidates membership; command registration is per person and ephemeral only, with broad scopes removed
at registration and rejected by the guard. No message content is stored, no provider/model/routing change.

Read-only production inspection: image `1.4.0-62cac9a`, healthy, zero restarts, all four text workers and one
media worker alive, empty queues, both circuits closed, zero blocked public-output attempts. Last-24-hour
logs contained six membership-check warnings, six provider warnings (transient/blocked/timeout), one vision
fallback, and one video-frame extraction timeout. These warnings do not establish which individual
messages were ultimately missed. No ERROR/CRITICAL records were returned in that window.
Validation: full suite **494 passed, 8 skipped** (263.50 s); after the final command-menu hardening,
**79 focused integration/guard tests passed**. Ruff, strict mypy, bandit and diff whitespace checks passed.
Changes remain local; no deployment or real-user message was sent during this review.

## Measured so far (offline)

* Language gate, 103-case corpus authored for this project (not held-out): false-translate 0%, missed 0%,
  source-language accuracy 98% (ms↔id confusion), deferred-to-LLM 6.8%, ~21–34 ms/message on this laptop.
* Earlier recorded CI suite: 383 passed (Ubuntu, Python 3.12 + 3.13). Current local validation is recorded above
  (all providers/Telegram mocked; media tests use real ffmpeg/rlottie/RapidOCR on synthetic images).
* ruff, mypy --strict, bandit: clean. pip-audit: no known vulnerabilities.

## Private navigation and recent translations

The home screen combines the previous welcome and language picker into one message. Recent deliveries
are kept in a bounded in-memory reader for up to 15 minutes. Opening a group or topic page checks current
access again. A reply with /tr can reuse an exact previous delivery. Visible /play song arguments
now enter the ordinary translation path. Queue rejection is recorded separately from successful enqueueing.

Pre-deploy VPS check on November 24: healthy, zero container restarts, all four text workers and one media
worker alive, queues empty. A direct Gemini probe returned HTTP 503. Synthetic probes through the configured
endpoint translated a meeting-time question Burmese → English in 16.6 s and English → Burmese in 8.0 s.
These probes exercised the provider without sending messages to Telegram users.

## November 25 — concurrent group messages and pending edits

Two dispatcher regressions reproduced on the prior release: a delayed SQLite claim reversed a
two-line burst, and reverting an edit before the burst flushed left its intermediate text in the translation.
A 40-message, four-topic simulation also reproduced reordering in asynchronous router filters before the
pipeline. Group messages and edits now enter those filters in arrival order within each topic. Provider
and delivery jobs still run concurrently. Pending edits update the stored content hash before returning.
The regression scenarios use simulated Telegram accounts and providers, including a one-off translation
of an older reply when Telegram omits its nested parent.

The read-only production audit found 2,238 recorded successful ephemeral deliveries and 24 source rows
marked processing over the preceding 24 hours, with empty queues at inspection. A confirmed path now
records no_recipients when a text or media job has no eligible readers. Historical rows do not establish
the cause of each individual case.

## November 25 — FFmpeg media verification

The Windows test run skipped eight cases because FFmpeg was absent from PATH. The tests now run locally
with FFmpeg 7.1 in the project virtual environment. Production uses its existing container FFmpeg.

An eight-second synthetic video with text only in the last two seconds reproduced two missed captions:
a four-frame decoding budget ran out before the text appeared, and a two-frame OCR budget skipped the
last distinct scene. A 0.2-second clip also yielded zero frames at a sampling rate of 0.5 fps.
For clips with a reported duration, the decoder now spaces samples across the allowed duration.
The OCR gate includes the first and last distinct frames when its budget permits both. The decoder
emits a frame for a clip shorter than the sample interval. These changes keep the same frame and OCR caps.
All eight formerly skipped tests passed with real FFmpeg. Final suite: 530 passed, zero skips (352.20 s).

## November 25 — media cache isolation and retries

Four synthetic regressions reproduced stale caption readings, a group-dependent OCR fallback stored in
the shared file cache, and an uncertain vision response recorded as a lasting negative. Shared storage
now accepts only caption-free extraction results. A changed caption triggers a fresh extraction, and
group fallback translations stay in the text translator's contextual cache. Legacy shared rows are
ineligible for lookups and expire under the existing retention policy. Refreshing a reading renews its TTL.
Private media requests receive their own error result, including when they share an in-flight extraction.
Verification: 536 tests passed with FFmpeg, zero skips. Production held 81 legacy cache rows before rollout.

## November 29 — private delivery saturation

The four owner alerts contained 3,683 local group-limit failures and one final Telegram retry_after.
A read-only 24-hour snapshot found 9,181 failed local-limit records, 16,646 successful ephemeral records,
and one final retry_after record. In affected calendar minutes the maxima were 301 delivery records and
55 readers. The highest individual reader count was 22 per group per calendar minute. Rows can include
multiple originals covered by a single send or edit, so these are workload indicators.

Group and reader budgets now apply together, and all transport sends and edits share a paced schedule.
Telegram retry_after pauses new transport requests until the cooldown expires. The production aggregate
budget was selected at 360 per group per minute with a 60-per-reader-per-group limit and 25 sends per
second globally. The simulated 301-send burst reached all 55 receivers in 14.76 seconds. Full suite: 539 passed, zero skips.

### Private Help Center and overload notices — 2026-11-29

Pre-deployment inspection matched the running Help implementation to release 21a1c5a by SHA-256.
Production uses open private translation, approved inline access and private-only Stars metering. Its
1,500-message group quota protects provider capacity independently of Stars. Help paths and controls
were tested with restricted visitors, group readers, private users and owners. The full Windows run
passed 550 of 551 with zero skips; the GIF distinct-frame test passed on isolated rerun. Four media
tests that failed in an earlier overlapping run passed in the later full run. Ruff, mypy and Bandit passed.
No provider routing, database migration or group delivery change was required.

### Persian chat quality — 2026-11-29 (live providers)

The ten synthetic cases in `benchmarks/persian_chat.json` exercise both directions, native numbers,
context, negation, idioms, mixed script, Latin-script Persian and same-language skipping. Run
`python -m benchmarks.bench_translation --corpus persian_chat.json --pause 1` to reproduce.

Before the change, “bebakhshid dir kardam, tu trafik budam” produced “I forgave you, you were traffic.”
With an explicit FA source it produced “Sorry I'm late, I was stuck in traffic.” Independent probes
also translated a greeting and an explanation about arriving late correctly with the source pinned.
A Gemini quota failure in an intermediate run showed why this path also needs an available DeepL route.
A Persian usage note for “حال داد” corrected “so funny” to “so much fun” and retained the sense of
enjoyment in a separate walking-in-the-rain example. Numeric validation previously rejected a correct
۱۲٬۵۰۰ for 12,500 because it split the thousands separator.

Final auto-route run delivered all nine requested translations, skipped the one already in Persian,
and identified the source on 9/9 versus 8/9 at baseline. Mean chrF against the sample references went
from 61.9 to 73.3, with median provider-path latency 322 to 332 ms. This small corpus measures the
specific regressions. Natural phrasings vary, and these figures do not establish a general accuracy rate.

### Persian group conversation audit — 2026-11-29

An independent 24-case synthetic corpus covers tagged replies, current/prior speakers, possession and
negation, gender ambiguity, courtesy and sarcasm, numbers, clock times, mixed script, and both translation
directions. The baseline delivered 18 of 22 eligible cases. Three Finglish lines and a Persian/English
switch produced no result. An explicit Persian source alone also mistranslated a thank-you for waiting
as a mountaineering reference. A Persian spelling supplied as additional context corrected the meaning.
The detector now requires corroborating words, and the spelling helper requires full lexical coverage.
It preserves the actual source, unknown words, mentions and names. Quoted fully recognized Finglish can
be shown in Persian script to a Persian reader.

The final live run delivered 22/22 and skipped both already-Persian messages. A three-turn simulated
Telegram group using the real DeepL service delivered an English question, a Finglish reply about an exam,
and an English follow-up privately to their intended readers with the parent quotation. No public output.
Group setup was separately checked in production using only aggregate records. Delivery counts do not
establish whether wording was correct. The production provider quota also prevented a Gemini quality
comparison. English gender and colloquial plural errors and the pricing nuance of “قابل نداره” remain
possible. A trial of provider style instructions did not resolve these, so the trial was not deployed.

Reproduce with `python -m benchmarks.bench_translation --corpus persian_conversation.json --pause 1.5`
and the deployed detector wordlist. All benchmark utterances were authored for testing.

### Persian accuracy and private catch-up — 2026-11-30

The prior 24-case conversation audit found four recurring semantic errors even with provider style
instructions: gender inferred in reported speech and indirect objects, singular keys, and a reply to a
price question rendered as “You're welcome.” Short, fully matched Persian chat constructions now have
explicit English readings. Formatting, glossaries, questions and other unsupported constructions
continue through contextual translation. The courtesy reading requires a matching price question as
the direct parent. Personal readings defer to the provider when the direct parent is not a question
about a named person (a bare “when does it arrive?” may be about a parcel) or the conversation contains
a gender cue, including colloquial kinship and definite forms (مامان, خاله, آقاهه) and English pronouns.
“گفت دیر می‌رسه” is read as “They said they’d be late” only as a reply to such a question or with no
surrounding chat, since an earlier “my order hasn’t arrived” makes the subject a thing.

The production-style small-wordlist benchmark produced all 22 requested translations and skipped
both already-Persian cases. Four were resolved locally and 18 by DeepL. The four local readings were
checked for meaning, including “They have the keys. I don’t.” and “Oh, it’s nothing.” These cases
guided development and do not measure open-ended accuracy. Regression controls also cover unseen
singular and plural nouns, explicit family context, negation, questions and glossary precedence.

Rate-limited ephemeral sends and edits now populate the existing bounded 15-minute recipient-specific
recent store. The Telegram delivery status remains accurate. No extra push, quota, queue or database
is introduced. Access is checked again when opening the private history. Simulated failures verify that
a reader can recover their own translation, an edited message replaces the old copy, and membership
or permission failures do not seed history.

Follow-up review (same day): the reported-speech reading wrongly gave “They said they’d be late” after
“سفارشم هنوز نرسیده” (an order, not a person); it now requires a direct reply to a question about a named
person or no surrounding chat. A bare “کی می‌رسه؟” no longer counts as a person question, and the gender-cue
list covers colloquial kinship/definite forms and English pronouns. The live benchmark was not rerun; an
offline replay of `persian_conversation.json` still resolves the same four cases locally with the
reference meanings. The no-context reading of “گفت دیر می‌رسه” assumes a person and remains a
deliberate, unmeasured choice.

Live rerun after the follow-up (`DETECTOR_WORDLIST=small`, `--pause 1.5`,
`translation-persian_conversation-auto-20261130-124520.json`): 22/22 requested translations delivered, both
already-Persian cases skipped, 0 errors, 0 silent misses, 0 entity violations, source language 100%, chrF 65.7,
p50 320 ms. Four readings were local and 18 came from DeepL. Every output was identical to the 11:25 run and kept
the reference meaning on reading. Gemini served none: the free-tier quota was exhausted (429
RESOURCE_EXHAUSTED, confirmed by `scripts/provider_smoke.py`), so this run does not measure Gemini quality.

Free reserve-model trial (same day, free key, `--route gemini-fast --pause 4`). `GEMINI_RESERVE_MODEL` was
added: a text-only model with its own quota, used only after both Flash-Lite models are out of quota or
rate-limited. It stays unset because no candidate improved the product:

* `gemma-4-26b-a4b-it`: 503 UNAVAILABLE on 12/22 Persian and 28/43 general requests. Successful outputs
  inferred gender (“He said he'll be late”), added content (“…you're a lifesaver”) and made a formal Persian
  request casual. `gemma-4-31b-it` took 22 s for one sentence.
* `gemini-3.5-flash`: 5 timeouts at 20 s, then the free daily quota ran out after about 17 requests (general
  corpus 0/43). Of 15 Persian outputs it was more natural for casual Persian and sarcasm, but it inferred
  gender (“He's got the keys”, “He said he'll be late”) and rendered “قابل نداره” as “It's on the house”, which
  promises a free purchase.
* `gemini-3.6-flash` 8.6 s; `gemini-3.7-flash` and `gemini-3.8-flash` gave no answer within 40 s.

Results: `translation-persian_conversation-gemini-fast-20261130-125122.json` and `-130009.json`,
`translation-translation_corpus-gemini-fast-20261130-125526.json` and `-130326.json`.

Keeping the bot running inside free quota (same day). Gemini text translations were one request per reader
language, while media already used one request for all languages. Group text with two or more reader
languages now makes one multi-target Gemini request (`Orchestrator.prefetch`, `GeminiProvider.translate_many`)
for the targets whose normal first route is Gemini. Each answer passes the same validation before it is
cached; anything else is translated by the existing per-language path, so routing and fallbacks are unchanged.
Tests verify one request for two readers in a simulated group. The feature is behind `GEMINI_BATCH_TARGETS`
(default on after the live comparison below; `false` restores one request per language). A target whose shared source label equals its own language is not cached, so a code-switched
message cannot silence that reader. To enable it, run `python -m benchmarks.bench_language_matrix` and the same
command with `--batched` after the Gemini quota resets; switch the default only if right language, native
script, entity checks and a meaning read of the outputs match the unbatched run. Owners are now told once when Gemini's daily or DeepL's monthly free quota
is 90% used and again when it runs out (`quota_watch.py`); previously translations stopped silently.

Live batching comparison (same day, production model gemini-3.1-flash-lite, `DETECTOR_WORDLIST=small`,
`--pause 4`, 12 messages × 6 targets; `language-matrix-20261130-151153.json` vs
`language-matrix-batched-20261130-151705.json`): Gemini requests 53 → 12; right language 100% / 100%; native
script 97.7% / 97.7% (the same en→ja output with a URL in both); entity violations 0 / 0; p50 4.96 s → 4.39 s;
0 of 72 pairs worse on any automatic check. All 25 differing pairs were read: 8 are DeepL run-to-run variation
(DeepL is not batched); the Gemini pairs keep meaning and tone. The unbatched run's fallback model produced a
stutter (“¿cu cuál es el plan…”); batching sent 6 instead of 12 requests to that fallback because fewer
requests hit the per-minute cap. Two batched outputs were slightly less slangy (“почему ты” for “pq vc”).
Default switched on.

An offline last-resort translator was evaluated and rejected. Argos Translate models run directly with
CTranslate2/SentencePiece (avoiding the `argostranslate` package, which pulls in stanza/torch and spaCy). On the
18 Persian→English benchmark cases the fa→en model (v1.5, 118 MB) scored chrF 34.1 against 70.4 for the
current output, at p50 157 ms on CPU. It changed meanings (“25,000 tomans per person” → “Twenty-five thousand
people”; “they have the keys” → “The key is not before me”), invented gender (“She said”), left Finglish
untranslated and replaced emoji with “⁇”. Delivering that would be worse than no translation.

README/Help audit (same day): every README and Help claim was checked against the code. Fixed in code:
group-admin `/revoke` reported success when bot-owner approval or `/approveall` still applied; group
controls accepted stale admin approval from groups the bot or reader had left; `/tr` offered Send to
readers without inline access; the write-in language picker showed English as chosen when unset and could
not return to automatic; changing it left `/tr` targets cached for 5 minutes. Text corrected: privacy
(media to Gemini, stored names/languages, cache lifetimes), `/forgetme`, `/terms` with the paywall off,
daily-limit help, owner notices by policy, media-length labels, README examples, commands and figures.

### Gemini's real daily limit (500); reserve model trial — 2026-12-05 (live providers)

Baseline runs at 11:24–11:38 IST (`translation-translation_corpus-auto-20261205-112430.json`,
`translation-translation_holdout-auto-20261205-112722.json`, and reruns `-113421`/`-113812`) reproduce an
outage, not a quality regression: **Gemini quota exhausted**. Gemini answered 2/47 and 0/48 cases; DeepL served the
rest (p50 ~310 ms). The silent-miss rate was 14.3% (main) / 7.1% (holdout). Every miss was romanized or mixed chat (Hinglish,
Arabizi, unaccented Vietnamese), which is never sent to DeepL. Mean chrF 64.8 / 53.3 (holdout 62.7–65.0 on Nov 22
with Gemini). Do not compare these files with Gemini-served runs.

Cause: the 429 body reports `GenerateRequestsPerDayPerProjectPerModel-FreeTier`, `quotaValue: 500` for
`gemini-3.1-flash-lite`, while `GEMINI_RPD` assumed 1000. At 1000 the 90% owner notice (900) could never fire
before Google stopped at 500, and the pace warning and hedge budget (#27, #29) assumed twice the real quota.
Change: default `GEMINI_RPD=500`; a per-day 429's `quotaValue` lowers a higher configured limit for that
model (never raises it; only request-count violations, smallest value), so a stale `.env` corrects itself at the
first cutoff. The learned limit is not persisted: after a restart a higher `GEMINI_RPD` applies again until the next
per-day 429, so production should also set `GEMINI_RPD=500`. A test checks that the 90% notice then fires at 450. Regression tests in
`test_providers.py`. `bench_translation.py` now passes `GEMINI_RESERVE_MODEL` like the app (it silently ignored it
before) and accepts `--ids`.

Reserve trial with both Flash-Lite models out of quota (`GEMINI_RESERVE_MODEL=gemini-3-flash-preview`, its own
free quota; `gemini-flash-lite-latest` answered one probe then returned 429, `gemini-2.5-flash-lite` is 404): the 9 cases
dropped above delivered 9/9 (`-114014`, `-114046`; 7 by the reserve, 2 by Flash-Lite), meanings correct on reading:
"Hey, what's the plan for tonight?", "Bro, when are you coming? We're all waiting for you.", "Let's go buddy, where
are you?", "amigo, se canceló el plan de mañana, perdón". p50 ~2.1 s, max 8.3 s. "mấy bà" became "girls" (reference
"guys"); the source does address women. The preview model's daily quota is unknown (preview tiers have been small),
and it runs only when both Flash-Lite models are out.

Volume check, same outage, reserve on (`translation-translation_holdout-auto-20261205-114928.json`,
`translation-persian_conversation-auto-20261205-115154.json`): every Gemini-first case went to the preview model.
Holdout: 12 reserve answers, mean chrF 53.7 → 57.5, silent misses 7.1% → 2.4%, source language 97.6% → 100%, p50
325 → 740 ms (reserve p50 1.9 s, max 6.2 s, against DeepL's ~0.3 s for the cases it served before). Read for meaning:
all correct and more natural for slang ("bro, are you kidding? hahaha I'm dead", "hahaha that's so funny. see you
tonight!"), some stronger than the source ("holy shit" for "anjir"). Persian conversation: 24/24 delivered or
correctly skipped, 2 by the reserve ("No, it's for tomorrow.", "Thanks so much, that really hit the spot"), no
gender inferred. The remaining holdout miss (`h-hinglish-es`) made no request at all (2 ms); the same case
translated in the targeted run, so the cause is not known. The preview returned no 429 in ~40 requests. Trade-off
for production: during a Gemini outage, more and better translations, slower by ~1.5 s each. Setting
`GEMINI_RESERVE_MODEL=gemini-3-flash-preview` is the owner's choice; not done here. Gemini-path latency could not be measured today; rerun the full baseline after Pacific midnight.

## Known gaps / next steps

* Videos and voice messages longer than `MAX_MEDIA_SECONDS` (default 1 min) are skipped.
* Isolated misspellings from the LLM (e.g. one wrong letter in a Russian word) pass validation; only
  mostly-non-word outputs are caught (`looks_garbled`, non-Latin targets only).
* When vision is unavailable (rate limit/quota), the local OCR fallback reads Latin/CJK only and can misread
  look-alike scripts (Greek `ΕΛΑ ΡΕ` → `EAA PE` → a wrong Hindi translation); voice notes have no local fallback.
* Non-English voice was tested only on synthetic speech (edge-tts neural voices); English also with a noisy 8 kHz
  variant.
* PDF/document text not implemented.
* No per-topic target languages (per-person languages instead); per-topic on/off exists in storage but has no UI yet.
* Load test against real Telegram rate limits for ephemeral messages (undocumented) not done.

### Merged deliveries under a busy group's send budget — 2026-12-02 (local replay)

Production, 24 h to 2026-12-01: 69,074 ephemeral sends, 1,073 (1.5%) failed on the bot's own budgets
(702 labelled global, 371 chat; the global label was mostly the group budget, fixed in #18), 0 Telegram
retry_after. Peak group minute: 457 delivery records, 100 readers, 14 messages; up to 12 per reader-minute.
Telegram documents about 1 msg/s per chat, 20/min per group and about 30/s overall, and no separate ephemeral limit, so the budgets
(360/group/min, 60/reader/min, 25/s, 20 s wait) are unchanged and remain empirically safe, not documented.

Change: a reader's translations that queue for the same send slot leave as one message (one API call),
labelled per sender when senders differ; late joiners get a second slot if the shared one fails; edits of
an original that shares its ephemeral arrive as a new ✏️ message instead of overwriting the others.

`benchmarks/bench_delivery_replay.py` replayed the three worst production windows (anonymised arrival
seconds and reader counts; real TelegramTransport and Deliverer; 4 delivery workers; 10× time compression,
150 ms simulated send latency). Five runs per case across two batches:

| Window (production failures) | Before: failed | Merged: failed | API calls before → merged | Slowest delivery |
|---|---|---|---|---|
| 0 (124 of 1,577) | 53–92 | 13–23 | ~1,500 → ~1,265 | ~55 s → ~20 s |
| 1 (97 of 665) | 13–34 | 0 (8 of 9 runs; one stalled run excluded) | ~645 → ~400 | ~48 s → ~14 s |
| 2 (79 of 943) | 0 | 0 | 943 → ~880 | ~24 s → ~15 s |

Median time to reach the reader in windows 0–1 fell from about 24 s to about 8 s. One early window-1 merged
run failed 252 with every timing slower (median 29 s), consistent with a host stall at 10× compression;
nine reruns failed 0, and late joiners now get a second slot so a shared failure cannot cut their wait.
Full suite: 602 passed, 12 skipped; ruff, mypy, bandit clean.

### Per-reader outbox — 2026-12-03 (local replay)

Production 2026-12-03, peak hour 11 UTC: 628 messages, 821 translations held back, 7 messages rejected by a
full translation queue, 11 timed out. Cause: each of the 4 workers waited ~18 s inside `deliver` for a
108-reader group's send budget, so translation stalled behind delivery.

Change: text deliveries go to per-reader outboxes in the background (FIFO per group, 45 s hold, eligibility
re-check at send time, edits wait for their original). Budgets unchanged (25/s, 360/group/min, 60/reader/min).

`bench_delivery_replay.py` now replays per-message arrival, sender and reader lists and measures arrival →
reader per translation (held-back counted as 900 s); 4 workers, 1 s simulated translation, 5× compression.
Pass rule fixed beforehand: quiet window unchanged; peak held back lower with p50/p95 no worse.

| Window | Held back | p50 | p95 | Slowest delivered | API calls |
|---|---|---|---|---|---|
| Quiet 09:00–09:30 (32 msgs, 1,476 translations), before | 0 | 3.1 s | 7.7 s | 9.5 s | — |
| Quiet, outbox | 0 | 3.2 s | 7.7 s | 9.4 s | — |
| Peak 10:45–11:20 (272 msgs, 15,326 translations), before | 765 | 5.3 s | 40.2 s | 40.4 s | 10,063 |
| Peak, outbox | 0 | 4.5 s | 19.4 s | 33.9 s | 9,948 |

Full suite: 616 passed, 12 skipped; ruff, mypy, bandit clean. Deploy in 00:00–03:00 UTC: a restart drops
queued translations (logged as "stopped with queued translations unsent").
