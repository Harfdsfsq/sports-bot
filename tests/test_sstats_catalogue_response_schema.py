from app.services.sstats_team_lookup import catalogue_complete_page, catalogue_count


def test_documented_count_encodings_and_pagination():
    rows = [{"id": 123, "name": "Team", "country": {"code": "EG"}}]
    assert catalogue_complete_page({"data": rows, "TotalCount": 1}) == (rows, None)
    assert catalogue_complete_page({"data": rows, "TotalCount": "1", "offset": "0", "count": "1"}) == (rows, None)
    assert catalogue_complete_page({"data": [], "TotalCount": "0"}) == ([], None)
    for value in (True, False, None, -1, 1.0, "01", " 1", "1.0", "1e0", "-1", "١", "2147483648", 2147483648):
        assert catalogue_count(value) is None
        assert catalogue_complete_page({"data": rows, "TotalCount": value})[1] == "total_count_missing_or_invalid"


def test_incomplete_or_conflicting_page_never_claims_uniqueness():
    row = {"id": 1}
    cases = [
        ({"data": [row], "TotalCount": "2"}, "total_count_mismatch"),
        ({"data": [row], "TotalCount": 1, "offset": 1}, "pagination_metadata_mismatch"),
        ({"data": [row], "TotalCount": 1, "count": "2"}, "pagination_metadata_mismatch"),
        ({"data": [None], "TotalCount": 1}, "invalid_data_row"),
        ({"data": None, "TotalCount": 0}, "invalid_data_shape"),
        ({"data": [row], "count": 1}, "total_count_missing_or_invalid"),
    ]
    for payload, reason in cases:
        assert catalogue_complete_page(payload) == ([], reason)


def test_documented_string_total_and_negative_receipts_flow(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import httpx

    from app.providers.sstats import SStatsContextProvider
    from app.services import sstats_team_lookup
    from tests.test_stable_learning_and_lookup import match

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
            name = params["Name"]
            calls.append(name)
            rows = [{"id": 123, "name": name, "country": {"code": "TM"}}]
            payload = {"data": rows, "TotalCount": "1" if name == "Arkadag" else "2", "offset": "0"}
            return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(sstats_team_lookup, "BudgetedAsyncClient", Client)
    provider = SStatsContextProvider(SimpleNamespace(sstats_api_key="test-only"))
    m = match()
    stats = {"requests": 0}
    bound, provenance = asyncio.run(sstats_team_lookup.discover(provider, [m], {}, stats))
    assert bound == {"123": "Arkadag"}
    assert sstats_team_lookup.verified_lookup(m, "home", provenance[m.match_key]["home"])
    assert stats["team_catalogue"]["response_outcomes"] == {
        "complete_unique_exact": 1, "total_count_mismatch": 1,
    }
    assert len(calls) == 2
    new_stats = {"requests": 0}
    again, _ = asyncio.run(sstats_team_lookup.discover(provider, [m], {}, new_stats))
    assert again == bound and len(calls) == 2
    assert new_stats["team_catalogue"]["negative_cache_outcomes"] == {"total_count_mismatch": 1}
