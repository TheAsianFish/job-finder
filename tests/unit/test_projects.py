"""Portfolio pipeline and project-builder decisions (AD-32)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from opportunity_radar.projects.builder import (
    AGENT_MARK,
    AUTOPILOT_QUIET,
    CI_FIX_ATTEMPTS,
    CI_FIX_MARK,
    REVIEW_CHANGES,
    REVIEW_FIX_ATTEMPTS,
    REVIEW_PASS,
    GhError,
    PullRequest,
    RepoState,
    Stage,
    comment_block,
    decide,
    hold_evolve,
    insert_reserve_project,
    parse_milestones,
    pick,
    read_state,
    unbacked_numbers,
    upsert_project,
    validate_entry,
)
from opportunity_radar.projects.portfolio import (
    Project,
    active_projects,
    add_proposals,
    load_projects,
    save_projects,
    set_status,
)
from opportunity_radar.resume.bank import build_bank
from tests.conftest import load_fixture

NOW = datetime(2026, 10, 9, 12, tzinfo=UTC)
PLAN = """# Plan

## Goal
Something real.

## Milestones
- [x] M1: Scaffold, CI, thin vertical slice — done when tests pass
- [ ] M2: Retrieval with evals — done when recall@10 is measured
- [ ] M3: Release readiness

## Risks
- [ ] not a milestone
"""
ENTRY = r"""\resumeProjectHeading
  {\textbf{Evalkit --- LLM Agent Evaluation Harness} $|$ \emph{Python, FastAPI} $|$ \href{https://github.com/TheAsianFish/evalkit}{\textcolor{blue}{GitHub}}}{}
  \resumeItemListStart
    \resumeItem{Built an evaluation harness that replays 250 agent traces, raising task success from 61\% to \textbf{78\%}.}
    \resumeItem{Cut p95 latency to 840ms with response caching and batched tool calls.}
  \resumeItemListEnd
"""


# ---------------------------------------------------------------- projects.yaml


def test_projects_round_trip_and_pipeline_order(tmp_path):
    path = tmp_path / "projects.yaml"
    projects = [
        Project(slug="a", title="Alpha", status="proposed"),
        Project(slug="b", title="Beta", status="approved"),
        Project(
            slug="c",
            title="Gamma",
            status="building",
            repo="TheAsianFish/c",
            ci_fix_started=[7],
            review_fix_started=[8],
        ),
    ]
    save_projects(projects, path)
    assert "status: approved" in path.read_text() and path.read_text().startswith("# Portfolio")
    assert path.read_text().count("ci_fix_started") == 1  # omitted when empty
    loaded = load_projects(path)
    assert [p.ci_fix_started for p in loaded] == [[], [], [7]]
    assert [p.review_fix_started for p in loaded] == [[], [], [8]]
    assert [p.slug for p in loaded] == ["a", "b", "c"]
    assert [p.slug for p in active_projects(loaded)] == ["c", "b"]  # in-flight work first
    set_status(loaded, "c", "paused")
    assert [p.slug for p in active_projects(loaded)] == ["b"]
    with pytest.raises(ValueError):
        set_status(loaded, "a", "shipping")
    with pytest.raises(KeyError):
        set_status(loaded, "zzz", "approved")
    assert loaded[0].repo_name == "TheAsianFish/a"


def test_scout_proposals_never_duplicate():
    projects = [Project(slug="evalkit", title="Evalkit")]
    added = add_proposals(
        projects,
        [
            Project(slug="evalkit", title="Evalkit again", status="approved"),
            Project(slug="x", title="Evalkit"),  # same title
            Project(slug="ragbench", title="RAG Bench", status="approved"),
        ],
    )
    assert [p.slug for p in added] == ["ragbench"]
    assert added[0].status == "proposed" and added[0].proposed  # scout can't self-approve


# ---------------------------------------------------------------- decisions


def test_parse_milestones_reads_only_the_milestone_section():
    milestones = parse_milestones(PLAN)
    assert [m.done for m in milestones] == [True, False, False]
    assert milestones[1].title.startswith("M2: Retrieval")


def _pr(**kwargs) -> PullRequest:
    base = dict(
        number=4,
        url="https://github.com/TheAsianFish/evalkit/pull/4",
        branch="dev/m2",
        created=NOW - timedelta(hours=20),
        last_activity=NOW - timedelta(hours=20),
    )
    base.update(kwargs)
    return PullRequest(**base)


@pytest.mark.parametrize(
    ("status", "state", "expected"),
    [
        ("proposed", RepoState(exists=True, plan=PLAN), "idle"),
        ("approved", RepoState(exists=False), "create"),
        ("building", RepoState(exists=True, plan=None), "plan"),
        ("building", RepoState(exists=True, plan="# no checklist"), "plan"),
        ("building", RepoState(exists=True, plan=PLAN), "build"),
        ("building", RepoState(exists=True, plan=PLAN, pr=_pr()), "wait"),
        (
            "building",
            RepoState(exists=True, plan=PLAN, pr=_pr(feedback=["use pgvector"])),
            "address",
        ),
        ("building", RepoState(exists=True, plan=PLAN.replace("[ ]", "[x]")), "evolve"),
        ("finishing", RepoState(exists=True, plan=PLAN.replace("[ ]", "[x]")), "evolve"),
    ],
)
def test_decide_stages(status, state, expected):
    stage = decide(Project(slug="evalkit", title="Evalkit", status=status), state, NOW)
    assert stage.kind == expected
    if expected == "build":
        assert stage.milestone.startswith("M2")


def test_evolve_rounds_are_bounded_and_never_repeat_at_one_plan_size():
    done = RepoState(exists=True, plan=PLAN.replace("[ ]", "[x]"))  # 3 milestones
    project = Project(slug="e", title="E", status="building")
    stage = decide(project, done, NOW)
    assert stage.kind == "evolve" and "round 1 of 2" in stage.reason
    # Round 1 added nothing: the plan is still 3 milestones, so finish.
    project.evolved_at = [3]
    assert decide(project, done, NOW).kind == "finish"
    # Round 1 added two milestones and they are merged: round 2 may run.
    grown = PLAN.replace("[ ]", "[x]").replace(
        "## Risks", "- [x] M4: Recovery experiment\n- [x] M5: Skew experiment\n\n## Risks"
    )
    stage = decide(project, RepoState(exists=True, plan=grown), NOW)
    assert stage.kind == "evolve" and "round 2 of 2" in stage.reason
    # Rounds are bounded: after two, the project finishes.
    project.evolved_at = [3, 5]
    assert decide(project, RepoState(exists=True, plan=grown), NOW).kind == "finish"
    # Patrick can let one project keep growing: round 2 added M6.
    project.evolve_rounds = 4
    six = grown.replace("## Risks", "- [x] M6: Scale experiment\n\n## Risks")
    stage = decide(project, RepoState(exists=True, plan=six), NOW)
    assert stage.kind == "evolve" and "round 3 of 4" in stage.reason
    # New milestones from a round are built like any other.
    pending = grown.replace("- [x] M5", "- [ ] M5")
    assert decide(project, RepoState(exists=True, plan=pending), NOW).kind == "build"


def test_autopilot_merges_only_reviewed_green_quiet_prs():
    project = Project(slug="e", title="E", status="building", autopilot=True)
    ready = _pr(checks_green=True, body=f"Summary\n{REVIEW_PASS}")
    assert decide(project, RepoState(True, PLAN, ready), NOW).kind == "merge"
    for pr in (
        _pr(checks_green=False, body=REVIEW_PASS),
        _pr(checks_green=True, body="Summary, no verdict"),
        _pr(checks_green=True, body=REVIEW_PASS, last_activity=NOW - timedelta(hours=2)),
    ):
        assert decide(project, RepoState(True, PLAN, pr), NOW).kind == "wait"
    project.autopilot = False
    assert decide(project, RepoState(True, PLAN, ready), NOW).kind == "wait"


def test_failed_ci_gets_bounded_automatic_fixes():
    project = Project(slug="e", title="E", status="building", autopilot=True)
    red = _pr(checks_green=False, body=REVIEW_PASS, checks_failed=["Smoke test"])
    stage = decide(project, RepoState(True, PLAN, red), NOW)
    assert stage.kind == "address" and stage.reason.startswith("CI failing; fix attempt 1 of 2")
    assert "Smoke test" in stage.pr.feedback[0]
    red.ci_fix_attempts = CI_FIX_ATTEMPTS
    stage = decide(project, RepoState(True, PLAN, red), NOW)
    assert stage.kind == "wait" and "needs you" in stage.reason
    pending = _pr(checks_green=False, body=REVIEW_PASS)  # still running: just wait
    assert decide(project, RepoState(True, PLAN, pending), NOW).kind == "wait"


def test_review_changes_get_bounded_automatic_fixes_on_autopilot():
    # Tributary M3 and Switchboard M4 (2026-11-09) waited weeks on a
    # "changes" verdict nobody saw.
    project = Project(slug="e", title="E", status="building", autopilot=True)
    pr = _pr(checks_green=True, body=f"Open items\n{REVIEW_CHANGES}")
    stage = decide(project, RepoState(True, PLAN, pr), NOW)
    assert stage.kind == "address" and stage.reason.startswith("review asked for changes")
    assert "definition of done" in stage.pr.feedback[0]
    project.review_fix_started = [pr.number] * REVIEW_FIX_ATTEMPTS
    stage = decide(project, RepoState(True, PLAN, pr), NOW)
    assert stage.kind == "wait" and "needs you" in stage.reason
    project.autopilot, project.review_fix_started = False, []  # Patrick reviews it himself
    assert decide(project, RepoState(True, PLAN, pr), NOW).kind == "wait"


def test_failed_ci_is_rerun_once_before_a_fix_session():
    project = Project(slug="e", title="E", status="building", autopilot=True)
    red = _pr(checks_failed=["CI"], rerunnable=[38531971040])
    stage = decide(project, RepoState(True, PLAN, red), NOW)
    assert stage.kind == "rerun" and stage.reason == "CI failed (CI); re-running"
    red.rerunnable = []  # the re-run failed too: now a fix session
    assert decide(project, RepoState(True, PLAN, red), NOW).kind == "address"


def test_ci_fix_sessions_that_crashed_still_count():
    # PR #7: every session died before replying, so the PR comments showed
    # zero attempts and the builder retried forever.
    red = _pr(checks_failed=["CI"])
    project = Project(slug="e", title="E", status="building", ci_fix_started=[3, 4])
    stage = decide(project, RepoState(True, PLAN, red), NOW)
    assert stage.kind == "address" and stage.reason == "CI failing; fix attempt 2 of 2"
    project.ci_fix_started.append(4)
    stage = decide(project, RepoState(True, PLAN, red), NOW)
    assert stage.kind == "wait" and "needs you" in stage.reason


def test_pick_works_on_whichever_project_has_work():
    waiting = (Project(slug="a", title="A"), RepoState(True, PLAN), Stage("wait", reason="review"))
    building = (Project(slug="b", title="B"), RepoState(True, PLAN), Stage("build"))
    merging = (Project(slug="c", title="C"), RepoState(True, PLAN), Stage("merge"))
    assert pick([waiting, building]) is building  # a waiting PR never stalls the pool
    assert pick([waiting, building, merging]) is merging  # no session needed: first
    assert pick([waiting]) is waiting  # nothing to do: report why
    assert pick([]) is None


def test_autopilot_quiet_period_is_one_usage_window():
    assert timedelta(hours=5) == AUTOPILOT_QUIET


def test_legacy_review_marker_still_counts():
    project = Project(slug="e", title="E", status="building", autopilot=True)
    legacy = _pr(checks_green=True, body="Summary\n<!-- fable-review: pass -->")
    assert decide(project, RepoState(True, PLAN, legacy), NOW).kind == "merge"


class FakeGh:
    """Answers the gh calls read_state makes, keyed by their first args."""

    def __init__(
        self, *, exists=True, plan=PLAN, prs=None, comments=None, commits=None, runs=None,
        rollup=None,
    ):  # fmt: skip
        self.exists, self.plan = exists, plan
        self.runs = runs  # set: the token can't read check runs, only Actions runs
        self.rollup = rollup or [{"conclusion": "SUCCESS"}]
        self.prs = prs or []
        self.comments = comments or []
        self.commits = commits or []
        self.calls: list[list[str]] = []
        self.runs_for_ids: list[dict] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        if args[:2] == ["repo", "view"]:
            if not self.exists:
                raise GhError("not found")
            return "{}"
        if args[0] == "api" and args[1].endswith("contents/PLAN.md"):
            if self.plan is None:
                raise GhError("404")
            return self.plan
        if args[:2] == ["pr", "list"]:
            return json.dumps(self.prs)
        if args[:2] == ["pr", "view"]:
            if self.runs is not None:
                if "statusCheckRollup" in args[-1]:
                    raise GhError("GraphQL: Resource not accessible by personal access token")
                return json.dumps({"commits": self.commits, "body": REVIEW_PASS})
            return json.dumps(
                {
                    "commits": self.commits,
                    "statusCheckRollup": self.rollup,
                    "body": REVIEW_PASS,
                }
            )
        if args[0] == "api" and "actions/runs" in args[1]:
            return json.dumps({"workflow_runs": self.runs or self.runs_for_ids})
        if args[0] == "api" and "issues" in args[1]:
            return json.dumps(self.comments)
        if args[0] == "api":
            return "[]"
        raise AssertionError(args)


def test_read_state_finds_only_unaddressed_human_feedback():
    commit_at = "2026-10-09T08:00:00Z"
    gh = FakeGh(
        prs=[
            {"number": 9, "url": "u9", "headRefName": "dependabot/x", "createdAt": commit_at},
            {"number": 4, "url": "u4", "headRefName": "dev/m2", "createdAt": commit_at},
        ],
        commits=[{"committedDate": commit_at}],
        comments=[
            {"body": "old note, already handled", "created_at": "2026-10-09T07:00:00Z"},
            {"body": f"Done.\n{AGENT_MARK}", "created_at": "2026-10-09T09:00:00Z"},
            {"body": "Please add a pgvector backend", "created_at": "2026-10-09T10:00:00Z"},
        ],
    )
    state = read_state("TheAsianFish/evalkit", gh)
    assert state.exists and state.plan == PLAN
    assert state.pr is not None and state.pr.number == 4
    assert state.pr.feedback == ["Please add a pgvector backend"]
    assert state.pr.checks_green and REVIEW_PASS in state.pr.body

    replied = FakeGh(
        prs=gh.prs,
        commits=[{"committedDate": commit_at}],
        comments=[
            {"body": "Please add a pgvector backend", "created_at": "2026-10-09T10:00:00Z"},
            {"body": f"Added.\n{AGENT_MARK}", "created_at": "2026-10-09T11:00:00Z"},
        ],
    )
    assert read_state("TheAsianFish/evalkit", replied).pr.feedback == []
    assert read_state("x/y", FakeGh(exists=False)).exists is False
    assert read_state("x/y", FakeGh(plan=None)).plan is None


def test_ci_is_read_from_actions_runs_when_check_runs_are_off_limits():
    prs = [{"number": 4, "url": "u4", "headRefName": "dev/m2", "createdAt": "2026-10-09T08:00:00Z"}]
    commits = [{"committedDate": "2026-10-09T08:00:00Z", "oid": "abc123"}]
    passed = FakeGh(prs=prs, commits=commits, runs=[{"conclusion": "success"}])
    assert read_state("x/y", passed).pr.checks_green
    assert any(a[1] == "repos/x/y/actions/runs?head_sha=abc123" for a in passed.calls)
    running = FakeGh(
        prs=prs, commits=commits, runs=[{"conclusion": "success"}, {"conclusion": None}]
    )
    assert not read_state("x/y", running).pr.checks_green
    assert not read_state("x/y", FakeGh(prs=prs, commits=commits, runs=[])).pr.checks_green
    red = FakeGh(
        prs=prs,
        commits=commits,
        runs=[{"name": "CI", "conclusion": "failure"}],
        comments=[
            {
                "body": f"Fixed CI.\n{AGENT_MARK}\n{CI_FIX_MARK}",
                "created_at": "2026-10-09T09:00:00Z",
            }
        ],
    )
    pr = read_state("x/y", red).pr
    assert pr.checks_failed == ["CI"] and pr.ci_fix_attempts == 1 and pr.feedback == []
    assert pr.rerunnable == []  # GitHub's run ids are missing from these runs


def test_only_first_attempt_failures_are_rerunnable():
    prs = [{"number": 7, "url": "u7", "headRefName": "dev/m6", "createdAt": "2026-10-14T07:00:00Z"}]
    commits = [{"committedDate": "2026-10-14T07:00:00Z", "oid": "abc123"}]
    runs = [
        {"name": "CI", "conclusion": "failure", "id": 11, "run_attempt": 1},
        {"name": "Docs", "conclusion": "failure", "id": 12, "run_attempt": 2},
        {"name": "Lint", "conclusion": "success", "id": 13, "run_attempt": 1},
    ]
    # Check runs readable: the run ids still come from the Actions runs.
    gh = FakeGh(prs=prs, commits=commits, rollup=[{"name": "compose", "conclusion": "FAILURE"}])
    gh.runs_for_ids = runs
    assert read_state("x/y", gh).pr.rerunnable == [11]
    assert read_state("x/y", FakeGh(prs=prs, commits=commits, runs=runs)).pr.rerunnable == [11]
    green = FakeGh(prs=prs, commits=commits)
    assert read_state("x/y", green).pr.rerunnable == []
    assert not any("actions/runs" in a[1] for a in green.calls if a[0] == "api")


# ---------------------------------------------------------------- resume entry


def test_resume_entry_is_inserted_as_a_reserve_project():
    source = load_fixture("resume_sample.tex")
    assert validate_entry(ENTRY) == []
    updated = insert_reserve_project(source, ENTRY)
    bank = build_bank(updated)
    reserve = [p.name for p in bank.projects if not p.active]
    assert "Evalkit — LLM Agent Evaluation Harness" in reserve
    live_before = [p.name for p in build_bank(source).projects if p.active]
    assert [p.name for p in bank.projects if p.active] == live_before  # master unchanged
    with pytest.raises(ValueError):
        insert_reserve_project("\\section{Experience}", ENTRY)


def test_upsert_replaces_the_projects_entry_instead_of_adding_another():
    source = load_fixture("resume_sample.tex")
    first = upsert_project(source, ENTRY)
    newer = ENTRY.replace("Cut p95 latency to 840ms", "Cut p95 latency to 610ms")
    newer = newer.replace(
        "  \\resumeItemListEnd",
        "    \\resumeItem{Added a pgvector backend behind the same store interface and API.}\n"
        "  \\resumeItemListEnd",
    )
    second = upsert_project(first, newer)
    reserve = [p for p in build_bank(second).projects if not p.active and "Evalkit" in p.name]
    assert len(reserve) == 1  # updated in place, not duplicated
    texts = " ".join(b.text for b in reserve[0].bullets)
    assert "610ms" in texts and "840ms" not in texts and "pgvector" in texts
    assert second.count("Evalkit") == 1
    live_before = [p.name for p in build_bank(source).projects if p.active]
    assert [p.name for p in build_bank(second).projects if p.active] == live_before

    # Patrick made it live: it stays live, with the new bullets.
    made_live = first.replace(comment_block(ENTRY), ENTRY.strip())
    updated = upsert_project(made_live, newer)
    live = [p for p in build_bank(updated).projects if p.active and "Evalkit" in p.name]
    assert len(live) == 1 and "610ms" in " ".join(b.text for b in live[0].bullets)

    # A superseded (%%) copy is never treated as the entry.
    superseded = source + "\n" + "\n".join("%% " + line for line in ENTRY.splitlines())
    updated = upsert_project(superseded, ENTRY)
    assert updated.startswith(superseded.split("%% \\resumeProjectHeading")[0][:200])
    assert updated.endswith(superseded[-300:])  # the %% copy is untouched
    assert len([p for p in build_bank(updated).projects if "Evalkit" in p.name]) == 1


def test_entry_validation_and_unbacked_numbers():
    assert "fewer than two" in validate_entry("\\resumeProjectHeading{x}{} \\resumeItem{a}")[0]
    assert validate_entry("\\section{X}\\resumeProjectHeading \\resumeItem{a} \\resumeItem{b}")
    results = "Replayed 250 traces. Success 61% -> 78%."
    assert unbacked_numbers(ENTRY, results) == ["840"]


# ---------------------------------------------------------------- CLI step


def test_cli_step_creates_repo_marks_building_and_writes_context(tmp_path, monkeypatch):
    from opportunity_radar import cli_projects
    from opportunity_radar.cli import app
    from opportunity_radar.resume.paths import private_dir

    save_projects([Project(slug="evalkit", title="Evalkit", status="approved", pitch="Evals")])
    gh = FakeGh(exists=False)
    created: list[list[str]] = []

    def fake(args):
        if args[:2] == ["repo", "create"]:
            created.append(args)
            return ""
        return gh(args)

    monkeypatch.setattr("opportunity_radar.projects.builder.gh_cli", lambda token=None: fake)
    monkeypatch.setattr(cli_projects, "_candidate_summary", lambda: {"skills": {"L": ["Python"]}})
    out = tmp_path / "context.json"
    result = CliRunner().invoke(app, ["projects", "step", "--out", str(out), "--no-push"])
    assert result.exit_code == 0, result.output
    context = json.loads(out.read_text())
    assert context["stage"] == "plan" and context["repo"] == "TheAsianFish/evalkit"
    assert created and created[0][2] == "TheAsianFish/evalkit" and "--private" in created[0]
    assert context["candidate"]["skills"] == {"L": ["Python"]}
    assert context["hub"].startswith("# Shared context")  # agents get the shared memory
    saved = load_projects(private_dir() / "projects.yaml")
    assert saved[0].status == "building" and saved[0].repo == "TheAsianFish/evalkit"

    dry = CliRunner().invoke(app, ["projects", "step", "--dry-run", "--out", str(out)])
    assert dry.exit_code == 0


def test_cli_step_reruns_red_ci_and_records_fix_attempts(tmp_path, monkeypatch):
    from opportunity_radar import cli_projects
    from opportunity_radar.cli import app
    from opportunity_radar.resume.paths import private_dir

    save_projects([Project(slug="replay", title="Replay", status="building", autopilot=True)])
    prs = [{"number": 7, "url": "u7", "headRefName": "dev/m6", "createdAt": "2026-10-14T07:00:00Z"}]
    commits = [{"committedDate": "2026-10-14T07:00:00Z", "oid": "abc123"}]
    runs = [{"name": "CI", "conclusion": "failure", "id": 38531971040, "run_attempt": 1}]
    gh = FakeGh(prs=prs, commits=commits, runs=runs)
    reruns: list[list[str]] = []
    allowed = True

    def fake(args):
        if args[:2] == ["run", "rerun"]:
            if not allowed:
                raise GhError("HTTP 403: Resource not accessible by personal access token")
            reruns.append(args)
            return ""
        return gh(args)

    monkeypatch.setattr("opportunity_radar.projects.builder.gh_cli", lambda token=None: fake)
    monkeypatch.setattr(cli_projects, "_candidate_summary", lambda: {})
    out = tmp_path / "context.json"
    step = ["projects", "step", "--out", str(out), "--no-push"]

    result = CliRunner().invoke(app, step)
    assert result.exit_code == 0, result.output
    assert json.loads(out.read_text())["stage"] == "rerun"
    assert reruns == [["run", "rerun", "38531971040", "--failed", "--repo", "TheAsianFish/replay"]]
    assert load_projects(private_dir() / "projects.yaml")[0].ci_fix_started == []

    # A token without "Actions: write" can't re-run: fix it instead, and the
    # session is counted before it starts.
    allowed = False
    result = CliRunner().invoke(app, step)
    assert result.exit_code == 0, result.output
    context = json.loads(out.read_text())
    assert context["stage"] == "address" and context["reason"].startswith(
        "CI failing; fix attempt 1"
    )
    assert load_projects(private_dir() / "projects.yaml")[0].ci_fix_started == [7]

    # A dry run (the scan chain's wake-up check) changes nothing.
    allowed = True
    reruns.clear()
    assert CliRunner().invoke(app, [*step, "--dry-run"]).exit_code == 0
    assert reruns == [] and json.loads(out.read_text())["stage"] == "rerun"
    assert load_projects(private_dir() / "projects.yaml")[0].ci_fix_started == [7]


def test_cli_step_skips_a_waiting_project_for_one_with_work(tmp_path, monkeypatch):
    from opportunity_radar import cli_projects
    from opportunity_radar.cli import app

    save_projects(
        [
            Project(slug="replay", title="Replay", status="building"),
            Project(slug="kiln", title="Kiln", status="approved"),
        ]
    )
    open_pr = [
        {"number": 8, "url": "u8", "headRefName": "dev/m7", "createdAt": "2026-10-15T07:00:00Z"}
    ]
    repos = {"TheAsianFish/replay": FakeGh(prs=open_pr), "TheAsianFish/kiln": FakeGh()}

    def fake(args):
        repo = next(a for a in args if a.startswith("TheAsianFish/") or a.startswith("repos/"))
        repo = "/".join(repo.removeprefix("repos/").split("/")[:2])
        return repos[repo](args)

    monkeypatch.setattr("opportunity_radar.projects.builder.gh_cli", lambda token=None: fake)
    monkeypatch.setattr(cli_projects, "_candidate_summary", lambda: {})
    out = tmp_path / "context.json"
    meter = tmp_path / "meter.jsonl"  # plenty of room: the governor allows 4
    meter.write_text(
        '{"type":"rate_limit_event","rate_limit_info":{"status":"allowed","unifiedWindows":'
        '{"five_hour":{"utilization":0.05},"seven_day":{"utilization":0.02}}}}'
    )
    step = ["projects", "step", "--out", str(out), "--no-push", "--meter", str(meter)]
    result = CliRunner().invoke(app, step)
    assert result.exit_code == 0, result.output
    context = json.loads(out.read_text())
    assert context["slug"] == "kiln" and context["stage"] == "build"


def test_cli_bullets_updates_one_pr_per_project_and_finish_adds_the_interview(
    tmp_path, monkeypatch
):
    from opportunity_radar import cli_projects
    from opportunity_radar.cli import app

    save_projects([Project(slug="evalkit", title="Evalkit", status="building")])
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "resume.tex").write_text(load_fixture("resume_sample.tex"), encoding="utf-8")
    opened: list[dict] = []

    def fake_pr(repo, *, branch, title, body, message, write, token=None):
        write(worktree)
        opened.append({"branch": branch, "title": title, "body": body})
        return "https://github.com/TheAsianFish/career-private/pull/30"

    pings: list[tuple[str, str, str]] = []
    monkeypatch.setattr("opportunity_radar.resume.private_pr.open_private_pr", fake_pr)
    monkeypatch.setattr(
        cli_projects, "_notify", lambda t, m, channel="projects": pings.append((t, m, channel))
    )
    entry = tmp_path / "RESUME.tex"
    entry.write_text(ENTRY, encoding="utf-8")
    results = tmp_path / "RESULTS.md"
    results.write_text("Replayed 250 traces. Success 61% -> 78%. p95 840ms.", encoding="utf-8")
    notes = tmp_path / "BULLETS.md"
    notes.write_text("## Bullet 1\n- **Situation/Task:** ...", encoding="utf-8")
    args = ["--entry", str(entry), "--results", str(results), "--notes", str(notes), "--no-push"]

    for _ in range(2):  # a later milestone updates the same PR and the same entry
        result = CliRunner().invoke(app, ["projects", "bullets", "evalkit", *args])
        assert result.exit_code == 0, result.output
    assert [o["branch"] for o in opened] == ["projects/evalkit-bullets"] * 2
    assert "talk tracks" in opened[0]["body"] and "Merge = this entry is true" in opened[0]["body"]
    tex = (worktree / "resume.tex").read_text(encoding="utf-8")
    assert len([p for p in build_bank(tex).projects if "Evalkit" in p.name]) == 1
    assert (worktree / "prep" / "evalkit-bullets.md").read_text().startswith("## Bullet 1")
    assert pings[-1][2] == "resume"
    assert load_projects()[0].status == "building"  # still being built
    assert "No independent review ran" in opened[-1]["body"]

    # With the independent review (AD-45), its verdict leads the PR and the
    # full critique lands next to the talk tracks.
    critique = tmp_path / "BULLETS-REVIEW.md"
    critique.write_text("Verdict: usable\n\n| bullet | cut | vague |", encoding="utf-8")
    result = CliRunner().invoke(
        app, ["projects", "bullets", "evalkit", *args, "--critique", str(critique)]
    )
    assert result.exit_code == 0, result.output
    assert "Verdict: usable" in opened[-1]["body"]
    review = worktree / "prep" / "evalkit-bullets-review.md"
    assert review.read_text().startswith("Verdict: usable")

    interview = tmp_path / "INTERVIEW.md"
    interview.write_text("1. Walk me through it.", encoding="utf-8")
    result = CliRunner().invoke(
        app, ["projects", "finish", "evalkit", *args, "--interview", str(interview)]
    )
    assert result.exit_code == 0, result.output
    assert opened[-1]["branch"] == "projects/evalkit-bullets"
    assert "mock interview" in opened[-1]["body"]
    assert (worktree / "prep" / "evalkit-interview.md").exists()
    assert load_projects()[0].status == "done"


def test_cli_step_records_an_evolve_round_once(tmp_path, monkeypatch):
    from opportunity_radar import cli_projects
    from opportunity_radar.cli import app
    from opportunity_radar.resume.paths import private_dir

    save_projects([Project(slug="eddy", title="Eddy", status="building", autopilot=True)])
    gh = FakeGh(plan=PLAN.replace("[ ]", "[x]"))
    monkeypatch.setattr("opportunity_radar.projects.builder.gh_cli", lambda token=None: gh)
    monkeypatch.setattr(cli_projects, "_candidate_summary", lambda: {})
    out = tmp_path / "context.json"
    meter = tmp_path / "meter.jsonl"

    def usage(five: float, seven: float) -> None:
        meter.write_text(
            '{"type":"rate_limit_event","rate_limit_info":{"status":"allowed","unifiedWindows":'
            f'{{"five_hour":{{"utilization":{five}}},"seven_day":{{"utilization":{seven}}}}}}}}}'
        )

    step = ["projects", "step", "--out", str(out), "--no-push", "--meter", str(meter)]

    assert CliRunner().invoke(app, [*step, "--dry-run"]).exit_code == 0
    assert load_projects(private_dir() / "projects.yaml")[0].evolved_at == []

    # No spare usage (the 5-hour window over half used), but no other
    # project has work, so the round runs under the normal governor.
    usage(0.6, 0.05)
    result = CliRunner().invoke(app, step)
    assert result.exit_code == 0, result.output
    context = json.loads(out.read_text())
    assert context["stage"] == "evolve" and context["evolve_round"] == 1
    assert load_projects(private_dir() / "projects.yaml")[0].evolved_at == [3]

    # The round committed nothing (no new milestones): next run finishes.
    result = CliRunner().invoke(app, step)
    assert json.loads(out.read_text())["stage"] == "finish", result.output


def test_evolve_waits_for_spare_usage_only_while_others_have_work():
    replay = Project(slug="replay", title="Replay", status="building")
    anvil = Project(slug="anvil", title="Anvil", status="building")
    evolve = (replay, RepoState(exists=True), Stage("evolve"))
    build = (anvil, RepoState(exists=True), Stage("build", milestone="M6"))
    waiting = (anvil, RepoState(exists=True), Stage("wait", reason="waiting for your review"))

    held = hold_evolve([evolve, build], "ahead of pace")
    assert held[0][2].kind == "wait" and "spare Claude usage" in held[0][2].reason
    assert held[1] == build  # required work is untouched
    # Nothing else to do: the round is the only use of the slot.
    assert hold_evolve([evolve, waiting], "ahead of pace") == [evolve, waiting]
    assert hold_evolve([evolve], "ahead of pace") == [evolve]


def test_deadline_project_evolves_without_spare_usage(tmp_path):
    from datetime import date

    augur = Project(slug="augur", title="Augur", status="building", deadline="2026-11-30")
    anvil = Project(slug="anvil", title="Anvil", status="building")
    evolve = (augur, RepoState(exists=True), Stage("evolve"))
    build = (anvil, RepoState(exists=True), Stage("build", milestone="M6"))

    assert hold_evolve([evolve, build], "ahead of pace", today=date(2026, 11, 30)) == [
        evolve,
        build,
    ]
    held = hold_evolve([evolve, build], "ahead of pace", today=date(2026, 12, 1))
    assert held[0][2].kind == "wait"
    broken = (replace(augur, deadline="soon"), RepoState(exists=True), Stage("evolve"))
    assert hold_evolve([broken, build], "x", today=date(2026, 11, 1))[0][2].kind == "wait"

    path = tmp_path / "projects.yaml"
    save_projects([augur, anvil], path)
    loaded = load_projects(path)
    assert loaded[0].deadline == "2026-11-30" and loaded[1].deadline == ""
    assert "deadline" not in path.read_text().split("slug: anvil")[1]


def test_steer_and_problem_first_fields_round_trip(tmp_path):
    from opportunity_radar.cli import app
    from opportunity_radar.resume.paths import private_dir

    path = private_dir() / "projects.yaml"
    save_projects(
        [
            Project(
                slug="eddy",
                title="Eddy",
                problem="Score card transactions within a second without losing any.",
                questions=["What does exactly-once cost?"],
                evolve_rounds=5,
            ),
            Project(slug="plain", title="Plain"),
        ]
    )
    # Empty optional fields stay out of the file.
    text = path.read_text()
    assert text.count("problem:") == 1 and "steer:" not in text and "evolved_at" not in text
    assert text.count("evolve_rounds:") == 1 and load_projects(path)[0].evolve_rounds == 5

    runner = CliRunner()
    assert (
        runner.invoke(
            app, ["projects", "steer", "eddy", "Add a Flink rematch", "--no-push"]
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            app, ["projects", "steer", "eddy", "Keep it laptop-sized", "--no-push"]
        ).exit_code
        == 0
    )
    eddy = load_projects(path)[0]
    assert eddy.steer == ["Add a Flink rematch", "Keep it laptop-sized"]
    assert eddy.questions == ["What does exactly-once cost?"] and eddy.problem.startswith("Score")
    listed = runner.invoke(app, ["projects", "steer", "eddy"])
    assert "Flink rematch" in listed.output
    assert runner.invoke(app, ["projects", "steer", "eddy", "--clear", "--no-push"]).exit_code == 0
    assert load_projects(path)[0].steer == []
    assert runner.invoke(app, ["projects", "steer", "nope", "x", "--no-push"]).exit_code == 1


def test_find_project_entry_reads_live_or_reserve_and_skips_superseded():
    from opportunity_radar.projects.builder import find_project_entry

    tex = load_fixture("resume_sample.tex")
    assert find_project_entry(tex, "github.com/TheAsianFish/evalkit") == ""
    reserve = upsert_project(tex, ENTRY)
    found = find_project_entry(reserve, "github.com/TheAsianFish/evalkit")
    assert found.startswith("\\resumeProjectHeading")
    assert not any(line.lstrip().startswith("%") for line in found.splitlines())
    assert "\n    \\resumeItem{" in found  # indentation kept
    assert found.strip().endswith("\\resumeItemListEnd")
    assert "61\\% to" in found
    superseded = "\n".join("%% " + line for line in ENTRY.splitlines())
    assert find_project_entry(superseded, "github.com/TheAsianFish/evalkit") == ""


def test_bullet_history_reaches_only_the_bullets_prompts(tmp_path, monkeypatch):
    import subprocess
    import sys

    from opportunity_radar import cli_projects
    from opportunity_radar.resume.paths import private_dir

    private = private_dir()
    (private / "prep").mkdir(parents=True, exist_ok=True)
    (private / "resume.tex").write_text(
        upsert_project(load_fixture("resume_sample.tex"), ENTRY), encoding="utf-8"
    )
    (private / "prep" / "evalkit-bullets.md").write_text("## Bullet 1\ntrack", encoding="utf-8")
    project = Project(slug="evalkit", title="Evalkit", status="building")
    history = cli_projects._bullet_history(project, FakeGh())
    assert history["source"] == "resume.tex" and "61\\%" in history["entry"]
    assert history["talk_tracks"].startswith("## Bullet 1") and history["feedback"] == []

    script = Path(__file__).resolve().parents[2] / "scripts" / "bullets_context.py"
    ctx = tmp_path / "context.json"
    ctx.write_text(json.dumps({"bullets_history": {**history, "feedback": ["Cut bullet 2"]}}))
    text = subprocess.run(
        [sys.executable, str(script), str(ctx)], capture_output=True, text=True, check=True
    ).stdout
    assert "```latex" in text and "- Cut bullet 2" in text and "track" in text
    ctx.write_text(json.dumps({"stage": "build"}))
    first = subprocess.run(
        [sys.executable, str(script), str(ctx)], capture_output=True, text=True, check=True
    ).stdout
    assert "first version" in first


# ---------------------------------------------------------------- oversight (AD-52)

LONG_PLAN = """# Plan

## Milestones
- [x] M1: Scaffold
- [x] M2: First measured result
- [ ] M3: Core
- [ ] M4: Experiment
- [ ] M5: Experiment
- [ ] M6: Release
"""


def _merged(n: int) -> RepoState:
    plan = LONG_PLAN.replace("[x]", "[ ]")
    for i in range(1, n + 1):
        plan = plan.replace(f"- [ ] M{i}:", f"- [x] M{i}:")
    return RepoState(exists=True, plan=plan)


def test_oversight_runs_after_m2_then_every_three_merges_and_only_when_opted_in():
    from opportunity_radar.projects.builder import oversight_due

    plain = Project(slug="p", title="P", status="building")
    assert decide(plain, _merged(2), NOW).kind == "build"  # opt-in only

    project = Project(slug="p", title="P", status="building", oversee=True)
    assert decide(project, _merged(1), NOW).kind == "build"  # nothing measured yet
    stage = decide(project, _merged(2), NOW)
    assert stage.kind == "oversee" and "frontier" in stage.reason
    project.overseen_at = [2]
    assert decide(project, _merged(2), NOW).kind == "build"  # never twice at one count
    assert not oversight_due(project, 4)
    assert decide(project, _merged(5), NOW).kind == "oversee"
    # An open PR always comes first: oversight never interrupts a review.
    waiting = RepoState(exists=True, plan=_merged(5).plan, pr=_pr())
    assert decide(project, waiting, NOW).kind == "wait"


def test_oversight_runs_before_each_evolve_round_but_not_before_finish():
    project = Project(slug="p", title="P", status="building", oversee=True, overseen_at=[2, 5])
    stage = decide(project, _merged(6), NOW)
    assert stage.kind == "oversee" and "plan finished" in stage.reason
    project.overseen_at.append(6)
    assert decide(project, _merged(6), NOW).kind == "evolve"
    project.evolved_at = [6, 6]  # rounds used up: finish without another check
    assert decide(project, _merged(6), NOW).kind == "finish"


def test_oversight_is_validated_bounded_and_keeps_patricks_directions():
    from opportunity_radar.projects.builder import apply_oversight, parse_oversight

    parsed = parse_oversight(
        {
            "verdict": "Behind",
            "headline": "Top bots score  0.12 higher.",
            "frontier": ["GreeneiBot2 won Spring 2026 (source, 2026)", " "],
            "steer": [
                {"direction": "Add an ensemble of five forecasters", "why": "every top-10 bot did"},
                {"direction": "No reason given"},
                {"direction": "Cut retrieval to the open date", "reason": "leakage"},
                {"direction": "Third", "why": "x"},
                {"direction": "Fourth is dropped", "why": "cap"},
            ],
        }
    )
    assert parsed.verdict == "behind" and parsed.headline == "Top bots score 0.12 higher."
    assert parsed.frontier == ["GreeneiBot2 won Spring 2026 (source, 2026)"]
    assert [d for d, _ in parsed.steer] == [
        "Add an ensemble of five forecasters",
        "Cut retrieval to the open date",
        "Third",
    ]
    assert parse_oversight({"verdict": "winning"}).verdict == "unclear"

    project = Project(slug="p", title="P", steer=["Patrick: keep it laptop-sized"])
    project.steer += [f"Overseer 2026-11-0{i}: old {i} (why: x)" for i in range(1, 6)]
    added = apply_oversight(project, parsed, "2026-11-17")
    assert added[0] == (
        "Overseer 2026-11-17: Add an ensemble of five forecasters (why: every top-10 bot did)"
    )
    assert project.steer[0] == "Patrick: keep it laptop-sized"
    overseer = [s for s in project.steer if s.startswith("Overseer ")]
    assert len(overseer) == 6 and overseer[-3:] == added  # oldest overseer items drop
    assert project.frontier == parsed.frontier
    # An oversight that found no frontier keeps the last verified one.
    apply_oversight(project, parse_oversight({"verdict": "unclear"}), "2026-11-18")
    assert project.frontier == parsed.frontier


def test_cli_oversee_applies_directions_and_saves_the_report(tmp_path, monkeypatch):
    from opportunity_radar import cli_projects
    from opportunity_radar.cli import app
    from opportunity_radar.resume.paths import private_dir

    save_projects(
        [Project(slug="augur", title="Augur", status="building", oversee=True,
                 secrets=["METACULUS_TOKEN"], frontier=["old (2025)"])]
    )  # fmt: skip
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli_projects, "_notify", lambda t, m, channel="projects": sent.append((t, m))
    )
    data = tmp_path / "oversight.json"
    data.write_text(
        json.dumps(
            {
                "verdict": "behind",
                "headline": "Ranked 41 of 110.",
                "frontier": ["GreeneiBot2 won Spring 2026 (lesswrong.com, 2026)"],
                "steer": [{"direction": "Ensemble five forecasters", "why": "top bots do"}],
            }
        )
    )
    report = tmp_path / "oversight.md"
    report.write_text("# Frontier\n\nDetails.\n")
    result = CliRunner().invoke(
        app,
        ["projects", "oversee", "augur", "--data", str(data), "--report", str(report),
         "--no-push"],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    augur = load_projects(private_dir() / "projects.yaml")[0]
    assert augur.frontier == ["GreeneiBot2 won Spring 2026 (lesswrong.com, 2026)"]
    assert augur.steer[-1].endswith("Ensemble five forecasters (why: top bots do)")
    assert augur.secrets == ["METACULUS_TOKEN"] and augur.oversee
    saved = list((private_dir() / "reports" / "frontier").glob("augur-*.md"))
    assert len(saved) == 1 and "Details." in saved[0].read_text()
    title, body = sent[0]
    assert title == "🔭 Frontier check" and "behind" in body and "Ensemble five" in body
    assert (
        CliRunner()
        .invoke(app, ["projects", "oversee", "nope", "--data", str(data), "--no-push"])
        .exit_code
        == 1
    )


def test_cli_step_records_an_oversight_once(tmp_path, monkeypatch):
    from opportunity_radar import cli_projects
    from opportunity_radar.cli import app
    from opportunity_radar.resume.paths import private_dir

    save_projects([Project(slug="augur", title="Augur", status="building", oversee=True)])
    gh = FakeGh(plan=_merged(2).plan)
    monkeypatch.setattr("opportunity_radar.projects.builder.gh_cli", lambda token=None: gh)
    monkeypatch.setattr(cli_projects, "_candidate_summary", lambda: {})
    out = tmp_path / "context.json"
    step = ["projects", "step", "--out", str(out), "--no-push"]
    assert CliRunner().invoke(app, step).exit_code == 0
    context = json.loads(out.read_text())
    assert context["stage"] == "oversee" and context["project"]["overseen_at"] == [2]
    assert load_projects(private_dir() / "projects.yaml")[0].overseen_at == [2]
    assert CliRunner().invoke(app, step).exit_code == 0
    assert json.loads(out.read_text())["stage"] == "build"


def test_oversight_fields_stay_out_of_the_file_until_set(tmp_path):
    from opportunity_radar.resume.paths import private_dir

    save_projects(
        [Project(slug="a", title="A", oversee=True, frontier=["X (2026)"], secrets=["T"]),
         Project(slug="b", title="B")]
    )  # fmt: skip
    text = (private_dir() / "projects.yaml").read_text()
    for key in ("frontier:", "oversee:", "secrets:"):
        assert text.count(key) == 1
    assert "overseen_at" not in text
    a = load_projects(private_dir() / "projects.yaml")[0]
    assert a.oversee and a.frontier == ["X (2026)"] and a.secrets == ["T"]


def test_finish_marks_done_even_when_another_writer_pushed_projects_yaml_meanwhile(
    tmp_path, monkeypatch
):
    """2026-12-03: Tern's finish lost the push race and stayed "finishing"."""
    import subprocess

    from opportunity_radar import cli_projects
    from opportunity_radar.cli import app

    def git(repo: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            capture_output=True, text=True, check=True,
        ).stdout  # fmt: skip

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    private = tmp_path / "private"
    other = tmp_path / "other"
    for clone in (private, other):
        subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    monkeypatch.setenv("OPPORTUNITY_RADAR_PRIVATE_DIR", str(private))
    git(private, "checkout", "-q", "-b", "main")
    save_projects(
        [
            Project(slug="evalkit", title="Evalkit", status="finishing"),
            Project(slug="kiln", title="Kiln", status="building"),
        ]
    )
    git(private, "add", "-A")
    git(private, "commit", "-q", "-m", "seed")
    git(private, "push", "-q", "-u", "origin", "main")
    git(other, "pull", "-q", "origin", "main")
    git(other, "checkout", "-q", "main")

    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "resume.tex").write_text(load_fixture("resume_sample.tex"), encoding="utf-8")

    def fake_pr(repo, *, branch, title, body, message, write, token=None):
        # While the finish runs, the builder pushes its own projects.yaml edit
        # on the lines next to evalkit's status, so a plain rebase conflicts.
        path = other / "projects.yaml"
        text = path.read_text()
        text = text.replace("title: Evalkit", "title: Evalkit v2")
        text = text.replace("status: building", "status: finishing")
        path.write_text(text)
        git(other, "commit", "-qam", "projects: builder update")
        git(other, "push", "-q", "origin", "main")
        write(worktree)
        return "https://github.com/TheAsianFish/career-private/pull/31"

    monkeypatch.setattr("opportunity_radar.resume.private_pr.open_private_pr", fake_pr)
    monkeypatch.setattr(cli_projects, "_notify", lambda *a, **k: None)
    entry = tmp_path / "RESUME.tex"
    entry.write_text(ENTRY, encoding="utf-8")
    results = tmp_path / "RESULTS.md"
    results.write_text("Replayed 250 traces. Success 61% -> 78%. p95 840ms.", encoding="utf-8")
    interview = tmp_path / "INTERVIEW.md"
    interview.write_text("1. Walk me through it.", encoding="utf-8")
    result = CliRunner().invoke(
        app,
        ["projects", "finish", "evalkit", "--entry", str(entry), "--results", str(results),
         "--interview", str(interview), "--no-voice", "--push"],
    )  # fmt: skip
    assert result.exit_code == 0, result.output

    git(other, "pull", "-q", "origin", "main")
    pushed = (other / "projects.yaml").read_text()
    statuses = {p.slug: p.status for p in load_projects()}
    assert statuses == {"evalkit": "done", "kiln": "finishing"}
    assert "title: Evalkit v2" in pushed  # the other writer's change survives
    assert pushed.count("status: done") == 1
    assert git(private, "status", "--porcelain") == ""


def test_reopen_gives_a_done_project_one_more_evolve_round(tmp_path):
    from opportunity_radar.cli import app
    from opportunity_radar.resume.paths import private_dir

    path = private_dir() / "projects.yaml"
    tern = Project(
        slug="tern", title="Tern", status="done", repo="TheAsianFish/tern", evolved_at=[11, 14]
    )
    save_projects([tern, Project(slug="idea", title="Idea")])
    assert "reopened" not in path.read_text()
    done = RepoState(exists=True, plan=PLAN.replace("[ ]", "[x]"))
    # Its last round added nothing at this size, and both rounds are spent.
    assert decide(replace(tern, status="building", evolved_at=[3, 3]), done, NOW).kind == "finish"

    runner = CliRunner()
    result = runner.invoke(
        app,
        ["projects", "reopen", "tern", "Ship a live demo", "--deadline", "2027-01-08", "--no-push"],
    )
    assert result.exit_code == 0, result.output
    assert "evolve round 3 of 3" in result.output
    reopened = load_projects(path)[0]
    assert reopened.status == "building" and reopened.reopened
    assert reopened.evolve_rounds == 3 and reopened.steer == ["Ship a live demo"]
    assert reopened.deadline == "2027-01-08"
    # The round runs even at a plan size an earlier round already saw.
    same_size = replace(reopened, evolved_at=[3, 3])
    stage = decide(same_size, done, NOW)
    assert stage.kind == "evolve" and "round 3 of 3" in stage.reason
    # Once started (the flag cleared), the bound holds again.
    assert decide(replace(same_size, evolved_at=[3, 3, 3], reopened=False), done, NOW).kind == (
        "finish"
    )

    # Refusals: an unbuilt project, an empty direction, a malformed deadline.
    assert runner.invoke(app, ["projects", "reopen", "idea", "x", "--no-push"]).exit_code == 1
    assert runner.invoke(app, ["projects", "reopen", "tern", "  ", "--no-push"]).exit_code == 1
    bad = ["projects", "reopen", "tern", "x", "--deadline", "soon", "--no-push"]
    assert runner.invoke(app, bad).exit_code == 1


def test_cli_step_clears_reopened_when_the_round_starts(tmp_path, monkeypatch):
    from opportunity_radar import cli_projects
    from opportunity_radar.cli import app
    from opportunity_radar.resume.paths import private_dir

    save_projects(
        [
            Project(
                slug="eddy",
                title="Eddy",
                status="building",
                autopilot=True,
                evolved_at=[3, 3],
                evolve_rounds=3,
                reopened=True,
            )
        ]
    )
    gh = FakeGh(plan=PLAN.replace("[ ]", "[x]"))
    monkeypatch.setattr("opportunity_radar.projects.builder.gh_cli", lambda token=None: gh)
    monkeypatch.setattr(cli_projects, "_candidate_summary", lambda: {})
    out = tmp_path / "context.json"
    result = CliRunner().invoke(app, ["projects", "step", "--out", str(out), "--no-push"])
    assert result.exit_code == 0, result.output
    assert json.loads(out.read_text())["stage"] == "evolve"
    eddy = load_projects(private_dir() / "projects.yaml")[0]
    assert eddy.evolved_at == [3, 3, 3] and not eddy.reopened


def test_todo_lists_each_projects_maintainer_moves():
    from opportunity_radar.cli import app
    from opportunity_radar.cli_projects import _maintainer_moves
    from opportunity_radar.resume.paths import private_dir

    listed = "**Status.** ok\n\n**Next (maintainer).**\n- Fill the file.\n- Tag v0.1.0.\n\n**His"
    assert _maintainer_moves(listed) == "Fill the file. Tag v0.1.0."
    assert _maintainer_moves("**Next.** Add the Kaggle keys.\n\n**His piece.**") == (
        "Add the Kaggle keys."
    )
    assert _maintainer_moves("no such section") == ""

    save_projects(
        [
            Project(slug="kiln", title="Kiln", status="building", repo="TheAsianFish/kiln"),
            Project(slug="idea", title="Idea"),
        ]
    )
    hub = private_dir() / "hub" / "projects"
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "kiln.md").write_text("**Next.** Add POPCORN_API_KEY.\n")
    result = CliRunner().invoke(app, ["projects", "todo"])
    assert result.exit_code == 0, result.output
    assert "Add POPCORN_API_KEY." in result.output and "idea" not in result.output
