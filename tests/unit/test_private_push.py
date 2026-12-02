"""commit_and_push never leaves the private repo mid-rebase."""

from __future__ import annotations

import subprocess
from pathlib import Path

from opportunity_radar.resume.ledger import commit_and_push


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _clone(remote: Path, dest: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(remote), str(dest)], check=True)
    _git(dest, "config", "user.name", "t")
    _git(dest, "config", "user.email", "t@example.com")
    return dest


def test_conflicting_remote_edit_aborts_the_rebase(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    seed = _clone(remote, tmp_path / "seed")
    (seed / "projects.yaml").write_text("steer: a\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "seed")
    _git(seed, "push", "-q", "origin", "HEAD:main")

    mine = _clone(remote, tmp_path / "mine")
    other = _clone(remote, tmp_path / "other")
    (other / "projects.yaml").write_text("steer: builder\n")
    _git(other, "commit", "-qam", "builder")
    _git(other, "push", "-q")

    (mine / "projects.yaml").write_text("steer: patrick\n")
    status = commit_and_push(mine, "projects: steer")

    assert status.startswith("push failed: the remote changed the same lines")
    assert not (mine / ".git" / "rebase-merge").exists()
    assert not (mine / ".git" / "rebase-apply").exists()
    assert (mine / "projects.yaml").read_text() == "steer: patrick\n"


def test_non_conflicting_remote_edit_is_rebased_and_pushed(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    seed = _clone(remote, tmp_path / "seed")
    (seed / "a.txt").write_text("a\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "seed")
    _git(seed, "push", "-q", "origin", "HEAD:main")

    mine = _clone(remote, tmp_path / "mine")
    other = _clone(remote, tmp_path / "other")
    (other / "b.txt").write_text("b\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-qm", "other")
    _git(other, "push", "-q")

    (mine / "c.txt").write_text("c\n")
    assert commit_and_push(mine, "mine") == "committed and pushed"


def test_pull_latest_brings_a_stale_clone_up_to_date(tmp_path):
    from opportunity_radar.resume.ledger import pull_latest

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    seed = _clone(remote, tmp_path / "seed")
    (seed / "projects.yaml").write_text("steer: a\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "seed")
    _git(seed, "push", "-q", "origin", "HEAD:main")

    stale = _clone(remote, tmp_path / "stale")
    (seed / "projects.yaml").write_text("steer: builder\n")
    _git(seed, "commit", "-qam", "builder")
    _git(seed, "push", "-q", "origin", "HEAD:main")

    assert pull_latest(stale) == ""
    assert (stale / "projects.yaml").read_text() == "steer: builder\n"
    assert pull_latest(tmp_path / "not-a-repo") == ""
