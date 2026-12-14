# Conversation-first Mac operation and operator maintenance (v6)

This document is an implementation contract, not evidence of a deployed
release. Current production identity and the release-acceptance record must
always be verified separately.

## Direct conversation capabilities

A conversation can already use the installed bridge's read-only shell, offline
repository-scoped shell and durable workspace coordinator. The production
`health.json` advertises `conversation_capabilities` after that release is
installed. It lists symbolic trusted actions **only when the installed
executable passes SHA-256 verification**; this advisory list grants no authority.

An operator may additionally enable `conversation-workflows` during a
guarded, out-of-band v6 upgrade. The operator-owned installer copies
`conversation_workflows.py` outside the agent-writable root and registers its
exact SHA-256 and fixed root in the manifest-protected configuration. The
conversation can then submit protocol-1 trusted-operation requests with
`name: "conversation-workflows"` and one of these actions:

| Action | Effect |
| --- | --- |
| `bridge-health` | Read bounded local health metadata and a fixed aggregate Mac process/launchd owner observation (no raw process details; not a native cutover or lock-ownership receipt) |
| `bridge-disk` | Read filesystem capacity; does not estimate reclaimable bytes |
| `bridge-worktrees` | Read bounded coordinator state metadata and age candidate IDs, without Git execution |
| `bridge-static` | Parse bridge Python sources and validate installer shell syntax |
| `bridge-core-tests` | Run the canonical Python test suite in an isolated Mac sandbox |
| `bridge-mac-smoke` | Run fixed portable bridge regression modules in an isolated Mac sandbox; not native release acceptance |

Only the fixed `bridge-health` and `bridge-disk` reads may be
preapproved at operator installation and run without repeated clicks.
Metadata inventory, canonical static checks and both test actions require
fresh native local approval. This avoids preapproving operations that
traverse agent-editable source or Git configuration. In either case there
is no privileged arbitrary shell, selected executable, selected path, selected
network host or caller-selected test command. The fixed source actions fetch public canonical GitHub main into a private snapshot, never execute Git from an agent-editable checkout, and report the exact source SHA. Candidate tests run without external or loopback network and with scratch-only writes. The remote smoke result is never full native acceptance. A failed test or Seatbelt denial is a hold, not
permission to rerun unsandboxed. Full Mac acceptance still requires human
verification of native UI/daemon ownership and test behaviour.

Example, using the operator-configured existing `cwd` and a **new** durable
operation ID (the client generates both IDs; never reuse changed request
bytes):

```json
{
  "protocol": 1,
  "id": "qualify-bridge-mac-unique-id",
  "cwd": "/the/operator/allowed/root",
  "trusted_operation": {"name": "conversation-workflows", "action": "bridge-mac-smoke"},
  "operation_id": "qualify-bridge-mac-unique-id",
  "write_scope": "auto",
  "explanation": "Run the fixed bridge smoke modules in the local Mac sandbox and report the outcome.",
  "timeout_seconds": 300
}
```

This is a schematic example, not a mailbox request. Do not reuse the
placeholder path or ID.

## Bridge updates

Bridge 6.1 locates, stages, qualifies and installs updates from its own
menu. **Check for Updates** presents one exact restart review. **Use
Automatic Updates** authorizes the same checks and restart under a standing
local policy. The request mailbox accepts advisory proposals only. See the
[production runbook](../shell_bridge/V6_PRODUCTION_OPERATIONS.md) for the
initial transition and interrupted-update recovery.

The request approval queue is disabled for Bridge 6.1. The bridge continues
to run activities already permitted by the configured repository and workspace
scopes or by explicit local preapproval. Requests that need additional
authority receive a rejection.

## Historical standalone operator app

The operator-owned v6 installer bundles **Local Executor Maintenance.app** in
the inert release directory. It is not a daemon, never owns the mailbox, does
not automatically start at login, and cannot be triggered as a remote
`trusted_operation`.

Before Bridge 6.1, an upgrade began with **Update Bridge** in the verified Maintenance app. The app handed the exact private plan to the verified candidate through a LaunchServices open-document event. The candidate checked bundle and plan identity and obtained separate preparation and cutover reviews. The archived standalone app remains available for historical recovery workflows.

The preparation sequence is unchanged. One exact preparation review covers the direct Mac qualification (or reuse of a matching receipt), the narrow recovery directory permission repair if needed, and the single managed Applications link update. The helper verifies the canonical revision, review fingerprint, live configuration, runtime identity, and recovery history before and after qualification. It does not mutate services or journals. The app then obtains a fresh exact census and offers one separate cutover review; migration itself verifies the installed single owner before returning. If the exact release is already installed, it verifies the owner instead of replaying migration. Failed or stale preparation requires reconciliation, not an automatic cutover. The individual inspection and recovery buttons remain available for exceptional cases.

From a locally launched copy of the app, the operator may:

1. inspect a read-only census;
2. preview the canonical GitHub main revision and locally approve staging that
   exact commit from a private, fresh HTTPS clone; the operator checkout is untouched;
3. review a full operator plan; the app captures exactly reviewed bytes in
   a private `operator-plans` directory instead of trusting a mutable
   conversation-generated plan file;
4. qualify the **exact release commit on the operator Mac** through the app:
   immutable source snapshots, fixed static checks and both suites. A private
   qualification record binds the passing results to that commit and the
   local macOS version; `migrate` refuses any unqualified commit;
5. obtain a fresh census fingerprint, inspect the exact plan, and locally
   approve guarded `migrate`;
6. independently `verify` the installed single owner; or select a run
   directory for verified pre-bootstrap recovery review; the controller refuses
   unsealed, changed, partial, post-bootstrap or previously attempted rollback;
7. inspect bounded worktree **age candidates**, which never authorises deletion;
8. inspect and review one exact worktree retirement inside the verified native app, only after a completed exact independent maintenance pause and an empty pinned queue. The reviewed hold and kernel lock union remain binding throughout removal.

The staging helper `operator_stage.py` reads the actual loaded keeper's private config and PID-bound manifest health, fetches the reviewed public canonical GitHub revision in a private snapshot, and stages only `--upgrade-stage-only`. It verifies that the loaded keeper and configuration remain unchanged and checks the staged manifest and interpreter. The full direct Mac suites run only in the independent, locally approved app on isolated canonical snapshots, not as mailbox test requests. Incomplete or reused staging paths require reconciliation.

The existing `v6_consolidate.py` rechecks release identity, operator process
ancestry, active requests, locks, journal and approval state before every
migration. The migration keeps one owner, never replays indeterminate
requests, and stops with a durable HOLD on ambiguous partial effects.

## Worktree cleanup boundary

`workspace.py lifecycle --repo REPO --candidates` may list **age candidates**
in conversations. Every candidate is explicitly marked
`preservation_verified: false` and `retirement_authorized: false`.

Worktree deletion itself still requires the separate, single-job
`workspace.py gc` operator safeguards: independent GitHub checkpoint,
integration receipt, LFS and ignored-file verification, unloaded daemon,
open-handle inspection and exact confirmation. The verified native app has a local exact-job inventory and preservation review. Its directly verified native child requires positive quiescence, exact release and metadata identity, both locks, all existing preservation checks, and the fresh review fingerprint from the local click-only panel. It does not manufacture a TTY, bypass the legacy console guard, stop or restart the daemon, permit legacy override, or reconcile interrupted deletions. The legacy console is retained for emergency recovery only. Independent safe quiescence/restoration and Mac canary acceptance remain required.

## Release acceptance

Before claiming the workflow is operational:

- GitHub Linux and macOS CI, including native Swift typechecking, must pass.
- The operator Mac must pass its own source/unit/runtime qualification.
- Operator staging must be confirmed inert: live daemon PID and journal
  counters unchanged.
- Single-owner migration must satisfy the canonical
  [production runbook](../shell_bridge/V6_PRODUCTION_OPERATIONS.md), including
  its local approval tests and exact-request replay smoke.
- The installed health catalogue must list the configured symbolic actions,
  and an approved harmless helper action must execute once with a matching
  durable receipt.
- Worktree removal remains disallowed until a separately verified, locally
  authorised single-job canary and actual reclaimed-byte measurement.

No repo commit or PR completion should be described as installed on the Mac.

### Process verification boundary

Fixed test actions use a private receipt pipe and a supervisor that retains the test group's identity until residual same-group processes have been checked. Timeout or surviving same-group work fails the action and invokes bounded TERM/KILL cleanup. Observed live descendants that leave that group cause an operator hold, not permission to signal unrelated sessions. Process-table sampling cannot establish containment of arbitrary detached or reparented processes; no report asserts that guarantee. Conversation tests still execute only the fixed public canonical snapshot under inherited Seatbelt file/network restrictions. Full direct operator Mac qualification is a separate approved operation, and its test lanes require process-group evidence. Host process-census regressions are not represented as passing in the nested smoke lane.

## Emergency upgrade from an existing Mac checkout

The legacy checkout entrypoint is reserved for explicitly approved emergency
recovery.
The script checks canonical main, successful exact-commit push CI, local prerequisites,
and the canonical bootstrap blob before asking for STAGE. All three required
release jobs must have passed in the same successful push attempt; network
or CI uncertainty causes a clear HOLD without staging. It does not pull again,
change the working checkout, migrate the service or delete worktrees. The ZIP remains optional.
