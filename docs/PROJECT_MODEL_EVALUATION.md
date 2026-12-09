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
indeterminate inference holds without replay. The pure protocol module and
fixture tests do not themselves confer that authority, launch a process, or
prove an inference was executed. No capability is advertised until the native
enrolment, supervising broker and exact integration tests are implemented
and qualified. Project-specific code and reports remain in their owning
private repositories or private local evaluation state.
