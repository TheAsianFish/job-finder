"""Self-repair for failing and silent sources.

When a company's source keeps failing (stale board token, ATS migration) or
keeps "succeeding" with zero jobs (an auto/JSON-LD fallback that finds
nothing on a JS-rendered careers page), re-run ATS discovery against its
domain and, if a concrete adapter+token is found AND validates with real
jobs, update the company registry in place. Sources that cannot be
repaired are reported, never silently disabled.

The registry written is the one the settings were loaded from: the local
``config/companies.yaml`` when it exists, otherwise the committed
``config/companies.example.yaml`` that cloud scans read (AD-54). The cloud
repair workflow (``.github/workflows/repair.yml``) runs this against the live
cloud database and opens a pull request with the patched example registry.

The patch is surgical: only the repaired entry's ``adapter``,
``adapter_config`` and ``notes`` lines change, so a repair PR's diff is a few
lines instead of a reformatted 3,000-line file.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import structlog
import yaml

from opportunity_radar.adapters.base import AdapterContext
from opportunity_radar.adapters.filters import PREFILTERING_ADAPTERS
from opportunity_radar.config import config_dir, get_settings, load_settings
from opportunity_radar.db import repositories as repo
from opportunity_radar.db.engine import session_scope
from opportunity_radar.discovery.career_links import discover
from opportunity_radar.discovery.source_validator import validate_company

logger = structlog.get_logger(__name__)

_ADAPTER_CONFIG_KEYS = {
    "greenhouse": "board_token",
    "lever": "site",
    "ashby": "job_board_name",
}

Outcome = Literal["repaired", "needs_attention", "empty", "recovered"]


@dataclass
class RepairEntry:
    """What happened to one failing or silent source."""

    company_id: str
    name: str
    tier: str
    kind: Literal["failing", "silent"]
    outcome: Outcome
    detail: str
    consecutive_failures: int = 0
    last_error: str | None = None
    last_success_at: datetime | None = None
    old_adapter: str | None = None
    old_config: dict[str, Any] = field(default_factory=dict)
    new_adapter: str | None = None
    new_config: dict[str, Any] = field(default_factory=dict)
    job_count: int | None = None


@dataclass
class RepairResult:
    repaired: list[str] = field(default_factory=list)
    unrepairable: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)
    entries: list[RepairEntry] = field(default_factory=list)
    registry_path: Path | None = None

    def _add(self, entry: RepairEntry) -> None:
        self.entries.append(entry)
        self.details.append(f"{entry.company_id}: {entry.detail}")
        if entry.outcome == "repaired":
            self.repaired.append(entry.company_id)
        else:
            self.unrepairable.append(entry.company_id)

    @property
    def needs_attention(self) -> list[RepairEntry]:
        return [e for e in self.entries if e.outcome == "needs_attention"]


def default_registry_path() -> Path | None:
    """The registry file settings load from (local copy first, then example)."""
    cfg = config_dir()
    for candidate in (cfg / "companies.yaml", cfg / "companies.example.yaml"):
        if candidate.exists():
            return candidate
    return None


async def repair_failing_sources(
    ctx: AdapterContext,
    min_failures: int = 3,
    db_url: str | None = None,
    registry_path: Path | None = None,
) -> RepairResult:
    result = RepairResult()
    path = registry_path or default_registry_path()
    result.registry_path = path
    settings = get_settings()
    companies_by_id = {c.id: c for c in settings.companies}

    with session_scope(db_url) as session:
        candidates: list[tuple[str, Literal["failing", "silent"], int, str | None, Any]] = []
        for state in repo.list_source_states(session):
            company = companies_by_id.get(state.company_id)
            if company is None or not company.enabled:
                continue
            if state.consecutive_failures >= min_failures:
                kind: Literal["failing", "silent"] = "failing"
            elif (
                state.last_success_at is not None
                and state.last_job_count == 0
                and company.adapter not in PREFILTERING_ADAPTERS
            ):
                kind = "silent"
            else:
                continue
            candidates.append(
                (
                    state.company_id,
                    kind,
                    state.consecutive_failures,
                    state.last_error,
                    state.last_success_at,
                )
            )

    for company_id, kind, failures, last_error, last_success in sorted(candidates):
        company = companies_by_id[company_id]

        def entry(
            outcome: Outcome,
            detail: str,
            _company: Any = company,
            _kind: Literal["failing", "silent"] = kind,
            _failures: int = failures,
            _error: str | None = last_error,
            _success: datetime | None = last_success,
            **extra: Any,
        ) -> RepairEntry:
            return RepairEntry(
                company_id=_company.id,
                name=_company.name,
                tier=_company.tier,
                kind=_kind,
                outcome=outcome,
                detail=detail,
                consecutive_failures=_failures,
                last_error=_error,
                last_success_at=_success,
                old_adapter=_company.adapter,
                old_config=dict(_company.adapter_config),
                **extra,
            )

        if not company.domain:
            result._add(entry("needs_attention", "no domain configured, cannot rediscover"))
            continue
        try:
            found = await discover(
                company.domain, ctx, company_id=company.id, company_name=company.name
            )
        except Exception as exc:
            result._add(entry("needs_attention", f"discovery failed ({exc})"))
            continue

        fingerprint = found.fingerprint
        config_key = _ADAPTER_CONFIG_KEYS.get(fingerprint.adapter) if fingerprint else None
        if not fingerprint or not config_key or config_key not in fingerprint.config:
            result._add(
                entry(
                    "needs_attention",
                    "no usable ATS fingerprint found — needs manual adapter work",
                )
            )
            continue

        # Trial-run the candidate before touching config. A candidate equal
        # to the current config is not a repair (the board really is empty,
        # or the outage is on the ATS side).
        candidate = company.model_copy(deep=True)
        candidate.adapter = fingerprint.adapter
        candidate.adapter_config = dict(fingerprint.config)
        if candidate.adapter == company.adapter and candidate.adapter_config == dict(
            company.adapter_config
        ):
            if kind == "silent":
                result._add(
                    entry(
                        "empty",
                        f"discovery re-found the current {fingerprint.adapter} config — "
                        "board appears genuinely empty",
                    )
                )
                continue
            # The failure count may predate a fix or a transient outage: the
            # current config is only "still failing" if it fails right now.
            current = await validate_company(company, ctx)
            if current.ok:
                result._add(
                    entry(
                        "recovered",
                        f"current {fingerprint.adapter} config works now "
                        f"({current.job_count or 0} jobs); the failures are stale",
                        job_count=current.job_count,
                    )
                )
            else:
                result._add(
                    entry(
                        "needs_attention",
                        f"discovery re-found the current {fingerprint.adapter} config and it "
                        f"still fails ({current.detail})",
                    )
                )
            continue
        validation = await validate_company(candidate, ctx)
        if not validation.ok or not validation.job_count:
            result._add(
                entry(
                    "needs_attention",
                    f"candidate {fingerprint.adapter} config did not validate "
                    f"({validation.detail})",
                )
            )
            continue

        note = (
            f"Auto-repaired {datetime.now(UTC):%Y-%m-%d} by `companies repair`: "
            f"{company.adapter} {dict(company.adapter_config)} -> "
            f"{fingerprint.adapter} {dict(fingerprint.config)} "
            f"({validation.job_count} jobs at validation)."
        )
        if path is None or not _patch_registry(
            path, company_id, fingerprint.adapter, dict(fingerprint.config), note
        ):
            result._add(
                entry(
                    "needs_attention",
                    f"found {fingerprint.adapter} {fingerprint.config} "
                    f"({validation.job_count} jobs) but could not write the registry",
                )
            )
            continue
        result._add(
            entry(
                "repaired",
                f"repointed to {fingerprint.adapter} "
                f"({fingerprint.config}) — {validation.job_count} jobs",
                new_adapter=fingerprint.adapter,
                new_config=dict(fingerprint.config),
                job_count=validation.job_count,
            )
        )
        logger.info(
            "source_repaired",
            company_id=company_id,
            adapter=fingerprint.adapter,
            jobs=validation.job_count,
            registry=str(path),
        )

    if result.repaired:
        load_settings(reload=True)
    return result


# Top-level keys of one registry entry that a repair rewrites.
_REPLACED_KEYS = ("adapter", "adapter_config", "notes")


def patch_registry_text(
    text: str, company_id: str, adapter: str, adapter_config: dict[str, Any], note: str
) -> str:
    """Return ``text`` with one entry's adapter, config and note replaced.

    Every other byte of the file is kept. Raises ``ValueError`` when the
    entry is missing or the result would not parse back to the same registry
    with only that entry changed.
    """
    lines = text.splitlines(keepends=True)
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if line.rstrip("\r\n").removeprefix("- ").strip() == f"id: {company_id}"
            and line.startswith("- ")
        ),
        None,
    )
    if start is None:
        raise ValueError(f"{company_id!r} not found in registry")
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i].startswith("- ") or (lines[i].strip() and not lines[i].startswith(" "))
        ),
        len(lines),
    )

    # Blank lines between entries stay where they are.
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1

    kept: list[str] = [lines[start]]
    insert_at: int | None = None
    skipping = False
    for line in lines[start + 1 : end]:
        key = _top_key(line)
        if key is not None:
            skipping = key in _REPLACED_KEYS
            if skipping and insert_at is None:
                insert_at = len(kept)
            if skipping:
                continue
        elif skipping and (line.startswith("   ") or not line.strip()):
            continue  # continuation of a replaced value (nested map or folded text)
        else:
            skipping = False
        kept.append(line)
    block = yaml.safe_dump(
        {"adapter": adapter, "adapter_config": adapter_config, "notes": note},
        sort_keys=False,
        allow_unicode=True,
        width=100,
    )
    new_lines = [f"  {line}\n" for line in block.splitlines()]
    position = insert_at if insert_at is not None else len(kept)
    patched = "".join(lines[:start] + kept[:position] + new_lines + kept[position:] + lines[end:])

    before = yaml.safe_load(text) or {}
    after = yaml.safe_load(patched) or {}
    expected = [dict(e) for e in before.get("companies", [])]
    for e in expected:
        if e.get("id") == company_id:
            e["adapter"] = adapter
            e["adapter_config"] = adapter_config
            e["notes"] = note
    rest_after = {k: v for k, v in after.items() if k != "companies"}
    rest_before = {k: v for k, v in before.items() if k != "companies"}
    if rest_after != rest_before or after.get("companies", []) != expected:
        raise ValueError(f"patching {company_id!r} would change other registry content")
    return patched


def _top_key(line: str) -> str | None:
    """The key of a two-space-indented ``key:`` line inside an entry, else None."""
    if not line.startswith("  ") or line.startswith("   ") or line.startswith("  -"):
        return None
    head = line.strip().split(":", 1)
    return head[0] if len(head) == 2 else None


def _patch_registry(
    path: Path, company_id: str, adapter: str, adapter_config: dict[str, Any], note: str
) -> bool:
    if not path.exists():
        logger.warning("repair_no_registry_file", path=str(path))
        return False
    try:
        patched = patch_registry_text(
            path.read_text(encoding="utf-8"), company_id, adapter, adapter_config, note
        )
    except ValueError as exc:
        logger.error("repair_patch_failed", company_id=company_id, error=str(exc))
        return False
    path.write_text(patched, encoding="utf-8")
    return True


def render_repair_report(result: RepairResult, min_failures: int) -> str:
    """Markdown summary for a pull request body, a job summary or Discord.

    Only company ids, adapters, board tokens and error classes appear: all of
    it public registry data, safe for this public repo's logs.
    """
    lines = [
        "## Source repair",
        "",
        f"Sources with {min_failures}+ consecutive failures, or succeeding with 0 jobs, "
        "were re-discovered from their domains. A candidate was accepted only when it "
        "validated with real jobs.",
        "",
    ]
    repaired = [e for e in result.entries if e.outcome == "repaired"]
    attention = result.needs_attention
    empty = [e for e in result.entries if e.outcome == "empty"]
    if repaired:
        lines += [
            "### Repaired",
            "",
            "| Company | Tier | Was | Now | Jobs |",
            "|---|---|---|---|---|",
        ]
        for e in repaired:
            lines.append(
                f"| {e.company_id} | {e.tier} | {e.old_adapter} `{_cfg(e.old_config)}` "
                f"| {e.new_adapter} `{_cfg(e.new_config)}` | {e.job_count} |"
            )
        lines.append("")
    if attention:
        lines += [
            "### Needs attention (not changed)",
            "",
            "| Company | Tier | Kind | Failures | Last success | Why |",
            "|---|---|---|---|---|---|",
        ]
        for e in attention:
            last = f"{e.last_success_at:%Y-%m-%d}" if e.last_success_at else "never"
            why = e.detail
            if e.last_error:
                why += f"; last error: {_short(e.last_error)}"
            lines.append(
                f"| {e.company_id} | {e.tier} | {e.kind} | {e.consecutive_failures} "
                f"| {last} | {_escape(why)} |"
            )
        lines += [
            "",
            "Fix by hand (`companies discover <domain>`) or disable with a dated reason "
            "in `config/companies.example.yaml`; never scrape around a missing API.",
            "",
        ]
    recovered = [e for e in result.entries if e.outcome == "recovered"]
    if recovered:
        lines.append(
            "Recovered (current config works now; failures predate a fix or an outage): "
            + ", ".join(e.company_id for e in recovered)
            + "."
        )
        lines.append("")
    if empty:
        lines.append(
            "Empty boards (current config re-found, 0 jobs): "
            + ", ".join(e.company_id for e in empty)
            + "."
        )
        lines.append("")
    if not result.entries:
        lines.append("No failing or silent sources.")
    return "\n".join(lines).rstrip() + "\n"


def _cfg(config: dict[str, Any]) -> str:
    return ", ".join(f"{k}={v}" for k, v in config.items()) or "-"


def _short(text: str, limit: int = 90) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"


def _escape(text: str) -> str:
    return text.replace("|", "\\|")
