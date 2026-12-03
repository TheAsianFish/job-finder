"""Replaying a project's resume-entry PR onto a main that moved (no network)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from opportunity_radar.projects.builder import find_project_entry, upsert_project
from opportunity_radar.resume.private_pr import rebase_entry_pr

REPO = "TheAsianFish/demo"
MASTER = """\\begin{document}
\\section{Projects}
\\resumeSubHeadingListStart
\\resumeProjectHeading
  {\\textbf{Live} $|$ \\href{https://github.com/TheAsianFish/live}{GitHub}}{}
\\resumeItemListStart
\\resumeItem{Live bullet one.}
\\resumeItem{Live bullet two.}
\\resumeItemListEnd
\\resumeSubHeadingListEnd
\\end{document}
"""


def entry(version: str) -> str:
    return (
        "\\resumeProjectHeading\n"
        f"  {{\\textbf{{Demo}} $|$ \\href{{https://github.com/{REPO}}}{{GitHub}}}}{{}}\n"
        "\\resumeItemListStart\n"
        f"  \\resumeItem{{Demo bullet one, {version}.}}\n"
        f"  \\resumeItem{{Demo bullet two, {version}.}}\n"
        "\\resumeItemListEnd\n"
    )


def run(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return out.stdout


def commit(repo: Path, files: dict[str, str], message: str) -> None:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", message)


@pytest.fixture()
def clone(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True, capture_output=True)
    run(work, "checkout", "-q", "-b", "main")
    commit(work, {"resume.tex": MASTER}, "master")
    run(work, "push", "-q", "origin", "main")
    # The builder's PR: one commit on main adding the reserve entry + a snapshot.
    run(work, "checkout", "-q", "-b", "projects/demo-bullets")
    commit(
        work,
        {
            "resume.tex": upsert_project(MASTER, entry("pr")),
            "projects/demo-RESULTS.md": "results\n",
        },
        "bullets",
    )
    run(work, "push", "-q", "origin", "projects/demo-bullets")
    run(work, "checkout", "-q", "main")
    return work


def move_main(work: Path, text: str) -> None:
    run(work, "checkout", "-q", "main")
    commit(work, {"resume.tex": text}, "refresh")
    run(work, "push", "-q", "origin", "main")


def test_a_pr_on_current_main_is_left_alone(clone: Path) -> None:
    assert rebase_entry_pr(clone, branch="projects/demo-bullets", project_repo=REPO) == (
        "current",
        [],
    )


def test_main_moving_elsewhere_does_not_trigger_a_rebuild(clone: Path) -> None:
    run(clone, "checkout", "-q", "main")
    commit(clone, {"hub/JOURNAL.md": "a journal entry\n"}, "journal")
    run(clone, "push", "-q", "origin", "main")
    assert rebase_entry_pr(clone, branch="projects/demo-bullets", project_repo=REPO) == (
        "current",
        [],
    )


def test_main_gaining_the_entry_makes_the_pr_replayable(clone: Path) -> None:
    # Patrick merges a refresh that already carries an older Demo entry.
    move_main(clone, upsert_project(MASTER, entry("refresh")))
    status, files = rebase_entry_pr(clone, branch="projects/demo-bullets", project_repo=REPO)
    assert status == "ready"
    assert files == ["projects/demo-RESULTS.md"]
    main_tex = run(clone, "show", "origin/main:resume.tex")
    pr_tex = run(clone, "show", "origin/projects/demo-bullets:resume.tex")
    replayed = upsert_project(main_tex, find_project_entry(pr_tex, REPO))
    assert replayed.count(f"github.com/{REPO}") == 1  # replaced, not duplicated
    assert "Demo bullet one, pr." in replayed


def test_hand_edits_outside_the_entry_are_never_overwritten(clone: Path) -> None:
    run(clone, "checkout", "-q", "projects/demo-bullets")
    tex = (clone / "resume.tex").read_text(encoding="utf-8")
    commit(clone, {"resume.tex": tex.replace("Live bullet one.", "Edited by hand.")}, "edit")
    run(clone, "push", "-q", "origin", "projects/demo-bullets")
    move_main(clone, MASTER.replace("\\end{document}", "% moved\n\\end{document}"))
    status, files = rebase_entry_pr(clone, branch="projects/demo-bullets", project_repo=REPO)
    assert status.startswith("skip: resume.tex on the branch has edits outside")
    assert files == []


def test_a_deleted_file_on_the_branch_is_not_replayed(clone: Path) -> None:
    run(clone, "checkout", "-q", "main")
    commit(clone, {"notes.md": "x\n"}, "notes")
    run(clone, "push", "-q", "origin", "main")
    run(clone, "checkout", "-q", "projects/demo-bullets")
    run(clone, "merge", "-q", "--no-edit", "origin/main")
    run(clone, "rm", "-q", "notes.md")
    run(clone, "commit", "-q", "-m", "drop notes")
    run(clone, "push", "-q", "origin", "projects/demo-bullets")
    move_main(clone, upsert_project(MASTER, entry("refresh")))
    status, _ = rebase_entry_pr(clone, branch="projects/demo-bullets", project_repo=REPO)
    assert status.startswith("skip: the branch d notes.md")


def test_a_shallow_ci_checkout_is_deepened_to_find_the_base(clone: Path, tmp_path: Path) -> None:
    move_main(clone, upsert_project(MASTER, entry("refresh")))
    remote = clone.parent / "remote.git"
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{remote}", str(shallow)],
        check=True, capture_output=True,
    )  # fmt: skip
    status, files = rebase_entry_pr(shallow, branch="projects/demo-bullets", project_repo=REPO)
    assert status == "ready"
    assert files == ["projects/demo-RESULTS.md"]
