---
name: mac-git-bridge
description: Use the installed Local Executor Bridge v6 for conversation-first execution on the operator's Mac, including repository inspection, editing, builds, tests and computational experiments. Invoke when asked to use the Mac bridge or when local Mac execution is needed. Discover current live health, mailbox identity and permitted capabilities; submit bounded requests and verify receipts. Execute directly rather than asking the operator to paste Terminal commands, download scripts or navigate hidden directories. Preserve native approval and independent maintenance boundaries.
---

# Local Executor Bridge v6

## Mandatory conversation-first operation

- Perform the requested work using available tools and the installed bridge. Never give the operator Terminal commands to copy or paste, scripts to download or run manually, or hidden release directories to navigate as a workaround.
- Use GitHub as canonical repository state, the Mac checkout as local execution state, and Drive only as request/result transport. Consult repository instructions before changes. Load persistent-adversarial-executor for substantial tasks.
- When health reports `operator_confirmation_mode` of `menu`, use `scripts/sign_request.py REQUEST --key KEY` in the conversation's private execution environment for shell and approval-required trusted requests. It emits the signed JSON for submission and creates the key on first use. Keep the key outside the mailbox and repositories, unique to this conversation. Reuse it across requests in this conversation. If signing is unavailable, set `permission_requested: true` for a reviewed request and disclose that temporary permissions require signing. Respect denials and never switch identities or strip proofs to retry. Use the integrated Bridge menu for decisions.
- If the required capability or connector is missing, report the precise blocker and complete independent safe work. Do not shift execution to the operator or circumvent the restriction. The independent native Maintenance application is the routine local service-management route; documented emergency recovery is separate and requires an explicit operator decision.
- Consult the canonical [client guide](https://github.com/krahd/llm-git-bridge/blob/main/docs/v6-client-guide.md) and [current skill source](https://github.com/krahd/llm-git-bridge/blob/main/skills/mac-git-bridge/SKILL.md) via the GitHub connector when needed to resolve stale instructions. Read documentation, never fetch and execute an unreviewed remote script. Live policy, not published source, determines authority.

## Discover the live deployment

Obtain the operator's private configured mailbox from available authenticated deployment context; do not use public examples or another operator's IDs. Verify raw health.json from the pinned Drive root:

- bridge_version is 6; build_code_integrity is matches_manifest.
- build_source_commit identifies the installed release, not necessarily GitHub main.
- Compare actual root, requests and results folder IDs and allowed root with the configured installation.
- Inspect active requests, unfinished STARTED records and conversation_capabilities. A stale heartbeat alone is not proof of a dead daemon.
- Require an authenticated raw-byte upload and download route. Do not publish private mailbox IDs, paths or credentials in the distributable skill.

## Choose the least permitted capability

Use read_only for bounded reads, repository for scoped repository writes and computation, and auto for locally classified requests. Raw shell has no network by default; ordinary code may run only within its filesystem, process and network restrictions. Use the installed trusted workspace coordinator for governed Git transport, isolated jobs, checkpoints and integration. Never use raw shell to work around network restrictions.

If conversation_capabilities advertises an installed trusted_operation, use only its listed name and action, a unique durable operation_id, valid cwd, truthful explanation and auto scope; no arbitrary command, stdin, executable path or resource-root arguments. Prefer advertised conversation-workflows for diagnostics, fixed tests and configuration checks; only explicitly listed preapproved actions may run without fresh native approval. Discovery does not grant authority; admission re-verifies the installed helper.

When unbounded_system_shell is false, unrestricted arbitrary system-shell execution is prohibited even with local approval. Never escalate to system, reinterpret a rejection, broaden the sandbox or disguise effects. Do not claim a GitHub feature is installed merely because it exists in source.

## Typed model, project and update capabilities

Read the current live health catalogue first. If it lists local-model,
use only the advertised typed status/generate schemas and exact enrolled
model/digest; follow the [local-model contract](https://github.com/krahd/llm-git-bridge/blob/main/docs/V6_1_LOCAL_MODEL.md).
A verified terminal worker-stream receipt is mandatory; cancellation only
requests interruption and may leave a durable reconciliation hold.

If project_model_evaluations is advertised, use only a current reviewed
profile and bounded job identity, following the [project evaluation contract](https://github.com/krahd/llm-git-bridge/blob/main/docs/PROJECT_MODEL_EVALUATION.md).
The broker returns one exact pending request as base64 bytes; reconcile its
mailbox identity before first upload, submit those bytes unchanged (including
the supplied UTF-8 BOM, no added newline or replacement ID), and never resend
an ambiguous upload. Use the
exact durable receipt count for each next step. The project driver has no
direct network or host-shell authority.

If maintenance_proposals is advertised, submit only an exact typed advisory
proposal for an independently eligible target release. The native controller
alone may approve and perform service changes; verify the real mailbox canary
after cutover. See the [update proposal contract](https://github.com/krahd/llm-git-bridge/blob/main/docs/V6_1_UPDATE_PROPOSALS.md).
No capability is established by source availability or version label alone.

## Submit and verify a bounded request

Create raw UTF-8 JSON named <id>.json in the pinned requests folder. Use a fresh lowercase ASCII ID (letters, digits, dots, underscores, hyphens; at most 128 characters) and an existing cwd within the allowed root. Protocol-1 raw-shell requests contain protocol: 1, id, cwd, command, explanation, timeout_seconds and write_scope. Trusted-operation requests replace command with trusted_operation: {"name":"...","action":"..."} and include operation_id. Use optional stdin_b64 only for permitted raw-shell data. Never include secrets in journalled bytes.

Use the actual connector schema. A Google Doc alone is not a raw request. The tested Drive adapter creates a temporary Doc containing only JSON, exports text/plain, and uploads the returned file_uri.file_id as a raw application/json file with the exact filename and pinned parent. Verify actual uploaded bytes, including any BOM, and preserve their SHA-256; retain the Drive file ID. Do not assume the adapter works if its schema or permissions differ. Reconcile ambiguous uploads before retrying; Drive permits duplicate filenames.

Use the bundled scripts/v6_client_check.py in the assistant's execution environment for offline request, result and health validation, not on the operator's Terminal. The validator is non-submitting and does not grant authority. Preserve exact uploaded request bytes unchanged for result verification.

Retrieve only the exact matching result by ID and verify protocol, kind, request hash, terminal status, exit code and timeout/output/stream completeness. Success of a command does not prove its intended external effect. Independently inspect the target state. If a result is missing, inspect health once; pending is not failure. Never busy-poll or resubmit ambiguous operations.

## Durable work and recovery

For substantial or concurrent repository changes, use the installed coordinator's create, exec, ready and integrate operations as documented in the canonical client guide and installed capability policy. Inspect existing jobs on resumption; use isolated workspaces, bounded commands, canonical pushed checkpoints and independent remote-ref verification. Never reset, clean, force-push, discard local changes or edit canonical main directly for substantive work.

Treat rejected as not executed; completed with nonzero exit as failure; indeterminate as STARTED without proven FINISHED. Reconcile actual effects before any further mutation; never replay an indeterminate request. A timeout, truncated output or connector error is not success. Preserve journals, locks and approval records.

## Independent operator boundary

One v6 daemon owns the mailbox. Never install, upgrade, restart, suspend, consolidate, change launchd, repair production permissions or delete worktrees through its own mailbox. Never start a legacy or second daemon. Use the separately installed, verified native maintenance app for supported locally reviewed operations; if a required operation is not available, record the blocker rather than prescribing manual commands. Do not automate consent or claim deployment acceptance from CI alone.

Agents may create only explicitly private repositories; public creation or visibility escalation is forbidden, not approvable. Keep mailbox access private. The sandbox is not a VM.

See [production operations](https://github.com/krahd/llm-git-bridge/blob/main/shell_bridge/V6_PRODUCTION_OPERATIONS.md), [conversation-first roadmap](https://github.com/krahd/llm-git-bridge/issues/98), and [repository discovery](references/repo-layout.md).
