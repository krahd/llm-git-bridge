# Using Local Executor Bridge v6 from an agent

This is the supported **v6** client workflow. The old protocol-v2 transaction mailbox, repository index and `llm-git-bridge` CLI are legacy features; see [legacy usage](usage.md) and [legacy protocol](protocol.md) only when intentionally testing that implementation.

## Conversation-first execution

Run the client and validation commands yourself using available tools. They are machine-facing examples, not instructions for the operator to paste into Terminal. Do not ask the operator to download or run scripts or navigate hidden release paths. Use the native approval interface and independently launched verified Maintenance app for supported local actions. If no permitted capability exists, record the exact blocker and preserve the working installation. Emergency recovery remains an explicit independent operator decision.

## Boundaries and prerequisites

Local Executor Bridge executes commands as the logged-in Mac user, subject to its sandbox and local approval gate. The mailbox is privileged infrastructure: restrict its Google Drive permissions. Do not publish real mailbox IDs, tokens or private repository paths in public skill bundles.

Before submitting commands, verify the actual Mac installation rather than reusing sample identifiers. A client requires:

1. A Mac with exactly one installed, running v6 daemon and a known allowed repository root.
2. A Drive client able to **upload raw bytes**, not merely create Google Docs, and fetch raw JSON results.
3. The current root, requests and results Drive IDs, verified against the daemon's `health.json`.
4. An existing `cwd` beneath the allowed root and a new, never-before-used request ID.

Read [installation](installation.md) for first-install instructions and [production operations](../shell_bridge/V6_PRODUCTION_OPERATIONS.md) for upgrades. **Never upgrade or restart the daemon through its own mailbox.**

## Prepare and verify a request

A read-only example (replace every example value):

```json
{
  "protocol": 1,
  "id": "example-status-001",
  "cwd": "/Users/you/repos/example",
  "command": "git status --short --branch",
  "explanation": "Inspect the current Git branch and working tree without changing files.",
  "timeout_seconds": 30,
  "write_scope": "read_only"
}
```

Save the exact UTF-8 bytes as `example-status-001.json`. Check the request **before** upload:

```bash
python3 skills/mac-git-bridge/scripts/v6_client_check.py request example-status-001.json
```

The validator prints a SHA-256 of those bytes. Keep the exact original file unchanged: this digest is required when verifying the result. Do not place secrets in requests or journalled explanations.

The validator is a **conservative offline client sanity check**. It cannot prove that a remote `cwd` exists, that an explanation is truthful, that a command is safe, that a connector has write access, or that the Mac daemon will grant permission. Its successful result is **not authorisation**.

## Transport: submit once, read exactly once

Upload the verified raw JSON file to the pinned `requests/` folder. Save the returned Drive file ID. An uploaded Google Doc, local file or text search hit is not an accepted request.

The client upload implementation is provider-specific. Some connectors require a generated file reference rather than a path or arbitrary text; confirm the actual tool schema and the file's destination MIME type. Do not assume the example Google Drive adapter from the [measured smoke](v6-client-smoke-2026-10-30.md) works for every client.

Retrieve **only** the matching `results/example-status-001.json`. Download raw result bytes and verify them locally:

```bash
python3 skills/mac-git-bridge/scripts/v6_client_check.py result example-status-001.json --request /path/to/original/example-status-001.json
```

Use distinct local paths when the request and result have the same basename. The validator checks `protocol`, `kind`, ID and filename, **exact uploaded request hash**, completion status, exit code and timeout/output completeness. It returns a nonzero process status on failure. A successful command is not proof of a particular Git mutation; inspect the actual repository and canonical remote separately.

If the result is missing, inspect `health.json` once and determine whether the request is pending. Do not busy-poll a whole folder or retry an ambiguous mutation. A request with STARTED but no provable FINISHED state is `indeterminate`: reconcile its effects before submitting any new operation.

## Health and deployment identity

Obtain the latest `health.json` from the installed mailbox root, then run:

```bash
python3 skills/mac-git-bridge/scripts/v6_client_check.py health health.json
```

This checks v6 identity, build manifest integrity and presence of pinned IDs; **it does not verify those IDs against your private deployment configuration**. Compare IDs explicitly and inspect the installed `build_source_commit`. Published GitHub `main` may be newer. A stale heartbeat alone does not prove daemon failure.

## Discover what conversations can actually execute

The installed daemon publishes an advisory `conversation_capabilities` object
inside `health.json` / `doctor`. Read it from the pinned mailbox before
claiming that an operator-specific local action is available.

- `raw_shell` names the unprivileged raw-shell modes.
- `trusted_operations` contains only names and permitted action names whose
  exact installed helper currently passes descriptor and SHA-256 verification.
  No executable path, resource root or credential is published in this field.
- `unbounded_system_shell: false` means that requesting `write_scope=system`
  cannot turn arbitrary commands into approved host-wide execution.
- `production_maintenance` and `worktree_retirement` remain
  `operator_only`. Their installation and destructive steps cannot be run
  through the mailbox used by the service being maintained.

Discovery is **not approval or proof of execution**. The daemon re-verifies a
trusted helper when admitting and running each request; a catalogue snapshot
may become stale. Trusted operations use the existing request shape
(`trusted_operation: {"name": "...", "action": "..."}`), with an exact durable
`operation_id`, `auto` scope, a truthful `explanation`, a valid `cwd` and
no arbitrary shell command or stdin. An unlisted action must never be invented
or converted into a privileged raw shell command.

A conversation should use an existing bounded capability automatically,
request native approval when the operation requires it, and explain a missing
capability only when none is installed. The catalogue itself does **not**
register new actions, change local policy, upgrade a service or create a
second executor. See [conversation-first execution roadmap](https://github.com/krahd/llm-git-bridge/issues/98).

## Fixed conversation workflows (operator-installed opt-in)

Once a qualified release has been installed with the explicit operator opt-in,
its advisory `conversation_capabilities.trusted_operations` may list
`conversation-workflows`. Only then may a client submit one of the fixed
`bridge-health`, `bridge-disk`, `bridge-worktrees`, `bridge-static`,
`bridge-core-tests` or `bridge-mac-smoke` actions. They require a
new logical `operation_id`; only the fixed health and disk reads may be
operator-preapproved at installation. All other workflow actions require
fresh native approval. The advertised `preapproved_actions` must match the action
exactly; no agent controls executable paths, shell arguments, test selectors or remote
network endpoints. A capability missing from the installed health report is
**not** available merely because its source code appears on GitHub.

The full safety/installation and independent operator-UI contract is in
[Conversation-first Mac operations](CONVERSATION_FIRST_MAC_OPERATIONS.md).
The release app is a locally launched, non-daemon frontend to the existing
verified migration controller; it is not a remote trusted operation.
Actual retirement remains independently operator-only. Do not prescribe a Terminal workaround when the required native capability is unavailable.

## Typed local-model inference, project evaluation and advisory updates

These extensions are discovered independently from protocol/version number.
Only use a field when the installed, verified health catalogue advertises
the corresponding capability and current action.

- `local-model` is an owner-enrolled trusted operation. Use exact typed
  `parameters`, an installed model tag and digest, explicit resource
  ceilings and a durable operation ID. Status is available separately;
  generation may be unavailable during a residual inference hold. Schema 2
  generation (if advertised) preserves role-ordered messages, JSON response
  format, and bounded temperature. Never use arbitrary URLs or raw shell
  network as a substitute. Verify worker-stream receipts, not only exit code.
  See [local-model protocol](V6_1_LOCAL_MODEL.md).
- `local_model_controls` permits a typed cancellation bound to the target's
  exact request ID, request SHA and logical operation ID. A successful
  cancellation request is not proof that the model service has stopped.
- `project_model_evaluations` lists independently reviewed project profile
  identities. The offline driver advances one private job at a time and
  returns exact pending request bytes. Decode and verify them, reconcile
  the pinned mailbox before first upload, and retain the exact original
  bytes, including the supplied UTF-8 BOM, without adding a newline. A missing receipt is not a licence
  to replay. Only consume an exact verified receipt; see
  [project evaluation](PROJECT_MODEL_EVALUATION.md).
- `maintenance_proposals` can publish a typed advisory proposal naming
  the installed and eligible target commits. It does not authorise service
  mutation. The independent native controller validates the exact proposal,
  qualification and permission changes, obtains local consent, drains and
  verifies the new owner and real mailbox canary. See
  [reviewed update proposals](V6_1_UPDATE_PROPOSALS.md).

Local model enrolment and project review/revocation are native operator
actions. Ordinary permitted inference does not require repeated clicks when
the current owner policy explicitly preapproves it. Never infer enrollment,
physical acceptance or permission from a repository commit or CI run.

## Modes and durable Git work

- `read_only`: bounded filesystem reads, no persistent write or network.
- `repository`: scoped repository/worktree writes, **no raw-shell network**.
- `auto`: authority selected locally; never an escalation guarantee.
- Trusted installed `workspace.py`: isolated job branches/worktrees, checkpoint, fetch/push/integration and verification under its own policy. Remote-supplied job commands and validations remain sandboxed.
- `system`: do not request unrestricted raw-shell authority when the live catalogue reports `unbounded_system_shell: false`. Native approval does not override that prohibition. Use only installed bounded capabilities.

For substantive work, use the [Mac Git Bridge skill](../skills/mac-git-bridge/SKILL.md) and its trusted coordinator. After edits, run tests, checkpoint/commit, integrate, push to the intended remote and independently verify the target ref. Never force-push or discard uncommitted work to manufacture a clean result.

## Failures and triage

| Symptom | Correct interpretation and action |
| --- | --- |
| Cannot create a raw JSON file in Drive | Client/connector transport blocker; no Mac execution is established. |
| `rejected` | Terminal rejection before shell execution; inspect the reason. |
| `completed` with nonzero exit | Shell command failed; inspect bounded output and relevant state. |
| `timed_out`, `output_limited`, `streams_incomplete` | Result is not complete success; reconcile side effects before reworking scope. |
| `indeterminate` | STARTED persisted, FINISHED unproven; **never replay automatically**. |
| `sandbox-exec` denial | Scope or path conflict; do not work around policy by relabelling or hiding effects. |
| Approval pending | Local operator must explicitly inspect and click; Review later is not approval. |
| Stale `health.json` | Advisory; check exact result and process/journal state before interpreting failure. |
| Failed or ambiguous Git push | Inspect the canonical GitHub remote ref before another push. |

## Acceptance boundary

A read-only mailbox smoke verifies only that route. Public release confidence additionally requires an independently executed fresh installation on a supported Mac, native Allow/Reject/expiry handling, sandbox-denial tests, timeout containment, workspace lifecycle and recovery tests. CI is necessary but cannot substitute for these operator-local gates. See [measured smoke evidence](v6-client-smoke-2026-10-30.md).
