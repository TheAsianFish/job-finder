# Architecture Decisions

Significant deviations from and interpretations of the master spec, with reasoning.
The spec's own priority order governed every call: **reliability > accuracy >
maintainability > breadth > speed > visual polish.**

## AD-1: Synchronous SQLAlchemy instead of aiosqlite

The spec suggests `aiosqlite`. We use synchronous SQLAlchemy 2.x on `sqlite3`:

- Network I/O (the actual bottleneck) is fully async via httpx; DB writes are
  local microsecond operations on a single-user SQLite file.
- Alembic and sync sessions are first-class and battle-tested; async ORM
  sessions add a class of subtle bugs (lazy-load in wrong context, greenlet
  plumbing) with zero benefit at this scale.
- The scanner serializes DB writes behind an asyncio lock, avoiding SQLite
  writer contention entirely. WAL mode is enabled for reader concurrency.

## AD-2: Custom asyncio scheduler loop instead of APScheduler

The daemon is a plain asyncio loop that ticks every 30 seconds, maintains
per-company `next_run_at` times (tier interval + jitter), and detects
sleep/wake by watching for wall-clock jumps. APScheduler would add a
dependency and its own persistence/timezone complexity for what is, at core,
"scan whatever is due." Catch-up after Mac sleep is inherent: overdue entries
are simply due, and each is scanned exactly once.

## AD-3: Central normalization, thin adapters

The spec's adapter contract includes `normalize()`. Instead, adapters return a
minimal `RawJob` and all enrichment (title classification, season parsing,
eligibility, scoring, explanations, hashing) happens once in
`pipeline/normalizer.py`. Every source gets identical matching behavior, and a
scoring fix never requires touching seven adapters.

## AD-4: Three-tier identity for deduplication

Per spec §6.2, each job registers three aliases: exact source identity
(adapter+company+job id), canonical apply URL (tracking params stripped), and
a fuzzy key of company + normalized title + **city-level** locations.
City-level (not full-string) location keys let an ATS listing merge with the
careers-site copy of the same role ("San Francisco, CA" vs "San Francisco")
while different cities stay distinct. Titles alone never merge jobs.

## AD-5: Closure requires two consecutive *successful* misses

A per-job `consecutive_misses` counter increments only when a successful scan
omits the job; failures never advance it. A source that previously reported
≥5 jobs and suddenly reports zero triggers an anomaly warning and skips
closure processing entirely (likely outage or site migration, spec §22).

## AD-6: Baseline auto-guard

Beyond the explicit `baseline` command, `scan` detects "first run + empty
database + baseline never recorded" and silently converts to baseline mode
with a prominent log line. Alert flooding on first run is impossible, not
merely discouraged.

## AD-7: Playwright is an optional extra

`uv sync` does not install Playwright; `uv sync --extra browser` does. The
adapter degrades to a clear config error with install instructions. Rationale:
the default install stays light, and browser automation is a last resort per
spec §8.7.

## AD-8: Unsupported-ATS adapters are explicit placeholders

Workday, SmartRecruiters, iCIMS, Eightfold, SuccessFactors, and Taleo raise a
structured `unsupported` error explaining the configuration alternatives
(jsonld/sitemap/html_generic/playwright). Spec §8.8 forbids building on
undocumented endpoints; big-tech seed companies using those systems ship
`enabled: false` with notes so a fresh install has zero permanently-failing
sources.

## AD-9: Alert-level decision happens at ingest, delivery is separate

The scanner classifies each new job (immediate / digest / dashboard /
suppress) and records digest-pending state; the Discord notifier is a separate
layer that consumes job IDs, marks `alerted_at`, and refuses to re-alert.
Crash between classify and send can only cause a missed alert, never a
duplicate.

## AD-10: File-based settings, read-only settings page

The dashboard settings page displays loaded config but does not edit it. YAML
+ .env are the single source of truth (versionable, diffable); a write path
from the web UI would need validation, locking, and reload semantics that buy
nothing for a single local user.

## AD-11: CSRF via HMAC of the app secret

State-changing dashboard POSTs require a token derived as
`HMAC(secret_key, constant)`. With a single local user and a
localhost-bound server, this is sufficient to block cross-site form posts;
full session-based tokens would add state without adding protection here.

## AD-12: Season inference never promotes low confidence

`SeasonResult.confidence` is carried end-to-end: 1.0 only for explicit
title season+year; description evidence 0.9; start-month phrases 0.85–0.9;
season-word-without-year 0.7. There is deliberately **no** posting-month
heuristic (spec §11.2's example: a generic November posting stays
"unspecified"). The Discord embed labels anything under 0.9 as "(inferred)".

## AD-13: Conditional HTTP requests deferred

ETag/If-None-Match plumbing between source_state and adapters is scaffolded
(columns exist) but not wired. The ATS APIs polled here return small JSON
payloads at 20-120 minute intervals; the politeness win is marginal against
the complexity of 304-handling in every adapter. Revisit if scan volume grows.

## AD-14: Same-source fuzzy matches never merge distinct requisitions

The fuzzy alias (company + normalized title + location set) exists to bridge
the *same posting* seen through different sources (e.g. Greenhouse API vs
JSON-LD). Real boards also post genuinely distinct requisitions with
identical title and location (shift/team variants — SpaceX's board carried
22 such pairs at last check). Merging those made the stored description
flip-flop on every scan, generating perpetual bogus "changed" rows. Rule: a
fuzzy match is rejected when both records carry different concrete
`source_job_id`s from the same adapter; only cross-source matches may merge
on the fuzzy key. Alias registration skips (kind, hash) pairs owned by a
sibling job, so the first requisition keeps the fuzzy alias.

## AD-15: Cloud scan state lives in the Actions cache, not artifacts

`actions/download-artifact@v4` only sees artifacts of the current run unless
given an explicit `run-id` + token, so artifact-based restore silently failed
and every hourly cloud run re-baselined an empty database — the baseline
no-flood guard then (correctly) suppressed all alerts, forever.
`actions/cache/restore` with a `radar-db-` prefix restore-key matches the
most recent prior run's save, giving rolling continuity with first-party
actions. Cache eviction (10 GB LRU) just causes one silent re-baseline,
which the no-flood guard already makes safe.

## AD-16: Enterprise ATS adapters on verified per-site JSON, not placeholders

Spec §8.8 lists Workday/SmartRecruiters/Eightfold as "placeholder +
documentation" but explicitly allows "a company-specific adapter or
configurable fetch strategy with tests" once "a stable public JSON request
is discovered". Every FAANG+ seed sat disabled behind those placeholders,
which defeated the registry's purpose. Verified 2026-10-06:

- **Workday**: every tenant serves `POST /wday/cxs/{tenant}/{site}/jobs`
  (list + facets) and `GET …{externalPath}` (detail) to its own job-list
  page. The adapter keeps itself narrow: early-career facets
  (`workerSubType = Intern / New College Graduate`, `jobFamilyGroup = Univ
  Employment`) are discovered per tenant from the first response, so only
  that subset is paged; a `searchText` fallback with title filtering covers
  tenants without such facets; detail GETs are capped; the whole thing
  honours robots.txt; any shape change raises (never an empty list).
- **SmartRecruiters**: the Posting API *is* documented and public; the
  placeholder was simply wrong. Zero `totalFound` is a config error.
- **Eightfold** (Netflix), **amazon.jobs**, **github.careers**,
  **atlassian.com/endpoint/careers/listings**: single-site JSON endpoints
  the pages themselves consume. Each is its own small adapter rather than
  a "generic JSON mapper" config, because YAML field-mapping DSLs are
  harder to test and debug than 80 lines of Python with a fixture.

Large boards get an **early-career pre-filter** at the adapter (shared with
the classifier's title rules) because each posting costs a detail request;
Greenhouse-style single-payload boards are still stored whole.

## AD-17: Per-source baseline, not just per-database

Spec §14.1 says a first run must never flood. The guard only checked
"database empty", so adding 80 companies to a live registry would have
fired hundreds of immediate alerts. A source with no prior successful scan
and no stored jobs is now baselined on its own (`is_baseline=True`, no
alert classification) and summarised once in a "new sources imported"
embed listing its best open matches — the backlog is visible, the channel
is not flooded.

## AD-18: Digest fairness over pure score order

A core-tier board with 2,400 postings (Anduril) produces more
above-threshold intern variants per scan than the digest's 10-line section
could show, so every digest read as "Anduril, Anduril, Anduril". Sections
now cap each company at three lines (best first) and summarise the rest on
one line; long sections chunk across embed fields rather than truncating a
Markdown link mid-URL. Score still orders within the cap.

## AD-19: robots.txt matching follows RFC 9309, not `urllib.robotparser`

The stdlib parser applies rules in file order, so Netflix's
`Disallow: /` followed by `Allow: /api/apply` read as "disallowed" even
though the site explicitly opens its job JSON. RFC 9309 (and Google's
documented behaviour) use longest-match with Allow winning ties; a
60-line matcher implements exactly that, with tests. Vendor APIs with
their own documentation (Greenhouse, Lever, Ashby, SmartRecruiters) are
polled as APIs and not subjected to robots checks, matching the spec's
distinction between crawling pages and calling public ATS APIs.

## AD-20: Off-season windows are first-class and self-expiring

Target windows gained `fall_2026` and `winter_2027`; the scorer ignores
any window whose end date has passed, so stale YAML never keeps rewarding
a season that is over. A Summer-specific immediate-alert override mirrors
the existing off-season one (core/strong, explicit season, start still
ahead), and the immediate bar dropped 82→78 (audited in
`tuning_history`): the user asked for *more* Summer and off-season
internships, and the data showed strong-tier Summer 2027 SWE intern roles
with thin descriptions stalling at 78–81.

## AD-21: Simplify lists as a secondary source, employer boards stay primary

Spec §28 allows public GitHub internship lists as secondary signals. The
SimplifyJobs lists are published as structured JSON
(`.github/scripts/listings.json`) on raw.githubusercontent.com, which serves
no robots.txt and a 5-minute CDN cache, so they are polled as data files,
not scraped pages. Their value is coverage we cannot reach directly
(Google, Meta, Apple, Microsoft, Tesla, Citadel, SIG, ~1,600 long-tail
employers), not speed on employers we already poll.

- Each posting is resolved to a company: apply-link board token first
  (immune to naming differences), then normalised name / alias / multi-word
  prefix, else a synthetic `enabled: false` company at the source's tier.
- **Employers the registry scans directly are skipped**, so a posting never
  alerts twice and the employer board remains the source of truth.
- Listings have no description; the adapter writes one sentence per listing
  field (terms, category, degrees, sponsorship). Nothing is inferred, and
  "Summer 2027" in the terms reaches the season parser at 0.9 confidence.
- Stored jobs carry `source_name = <list id>`; closure and per-source
  baseline are scoped by source, so retiring a Simplify row closes only
  that row, and a company fed by two sources never has one close the
  other's jobs.

## AD-22: Ten-minute hot cadence; parallel slots for documented API hosts

GitHub schedules fire at best every few minutes, and a full registry scan
took ~14 minutes because ~110 Greenhouse boards shared a one-slot gate on
`boards-api.greenhouse.io`. Two changes:

- Documented job-board API hosts (Greenhouse, Ashby, Lever,
  SmartRecruiters, raw.githubusercontent) get 2–4 concurrent slots with a
  0.25–0.5 s start-to-start gap; employer-hosted sites keep one slot / 1 s.
- `scan --mode auto` (cloud, every 10 minutes) runs the full registry when
  the last full scan is about an hour old, otherwise the hot set: core-tier
  employers plus the Simplify feeds. Every run is one job in one
  concurrency group with one SQLite state, so there is no duplicate-alert
  risk from overlapping workers.

## AD-23: Unchanged postings skip re-normalisation; no same-board merges

A cloud full scan took 24 minutes. Profiling showed almost none of it was
network: every scan fully re-classified, re-scored and re-hashed every
stored posting (twice for existing ones) while holding the database lock,
so Anduril's 2,474 unchanged jobs cost 96 s of CPU and every other source
queued behind it.

- `jobs.raw_hash` fingerprints the adapter payload plus everything that
  changes scoring (profile, scoring config, title rules, company tier,
  `NORMALIZATION_VERSION`, UTC date). Equal hash ⇒ fast path: last-seen,
  miss counter, freshness points and the "First seen" reason are updated
  exactly as a full re-score would; nothing else is recomputed. Any config
  or code change, or a new day (target windows can expire), re-scores
  everything once. Bump `NORMALIZATION_VERSION` when matching code changes.
- Existing postings are normalised once, not twice; classifier terms use a
  literal pre-check before the regex (identical results on 5,000 real jobs,
  6× faster).
- Profiling also exposed rows merged before AD-14: two Anduril
  requisitions sharing one row via a stale identity alias, overwriting each
  other every scan (~50 bogus "changed" rows per scan). The AD-14 rule now
  applies to every alias kind: the same adapter with different concrete
  job IDs never merges. Legacy merges are split out once, quietly
  (`is_baseline`, no alert).

Anduril persist: 96 s → 0.6 s at steady state.

## AD-24: Self-chaining cloud scans; cron only as a restart fallback

GitHub delays and drops scheduled workflows on low-activity repos: the
hourly cron here fired about four times a day, and a new `*/10` cron fired
zero times in its first 40 minutes. Polling cadence cannot depend on it.
Each run therefore dispatches the next one when it finishes (the workflow
token may trigger `workflow_dispatch`), sleeping first so consecutive runs
start `CHAIN_MIN_INTERVAL_SECONDS` (default 600) apart. The chain step runs
even when a scan fails, so one bad run does not stop polling; the cron
restarts the chain if a run dies before reaching that step. One concurrency
group keeps a single writer for the SQLite state, and old DB caches are
pruned to the newest three. Stop: `gh variable set CHAIN_SCANS --body false`.

## AD-25: Graduate-degree-only roles are excluded; internships first

Patrick (BS, Dec 2027) cannot apply to PhD/Master's/MBA-only roles, and
they were reaching notifications because intern titles bypass the normal
title exclusions. A title naming PhD/doctoral/postdoc/Master's/MBA (or "MS"
inside a degree list such as "(MS)" or "MS/PhD") is now hard-excluded even
on intern titles, unless it also opens the role to undergraduates ("BS/MS",
"Bachelor's", "UG"). Simplify listings whose own degree field lacks
Bachelor's are dropped at the adapter. Live sample: 230 of 7,541 active
early-career jobs excluded, no false positives in review ("MS Teams" and
"Southaven, MS" are kept). `NORMALIZATION_VERSION` 2 re-scores stored jobs.
The Simplify new-grad feed is disabled while the focus is internships.

## AD-26: Patrick's stated priorities encoded in scoring, not prose

2026-10-08: internships only; Winter/Spring/Summer/Fall 2027 first; backend,
AI backend, AI/ML, full stack; any US location; startups need reasonable pay
unless remote or a brand name compensates. Encoded as: `internships_only`
gates alerts and every digest section (full-time roles stay dashboard-only;
an internship is an intern/co-op title, a season+year title, or an
internship-list row); target-window priorities (fall_2026 55, 2027 seasons
95-100, new grad 40); role weights (ml_systems 20, fullstack 19, embedded 8);
empty `preferred_locations` = any US location scores full; and a posted-pay
component (-8..+4) parsed only from explicit "$X-$Y per hour/year" text,
with low pay softened for remote roles and core/strong employers. Profile
skills are synced from the resume and drive a have/missing keyword line on
every alert. Disabled sources no longer raise silent-source warnings.
`NORMALIZATION_VERSION` 3 re-scores stored jobs. All changes audited in
`tuning_history`.

## AD-27: Full-time roles by alignment, not a blanket ban

2026-10-08 (Patrick): full-time roles are welcome if they fit his timeline;
he could graduate early (after Summer 2027) and start Fall 2027 or any time
from early 2028. `preferences.full_time_roles` (`never | aligned | always`,
default `aligned`) replaces the earlier internships-only switch. A full-time
role notifies only with an explicit entry-level signal (title, or a strong
description phrase such as "new grad" / "recent graduates"; a stray
"university" in boilerplate does not count), no 2+ years of required
experience, no target class earlier than his (catches "New College Grad
2026"), and no stated start before `full_time_earliest_start` (2027-08-01).
`candidate.earliest_graduation` makes graduation windows an overlap test
against Aug-Dec 2027. Posted pay became a gentle nudge (-3..+3) because many
postings omit or misstate pay; missing pay is always neutral. Jobs from
sources disabled in the registry are now closed, since nothing could ever
re-confirm or close them otherwise.

## AD-28: Adaptive resumes from the user's own LaTeX, behind a guard

The resume source of truth is Patrick's `resume.tex` (Jake's template),
kept in a **private** repo (`TheAsianFish/career-private`, cloned at
`resume/private/`, read/written by CI through a write deploy key in the
`CAREER_DEPLOY_KEY` secret). Commented-out entries are the bullet bank;
lines commented twice are superseded wordings and ignored.

Tailoring is deterministic first: real jobs always stay; the first live
project (the flagship) always stays and leads; flexible slots and other
projects go to the best-matching bank entries, and a reserve entry must beat
a live one by a margin; one venture never appears twice; a live entry's
opening summary bullet stays first; skills lines keep every item but lead
with the posting's; total bullets never exceed the master's, and pdfLaTeX
recompiles with trimming until one page. Engine: real pdfLaTeX (TinyTeX,
no sudo) because the template uses pdfTeX primitives and must match the
Overleaf output exactly.

Optional polish runs Claude Code headless (`claude -p`, so the Max plan,
not an API key). Every rewrite passes a guard or is discarded: no number
absent from the original bullet, no vocabulary skill absent from the bank,
no capitalised name or acronym absent from the bank, length within
60-120%. The ATS report separates matched keywords, ones the bank has but
the page doesn't show, and true gaps that must not be claimed.

Delivery: cloud scans tailor a resume for each fresh immediate alert (at most
five per run), attach the PDF to a Discord message beside the alert, and
archive `.tex`/PDF/ATS/meta in the private repo. Public CI logs print counts
only. The applications log (`applications.yaml`) lives in the private repo,
is synced into the DB every scan (outcomes, digest exclusions), and is
written by `opportunity-radar apply` / `jobs status`, which commit and push.

## AD-29: Resume checks, not resume spam; stories, not keyword sprinkles

Patrick's feedback on the first tailored resume (2026-10-08): bland, and not
needed for that role. Two changes.

**Assessment-gated checks.** A fresh immediate alert at a core/strong
company in a target role family gets a deterministic fit assessment of the
standing resume (fetching the full description from Greenhouse / Lever /
Ashby / Workday when the role came from the Simplify list). Severity
`fits` is silent. `tune` needs a concrete fixable issue (material the
resume hides, a clearly better reserve entry, measurable lift) or two
independent weak signals; `gap` means the role centres on a skill the
resume genuinely lacks. Calibrated on 227 alert-grade target roles: 94%
silent. Flagged roles get Claude's candid review (weak bullets with fixes,
project and culture fit, competitiveness, swaps, a new-project proposal
appended to the private `reports/project-queue.md`) plus a tailored
resume, in one Discord message with the PDF and `review.md`.

**Story rewrites.** The writer now rewrites whole entries with the job
description, the reviewer's fixes, and explicit direction: technical
STAR/XYZ stories, precise engineering vocabulary, restructure don't
paraphrase. Reviewer-recommended reserve swaps are applied by the
selector. Truth stays mechanical: numbers must exist in that entry's
facts, skills in the resume, names/acronyms in the resume (plus generic
engineering acronyms), and each entry keeps its original length budget so
the page never forces content out. On overflow, rewrites are undone
before content is trimmed; rewrites that lose keywords versus the same
selection are undone.

**Applications from Simplify.** The Simplify Job Tracker's official
Export CSV is imported (`applications import-simplify`, or drop it in the
private repo's `imports/`; every scan merges it). Matching is by link,
else company + title; status only moves forward. MyGreenhouse has no
export or API; logged-in scraping is out of scope.

## AD-30: Every alert carries a resume verdict; reviews on demand; strong tier hot

- Alerts gain a "Resume" line computed deterministically at send time:
  ✅ fits (apply as-is), ⚠️ worth tuning, 🛠️ gap, or ❔ not assessed (no
  full description stored). Silence after an alert used to be ambiguous
  ("fits" vs "never checked"); now the decision is on the alert itself.
- `resume review-url <link>` and the `review-role` agents task (runnable from
  the GitHub mobile app) give a forced, brutally honest review + tailored PDF
  for any Greenhouse/Lever/Ashby/Workday posting, tracked or not.
- Strong-tier companies join the 10-minute hot set (core was there already).
  Observed 2026-10-08: DoorDash's "Software Engineer, Intern - Labs (Summer
  2027)" has Greenhouse first_published 02:50 UTC but was absent from the
  public board API at 06:29 and present at 07:30 (detected then). ATS
  "published" timestamps can precede public visibility; "Detected" in alerts
  is when we first saw it publicly, now within ~10 minutes for core/strong.
- Alert fields renamed: "First seen" -> "Detected" (our detection time),
  "Posted" -> "Posted (per ATS)".
- Tests run against an empty private dir by default (autouse fixture), so a
  developer's real resume never influences results.

## AD-31: Fixed experience, free projects; stronger bullets need Patrick's word

Patrick's direction (2026-10-08): keep experience as written, reshuffle
projects per role, prioritise passing the ATS, and let the writer drop a
weak bullet or write a brand-new, stronger one. When a stronger bullet needs
a fact that is not written down, ask him instead of either inventing it or
silently giving up.

- **Selector.** Every live experience entry appears, in date order, and
  commented-out experience never swaps in (only bullets vary). Projects have
  no protected anchor any more: every slot goes to the best live or reserve
  project (reserves still need a margin), ordered by relevance.
- **Writer.** May write one bullet fewer than shown for entries with 3+
  bullets, may use any fact of the entry (reserve and verified included),
  and is told to mirror the posting's exact terms (acronym plus expansion
  where the posting uses the long form, key terms first). No keyword
  stuffing: the guard and a human reader both check.
- **Proposals.** The writer returns bullets it believes are stronger but
  that need an unwritten fact as `proposals`, each with the specific facts
  to confirm; bullets the guard rejects for an unknown number, skill or name
  become proposals too. They never reach a resume directly. Per role,
  fresh ones (never proposed before, not already verified:
  `proposals/log.yaml`) go to one pull request in the private repo that adds
  them to `verified.yaml` plus an interview prep sheet (`prep/`: how it
  works, trade-offs, likely follow-ups, numbers to know). Merge = true (edit
  first to correct; delete a block to reject one); close = reject all, never
  asked again. Discord gets a ping with the PR link. Without a token or `gh`
  the same content is saved to `proposals/pending/`.
- **Verified bullets** load beside `resume.tex` as extra facts of their
  entry: the selector may show one in place of a weaker live bullet (never
  growing the page budget) and the guard accepts their numbers and names.
- **Approval means "this happened"**, not "I could do this". Skills not yet
  practised go through the project builders (AD-32) first.
- **Token.** `AGENT_GH_TOKEN` (fine-grained PAT, TheAsianFish, all repos:
  administration, contents, pull requests, issues, workflows) is passed to
  the resume steps as `CAREER_GH_TOKEN` for `gh pr create` in the private
  repo. Pushes still use the deploy key.

## AD-32: Agent-built portfolio projects, one reviewed PR at a time

Projects are the main readiness signal for AI-leaning internships, and
Patrick has Max-plan compute to spend. A friend's workflow (Claude suggests
the right project for the background and the target roles, agents build it)
is the model, with three constraints: the projects must be strong and
real-world (not per-posting rush jobs, which read as shallow), Patrick must be
able to defend them, and nothing reaches the resume without measured results
and his approval.

- **Pipeline state** lives in the private repo's `projects.yaml` (proposed →
  approved → building → finishing → done; paused / rejected). The scout
  (Fable, weekly) proposes three projects from skill demand, per-role
  reviews (`reports/project-queue.md`) and what the resume already shows;
  Patrick approves from the GitHub app.
- **Builder** (`projects.yml`, every 2 hours): `projects step` reads the
  project repo through `gh` and returns one stage (create, plan, address,
  merge, wait, build, finish, idle). Fable plans and reviews; Opus builds a
  single milestone with subagents and addresses comments. One open agent PR
  per project; a waiting PR costs no compute. Autopilot merging is opt-in per
  project and needs a passing Fable review, green CI and 12 quiet hours.
- **Why GitHub Actions** rather than the laptop: runs with the lid closed,
  6-hour jobs, the same Max OAuth token as the other agents. Cost is the Max
  plan's usage limits, which interactive Claude Code shares.
- **Isolation.** Project sessions never see the private repo (skills summary
  only), run with credential-free git remotes and only the Claude token in
  the environment; the PAT is used by workflow steps alone. A commit-msg hook
  strips AI attribution (standing rule).
- **Resume entry.** The finish stage writes one Jake's-template entry whose
  numbers must come from `RESULTS.md`; it is proposed as a commented-out
  reserve project via a private-repo PR, with any unbacked number flagged.
- The one-shot `project-plan` agent task (a brief Patrick had to build
  himself) is retired in favour of this pipeline.

## AD-33: One memory (private hub/), one inbox (Discord channels)

Patrick wants every agent, and every future working session, to know
everything decided so far. Sessions don't remember; the repo does.

- **Memory = `career-private/hub/`**: `ABOUT.md` (curated: who he is,
  goals, standing preferences), `JOURNAL.md` (append-only, one entry per
  agent run, session or flagged resume check) and `projects/<slug>.md`
  (each project's living summary, rewritten by the builder after every run so
  later projects build on earlier ones). `opportunity-radar hub context|log|
  project-summary`. Builder sessions get the bundle in their prompt; scout,
  study and weekly review read the files and log an entry.
- **No retrieval database.** The hub is tens of KB; reading all of it every
  run is cheaper and more reliable than retrieval. Revisit only past ~1 MB.
- **Private, because personal.** The public repo stays public: Actions
  minutes are unlimited for public repos and the 10-minute scan alone would
  exhaust a private free-tier quota (2,000 min/month) within days. Builder
  sessions do see ABOUT.md (preferences and goals, no resume text) and are
  told never to copy it into project repos.
- **Inbox = Discord.** A bot Patrick creates once makes an "Opportunity
  Radar" category with #resume, #projects, #study and #agent-log and a webhook
  in each (`discord setup`, idempotent); alerts stay in #job. Webhook secrets
  are uploaded by Patrick (`gh secret set -f .env.discord`); tooling never
  writes secrets itself. Unset channels fall back to #job.
- **Learning layer.** Every milestone PR carries "What you need to know"
  (concepts, decisions, code walkthrough, interview questions, an exercise);
  each plan names "Patrick's piece", the core component he writes himself; a
  Sunday study pack (Fable) quizzes him on the week's merged work; the finish
  stage writes a 12-question mock interview into the resume-entry PR as the
  gate before merging.

## AD-34: Project repos read as Patrick's own work; teaching stays private

Patrick wants every commit under his GitHub account with no sign of AI use,
and agents committing often and sensibly. Commit identity alone was already
right (TheAsianFish, no attribution); the visible traces were elsewhere: a
tracked CLAUDE.md, `agent/` branches, PR bodies addressed to "Patrick" with
teaching sections, and `fable-review` markers.

Decision: the project standards require first-person repo and PR text, no
AI-authorship mentions, one commit per logical step (typically 5-15 per
milestone), contributor notes in CONTRIBUTING.md (copied to an untracked
CLAUDE.md for sessions; CLAUDE.md, AGENTS.md, .claude/ and .agent/ are in
.git/info/exclude), `dev/` branches and neutral hidden markers
(`<!-- review: pass -->`, `<!-- ack -->`; legacy ones still recognised). The
review checks authorship too. Teaching notes, his piece, review notes and the
verdict live only in the private repo (`study/<slug>/`, the hub summary) and
`#study`; the weekly study pack reads them from there. The Max OAuth token
and the commit-msg hook are unchanged.

Trade-off: PRs no longer teach inline, so Patrick reads the study note next
to each PR (linked from `#study`). Honest-use note recorded with him: the
learning layer exists so he can own and explain every project; if an
interviewer asks how he built it, he should describe his AI-assisted
workflow truthfully.

## AD-35: Builder wakes on the scan chain; off-season alerts from any tier

**Builder.** GitHub's cron for `projects.yml` (`17 */3 * * *`) is unreliable
(on 2026-10-08 the slot after Patrick merged the Replay plan never fired),
so a merge could sit for hours. The scan chain already runs every ~10
minutes, so its last step (`scripts/wake_builder.sh`) asks the builder for a
dry-run decision and dispatches `projects.yml` when there is work (`build`,
`address`, `merge`, `finish`, `plan`, `create`), posting what it starts to
`#projects`. Guards: never while a builder run is queued or running, and not
within 3 hours of a failed run (the cron retries), so a broken stage can't
loop and burn the Max plan. Work stays incremental: one milestone, one PR,
then it waits for Patrick's merge or comments, which the next scan notices.

**Off-season alerts.** The Winter/Spring/Fall immediate-alert override only
applied to core/strong companies. Patrick can take a gap quarter or work
remotely, and off-season roles are rare, so explicit off-season early-career
SWE roles now alert immediately at any tier when they clear the digest bar,
provided the role is in a target family (general SWE, backend,
infrastructure, ML systems, developer tools, data infrastructure, full stack)
for companies outside core/strong. The registry gained health-tech, AI and
YC-style startups with public ATS boards. Company career sites without a
public API (e.g. Tesla, Google) stay covered only via the Simplify feed:
reading them would mean bypassing bot protection, which the spec forbids.

## AD-36: Builder progress pings

A milestone build runs 1.5-4 hours and the public logs print statistics only,
so Patrick couldn't tell a working session from a stuck one. While each agent
session runs, `scripts/builder_heartbeat.sh` posts to `#projects` every 20
minutes: elapsed time, commits on the branch, the latest commit subject, and
files changed recently, flagging two quiet intervals as possibly stuck (each
stage still has its hard timeout). The webhook is removed from the agent's
own environment (`env -u HEARTBEAT_WEBHOOK`); it only exists in the
background pinger.

Amended 2026-10-17: with several projects building side by side the 20-minute
lines flooded `#projects`, and each run already announces its start and its
result. The pinger still checks every 20 minutes but posts only the stuck
warning, once per quiet streak (no file changes for 40 minutes).

## AD-37: Hiring panel for resume checks; outcomes feed the next review

Patrick asked whether one reviewer (one model, one viewpoint) is enough. Real
screening has distinct stages: ATS keyword matching (not an LLM), a
recruiter's few-second skim, the hiring manager's "can they do our work", and
interviewers probing each bullet. Layered on the existing check (AD-29), not a
rewrite:

- `resume/panel.py`: recruiter, hiring-manager and interviewer personas run
  in parallel (three `claude -p` calls on the Max plan), plus a deterministic
  ATS seat (`ats.analyse`). A failing seat is recorded and skipped.
- `review.review` becomes the panel lead: the same Review JSON plus a ranked
  `changes` list, which now guides the tailored resume's rewrites. review.md
  gains "Top changes", "Hiring panel" and "Be ready to defend"; the Discord
  message shows the panel's votes. `use_panel=False` restores one reviewer.
- Learning without fine-tuning: logging an application auto-records the
  tailored resume made for that job (`ledger.find_tailored`), its meta.json
  now stores the panel's verdicts, `insights outcomes` adds "Project shown"
  and panel-vote breakdowns, and `outcomes.lessons()` puts that evidence (with
  small-sample warnings) into the lead's prompt. The system improves as
  applications and responses are logged; with none logged it says so.

Deferred: a second-opinion model (GPT or Gemini) for top roles, to check the
resume isn't tuned to one model's taste. It needs a capped OpenAI or Gemini
key from Patrick; add it as an extra seat in `run_panel` when one exists.
Rejected: multi-round agent debate; more cost and latency for little gain
over focused seats plus one synthesis.

## AD-38: Narrative and STAR first, ATS guaranteed in code, pinned projects

A critique of AD-37 (shared by Patrick, checked against the code) was right:
the panel judged better, but the writer was still told the resume "must first
pass the ATS keyword screen" and to put the posting's terms "in the first
words" of bullets, the recruiter counted "buried keywords", and nothing kept
his strongest projects on the page. Result: keyword collages. Patrick's
decision (2026-10-09): coherent page first, every bullet a STAR story, and
passing ATS as an underlying guarantee; Repolix and the OS kernel always show.

- **ATS guarantee in code** (`selector.guarantee_keywords`, inside `select`):
  every posting skill evidenced anywhere in the bank (so truly his) is named
  on the skills line, in the fitting row (a "Concepts" row when needed). Real
  gaps are never added; they're reported ("not on your resume: ...").
  Coverage no longer depends on bullet wording, which frees the writer.
- **Writer** (`polish.py`): one consistent story across the page; every
  bullet a complete STAR story (action + hard part + result, a concrete effect
  when no number exists); the posting's exact term only where true and
  natural; never bend a bullet to fit a keyword.
- **Panel**: a fifth seat, the editor (story in one sentence, coherent
  yes/partly/no, STAR gaps per bullet, repetition); the recruiter judges
  clarity and impact, not keywords; the lead owns the page, weighs the
  editor for writing and the hiring manager for the flexible slot, and is
  told keyword coverage is already guaranteed. The editor's "coherent" vote
  is stored and becomes an outcomes breakdown, so logged applications can
  eventually show whether coherent pages get more responses.
- **Pinned projects**: private `resume_rules.yaml` (`pinned_projects`, loose
  name match); `select` keeps them and only the remaining slot competes;
  reviewer swaps can't displace them. Swap suggestions that name a project
  by its short name ("SurgeonSight") now match (they were silently ignored).

Not done: a post-tailor re-review of the final page (one more model call per
resume); reconsider if the editor's pre-tailor notes prove insufficient.

## AD-39: Builder sessions run on the Max token only; builder paused

Context: AD-32 gave the build sessions a capped API key
(`PROJECTS_ANTHROPIC_API_KEY`, exported as `ANTHROPIC_API_KEY`) so evals could
call a real model. Claude Code itself prefers `ANTHROPIC_API_KEY` over
`CLAUDE_CODE_OAUTH_TOKEN`, so every Opus/Fable build and review session
billed the key instead of the Max plan. About $197 of prepaid credits went in
two days (Replay M1-M4), and the next sessions failed on their first turn.

Decision: sessions never see `ANTHROPIC_API_KEY` (removed from the workflow
env and unset in `project_agent.sh`). Live-model evals ship as harness-only
until Patrick approves a separate, metered way to fund them (for example a
differently named variable that only the eval command reads, with a hard
per-run token budget). The builder is paused (`ENABLE_PROJECT_BUILDER=false`,
Replay and Kiln `paused`); resume by setting the variable back to `true` and
`projects approve <slug>`.

Update (same day): Patrick resumed the builder on Max only. `project_agent.sh`
now strips every API-key and cloud-provider variable and refuses to run
without `CLAUDE_CODE_OAUTH_TOKEN`. The M5 build that ran when the credits ran
out lost ~20 minutes of work because the review session failed and the push
steps only run on success; a "Save unfinished work" step now pushes the
branch (no PR) on failure, and the next run checks out that branch and
continues (build prompt told to keep what is sound).


## AD-40: Red CI is re-run once, then fixed; fix attempts counted when they start

Context: Replay M6 (PR #7, 2026-10-14) went red because Docker Hub answered a
500 while the compose job pulled `python:3.12-slim`; the code was fine. The
builder sent the PR to `address` for an automatic fix, but that stage could
never start on a private repo: the clone step stripped the credentials from
`origin` and then ran `git fetch origin <branch>`, which failed with "could not
read Username". The bug dated from AD-32 and surfaced only now because
`address` had never run before (M5's CI was fixed by hand). The fix attempts
were counted from the `<!-- ci-fix -->` replies on the PR, and a session that
crashes never posts one, so the builder retried every 3 hours for ~1.5 days
(about 16 failed runs, no Max usage because they failed before the session).

Decision:
- `address` checks out `origin/<branch>` from the clone, which already holds
  every branch; nothing is fetched after the credentials are removed.
- A failed check whose Actions run is on its first attempt gets a new stage,
  `rerun`: `projects step` runs `gh run rerun <id> --failed` (no agent
  session) and `#projects` says so. Outages and flaky jobs clear without
  spending a fix session on a code change nobody needs. A run that fails again
  (attempt 2) goes to `address` as before. If the token can't re-run (needs
  Actions: write), the step goes straight to a fix instead of stalling.
- `projects.yaml` records each CI-fix session when it starts
  (`ci_fix_started`: one PR number per session), and the builder counts
  the higher of that and the PR replies. After `CI_FIX_ATTEMPTS` (2) sessions,
  including ones that crash, the PR waits for Patrick.

## AD-41: A pool of projects built side by side, with resume bullets as they grow

Context: on 2026-10-15 Patrick asked for speed. He wants a diverse pool of
technically sound projects, and STAR bullets for each, that the tailor can
swap per job posting to get past ATS screens and into interviews. Every
project is filler that can be swapped, Repolix and Replay included. Before
this, the builder worked on one project at a time: a run that found the
project's PR waiting did nothing, even when other projects were approved.
Autopilot also waited 12 quiet hours before merging, and a project reached
the resume only after its last milestone.

Decision:
- **Pool.** `projects step` decides for every approved/in-flight project and
  `pick` takes an autopilot merge or CI re-run first (no session), then the
  first project in `projects.yaml` order that has work. Each project still has
  one open PR at a time, and sessions run one at a time (one concurrency group),
  so Max usage stays sequential rather than parallel.
- **Autopilot quiet period 5 hours**, one Max usage window (was 12). Patrick
  can still stop a merge by commenting.
- **Bullets during the build.** After a milestone's review passes (and at
  finish), a Fable session (`agents/prompts/projects/bullets.md`) writes:
  - the entry with 4-6 STAR bullets, each a different achievement, so the
    selector can choose per posting;
  - a talk track per bullet (situation, action and the alternative rejected,
    how the number was measured, follow-ups, which roles it fits).

  Numbers come only from RESULTS.md, buzzwords are banned, and every named
  skill must be visible in the code. `projects bullets` upserts the entry (by
  its repo link, `upsert_project`) through one private PR per project
  (`projects/<slug>-bullets`); `open_private_pr` updates an open PR on that
  branch instead of failing.
- **No pinned projects** (private `resume_rules.yaml`), and the selector's
  live-entry margin drops from 3.0 to 1.0. A better-fitting reserve now
  replaces a live project; the margin only breaks near-ties.
- **A review with no verdict runs once more.** Replay M6's review ended
  without one, which silently made the PR unmergeable for autopilot. If the
  second run also writes none, `#projects` says so.

Trade-off: more parallel projects means more PRs and study notes for Patrick
to keep up with. The talk tracks and the mock interview at finish are the
guard, because he must be able to defend every bullet he uses.

## AD-42: A usage governor scales the builder from the real Max meter

Context: Patrick allows 2-4 projects at once only if they never use up his
Claude Max allowance, with usage watched carefully and the builder scaling
up and down "like Kubernetes" (2026-10-15).
- Limits: Max has a rolling 5-hour window and a 7-day window; there is no
  monthly limit to track.
- What doesn't work: the statusline's `rate_limits` field is not produced
  in `-p` mode (tested). `total_cost_usd` is only a list-price estimate,
  which the docs say does not map to plan limits.
- What works: Claude Code's stream-json output (`--output-format
  stream-json --verbose`) includes a `rate_limit_event` whose
  `unifiedWindows.five_hour` and `seven_day` give the account's real
  utilization (0-1) and reset times (verified 2026-10-16: 8% and 20%).

Decision (`projects/usage.py`):
- **Read.** The control job runs `scripts/usage_probe.sh`: one one-word Haiku
  call on the Max token, which reads the meter before every decision. Agent
  sessions run in stream-json too, so each session's cost and the meter after
  it are recorded (`usage.py session`, stdlib only).
- **Scale.** `capacity` maps the meter to how many projects may start agent
  sessions (4 down to 0), in priority order, with the reason:
  - The 7-day meter is compared with a straight line from 15% at the start
    of the week to a 92% ceiling at the reset (85% until 2026-12-08). The headroom left for
    Patrick's own use is 15% of the week. Below half the pace line: 4
    projects; then 3, 2 and 1 as the meter nears the line; 0 once it is 20%
    past the line or at the ceiling.
  - The 5-hour window: one project above 50%, none above 80%, so his
    interactive sessions are never starved.
  - None while a limit is hit.
  - Merges and CI re-runs need no session and always go through.
  - Without a reading, one project. The scan chain's dry-run wake-up check
    ignores the governor (it only asks whether there is work); the real run
    decides.
- **Record and report.** Every run adds a row to the private
  `usage/builder.jsonl`: project, stage, list-price cost, and the 7-day
  meter before and after. `projects usage` shows the meter, the capacity,
  spend per project, and the simple math: the average share of the week one
  run costs, and how many more runs fit before the ceiling. Each build's
  Discord note carries the usage line, and the step log prints it.

The constants are in `usage.py` (WEEKLY_CEILING, FIVE_HOUR_STOP/SLOW,
MAX_PROJECTS). Changing them is a code change with a reason, never a YAML
knob.

## AD-43: Private builder data moves between jobs encrypted (2026-10-16)

Context: the project builder passed its run context (the hub with Patrick's
profile and journal, his skills summary) and the sessions' outputs (resume
entry, results, talk tracks, interview prep, study notes, review) from job
to job as job outputs read through `env:`. GitHub prints every step's env
values in the log, and this repo is public, so every builder run since the
hub was added (AD-33, 2026-10-08) published that data. Replay M7's run also
broke on it: the bullets output's heredoc delimiter failed to parse
(`Matching delimiter not found 'INT_EOF'`), so no bullets PR was opened.

Decision:
- Private data crosses jobs only as one encrypted bundle per producer
  (`scripts/seal.sh`: tar + gzip + AES-256-CBC with PBKDF2, base64 on one
  line), keyed by the `PAYLOAD_KEY` Actions secret. Logs and outputs show
  only ciphertext. Artifacts were rejected because a public repo's artifacts
  can be downloaded by any GitHub user.
- Each job decrypts into `$RUNNER_TEMP` and reads files, never env. Plain
  outputs carry non-private values only: the stage, a `resume_entry=yes`
  flag, the PR URL and the per-session usage numbers.
- The logs of earlier builder runs that printed the data are deleted.

## AD-44: Problem-first projects that can extend their own plan (2026-10-16)

Context: the pool had started to read as tech-stack lists. Proposals were
generated from the skills gap report ("Java is 16%, add Kafka Streams"), so
the problem came last and the "why?" interview question had no good answer.
Patrick (2026-10-16) wants projects that show innovation and engineering
curiosity while staying practical for an intern, and wants the agents to keep
improving a project past its plan when the results justify it, with him (or
his working session) able to steer any project at any time.

Decision:
- **Problem first.** Every project has `problem` (one plain sentence: whose
  problem, why it is hard) and `questions` (the curiosity ladder: 3-6
  questions answered by experiment, simple to hard, each ending in a number).
  The scout writes the problem first and the stack last, uses one `fable`
  subagent to source problems from real engineering material and another
  as a hiring panel to attack each candidate. Skill gaps filter proposals;
  they no longer generate them. Plans open with the problem and a
  `## Questions` section; the standards require every technology to be
  justified by the problem.
- **Evolve stage.** When every milestone is merged, a Fable session runs the
  project, reads its measured results, and has subagents propose candidates
  from the measurements and from curiosity while a third argues against each.
  A candidate must deepen the core problem, end in a measured result with a
  stated hypothesis, be practical on a laptop and in CI, and be one PR. Up to
  3 survive into PLAN.md (`## Evolution round N` with the evidence and the
  rejected ideas). An independent Fable review re-runs the evidence and gates
  autopilot. If nothing clears the bar, nothing is committed and the project
  finishes. Bounded: `EVOLVE_ROUNDS` = 2 per project, recorded in
  `evolved_at` when a round starts, and never twice at the same plan size.
- **Steer.** `projects steer SLUG "direction"` appends to the project's
  `steer` list, which every session reads in its context and must follow
  (it wins over PLAN.md; plan and evolve fold it in). This is how Patrick's
  working session acts as the "mastermind" across project repos without
  waiting for an open PR to comment on.

## AD-45: Project bullets get an independent reviewer and build on the last version (2026-10-16)

Context: the hiring panel (AD-37) only reviews resumes tailored for flagged
job postings. Project bullets (AD-41) skipped it: the session that wrote them
was the only one that judged them, beyond two code checks (entry shape,
numbers present in RESULTS.md). Each milestone also rewrote them from
scratch: the build job cannot read the private repo, so the writer never saw
its previous version or Patrick's comments on the bullets PR.

Decision:
- **Independent reviewer.** After the writer, a separate Fable session
  (`bullets-review.md`) checks every bullet as the panel would, plus one
  thing a screener can't do: it reads the code. In order: truth against the
  code (every claim and named technology really used), truth against
  RESULTS.md (re-running cheap measurements), the recruiter's 6-second read,
  the interviewer's two hardest follow-ups, STAR and repetition, ATS terms
  used naturally. It rewrites or cuts in place, deletes the entry if fewer
  than two bullets survive, and writes a critique whose first line is
  `Verdict: strong|usable|weak`. The PR leads with that verdict, and the
  critique is saved as `prep/<slug>-bullets-review.md`.
- **Iteration.** The control job, which has the private repo, adds
  `bullets_history` to the sealed context (AD-43): the project's current
  entry and talk tracks (from its open bullets PR, else `resume.tex`) and
  Patrick's comments on that PR. Only the two bullets prompts include it.
  The writer starts from that version and opens BULLETS.md with the changes
  and how each comment was handled; the reviewer restores wording that
  regressed.
- Cost: one extra Fable session (at most 30 minutes) per passing milestone,
  within the usage governor (AD-42).
- The hiring-manager persona no longer says projects are pinned when none
  are (AD-41).

## AD-46: A fit-score line decides which roles get a tailored resume (2026-10-16)

Context: Patrick wants more roles critiqued and tailored, without a flood.
The per-role check (AD-28, AD-37) had become almost silent: from 2026-10-09
to 2026-10-16 the check step ran in 17 of ~965 scans and flagged one role
(about 1 in 50 checked). Replaying `assess` over 1,038 internship postings at
core/strong companies against the real bank showed why. Three of its five
"fixable" signals are structurally zero since the skills line names every
skill he has (AD-38): hidden skills, unused-material lift and a better
reserve project never fired. So a role was flagged only when coverage and
project alignment were both weak at once, or on a headline gap.

Decision: a fit score, 0.6 x skill coverage + 0.4 x project alignment (the
two signals that still vary), with a line at 0.45 (`assess.FIT_FLOOR`): below
it the standing resume shows under about half of what the role asks for, and
the role gets the panel review and a tailored resume (`tune`). All earlier
triggers stay. In the replay this flags about 22% of internship postings
(11% before); 0.50 would flag 27% overall and half of the postings that name
enough skills, which is too many. Only postings naming at least 4 skills can
cross the line (unchanged MIN_SKILLS), and checks stay capped at 3 per scan.
The scan log line now carries `fit=` so the live rate can be measured.

## AD-47: One resume voice for every bullet writer, and a voice pass on project bullets (2026-10-16)

Context: Patrick found Replay's bullets "pretty bad": jargon, stacks of
technology names, "Built" six times, bare ratios like "7/32", and nothing of
his narrative style. No agent had ever been told how he writes: project
sessions never see his resume (privacy), and the tailor's prompt only said
"lead with strong ownership verbs". He also rejected weak lead verbs (Made,
Kept, Cut) and wants bullets technical, with nuance.

Decision:
- **The voice guide** `agents/prompts/resume-style.md` (public; patterns
  only, no resume content), distilled from his own experience bullets and
  his feedback: three bullet shapes (result first, ownership first,
  diagnosis), every bullet with the engineering action, the hard part or
  trade-off in one clause, and a concrete result; strong varied lead verbs
  with a named list of weak ones; at most two technologies; every number with
  its meaning; no jargon chains.
- **Everywhere bullets are written:** the project bullets writer and the
  independent reviewer get the guide; the tailor (`polish.build_prompt`)
  gets the guide plus his own live experience bullets as examples
  (`resume/style.py`, private side only).
- **A voice pass on project bullets** (`polish.revoice_project`) in the
  record job, after the code-reading review: the tailor's rewriter with the
  guide and his own bullets as examples, behind the tailor's guard (no new
  number, skill or name) plus code-checked voice rules (no weak or repeated
  lead verb). All or nothing; the PR shows the reviewed version it replaced.
  `projects revoice <slug>` runs it on a PR that is already open.
- Tests never call the real Claude CLI (an autouse fixture).

## AD-48: Discretionary agent work waits for spare usage; nothing paid (2026-10-16)

Context: evolve rounds (AD-44), the bullets reviewer (AD-45) and the voice
pass (AD-47) all add Claude sessions, and Patrick wants them never to eat
into his Max allowance or cost money: free and open-source tools are fine,
anything paid needs his permission.

Decision:
- **Evolve is discretionary.** The governor's `Capacity.spare` is true only
  with a meter reading, the 7-day meter under 80% of the weekly pace line
  (`SPARE_RATIO`) and the 5-hour window under half used. Without it, an
  evolve round waits (and is not used up) so every project's required work
  goes first. The bullets reviewer (≤30 min Fable) and the voice pass (one
  single-turn Opus call) stay with their milestone, inside the normal
  governor.
- **Nothing paid.** Every project session's standards, the scout and the
  evolve bar allow only free, open-source software, models and data (Ollama
  and small open models, open datasets, Docker, kind). Anything paid stops
  at the harness under "To measure" with its cost.
- **CI minutes.** Project repos are private, so their Actions minutes come
  from GitHub Free's monthly allowance (2,000 minutes; at the default $0
  spending limit, overage pauses CI instead of billing). Replay used about
  146 billed minutes in October to date. Per-PR workflows run only the fast
  offline gate with job timeouts; heavy runs go in `workflow_dispatch`
  workflows or local `make` targets.

Amended 2026-10-20: an evolve round waits for spare usage only while another
project has required work (a build, a fix, a plan). When nothing else has
work, the round is the only use of the slot, so it runs under the normal
governor (pace and 5-hour limits still apply). Patrick paused Anvil,
Tributary and Switchboard to finish Replay before applying again, and with
the meter near pace, spare usage would not have come before the weekly reset.

## AD-42 amendment: slots go to projects with work; runs announce themselves (2026-10-17)

The governor's slots go to the first projects, in
priority order, *that have work*; a project waiting on its PR or on spare
usage never holds one (a waiting Replay had held the only slot and blocked
Anvil and Tributary). A run started for one slug is governed the same way,
with the slug only a preference among projects allowed to run. The wake-up
no longer posts to Discord (the builder run announces its stage after the
governor decided, `scripts/announce_stage.sh`) and waits 30 minutes after a
run that only decided, unless that run merged a PR.

## AD-49: Fable only for rare thinking stages; per-project evolve rounds (2026-10-20)

Context: by Tuesday of the week Patrick's Max meter read 47% with Fable at
68% of its own cap (Fable may use up to half the weekly limit), on pace to
run out Friday. The builder's session logs since 2026-10-14 showed the
per-milestone Fable sessions costing more than the Opus builds they
followed: review about $23 per milestone at list price (one at $30), plus
bullets (~$6.5) and the bullets reviewer (~$4.7), against $18-32 for the
Opus build. The study pack also ran on Fable, and the build prompts told
Opus sessions to spawn `fable` subagents for hard problems.

Decision:
- **Opus** runs build, address, review, bullets, bullets-review and the
  study pack (Sonnet fallback). Subagents use `opus` for hard reasoning and
  adversarial checks; `fable` only where the stage prompt names it.
- **Fable** stays on scout, plan, evolve and finish: rare sessions where
  the decision shapes everything after them. It still falls back to Opus if
  its cap is reached.
- **Per-project evolve rounds.** `evolve_rounds` in projects.yaml overrides
  `EVOLVE_ROUNDS` (2) for a project Patrick wants to keep growing. Replay is
  set to 5 for v2, steered to grow like a product scaling up, every round
  still bounded to 1-3 measured milestones and governed by the usage meter.

## AD-50: One living interview guide per project; shorter milestone notes (2026-10-22)

Context: two weeks of builds had produced 34 study files, about 80,000
words. Each milestone note was accurate but written for a reviewer: dense
fragments, terms used before they were explained, `file:line` pointers that
went stale, and the full review report (test counts, authorship checks)
pasted in as about 40% of every note. Nothing gave Patrick the whole project
in one place, nothing tied the material to his resume bullets, and the weekly
pack nagged four unstarted "his piece" tasks.

Decision:
- **`study/<slug>/GUIDE.md`**, rewritten (not appended) every Sunday by an
  Opus session in a read-only checkout of each project that merged work that
  week (`agents/prompts/projects/guide.md`). It is layered so he can stop at
  any depth: the 30-second version, the problem, the architecture with one
  end-to-end trace, every part of the stack in depth, 3-5 deep dives with
  worked examples, the numbers and how they were measured, each resume bullet
  with its likely follow-ups, a spoken-answer drill and a glossary. Prose
  that explains, not fragments; code by file and function.
- **Milestone notes** (`.agent/learn.md`) become the guide's raw material:
  600-1,200 words of prose on what only that session knows. The reviewer adds
  a short "What the review caught" section of lessons instead of its report.
- **The weekly pack** points into the guides, puts resume projects first, adds
  two questions to answer aloud, and names only one "his piece".

Trade-offs: the guide costs one Opus session per moving project per week (at
most two while only Replay and Anvil build), instead of per milestone, so it
can lag a milestone by a few days; the milestone note covers that gap. A
rewrite rather than an append keeps it coherent and bounded in length.

## AD-40 amendment: a review's "changes" verdict is addressed automatically (2026-11-09)

Context: the per-milestone review writes `pass` or `changes`. Only `pass` left
a marker on the PR, so a `changes` verdict looked to the builder like a PR
awaiting Patrick, and nothing told him it needed him. Tributary's M3 (a
definition of done that named a paid Claude recording) waited three weeks and
Switchboard's M4 (a build session that stopped after one item) two.

Decision: the workflow marks the verdict on the PR (`<!-- review: changes -->`).
On autopilot projects the builder treats it like red CI: an `address` stage
whose feedback is "finish the open items in the PR description, or say
plainly why one cannot be done here", at most `REVIEW_FIX_ATTEMPTS` (2)
sessions per PR, counted when they start (`review_fix_started` in
`projects.yaml`), each followed by a new review. After that the PR waits for
Patrick with the reason "needs you". The Discord note says which path a PR is on.

Trade-offs: up to two extra Opus sessions per stuck milestone, under the
usage governor like any other stage. Non-autopilot projects are unchanged:
Patrick reviews those himself.

## AD-51: The scan chain confirms its successor; TinyTeX heals itself (2026-11-09)

Context: Patrick saw #job alerts thin out in late October and early November.
The scan logs (every run since 2026-10-01) showed three operational faults,
none in matching or scoring:

- **The chain broke on single API errors.** "Chain the next scan" called
  `gh workflow run` once. HTTP 502 (2026-11-04) and HTTP 500 (2026-11-05)
  responses, plus two runs that GitHub failed before any job started
  (2026-10-14, 2026-11-09), stopped scanning until GitHub's cron happened to
  fire: about 17 hours with no scans between 2026-10-14 and 2026-11-06,
  mostly US daytime (7.3 h on Nov 4, 2.9 h on Nov 5), and again from
  2026-11-09 18:07 UTC.
- **Every resume check since 2026-10-13 failed.** The cached TinyTeX had an
  outdated `tlmgr`, so `tlmgr install` stopped with "tlmgr itself needs to
  be updated". The cache key only hashed the install script, so the stale
  copy came back every run. A pending check stays pending for 6 hours, so
  each alert turned the next ~36 runs red: 40-90% of runs failed on
  weekdays, which hid the real chain failures.
- **One DB cache lookup came back empty (2026-10-23 07:18 UTC).** The run
  auto-baselined from an empty database (safe by design), then pruning
  deleted the older snapshots.

Decision:
- Chaining moves to its own `chain` job (`scripts/chain_scan.sh`) after the
  scan job. Concurrency is now set on the scan job, not the whole workflow, so
  the next run's scan can start while the chain job is still watching. The
  script paces runs as before (CHAIN_MIN_INTERVAL_SECONDS), retries the
  dispatch on errors (10/30/60/120/240 s), then watches the new run. If that
  run ends before any job starts, it dispatches again, up to 3 times. A
  superseded (cancelled) scan job never chains, so cron restarts cannot fork
  the chain.
- `install_tinytex.sh` updates `tlmgr` in place when an install fails, and
  reinstalls TinyTeX from scratch if that is not enough. The TinyTeX cache key
  gains the month (scan and agents workflows), so the cached copy is never
  more than a month old.
- The DB-cache prune is skipped when the restore found nothing, which keeps
  older snapshots for a manual restore.

Trade-offs: one extra short job per scan run (free on a public repo). A run
that GitHub fails at startup can still only be revived by its predecessor's
chain job or by cron; with the watch window (~6 min per dispatch) that covers
the failures seen so far.

## AD-52: An overseer grades projects against the outside world; plans get a review gate; prompts go on stdin (2026-11-17)

Context: Patrick approved two flagship projects (Augur, a forecasting agent
fleet entered in Metaculus's prize tournament; Hindsight, a look-ahead-free
re-test of published LLM trading agents) and asked for projects that are
"always better than the last", worried that agents grading their own work
are "limited by in-circle information". The evidence agreed: every project
so far compared itself with its own baselines and earlier numbers, and the
2026-11-15 portfolio review found Switchboard and Tributary reporting several
negative or inconclusive headlines that no outside reference had prompted.
Two operational faults surfaced in the same review:

- **Every bullets session since 2026-11-10 exited 126.** Prompts were passed
  to `claude -p` as one argument; the shared hub context reached ~100 KB, so
  the bullets prompt passed Linux's 128 KiB `MAX_ARG_STRLEN` and exec failed
  before Claude started. Finish runs therefore never wrote a resume entry,
  projects stayed `finishing`, and finish re-ran (Tributary got a second
  "Release readiness" PR, #18). Build prompts (~112 KB) were next.
- **Plan PRs had no review, so autopilot never merged them.** Lease's and
  Tern's plans waited a week for Patrick while the builder idled.

Decision:
- Prompts go to `claude -p` on stdin (`project_agent.sh`, the scout, the
  weekly agent); verified with a 155 KB prompt.
- **Frontier.** A project carries `frontier` in projects.yaml: the strongest
  outside results on its problem, each with number, protocol, source and
  date. The standards make it the reference point for every headline result
  ("beat the frontier, not yourself"): like-for-like comparisons, no "beats
  X" without a same-protocol number. Plan (a Frontier table in Evaluation, at
  least one question aimed at an outside result), plan review, milestone
  review, evolve and bullets read it; the scout must name a frontier and say
  on which axis a proposal is more ambitious than the strongest project in
  the pool.
- **Overseer (opt-in, `oversee: true`).** A new builder stage, `oversee`:
  after M2, then every 3 merged milestones, and before each evolve round
  (`OVERSEE_FIRST`, `OVERSEE_EVERY`; `overseen_at` records each, so none
  repeats). An independent Fable session researches the frontier from
  primary sources only (the hub, PLAN.md and RESULTS.md are what is checked,
  not evidence), re-checks the project's headline number, and writes a
  verdict (ahead / at / behind / unclear), the re-verified frontier and at
  most 3 directions, each with its reason. It commits nothing and opens no
  PR (scratch branch `dev/oversee`). `projects oversee` replaces the frontier,
  appends the directions to `steer` as "Overseer <date>: ... (why: ...)",
  keeps the newest 6 overseer directions (Patrick's own never drop), saves
  the report to `career-private/reports/frontier/`, and posts the verdict to
  #projects. Steer already binds every session (AD-44), so the next
  milestones and evolve rounds follow it.
- **Plan review gate.** The plan stage is followed by an Opus review
  (`plan-review.md`) with the same pass/changes markers as milestones, so
  autopilot projects merge reviewed plans after 5 quiet hours, and "changes"
  verdicts get the bounded automatic fixes.
- **Project credentials.** `secrets` in projects.yaml names builder secrets a
  project's sessions may see (now METACULUS_TOKEN, ASKNEWS_CLIENT_ID,
  ASKNEWS_CLIENT_SECRET, OPENROUTER_API_KEY, for Augur; Metaculus's
  sponsored credits now arrive as an OpenRouter key, the old proxy host is
  gone). The workflow unsets every listed
  secret a project does not name; Anthropic keys are never passable
  (project_agent.sh strips them, AD-39).

Trade-offs: an oversight costs one Fable session (Fable has its own weekly
cap) every ~3 milestones per opted-in project. The overseer's directions are
automatic changes, so each carries its evidence and lands in projects.yaml,
the journal and #projects, never silently. Exposing a Metaculus token to an
agent session is a small, opted-in risk (a bot account with sponsored
credits, no payment method); sessions still never print or commit secrets.

## AD-53: A project with an outside deadline is not held for spare usage (2026-11-24)

Context: Augur finished its ten planned milestones on 2026-11-23, and its
next work (a shadow round on the 2026-11-30 MiniBench round, pre-registered
before the round opens) arrives as an evolve round. AD-48 holds evolve
rounds while any other project has required work, and Tern, Tape, Lease and
Tributary all did, with the governor allowing one project. The round would
have run after the tournament window it exists for.

Decision: `deadline: YYYY-MM-DD` in projects.yaml (optional). Until that
date passes, `hold_evolve` leaves the project's evolve rounds alone; they go
in normal priority order like required work. A malformed date counts as no
deadline. Augur carries `deadline: 2026-11-30`.

Trade-offs: other projects' required work can wait behind a deadline
project's evolve round. Deadlines are set by Patrick (or on his decision)
for outside dates only, and expire on their own.

## AD-54: Source repair runs in the cloud and proposes a pull request (2026-12-03)

Context: cloud scans read `config/companies.example.yaml` and keep source
health in the cloud database, but `companies repair` only ran from the local
daemon, against the local database (not kept in sync) and the gitignored
`config/companies.yaml`. A board that moved (Old Mission, Browserbase and
Shield AI did in November) kept failing in the cloud until someone noticed
and fixed it by hand. The repair also re-dumped the whole registry, so even a
correct fix reformatted thousands of lines, and with no local copy it
reported a repair it never wrote.

Decision: `.github/workflows/repair.yml` runs daily. It restores the newest
cloud database snapshot read-only, runs `companies repair --registry
config/companies.example.yaml --report ...`, and when an entry changed runs
the full test suite and opens (or refreshes) one standing PR from
`auto/source-repair`, pushed with `AGENT_GH_TOKEN` so CI runs on it. Repairs
patch only the repaired entry's `adapter`, `adapter_config` and `notes`
lines and verify that every other entry parses back unchanged; a write that
fails is reported as needing attention, not as repaired. The report
separates repaired sources, sources that need a person (with failure count,
last success and last error) and boards that are genuinely empty, and goes
to the job summary, the PR body and, on Mondays or after a repair,
`#agent-log`.

Trade-offs: nothing merges by itself; a repair waits for Patrick's merge,
the same as other registry changes. Unrepairable sources are listed but never
disabled automatically (disabling needs a dated reason). The report holds
only public registry data and error classes, so it is safe in this public
repo's logs.

## AD-55: Project resume PRs follow main; the number check reads the whole RESULTS.md (2026-12-03)

Context: each project's resume PR (`projects/<slug>-bullets` in the private
repo) is cut from main when the builder writes it. The 2026-12-02 resume
refresh (#27) rewrote every reserve entry, so the Tern and Tape PRs opened
after it would conflict once it merged (a plain merge of each was simulated
and conflicted), and a PR that happened to merge cleanly would have left two
copies of an entry. Separately, the build job seals its outputs under Linux's
128 KiB limit for one env value and cut RESULTS.md to 60 KB, so Tern's
(280 KB) and Tape's (220 KB) number checks flagged 4 and 7 numbers that the
full files contain, and the PR snapshots were partial.

Decision: `projects rebase-resume-prs` (in the scan chain, so within ~10
minutes of a merge) rebuilds an open project resume PR on the current main
when main has changed a file the PR also writes: the PR's entry is upserted
into main's resume.tex (replaced in place, never duplicated) and its snapshot
files are copied, with the same title and body. It is mechanical: no model
calls, and a branch whose resume.tex has edits outside its entry, or that
deletes a file, is reported and left alone. The build job now also seals a
pointer (repo, pushed commit, path) when RESULTS.md is longer than the
excerpt, and the record job fetches the whole file with `AGENT_GH_TOKEN`
before the number check; a failed fetch keeps the excerpt and warns.

Trade-offs: a rebuilt PR is force-pushed, the same as every builder update
to these branches. The check that skips hand-edited branches is exact
(upserting the branch's entry into its own base must reproduce the branch),
so it errs toward leaving a PR for Patrick.

## AD-56: A bullet with an unfilled blank is a question, never a printed line (2026-12-03)

Context: the Anduril proposal PR was merged on 2026-11-17 with two of its
three bullets still holding blanks (`<baseline>`, `<X>`). `verified.yaml`
rows are trusted facts, so the tailor printed those placeholders on 7
tailored resumes and all 5 role-family variants (no application was logged
with one).

Decision: `apply_verified` skips any row with a blank (`verified.UNFILLED`,
the same pattern the proposal dedup uses), rewrites holding a blank are
dropped, and `tailor.strip_unfilled` removes any live `\resumeItem` with a
blank from every rendered resume, whatever produced it. The affected
outputs were cleaned and recompiled. The unanswered questions live in the
private repo's `prep/open-questions.md`.

Trade-offs: a merged-but-unfilled row stays in `verified.yaml` (it still
stops the same question being asked again) but has no effect until filled.

## AD-57: Every project gets a live showcase; finished projects can be reopened (2026-12-23)

Context: Patrick found the finished projects flat. Each is a repo with a
RESULTS.md table, which a recruiter skimming for 30 seconds never opens, and
Augur stalled on maintainer steps (a resolution file, a registration) that
were buried in its living summary. Done projects had no way back into the
builder except a hand edit of projects.yaml (Augur, 2026-12-08), and the
evolve guard (never twice at one plan size) could block that round anyway.

Decision: the standards require a public, interactive showcase on the
repo's own GitHub Pages: the real code in the browser where it can run
there, otherwise an explorer of committed real results, labelled as such,
with a Playwright smoke test. It is the only deploy agents make, needs no
sign-up and no secret beyond `GITHUB_TOKEN`, and skips while a repo is
private. Plans include it, and evolve rounds must plan it when it is
missing (the review gate checks). `projects reopen` gives a built project
one more evolve round with a direction (`reopened` lets that round run at a
plan size already seen, cleared when it starts) and an optional deadline
(AD-53). Living summaries end with "Your moves", and `projects todo` lists
them; agents do public-data chores themselves instead of listing them.

Trade-offs: showcase milestones spend builder sessions on presentation, not
depth, in the last weeks of the Max plan. A static site cannot host a live
server, so service projects (Switchboard, Lease, Tributary) show replays of
recorded runs or WASM builds of their core, not the deployed service.
