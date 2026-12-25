"""Regression checks for the detailed report's pure runtime formatter."""

from scripts.send_clean_detailed_run_report import compact_runtime


def test_provider_counters_are_rendered_without_literal_mapping():
    result = compact_runtime(
        "provider",
        {"stats": {"requests": 4, "response_errors": 1, "offers_parsed": 12}},
    )
    assert "data 12/12" in result
    assert "req 4" in result
    assert "err 1" in result
    assert "{'requests'" not in result


def test_explicit_zero_is_not_replaced_by_alternative_metric():
    assert compact_runtime("provider", {"matches_with_data": 0, "items_total": 9,
                                         "stats": {"offers_parsed": 12}}).startswith("data 0/9")
