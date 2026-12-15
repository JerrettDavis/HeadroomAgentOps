# Automatic PR reviews

Start the dashboard with `python -m agentops panel` and open **Automatic reviews**
from the header icon:

- **Review new PRs automatically** schedules newly observed PRs and unreviewed required-review backlog,
  including explicit review requests when GitHub has not marked the PR approved.
- **Review updated PRs automatically** checks the PR contribution when its head commit changes.
  With verified prior analysis, unchanged contributions (including main updates
  and mechanical conflict resolutions) and dependency-only updates skip agent work.
  Hunk line numbers may move; function anchors and surrounding context must match.
  Python formatting is compared using complete hash-verified source tokens, preserving
  strings, indentation and logical newlines. Missing or truncated evidence requires review.
  CI and discussion updates are rechecked against saved analysis; they do not
  automatically start an unlimited sequence of fresh reviews.
- **Only review non-draft PRs** keeps draft PRs waiting until they become ready.

The first complete inventory establishes a baseline for ordinary PR events, while
eligible `REVIEW_REQUIRED` PRs are caught up immediately. Previously attempted
required reviews use the updated-PR toggle; never-reviewed PRs use the new-PR toggle.
The server polls every minute while either review trigger is enabled.
Settings, observed heads, and pending events persist in `auto-review.json` in the
configured state directory. Restarting the dashboard preserves them. Turning both
triggers off pauses observation; changes detected after resuming can be reviewed.
A pending event remains available while its trigger is disabled. Closed PRs are
removed on the next complete inventory. Incomplete inventories never dispatch work.

`review_notes` in `auto-review.json` records the current head, source review job,
comparison reason and immutable evidence references across sessions. A skipped
update never grants approval, test coverage or CI qualification to the new head.
The baseline remains the last actual analysis, so multiple small updates are
compared cumulatively. Existing unresolved findings remain in the prior evidence.
Dependency-only handling covers modified standard lockfiles and changes confined
to dependency fields in `package.json` and `pyproject.toml`; scripts, build settings,
renames, removals and mixed code updates require review.

Use **New Review** to explicitly re-review a PR regardless of automatic skips.
Manual launches use `--force-fresh`; CLI runs can also pass that flag. For material
updates, workers receive `review-delta.json` and `previous-review-notes.json` and
reuse source-reading coverage only for verified identical Git blobs. Full prior
evidence remains available for targeted lookups. Main interactions, unresolved
findings and current validation still require attention.

Queue discovery completes one paginated traversal without requiring the whole
repository to remain unchanged for a second pass. Preview and launch independently
revalidate selected heads, draft status, targets and current main, so new
arrivals elsewhere cannot repeatedly cancel an already selected batch. Workers
still collect fresh detailed discussion and CI evidence before reviewing or publishing.

Reviews use the server's configured harness, model, publication setting, author
exclusions, and worker concurrency. Automatic batches wait for coordinators launched
by this dashboard to finish. The shared ledger enforces worker capacity. A stale
job or comment-only review does not complete a required review: auto runs require
a qualified approval or supported change request. Prior analysis is retained for
qualification follow-ups. Completed mandatory attempts that still lack a decision
are shown as unresolved holds rather than rerun in an unlimited model loop.
Existing manual review and requalification controls remain available for resolving
these holds. A new head or main permits a fresh required-review attempt.

Saved worker outcomes of `held` and `needs_followup` remain eligible for evidence
refresh. New discussion, notices, or terminal CI failures can queue a follow-up;
unchanged blockers do not repeatedly launch agents. Reusing source analysis for
a required or requested review keeps a `review_followup_required` attention item
with the saved qualification reasons. Source reuse alone never completes the review.
Held Dependabot preparation is requalified when main changes, even when the prior
worker proposed only a comment. Existing same-revision attempts still prevent an
unlimited sequence of repair sessions, and repair/publication gates still apply.

Approval is blocked while any Devin review thread remains unresolved, including
outdated threads. Thread coverage or a worker's claim that a finding is fixed or
erroneous does not waive the hold. Resolve a thread on GitHub only after verifying
the fix or error with concrete evidence, then requalify the review. The publisher
fetches current discussion and resolution state immediately before approval;
Devin inline comments without verified thread-resolution metadata also block it.

Failed workers retry with an increasing delay, starting at five minutes and
capped at one hour for the same head/main. Successful or active work takes
precedence over old failures. Other PRs and new revisions remain eligible.

Jobs queued in stopped sessions never count as completed reviews. If such a job
hid a head that has not been analysed, the updated-PR trigger rechecks it against
actual prior analysis, even when that head was already inventoried. Equivalent
diffs retain a verified skip receipt bound to head, target, repository, inventory
update time and main; materially changed contributions are queued normally.
An already-analysed identical head in the same source repository and target
branch reuses source analysis without fetching full PR discussion again. This
scheduling shortcut never reuses approval or target/main qualification.
Verified unchanged-head receipts can be rebound after a main-only update without
reloading unchanged issue/review history. The inventory identity and latest
analysis must still match, and a fresh thread check must confirm unchanged thread
state. Pending approvals and changed or newer evidence require requalification.

The ALL dashboard view includes historical PRs and closed PRs. Its historical
outcome fraction is not live review coverage. Queued jobs from stopped sessions
are labeled **Stopped before dispatch** and excluded from **Queued for dispatch**.
Earlier persisted analysis is labeled separately and does not imply that a newer
head was reviewed.

An unpublished approval proposal against an older main is surfaced as
`target_qualification_required`, even when GitHub still displays an earlier
change request. It remains a hold rather than silently disappearing from work
status. Newer completed analysis supersedes the old proposal. A main-only update
does not automatically consume another model session or bypass qualification;
explicit follow-ups reuse prior notes and unchanged-file coverage.
Unpublished approval proposals against current main also remain visible with
their saved qualification reasons. Equivalent-contribution skips are counted as
reused analysis, separately from unresolved holds. Current analysis and successful
publication are distinct states; neither a skip nor an old proposal grants approval.

Every five minutes a single background task rechecks up to four outstanding
current-revision reviews without blocking inventory polling. Attempt timestamps persist independently of success so malformed records
cannot starve later reviews. Existing gates can release qualified approvals when
CI completes; new relevant evidence can queue a follow-up within the original
attempt budget. Resumption revalidates every queued PR's head, main, draft status,
author exclusions, and saved/current publication authorization. Ineligible queued
jobs are withdrawn atomically without cancelling already running workers.

Workers must distinguish reused analysis from newly executed tests. Readiness
still requires an actual passing test in the current session; reused artifacts
must not be relabeled as fresh results. Qualification and publication guards are
unchanged by automatic reconciliation.

The page shows whether auto mode is enabled, the last successful inventory time,
eligible work, unresolved holds, and polling errors. The dashboard server must remain running; the browser tab may
be closed. Settings updates require the same local origin and launch token as
manual review launches.

Dependabot PRs never receive change-request reviews. Workers prepare and test
maintainer fixes and propose candidate pushes through the existing publication
checks. Unresolved repair blockers remain visible rather than approving an unfixed
defect or asking Dependabot to repair it. No automatic merge is performed.
