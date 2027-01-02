from dataclasses import replace

import pytest

from app.services.sstats_team_lookup import country_for, verified_lookup
from tests.test_stable_learning_and_lookup import match


@pytest.mark.parametrize(("league", "country", "home"), [
    ("Cambodia - Cup", "KH", "Nagaworld"),
    ("Malaysia - Super League", "MY", "Kuching City FC"),
    ("Egypt - 2. Division A", "EG", "El Terasanah"),
    ("Egypt - 2nd Division B", "EG", "Orange Sport"),
    ("Jordan - Jordan League", "JO", "Al Baqaa"),
    ("Iraq - Stars League", "IQ", "Al Quwa Al Jawiya"),
    ("Cameroon - Elite One", "CM", "Unisport Du Haut Nkam"),
    ("Spain Amateur - Copa Catalunya", "ES", "UE Tona"),
    ("Israel - Liga Bet", "IL", "FC Tirat HaCarmel"),
    ("Morocco - Botola Pro D1", "MA", "Rs Berkane"),
])
def test_explicit_country_prefix_enables_existing_exact_catalogue(league, country, home):
    m = replace(match(), league_name=league, home_team=home, home_team_norm=home.lower(), metadata={})
    assert country_for(m) == country
    receipt = {"country": country, "unique_exact": True,
               "team": {"id": 123, "name": home, "country": {"code": country}}}
    assert verified_lookup(m, "home", receipt)
    assert not verified_lookup(m, "home", dict(receipt, unique_exact=False))
    assert not verified_lookup(m, "home", dict(receipt, team=dict(receipt["team"], country={"code": "ZZ"})))
    assert not verified_lookup(m, "home", dict(receipt, team=dict(receipt["team"], name=home + " U21")))
    assert not verified_lookup(m, "home", dict(receipt, team=dict(receipt["team"], name=home + " Other")))


@pytest.mark.parametrize("league", [
    "Cup", "Second League", "Friendlies Clubs", "Congo - Premier League, Group A",
    "Rwanda - Premier League", "Egyptian Second League", "Other Egypt - Cup",
    "Botola Pro", "Iraqi League", "Elite One", "Ligat Ha'al", "Liga Portugal 2",
    "Gambia - GFA League", "Other Morocco - Cup",
])
def test_unqualified_or_unreviewed_leagues_stay_unbound(league):
    assert country_for(replace(match(), league_name=league)) is None


@pytest.mark.parametrize(("leagues", "expected_countries"), [
    (("Cambodia - Cup", "Egypt - 2. Division A", "Malaysia - Super League", "Jordan - Jordan League"),
     ["KH", "KH", "EG", "EG", "MY", "MY"]),
    (("Iraq - Stars League", "Cameroon - Elite One", "Spain Amateur - Copa Catalunya",
      "Israel - Liga Bet", "Morocco - Botola Pro D1"),
     ["IQ", "IQ", "CM", "CM", "ES", "ES"]),
])
def test_new_prefixes_use_existing_six_request_ceiling(tmp_path, monkeypatch, leagues, expected_countries):
    import asyncio
    from types import SimpleNamespace

    import httpx

    from app.providers.sstats import SStatsContextProvider
    from app.services import sstats_team_lookup

    monkeypatch.chdir(tmp_path)
    calls = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params, **kwargs):
            calls.append((params["Name"], params["Country"]))
            return httpx.Response(200, json={"data": [], "TotalCount": 0},
                                  request=httpx.Request("GET", url))

    monkeypatch.setattr(sstats_team_lookup, "BudgetedAsyncClient", Client)
    provider = SStatsContextProvider(SimpleNamespace(sstats_api_key="test-only"))
    matches = [
        replace(match(), league_name=league, home_team=f"Unknown Home {i}", away_team=f"Unknown Away {i}")
        for i, league in enumerate(leagues)
    ]
    stats = {"requests": 0}
    assert asyncio.run(sstats_team_lookup.discover(provider, matches, {}, stats)) == ({}, {})
    assert len(calls) == stats["team_catalogue"]["requests"] == 6
    assert [country for _, country in calls] == expected_countries
