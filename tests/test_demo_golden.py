"""Demo golden lock — short-ship-cost.

The deployed dashboard renders committed JSON in web/public/data/. This locks the
cost JSON content (canonical-serialized SHA-256, stable across line endings) so
the client-mode conversion — purely additive (a new client_mode.py; nothing here
regenerates the JSON) — cannot drift the published site or its numbers.

If a SHA moves, STOP: a demo golden moved. Do not re-baseline without a logged
approval.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "web" / "public" / "data"
sys.path.insert(0, str(ROOT / "scripts"))
import check_published_data as published  # noqa: E402

NAMES = ("buffer_scenarios", "cost_by_month", "cost_by_retailer", "cost_by_sku",
         "cost_summary", "meta", "orders_by_month", "validation")


def test_all_eight_files_are_locked():
    assert sorted(published.LOCKED) == [f"{n}.json" for n in NAMES]


@pytest.mark.parametrize("name", NAMES)
def test_demo_json_content_unchanged(name):
    digest = published.digest(DATA / f"{name}.json")
    golden = published.LOCKED[f"{name}.json"]
    assert digest == golden, (
        f"{name}.json content changed (sha256 {digest} != golden {golden}). "
        "A demo golden moved — STOP and report before re-baselining."
    )


def test_forgone_revenue_headline_is_pinned():
    summary = json.loads((DATA / "cost_summary.json").read_text(encoding="utf-8"))
    by_dim = {row["dimension"]: row for row in summary}
    assert by_dim["forgone_revenue"]["total_cost"] == 523326.17


@pytest.fixture
def public(tmp_path):
    copy = tmp_path / "public"
    shutil.copytree(DATA.parent, copy)
    return copy


def test_publish_check_passes_on_the_committed_files():
    assert published.problems() == []


@pytest.mark.parametrize("name", NAMES)
def test_publish_check_names_a_file_with_one_digit_changed(public, name):
    path = public / "data" / f"{name}.json"
    text = path.read_text(encoding="utf-8")
    at = max(i for i, c in enumerate(text) if c.isdigit())
    path.write_text(text[:at] + str((int(text[at]) + 1) % 10) + text[at + 1:], encoding="utf-8")
    assert published.problems(public) == [f"data/{name}.json: changed"]


@pytest.mark.parametrize("where", ["data/clients.json", "data/acme/summary.html", "short-ship-by-retailer.csv"])
def test_publish_check_refuses_a_file_that_is_not_the_demo(public, where):
    path = public / where
    path.parent.mkdir(exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    found = published.problems(public)
    assert len(found) == 1 and found[0].startswith(where)


def test_publish_check_notices_a_missing_file(public):
    (public / "data" / "meta.json").unlink()
    assert published.problems(public) == ["data/meta.json: missing"]
