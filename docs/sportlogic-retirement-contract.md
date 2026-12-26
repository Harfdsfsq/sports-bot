# SportLogic: retired adapter contract

Production diagnostics recorded repeated quota consumption without usable rows.
The current adapter is deliberately inert. It must not be re-enabled by
environment variables, API keys, positive budget overrides, or legacy runtime
installers. All public fixture, quote, context and result methods return empty
results and report zero requests. The current tests exercise this contract
without contacting the provider.

The old live-adapter tests are recoverable from commit
`eba7311a4c3de6948623220c5f3a1f0576a639a3`:
`tests/test_sportlogic_targeted_enrichment.py`,
`tests/test_runtime_security_and_hooks.py::test_sportlogic_next_cursor_supports_common_envelopes`,
and `tests/test_harizon_pipeline_fixes.py::test_sportlogic_game_id_prefers_game_id_over_odds_row_id`.
They are not valid expectations for an inert adapter. Any future, separately
approved replacement must restore or supersede those parser and transport
regressions before it can count toward coverage:

- Flat over/under option values must map to exact total points; suspended rows
  must not be quoted.
- Rate-limit responses must open the cooldown circuit and prevent extra calls.
- Odds-row IDs must never be treated as game IDs; targeted detail requests
  must be bounded and match the actual fixture.
- Stale embedded games must not be accepted; active odds without a current
  fixture are not sufficient evidence.
- Cursor envelopes must be handled without duplicates, loops or extra quota.
- An explicit request grant must cap all calls, including pagination and fallback.

Tests of the still-present pure query/date helpers remain in the suite.
