"""The registry patch a repair writes: one entry changes, every other byte stays."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from opportunity_radar.discovery.repair import (
    RepairEntry,
    RepairResult,
    patch_registry_text,
    render_repair_report,
)

REGISTRY = """\
# Header comment kept verbatim.

companies:
- id: acme
  name: Acme
  domain: acme.com
  tier: core
  adapter: lever
  adapter_config:
    site: acme-old
  tags:
  - fintech
  notes: 'A long note that a previous writer folded across two lines because it ran
    past the width limit.'
- id: beta
  name: Beta
  tier: broad
  adapter: greenhouse
  adapter_config:
    board_token: beta
  notes: Kept exactly as it is — with an em dash and a long line that a full re-dump would fold.
- id: gamma
  name: Gamma
  tier: broad
"""


def _changed_lines(before: str, after: str) -> set[str]:
    return set(before.splitlines()) ^ set(after.splitlines())


def test_only_the_target_entry_changes() -> None:
    out = patch_registry_text(REGISTRY, "acme", "ashby", {"job_board_name": "acme"}, "fixed")
    data = yaml.safe_load(out)
    acme, beta, gamma = data["companies"]
    assert acme["adapter"] == "ashby"
    assert acme["adapter_config"] == {"job_board_name": "acme"}
    assert acme["notes"] == "fixed"
    assert acme["tags"] == ["fintech"]  # unrelated keys survive
    assert beta == yaml.safe_load(REGISTRY)["companies"][1]
    assert gamma == {"id": "gamma", "name": "Gamma", "tier": "broad"}
    assert out.startswith("# Header comment kept verbatim.\n\ncompanies:\n")
    # beta's long line is untouched (a full yaml re-dump would have folded it)
    assert "  notes: Kept exactly as it is — with an em dash" in out
    changed = _changed_lines(REGISTRY, out)
    assert all(
        "acme" in line or "note" in line or "limit" in line or "adapter" in line for line in changed
    ), changed


def test_entry_without_adapter_keys_gets_them_appended() -> None:
    out = patch_registry_text(REGISTRY, "gamma", "greenhouse", {"board_token": "gamma"}, "n")
    gamma = yaml.safe_load(out)["companies"][2]
    assert gamma["adapter"] == "greenhouse"
    assert gamma["adapter_config"] == {"board_token": "gamma"}
    assert out.startswith(REGISTRY.rsplit("- id: gamma", 1)[0])


def test_missing_id_is_refused() -> None:
    with pytest.raises(ValueError, match="not found"):
        patch_registry_text(REGISTRY, "nope", "lever", {"site": "x"}, "n")


def test_id_prefix_does_not_match_a_longer_id() -> None:
    with pytest.raises(ValueError, match="not found"):
        patch_registry_text(REGISTRY, "acm", "lever", {"site": "x"}, "n")


def test_the_committed_registry_patches_cleanly() -> None:
    """One entry per adapter (nested configs, folded notes), plus the first and last."""
    path = Path(__file__).parents[2] / "config" / "companies.example.yaml"
    text = path.read_text(encoding="utf-8")
    entries = yaml.safe_load(text)["companies"]
    sample = {entries[0]["id"], entries[-1]["id"]}
    sample |= {
        next(e["id"] for e in entries if e["adapter"] == a) for a in {e["adapter"] for e in entries}
    }
    sample |= {
        next(
            e["id"]
            for e in entries
            if "\n" in str(e.get("notes", "")) or len(str(e.get("notes", ""))) > 100
        )
    }
    for company_id in sorted(sample):
        # patch_registry_text itself verifies nothing else changed
        patch_registry_text(text, company_id, "greenhouse", {"board_token": "t"}, "note")


def test_report_lists_repairs_and_attention_without_secrets() -> None:
    result = RepairResult()
    result._add(
        RepairEntry(
            company_id="acme",
            name="Acme",
            tier="core",
            kind="failing",
            outcome="repaired",
            detail="repointed",
            consecutive_failures=5,
            old_adapter="lever",
            old_config={"site": "acme-old"},
            new_adapter="ashby",
            new_config={"job_board_name": "acme"},
            job_count=12,
        )
    )
    result._add(
        RepairEntry(
            company_id="beta",
            name="Beta",
            tier="broad",
            kind="failing",
            outcome="needs_attention",
            detail="no usable ATS fingerprint | found",
            consecutive_failures=9,
            last_error="HTTP 404\nNot Found",
            last_success_at=datetime(2026, 11, 20, tzinfo=UTC),
        )
    )
    result._add(
        RepairEntry(
            company_id="gamma",
            name="Gamma",
            tier="broad",
            kind="silent",
            outcome="empty",
            detail="board appears genuinely empty",
        )
    )
    report = render_repair_report(result, 3)
    assert "| acme | core | lever `site=acme-old` | ashby `job_board_name=acme` | 12 |" in report
    assert "| beta | broad | failing | 9 | 2026-11-20 |" in report
    assert "no usable ATS fingerprint \\| found; last error: HTTP 404 Not Found" in report
    assert "Empty boards (current config re-found, 0 jobs): gamma." in report
    assert result.repaired == ["acme"]
    assert result.unrepairable == ["beta", "gamma"]
    assert [e.company_id for e in result.needs_attention] == ["beta"]


def test_report_when_nothing_is_failing() -> None:
    assert "No failing or silent sources." in render_repair_report(RepairResult(), 3)
