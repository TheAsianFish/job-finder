"""Open a pull request against the private career repo without touching main.

Used for everything that needs Patrick's explicit approval before it can
influence a resume: bullet proposals (AD-31) and finished portfolio projects
(AD-32). Work happens in a temporary worktree branched from origin/main, so
the local clone's working tree (and any uncommitted scan output) is never
disturbed. Pushing uses the clone's own credentials (deploy key in CI); the
PR is created with `gh` and a token (CAREER_GH_TOKEN / GH_TOKEN) or gh's own
login locally.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

GIT_AUTHOR = ("TheAsianFish", "jmchung2006@gmail.com")


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )


def repo_slug(repo: Path) -> str | None:
    url = git(repo, "remote", "get-url", "origin").stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", url)
    return match.group(1) if match else None


def gh_token(explicit: str | None = None) -> str | None:
    return explicit or os.environ.get("CAREER_GH_TOKEN") or os.environ.get("GH_TOKEN")


def open_private_pr(
    repo: Path,
    *,
    branch: str,
    title: str,
    body: str,
    message: str,
    write: Callable[[Path], None],
    token: str | None = None,
) -> str:
    """Branch from origin/main, let `write` edit the worktree, commit as
    TheAsianFish, push, open the PR. Returns its URL; raises RuntimeError
    with a short reason on any failure."""
    gh = shutil.which("gh")
    if gh is None or not (repo / ".git").exists():
        raise RuntimeError("gh CLI or the private git repo is not available")
    slug = repo_slug(repo)
    if slug is None:
        raise RuntimeError("private repo has no GitHub remote")
    fetch = git(repo, "fetch", "-q", "origin", "main")
    if fetch.returncode != 0:
        raise RuntimeError(f"fetch failed: {fetch.stderr.strip()[:150]}")
    with tempfile.TemporaryDirectory(prefix="private-pr-") as tmp:
        work = Path(tmp) / "wt"
        added = git(repo, "worktree", "add", "-q", "-B", branch, str(work), "origin/main")
        if added.returncode != 0:
            raise RuntimeError(f"worktree failed: {added.stderr.strip()[:150]}")
        try:
            write(work)
            git(work, "add", "-A")
            name, email = GIT_AUTHOR
            commit = git(
                work, "-c", f"user.name={name}", "-c", f"user.email={email}",
                "commit", "-q", "-m", message,
            )  # fmt: skip
            if commit.returncode != 0:
                raise RuntimeError(f"commit failed: {commit.stderr.strip()[:150]}")
            push = git(work, "push", "-q", "-f", "origin", f"HEAD:refs/heads/{branch}")
            if push.returncode != 0:
                raise RuntimeError(f"push failed: {push.stderr.strip()[:150]}")
        finally:
            git(repo, "worktree", "remove", "--force", str(work))
            git(repo, "branch", "-D", branch)
    env = dict(os.environ)
    token = gh_token(token)
    if token:
        env["GH_TOKEN"] = token
    created = subprocess.run(
        [gh, "pr", "create", "--repo", slug, "--base", "main", "--head", branch,
         "--title", title[:120], "--body", body],
        capture_output=True, text=True, check=False, env=env,
    )  # fmt: skip
    if created.returncode != 0 and "already exists" in created.stderr:
        # A fixed branch (a project's bullets PR) was force-pushed above: the
        # open PR now shows the new version, so refresh its text and reuse it.
        edited = subprocess.run(
            [gh, "pr", "edit", branch, "--repo", slug, "--title", title[:120], "--body", body],
            capture_output=True, text=True, check=False, env=env,
        )  # fmt: skip
        if edited.returncode == 0:
            viewed = subprocess.run(
                [gh, "pr", "view", branch, "--repo", slug, "--json", "url", "--jq", ".url"],
                capture_output=True, text=True, check=False, env=env,
            )  # fmt: skip
            if viewed.returncode == 0 and viewed.stdout.strip():
                return viewed.stdout.strip()
    if created.returncode != 0:
        raise RuntimeError(f"gh pr create failed: {created.stderr.strip()[:150]}")
    return created.stdout.strip().splitlines()[-1]


def rebase_entry_pr(repo: Path, *, branch: str, project_repo: str) -> tuple[str, list[str]]:
    """Plan to replay one project's resume-entry PR onto the current main.

    A project's bullets PR (``projects/<slug>-bullets``) is cut from main when
    the builder writes it. If main's resume.tex moves afterwards (Patrick
    merges a refresh), the PR conflicts, or merges cleanly while adding a
    second copy of an entry main already has. The PR's content is
    mechanical: one entry upserted into resume.tex plus snapshot files. So it
    can be rebuilt on the new main exactly.

    Returns ``(status, files)``: ``current`` (based on main, or main has not
    touched any file the PR writes),
    ``ready`` (``files`` changed besides resume.tex, to replay), or
    ``skip: <reason>`` when the branch holds edits outside its entry (a
    person's hand edits are never overwritten).
    """
    from opportunity_radar.projects.builder import find_project_entry, upsert_project

    # Explicit refspecs: a CI checkout is single-branch, where a bare branch
    # name would land only in FETCH_HEAD, never in origin/<branch>.
    refspecs = (
        "+refs/heads/main:refs/remotes/origin/main",
        f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
    )
    fetch = git(repo, "fetch", "-q", "origin", *refspecs)
    if fetch.returncode != 0:
        return f"skip: fetch failed ({fetch.stderr.strip()[:100]})", []
    head = f"origin/{branch}"
    main_sha = git(repo, "rev-parse", "origin/main").stdout.strip()
    base = git(repo, "merge-base", "origin/main", head).stdout.strip()
    if not base and git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
        # CI checks the private repo out at depth 1: fetch enough history to
        # see where the branch left main.
        git(repo, "fetch", "-q", "--deepen=200", "origin", *refspecs)
        base = git(repo, "merge-base", "origin/main", head).stdout.strip()
        if not base:
            git(repo, "fetch", "-q", "--unshallow", "origin", *refspecs)
            base = git(repo, "merge-base", "origin/main", head).stdout.strip()
    if not base:
        return "skip: no merge base with main", []
    if base == main_sha:
        return "current", []
    # Main moves on every journal push; only a change to a file this PR also
    # writes can make it conflict or duplicate. Anything else merges cleanly.
    touched = git(repo, "diff", "--name-only", base, head).stdout.split()
    moved = git(repo, "diff", "--name-only", base, "origin/main", "--", *touched).stdout.split()
    if not touched or not moved:
        return "current", []
    branch_tex = git(repo, "show", f"{head}:resume.tex").stdout
    base_tex = git(repo, "show", f"{base}:resume.tex").stdout
    block = find_project_entry(branch_tex, project_repo)
    if not block:
        return "skip: the branch has no entry for this project", []
    if upsert_project(base_tex, block) != branch_tex:
        return "skip: resume.tex on the branch has edits outside the project's entry", []
    changed = git(repo, "diff", "--name-status", base, head).stdout.splitlines()
    files: list[str] = []
    for row in changed:
        status, _, name = row.partition("\t")
        if name == "resume.tex":
            continue
        if not status.startswith(("A", "M")):
            return f"skip: the branch {status.lower()} {name}; replay it by hand", []
        files.append(name)
    return "ready", files


def replay_entry_pr(
    repo: Path, *, branch: str, project_repo: str, title: str, body: str,
    token: str | None = None,
) -> str:  # fmt: skip
    """Rebuild ``branch`` on main via :func:`rebase_entry_pr`'s plan.

    Returns the outcome (``current``, ``rebased <url>`` or ``skip: ...``).
    Never raises for an expected skip; RuntimeError from the push/PR step
    propagates as in :func:`open_private_pr`.
    """
    from opportunity_radar.projects.builder import find_project_entry, upsert_project

    status, files = rebase_entry_pr(repo, branch=branch, project_repo=project_repo)
    if status != "ready":
        return status
    head = f"origin/{branch}"
    block = find_project_entry(git(repo, "show", f"{head}:resume.tex").stdout, project_repo)
    contents = {name: git(repo, "show", f"{head}:{name}").stdout for name in files}

    def write(work: Path) -> None:
        source = work / "resume.tex"
        source.write_text(
            upsert_project(source.read_text(encoding="utf-8"), block), encoding="utf-8"
        )
        for name, text in contents.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(text, encoding="utf-8")

    url = open_private_pr(
        repo, branch=branch, title=title, body=body,
        message=f"Rebase the {project_repo.split('/')[-1]} resume entry onto main",
        write=write, token=token,
    )  # fmt: skip
    return f"rebased {url}"
