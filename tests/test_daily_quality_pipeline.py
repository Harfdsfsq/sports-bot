from __future__ import annotations

import asyncio
import os
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.schemas import Match, MatchContext, Offer
from app.services.daily_match_registry import DailyMatchRegistry, match_identity, write_json
from app.services.daily_quality_policy import quality_decision
from app.services.daily_quality_runner import DailyQualityRunner, DailyTelegramPublisher
from app.services.publication_thresholds import publish_floor, publish_min_context_sources, publish_min_odds_sources
from scripts.send_daily_quality_report import render


@pytest.fixture
def profile(monkeypatch):
    # CI has repository secrets; no regression test may use real credentials.
    for key in list(os.environ):
        if any(token in key for token in ('API_KEY', 'ODDS_API_IO_KEY', 'WEATHERAPI_KEY', 'TELEGRAM_TOKEN', 'TELEGRAM_BOT_TOKEN')):
            monkeypatch.delenv(key, raising=False)
    for line in Path(__file__).parents[1].joinpath('config/daily_quality.env').read_text().splitlines():
        if line and not line.startswith('#'):
            key, value = line.split('=', 1)
            monkeypatch.setenv(key, value)
    monkeypatch.setenv('DAILY_LIVE_A_ONLY', 'false')
    monkeypatch.setenv('PUBLISH_DRY_RUN', 'true')
    monkeypatch.setenv('MAX_PICKS_PER_RUN', '2')


def match(now, minutes=90, name='Home'):
    return Match('day_inventory', 'event1', 'soccer', 'Premier League', name, 'Away', now + timedelta(minutes=minutes), name.lower(), 'away', 'premier', metadata={'day_inventory_source_ids': {'odds_api_io': '123', 'sstats': '456'}})


def candidate(now, quality=80, confidence=75, probability=.60):
    return SimpleNamespace(source_summary={'quality_score': quality, 'daily_context_reliability': {'a_supported': True}, 'context_source': 'sstats', 'daily_price_observed_at': now.isoformat(), 'daily_context_observed_at': now.isoformat()}, commence_time=now + timedelta(minutes=90), adjusted_probability=probability, odds=1.9, confidence=confidence, family='totals', expected_home=1., expected_away=1.)


def test_one_source_is_valid_for_both_quality_tiers(profile):
    now = datetime.now(UTC)
    coverage = {'odds_sources_count': 1, 'context_sources_count': 1, 'books_count': 1}
    assert quality_decision(candidate(now), coverage, now=now)[:2] == ('A', [])
    assert quality_decision(candidate(now, quality=70, confidence=65), coverage, now=now)[:2] == ('B', [])
    assert publish_floor() == publish_min_context_sources() == publish_min_odds_sources() == 1


@pytest.mark.parametrize('field,value,reason', [
    ('quality_score', 50, 'below_b_quality'), ('daily_price_observed_at', '2000-01-01T00:00:00+00:00', 'daily_price_observed_at_stale'),
    ('daily_context_observed_at', '', 'daily_context_observed_at_missing'), ('context_source', 'market_implied_xg', 'synthetic_context'),
])
def test_no_quality_or_stale_data_cannot_force_publication(profile, field, value, reason):
    now = datetime.now(UTC)
    c = candidate(now)
    c.source_summary[field] = value
    assert reason in quality_decision(c, {'odds_sources_count': 1, 'context_sources_count': 1, 'books_count': 1}, now=now)[1]


@pytest.mark.parametrize('minutes,passed', [(29, False), (30, True), (240, True), (241, False)])
def test_publication_window(minutes, passed):
    now = datetime.now(UTC)
    c = candidate(now)
    c.commence_time = now + timedelta(minutes=minutes)
    reasons = quality_decision(c, {'odds_sources_count': 1, 'context_sources_count': 1, 'books_count': 1}, now=now)[1]
    assert ('kickoff_outside_30m_4h' not in reasons) == passed


def test_exact_identity_preserves_kickoff_and_day(tmp_path):
    now = datetime.now(UTC).replace(hour=0)
    a = match(now)
    b = match(now, minutes=180)
    assert match_identity(a) != match_identity(b)
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    r.sync([a, b])
    assert len(r.matches()) == 2
    assert r.matches()[0].metadata['provider_source_ids']['sstats'] == '456'
    assert DailyMatchRegistry(r.path, now + timedelta(days=1)).matches() == []


def test_queue_near_next_background_and_empty_backoff(tmp_path):
    now = datetime.now(UTC).replace(hour=0)
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    items = [match(now, 800, 'Late'), match(now, 400, 'Next'), match(now, 45, 'Near'), match(now, 20, 'Soon')]
    r.sync(items)
    targets = r.targets('sstats', 'context')
    assert [m.home_team for m in targets] == ['Near', 'Next', 'Late']
    r.record('sstats', 'context', [targets[0]], {}, {}, observed_at=now)
    r.now = now + timedelta(minutes=10)
    assert all(m.home_team != 'Near' for m in r.targets('sstats', 'context'))


def test_cache_never_relabels_old_quote_as_fresh(tmp_path):
    now = datetime(2026, 10, 3, 0, tzinfo=UTC)
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    m = match(now)
    r.sync([m])
    r.record('odds_api_io', 'offers', [m], {m.match_key: [Offer('odds_api_io', 'Bet365', 'totals', 'Under', 1.9, 2.5)]}, {}, observed_at=now)
    stamp = r.observation(m, 'offers')
    assert stamp
    r.now += timedelta(minutes=16)
    assert r.cached('odds_api_io', 'offers', m) is None
    assert r.coverage()['collected_line'] == 1
    assert r.coverage()['line'] == 0


def test_registry_expires_each_quote_from_its_own_receipt_time(tmp_path):
    now = datetime(2026, 10, 3, 0, tzinfo=UTC)
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    m = match(now)
    r.sync([m])
    early = (now - timedelta(minutes=14)).isoformat()
    late = (now - timedelta(minutes=1)).isoformat()
    prices = [
        Offer('odds_api_io', 'Unibet', 'totals', 'Under', 1.9, 2.5, metadata={'fetched_at_utc': early}),
        Offer('odds_api_io', 'Betano', 'totals', 'Under', 1.9, 2.5, metadata={'fetched_at_utc': late}),
    ]
    r.record('odds_api_io', 'offers', [m], {m.match_key: prices}, {}, observed_at=now)
    assert [q.metadata['fetched_at_utc'] for q in r.cached('odds_api_io', 'offers', m)] == [early, late]
    r.now += timedelta(minutes=2)
    assert [q.bookmaker for q in r.cached('odds_api_io', 'offers', m)] == ['Betano']
    assert r.observation(m, 'offers') == late


def test_expiring_near_quote_refresh_keeps_last_valid_receipt_when_no_market(tmp_path, monkeypatch):
    monkeypatch.setenv('DAILY_OFFER_REFRESH_BUFFER_MINUTES', '8')
    now = datetime(2026, 10, 3, 0, tzinfo=UTC)
    registry = DailyMatchRegistry(tmp_path / 'registry.json', now)
    near, far = match(now, 90, 'Near'), match(now, 300, 'Far')
    registry.sync([near, far])
    original = now - timedelta(minutes=10)
    data = {
        m.match_key: [Offer('odds_api_io', 'Unibet', 'totals', 'Under', 1.9, 2.5,
                            metadata={'fetched_at_utc': original.isoformat()})]
        for m in (near, far)
    }
    registry.record('odds_api_io', 'offers', [near, far], data, {}, observed_at=now)
    assert [m.match_key for m in registry.targets('odds_api_io', 'offers')] == [near.match_key]
    stats = {}
    registry.record('odds_api_io', 'offers', [near], {}, stats, observed_at=now, refresh_keys={near.match_key})
    assert stats['offer_refresh'] == {'scheduled': 1, 'not_attempted': 0, 'no_usable_quote': 1}
    assert registry.observation(near, 'offers') == original.isoformat()
    assert not registry.targets('odds_api_io', 'offers')
    registry.now = now + timedelta(minutes=6)
    assert registry.cached('odds_api_io', 'offers', near) is None


@pytest.mark.parametrize('newer', [True, False])
def test_quote_refresh_records_only_a_newer_provider_receipt(tmp_path, newer):
    now = datetime(2026, 10, 3, 0, tzinfo=UTC)
    registry = DailyMatchRegistry(tmp_path / 'registry.json', now)
    m = match(now)
    registry.sync([m])
    original = now - timedelta(minutes=10)
    received = now if newer else original
    for price, stamp in [(1.9, original), (2.0, received)]:
        offers = [Offer('odds_api_io', 'Unibet', 'totals', 'Under', price, 2.5,
                        metadata={'fetched_at_utc': stamp.isoformat()})]
        stats = {}
        registry.record('odds_api_io', 'offers', [m], {m.match_key: offers}, stats,
                        observed_at=now, refresh_keys={m.match_key} if price == 2.0 else set())
    assert stats['offer_refresh']['refreshed' if newer else 'no_newer_quote'] == 1
    assert registry.cached('odds_api_io', 'offers', m)[0].price == (2.0 if newer else 1.9)


def test_registry_caps_inventory_at_300(tmp_path):
    now = datetime.now(UTC).replace(hour=0)
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    r.sync([match(now, 600, f'Home{i}') for i in range(330)])
    assert len(r.matches()) == 300


def test_provider_id_conflicts_do_not_overwrite_verified_mapping(tmp_path):
    now = datetime.now(UTC)
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    m = match(now)
    r.sync([m])
    m.metadata['day_inventory_source_ids']['sstats'] = 'different'
    r.sync([m])
    assert r.matches()[0].metadata['provider_source_ids']['sstats'] == '456'
    assert r.data['issues'][0]['kind'] == 'provider_id_conflict'


def test_daily_cap_and_smaller_b_limit(profile, tmp_path):
    now = datetime.now(UTC)
    runner = DailyQualityRunner.__new__(DailyQualityRunner)
    runner.settings = SimpleNamespace(max_picks_per_run=2, publish_dry_run=True)
    runner.registry = DailyMatchRegistry(tmp_path / 'registry.json', now)
    runner.registry.data['published'] = [{'tier': 'B'}] * 4
    runner.daily_rejections = {}
    a = SimpleNamespace(match_key='a', source_summary={'publication_tier': 'A', 'quality_score': 80}, ev_pct=6, commence_time=now + timedelta(hours=1), stake_amount=50, bankroll_snapshot=1000, stake_pct=0)
    b = SimpleNamespace(match_key='b', source_summary={'publication_tier': 'B', 'quality_score': 70}, ev_pct=4, commence_time=now + timedelta(hours=1), stake_amount=50, bankroll_snapshot=1000, stake_pct=0)
    assert runner._select_publishable_candidates([b, a]) == [a]
    assert a.stake_amount == 5
    runner.registry.data['published'] = []
    assert len(runner._select_publishable_candidates([b, a])) == 2
    assert b.stake_amount == 2.5


def test_report_counts_real_publications_not_service_messages(profile):
    text = render({'published_to_telegram': 0, 'telegram_messages_sent': 2, 'daily_quality': {'coverage': {'inventory': 300, 'near': 4, 'near_ready': 1}, 'published_today': [], 'selected': []}})
    assert 'не отправлено' in text
    assert 'A 0, B 0' in text
    assert 'покрыто частично' in text


def test_native_provider_fetch_assigns_real_context_targets(profile, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    now = datetime.now(UTC)
    runner = DailyQualityRunner(Settings(_env_file=None))
    m = match(now)
    runner.registry.sync([m])
    runner.inventory_matches = runner.registry.matches()
    runner._provider_name = lambda p: 'sstats'
    class Provider:
        async def fetch_context(self, targets):
            assert len(targets) == 1
            assert targets[0].metadata['provider_source_ids']['sstats'] == '456'
            return {targets[0].match_key: MatchContext('sstats', {'HomeTeam': targets[0].home_team, 'AwayTeam': targets[0].away_team}, expected_home=1, expected_away=.8, confidence=80)}, {'requests': 1}, {}
    data, stats, _ = asyncio.run(runner._fetch_provider(Provider(), 'fetch_context', [], empty_data={}))
    assert m.match_key in data
    assert stats['assigned_matches'] == 1
    assert runner.registry.cached('sstats', 'context', m) is not None
    assert runner.registry.coverage()['near_ready'] == 0  # Context alone is insufficient.


def test_complete_native_run_with_fake_apis(profile, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    now = datetime.now(UTC)
    m = match(now)
    # Use actual inventory loading, providers, model, quality, selection and dry publisher.
    row = asdict(m)
    row['source_ids'] = row['metadata']['day_inventory_source_ids']
    write_json(f'.data/day_inventory/{m.commence_time.astimezone(Settings().tzinfo).date()}.json', {'matches': [row]})
    runner = DailyQualityRunner(Settings(_env_file=None))
    class Odds:
        __module__ = 'app.providers.odds_api_io'
        async def fetch_offers(self, targets):
            observed = datetime.now(UTC).isoformat()
            return {t.match_key: [Offer('odds_api_io', 'Bet365', 'totals', side, price, 2.5,
                metadata={'fetched_at_utc': observed}) for side, price in [('Under', 2.05), ('Over', 1.85)]] for t in targets}, {'requests': 1}, {}
    class Context:
        __module__ = 'app.providers.sstats'
        async def fetch_context(self, targets):
            return {t.match_key: MatchContext('sstats', {'HomeTeam': t.home_team, 'AwayTeam': t.away_team}, expected_home=.95, expected_away=.75, confidence=85, details={'team_form_index': 4, 'home_recent_count': 12, 'away_recent_count': 12}) for t in targets}, {'requests': 1}, {}
    for name in ('bzzoiro', 'football_data', 'thesportsdb', 'espn', 'openligadb', 'sportlogic', 'allsportsapi', 'bookies_api', 'oddspapi'):
        setattr(runner, name, None)
    runner.odds_api_io = Odds()
    runner.sstats = Context()
    summary = asyncio.run(runner.run_once())
    assert summary['matches_seen'] == 1
    assert summary['contexts_built'] == 1
    assert summary['daily_quality']['coverage']['near_ready'] == 1
    assert summary['published_to_telegram'] == 0
    assert summary['candidates_before_quality'] > 0
    assert summary['candidates_publishable'] > 0, (summary['rejections'], summary['daily_quality'])
    assert Path('.data/exports/latest-daily-provider-plan.json').exists()


def test_partial_delivery_only_marks_confirmed_forecasts(profile, monkeypatch):
    settings = Settings(_env_file=None, PUBLISH_DRY_RUN=False)
    publisher = DailyTelegramPublisher(settings)
    now = datetime.now(UTC)
    bets = [SimpleNamespace(commence_time=now + timedelta(hours=1), match_key='ok'), SimpleNamespace(commence_time=now + timedelta(hours=1), match_key='fail')]
    async def send(self, rows, **kwargs):
        return (1 if rows[0].match_key == 'ok' else 0), ['text']
    monkeypatch.setattr('app.services.telegram.TelegramPublisher.publish', send)
    count, _ = asyncio.run(publisher.publish(bets))
    assert count == len(bets) == 1
    assert bets[0].match_key == 'ok'


def test_pinned_odds_ids_skip_repeated_fixture_discovery(profile):
    from app.providers.odds_api_io import OddsApiIoProvider
    now = datetime.now(UTC)
    a, b = match(now), match(now, name='Another')
    mapping, missing = OddsApiIoProvider._registry_mapping([a])
    assert mapping[a.match_key]['event']['id'] == 123
    assert missing == []
    # The same provider ID cannot safely identify two different fixtures.
    assert OddsApiIoProvider._registry_mapping([a, b])[0] == {}


def test_sstats_history_cache_preserves_original_fetch_time(profile, tmp_path, monkeypatch):
    from app.providers.sstats import SStatsContextProvider
    monkeypatch.chdir(tmp_path)
    provider = SStatsContextProvider(Settings(_env_file=None))
    calls = []
    async def rows(client, start, end, stats):
        calls.append((start, end))
        return [{'id': 12, 'date': start, 'home': 'Home', 'away': 'Away'}]
    monkeypatch.setattr(provider, '_fetch_rows_window', rows)
    first = asyncio.run(provider._fetch_rows(None, '2026-10-01', '2026-10-02', {}))
    observed = provider._daily_source_observed_at
    second = asyncio.run(provider._fetch_rows(None, '2026-10-01', '2026-10-02', {}))
    assert first == second
    assert len(calls) == 1
    assert provider._daily_source_observed_at == observed


def test_diagnostics_hide_tokens_and_api_urls():
    from scripts.sanitize_daily_artifacts import sanitize
    text = 'https://api.telegram.org/bot123456:dummy-token/sendMessage ?apiKey=dummy-key&x=1'
    cleaned = sanitize(text, ['dummy-key'])
    assert 'dummy-token' not in cleaned
    assert 'dummy-key' not in cleaned


def test_midnight_keeps_prefetched_match_evidence(tmp_path):
    # 23:00 MSK: the four-hour window includes a match at 01:00 next day.
    now = datetime(2026, 10, 3, 20, tzinfo=UTC)
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    m = match(now, minutes=120)
    r.sync([m])
    ctx = MatchContext('sstats', {'HomeTeam': m.home_team, 'AwayTeam': m.away_team}, expected_home=1, expected_away=1)
    r.record('sstats', 'context', [m], {m.match_key: ctx}, {}, observed_at=now)
    next_run = DailyMatchRegistry(r.path, now + timedelta(hours=1))
    assert len(next_run.matches()) == 1
    assert next_run.cached('sstats', 'context', m) is not None


def test_missing_summary_report_fails_without_reusing_old_run(profile, tmp_path, monkeypatch):
    from scripts import send_daily_quality_report
    monkeypatch.chdir(tmp_path)
    now = datetime.now(UTC)
    monkeypatch.setenv('RUN_STARTED_AT_UTC', now.isoformat())
    write_json('.data/exports/latest-run-summary.json', {'started_time_utc': (now - timedelta(days=1)).isoformat(), 'daily_quality': {}})
    monkeypatch.setattr(send_daily_quality_report, 'send_telegram', lambda *a: pytest.fail('Dry report attempted send'))
    assert send_daily_quality_report.main() == 1


def test_delivery_error_keeps_first_acknowledgement(profile, monkeypatch):
    publisher = DailyTelegramPublisher(Settings(_env_file=None, PUBLISH_DRY_RUN=False))
    now = datetime.now(UTC)
    bets = [SimpleNamespace(commence_time=now + timedelta(hours=1), match_key='ok'), SimpleNamespace(commence_time=now + timedelta(hours=1), match_key='fail')]
    acknowledged = []
    publisher.on_confirm = lambda bet: acknowledged.append(bet.match_key)
    async def send(self, rows, **kwargs):
        if rows[0].match_key == 'fail':
            raise RuntimeError('delivery failed')
        return 1, ['text']
    monkeypatch.setattr('app.services.telegram.TelegramPublisher.publish', send)
    count, _ = asyncio.run(publisher.publish(bets))
    assert count == len(bets) == 1
    assert acknowledged == ['ok']
    assert publisher.delivery_errors == ['RuntimeError']


def test_native_imports_do_not_install_legacy_patches(tmp_path):
    import subprocess
    import sys
    root = str(Path(__file__).parents[1])
    env = dict(os.environ, PUBLICATION_PROFILE='daily_quality', PYTHONPATH=root)
    code = "import sys; import app.providers; from app.services.daily_quality_runner import DailyQualityRunner; from scripts.sanitize_daily_artifacts import sanitize; assert 'app.services.strict_coverage_native_activation' not in sys.modules; assert 'app.services.autonomous_accumulation_persistence' not in sys.modules; assert 'app.cli' not in sys.modules"
    subprocess.run([sys.executable, '-c', code], cwd=tmp_path, env=env, check=True, capture_output=True)
    assert not (tmp_path / '.data/exports').exists()


def test_night_coverage_counts_real_context_form_and_weather(profile, tmp_path):
    now = datetime(2026, 10, 3, 20, 13, tzinfo=UTC)
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    m = match(now, 90)
    r.sync([m])
    r.record('odds_api_io', 'offers', [m], {m.match_key: [Offer('odds_api_io', 'Bet365', 'totals', 'Under', 1.9, 2.5)]}, {}, observed_at=now)
    weather = MatchContext('weather', {}, details={'weather_context_applied': True, 'weather_location_verified': True})
    r.record('weather', 'context', [m], {m.match_key: weather}, {}, observed_at=now)
    assert not r.has_role(m, 'context')
    assert r.observation(m, 'context') is None
    ctx = MatchContext('sstats_form', {'home_recent': [{'team': m.home_team, 'start': now - timedelta(days=1)}], 'away_recent': [{'team': m.away_team, 'start': now - timedelta(days=1)}]}, expected_home=1, expected_away=1, details={'home_recent_count': 7, 'away_recent_count': 8})
    r.record('sstats', 'context', [m], {m.match_key: ctx}, {}, observed_at=now)
    assert not r.has_role(m, 'context')  # Pre-fix aggregate form must be rebuilt.
    ctx.details['sstats_score_basis'] = 'regulation-preferred-v2'
    r.record('sstats', 'context', [m], {m.match_key: ctx}, {}, observed_at=now)
    c = r.coverage()
    assert c['inventory'] == 0 and c['lookahead'] == 1
    assert c['near_ready'] == c['near_line'] == c['near_context'] == 1
    assert c['form'] == c['weather'] == 1


def test_daily_model_book_floor_and_family_policy(profile):
    from app.services.coverage_planner import CoveragePlanner
    from app.services.model import CandidateFactory
    settings = Settings(_env_file=None)
    assert CandidateFactory(settings)._required_publish_books(SimpleNamespace()) == 1
    assert CandidateFactory(settings)._required_books_for_bucket("teamTotals", 1.5, [], None) == 1
    assert CoveragePlanner(settings).min_books == 1
    now = datetime.now(UTC)
    c = candidate(now)
    c.family = 'h2h'
    assert 'market_outside_daily_policy' in quality_decision(c, {'odds_sources_count': 1, 'context_sources_count': 1, 'books_count': 1}, now=now)[1]


def test_report_groups_reasons_and_explains_midnight(profile):
    text = render({'current_time_local': '2026-10-03T23:15:00+03:00', 'dry_run': True, 'rejections': {'edge_below_threshold': 32, 'ev_below_threshold': 10, 'unsupported_total_line': 56}, 'daily_quality': {'coverage': {'inventory': 28, 'lookahead': 60, 'near': 60, 'near_ready': 27, 'near_line': 31, 'near_context': 34, 'near_missing_line': 29, 'near_missing_context': 26, 'form': 34, 'weather': 30}}})
    assert 'ценность ниже порога: 42' in text
    assert 'после полуночи' in text and '60' in text
    assert 'форма 34' in text and 'нет контекста у 26' in text


def test_bzzoiro_price_only_event_is_not_sporting_context(profile):
    from app.providers.bzzoiro import BzzoiroContextProvider
    provider = BzzoiroContextProvider(Settings(_env_file=None))
    assert provider._event_to_context({'id': 123, 'odds_home': 1.8, 'odds_away': 4, 'odds_draw': 3.2, 'odds_over_25': 1.9, 'odds_under_25': 1.9}, 'exact') is None


def test_handicap_probability_depends_on_line_and_selected_team():
    from app.services.daily_goal_probability import spread_probability
    easy = spread_probability(2.874, .482, -.5, 'home')
    hard = spread_probability(2.874, .482, -4.5, 'home')
    opposite = spread_probability(2.874, .482, 4.5, 'away')
    assert hard.decisive_win < .15 < easy.decisive_win
    assert hard.win + opposite.win == pytest.approx(1, abs=1e-10)
    assert hard.push == 0
    # Equal teams with no handicap: draw is refunded, decisive sides have equal probability.
    zero = spread_probability(1.2, 1.2, 0, 'home')
    assert zero.decisive_win == pytest.approx(.5) and zero.push > 0


def test_integer_total_does_not_count_refund_as_a_win():
    import math

    from app.services.daily_goal_probability import expected_value, total_probability
    row = total_probability(2, 2)
    # Independent closed-form reference: under 2 wins only at zero or one goal.
    assert row.loss == pytest.approx(3 * math.exp(-2))
    assert row.push == pytest.approx(2 * math.exp(-2))
    assert row.win + row.push + row.loss == pytest.approx(1)
    assert 1 - row.decisive_win == pytest.approx(row.loss / (1 - row.push))
    assert expected_value(.6, 1.9, .2) == pytest.approx(11.2)


@pytest.mark.parametrize('point', [-1.75, 2.25, float('nan')])
def test_unsupported_goal_lines_rejected_before_scoring(point):
    from app.services.daily_goal_probability import spread_probability, total_probability
    with pytest.raises(ValueError):
        spread_probability(1, 1, point, 'home')
    with pytest.raises(ValueError):
        total_probability(2, point)


def test_handicap_candidates_use_actual_line_in_native_factory(profile):
    from collections import defaultdict

    from app.services.daily_goal_probability import spread_probability
    from app.services.model import CandidateFactory
    now = datetime.now(UTC)
    m = match(now)
    factory = CandidateFactory(Settings(_env_file=None))
    captured = []
    factory._enriched_expected_goals = lambda *args: (2.874, .482)
    factory._candidate_from_bucket = lambda **kwargs: captured.append(kwargs)
    offers = [Offer('odds_api_io', 'Bet365', 'spreads', 'Home', 2.0, point, team_side='home') for point in [-.5, -4.5, -1.75]]
    reasons = defaultdict(int)
    factory._build_spread_candidates(m, offers, MatchContext('sstats', {}), reasons)
    assert len(captured) == 2 and reasons['unsupported_spread_line'] == 1
    assert captured[1]['model_prob'] == pytest.approx(spread_probability(2.874, .482, -4.5, 'home').decisive_win)
    assert captured[1]['model_prob'] < captured[0]['model_prob']


def test_final_candidate_rejections_are_visible_even_with_large_raw_counts(profile):
    text = render({'rejections': {'market_outside_daily_policy': 112}, 'daily_quality': {'quality_review': [{'match': 'Ciervos — Halcones', 'selection': 'Меньше', 'point': 4., 'odds': 2., 'quality': 57.178, 'reasons': ['no_bet_quality_score_guard']}]}})
    assert 'Почему финальные кандидаты' in text
    assert 'качество ниже минимальных 65' in text and '57.2' in text


def test_final_policy_ev_accounts_for_refund_probability(profile):
    now = datetime.now(UTC)
    c = candidate(now, probability=.54)
    c.odds = 2.
    c.source_summary['model_push_probability'] = .8
    tier, reasons, diagnostic = quality_decision(c, {'odds_sources_count': 1, 'context_sources_count': 1, 'books_count': 1}, now=now)
    assert diagnostic['canonical_ev_pct'] == pytest.approx(1.6)
    assert 'below_b_quality' in reasons


def test_large_negative_handicap_has_negative_value_at_short_price(profile):
    from collections import defaultdict

    from app.services.model import CandidateFactory
    factory = CandidateFactory(Settings(_env_file=None))
    factory._enriched_expected_goals = lambda *args: (2.874, .482)
    m = match(datetime.now(UTC))
    offer = Offer('odds_api_io', 'Bet365', 'spreads', 'Home', 2.5, -4.5, team_side='home')
    bets = factory._build_spread_candidates(m, [offer], MatchContext('sstats', {}, confidence=80), defaultdict(int))
    assert len(bets) == 1
    assert bets[0].model_probability < .15
    assert bets[0].ev_pct < 0
    assert bets[0].source_summary['context_sources_count'] == 1


def test_calibration_preserves_refund_aware_expected_value(profile):
    from app.services.quality import PredictionQualityService
    c = SimpleNamespace(adjusted_probability=.6, odds=1.9, market_probability=.5, source_summary={'model_push_probability': .2}, confidence=75, publication_score=20, reasons=[])
    PredictionQualityService(Settings(_env_file=None))._apply_probability_adjustment(c, -.05)
    assert c.adjusted_probability == pytest.approx(.55)
    assert c.ev_pct == pytest.approx(3.6)


def test_sstats_alias_and_weather_are_not_extra_sporting_apis(profile):
    from app.services.model import CandidateFactory
    factory = CandidateFactory(Settings(_env_file=None))
    m = match(datetime.now(UTC))
    ctx = MatchContext('sstats_form', {}, expected_home=1, expected_away=1, confidence=80, details={'merged_sources': ['sstats', 'sstats_form', 'weather']})
    offer = Offer('odds_api_io', 'Bet365', 'totals', 'Under', 2., 2.5)
    c = factory._candidate_from_bucket(match=m, family='totals', selection='Under', point=2.5, offers=[offer], market_prob=.5, model_prob=.65, reasons=[], expected_home=1., expected_away=1., model_mode='xg_total', context=ctx)
    assert c.source_summary['context_sources'] == ['sstats']
    assert c.source_summary['context_sources_count'] == 1


def test_publication_contract_does_not_restore_sstats_alias_as_confirmation(profile):
    from app.services.coverage_contract import evaluate_publish_candidate, sync_candidate_publish_coverage
    c = SimpleNamespace(source_summary={'context_source': 'sstats_form', 'context_sources': ['sstats', 'sstats_form', 'weather'], 'context_sources_count': 3, 'sources': ['odds_api_io'], 'books': ['Bet365']}, books_count=1, sources_count=1)
    sync_candidate_publish_coverage(c, Settings(_env_file=None))
    assert c.source_summary['context_sources'] == ['sstats']
    assert c.source_summary['context_sources_count'] == 1
    c.source_summary = {'context_source': 'weather', 'context_sources': ['weather'], 'context_sources_count': 99, 'sources': ['odds_api_io'], 'books': ['Bet365']}
    decision = evaluate_publish_candidate(c, Settings(_env_file=None))
    assert not decision.passed
    assert decision.report['context_sources_count'] == 0


def miami_candidate(now):
    from app.schemas import CandidateBet
    return CandidateBet(match_key='miami', sport_key='soccer', league_name='USL Championship', home_team='Tampa Bay Rowdies', away_team='Miami FC', commence_time=now + timedelta(hours=2), family='spreads', selection='Miami FC', selection_key='away', odds=2.75, fair_odds=1/.43, implied_probability=1/2.75, market_probability=1/2.75, consensus_probability=1/2.75, model_probability=.682, final_probability=.43, adjusted_probability=.43, edge_pct=6.6, ev_pct=18.2, confidence=62.1, books_count=1, sources_count=1, model_mode='xg_spread', point=.5, team_side='away', expected_home=1.29, expected_away=1.54, source_summary={'publication_tier': 'B', 'quality_score': 75.8, 'context_sources_count': 1, 'odds_sources_count': 1, 'model_push_probability': 0.})


def test_half_goal_forecast_shows_one_tier_and_no_refund(profile):
    from app.services.telegram import TelegramPublisher
    c = miami_candidate(datetime.now(UTC))
    text = TelegramPublisher(Settings(_env_file=None)).render_message([c])
    assert 'B-tier' in text and 'Ф2(+0.5)' in text
    assert 'Профиль сигнала: C' not in text
    assert 'с учётом возврата' not in text
    assert 'приоритет — варианты с 2+' not in text
    assert 'спортивного контекста 1' in text
    assert '4 часа' in text


def test_restored_empty_odds_are_retried_once_near_kickoff(tmp_path):
    now = datetime(2026, 10, 4, 0, tzinfo=UTC)
    r = DailyMatchRegistry(tmp_path/'registry.json', now)
    m = match(now, 100)
    r.sync([m])
    r.record('odds_api_io', 'offers', [m], {}, {}, observed_at=now)
    entry = r.data['matches'][match_identity(m)]
    # Cached attempts from the previous version used a two-hour backoff.
    entry['attempts']['odds_api_io:offers']['retry_after'] = (now + timedelta(hours=2)).isoformat()
    r.now = now + timedelta(minutes=29)
    assert r.targets('odds_api_io', 'offers') == []
    r.now = now + timedelta(minutes=30)
    assert r.targets('odds_api_io', 'offers')[0].match_key == m.match_key
    r.record('odds_api_io', 'offers', [m], {}, {}, observed_at=r.now)
    assert r.targets('odds_api_io', 'offers') == []


def test_auth_failure_is_not_retried_by_urgent_odds_rule(tmp_path):
    now = datetime(2026, 10, 4, 0, tzinfo=UTC)
    r = DailyMatchRegistry(tmp_path/'registry.json', now)
    m = match(now, 100)
    r.sync([m])
    r.record('odds_api_io', 'offers', [m], {}, {'auth_error': True}, observed_at=now)
    r.now = now + timedelta(minutes=30)
    assert r.targets('odds_api_io', 'offers') == []


def test_report_next_day_not_yet_due_is_not_a_failure(profile):
    text = render({'daily_quality': {'next_day_inventory': 0}})
    assert 'будет подготовлен вечером' in text
    assert 'следующего дня: 0/300' not in text


def test_same_match_cannot_be_published_in_another_market_next_run(profile, tmp_path):
    from collections import Counter
    now = datetime.now(UTC)
    runner = DailyQualityRunner.__new__(DailyQualityRunner)
    runner.settings = SimpleNamespace(max_picks_per_run=2, publish_dry_run=True)
    runner.registry = DailyMatchRegistry(tmp_path/'registry.json', now)
    runner.registry.data['published'] = [{'match_id': 'miami-id', 'tier': 'B'}]
    runner.daily_rejections = Counter()
    c = miami_candidate(now)
    c.source_summary['registry_match_id'] = 'miami-id'
    c.stake_amount = 2.5
    c.bankroll_snapshot = 1000
    assert runner._select_publishable_candidates([c]) == []
    assert runner.daily_rejections['already_published_match'] == 1


def test_acknowledged_next_day_match_retains_marker_after_midnight(tmp_path):
    now = datetime(2026, 10, 3, 20, 30, tzinfo=UTC)
    r = DailyMatchRegistry(tmp_path/'registry.json', now)
    m = match(now, 120)
    r.sync([m])
    identity = match_identity(m)
    r.data['published'] = [{'match_id': identity, 'tier': 'B', 'at': now.isoformat()}]
    r.save()
    next_day = DailyMatchRegistry(r.path, datetime(2026, 10, 3, 21, 1, tzinfo=UTC))
    assert next_day.data['published'] == []  # Counters reflect actual sending day.
    assert next_day.data['matches'][identity]['publication']['match_id'] == identity


def test_handicap_market_pairs_opposite_signed_lines(profile):
    from app.services.model import CandidateFactory
    factory = CandidateFactory(Settings(_env_file=None))
    away = Offer('odds_api_io', 'Bet365', 'spreads', 'Miami FC', 2.75, .5, team_side='away')
    home = Offer('odds_api_io', 'Bet365', 'spreads', 'Tampa', 1.425, -.5, team_side='home')
    wrong_home = Offer('odds_api_io', 'Bet365', 'spreads', 'Tampa', 1.05, .5, team_side='home')
    p = factory._fair_market_probability_spreads([away], [home, away, wrong_home], away.selection, .5, 'away')
    expected = (1/2.75) / (1/2.75 + 1/1.425)
    assert p == pytest.approx(expected)
    opposite = factory._fair_market_probability_spreads([home], [home, away, wrong_home], home.selection, -.5, 'home')
    assert p + opposite == pytest.approx(1)


@pytest.mark.parametrize('scale', [1, .01])
def test_bzzoiro_probability_units_do_not_inflate_expected_goals(profile, scale):
    from app.providers.bzzoiro import BzzoiroContextProvider
    from app.utils import over_probability_from_lambda
    row = {'prob_home_win': 15.9 * scale, 'prob_away_win': 62.5 * scale, 'prob_draw': 21.6 * scale,
           'prob_over_25': 55.4 * scale, 'prob_over_35': 33.7 * scale, 'confidence': .6252}
    context = BzzoiroContextProvider(Settings())._prediction_to_context(row, {}, 'exact')
    assert context.home_win_probability == pytest.approx(.159)
    assert context.away_win_probability == pytest.approx(.625)
    assert 2.7 < context.expected_home + context.expected_away < 3.1
    assert over_probability_from_lambda(context.expected_home + context.expected_away, 2.5) == pytest.approx(.554, abs=.001)
    assert context.details['probability_units'] == 'fraction'


def test_context_blend_normalizes_percent_and_fraction(profile):
    runner = DailyQualityRunner.__new__(DailyQualityRunner)
    runner.settings = Settings()
    a = MatchContext('sstats_form', {}, expected_home=1, expected_away=1, home_win_probability=.4, away_win_probability=.3, confidence=65)
    b = MatchContext('bzzoiro', {}, expected_home=1, expected_away=1, home_win_probability=40, away_win_probability=30, confidence=65)
    merged = runner._blend_contexts(a, b)
    assert merged.home_win_probability == pytest.approx(.4)
    assert merged.away_win_probability == pytest.approx(.3)


def test_cached_weather_does_not_restore_old_sporting_estimates():
    base = MatchContext('sstats_form', {}, expected_home=1., expected_away=1.5, home_win_probability=.4, confidence=65, details={'merged_sources': ['sstats_form']})
    cached = MatchContext('ensemble', {}, expected_home=2., expected_away=3.75, home_win_probability=8., confidence=67, details={'weather_total_factor': .9, 'weather_source': 'weatherapi', 'weather_adjustment_reasons': ['wind'], 'merged_sources': ['sstats_form', 'bzzoiro']})
    updated = DailyQualityRunner._reapply_cached_weather(base, cached)
    assert updated.expected_home == pytest.approx(.9)
    assert updated.expected_away == pytest.approx(1.35)
    assert updated.home_win_probability == .4
    assert updated.details['merged_sources'] == ['sstats_form']
    assert updated.confidence == pytest.approx(65.8)
    assert base.expected_home == 1.


def test_inventory_report_does_not_invent_late_evening():
    text = render({'current_time_local': '2026-10-07T10:04:00+03:00', 'daily_quality': {'coverage': {'inventory': 183}}})
    assert 'поздно вечером' not in text
    assert 'пока дали меньше матчей' in text


def test_sstats_inventory_uses_date_range_and_nested_league(profile, monkeypatch):
    import httpx

    import scripts.build_day_inventory_core as core
    for key in ['ALL_PROXY', 'HTTP_PROXY', 'HTTPS_PROXY', 'all_proxy', 'http_proxy', 'https_proxy']:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('SSTATS_API_KEY', 'test-placeholder')
    requests = []
    rows = [
        {'id': 11, 'date': '2026-10-06T22:30:00Z', 'homeTeam': {'name': 'Home'}, 'awayTeam': {'name': 'Away'}, 'season': {'league': {'name': 'Emperor Cup'}}},
        {'id': 12, 'date': '2026-10-07T21:30:00Z', 'homeTeam': {'name': 'Next Home'}, 'awayTeam': {'name': 'Next Away'}},
    ]
    async def fake_get(self, url, **kwargs):
        requests.append(kwargs['params'])
        return httpx.Response(200, json={'data': rows}, request=httpx.Request('GET', url))
    monkeypatch.setattr(httpx.AsyncClient, 'get', fake_get)
    matches, stats = asyncio.run(core.fetch_sstats(Settings(), '2026-10-07'))
    assert requests[0]['from'] == '2026-10-07T00:00:00+03:00'
    assert requests[0]['to'] == '2026-10-08T00:00:00+03:00'
    assert 'Date' not in requests[0]
    assert [m.source_event_id for m in matches] == ['11']
    assert matches[0].league_name == 'Emperor Cup'
    assert stats['rows_fetched'] == 2


@pytest.mark.parametrize('count,revision,minutes,due', [(183, 4, 119, False), (183, 4, 120, True), (300, 4, 180, False), (183, 3, 1, True)])
def test_incomplete_inventory_refresh_is_bounded(count, revision, minutes, due):
    from scripts.daily_inventory_refresh_due import refresh_due
    now = datetime.now(UTC)
    payload = {'matches': [{}] * count, 'daily_inventory_revision': revision, 'updated_at_utc': (now - timedelta(minutes=minutes)).isoformat()}
    assert refresh_due(payload, now) == due


def test_report_explains_unresolved_published_risk():
    text = render({'overdue_published_bets': [{'match': 'Tampa — Miami', 'stake_amount': 2.5}], 'daily_quality': {'coverage': {'inventory': 300}}})
    assert 'старые опубликованные ставки: 1, сумма 2.50' in text


def test_restored_bzzoiro_context_is_rebuilt_without_network(profile, tmp_path, monkeypatch):
    from app.providers.bzzoiro import BzzoiroContextProvider
    now = datetime.now(UTC)
    runner = DailyQualityRunner.__new__(DailyQualityRunner)
    runner.settings = Settings()
    runner.registry = DailyMatchRegistry(tmp_path / 'registry.json', now)
    runner.work_plan = {}
    m = match(now)
    runner.registry.sync([m])
    runner.inventory_matches = runner.registry.matches()
    row = {'prob_home_win': 15.9, 'prob_away_win': 62.5, 'prob_over_25': 55.4}
    old = MatchContext('bzzoiro', {'prediction': row, 'event': {}}, expected_home=1.54, expected_away=3.75, home_win_probability=15.9, away_win_probability=62.5, details={'bzzoiro_match_quality': 'exact'})
    runner.registry.record('bzzoiro', 'context', [m], {m.match_key: old}, {}, observed_at=now)
    async def fail_if_fetch(*args):
        raise AssertionError('Cached migration must not call the network')
    provider = BzzoiroContextProvider(Settings())
    monkeypatch.setattr(provider, 'fetch_context', fail_if_fetch)
    data, _, _ = asyncio.run(runner._fetch_provider(provider, 'fetch_context', [], empty_data={}))
    assert data[m.match_key].expected_home + data[m.match_key].expected_away == pytest.approx(2.9, abs=.002)
    assert data[m.match_key].home_win_probability == pytest.approx(.159)
    assert runner.registry.observation(m, 'context') == now.isoformat()


def test_sstats_history_upper_bound_includes_last_requested_day(profile, monkeypatch):
    import httpx

    from app.providers.sstats import SStatsContextProvider
    provider = SStatsContextProvider(Settings())
    requests = []
    async def response(client, url, *, params, stats):
        requests.append(params)
        return httpx.Response(200, json={'data': [{'id': 1}]})
    monkeypatch.setattr(provider, '_request_with_retries', response)
    asyncio.run(provider._fetch_rows_window(None, '2026-10-01', '2026-10-07', {'payload_shapes': []}))
    assert requests[0]['from'] == '2026-10-01'
    assert requests[0]['to'] == '2026-10-08'


def test_daily_weather_requires_a_real_city(profile):
    from app.providers.weather_common import WeatherContextEnricher
    weather = WeatherContextEnricher(Settings())
    m = match(datetime.now(UTC))
    m.home_team = 'Urawa Red Diamonds'
    m.league_name = 'Japan - Emperor Cup'
    assert weather._location_from_fixture(m, {}) is None
    fixture = {'fixture': {'venue': {'city': 'Saitama'}}, 'league': {'country': 'Japan'}}
    assert weather._location_from_fixture(m, fixture)['query'] == 'Saitama, Japan'


def test_daily_weather_rejects_wrong_country(profile, monkeypatch):
    from app.providers.weather_common import WeatherContextEnricher
    weather = WeatherContextEnricher(Settings())
    weather.weatherapi_key = 'test-placeholder'
    weather.openweather_enabled = False
    monkeypatch.setattr(weather, '_load_cache', lambda: {})
    monkeypatch.setattr(weather, '_write_cache', lambda cache: None)
    async def payload(*args):
        return {'source': 'weatherapi', 'city': 'Urawa', 'country': 'Sri Lanka', 'temp_c': 30}
    monkeypatch.setattr(weather, '_fetch_weatherapi', payload)
    ctx = MatchContext('sstats', {}, expected_home=1., expected_away=1.)
    m = match(datetime.now(UTC))
    fixture = {'fixture': {'venue': {'city': 'Saitama'}}, 'league': {'country': 'Japan'}}
    updated, stats = asyncio.run(weather.enrich_context(None, m, fixture, ctx))
    assert updated is ctx
    assert stats['reason'] == 'location_country_mismatch'
    assert not stats.get('enriched')


def test_registry_ignores_unverified_restored_weather(profile, tmp_path):
    now = datetime.now(UTC)
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    m = match(now)
    r.sync([m])
    weather = MatchContext('sstats', {}, expected_home=1., expected_away=1., details={'weather_country': 'Sri Lanka'})
    r.record('weather', 'context', [m], {m.match_key: weather}, {}, observed_at=now)
    assert r.cached('weather', 'context', m) is None
    assert r.coverage()['weather'] == 0


def test_report_does_not_treat_prefetch_as_model_failure():
    text = render({'daily_quality': {'coverage': {'inventory': 300}}, 'rejections': {'match_not_found': 32, 'ev_below_threshold': 33, 'confidence_below_threshold': 24}})
    assert 'ценность ниже порога: 33' in text
    assert 'недостаточная уверенность модели: 24' in text
    assert 'дополнительная проверка модели или цены: 32' not in text


def _sstats_market_row(m):
    return {'id': 456, 'date': m.commence_time.isoformat(), 'homeTeam': {'name': m.home_team}, 'awayTeam': {'name': m.away_team}, 'season': {'league': {'name': m.league_name}}, 'odds': [{'marketId': 1, 'odds': [{'name': 'Home', 'value': 1.6}, {'name': 'Away', 'value': 4.5}]}]}


@pytest.fixture
def offline_http(monkeypatch):
    # Calls are mocked; constructing httpx must not depend on the host proxy extras.
    for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.delenv(key, raising=False)


def test_sstats_current_odds_do_not_replace_real_team_form(profile, offline_http, monkeypatch):
    from app.providers.sstats import SStatsContextProvider
    now = datetime.now(UTC)
    m = match(now)
    rows = [_sstats_market_row(m)]
    for day in range(1, 7):
        for team in [m.home_team, m.away_team]:
            rows.append({'date': (now - timedelta(days=day)).isoformat(), 'homeTeam': {'name': team}, 'awayTeam': {'name': f'Opponent {day}'}, 'season': {'league': {'name': m.league_name}}, 'homeResult': 2, 'awayResult': 1, 'statusName': 'Finished'})
    provider = SStatsContextProvider(Settings(_env_file=None, sstats_api_key='test'))
    async def fetch(*args):
        provider._daily_source_observed_at = now.isoformat()
        return rows
    monkeypatch.setattr(provider, '_fetch_rows', fetch)
    contexts, stats, _ = asyncio.run(provider.fetch_context([m]))
    ctx = contexts[m.match_key]
    assert ctx.source == 'sstats_form'
    assert ctx.details['home_recent_count'] == ctx.details['away_recent_count'] == 6
    assert stats['market_only_rows_skipped'] == 1
    assert stats['team_form_contexts_built'] == 1


def test_sstats_market_only_row_is_not_sporting_context(profile, offline_http, monkeypatch):
    from app.providers.sstats import SStatsContextProvider
    m = match(datetime.now(UTC))
    provider = SStatsContextProvider(Settings(_env_file=None, sstats_api_key='test'))
    async def fetch(*args, **kwargs):
        return [_sstats_market_row(m)]
    monkeypatch.setattr(provider, '_fetch_rows', fetch)
    contexts, stats, _ = asyncio.run(provider.fetch_context([m]))
    assert contexts == {} and stats['market_only_rows_skipped'] == 1


def test_sstats_legacy_market_cache_invalidated_and_requeued(profile, tmp_path):
    from app.providers.sstats import SStatsContextProvider
    now = datetime.now(UTC)
    m = match(now)
    provider = SStatsContextProvider(Settings(_env_file=None))
    ctx = provider._row_to_context(_sstats_market_row(m))
    ctx.details.pop('expected_goals_basis')  # Persisted before this fix.
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    r.sync([m])
    r.record('sstats', 'context', [m], {m.match_key: ctx}, {}, observed_at=now)
    assert r.cached('sstats', 'context', m) is None
    assert r.targets('sstats', 'context') == [r.matches()[0]]
    assert r.coverage()['context'] == r.coverage()['collected_context'] == 0


def test_sstats_provider_goals_remain_independent_of_odds(profile):
    from app.providers.sstats import SStatsContextProvider, market_only_context
    row = _sstats_market_row(match(datetime.now(UTC)))
    row.update({'ExpectedGoalsHome': 1.3, 'ExpectedGoalsAway': 1.6})
    ctx = SStatsContextProvider(Settings(_env_file=None))._row_to_context(row)
    assert (ctx.expected_home, ctx.expected_away) == (1.3, 1.6)
    assert ctx.home_win_probability is ctx.away_win_probability is None
    assert not market_only_context(ctx)


def test_report_prioritizes_actual_candidate_blockers():
    text = render({'candidates_model_evaluated': 104, 'daily_quality': {}, 'rejections': {'unsupported_total_line': 140, 'market_outside_daily_policy': 88, 'unsupported_spread_line': 80, 'unsupported_team_total_line': 2, 'missing_context_totals': 90, 'ev_below_threshold': 48, 'non_core_confidence_guard': 21, 'probability_below_threshold': 31}})
    assert 'Рассчитано вариантов ставок: 104' in text
    assert 'вероятность исхода ниже порога модели: 31' in text
    assert 'ценность ниже порога: 48' in text
    assert 'Отдельно пропущены неподдерживаемые рынки и линии: 310' in text


def test_report_separates_live_picks_from_empty_reserve():
    summary = {'daily_quality': {'selected': [
        {'match': 'Celtic — Hearts', 'tier': 'B', 'odds': 1.51, 'quality': 74.1}
    ]}, 'reserve_markets': {'evaluated': 266, 'passed_model': 21,
                           'rejections': {'bad_historical_segment_guard': 21}}}
    text = render(summary)
    assert text.index('📨 Опубликованные прогнозы') < text.index('Celtic — Hearts') < text.index('🧪 Резерв')
    assert 'Рассчитано вариантов: 266; первичный отбор прошли: 21.' in text
    assert 'Не допущены в резерв: неблагоприятные результаты похожих прогнозов — 21.' in text


def test_report_chunks_preserve_words_content_and_telegram_unicode_budget():
    from scripts.send_daily_quality_report import split_report
    text = ('📡 Источники линии\nС учётом свежего кеша: без повторного подсчёта матчей.\n\n' * 100)
    chunks = split_report(text)
    assert len(chunks) > 1 and ''.join(chunks) == text
    assert all(len(chunk.encode('utf-16-le')) // 2 <= 3500 for chunk in chunks)
    assert all(chunk.endswith('\n') for chunk in chunks[:-1])
    # A malformed single long line must still make progress within the limit.
    long_line = '🔥' * 4000
    chunks = split_report(long_line)
    assert ''.join(chunks) == long_line
    assert all(len(chunk.encode('utf-16-le')) // 2 <= 3500 for chunk in chunks)


def test_settlement_sstats_includes_end_date(profile, offline_http, monkeypatch):
    import httpx

    from app.services.settlement import SettlementService
    requested = []
    async def get(self, url, **kwargs):
        requested.append(kwargs['params'])
        return httpx.Response(200, request=httpx.Request('GET', url), json={'data': []})
    monkeypatch.setattr(httpx.AsyncClient, 'get', get)
    service = SettlementService(Settings(_env_file=None, sstats_api_key='test'))
    asyncio.run(service._fetch_sstats_rows('2026-10-02', '2026-10-07'))
    assert requested[0]['from'] == '2026-10-02'
    assert requested[0]['to'] == '2026-10-08'


def test_daily_prefilter_counts_calculated_bets_and_names_probability_guard(profile):
    from collections import defaultdict

    from app.services.model import CandidateFactory
    factory = CandidateFactory(Settings(_env_file=None))
    c = SimpleNamespace(family='totals', adjusted_probability=.2, model_probability=.2, confidence=90., edge_pct=1., ev_pct=1., source_summary={})
    reasons = defaultdict(int)
    assert factory._filter_and_rank([c], reasons) == []
    assert factory.prefilter_candidates_count == 1
    assert reasons == {'probability_below_threshold': 1}


def non_core_candidate(now, confidence=65):
    c = miami_candidate(now)
    c.league_name = 'Independent Test Cup'
    c.confidence = confidence
    c.ev_pct = 4.
    c.edge_pct = 3.
    c.publication_score = 30.
    c.source_summary['context_source'] = 'sstats_form'
    c.analysis = {'flags': ['form']}
    return c


@pytest.mark.parametrize('confidence,passed', [(59.9, False), (60, True), (65, True), (69, True)])
def test_daily_non_core_prefilter_obeys_b_confidence_floor(profile, confidence, passed):
    from collections import defaultdict

    from app.services.model import CandidateFactory
    c = non_core_candidate(datetime.now(UTC), confidence)
    reasons = defaultdict(int)
    result = CandidateFactory(Settings(_env_file=None))._filter_and_rank([c], reasons)
    assert bool(result) == passed
    assert reasons.get('non_core_confidence_guard', 0) == (0 if passed else 1)


def test_legacy_non_core_thresholds_preserved(profile, monkeypatch):
    from collections import defaultdict

    from app.services.model import CandidateFactory
    monkeypatch.delenv('PUBLICATION_PROFILE')
    c = non_core_candidate(datetime.now(UTC), 65)
    c.books_count = 2
    c.edge_pct = 10.
    c.ev_pct = 15.
    reasons = defaultdict(int)
    assert CandidateFactory(Settings(_env_file=None))._filter_and_rank([c], reasons) == []
    assert reasons['non_core_confidence_guard'] == 1


def test_daily_shortlist_defers_match_and_league_caps_until_quality(profile):
    from collections import defaultdict
    from dataclasses import replace

    from app.services.model import CandidateFactory
    now = datetime.now(UTC)
    first = non_core_candidate(now)
    alternative = replace(first, point=1.5, publication_score=29.)
    other = replace(first, match_key='other', home_team='Other', publication_score=28.)
    settings = Settings(_env_file=None, max_non_core_picks_per_run=1, max_picks_per_league=1, max_picks_per_family=1, max_internal_candidates_per_run=1)
    reasons = defaultdict(int)
    result = CandidateFactory(settings)._filter_and_rank([first, alternative, other], reasons)
    assert result == [first, alternative, other]
    assert not reasons


def test_daily_final_selection_still_limits_two_and_one_per_match(profile, tmp_path):
    now = datetime.now(UTC)
    runner = DailyQualityRunner.__new__(DailyQualityRunner)
    runner.settings = Settings(_env_file=None, max_picks_per_run=2)
    runner.registry = DailyMatchRegistry(tmp_path / 'registry.json', now)
    first = non_core_candidate(now)
    first.stake_amount = 20.
    first.bankroll_snapshot = 1000.
    first.source_summary['publication_tier'] = 'B'
    first.source_summary['registry_match_id'] = 'first'
    from dataclasses import replace
    alternative = replace(first, source_summary={**first.source_summary, 'quality_score': 70.})
    second = replace(first, match_key='second', source_summary={**first.source_summary, 'registry_match_id': 'second'})
    third = replace(first, match_key='third', source_summary={**first.source_summary, 'registry_match_id': 'third'})
    picked = runner._select_publishable_candidates([first, alternative, second, third])
    assert len(picked) == 2
    assert len({c.match_key for c in picked}) == 2
    assert all(c.stake_amount == 2.5 for c in picked)


@pytest.mark.parametrize('mode', ['page_count', 'total_count', 'no_count'])
def test_settlement_reads_second_page_after_full_batch(profile, offline_http, monkeypatch, mode):
    import httpx

    from app.services.settlement import SettlementService
    calls = []
    async def get(self, url, **kwargs):
        offset = kwargs['params']['offset']
        calls.append(offset)
        rows = [{'id': n, 'date': '2026-10-07T10:00:00Z'} for n in range(offset, 1000 if offset == 0 else 1001)]
        payload = {'data': rows}
        if mode == 'page_count':
            payload.update(count=len(rows), TotalCount=1001)
        if mode == 'total_count':
            payload['count'] = 1001
        return httpx.Response(200, request=httpx.Request('GET', url), json=payload)
    monkeypatch.setattr(httpx.AsyncClient, 'get', get)
    service = SettlementService(Settings(_env_file=None, sstats_api_key='test'))
    rows = asyncio.run(service._fetch_sstats_rows('2026-10-02', '2026-10-07'))
    assert len(rows) == 1001 and calls == [0, 1000]
    assert service.sstats_fetch_stats['complete']


def test_settlement_preserves_received_rows_on_later_failure(profile, offline_http, monkeypatch):
    import httpx

    from app.services.settlement import SettlementService
    async def get(self, url, **kwargs):
        request = httpx.Request('GET', url)
        if kwargs['params']['offset']:
            raise httpx.ConnectError('offline test', request=request)
        return httpx.Response(200, request=request, json={'count': 1000, 'data': [{'id': n} for n in range(1000)]})
    monkeypatch.setattr(httpx.AsyncClient, 'get', get)
    service = SettlementService(Settings(_env_file=None, sstats_api_key='test'))
    assert len(asyncio.run(service._fetch_sstats_rows('2026-10-02', '2026-10-07'))) == 1000
    assert not service.sstats_fetch_stats['complete']
    assert service.sstats_fetch_stats['stop_reason'] == 'request_failed'


def test_settlement_request_budget_is_visible(profile, offline_http, monkeypatch):
    import httpx

    from app.services.settlement import SettlementService
    monkeypatch.setenv('SETTLEMENT_SSTATS_MAX_REQUESTS_PER_RUN', '1')
    async def get(self, url, **kwargs):
        return httpx.Response(200, request=httpx.Request('GET', url), json={'count': 1000, 'data': [{'id': n} for n in range(1000)]})
    monkeypatch.setattr(httpx.AsyncClient, 'get', get)
    service = SettlementService(Settings(_env_file=None, sstats_api_key='test'))
    asyncio.run(service._fetch_sstats_rows('2026-10-02', '2026-10-07'))
    assert service.sstats_fetch_stats['requests'] == 1
    assert service.sstats_fetch_stats['stop_reason'] == 'request_budget'
    text = render({'settlement': {'sstats_fetch': service.sstats_fetch_stats}, 'daily_quality': {}})
    assert 'Результаты проверены частично' in text


def test_sstats_conflicting_same_day_history_is_excluded(profile, tmp_path):
    from app.providers.sstats import SStatsContextProvider, conflicting_history_indices
    now = datetime.now(UTC)
    rows = [{'opponent': 'Everton', 'league': 'Copa Chile', 'start': now - timedelta(days=3), 'goals_for': 1, 'goals_against': 1}, {'opponent': 'Everton', 'league': 'Copa Chile', 'start': now - timedelta(days=3, hours=3), 'goals_for': 1, 'goals_against': 0}, {'opponent': 'Everton', 'league': 'Copa Chile', 'start': now - timedelta(days=10), 'goals_for': 2, 'goals_against': 0}]
    assert conflicting_history_indices(rows) == {0, 1}
    provider = SStatsContextProvider(Settings(_env_file=None))
    assert provider._select_recent_rows(rows, league_name='Copa Chile', before=now, limit=8) == [rows[2]]
    m = match(now)
    ctx = MatchContext('sstats_form', {'home_recent': [{**row, 'team': m.home_team} for row in rows], 'away_recent': [{'team': m.away_team, 'start': now - timedelta(days=1)}]}, expected_home=1, expected_away=1)
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    r.sync([m])
    r.record('sstats', 'context', [m], {m.match_key: ctx}, {}, observed_at=now)
    assert r.cached('sstats', 'context', m) is None
    assert r.targets('sstats', 'context')


@pytest.mark.parametrize('status', ['2', '6', '7', '12', '13', '14', '15', '17', '19', 'In Progress', ''])
def test_settlement_does_not_grade_unfinished_scores(profile, monkeypatch, status):
    from app.services.settlement import SettlementService
    now = datetime(2026, 10, 7, 18, tzinfo=UTC)
    service = SettlementService(Settings(_env_file=None, sstats_api_key='test'))
    row = {'_settlement_source': 'sstats', 'status': status, 'date': (now - timedelta(hours=4)).isoformat(), 'homeTeam': {'name': 'Home'}, 'awayTeam': {'name': 'Away'}, 'homeResult': 0, 'awayResult': 0}
    async def fetch(*args):
        return [row]
    monkeypatch.setattr(service, '_fetch_sstats_rows', fetch)
    bet = {'status': 'pending', 'commence_time': row['date'], 'home_team': 'Home', 'away_team': 'Away', 'family': 'totals', 'selection': 'Over', 'point': 2.5, 'odds': 2, 'stake_amount': 5}
    result = asyncio.run(service.settle_pending_bets([bet], now))
    assert result['items'] == []
    assert result['reasons'] == {'result_not_final': 1}


@pytest.mark.parametrize('status', ['8', '9', '10'])
def test_settlement_accepts_only_terminal_sstats_codes(status):
    from app.services.settlement import SettlementService
    assert SettlementService._row_is_finished({'_settlement_source': 'sstats', 'status': status})


@pytest.mark.parametrize('row', [
    {'_settlement_source': 'sstats', 'status': 10, 'homeResult': 2, 'awayResult': 2, 'homeFTResult': 1, 'awayFTResult': 1},
    {'_settlement_source': 'api_football', 'fixture': {'status': {'short': 'PEN'}}, 'goals': {'home': 2, 'away': 2}, 'score': {'fulltime': {'home': 1, 'away': 1}, 'penalty': {'home': 5, 'away': 4}}},
    {'_settlement_source': 'football_data', 'status': 'FINISHED', 'score': {'duration': 'PENALTY_SHOOTOUT', 'regularTime': {'home': 1, 'away': 1}, 'fullTime': {'home': 7, 'away': 6}}},
])
def test_settlement_uses_regulation_score_after_extra_time(row):
    from app.services.settlement import SettlementService
    assert SettlementService._row_is_finished(row)
    assert SettlementService._extract_result(row, 'home') == 1
    assert SettlementService._extract_result(row, 'away') == 1


@pytest.mark.parametrize('row', [
    {'_settlement_source': 'sstats', 'status': 9, 'homeResult': 3, 'awayResult': 2},
    {'_settlement_source': 'api_football', 'fixture': {'status': {'short': 'AET'}}, 'goals': {'home': 3, 'away': 2}},
    {'_settlement_source': 'football_data', 'status': 'FINISHED', 'score': {'duration': 'EXTRA_TIME', 'fullTime': {'home': 3, 'away': 2}}},
])
def test_settlement_waits_for_regulation_score_after_extra_time(row):
    from app.services.settlement import SettlementService
    assert SettlementService._extract_result(row, 'home') is None
    assert SettlementService._extract_result(row, 'away') is None


def test_settlement_final_row_wins_over_live_copy(profile):
    from app.services.settlement import SettlementService
    service = SettlementService(Settings(_env_file=None))
    bet = {'commence_time': '2026-10-07T10:00:00Z', 'home_team': 'Home', 'away_team': 'Away'}
    row = {'_settlement_source': 'sstats', 'date': bet['commence_time'], 'homeTeam': {'name': 'Home'}, 'awayTeam': {'name': 'Away'}, 'homeResult': 0, 'awayResult': 0}
    finished = {**row, 'status': 8, 'homeFTResult': 2, 'awayFTResult': 1}
    best, debug = service._match_row_with_debug(bet, [{**row, 'status': 19}, finished])
    assert best == finished and debug['best_has_score']


def test_matched_event_venue_reaches_weather_without_team_stadium_fallback(profile, tmp_path):
    from app.providers.weather_common import WeatherContextEnricher
    now = datetime.now(UTC)
    m = match(now)
    runner = DailyQualityRunner.__new__(DailyQualityRunner)
    runner.registry = DailyMatchRegistry(tmp_path / 'registry.json', now)
    runner.inventory_matches = [m]
    runner.registry.sync([m])
    context = MatchContext('bzzoiro', {'event': {'home_team_obj': {'venue': {'city': 'Wrong city', 'country': 'Portugal'}}, 'venue': None}})
    runner._retain_fixture_venues('bzzoiro', {m.match_key: context})
    assert 'venue' not in m.metadata
    context.payload['event']['venue'] = {'name': 'Match stadium', 'city': 'Lourosa', 'country': 'Portugal'}
    runner._retain_fixture_venues('bzzoiro', {m.match_key: context})
    location = WeatherContextEnricher(Settings(_env_file=None))._location_from_fixture(m, {})
    assert location['query'] == 'Lourosa, Portugal'
    assert runner.registry.data['matches'][match_identity(m)]['match']['metadata']['venue_source'] == 'bzzoiro'


def test_football_data_skips_fuzzy_work_for_outside_kickoffs(profile, monkeypatch):
    from app.providers.football_data import FootballDataContextProvider
    now = datetime.now(UTC)
    provider = FootballDataContextProvider(Settings(_env_file=None))
    calls = []
    def score(**kwargs):
        calls.append(kwargs)
        return 100, 'exact', None, None
    monkeypatch.setattr('app.providers.football_data.score_event_match_variants', score)
    near = match(now)
    far = match(now + timedelta(days=3))
    event = {'commence_time': near.commence_time, 'home': near.home_team, 'away': near.away_team, 'league': near.league_name}
    assert provider._match_event(event, [far, near])[0] is near
    assert len(calls) == 1


def test_football_data_uses_standings_and_archives_bounded_history(profile, monkeypatch):
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.delenv(name, raising=False)
    from app.providers.football_data import FootballDataContextProvider
    now = datetime.now(UTC)
    m = match(now)
    provider = FootballDataContextProvider(Settings(_env_file=None, football_data_api_key='fake'))
    calls = []
    row = {'competition': {'code': 'PL'}}
    async def fetch(client, path, stats, **kwargs):
        calls.append(path)
        return {'matches': [row]} if path == '/matches' else {'standings': [{'table': [{'team': {'id': 1}}]}]}
    monkeypatch.setattr(provider, '_fetch_json', fetch)
    monkeypatch.setattr(provider, '_row_to_event', lambda r: {'competition_ref': 'PL', 'competition_type': 'LEAGUE'})
    monkeypatch.setattr(provider, '_match_event', lambda event, matches: (m, 100, 'exact', None))
    monkeypatch.setattr(provider, '_build_context_from_standings', lambda *args: MatchContext('football_data', {}, expected_home=1, expected_away=1))
    contexts, stats, _ = asyncio.run(provider.fetch_context([m]))
    assert m.match_key in contexts
    assert calls == ['/matches', '/competitions/PL/standings', '/competitions/PL/matches']
    assert stats['history_requests'] == 1


def test_standings_coverage_counts_both_real_teams_in_restored_table(tmp_path):
    now = datetime.now(UTC)
    m = match(now)
    registry = DailyMatchRegistry(tmp_path / 'registry.json', now)
    registry.sync([m])
    context = MatchContext('thesportsdb', {'home_row': {'strTeam': m.home_team}, 'away_row': {'strTeam': m.away_team}}, expected_home=1, expected_away=1, details={'thesportsdb_home_rank': 1, 'thesportsdb_away_rank': 4, 'thesportsdb_partial_context': False})
    registry.record('thesportsdb', 'context', [m], {m.match_key: context}, {}, observed_at=now)
    assert registry.coverage()['standings'] == 1
    context.details['thesportsdb_partial_context'] = True
    registry.record('thesportsdb', 'context', [m], {m.match_key: context}, {}, observed_at=now)
    assert registry.coverage()['standings'] == 1  # Keep the previous complete, still-fresh response.
    empty_registry = DailyMatchRegistry(tmp_path / 'partial.json', now)
    empty_registry.sync([m])
    empty_registry.record('thesportsdb', 'context', [m], {m.match_key: context}, {}, observed_at=now)
    assert empty_registry.coverage()['standings'] == 0


@pytest.mark.parametrize('label', ['Totals 2H', 'Totals 1H', 'totals_2h', 'Spreads HT', 'Team Total 1st Half', 'BTTS Second Half', 'Totals Extra Time', 'Totals Q1'])
def test_sub_period_markets_never_enter_full_match_parser(profile, label):
    from app.providers.odds_api_io import OddsApiIoProvider
    provider = OddsApiIoProvider(Settings(_env_file=None))
    m = match(datetime.now(UTC))
    payload = {'bookmakers': {'Unibet': [{'name': label, 'odds': [{'hdp': 1.5, 'over': 2.20, 'under': 1.55}]}]}}
    assert provider._parse_event_odds(payload, m) == []


@pytest.mark.parametrize('full_prices,half_price', [([1.363, 1.35, 1.37], 2.20), ([1.30, 1.28, 1.33], 2.14)])
def test_oct11_half_quotes_cannot_replace_full_match_prices(profile, full_prices, half_price):
    from app.providers.odds_api_io import OddsApiIoProvider
    provider = OddsApiIoProvider(Settings(_env_file=None))
    m = match(datetime.now(UTC))
    books = {book: [{'name': 'Totals', 'odds': [{'hdp': 1.5, 'over': price, 'under': 3.0}]}]
             for book, price in zip(['Bet365', '1xbet', 'Betano'], full_prices, strict=True)}
    books['Unibet'] = [{'name': 'Totals 2H', 'odds': [{'hdp': 1.5, 'over': half_price, 'under': 1.55}]}]
    offers = provider._parse_event_odds({'bookmakers': books}, m)
    over = [o for o in offers if o.selection == 'Over']
    assert len(over) == 3
    assert max(o.price for o in over) == max(full_prices)
    assert all(o.metadata['market_period'] == 'full_time' for o in offers)


def test_period_metadata_overrides_generic_market_name(profile):
    from app.providers.odds_api_io import OddsApiIoProvider
    from app.services.market_period import is_full_match_market
    provider = OddsApiIoProvider(Settings(_env_file=None))
    row = {'key': 'totals', 'name': 'Totals 2H', 'odds': [{'hdp': 1.5, 'over': 2.2}]}
    assert not provider._parse_event_odds({'bookmakers': {'Unibet': [row]}}, match(datetime.now(UTC)))
    for period in ['2H', '1H', 'unknown', 2]:
        row = {'name': 'Totals', 'period': period, 'odds': [{'hdp': 1.5, 'over': 2.2}]}
        assert not provider._parse_event_odds({'bookmakers': {'Unibet': [row]}}, match(datetime.now(UTC)))
        assert not is_full_match_market({'market_name': 'totals', 'metadata': {'market_period': period}})
    for period in ['FT', 'full_time', '90 minutes']:
        assert is_full_match_market({'market_name': 'totals', 'metadata': {'market_period': period}})


def test_old_half_market_cache_is_not_served_or_counted(profile, tmp_path):
    now = datetime.now(UTC)
    m = match(now)
    registry = DailyMatchRegistry(tmp_path / 'registry.json', now=now)
    registry.sync([m])
    entry = registry.data['matches'][match_identity(m)]
    bad = Offer('odds_api_io', 'Unibet', 'totals', 'Over', 2.2, 1.5, market_name='totals 2h')
    entry['evidence']['odds_api_io:offers'] = {'observed_at': now.isoformat(), 'payload': [asdict(bad)]}
    assert not registry.cached('odds_api_io', 'offers', m)
    assert not registry.has_role(m, 'offers')
    assert registry.coverage()['collected_line'] == 0
    assert match_identity(m) in {match_identity(target) for target in registry.targets('odds_api_io', 'offers', limit=10)}


def test_model_rejects_half_market_before_building_any_bucket(profile):
    from app.services.model import CandidateFactory
    m = match(datetime.now(UTC))
    bad = Offer('odds_api_io', 'Unibet', 'totals', 'Over', 2.2, 1.5, market_name='totals 2h')
    candidates, rejections, _ = CandidateFactory(Settings(_env_file=None)).build_candidates([m], {m.match_key: [bad]}, {})
    assert candidates == []
    assert rejections['unsupported_market_period'] == 1


def test_final_price_check_rejects_mixed_period_candidate(profile):
    from app.services.strict_price_integrity import rejection_reasons
    c = candidate(datetime.now(UTC))
    c.point, c.selection, c.bookmaker = 1.5, 'Over', 'Unibet'
    c.raw_bucket_offers = [asdict(Offer('odds_api_io', 'Unibet', 'totals', 'Over', 2.2, 1.5, market_name='totals 2h'))]
    assert 'unsupported_market_period' in rejection_reasons(c)


def test_price_outlier_is_not_confirmed_by_lower_full_match_quotes(profile):
    from app.services.strict_price_integrity import rejection_reasons
    c = candidate(datetime.now(UTC))
    c.point, c.selection, c.bookmaker, c.odds = 2.5, 'Over', 'Unibet', 2.20
    c.raw_bucket_offers = [asdict(Offer('odds_api_io', book, 'totals', 'Over', price, 2.5))
                         for book, price in [('Unibet', 2.20), ('Bet365', 1.36), ('1xbet', 1.35)]]
    assert 'selected_price_outlier' in rejection_reasons(c)
    c.odds = 1.40
    assert 'selected_price_outlier' not in rejection_reasons(c)
    c.raw_bucket_offers = c.raw_bucket_offers[:1]
    assert 'selected_price_outlier' not in rejection_reasons(c)  # One book remains allowed.


@pytest.mark.parametrize('home,away,foreign_home,foreign_away', [
    ('Attard FC', 'Melita FC', 'Telstar 1963', 'ADO Den Haag'),
    ('US Follonica Gavorrano', 'ASD Terranuova Traiana', 'OGC Nice', 'RC Strasbourg Alsace'),
    ('Lanciano FC', 'K-Sport Montecchio Gallo', 'SS Lazio', 'AC Monza'),
    ('Gaziantep FK', 'Corum FK', 'Crystal Palace FC', 'Nottingham Forest FC'),
    ('Emirates Club', 'Dubai City FC', 'Hull City AFC', 'Everton FC'),
])
def test_football_data_rejects_oct11_foreign_fixture_mapping(profile, home, away, foreign_home, foreign_away):
    from app.providers.football_data import FootballDataContextProvider
    from app.services.fixture_identity import direct_fixture_identity
    m = match(datetime.now(UTC), name=home)
    m.away_team = away
    event = {'home': foreign_home, 'away': foreign_away, 'home_aliases': [foreign_home, 'ATT'], 'away_aliases': [foreign_away, 'MEL'], 'league': 'Other League', 'commence_time': m.commence_time}
    assert not direct_fixture_identity(m, event)
    assert FootballDataContextProvider(Settings(_env_file=None))._match_event(event, [m])[0] is None


@pytest.mark.parametrize('home,away,provider_home,provider_away', [
    ('Excelsior Rotterdam', 'FC Groningen', 'SBV Excelsior', 'FC Groningen'),
    ('Liverpool FC', 'Manchester City', 'Liverpool FC', 'Manchester City FC'),
    ('SC Freiburg', 'Schalke 04', 'SC Freiburg', 'FC Schalke 04'),
    ('Sassuolo Calcio', 'AC Milan', 'US Sassuolo Calcio', 'AC Milan'),
])
def test_strict_fixture_identity_preserves_real_name_variants(home, away, provider_home, provider_away):
    from app.services.fixture_identity import direct_fixture_identity
    m = match(datetime.now(UTC), name=home)
    m.away_team = away
    event = {'home': provider_home, 'away': provider_away, 'commence_time': m.commence_time}
    if provider_home == 'SBV Excelsior':
        event['home_aliases'] = [provider_home, 'Excelsior']
    assert direct_fixture_identity(m, event)
    assert not direct_fixture_identity(m, {'home': provider_away, 'away': provider_home, 'commence_time': m.commence_time})
    assert not direct_fixture_identity(m, {**event, 'commence_time': m.commence_time + timedelta(hours=1)})


def test_foreign_football_data_cache_is_not_counted_or_reused(profile, tmp_path):
    now = datetime.now(UTC)
    m = match(now, name='Attard FC')
    m.away_team = 'Melita FC'
    registry = DailyMatchRegistry(tmp_path / 'registry.json', now)
    registry.sync([m])
    row = {'homeTeam': {'name': 'Telstar 1963'}, 'awayTeam': {'name': 'ADO Den Haag'}, 'utcDate': m.commence_time.isoformat()}
    foreign = MatchContext('football_data', row, expected_home=1.77, expected_away=1.36)
    entry = registry.data['matches'][match_identity(m)]
    entry['evidence']['football_data:context'] = {'payload': asdict(foreign), 'observed_at': now.isoformat()}
    assert not registry.cached('football_data', 'context', m)
    assert registry.coverage()['context'] == registry.coverage()['collected_context'] == 0
    assert registry.targets('football_data', 'context', limit=1)
    registry.record('football_data', 'context', [m], {m.match_key: foreign}, {}, observed_at=now)
    assert registry.data['issues'][-1]['reason'] == 'context_fixture_identity_mismatch'
    assert not registry.cached('football_data', 'context', m)


def test_real_football_data_context_keeps_standings_and_history_cache(profile, tmp_path):
    now = datetime.now(UTC)
    m = match(now, name='Liverpool FC')
    m.away_team = 'Manchester City'
    registry = DailyMatchRegistry(tmp_path / 'registry.json', now)
    registry.sync([m])
    row = {'homeTeam': {'name': 'Liverpool FC'}, 'awayTeam': {'name': 'Manchester City FC'}, 'utcDate': m.commence_time.isoformat()}
    for payload in (row, {'scheduled': row}):
        context = MatchContext('football_data', payload, expected_home=1.5, expected_away=1.8)
        registry.record('football_data', 'context', [m], {m.match_key: context}, {}, observed_at=now)
        assert registry.cached('football_data', 'context', m).expected_away == 1.8


def test_standings_cannot_use_foreign_fixture_team_ids(profile):
    from app.providers.football_data import FootballDataContextProvider
    m = match(datetime.now(UTC), name='Attard FC')
    m.away_team = 'Melita FC'
    row = {'homeTeam': {'name': 'Telstar 1963', 'id': 1}, 'awayTeam': {'name': 'ADO Den Haag', 'id': 2}, 'utcDate': m.commence_time.isoformat()}
    table = [{'team': {'id': 1, 'name': 'Telstar 1963'}, 'playedGames': 7, 'points': 5}, {'team': {'id': 2, 'name': 'ADO Den Haag'}, 'playedGames': 7, 'points': 2}]
    provider = FootballDataContextProvider(Settings(_env_file=None))
    assert provider._build_context_from_standings(m, row, table) is None
    assert provider._build_context_from_history(m, row, []) is None


@pytest.mark.parametrize('left,right', [
    ('Real Oviedo', 'Real Oviedo II'), ('Real Oviedo', 'Real Oviedo 2'),
    ('Tenerife', 'Tenerife B'), ('Arsenal', 'Arsenal Women'),
    ('Arsenal', 'Arsenal W'), ('Chelsea', 'Chelsea U19'),
    ('Chelsea U21', 'Chelsea U19'), ('Liverpool', 'Liverpool Reserves'),
])
def test_team_identity_separates_squads(left, right):
    from app.services.fixture_identity import same_team_identity
    assert not same_team_identity(left, [right])
    assert not same_team_identity(right, [left])


@pytest.mark.parametrize('target,foreign', [('AGF Aarhus', 'Aris'), ('Real Oviedo', 'Real Madrid'), ('Girona FC', 'Barcelona')])
def test_thesportsdb_cannot_match_oct12_foreign_table_rows(target, foreign):
    from app.providers.thesportsdb import TheSportsDbContextProvider
    provider = TheSportsDbContextProvider(Settings(_env_file=None))
    assert provider._match_table_row(target, [{'strTeam': foreign}]) is None
    assert provider._match_table_row(target, [{'strTeam': target}])['strTeam'] == target


def test_sstats_cannot_use_reserves_when_first_team_history_missing():
    from app.providers.sstats import SStatsContextProvider
    provider = SStatsContextProvider(Settings(_env_file=None))
    assert provider._resolve_team_key('Real Oviedo', {'real oviedo 2'}, {}) is None
    assert provider._resolve_team_key('Real Oviedo', {'real oviedo', 'real oviedo 2'}, {}) == 'real oviedo'


def test_old_reserve_form_cache_is_rejected(profile, tmp_path):
    now = datetime.now(UTC)
    m = match(now, name='Real Oviedo')
    registry = DailyMatchRegistry(tmp_path / 'registry.json', now)
    registry.sync([m])
    context = MatchContext('sstats_form', {'home_recent': [{'team': 'Real Oviedo II', 'start': now-timedelta(days=1)}], 'away_recent': [{'team': m.away_team, 'start': now-timedelta(days=1)}]}, expected_home=3, expected_away=3)
    entry = registry.data['matches'][match_identity(m)]
    entry['evidence']['sstats:context'] = {'observed_at': now.isoformat(), 'payload': asdict(context)}
    assert not registry.cached('sstats', 'context', m)
    assert not registry.coverage()['context']
    assert registry.targets('sstats', 'context')


def test_merge_drops_source_expiring_during_other_api_requests(profile):
    now = datetime.now(UTC)
    m = match(now)
    runner = DailyQualityRunner.__new__(DailyQualityRunner)
    runner.inventory_matches = [m]
    runner.daily_rejections = __import__('collections').Counter()
    runner.settings = Settings(_env_file=None)
    stale = MatchContext('sstats_form', {'home_recent': [{'team': m.home_team, 'start': now-timedelta(days=1)}], 'away_recent': [{'team': m.away_team, 'start': now-timedelta(days=1)}]}, expected_home=9, expected_away=9, confidence=80, details={'daily_evidence_observed_at': (now-timedelta(hours=6, seconds=2)).isoformat()})
    fresh = MatchContext('football_data', {'homeTeam': {'name': m.home_team}, 'awayTeam': {'name': m.away_team}, 'utcDate': m.commence_time.isoformat()}, expected_home=1, expected_away=1, confidence=60, details={'daily_evidence_observed_at': now.isoformat()})
    a, b = {m.match_key: stale}, {m.match_key: fresh}
    merged = runner._merge_context_maps(a,b)
    assert not a
    assert merged[m.match_key].expected_home == 1
    assert runner.daily_rejections['context_source_stale'] == 1


def test_fresh_retrieval_does_not_refresh_week_old_prediction(profile):
    from app.services.context_admission import source_is_fresh
    now = datetime.now(UTC)
    ctx = MatchContext('bzzoiro', {}, details={'bzzoiro_prediction_created_at': (now-timedelta(days=6)).isoformat()})
    assert not source_is_fresh('bzzoiro', ctx, now.isoformat(), now)
    ctx.details['bzzoiro_prediction_created_at'] = (now-timedelta(hours=2)).isoformat()
    assert source_is_fresh('bzzoiro', ctx, now.isoformat(), now)


def test_weather_does_not_restore_rejected_sporting_context(profile, tmp_path):
    now = datetime.now(UTC)
    m = match(now)
    runner = DailyQualityRunner.__new__(DailyQualityRunner)
    runner.registry = DailyMatchRegistry(tmp_path / 'registry.json', now)
    runner.registry.sync([m])
    runner.inventory_matches = [m]
    runner.daily_rejections = __import__('collections').Counter()
    runner.settings = Settings(_env_file=None)
    bad = MatchContext('thesportsdb', {'home_row': {'strTeam': 'Real Madrid'}, 'away_row': {'strTeam': m.away_team}}, expected_home=9, expected_away=9, details={'daily_evidence_observed_at': now.isoformat()})
    maps = {'thesportsdb': {m.match_key: bad}, 'weather': {m.match_key: bad}}
    assert not runner._prepare_model_context_maps(maps, {m.match_key: bad})
    assert not maps['weather'] and not maps['thesportsdb']
    assert runner.decision_coverage['near'] == 1 and runner.decision_coverage['near_ready'] == 0


def test_audited_predictions_cannot_train_or_calibrate(profile):
    from app.services.prediction_audit import exclusions
    from app.services.quality import PredictionQualityService
    service = PredictionQualityService(Settings(_env_file=None))
    bad = {'prediction_id': next(iter(exclusions())), 'status': 'won', 'odds': 100, 'stake_amount': 100, 'pnl': 9900}
    good = {'prediction_id': 'valid', 'status': 'lost', 'family': 'totals', 'odds': 2, 'stake_amount': 1, 'pnl': -1}
    report = service.build_quality_report([bad, good])
    assert report['summary']['excluded_data_incidents'] == 1
    assert report['summary']['settled_binary_bets'] == 1
    assert service._binary_result(bad) is None
    assert service._binary_result(good) == 0
    assert bad['status'] == 'won' and bad['pnl'] == 9900  # Accounting data untouched.


def test_unverified_legacy_adjustments_cannot_change_score(profile):
    from app.services.quality import PredictionQualityService
    service = PredictionQualityService(Settings(_env_file=None))
    c = candidate(datetime.now(UTC))
    result = service._candidate_recent_adjustment(c, {'next_day_adjustments': {'enabled': True, 'family_adjustments': {'totals': 10}}})
    assert not result['applied']
    assert result['score_delta'] == 0


def test_verified_espn_name_variants_remain_usable():
    from app.services.fixture_identity import same_team_identity
    assert same_team_identity('AGF Aarhus', ['AGF'])
    assert same_team_identity('Soenderjyske', ['Sønderjyske Fodbold'])
    assert not same_team_identity('AGF Aarhus', ['Aris'])


def test_pre_upgrade_novorizontino_forecast_is_excluded_from_learning():
    from app.services.prediction_audit import invalid_prediction_reasons
    row = {'prediction_id': 'soccer|aa ponte preta sp|gremio novorizontino sp|2026-10-12|totals|under||3|2026-10-12T22:00:00+00:00', 'status': 'pending', 'stake_amount': 2.52}
    assert invalid_prediction_reasons(row) == ['week_old_bzzoiro_prediction_used_before_freshness_guard']
    assert row['status'] == 'pending' and row['stake_amount'] == 2.52


@pytest.mark.parametrize('age,refresh', [(120, False), (329, False), (331, True), (359, True)])
def test_near_context_refreshes_before_admission_expiry(profile, tmp_path, age, refresh):
    now = datetime.now(UTC)
    m = match(now)
    r = DailyMatchRegistry(tmp_path / 'registry.json', now)
    r.sync([m])
    context = MatchContext('sstats', {'HomeTeam': m.home_team, 'AwayTeam': m.away_team}, expected_home=1, expected_away=1)
    r.record('sstats', 'context', [m], {m.match_key: context}, {}, observed_at=now-timedelta(minutes=age))
    r.now = now
    assert r.cached('sstats', 'context', m) is not None
    assert bool(r.targets('sstats', 'context')) == refresh


def test_openligadb_timeout_preserves_existing_verified_cache(profile, tmp_path, monkeypatch):
    from app.services.runner import PredictionRunner
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('DAILY_PROVIDER_TIMEOUT_SECONDS_OPENLIGADB', '.01')
    now = datetime.now(UTC)
    runner = DailyQualityRunner(Settings(_env_file=None))
    m = match(now)
    missing = match(now, name='Missing')
    runner.registry.sync([m, missing])
    context = MatchContext('openligadb', {'table': {'home_row': {'teamName': m.home_team}, 'away_row': {'teamName': m.away_team}}}, expected_home=1, expected_away=1)
    runner.registry.record('openligadb', 'context', [m], {m.match_key: context}, {}, observed_at=now)
    runner.inventory_matches = runner.registry.matches()
    runner._provider_name = lambda provider: 'openligadb'
    async def never(*args, **kwargs):
        await asyncio.Event().wait()
    monkeypatch.setattr(PredictionRunner, '_fetch_provider', never)
    data, stats, _ = asyncio.run(runner._fetch_provider(SimpleNamespace(), 'fetch_context', [], empty_data={}))
    assert stats['runtime_error'] == 'provider_deadline'
    assert m.match_key in data and missing.match_key not in data


def reserve_candidate(now, family='spreads'):
    from app.schemas import CandidateBet
    return CandidateBet(match_key='match', sport_key='soccer', league_name='Premier League',
        home_team='Home',away_team='Away',commence_time=now+timedelta(minutes=90),
        family=family,selection='Home',selection_key='home',odds=2.,fair_odds=1/.65,
        implied_probability=.5,market_probability=.5,consensus_probability=.5,
        model_probability=.7,final_probability=.65,adjusted_probability=.65,
        edge_pct=15.,ev_pct=30.,confidence=75.,books_count=1,sources_count=1,
        model_mode='xg_spread',point=1.,expected_home=1.4,expected_away=1.2,team_side='home',
        publication_score=50.,source_summary={'context_source':'sstats','quality_score':80.,
          'goal_model_version':'daily-goals-v3','context_sources_count':1,
          'daily_context_reliability':{'a_supported':True,'best_team_sample':12},
          'daily_price_observed_at':now.isoformat(),'daily_context_observed_at':now.isoformat()})


def test_totals_only_policy_keeps_other_markets_paper_only(profile):
    now=datetime.now(UTC);c=reserve_candidate(now)
    coverage={'odds_sources_count':1,'context_sources_count':1,'books_count':1}
    assert 'market_outside_daily_policy' in quality_decision(c,coverage,now=now)[1]
    c.source_summary['reserve_only']=True
    assert 'reserve_only' in quality_decision(c,coverage,now=now)[1]
    assert not quality_decision(c,coverage,now=now,allow_shadow_markets=True)[1]
    c.family='teamTotals';c.point=2.5;c.selection_key='under'
    assert 'market_outside_daily_policy' in quality_decision(c,coverage,now=now)[1]
    assert 'market_outside_daily_policy' not in quality_decision(c,coverage,now=now,allow_shadow_markets=True)[1]
    for family in ['totals']:
        c.family=family;c.source_summary['reserve_only']=False;c.point=2.5
        assert 'market_outside_daily_policy' not in quality_decision(c,coverage,now=now)[1]


def test_factory_separates_reserve_before_live_candidate_limit(profile,monkeypatch):
    from app.services.model import CandidateFactory
    now=datetime.now(UTC);m=match(now)
    factory=CandidateFactory(Settings(_env_file=None))
    candidates={family:reserve_candidate(now,family) for family in ['totals','teamTotals','spreads','h2h']}
    for c in candidates.values():c.match_key=m.match_key
    monkeypatch.setattr(factory,'_build_totals_candidates',lambda *_:[candidates['totals']])
    monkeypatch.setattr(factory,'_build_team_totals_candidates',lambda *_:[candidates['teamTotals']])
    monkeypatch.setattr(factory,'_build_spread_candidates',lambda *_:[candidates['spreads']])
    monkeypatch.setattr(factory,'_build_h2h_candidates',lambda *_:[candidates['h2h']])
    def rank(rows,rejections):
        factory.prefilter_candidates_count=len(rows)
        return rows
    monkeypatch.setattr(factory,'_filter_and_rank',rank)
    offers=[Offer('odds_api_io','Bet365',f,'Home',2.,1.) for f in candidates]
    live,_,_=factory.build_candidates([m],{m.match_key:offers},
        {m.match_key:MatchContext('sstats',{},confidence=75)})
    assert [c.family for c in live]==['totals']
    assert {c.family for c in factory.daily_reserve_candidates}=={'teamTotals','spreads','h2h'}
    assert factory.prefilter_candidates_count==1


@pytest.mark.parametrize('invalid', [None,'price','stale'])
def test_reserve_is_recorded_once_and_settles_without_touching_bank(profile,tmp_path,monkeypatch,invalid):
    from app.state import JsonStateStore
    from app.services.runner import PredictionRunner
    now=datetime.now(UTC);m=match(now);c=reserve_candidate(now);c.match_key=m.match_key
    r=DailyQualityRunner.__new__(DailyQualityRunner)
    r.settings=Settings(_env_file=None);r.factory=SimpleNamespace(daily_reserve_candidates=[c],daily_reserve_evaluated_count=1)
    r.market_monitor=None;r.state=JsonStateStore(str(tmp_path/'state.json'),str(tmp_path/'debug.json'))
    r.quality=SimpleNamespace(build_quality_report=lambda *args:{},apply_to_candidates=lambda rows,*args,**kwargs:(rows,{},{}))
    r.inventory_matches=[m];r.admitted_sources={m.match_key:{'sstats':now.isoformat()}}
    r.registry=SimpleNamespace(observation=lambda *args:now.isoformat(),has_role=lambda *args:True,
        cached=lambda *args:MatchContext('sstats',{},details={'daily_evidence_observed_at':(now-timedelta(minutes=1)).isoformat() if invalid=='stale' else now.isoformat()}))
    monkeypatch.setattr(PredictionRunner,'_select_shadow_candidates',lambda self,**kwargs:[])
    monkeypatch.setattr('app.services.daily_quality_runner.rejection_reasons',lambda _:['selected_price_outlier'] if invalid=='price' else [])
    before=r.state.bankroll_summary(r.settings)
    selected=r._select_shadow_candidates()
    if invalid:
        assert selected==[] and r.reserve_evaluation['rejections']
        return
    assert selected==[c] and c.source_summary['reserve_only']
    assert r.state.store_shadow_candidates(selected)==1
    c.point=1.5  # A changed quote/line must not create a second paper bet in the same family.
    assert r._select_shadow_candidates()==[]
    stored=r.state._state['shadow_bets'][0]
    assert not stored['telegram_sent'] and stored['stake_amount']==1.
    result=r.state.apply_settlements([{'fingerprint':stored['fingerprint'],'outcome':'won','pnl':1.}])
    assert result['shadow_settled_count']==1 and result['settled_count']==0
    assert r.state.bankroll_summary(r.settings)==before
    ledger=r.state.prediction_ledger(r.settings,include_shadow=True)
    assert ledger[0]['reserve_only'] and ledger[0]['status']=='won'
    assert not r.state.prediction_ledger(r.settings,include_shadow=False)


def test_publisher_cannot_send_reserve_even_if_passed_directly(profile,monkeypatch):
    publisher=DailyTelegramPublisher(Settings(_env_file=None,PUBLISH_DRY_RUN=False))
    c=reserve_candidate(datetime.now(UTC));c.source_summary['reserve_only']=True
    async def forbidden(*args,**kwargs):
        raise AssertionError('reserve reached Telegram transport')
    monkeypatch.setattr('app.services.telegram.TelegramPublisher.publish',forbidden)
    bets=[c];count,texts=asyncio.run(publisher.publish(bets))
    assert count==0 and texts==[] and bets==[]


def test_existing_published_handicaps_still_settle_in_totals_mode(profile):
    from app.services.settlement import SettlementService
    service=SettlementService(Settings(_env_file=None))
    bet={'family':'spreads','selection_key':'home','point':1.,'odds':2.,'stake_amount':2.5}
    assert service._grade_bet(bet,0,1)==('push',0.)
    assert service._grade_bet({**bet,'family':'h2h'},1,0)==('won',2.5)


def test_research_history_block_is_observed_but_data_guards_still_reject(profile,monkeypatch):
    from app.services.quality import PredictionQualityService
    service=PredictionQualityService(Settings(_env_file=None))
    now=datetime.now(UTC)
    for name in ['_context_sample_guard','_market_sanity_guard','_post_calibration_threshold_guard']:
        monkeypatch.setattr(service,name,lambda *args:None)
    for name in ['_clv_guard','_quarantine_guard','_high_odds_guard']:
        monkeypatch.setattr(service,name,lambda *args:None)
    monkeypatch.setattr(service,'_historical_segment_guard',lambda *args:'bad_historical_segment_guard')
    monkeypatch.setattr(service,'_candidate_quality_score',lambda *args:80.)
    report={'summary':{'settled_binary_bets':100}}
    c=reserve_candidate(now)
    passed,_,_=service.apply_to_candidates([c],report,now)
    assert passed==[]
    c=reserve_candidate(now)
    passed,_,_=service.apply_to_candidates([c],report,now,research_only=True)
    assert passed==[c] and c.source_summary['reserve_only'] and not c.source_summary['can_publish']
    assert c.source_summary['research_blockers']==['bad_historical_segment_guard']
    monkeypatch.setattr(service,'_market_sanity_guard',lambda *args:'price_integrity_failed')
    assert service.apply_to_candidates([reserve_candidate(now)],report,now,research_only=True)[0]==[]


def test_reserve_aliases_do_not_inflate_paper_results(profile):
    from app.services.daily_quality_runner import unique_reserve_rows,same_reserve_fixture
    from app.services.fixture_identity import same_team_identity
    first={'home_team':'San Martin S.J.','away_team':'Temperley','family':'spreads',
           'commence_time_utc':'2026-10-18T21:00:00+00:00','goal_model_version':'daily-goals-v4','pnl':-1.}
    alias={**first,'home_team':'San Martin de San Juan','away_team':'CA Temperley','pnl':1.}
    assert same_reserve_fixture(first,alias)
    assert unique_reserve_rows([first,alias])==[first]
    assert not same_team_identity('San Martin S.J.',['San Martin de Tucuman'])
    assert not same_team_identity('San Martin S.J.',['San Martin de San Juan U20'])
    for changed in [{'family':'dnb'},{'goal_model_version':'other'},
                    {'commence_time_utc':'2026-10-19T21:00:00+00:00'},
                    {'away_team':'Another team'}]:
        assert not same_reserve_fixture(first,{**alias,**changed})


@pytest.mark.parametrize('invalid', [False, True])
def test_overall_totals_trial_freezes_one_line_and_never_touches_bank(profile,tmp_path,monkeypatch,invalid):
    from app.state import JsonStateStore
    from app.services.runner import PredictionRunner
    from app.services.totals_trial import summarize
    from copy import deepcopy
    now=datetime.now(UTC);m=match(now);c=reserve_candidate(now);c.family='totals';c.match_key=m.match_key
    c.source_summary['goal_model_version']='daily-goals-v4'
    alternative=deepcopy(c);alternative.point=3.5;alternative.ev_pct=c.ev_pct-1
    r=DailyQualityRunner.__new__(DailyQualityRunner)
    r.settings=Settings(_env_file=None);r.factory=SimpleNamespace(daily_reserve_candidates=[],daily_reserve_evaluated_count=0)
    r.market_monitor=None;r.state=JsonStateStore(str(tmp_path/'state.json'),str(tmp_path/'debug.json'))
    def quality(rows,*args,**kwargs):
        for item in rows:
            item.source_summary.update(reserve_only=True,can_publish=False)
        return rows,{},{}
    r.quality=SimpleNamespace(build_quality_report=lambda *args:{},apply_to_candidates=quality)
    r.inventory_matches=[m];r.admitted_sources={m.match_key:{'sstats':now.isoformat()}}
    r.registry=SimpleNamespace(observation=lambda *args:now.isoformat(),has_role=lambda *args:True,
        cached=lambda *args:MatchContext('sstats',{},details={'daily_evidence_observed_at':now.isoformat()}))
    monkeypatch.setenv('DAILY_TOTALS_TRIAL_ENABLED','true')
    monkeypatch.setattr(PredictionRunner,'_select_shadow_candidates',lambda self,**kwargs:[c])
    monkeypatch.setattr('app.services.daily_quality_runner.rejection_reasons',lambda _:['selected_price_outlier'] if invalid else [])
    bank=r.state.bankroll_summary(r.settings)
    selected=r._select_shadow_candidates(candidates_before_quality=[c,alternative])
    if invalid:
        assert not selected
        return
    assert len(selected)==1 and selected[0] is not c
    assert selected[0].source_summary['reserve_only'] and selected[0].source_summary['validation_protocol']
    assert not c.source_summary.get('reserve_only')  # Live candidate not mutated.
    r.state.store_shadow_candidates(selected)
    assert r.reserve_evaluation['selected_new']==0  # Separate from non-total reserve.
    ledger=r.state.prediction_ledger(r.settings,include_shadow=True)
    assert summarize(ledger,'daily-goals-v4')['pending']==1
    assert r._select_shadow_candidates(candidates_before_quality=[alternative])==[]
    stored=r.state._state['shadow_bets'][0]
    r.state.apply_settlements([{'fingerprint':stored['fingerprint'],'outcome':'won','pnl':1.}])
    assert summarize(r.state.prediction_ledger(r.settings,include_shadow=True),'daily-goals-v4')['settled']==1
    assert r.state.bankroll_summary(r.settings)==bank


def test_trial_summary_uses_first_forecast_and_excludes_postkickoff_and_other_versions():
    from app.services.totals_trial import summarize,PROTOCOL
    now=datetime.now(UTC)
    base={'validation_protocol':PROTOCOL,'goal_model_version':'v4','family':'totals',
          'reserve_only':True,'telegram_sent':False,'home_team':'Home','away_team':'Away',
          'published_at':now.isoformat(),'commence_time_utc':(now+timedelta(hours=2)).isoformat(),
          'status':'lost','odds':2.,'adjusted_probability_pct':60.,'market_probability_pct':50.}
    later={**base,'published_at':(now+timedelta(minutes=10)).isoformat(),'status':'won','odds':3.}
    other={**base,'goal_model_version':'v3'}
    late={**base,'home_team':'Late','published_at':(now+timedelta(hours=3)).isoformat()}
    s=summarize([later,other,late,base],'v4')
    assert s['settled']==1 and s['paper_pnl']==-1
    assert s['brier']==pytest.approx(.36) and s['market_brier']==.25
    assert s['excluded']=={'not_frozen_before_kickoff':1,'duplicate_fixture':1}
    assert s['automatic_live_promotion'] is False


def test_totals_trial_void_does_not_become_probability_loss():
    from app.services.totals_trial import summarize,PROTOCOL
    now=datetime.now(UTC)
    row={'validation_protocol':PROTOCOL,'goal_model_version':'v4','family':'totals','reserve_only':True,
         'home_team':'Home','away_team':'Away','published_at':now.isoformat(),
         'commence_time_utc':(now+timedelta(hours=2)).isoformat(),'status':'void','odds':2.,
         'adjusted_probability_pct':60.,'market_probability_pct':50.}
    s=summarize([row],'v4')
    assert s['settled']==s['voids']==1 and s['paper_pnl']==0
    assert s['brier'] is None and s['paired_scores']==0


def test_totals_trial_does_not_apply_live_probability_adjustments_twice(profile,monkeypatch):
    from app.services.quality import PredictionQualityService
    c=reserve_candidate(datetime.now(UTC));c.family='totals'
    c.source_summary['frozen_quality_adjustments']=True
    q=PredictionQualityService(Settings(_env_file=None))
    monkeypatch.setattr(q,'_candidate_calibration',lambda *args:{'applied':True,'delta_probability':.1})
    monkeypatch.setattr(q,'_candidate_learning_adjustment',lambda *args:{'applied':True,'score_delta':5})
    monkeypatch.setattr(q,'_candidate_recent_adjustment',lambda *args:{'applied':True,'score_delta':5})
    monkeypatch.setattr(q,'_candidate_quality_score',lambda *args:80.)
    for name in ['_context_sample_guard','_market_sanity_guard','_clv_guard','_historical_segment_guard',
                 '_quarantine_guard','_high_odds_guard','_post_calibration_threshold_guard']:
        monkeypatch.setattr(q,name,lambda *args:None)
    probability,score=c.adjusted_probability,c.publication_score
    passed,_,_=q.apply_to_candidates([c],{},datetime.now(UTC),research_only=True)
    assert passed==[c] and c.adjusted_probability==probability and c.publication_score==score


def test_context_ready_match_retries_empty_line_within_four_hour_window(tmp_path):
    now=datetime.now(UTC);m=match(now,minutes=220)
    r=DailyMatchRegistry(tmp_path/'registry.json',now);r.sync([m])
    r.record('sstats','context',[m],{m.match_key:MatchContext('sstats',{'HomeTeam':'Home','AwayTeam':'Away'},expected_home=1.,expected_away=1.,confidence=75)}, {},observed_at=now)
    r.record('odds_api_io','offers',[m],{}, {},observed_at=now)
    r.now=now+timedelta(minutes=31)
    assert r.targets('odds_api_io','offers')==r.matches()


def test_settlement_results_also_feed_research_archive(profile,tmp_path,monkeypatch):
    from app.services.settlement import SettlementService
    from app.services.goal_research import GoalHistory
    monkeypatch.chdir(tmp_path)
    settings=Settings(_env_file=None,sstats_api_key='test-only')
    service=SettlementService(settings)
    kickoff=datetime.now(UTC)-timedelta(hours=5)
    async def fetch(*args):
        return [{'id':12,'statusName':'Finished','date':kickoff.isoformat(),
                 'homeTeam':{'name':'Home'},'awayTeam':{'name':'Away'},
                 'homeFTResult':2,'awayFTResult':1,'season':{'league':{'id':10}},'_settlement_source':'sstats'}]
    monkeypatch.setattr(service,'_fetch_sstats_rows',fetch)
    bet={'fingerprint':'test','commence_time':kickoff.isoformat(),'home_team':'Home','away_team':'Away',
         'league_name':'League','family':'totals','selection':'Over','selection_key':'over',
         'point':2.5,'odds':2.,'stake_amount':1.,'status':'shadow_pending'}
    asyncio.run(service.settle_pending_bets([bet],datetime.now(UTC)))
    rows=list(GoalHistory().data['results'].values())
    assert len(rows)==1 and rows[0]['hg']==2 and rows[0]['ag']==1


def test_price_watch_checks_only_tracked_fixtures_before_kickoff(tmp_path,monkeypatch):
    from app.services.market_monitor import MarketMonitor
    now=datetime.now(UTC);m=match(now,minutes=20);late=match(now,minutes=-1,name='Late')
    r=DailyQualityRunner.__new__(DailyQualityRunner);r.registry=DailyMatchRegistry(tmp_path/'registry.json',now);r.registry.sync([m,late])
    r.market_monitor=MarketMonitor(SimpleNamespace(storage_export_dir=str(tmp_path/'exports'),market_monitor_subdir='market-monitor',clv_resolve_grace_minutes=45,bookmaker_weight=lambda _:1.,source_weight=lambda _:1.))
    write_json(r.market_monitor.pending_clv_path,[{'match_key':item.match_key,'commence_time':item.commence_time.isoformat()} for item in [m,late]])
    called=[]
    class Odds:
        async def fetch_offers(self,targets):
            called.extend(targets)
            return {},{'odds_requests':1},{}
    r.odds_api_io=Odds()
    result=asyncio.run(r._watch_pre_kickoff_prices())
    assert len(called)==1 and called[0].home_team==m.home_team and result['targets']==1


def test_quote_only_entrypoint_preserves_ledger_and_never_runs_predictions(tmp_path,monkeypatch):
    from scripts.run_daily_price_watch import main
    from app.providers.odds_api_io import OddsApiIoProvider
    monkeypatch.chdir(tmp_path)
    (tmp_path/'config').mkdir();(tmp_path/'config/daily_quality.env').write_text('PUBLICATION_PROFILE=daily_quality\n')
    (tmp_path/'.data').mkdir();ledger=tmp_path/'.data/state.json';ledger.write_text('{"bankroll": {"current_balance": 973.84}, "bets": []}')
    before=ledger.read_bytes()
    async def fail(*args,**kwargs):raise AssertionError('No prediction or unnecessary odds request allowed')
    monkeypatch.setattr(DailyQualityRunner,'run_once',fail)
    monkeypatch.setattr(OddsApiIoProvider,'fetch_offers',fail)
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN','must-not-be-used')
    result=main()
    assert result['mode']=='price_watch_only' and result['targets']==0
    assert ledger.read_bytes()==before
    assert not (tmp_path/'.data/exports/latest-daily-quality-report.json').exists()


def test_account_entitlement_report_warns_about_missing_configured_bookmaker():
    from scripts.send_daily_quality_report import render
    summary={'source_stats':{'odds_api_io':{'configured_accounts':['account1'], 'accounts':{'account1':{
        'bookmakers':'Bet365,Unibet','selected_bookmakers':['Unibet'],'entitlement_resolved':True,'events_matched':10}}}}}
    text=render(summary)
    assert 'API не подтвердил доступ к Bet365' in text
    assert 'обновил линии для 10 матчей' in text


def test_dry_report_does_not_claim_selected_picks_were_published():
    from scripts.send_daily_quality_report import render
    summary={'dry_run':True,'published_to_telegram':0,'bankroll':{'current_balance':1000},
             'daily_quality':{'selected':[{'match':'Home — Away','tier':'B','odds':2.0,'quality':75}]}}
    text=render(summary)
    assert 'Тестовый банк: 1000.00' in text
    assert 'Выбранные варианты тестового запуска — без отправки' in text
    assert 'Опубликованные прогнозы текущего запуска' not in text
    summary['dry_run']=False;summary['published_to_telegram']=1
    assert 'Опубликованные прогнозы текущего запуска' in render(summary)


def test_report_delivery_journal_stops_at_unconfirmed_chunk(tmp_path,monkeypatch):
    from scripts.send_daily_quality_report import deliver_report
    from app.services.daily_match_registry import read_json
    monkeypatch.chdir(tmp_path);calls=[]
    def send(text):calls.append(text);return text!='second'
    result=deliver_report(['first','second','third'],send)
    assert calls==['first','second']
    assert result['status']=='unconfirmed' and result['confirmed_chunks']==1 and result['attempting_chunk']==2
    saved=read_json('.data/exports/latest-report-delivery.json',{})
    assert saved==result


def test_report_delivery_journal_confirms_all_chunks(tmp_path,monkeypatch):
    from scripts.send_daily_quality_report import deliver_report
    monkeypatch.chdir(tmp_path)
    result=deliver_report(['first','second'],lambda text:True)
    assert result['status']=='confirmed' and result['confirmed_chunks']==2


def test_report_timeout_is_not_retried_or_leaked(monkeypatch,capsys):
    from scripts import send_pipeline_run_report as report
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN','private-token');monkeypatch.setenv('TELEGRAM_CHAT_ID','fake-chat')
    monkeypatch.delenv('TELEGRAM_REPORT_TIMEOUT_SECONDS',raising=False);calls=[]
    def fail(request,timeout):
        calls.append(timeout);raise TimeoutError('private-token-must-not-leak')
    monkeypatch.setattr(report,'urlopen',fail)
    assert report.send_telegram('test') is False
    assert calls==[45]
    assert 'private-token' not in capsys.readouterr().out


def test_a_only_mode_never_sends_b_even_with_higher_ev(profile, tmp_path, monkeypatch):
    monkeypatch.setenv('DAILY_LIVE_A_ONLY', 'true')
    runner = DailyQualityRunner.__new__(DailyQualityRunner)
    runner.settings = SimpleNamespace(max_picks_per_run=2, publish_dry_run=True)
    runner.registry = DailyMatchRegistry(tmp_path / 'registry.json', datetime.now(UTC))
    runner.daily_rejections = {}
    def c(tier, ev):
        return SimpleNamespace(match_key=tier, source_summary={'publication_tier': tier, 'quality_score': 80}, ev_pct=ev, commence_time=datetime.now(UTC)+timedelta(hours=1), stake_amount=5, bankroll_snapshot=1000)
    a, b = c('A', 6), c('B', 20)
    assert runner._select_publishable_candidates([b, a]) == [a]
    assert runner.daily_rejections['b_tier_observation_only'] == 1


def test_window_sla_does_not_call_empty_window_complete(tmp_path):
    r = DailyMatchRegistry(tmp_path / 'r.json', datetime.now(UTC))
    assert r.coverage()['near_ready_pct'] is None
    r.sync([match(r.now)])
    assert r.coverage()['near_missing_to_95'] == 1
    assert r.coverage()['near_coverage_status'] == 'below_target'


def test_research_report_distinguishes_skipped_detail_from_settled_results():
    summary = {
        "dry_run": True,
        "goal_research": {
            "pending": 152,
            "resolved": 0,
            "overdue_results": 152,
            "overdue_reasons": {"provider_postponed": 1},
            "result_refresh": {"alternative": {
                "requests": 0,
                "added": 0,
                "sstats_detail_archived_other_kickoff_ids_skipped": 132,
                "sstats_detail_archived_other_kickoff_rows": 152,
            }},
        },
    }
    text = render(summary)
    assert "из очереди адресной перепроверки исключено 132 ID" in text
    assert "Старые прогнозы остаются без результата" in text
    assert "ожидают результата: 152; проверено: 0" in text
    assert "источник сообщил о переносе" in text


@pytest.mark.parametrize("lead,age,expected", [
    (90, 10, True),     # near-window quote due during the run
    (360, 116, True),   # next-window receipt expires in four minutes
    (360, 90, False),   # still fresh well after the run
    (244, 10, True),    # 120-minute TTL contracts to 15 at the window boundary
    (484, 119, True),   # 240-minute TTL contracts to 120 at the next-window boundary
    (600, 235, False),  # do not spend the prefetch allowance on far-backlog refresh
])
def test_quote_refresh_plans_using_projected_ttl_without_retiming_receipts(tmp_path, monkeypatch, lead, age, expected):
    monkeypatch.setenv("DAILY_OFFER_REFRESH_BUFFER_MINUTES", "8")
    now = datetime(2026, 10, 3, 0, tzinfo=UTC)
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    m = match(now, lead, "Prefetch")
    registry.sync([m])
    stamp = (now - timedelta(minutes=age)).isoformat()
    value = [Offer("odds_api_io", "Unibet", "totals", "Under", 1.9, 2.5,
                   metadata={"fetched_at_utc": stamp})]
    registry.record("odds_api_io", "offers", [m], {m.match_key: value}, {}, observed_at=now)
    assert registry.cached("odds_api_io", "offers", m)
    assert registry.offer_refresh_due("odds_api_io", m) is expected
    assert (m.match_key in {item.match_key for item in registry.targets("odds_api_io", "offers")}) is expected
    assert registry.observation(m, "offers") == stamp
    if expected:
        # Scheduling is not fetching. The original receipt expires naturally.
        registry.now += timedelta(minutes=8, seconds=1)
        assert not registry.cached("odds_api_io", "offers", m)


def test_next_window_quote_refresh_preserves_near_priority_and_caps(tmp_path, monkeypatch):
    monkeypatch.setenv("DAILY_OFFER_REFRESH_BUFFER_MINUTES", "8")
    monkeypatch.setenv("DAILY_PREFETCH_NEXT_MATCH_LIMIT", "2")
    now = datetime(2026, 10, 3, 0, tzinfo=UTC)
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    imminent = match(now, 45, "Near")
    future = [match(now, 300 + i, f"Future{i}") for i in range(5)]
    registry.sync([imminent, *future])
    for m in future:
        receipt = Offer("odds_api_io", "Unibet", "totals", "Under", 1.9, 2.5,
                        metadata={"fetched_at_utc": (now - timedelta(minutes=118)).isoformat()})
        registry.record("odds_api_io", "offers", [m], {m.match_key: [receipt]}, {}, observed_at=now)
    targets = registry.targets("odds_api_io", "offers", limit=3)
    assert len(targets) == 3 and targets[0].match_key == imminent.match_key
    assert all(m.match_key in {item.match_key for item in future} for m in targets[1:])
    assert len(registry.targets("odds_api_io", "offers", limit=2)) == 2
    monkeypatch.setenv("DAILY_OFFER_REFRESH_BUFFER_MINUTES", "0")
    assert [m.match_key for m in registry.targets("odds_api_io", "offers")] == [imminent.match_key]


def test_next_window_empty_refresh_does_not_promote_expired_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("DAILY_OFFER_REFRESH_BUFFER_MINUTES", "8")
    now = datetime(2026, 10, 3, 0, tzinfo=UTC)
    registry = DailyMatchRegistry(tmp_path / "registry.json", now)
    m = match(now, 360, "Next")
    registry.sync([m])
    stamp = (now - timedelta(minutes=118)).isoformat()
    value = [Offer("sstats_pari", "PARI", "totals", "Under", 1.9, 2.5,
                   metadata={"fetched_at_utc": stamp})]
    registry.record("sstats_pari", "offers", [m], {m.match_key: value}, {}, observed_at=now)
    assert registry.offer_refresh_due("sstats_pari", m)
    stats = {}
    registry.record("sstats_pari", "offers", [m], {}, stats, observed_at=now + timedelta(minutes=3),
                    refresh_keys={m.match_key})
    assert stats["offer_refresh"]["no_usable_quote"] == 1
    assert registry.observation(m, "offers") is None
    assert registry.coverage()["collected_line"] == 1
    assert registry.coverage()["line"] == 0
