# Reviews page performance

The Reviews page requests `/api/report?compact=1`. This response contains PR
summaries, latest and running session references, recent publication activity,
and complete aggregate and per-run usage totals. Full PR descriptions, patches,
attempts, execution evidence, session history, and publication history load from
`/api/job` when a PR is selected. Selecting a specific run retains that run's
publication scope. The original full `/api/report` API remains available.

The default ALL report is built, sanitized, serialized, and compressed by a
background reader. Requests reuse its immutable bytes while the next report is
being prepared. The reader checks ledger revisions every two seconds and reuses
unchanged bytes, rebuilding at least every 30 seconds; the displayed
capture time identifies the snapshot being shown. A build failure produces the
existing ledger error response. Manual refresh uses `fresh=1` to read the ledger
directly. The full ALL API also uses a prepared report on demand, with its reader
suspended after 30 seconds without requests. Closing the HTTP server stops its
background readers. Reporting uses
read-only SQLite connections and does not change review scheduling or gates.
Revision fingerprints cover historical results and publication records, so an
open detail view refreshes even when the latest job's state has not changed.
The posted-comment metric counts the full history, independently of the recent
activity window. Undispatched jobs obtain descriptions from their original
run's snapshot, matched to the reviewed head.

Jobs and attempts are indexed in memory by run and job before aggregation, so
each session no longer scans every historical job and attempt. The compact ALL
view reads saved PR evidence only for the latest job in each PR group. A
specific-run report loads only that run's snapshot and configuration, rather
than decoding every historical snapshot.

## Measurements

On November 30, 2026, the live Reviews report transferred 201,849,842 decoded
bytes and took 23,122.7 ms in Chrome. A read-only preview of the changed page
using the real ledger (387 PR groups, approximately 4,000 jobs and 1,744 runs)
transferred 325,194 bytes including HTTP overhead. The list appeared after
417.4 ms on the first navigation and 138 ms on a repeat navigation. Report
transfer took 4.6 ms and 11.6 ms respectively. The preview used prepared report
bytes; these measurements exclude service startup and its first report build
(approximately 1.2 seconds).

After guarded deployment, Chrome measured the live report at 9.3 ms and 348,206
transferred bytes. Three fresh client-side loads showed the 387-row Reviews
list after 53, 51, and 54 ms, with the selected PR's details completing after
257, 589, and 348 ms. A direct specific-run report took 25 ms after limiting its
snapshot query to the selected run. These are local machine measurements, not
guarantees for other devices or larger datasets.

The deployment verifier confirmed all 1,747 saved runs, empty queued and active
sets, configuration, auth hashes and auth root, runtime publication/harness
settings, maintenance settings, both watches, and the served assets matched
the pre-reload receipt. Local receipts are
`.agentops/reviews-performance-before.json` and
`.agentops/reviews-performance-after.json`.
