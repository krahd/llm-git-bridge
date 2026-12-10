# Project-scoped model evaluation — offline replay contract

A project evaluation is not a raw-shell network exception. A native-reviewed
profile pins a project source commit, actual bundle, driver and runtime hashes,
one exact model/digest and inference settings, one fixed data-only plan and
cumulative call, prompt, reserved-output, receipt, report and step bounds.

The supervisor runs an isolated, network-denied project driver over already
verified model receipts. Its input is one bounded JSON envelope; its output is
exactly one bounded JSON event: propose the next role/content request and
response format, or return a completed/failed report. It cannot provide an
endpoint, command, runtime, model, filesystem path or tool call. The supervisor
constructs the exact schema-2 model request from the profile, not the driver.
Every new inference requires a fresh durable intent and exact fixed-worker
receipt. A subsequent offline replay reconstructs application state from
recorded results and never recontacts the model for a prior call. Only data,
not internal reasoning or host paths, reaches the project driver.

This permits bounded stepwise evaluation across the mailbox's per-request
deadline without a long-lived project process or an arbitrary localhost HTTP
exception. The driver must verify the exact ordered replayed requests and
refuse divergence. The broker must additionally bind its immutable profile
and receipt ledger to job identity, verify actual bundle and runtime bytes,
run with bounded stdin/stdout/time and a fixed Seatbelt profile, and preserve
indeterminate inference holds without replay. The native enrolment seals exact file bytes outside the agent root. The
broker advances a private journal using the fixed offline Node driver, then
issues one exact project-bound model request. Discovery requires a current
reviewed profile; runtime/bundle integrity is rechecked at execution. Source
and hosted tests do not prove physical acceptance. Project-specific code and reports remain in their owning
private repositories or private local evaluation state.


## Native enrolment and exact step protocol

An owner independently reviews a JSON bundle specification from the permitted
checkout with Maintenance → Project model policy. The specification is data:
`schema:1`, a relative `driver` ending in .mjs, an explicit `files` list,
and `policy` containing the ProjectPolicy fields except the three calculated
bundle/driver/runtime hashes. The source commit must match checkout HEAD;
generated or dirty file content is identified by the actual sealed byte
inventory, not represented as necessarily tracked source. A fixed independently
installed Node runtime is hashed. Node 22+ permission mode and macOS Seatbelt
deny network, external data reads, writes and subprocess creation; the only
runtime libraries permitted are ordinary OS and installed runtime libraries.
The native review shows the complete inventory, settings, budgets, and current
model enrolment identity. Revocation changes only the current pointer, not
history, and refuses concurrent profile mutation.

Discover `conversation_capabilities.project_model_evaluations` in verified
health. Requests use protocol 1, exact id/operation_id, auto scope, no command
or stdin, and `project_model_evaluation:{schema:1,action:"step"|"status",
project_id,profile_sha256,job_id,expected_receipts}`. The profile SHA is the
advertised **record** hash, not the internal ProjectPolicy hash. The first
step creates the job and one durable pending request; it returns
`awaiting_exact_receipt`, the exact request ID, SHA and base64 bytes. Verify
the returned bytes with the client verifier and reconcile the pinned mailbox
before any upload. Do not add a BOM, newline, substitute another ID, change
the prompt or remove the project binding. Never resend an ambiguous upload.

The generated request is an ordinary typed local-model generation with an
extra exact `project_model_binding`. Before STARTED, the dispatcher acquires
the same profile and job locks, rechecks current enrolment and requires
byte-for-byte equality with its immutable pending request. Independent
general model access remains a separate owner grant. A later step consumes
only the original request, verified worker stream, terminal markers and
completion or independent reconciliation evidence. The broker never
submits model requests itself and never repeats a model call.

`status` inspects the ledger without running the driver. When an exact
receipt is ready, use a new step with the current durable receipt count.
`awaiting_admitted_receipt` means no submission is appropriate;
`blocked_indeterminate` and `blocked_terminal_failure` preserve the exact
job and stop advancement. The ordinary exact local-model cancellation can
target an admitted generated request, but a cancellation acknowledgement is
not proof of server termination. A complete/failed project report is
content-addressed and retains its underlying model receipts; it is not a
literary-quality verdict. There is no automatic replay or regeneration.

Hosted tests use synthetic model receipts and a real local sandbox probe,
not a real Ollama service or private project dataset. Actual Node version,
library layout, native review, pinned model, Qwen4 inference and the complete
private evaluation remain physical acceptance gates.

### macOS loader compatibility gate

Hosted run 48419220627 found a SIGABRT with empty stderr in the real offline
Node sandbox probe; the precise cause is not yet demonstrated. The candidate
restricts the OS read allowlist to actual library and OS Cryptex roots,
including the alternate /private/preboot/Cryptexes/OS cache location. It does
not grant the complete Preboot or System/Volumes/Data trees. The qualification
probe now distinguishes early loader startup, Node permission startup and
actual JavaScript execution, and retains all negative access tests. No
project driver may run outside the production restrictions as a workaround.

Hosted diagnostic run 48451965033 isolated the early abort to the general
file-read-data denial: the kernel reported denial on the literal path "/" in
the inert launcher, and removing only the general read-data denial allowed
Node --version. Removing the write, fork or exec denial did not help. The
next candidate grants read-data on the literal root directory itself, not
its subtree. All external-data, network, write and process-spawn negative
probes remain mandatory; this candidate requires exact qualification.
