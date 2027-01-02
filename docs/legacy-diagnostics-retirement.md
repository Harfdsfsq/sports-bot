# Legacy read-only diagnostics and native runner boundary

The regular `run-bot-rules.yml` workflow uses the native daily runner. Historical
versions of the optional runtime extensions remain available for investigation,
but must not be reinstalled as implicit production policy.

The compatibility calls now obey these contracts:

- Secondary fixture probes never count as sporting context. Exact ordered team
  names, kickoff and explicit event identifiers are required even for fixture
  observations. An old fixture probe cannot write to or bridge a context index.
  Running diagnostics needs explicit opt-in and positive per-provider budgets.
- The legacy inventory scope uses the validated dated inventory/frozen roster.
  Cross-midnight matches and runtime topups are not replacements for the daily
  roster. The native registry owns independent next-day lookahead. Missing
  scope is not permission to process arbitrary rows or prune saved state.
- Guarded fallback and v20 entry points use the existing paper evaluation only,
  never the old enrichment or relief chain. Provider budgets stay unchanged,
  sender flags are off and prior process environment is restored. The previous
  chain's policy overrides are retained in Git history, not active code.
- Semantic price diagnostics require exact fixture, complete full-time market,
  selected book/provider and an explicitly observed, timely quote. A different
  bookmaker or price cannot be substituted; price/EV, previous movement
  decisions and candidate history are not rewritten.
- Legacy Telegram text is not evidence that a forecast is publishable. A
  blocked request reports failure, never an invented success receipt.

Tests of historical private helpers were replaced with behavioral tests of these
contracts, including negative cases, recorded movement on the current API,
and actual empty paper-run execution. No CI check or suite is disabled. A
passing CI is necessary for dry-run integration; it is not evidence of forecast
accuracy or profitable paper results.
