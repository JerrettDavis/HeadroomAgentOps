# Dashboard performance

The dashboard loads the selected workspace and shares one browser authorization
session across its tools. Switching tabs refreshes that workspace immediately;
automatic polling follows the active tab and pauses when the page is hidden.
The refresh control targets the active workspace. Main CI alerts still receive
a lightweight background summary when maintenance is not open. Review admission
and provider enforcement remain server responsibilities.

Benchmark Studio, its measured designer, source preparation, file navigation,
maintenance and stacking reuse the shared request helper. Concurrent launcher
reads share one request. An explicit token rejection refreshes authorization
once; a failed or timed-out mutation is never automatically retried. The compact
launcher response retains complete hold/reuse counts without sending historical
review notes. The original full launcher API remains available.

Unchanged queue rows, PR details, run choices, benchmark jobs, histories, prepared
sources and selectors keep their DOM nodes. This avoids repeated parsing and
layout and preserves keyboard focus, text selection and expanded tool controls.
Maintenance repair metadata is read in one batch instead of once per incident.

Prepared Reviews reports check database and WAL revisions every two seconds.
Unchanged data reuses the same bytes, with a maximum 30-second rebuild interval
for file-only evidence changes. Running heartbeat ages are calculated from
their persisted timestamp in the browser. The legacy full ALL report is also
prepared on demand; its background reader suspends after 30 seconds without a
request and is renewed before a later client reads it. `fresh=1` requests read
the ledger directly. Freshness timestamps remain the actual capture time.

Large GET responses support gzip. Static assets have weak content ETags and
private caches that must revalidate; changed assets are fetched after deployment.
Dynamic status remains `no-store`. Token-bearing launcher responses are not
compressed. Conditional requests and clients that disable gzip are covered by
the native HTTP tests.

Source search and provider model discovery retain their existing account and
freshness boundaries. Docker builds, GitHub operations, tool installation and
provider calls still perform their real work and validation; UI caching grants
no execution or publication permission. Bedrock discovery intentionally resolves
the current AWS identity each time because credential-process, SSO and profile
rotation cannot safely be identified by an environment-only cache key.
