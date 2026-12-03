# CLAUDE.md — project instructions for Claude Code sessions

This file is loaded automatically by Claude Code in this repo. Follow it.

## What this project is

**Opportunity Radar**: a local-first monitor that polls employer ATS APIs
(Greenhouse/Lever/Ashby/JSON-LD) for SWE internships and new-grad roles,
scores them against Patrick's profile (UCSD CS, graduating **December 2027**),
and sends Discord alerts with direct apply links. The authoritative product
spec is `docs/opportunity-radar-master-spec.md`; deviations are recorded in
`docs/architecture-decisions.md`; progress vs. acceptance criteria in
`docs/implementation-status.md`. Read those before making significant changes.

## Shared memory (do this every session)

Start by reading the hub: `uv run opportunity-radar hub context` (Patrick's
profile and standing preferences, every portfolio project, the recent
journal; private, never copy it into public files). End every working
session with `uv run opportunity-radar hub log "session" "<what changed, what's
next>" --push`. Propose edits to `resume/private/hub/ABOUT.md` when a
preference changes (AD-33). Discord channels and bot: `docs/discord-hub.md`.

## Mission (read docs/roadmap.md)

This repo is growing from a job tracker into Patrick's **internship copilot**:
find roles first, apply with the strongest *truthful* resume, close real skill
gaps. `docs/roadmap.md` holds the phases, candidate facts and the ground rules
every agent must follow (truthful only, no auto-apply, changes via PR).
Focus: internships (2027 seasons first) plus full-time roles aligned with his
graduation (Aug-Dec 2027, start Fall 2027+); BS candidate, so PhD/MS/MBA-only
roles are excluded. Skill demand: `uv run opportunity-radar insights skills`
(-> `reports/skill-demand.md`).

## Patrick's standing rules

- **Git**: commit often — one commit per logical phase, like a real team.
  ALL commits authored solely as **TheAsianFish <jmchung2006@gmail.com>**.
  Never add "Claude", "AI", "Co-Authored-By", or any agent attribution to
  commit messages. Push to `origin main` when a work session concludes.
- **Hands-off operation**: Patrick does not want to hand-tune parameters.
  Prefer feedback-driven, bounded, audited automation (see `tuning.py`) over
  asking him to edit YAML. Never make tuning a black box: every automatic
  change must carry a reason and land in `tuning_history` in scoring.yaml.
- **Completeness**: finish features fully — code + tests + docs. No stub
  implementations, no "TODO later" unless it genuinely requires credentials
  or external decisions.

## Hard product rules (from the spec — never violate)

- No LinkedIn scraping, no CAPTCHA/login/anti-bot bypassing, no proxy
  rotation, no auto-submitting applications.
- Respect robots.txt and rate limits; official/public ATS APIs preferred;
  Playwright only as last resort.
- Never invent eligibility, dates, compensation, or job status; low-confidence
  season inferences stay labeled as inferred.
- Baseline safety: a first run must never flood alerts.
- Secrets live in `.env` (gitignored). Local config copies
  (`config/*.yaml` except `*.example.yaml` and `title_rules.yaml`) and
  `data/*.db` are gitignored — keep it that way.
- Dashboard binds to 127.0.0.1 only.

## How to work in this repo

- Toolchain: `uv` + Python 3.12. Install: `uv sync`.
- Quality gates (must be green before any commit):
  `uv run ruff format --check src tests && uv run ruff check src tests &&
  uv run mypy src && uv run pytest -q`  (or just `make check`).
- Tests are fully offline (respx-mocked HTTP + fixtures in `tests/fixtures/`).
  New adapters need a sanitized fixture + tests; new parsing logic needs unit
  tests. Live network calls only for explicit verification, politely.
- Schema changes: edit `db/tables.py`, then
  `uv run alembic revision --autogenerate -m "..."` and verify with
  `uv run alembic check`. Never edit applied migrations.
- Adapters return `RawJob` and raise `AdapterError` on failure (never an
  empty list to mask one); all enrichment happens in `pipeline/normalizer.py`.

## Operational state (update when it changes)

- Discord: alerts on `#job` (`DISCORD_WEBHOOK_URL`); bot-created hub channels
  `#resume`, `#projects`, `#study`, `#agent-log` with webhooks in `.env` and
  Actions secrets (`DISCORD_WEBHOOK_<NAME>`), all verified live 2026-10-08
  (`docs/discord-hub.md`). `notifier_for(channel)` routes; missing -> `#job`.
- GitHub remote: https://github.com/TheAsianFish/job-finder (push to main).
- Cloud scanning: `.github/workflows/scan.yml`, gated on the repo variable
  `ENABLE_CLOUD_SCAN=true` + `DISCORD_WEBHOOK_URL` Actions secret. Runs
  self-chain every ~10 min (`CHAIN_SCANS=true` repo variable, AD-24; GitHub's
  cron alone fired ~4x/day) with `scan --mode auto` (hot set: core tier +
  Simplify feeds; full registry hourly). The cloud DB is the live one; the local
  `data/*.db` is not kept in sync with it.
- Agents: `.github/workflows/agents.yml` runs Claude Code headless on
  Patrick's Max plan (`CLAUDE_CODE_OAUTH_TOKEN` secret, `ENABLE_AGENTS=true`
  variable), weekly review Mondays + manual custom prompts, output as a PR.
  Prompts in `agents/prompts/`. Actions may open (not merge) PRs.
- Project builder: `.github/workflows/projects.yml` (AD-32,
  `docs/project-builder.md`; `ENABLE_PROJECT_BUILDER=true`): Fable scouts and
  plans, Opus builds one milestone PR at a time in the project's own repo
  (`TheAsianFish/<slug>`, private by default) and reviews it (AD-49); pipeline state in
  the private repo's `projects.yaml` (`opportunity-radar projects ...`). Only
  autopilot projects (opt-in per project) may merge their own PRs (review
  pass + green CI + 5 quiet hours). Every approved project is built side by
  side (AD-41: the builder picks whichever has work), and each passing
  milestone proposes resume bullets plus talk tracks as one private PR per
  project. Red CI is re-run once, then fixed (AD-40). A usage governor reads
  the real Max meters (5-hour / 7-day, via a stream-json Haiku probe) and
  scales how many projects may run, 4 down to 0 (AD-42; `projects usage`). Projects are problem-first (`problem` +
  `questions` in projects.yaml), finished plans get up to 2 evolve rounds
  that add reviewed, measured milestones, and `projects steer <slug> "..."`
  redirects any project (AD-44). Evolve rounds run only with spare usage (or when no other project has work), and agents use
  nothing paid, only free and open-source tools (AD-48). The scan chain wakes the
  builder within ~10 min when it has work (`scripts/wake_builder.sh`, AD-35); builds post
  start and end to `#projects`, plus a warning if a session goes quiet for 40 min (AD-36). Project repos must read as
  Patrick's own work: commits as TheAsianFish, frequent focused commits,
  `dev/` branches, first-person PRs, CONTRIBUTING.md (never a tracked
  CLAUDE.md), no AI mentions; teaching notes go to the private repo's
  `study/<slug>/` (a weekly-rewritten `GUIDE.md` per project, AD-50) and `#study` (AD-34). Sessions run on the Max token only:
  never pass them `ANTHROPIC_API_KEY`, because Claude Code then bills the whole
  session to that key (AD-39; `project_agent.sh` enforces Max-only). There
  are no API credits, so live evals stay harness-only ("To measure" in
  RESULTS.md). Failed sessions save their commits on the `dev/` branch and
  the next run continues. Prompts go to `claude -p` on stdin (over 128 KiB
  as an argument they failed with exit 126, AD-52). Projects are graded
  against the outside world: `frontier` in projects.yaml, and an opt-in
  overseer stage (`oversee: true`) that re-researches the state of the art
  every 3 milestones and before evolve rounds and steers with reasons;
  plans get a review gate so autopilot merges them; `secrets` passes named
  credentials to one project's sessions (AD-52); a project's `deadline`
  keeps its evolve rounds from waiting for spare usage (AD-53). Status 2026-12-03: Replay,
  Anvil done; Switchboard, Tributary, Lease finishing (release PRs and
  tags are Patrick's); Tern, Tape on their last planned milestones (no
  more evolve rounds); Augur (public, Metaculus bot on free OpenRouter
  models, shadow mode; a pre-registered rule decides live MiniBench
  submission from 2026-12-14; evolve round 5 ports nostreambot's free
  stack after that round); Hindsight paused. Proposed, awaiting
  Patrick: Kiln (GPU kernels ranked on GPU MODE) and Whetstone (RL
  environments with GRPO). Project resume entries are exactly 2 bullets
  in Patrick's format (`agents/prompts/projects/bullets.md`); one resume
  PR per project. The open to-do list is the latest "handoff" entry in
  the hub journal.
- Private career repo `TheAsianFish/career-private` is cloned at
  `resume/private/` (git-ignored; `CAREER_DEPLOY_KEY` deploy key for CI).
  Resume engine: `src/opportunity_radar/resume/` (AD-28, AD-29: assessment-gated
  checks, STAR story rewrites behind the guard, Simplify CSV import; AD-31:
  experience fixed, projects reshuffled, bullets needing Patrick's word become
  approval PRs in the private repo -> `verified.yaml`; AD-37: flagged roles get
  a hiring panel (`resume/panel.py`: recruiter, hiring manager, interviewer,
  editor + deterministic ATS seat) whose lead writes ranked changes; AD-38:
  the page is narrative- and STAR-first, ATS coverage is guaranteed in code
  (skills line names every posting skill he has), and since 2026-10-15
  no project is pinned (`resume_rules.yaml`): every project competes per posting
  (AD-41); `apply <url>`
  links the tailored resume used, and `insights.outcomes.lessons()` feeds
  logged outcomes into the next review; no applications are logged yet;
  AD-46: a role gets the panel + tailored resume when its fit score,
  0.6 x coverage + 0.4 x project alignment, is under 0.45). `AGENT_GH_TOKEN` secret
  (fine-grained PAT, all repos) opens those PRs and the project builders' repos.
  Never copy resume or application content into the public repo, PRs, or CI logs.
  Workflow env values are printed in this public repo's logs: private data
  crosses jobs only sealed with `PAYLOAD_KEY` (`scripts/seal.sh`, AD-43).
- pdfLaTeX via TinyTeX (`scripts/install_tinytex.sh`); resume tests that
  compile are skipped when it is absent.
- Registry: 282 companies in `config/companies.example.yaml` (core/strong
  polled every ~10 min, broad/exploratory hourly), incl. health-tech, AI and
  YC-style startups added 2026-10-08 (AD-35). Explicit Winter/Spring/Fall SWE
  roles alert immediately at any tier for target role families (Patrick can
  take a gap quarter or work remotely).
- Simplify lists are ingested as a secondary source (`simplify` adapter,
  AD-21); employers we scan directly are skipped to avoid double alerts.
  Company career sites without a public API (Tesla, Google...) reach us only
  this way, with no description, so their resume line says so.
  Patrick explicitly approved using the Simplify lists (2026-10-07).
- Local daemon: `scripts/install_launchd.sh`; weekly self-maintenance
  (`tune` + `companies repair`) runs when `scheduler.auto_tune: true`.
- Cloud source repair: `.github/workflows/repair.yml` (daily, AD-54) runs
  `companies repair` on the cloud DB snapshot and opens/refreshes one PR
  from `auto/source-repair` patching `companies.example.yaml`; unrepairable
  sources are listed (PR body, job summary, `#agent-log` Mondays), never
  disabled automatically. The scan chain also replays open project resume
  PRs onto the private main when main changed their files
  (`projects rebase-resume-prs`, AD-55).
- Cloud scans read the committed `config/*.example.yaml` files (local
  copies are gitignored), so registry/scoring changes must land in the
  example files to reach the hourly GitHub Actions scan.
- Adapters beyond Greenhouse/Lever/Ashby: `workday`, `smartrecruiters`,
  `eightfold`, `amazon_jobs`, `github_careers`, `atlassian_careers` (AD-16).
  They pre-filter to early-career titles and cap detail fetches.
- Known-disabled seeds (no public JSON, never scrape around it): Google,
  Meta, Apple, Microsoft, IBM, Uber, Citadel, Two Sigma, SIG, Hugging Face,
  Procore, Replicate, HashiCorp, W&B, Groq, Postman, DigitalOcean, dbt Labs,
  Canva, Grammarly, Tempus, Rippling.

## Priorities when extending

Spec ordering: **reliability > accuracy > maintainability > breadth > speed >
visual polish.** Next highest-value items are tracked at the bottom of
`docs/implementation-status.md`.
