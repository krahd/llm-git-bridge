# Workspace lifecycle, storage and operator retirement

This describes Local Executor Bridge v6's durable workspaces. **GitHub remains
canonical for repository content.** Local worktrees and LFS objects are not
individually the source of truth, but uncommitted work and unpushed payloads
must never be discarded as though they were recoverable remotely.

## Lifecycle

1. `create` / `ensure` allocates an explicitly locked Git worktree and records a
   durable job identity. New worktrees **defer Git LFS smudging** by default;
   tasks that actually need hydrated media must opt into `--hydrate-lfs` at
   creation, or explicitly hydrate only the needed files separately. No
   existing worktree is silently rewritten.
2. `exec` checkpoints and pushes to the job branch. `ready` proves a remote
   checkpoint. `integrate` or `finish` verifies the pinned remote, validates
   and records an integration commit on canonical `main` and an immutable
   receipt. `interrupted` and `conflicted` workspaces are **not retired**.
3. `lifecycle --repo <checkout>` is a read-only inventory of integrated,
   unfinished, interrupted, retired, missing and orphan-registered workspaces.
   Its age-eligible count is **not** a safe-to-delete count. It does not
   recursively inspect worktree contents or contact GitHub.
4. After at least 14 days, an **operator-local, exact-job** retirement can
   inspect a fully integrated job. It does not remove job branches, remote
   branches, receipts, metadata or shared LFS objects. There is no bulk
   retirement and no remote-triggered destructive GC.
5. A durable `retirement_intent` is written **after all preservation checks but
   before unlock/remove**. On operator-side interruption, a subsequent exact
   command can re-lock and recheck an existing directory, or reconcile a
   vanished directory against the original intent and preserved Git refs.
   Missing directories without intent remain unresolved, not automatically
   successful cleanups.

## Read-only status

```bash
python3 shell_bridge/workspace.py --state-dir "$HOME/.local/state/chatgpt-shell-bridge" \
  lifecycle --repo "$HOME/tom-repos/professional-opportunities"
```

To triage without deletions, a conversation may request a bounded list of
age-eligible job IDs using the installed trusted coordinator:

```bash
python3 shell_bridge/workspace.py --state-dir "$HOME/.local/state/chatgpt-shell-bridge" \
  lifecycle --repo "$HOME/tom-repos/professional-opportunities" \
  --candidates --candidate-limit 50
```

The result returns only job IDs, integration dates, and boolean presence
flags (no worktree locations, credentials or raw metadata). It always sets
`preservation_verified: false` and `retirement_authorized: false`. It
does not contact GitHub, inspect ignored files, hash LFS objects, obtain
an operator grant, or retire anything. A candidate remains *only a
candidate*, even if a receipt appears present.

## Operator-only retirement

The active production daemon must be **drained and stopped using the independent maintenance pause** before native deletion. Never stop/upgrade/restart the
service from its own mailbox, and never execute these commands remotely.
The verified native maintenance app provides **Review exact worktree retirement**. It offers bounded age candidates and accepts no remote selection or consent. After the exact reviewed pause has completed, with no queued requests, select one candidate, inspect the full preservation report, and approve one exact review using the native click-only panel. Its direct child verifies the parent executable and release manifest, acquires both locks, rechecks the exact job digest and complete preservation fingerprint, and refuses any changed or ambiguous state. It does not unload or restart the service; the installed independent pause/resume controller owns restoration. Native retirement holds the entire mailbox kernel lock union and rechecks the exact pause evidence, stopped owner, journal and empty queue before deletion; a resumed/replaced pause invalidates the review.

The legacy interactive console is retained for emergency recovery only. No terminal commands or hidden-directory navigation are part of the normal native retirement review. Interrupted removal and explicitly authorised historical pre-receipt integrations use separate recovery procedures.

A successful retirement records the signed before/after available-volume
byte difference, when available. This is a filesystem observation, not an
exclusive attribution of disk space reclaimed by that worktree; snapshots,
clones and concurrent processes may affect it. Interrupted retirements do not
invent a measurement or claim a nonexistent historical receipt.

For a genuinely pre-receipt integration, `--allow-legacy` is possible only
with separate explicit consent. The integration must have matching canonical
trailers and exact remote checkpoint. A **modern** integration lacking its
receipt is never eligible through this compatibility flag.

### Preservation checks and refusals

- Exactly one job under the coordinator's expected `.worktrees/<repo-id>`.
  Original registration must be locked with a matching branch and HEAD.
- Integrated metadata, checkpoint, retention age, immutable receipt (or
  explicitly approved legacy case), commit-message identity, current main
  ancestry and current remote checkpoint are independently verified.
- Git's status, index flags, ignored files and nested filesystems are
  inspected. Unknown ignored files or unknown external filters block deletion.
- LFS tracked pointers must parse. Hydrated files must hash to their pointers,
  and **shared LFS objects must also exist and pass the same SHA-256 hash**.
  Deferred-smudge pointer-only files contain no extra payload and can be
  retired without fetching objects. This does **not** establish remote GitHub
  LFS availability; that must be assessed independently before purging any
  shared LFS store. This GC **never purges** the LFS store.
- The worktree must have no open file handles according to `lsof`, and the
  production bridge must be unloaded. The emergency console requires a TTY
  and explicit matching job confirmation. Noncooperating processes may race,
  there is no absolute protection against arbitrary local adversarial writes.
- No `--force`, `rm -rf`, repository-wide GC, or remote branch deletion.
  Failures raise nonzero status; partial effects leave durable evidence.

## Automatic worktree cleanup

Cleanup starts **on** when there is no saved preference. An explicit opt-out
survives upgrades. To re-enable cleanup choose **Enable Automatic Worktree
Cleanup…** and click **Enable Cleanup**. The setting is separate
from automatic updates and bound to the local bridge and mailbox identity.
Choose **Turn Off Automatic Worktree Cleanup** to revoke it. Quitting the
menu suspends checks until it reopens. No additional LaunchAgent or external
scheduler is installed. Mailbox requests cannot select a checkout or opt in.

The menu checks on enable, at startup and every 15 minutes while available.
Each pass rotates through one candidate, so a blocked job cannot keep others
from being checked. The menu shows the latest outcome. An integrated checkout must be
at least 14 days past integration, carry the bridge's exact lock and modern
receipt, and match both its GitHub checkpoint and the verified integration
on `origin/main`. Older integrated jobs without receipts stay in place by default.

### Reviewing unfinished historical records

The local operator can separately select up to 100 historical jobs for 30
days. The private file `worktree-maintenance/historical-selection.json`
under the operator support directory binds each exact job ID to the SHA-256
of its saved job record and the current mailbox identity. Use
`operator_retirement.historical_selection_bytes` to encode the reviewed
digests and the operator's private file creation helper under the mutation
guard. This file is local operator data. No mailbox request can create a
selection. Removing the selection revokes the review. A changed job drops
out of the selection. Disabling cleanup stops both kinds of checks.

A selected historical job must have been idle for 30 days. Its exact GitHub
branch must still match its local checkpoint. The bridge requires a nonempty
change from the recorded base and the checkpoint itself on the first-parent
history of GitHub main. A merge that only links the branch as a side parent
is insufficient. Conflicts, interruptions, recorded failures, recent activity
and ambiguous evidence block removal. Unlisted unfinished jobs stay in place.

By default a checkout still at its starting commit stays in place, too.
The operator can separately allow `allow_idle_duplicates` for the selected
list. That permits releasing a verified unchanged checkout only if GitHub
main also contains the starting commit. It says nothing about whether the
task was completed. The bridge records `idle_duplicate` or
`direct_main_checkpoint` with the previous job state and evidence. It
marks the checkout retired and retains both branches and job history.
It never creates an integration receipt for these jobs.

### Releasing a checkout without declaring delivery

A separate operator selection allows recovery of disk space for an inactive
job even if it was interrupted, failed, conflicted or never integrated.
Use `operator_retirement.checkout_selection_bytes` with the reviewed job
digests and the same private creation procedure for
`worktree-maintenance/checkout-selection.json`. This grant has its own
purpose, the same 100-record limit, identity, expiry and revocation rules.
The earlier review list never grants this permission.

The bridge still requires 30 days of inactivity, a clean locked checkout,
a recorded base reachable from its checkpoint and the exact local and live
GitHub job branches at that checkpoint. Additional checkout reflog revisions
must be ancestors of that same commit. A saved recovery note, pending
operation, or inconsistent integration record blocks release. A pre-receipt
integration also needs the original job trailers and verified ancestry on
GitHub main. A missing modern receipt cannot use that exception.

The audit records the prior state and whether the proof was
`branch_preserved` or `legacy_integration`. Retiring the former preserves
error details without asserting completion. Integrated jobs stay integrated.
After success with more selected checkouts pending, the menu checks again
after 30 seconds. Each check requires fresh authorization, an idle bridge
and its own pause and resume. Holds leave the normal timer in charge.

Only this explicit checkout selection can preserve ignored CPython bytecode
under `__pycache__`. For up to 256 regular files and 2 MiB total the bridge
saves opaque bytes in a private `bytecode-<sha256>.json` in the maintenance
directory. It verifies the entire archive before removal and records the hash
in the audit. Each JSON key is a relative filename and its value is hexadecimal
file content. Missing evidence, archive failure or other ignored content
apart from verified Finder metadata keeps the checkout in place.

### Shared preservation checks

The bridge inspects tracked bytes and LFS content, Git settings and index
flags, ignored and untracked files, open handles, and worktree registration.
It skips populated submodules and nested repositories. Outside this bytecode exception, only empty gitlink
directories and validated ignored Finder metadata are allowed as exceptions.
Local extras stay in the worktree. Cleanup never purges backups or snapshots.

After preflight, the bridge checks for idle admission, drains and pauses the
single owner, then verifies the selected job and files again under the mailbox
locks. A changed review, queued work or uncertain evidence blocks removal.
It attempts to restore only its own pause on success or failure. If interrupted,
use Local Executor Maintenance to inspect the hold and restore admission.
An unresolved removal intent needs separate exact-job reconciliation.
The timer cannot replay that removal or adopt another maintenance operation.

### Preserving local changes before releasing a checkout

The local operator can review an old linked checkout with
`operator_retirement.custody_review`. This is separate from ordinary retirement.
The review compares files with the actual Git commit and independently checks
shared LFS payloads. It binds the path, repository, branch, commit, job record,
Git settings, checkout metadata, staged blobs, file inventory and inode identities.
The operator can use `custody_selection_bytes` to encode the reviewed rows
(`repo`, `worktree`, `job_id` and the canonical SHA-256 of the returned evidence
as `snapshot`). Create the private `preservation-selection.json` under
`worktree-maintenance` using the same operator guard and private creation
procedure. Removing it revokes the grant. Earlier selections cannot grant this
permission. It expires after 30 days and accepts up to 100 exact reviews.

The menu requires 30 idle days, matching live GitHub history, a linked checkout
under the allowed root and a verified idle pause. A saved job needs its own
branch, lock, repository and preserved checkpoints. An explicitly selected
unlocked scratch checkout in a recognized temporary directory can qualify
without a job. A moved published branch, foreign lock, nested repository,
interrupted Git operation, active handle or changed review blocks the operation.
The menu never pushes branches or infers integration from this workflow.

Each attempt creates a private, same-volume `preserved-<snapshot>` directory.
The bridge verifies copies of the Git metadata and staged blobs, creates local
recovery refs, and renames the checkout into `files`. It compares the full
inventory again before asking Git to unregister the absent original path. It
then discards only individual regular files inside private storage that match
verified Git or shared LFS content, after rechecking identity and bytes.
Links, unusual metadata, local edits and extra files remain in storage.
Nothing executes from the preserved checkout.

To recover, use `intent.json` to identify the original repository and commit.
In a fresh separate checkout of that commit, consult `inventory.json` for missing
paths, original modes, hashes and local versions under `files`. Inspect links
before copying them. The original index is in `metadata/index`. The `objects`
directory contains staged blobs differing from the commit, named by Git ID.
The matching recovery ref prefix is recorded in `complete.json`. Keep the
shared repository and LFS store. This is a local recovery record, not an
independent repository backup.

An attempted directory without `complete.json` requires local inspection.
Keep both paths and the journal intact. The timer skips prior attempts,
including incomplete ones. Never replay an interrupted removal.

### Reviewing a stopped handover before Git removal

An ordinary selection always skips prior attempts. If the full directory has
moved but Git still has the original locked registration and unchanged job
intent, a local operator can inspect both paths and all saved evidence. Keep
the original grant under a separate private name. For this specific case only,
create a fresh selection with an extra `handover` field on the inspected row.
Its value is `_snapshot_id([sha256_of_original_intent_json, sha256_of_live_job_file])`
using lowercase hex digests of the exact file bytes. Bind the original
snapshot and do not infer consent from an earlier attempt.

The menu prioritizes that review. Under a fresh idle pause it must still find
the exact job, lock, untouched administration data, local recovery refs, live
GitHub history and a matching complete inventory in private storage. The
original checkout path must remain absent. No checkout is moved again.
On a case-insensitive volume the recorded spelling of the Git administration
parent may differ only in case. The controller checks both original spellings
for redirection and requires the same device and inode. The exact job and
checkout paths, original Git pointer and recorded identities still have to match.
Before Git can unregister, the controller exclusively creates
`reconciliation.json`. That marker, a completed attempt, or a recovery hold
prevents another automatic attempt. Changed evidence, an unlocked registration
or a prior removal needs separate inspection. Private diagnostic records
capture the failing step without recording command output or file contents.

On macOS the controller waits up to three minutes between open-file probes
at each post-move check. Every reader must clear, including indexers.
Revocation during a wait stops the operation. A genuinely empty saved
`logs/HEAD` must match the empty digest and the live file. Other private
records still reject empty input.

For an inspected handover only, if a retained file has the same bytes, inode,
mode, owner, link count, size, modification time and flags, but its filesystem
status change time has changed, the operator can specify `retained_inventory`
as the exact fresh inventory digest on that handover row. This permits only
the reviewed status timestamps for up to 128 regular files already classified
as `keep`. The reconciliation record saves the new timestamps beside the
unchanged initial inventory. The files stay in recovery. A change to a copy
selected for release, any other difference or a stale review stops the action.

### Interrupted historical removal on macOS

The menu retries an unavailable startup preference at the next timer tick
when activation held the operator lock. It keeps an explicit opt-out.

A directory can remain after Git drops its registration. The bridge leaves
the recorded intent in place and skips ordinary retirement. While the
original selection is valid, a local operator can separately review one
small remainder. The private `archive-selection.json` in the same support
directory is encoded by `operator_retirement.archive_selection_bytes` for
that one job and expires in 24 hours. Remove this file to revoke the review.
No mailbox request can provide an archive selection.

The menu verifies the original intent, directory identity, GitHub evidence,
remaining files, Git pointer, absent registration and approved inventory.
It refuses unique content, links, nested repositories and active handles.
Under the same idle pause and locks it renames the complete remainder into
a fresh private `archive-<job digest>/checkout` on the same volume. A sibling
`review.json` preserves the prior job and the exact hold. A changed review
or prior archive attempt blocks the move. No Git removal is replayed.
Inspect the archive and retained intent independently if interrupted.
Archiving preserves the data and claims no recovered disk space.

On macOS, qualify source changes using both Python test suites, the native
macOS CI lane, and the canonical
[V6 production operations](V6_PRODUCTION_OPERATIONS.md) before upgrading the
single production LaunchAgent. This source change is not a deployed service.

## Individually reviewed maintenance

The installed menu reads an optional private `worktree-maintenance/reviewed-maintenance.json`
under Application Support in automatic mode. An operator prepares exact rows with
`operator_retirement.review_plan_bytes` against the installed identity. Keep the
plan and all receipts outside repositories. The mailbox has no submission path.
Switching off automatic cleanup or withdrawing the plan prevents further work.
Keep prior evidence for inspection. One row runs per pass under the existing
operator guard. A failed attempt or existing recovery directory blocks replay.

* A build row names one linked branch and commit plus exact ignored files,
  sizes, hashes and any retained environment counterparts. Only declared CMake
  products, Cargo incremental files and matched uv cache copies qualify.
  The bridge checks the index, history tip, cache evidence, metadata, idle age
  and handles, and drains the keeper. It verifies every compressed copy before
  moving any originals. No clean script runs. To recover, find the zero-based
  position of the relative path in `build-<snapshot>/intent.json` under
  `grant.files`. Decompress the corresponding numbered gzip file into a fresh
  location, verify its listed size and SHA-256, and restore with the mode and
  modification time in `evidence.stamps` only if the destination is still
  absent. Inspect any remaining numbered originals before recovery.
* The two checkout exceptions require unchanged snapshots and indexes.
  An integrated job relocated into projects must still point to the absent
  original root and match its recorded identity and the new registration.
  An interrupted job one commit ahead needs the exact remote job checkpoint
  and a named recovery branch at the child commit. Both use local recovery
  refs, original metadata and the normal preservation handover. Neither case
  changes remote branches. Destructive selections expire after 30 days.
* A scheduled row carries only a job, paths, commit and earliest UTC epoch.
  The next enabled menu pass at or after that time checks inactivity again.
  Recent job, Git or filesystem activity defers the review. The bridge writes
  a private recheck receipt with the outcome or next due time. This route
  cannot retire a checkout or turn a result into a cleanup selection.
