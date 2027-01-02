import asyncio
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.schemas import MatchContext, Offer
from app.services.daily_match_registry import DailyMatchRegistry, match_identity, read_json
from tests.test_native_data_expansion import fixture


def test_shared_verified_event_merges_aliases_and_survives_inventory_reload(tmp_path):
    now = datetime.now(UTC)
    m = fixture(now)
    m.metadata = {"day_inventory_source_ids": {"sstats_pari": "42"}}
    alias = replace(m, home_team="AS Arsenal", home_team_norm="as arsenal")
    r = DailyMatchRegistry(tmp_path / "registry.json", now)
    r.sync([m, alias])
    assert len(r.matches()) == 1 and r.data["aliases"]
    assert not r.has_role(r.matches()[0], "offers")  # An ID is not a price receipt.
    again = DailyMatchRegistry(tmp_path / "registry.json", now)
    again.sync([m, alias])
    assert len(again.matches()) == 1


@pytest.mark.parametrize("difference", ["provider_conflict", "squad", "kickoff"])
def test_shared_event_does_not_override_identity_conflicts(tmp_path, difference):
    now = datetime.now(UTC)
    m = fixture(now)
    m.metadata = {"day_inventory_source_ids": {"sstats_pari": "42", "sstats": "1"}}
    alias = replace(
        m,
        home_team="AS Arsenal",
        home_team_norm="as arsenal",
        metadata={"day_inventory_source_ids": {"sstats_pari": "42", "sstats": "1"}},
    )
    if difference == "provider_conflict":
        alias.metadata["day_inventory_source_ids"]["sstats"] = "2"
    if difference == "squad":
        alias.home_team = "Arsenal U21"
    if difference == "kickoff":
        alias.commence_time += timedelta(minutes=5)
    r = DailyMatchRegistry(tmp_path / "registry.json", now)
    r.sync([m, alias])
    assert len(r.matches()) == 2


def test_alias_merge_retains_publication_acknowledgement(tmp_path):
    now = datetime.now(UTC)
    m = fixture(now)
    alias = replace(m, home_team="AS Arsenal", home_team_norm="as arsenal")
    r = DailyMatchRegistry(tmp_path / "registry.json", now)
    r.sync([m, alias])
    b = match_identity(alias)
    for entry in r.data["matches"].values():
        entry["provider_ids"]["sstats_pari"] = "42"
    r.data["published"] = [{"match_id": b, "tier": "A"}]
    r.data["matches"][b]["publication"] = r.data["published"][0]
    r.sync([m, alias])
    assert len(r.matches()) == 1
    retained = next(iter(r.data["matches"]))
    assert r.data["published"][0]["match_id"] == retained
    assert r.data["matches"][retained]["publication"]["match_id"] == retained


def test_paired_prices_normalize_william_hill_and_count_books_once():
    from app.services.totals_strategy_lab import paired_lines

    now = datetime.now(UTC)
    offers = [
        Offer(source, book, "totals", side, 1.9, 2.5, metadata={"fetched_at_utc": now.isoformat()})
        for source, book in [("odds_api_io", "William Hill"), ("the_odds", "William Hill"), ("sstats_pari", "Pari")]
        for side in ["Over", "Under"]
    ]
    lines = paired_lines(offers, now, {"williamhill", "pari"})
    assert len(lines) == 1 and len(lines[0]["books"]) == 2
    assert {r["book"] for r in lines[0]["books"]} == {"william hill", "pari"}


@pytest.mark.parametrize("stale", [True, False])
def test_pari_closing_watch_is_independent_and_never_restamps_prices(tmp_path, monkeypatch, stale):
    from app.config import Settings
    from app.services import totals_strategy_clv
    from app.services.daily_price_watch import watch_pre_kickoff_prices
    from app.services.market_monitor import MarketMonitor

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    now = datetime.now(UTC)
    m = replace(fixture(now), commence_time=now + timedelta(minutes=20))
    r = DailyMatchRegistry(tmp_path / "registry.json", now)
    r.sync([m])
    settings = Settings(_env_file=None)
    settings.storage_export_dir = str(tmp_path / "exports")
    monitor = MarketMonitor(settings)
    totals_strategy_clv.register(
        [
            {
                "id": "paper",
                "match_key": m.match_key,
                "kickoff": m.commence_time.isoformat(),
                "created_at": (now - timedelta(hours=1)).isoformat(),
                "picks": {"opponent": {"point": 2.5, "side": "over", "book": "pari", "odds": 2.0}},
            }
        ],
        now,
    )
    at = (now - timedelta(minutes=2) if stale else now - timedelta(seconds=50)).isoformat()
    quote = Offer("sstats_pari", "Pari", "totals", "Over", 1.9, 2.5, metadata={"fetched_at_utc": at})
    pari_started = asyncio.Event()

    class Primary:
        async def fetch_offers(self, targets):
            await asyncio.wait_for(pari_started.wait(), timeout=1)
            raise OSError("unavailable")

    class Pari:
        async def watch_offers(self, targets):
            assert len(targets) == 1
            pari_started.set()
            return {m.match_key: [quote]}, {"requests": 2}, {}

    report = asyncio.run(watch_pre_kickoff_prices(r, monitor, Primary(), pari_provider=Pari()))
    assert report["matches_with_quotes"] == (0 if stale else 1)
    assert report["provider_errors"]["primary_error_type"] == "OSError"
    assert quote.metadata["fetched_at_utc"] == at
    rows = read_json(totals_strategy_clv.PATH, {})
    assert bool(rows["paper|opponent"].get("reference_price")) is not stale
    if not stale:
        assert rows["paper|opponent"]["reference_at"] == at


def test_quote_only_gap_collection_feeds_next_run_and_leaves_misses_retryable(tmp_path):
    from app.services.daily_price_watch import fresh_totals25_books, refresh_totals25_gaps

    now = datetime.now(UTC)
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    m = replace(fixture(now), metadata={"provider_source_ids": {"sstats_pari": "42"}})
    no_market = replace(m, home_team="Liverpool", metadata={})
    no_context = replace(m, home_team="Brighton", metadata={})
    registry.sync([m, no_market, no_context])
    contexts = {x.match_key: MatchContext("sstats", {"HomeTeam": x.home_team, "AwayTeam": x.away_team},
                                          expected_home=1, expected_away=1) for x in (m, no_market)}
    registry.record("sstats", "context", [m, no_market], contexts, {}, observed_at=now)
    calls = []

    def quotes(source, books, at):
        return [Offer(source, book, "totals", side, 1.95, 2.5,
                      metadata={"fetched_at_utc": at.isoformat()})
                for book in books for side in ("over", "under")]

    class Odds:
        async def fetch_offers(self, targets):
            calls.append([x.match_key for x in targets])
            return {m.match_key: quotes("odds_api_io", ["Unibet", "Betano"], now),
                    no_market.match_key: quotes("odds_api_io", ["Unibet"], now - timedelta(minutes=10))}, {}, {}

    class Pari:
        async def fetch_offers(self, targets):
            assert [x.match_key for x in targets] == [m.match_key]
            return {m.match_key: quotes("sstats_pari", ["Pari"], now)}, {}, {}

    report = asyncio.run(refresh_totals25_gaps(registry, Odds(), pari_provider=Pari()))
    assert report["targets"] == 2 and report["matches_with_three_books"] == 1
    assert len(calls) == 1 and set(calls[0]) == {m.match_key, no_market.match_key}
    restored = DailyMatchRegistry(registry.path, now + timedelta(minutes=5))
    assert fresh_totals25_books(restored, m) == {"unibet", "betano", "pari"}
    assert "odds_api_io:offers" not in restored.data["matches"][match_identity(no_market)]["attempts"]
    restored.now = now + timedelta(minutes=16)
    assert not fresh_totals25_books(restored, m)


def test_paper_quote_repair_uses_verified_pari_detail_and_audits_fresh_receipt(tmp_path, monkeypatch):
    from app.providers.sstats_pari_daily import SStatsPariDailyProvider
    from app.services.daily_price_watch import audit_paper_totals_repair, repair_paper_totals
    from app.services.totals_strategy_lab import paired_lines
    from tests.test_native_data_expansion import client_patch, pari_row

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_PARI_ENABLED", "true")
    monkeypatch.setenv("DAILY_PARI_REQUEST_LIMIT", "12")
    now = datetime.now(UTC)
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    match = replace(fixture(now), metadata={"provider_source_ids": {"sstats_pari": "42"}})
    missing_id = replace(match, home_team="Liverpool", metadata={})
    registry.sync([match, missing_id])
    initial = [Offer("odds_api_io", book, "totals", side, 1.95, 2.5,
                     metadata={"fetched_at_utc": now.isoformat()})
               for book in ("Unibet", "Betano") for side in ("over", "under")]
    registry.record("odds_api_io", "offers", [match, missing_id],
                    {m.match_key: initial for m in (match, missing_id)}, {}, observed_at=now)
    calls = []

    def response(url, params):
        calls.append(url)
        return 200, {"data": pari_row(now)}

    client_patch(monkeypatch, "app.providers.sstats_pari_daily", response)
    provider = SStatsPariDailyProvider(SimpleNamespace(sstats_api_key="test-only"))
    provider.used = 8  # Collection has already used its allowance.
    report = asyncio.run(repair_paper_totals(registry, provider, [missing_id, match]))
    assert calls == ["https://api.sstats.net/Pari/match/42"]
    assert report["eligible"] == report["requests"] == 1
    result, = report["matches"]
    assert result["books_before"] == ["betano", "unibet"]
    assert result["books_after"] == ["betano", "pari", "unibet"]
    quotes = registry.cached("sstats_pari", "offers", match)
    assert result["new_pari_receipts"] == [quotes[0].metadata["fetched_at_utc"]]
    row_id = match_identity(match)
    audit_paper_totals_repair(report, [{"id": row_id, "lines": paired_lines(initial + quotes, registry.now)}],
                            {row_id: {"reason": "stressed_edge_below_floor"}})
    assert result["used_in_trial"] and result["decision"] == "stressed_edge_below_floor"


@pytest.mark.parametrize("problem", ["none", "daily_limit", "drawdown"])
def test_validated_pilot_remains_small_and_stops_on_limits(tmp_path, monkeypatch, problem):
    from app.services.daily_quality_runner import DailyQualityRunner

    monkeypatch.setenv("DAILY_LIVE_A_ONLY", "true")
    now = datetime.now(UTC)
    r = DailyQualityRunner.__new__(DailyQualityRunner)
    r.settings = SimpleNamespace(publish_dry_run=False, max_picks_per_run=2)
    r.registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    if problem == "daily_limit":
        r.registry.data["published"] = [{"tier": "A"}, {"tier": "A"}]
    r.daily_rejections = Counter()
    r._live_admission = lambda _: True
    r.state = SimpleNamespace(
        bankroll_summary=lambda _: {"current_balance": 940 if problem == "drawdown" else 1000, "peak_balance": 1000}
    )
    candidates = [
        SimpleNamespace(
            match_key=str(i),
            source_summary={"publication_tier": "A", "quality_score": 80},
            ev_pct=10,
            commence_time=now + timedelta(hours=1),
            stake_amount=100,
            bankroll_snapshot=1000,
        )
        for i in range(2)
    ]
    selected = r._select_publishable_candidates(candidates)
    assert len(selected) == (1 if problem == "none" else 0)
    if selected:
        assert selected[0].stake_pct == 0.25 and selected[0].stake_amount == 2.5


def test_live_publisher_rechecks_validation_before_any_network_call(monkeypatch):
    from app.services.daily_quality_runner import DailyTelegramPublisher
    from app.services.telegram import TelegramPublisher

    called = []

    async def send(*args, **kwargs):
        called.append(True)
        return 1, []

    monkeypatch.setattr(TelegramPublisher, "publish", send)
    p = DailyTelegramPublisher(SimpleNamespace(publish_dry_run=False))
    p.live_admission = lambda _: False
    rows = [SimpleNamespace(source_summary={})]
    assert asyncio.run(p.publish(rows)) == (0, [])
    assert not called and not rows


def test_quote_only_cache_respects_explicit_dry_run():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/run-bot-rules.yml").read_text())
    value = workflow["jobs"]["run"]["env"]["CACHE_DRY_RUN"]
    assert "inputs.dry_run" in value and "price_watch_only" not in value


def test_native_pari_collects_closing_reference_inside_publication_lead(tmp_path, monkeypatch):
    from app.providers.sstats_pari_daily import SStatsPariDailyProvider
    from tests.test_native_data_expansion import client_patch, pari_row

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_PARI_ENABLED", "true")
    now = datetime.now(UTC)
    m = replace(fixture(now), commence_time=now + timedelta(minutes=20))
    row = pari_row(now)
    row["matchInfo"]["startDate"] = m.commence_time.isoformat()
    calls = []

    def response(url, params):
        calls.append(url)
        return 200, {"data": [row], "TotalCount": 1} if url.endswith("/matches") else {"data": row}

    client_patch(monkeypatch, "app.providers.sstats_pari_daily", response)
    p = SStatsPariDailyProvider(SimpleNamespace(sstats_api_key="test-only"))
    assert not asyncio.run(p.fetch_offers([m]))[0] and not calls
    assert asyncio.run(p.watch_offers([m]))[0] and len(calls) == 1


@pytest.mark.parametrize("wrong_fixture", [False, True])
def test_pari_bookmarked_detail_can_recover_after_list_read_timeout(tmp_path, monkeypatch, wrong_fixture):
    import httpx

    from app.providers.sstats_pari_daily import SStatsPariDailyProvider
    from tests.test_native_data_expansion import client_patch, pari_row

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_PARI_ENABLED", "true")
    monkeypatch.setenv("DAILY_PARI_REQUEST_LIMIT", "12")
    now = datetime.now(UTC)
    m = replace(fixture(now), metadata={"provider_source_ids": {"sstats_pari": "42"}})
    row = pari_row(now)
    row["matchInfo"]["startDate"] = m.commence_time.isoformat()
    if wrong_fixture:
        row["matchInfo"]["homeTeam"]["name"] = "Arsenal U21"
    calls = []

    def response(url, params):
        calls.append(url)
        if url.endswith("/matches"):
            raise httpx.ReadTimeout("list timeout")
        assert url.endswith("/match/42")
        return 200, {"data": row}

    client_patch(monkeypatch, "app.providers.sstats_pari_daily", response)
    provider = SStatsPariDailyProvider(SimpleNamespace(sstats_api_key="test-only"))
    offers, stats, _ = asyncio.run(provider.fetch_offers([m]))
    assert len(calls) == 3 and stats["connection_retries"] == 1
    assert bool(offers.get(m.match_key)) is not wrong_fixture


@pytest.mark.parametrize(("list_result", "expected", "prior_used"), [
    ("empty", 2, 0), ("timeout", 6, 0), ("blocked", 0, 0), ("timeout", 3, 3),
])
def test_pari_failed_list_expands_fallbacks_within_collection_budget(tmp_path, monkeypatch, list_result, expected,
                                                                    prior_used):
    import httpx

    from app.providers.sstats_pari_daily import SStatsPariDailyProvider
    from tests.test_native_data_expansion import client_patch, pari_row

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_PARI_ENABLED", "true")
    monkeypatch.setenv("DAILY_PARI_REQUEST_LIMIT", "12")
    now = datetime.now(UTC)
    targets = [
        replace(fixture(now), home_team=f"Team {sid}", metadata={"provider_source_ids": {"sstats_pari": str(sid)}})
        for sid in range(100, 109)
    ]
    # The first ID is ambiguous and must not use the detail endpoint.
    targets.append(replace(targets[0], home_team="Duplicate Club"))
    rows = {}
    for sid, match in zip(range(100, 109), targets[:-1], strict=True):
        row = pari_row(now)
        row["matchInfo"].update(eventId=sid, homeTeam={"name": match.home_team}, startDate=match.commence_time.isoformat())
        rows[sid] = row
    detail_ids = []

    def response(url, params):
        if url.endswith("/matches"):
            if list_result == "timeout":
                raise httpx.ReadTimeout("list timeout")
            return (429, {}) if list_result == "blocked" else (200, {"data": [], "TotalCount": 0})
        sid = int(url.rsplit("/", 1)[1])
        detail_ids.append(sid)
        return 200, {"data": rows[sid]}

    client_patch(monkeypatch, "app.providers.sstats_pari_daily", response)
    provider = SStatsPariDailyProvider(SimpleNamespace(sstats_api_key="test-only"))
    provider.used = prior_used
    offers, stats, _ = asyncio.run(provider.fetch_offers(targets))
    assert detail_ids == list(range(101, 101 + expected))
    assert len(offers) == stats["known_id_fallback_attempts"] == expected
    assert stats["confirmation_requests_reserved"] == 4
    assert provider.used == prior_used + (2 if list_result == "timeout" else 1) + expected
    assert bool(stats["failed_list_days"]) is (list_result == "timeout")
    a = stats["fallback_work_accounting"]
    assert a["candidates"] == 8
    assert a["planned"] == (8 if list_result == "timeout" else 2)
    assert a["candidates"] == a["planned"] + a["not_planned_normal_cap"]
    assert a["planned"] == a["lookup_attempts"] + a["planned_without_lookup_attempt"]
    assert a["lookup_attempts"] == a["recovered_quote_matches"] + a["lookup_without_recovered_quote"]
    assert a["recovered_quote_matches"] == expected
    assert a["blocked_status"] == (429 if list_result == "blocked" else None)
    b = stats["request_budget_accounting"]
    assert b["used_at_entry"] == prior_used and b["used_at_exit"] == provider.used
    assert b["requests_counted_this_call"] == provider.used - prior_used
    assert b["collection_remaining_at_exit"] == max(0, 8 - provider.used)
    assert b["physical_ceiling"] == 12 and b["collection_ceiling"] == 8


def test_pari_fallback_lookup_without_recovery_is_not_an_unattempted_match(tmp_path, monkeypatch):
    from app.providers.sstats_pari_daily import SStatsPariDailyProvider
    from tests.test_native_data_expansion import client_patch, pari_row

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_PARI_ENABLED", "true")
    monkeypatch.setenv("DAILY_PARI_REQUEST_LIMIT", "12")
    now = datetime.now(UTC)
    m = replace(fixture(now), metadata={"provider_source_ids": {"sstats_pari": "100"}})
    calls = []

    def response(url, params):
        calls.append(url)
        if url.endswith("/matches"):
            return 200, {"data": [], "TotalCount": 0}
        row = pari_row(now)
        row["matchInfo"]["eventId"] = 101  # wrong exact ID, no admission
        return 200, {"data": row}

    client_patch(monkeypatch, "app.providers.sstats_pari_daily", response)
    provider = SStatsPariDailyProvider(SimpleNamespace(sstats_api_key="test-only"))
    offers, stats, _ = asyncio.run(provider.fetch_offers([m]))
    assert offers == {} and len(calls) == 2
    accounting = stats["fallback_work_accounting"]
    assert accounting["candidates"] == accounting["planned"] == accounting["lookup_attempts"] == 1
    assert accounting["planned_without_lookup_attempt"] == accounting["recovered_quote_matches"] == 0
    assert accounting["lookup_without_recovered_quote"] == 1


def test_native_pari_discovery_binds_ids_without_fabricating_second_quote(tmp_path, monkeypatch):
    from app.config import Settings
    from app.services.daily_quality_runner import DailyQualityRunner
    from tests.test_native_data_expansion import client_patch, pari_row

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_PARI_ENABLED", "true")
    monkeypatch.setenv("PUBLICATION_PROFILE", "daily_quality")
    now = datetime.now(UTC)
    m = fixture(now)
    alias = replace(m, home_team="AS Arsenal", home_team_norm="as arsenal")
    row = pari_row(now)

    def response(url, params):
        return 200, {"data": [row], "TotalCount": 1} if url.endswith("/matches") else {"data": row}

    client_patch(monkeypatch, "app.providers.sstats_pari_daily", response)
    settings = Settings(_env_file=None)
    settings.sstats_api_key = "test-only"
    r = DailyQualityRunner(settings)
    r.registry.sync([m, alias])
    r.inventory_matches = r.registry.matches()
    # Exercise the native provider/registry boundary independently of legacy
    # collection-time wrappers installed on the base runner by unrelated tests.
    async def dispatch(self, provider, method, *args, empty_data):
        return await getattr(provider, method)(*args)

    monkeypatch.setattr(DailyQualityRunner.__mro__[1], "_fetch_provider", dispatch)
    result, _, _ = asyncio.run(r._fetch_provider(r.sstats_pari, "fetch_offers", r.inventory_matches, empty_data={}))
    assert len(result) == 1
    assert all(e["provider_ids"]["sstats_pari"] == "42" for e in r.registry.data["matches"].values())
    assert set(r.pari_verified_bindings) == {match_identity(m), match_identity(alias)}
    assert all(x["provider_event_id"] == "42" and x["provider_home"]["name"] == "Arsenal"
               and x["observed_at_utc"] for x in r.pari_verified_bindings.values())
    assert not r.registry.cached("sstats_pari", "offers", alias)
    r.registry.sync([m, alias])
    assert len(r.registry.matches()) == 1


def test_pari_binding_audit_requires_real_observation_and_verified_fixture():
    from copy import deepcopy

    from app.providers.sstats_pari_daily import fixture_binding_audit, fixture_binding_preview
    from tests.test_native_data_expansion import pari_row

    now = datetime.now(UTC)
    m = fixture(now)
    row = pari_row(now)
    info = row["matchInfo"]
    info["mappings"] = {"sstats": 123, "unknown": "do not export"}
    info["homeTeam"]["mappings"] = {"sstats": [456], "other": "do not export"}
    observed = now - timedelta(seconds=2)
    raw = fixture_binding_preview(row, observed)
    receipt = fixture_binding_audit(m, raw, now)
    assert receipt["observed_at_utc"] == observed.isoformat()
    assert receipt["provider_game_mappings"] == {"sstats": ["123"]}
    assert receipt["provider_home"]["mappings"] == {"sstats": ["456"]}
    assert "do not export" not in repr(receipt)
    for field, value in (("observed_at", None), ("observed_at", (now + timedelta(seconds=2)).isoformat()),
                         ("event_id", "43")):
        bad = deepcopy(raw)
        bad[field] = value
        assert fixture_binding_audit(m, bad, now) is None
    wrong = deepcopy(raw)
    wrong["provider_event"]["matchInfo"]["awayTeam"]["name"] = "Unrelated"
    assert fixture_binding_audit(m, wrong, now) is None
    finished = deepcopy(raw)
    finished["provider_event"]["matchInfo"]["status"] = "Finished"
    assert fixture_binding_audit(m, finished, now) is None
