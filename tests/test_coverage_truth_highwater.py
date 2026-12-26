from __future__ import annotations

import json
import runpy
from pathlib import Path


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def base_inventory() -> dict:
    return {
        "date_local": "2026-05-30",
        "matches": [
            {
                "match_key": "soccer|alpha|beta|2026-05-30",
                "kickoff_utc": "2026-05-30T18:00:00+00:00",
                "league_name": "Test League",
                "home_team": "Alpha FC",
                "away_team": "Beta FC",
                "coverage": {"odds": True, "context": True},
                "price_confirmation_sources_count": 2,
                "source_ids": {"odds_api_io": "1001", "sstats": "1002"},
                "books": ["Unibet", "Bet365"],
                "odds_sources": ["odds_api_io"],
                "context_sources": ["sstats"],
            }
        ],
        "counts": {},
    }


def run_truth(tmp_path: Path) -> dict:
    cwd = Path.cwd()
    try:
        import os
        os.chdir(tmp_path)
        runpy.run_path(str(cwd / "scripts" / "build_day_inventory_coverage_truth.py"), run_name="__main__")
    except SystemExit as exc:
        assert exc.code in (0, None)
    finally:
        import os
        os.chdir(cwd)
    return json.loads((tmp_path / ".data/exports/latest-day-inventory-coverage-truth.json").read_text(encoding="utf-8"))


def test_unscoped_progressive_sources_do_not_become_current_evidence(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", "2026-05-30")
    write_json(tmp_path / ".data/day_inventory/2026-05-30.json", base_inventory())
    write_json(tmp_path / ".data/exports/latest-context-source-index.json", {
        "by_match": {"soccer|alpha|beta|2026-05-30": ["highlightly"]}
    })
    write_json(tmp_path / ".data/day_inventory/progressive_coverage_state.json", {
        "date_local": "2026-05-30",
        "matches": {
            "soccer|alpha|beta|2026-05-30": {
                "odds_sources": ["odds_api_io", "bzzoiro"],
                "context_sources": ["sstats", "bzzoiro"],
            }
        },
    })

    report = run_truth(tmp_path)
    assert report["counts"]["matches_with_2plus_odds_sources"] == 0
    assert report["counts"]["matches_with_2plus_context_sources"] == 0
    assert report["rows"][0]["odds_sources"] == ["odds_api_io"]
    assert report["rows"][0]["context_sources"] == ["sstats"]
    assert json.loads((tmp_path / ".data/day_inventory/2026-05-30.json").read_text()) == base_inventory()


def test_fresh_coverage_can_drop_without_overwriting_historical_sidecar(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", "2026-05-30")
    inv = base_inventory()
    inv["matches"][0]["context_sources"] = ["sstats", "bzzoiro"]
    write_json(tmp_path / ".data/day_inventory/2026-05-30.json", inv)
    write_json(tmp_path / ".data/day_inventory/progressive_coverage_state.json", {
        "date_local": "2026-05-30",
        "matches": {
            "soccer|alpha|beta|2026-05-30": {
                "odds_sources": ["odds_api_io", "bzzoiro"],
                "context_sources": ["sstats", "bzzoiro"],
            }
        },
    })
    first = run_truth(tmp_path)
    assert first["counts"]["matches_with_2plus_context_sources"] == 1

    # Simulate a later zero/fresh-snapshot run that loses current context evidence.
    inv2 = base_inventory()
    inv2["matches"][0]["coverage"] = {"odds": True, "context": False}
    inv2["matches"][0]["context_sources"] = []
    write_json(tmp_path / ".data/day_inventory/2026-05-30.json", inv2)
    write_json(tmp_path / ".data/day_inventory/progressive_coverage_state.json", {
        "date_local": "2026-05-30", "matches": {}
    })
    second = run_truth(tmp_path)
    assert second["counts"]["matches_with_context"] == 0
    assert second["counts"]["matches_with_2plus_context_sources"] == 0
    assert second["counts"]["matches_ready_for_model"] == 0


def test_coverage_report_does_not_restore_stale_frozen_roster(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", "2026-05-30")
    first = base_inventory()
    write_json(tmp_path / ".data/day_inventory/2026-05-30.json", first)
    run_truth(tmp_path)
    frozen = tmp_path / ".data/day_inventory/frozen_inventory_roster_2026-05-30.json"
    write_json(frozen, first)

    changed = {
        "date_local": "2026-05-30",
        "matches": [
            {
                "match_key": "soccer|gamma|delta|2026-05-30",
                "kickoff_utc": "2026-05-30T19:00:00+00:00",
                "league_name": "Other League",
                "source_ids": {"odds_api_io": "2001", "sstats": "2002"},
                "home_team": "Gamma FC",
                "away_team": "Delta FC",
                "coverage": {"odds": True, "context": True},
                "price_confirmation_sources_count": 2,
                "odds_sources": ["odds_api_io"],
                "context_sources": ["sstats", "bzzoiro"],
            }
        ],
        "counts": {},
    }
    write_json(tmp_path / ".data/day_inventory/2026-05-30.json", changed)
    second = run_truth(tmp_path)
    keys = [row["match_key"] for row in second["rows"]]
    assert keys == ["soccer|gamma|delta|2026-05-30"]
    assert json.loads(frozen.read_text()) == first
    assert json.loads((tmp_path / ".data/day_inventory/2026-05-30.json").read_text()) == changed


def test_truth_quarantines_all_duplicate_identities_and_wrong_day(tmp_path, monkeypatch):
    monkeypatch.setenv("DAY_INVENTORY_TARGET_DATE", "2026-05-30")
    monkeypatch.setenv("APP_TIMEZONE", "Europe/Moscow")
    inv = base_inventory()
    base = inv["matches"][0]
    collision = {**base, "match_key": "soccer|gamma|delta|2026-05-30", "home_team": "Gamma", "away_team": "Delta"}
    wrong_day = {**base, "match_key": "soccer|epsilon|zeta|2026-05-31", "home_team": "Epsilon",
                 "away_team": "Zeta", "source_ids": {"sstats": "999"}, "kickoff_utc": "2026-05-30T22:00:00Z"}
    missing_id = {**base, "match_key": "soccer|eta|theta|2026-05-30", "home_team": "Eta",
                  "away_team": "Theta", "source_ids": {}}
    inv["matches"] += [collision, wrong_day, missing_id]
    write_json(tmp_path / ".data/day_inventory/2026-05-30.json", inv)
    report = run_truth(tmp_path)
    assert report["counts"]["matches_total"] == 0
    assert report["status"] == "partial_invalid_inventory"
    assert report["identity_rejections"] == {"duplicate_or_conflicting_identity": 2,
                                            "wrong_date_or_time": 1, "missing_identity": 1}
