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
| `bridge-health` | Read bounded local health metadata |
| `bridge-disk` | Read filesystem capacity; does not estimate reclaimable bytes |
| `bridge-worktrees` | Read existing coordinator lifecycle inventory and bounded candidate IDs |
| `bridge-static` | Parse bridge Python sources and validate installer shell syntax |
| `bridge-core-tests` | Run the canonical Python test suite in an isolated Mac sandbox |
| `bridge-mac-tests` | Run the bridge regression test suite in an isolated Mac sandbox |

Only the fixed `bridge-health` and `bridge-disk` reads may be
preapproved at operator installation and run without repeated clicks.
Git-derived inventory/static checks and both test-suite actions require
fresh native local approval. This avoids preapproving operations that
traverse agent-editable source or Git configuration. In either case there
is no privileged arbitrary shell, selected executable, selected path, selected
network host or caller-selected test command. The fixed test actions require a
clean main checkout with canonical `krahd/llm-git-bridge` origin, print the
exact Git commit, deny external network access and limit filesystem writes to
a temporary scratch directory. A failed test or Seatbelt denial is a hold, not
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
  "trusted_operation": {"name": "conversation-workflows", "action": "bridge-mac-tests"},
  "operation_id": "qualify-bridge-mac-unique-id",
  "write_scope": "auto",
  "explanation": "Run the pinned bridge regression suite in the local Mac sandbox and report the outcome.",
  "timeout_seconds": 300
}
```

This is a schematic example, not a mailbox request. Do not reuse the
placeholder path or ID.

## Out-of-band operator app

The operator-owned v6 installer bundles **Local Executor Maintenance.app** in
the inert release directory. It is not a daemon, never owns the mailbox, does
not automatically start at login, and cannot be triggered as a remote
`trusted_operation`.

From a locally launched copy of the app, the operator may:

1. inspect a read-only census;
2. compare local source with canonical GitHub `main`, and approve an exact
   non-destructive fast-forward without reset, clean or arbitrary hooks;
3. preview the checked-out canonical source commit and locally approve
   staging an inert release;
4. review a full operator plan; the app captures exactly reviewed bytes in
   a private `operator-plans` directory instead of trusting a mutable
   conversation-generated plan file;
5. qualify the **exact release commit on the operator Mac** through the app:
   immutable source snapshots, fixed static checks and both suites. A private
   qualification record binds the passing results to that commit and the
   local macOS version; `migrate` refuses any unqualified commit;
6. obtain a fresh census fingerprint, inspect the exact plan, and locally
   approve guarded `migrate`;
7. independently `verify` the installed single owner; or select a run
   directory for explicit `rollback`;
8. inspect bounded worktree **age candidates**, which never authorises deletion.

The staging helper `operator_stage.py` checks canonical GitHub `main`,
the local clean revision and the installed production identity, then creates
an operator-owned local Git clone before running the installer. It never runs
an installer script directly from the concurrently agent-writable checkout,
uses `--upgrade-stage-only`, and independently verifies the release
manifest. Incomplete or reused installation paths require operator
reconciliation. Staging registers fixed conversation workflows only after the
operator has explicitly approved that action.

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
open-handle inspection and exact confirmation. The Mac app does not
manufacture a TTY, call `gc`, or suppress that guard. A later independently
authenticated native retirement workflow is required to remove the last
Terminal-only cleanup operation; it must be designed and qualified without
loosening the current operator boundary.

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
