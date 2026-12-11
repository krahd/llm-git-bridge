# v6.1 local-model capability — candidate implementation

See issue #116 and #90. This is a release candidate, not an installed or
advertised capability yet. It replaces the fixed-model assumption of #100.

## Runtime and operator policy

The operator reviews an exact allowlist of installed model names and digests,
resource ceilings and whether ordinary inference is preapproved. The installed
descriptor is inert until a valid native-reviewed profile exists in private
operator data outside the agent root. The current profile binds mailbox identity
and is independently changeable without rebuilding or reinstalling the bridge.
The native Maintenance app reviews all eligible installed local-looking tags
(up to 64), with initial ceilings of 16,384 context, 2,048 generated tokens,
65,536 prompt bytes and 240 seconds, and an explicit local-only-service
attestation. The bounded policy preapproves routine inference and can be
disabled. A stale review fails; each applied profile is content-addressed
in private history and the current record is atomically published. Disabling
writes a new disabled record; it does not delete history. Future admissions
observe the new identity; already admitted jobs may finish. The native parent
executable and installed release must verify.

Typed requests use trusted_operation name local-model, action status or generate,
and parameters containing a schema-1 object with the matching action. Generate
requires an exact model tag and digest, prompt text, context, max_tokens and
thinking (null for model default, or an allowed explicit boolean). No raw stdin,
arbitrary command, URL, model management, tool, arbitrary options, executable
or filesystem output target. The request identity binds the profile record,
policy and all typed fields into the existing durable logical-operation journal.
Admission and execution reverify the installed manifest, private config and
owner profile/history. The worker is a fixed isolated Python invocation with
a clean environment and a dedicated Seatbelt profile allowing only Ollama
loopback network, no writes and no agent repository code. The outer process
deadline and single-daemon active-worker lock apply. Prompts and responses use
the private mailbox/journal; do not submit secrets.

## Transport and limits of evidence

The adapter uses fixed numeric loopback and a closed set of routes (tags, version, status, show, ps and chat).
No redirects or proxies. It verifies the enrolled digest before and after
inference, rejects remote markers, tool calls, incomplete output and changed
model identity, and returns separate content/thinking and bounded metrics.
There is no automatic retry of interrupted requests.

Inventory checks cannot detect an ABA tag change or prove that the separate
Ollama daemon cannot use an upstream provider. Local-only service configuration
and tag stability must be established independently before enrolment, not
inferred from the owner attestation or passing fixture tests. The worker lock
bounds concurrently active bridge workers, not residual server work after a
timeout; service cancellation/reconciliation remains an explicit release gate.
The adapter streams first-delta latency and durable partial output. Server-side
cancellation certainty, project evaluation profiles and physical acceptance
remain separate v6.1 gates. No claim of actual Qwen4 inference or production deployment
is justified by source or hosted tests alone.

## Test and deployment boundary

Unit tests exercise the real policy, identity, fixed HTTP client wiring,
native profile state transition logic (with substituted local service and parent
identity), and negative request cases. Hosted qualification and rehearsal
must pass for the exact revision before integration; actual operator-Mac
native review, local-only-service proof, real local inference and post-run
verification remain mandatory. No raw-shell loopback exception or service
self-upgrade is introduced.

## Effective cloud policy and real sandbox regression

The candidate requires Ollama's effective `/api/status` report (`cloud.disabled`
true and source env/config/both) at enrolment and before/after inference, plus
local `/api/show` metadata and digest pre/post checks. Upstream Ollama source
implements the effective policy from `OLLAMA_NO_CLOUD` and `disable_ollama_cloud`
in server.json; older versions without the status route fail closed. This is a
service report, not proof that an arbitrary malicious process at the loopback
address cannot lie. Trust in the independently installed service and stable
model store remains explicit. The worker's actual Seatbelt profile is exercised
with disposable loopback listeners: only the selected port is reachable, and
home/agent-root reads and writes are refused. The test substitutes an ephemeral
port to avoid colliding with the user's real Ollama. Production always uses 11434.

## Service identity and durable uncertainty gate

Native enrolment pins the canonical owner-installed Ollama binary and verifies
one loopback-only listener, effective cloud-disabled policy, and stable process
identity. Every admitted operation rechecks the exact binary and listener
identity before and after the worker. A native profile lock serializes the
last policy recheck and durable STARTED admission against revocation. The
private operation flock serializes bridge model work and independent recovery.
Generation creates an immutable exact attempt and a no-replace active pointer
before contacting Ollama. Verified success is journalled before pointer removal.
Uncertain completion retains the pointer across daemon restart and blocks new
generation; status remains available. Native reconciliation requires exact
terminal receipt evidence or proof the prior Ollama process is gone, the same
pinned executable owns a new loopback listener, cloud is disabled and the new
service reports no loaded models. It preserves all history and never replays
inference. It does not stop or restart the user's independent model service.
The service and model store remain owner trust boundaries, not an OS isolation
claim. No arbitrary process, host, port, executable or control action is supplied
by a mailbox request. Real listener/worker qualification and physical acceptance
remain required.

## Streaming and partial evidence

The adapter uses Ollama's fixed streaming NDJSON chat route, validates each
bounded event and requires one terminal response with a valid termination
reason and output count. Content and reasoning are separate data streams. The
worker emits identity-bound begin/delta/terminal records; the terminal binds
the full text by byte length and SHA-256. The supervising daemon persists each
accepted stdout chunk to a private no-replace stream journal before acknowledging
it. A complete result requires both exact worker output and matching durable
stream evidence. A timeout, interrupted process or torn response retains only
an explicitly unverified partial prefix and the uncertain-generation hold.
Recovery reads the exact request-bound stream without replaying inference.

## Cancellation and preflight refusal

A separate data-only local_model_control object names the exact target request ID,
request SHA-256 and logical operation ID. The currently installed verified
release must advertise local_model_controls. A cancellation intent is persisted
before a process-local event is signalled; only the supervisor of that exact
child observes the event and may terminate its own process group. A cancellation
receipt says requested, not stopped. It cannot select a PID, command, server
operation or new model, and remains valid for a running admitted attempt after
profile revocation. Ordinary mailbox scheduling applies: a saturated daemon or
maintenance hold may delay cancellation until too late. No automatic retry or
claim that Ollama's server-side inference stopped; uncertain completion retains
the existing model admission gate. A verified worker refusal before the begin
event is separately journalled as rejected (no inference submitted); only exact
complete stream evidence, bound request/policy and unchanged service identity
permit the gate to be released without a server restart.

## Versioned multi-role generation

Schema 1 remains unchanged, including its policy digest. Native enrolment now
explicitly reviews a schema-2 model policy allowing text-only chat messages and
an optional JSON response format; existing schema-1 profiles do not acquire that
authority. Schema-2 generate replaces prompt with messages and response_format
(null or "json"), plus temperature_milli (null for model default or integer
0–2000 for a temperature of 0–2). At most 64 exact role/content objects, only system/user/assistant,
last role user, aggregate UTF-8 content bounded by the same prompt budget. No
images, tools, URLs, arbitrary options or JSON schema execution. Message ordering
and role boundaries are preserved verbatim in the fixed Ollama request; receipts
bind the exact request, model and requested format. JSON-mode output remains
untrusted text, not a guarantee of parseability. This is a prerequisite for
project-scoped evaluation, not authorization to execute arbitrary repository code
with model network access.
