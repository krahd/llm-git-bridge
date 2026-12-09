# v6.1 local-model capability — typed contract foundation

This is a **non-installed component**, not an advertised or authorised mailbox
capability yet. See issue #116 and #90. It replaces the fixed-model assumption of
#100; it does not register a trusted operation or alter existing sandbox policy.

The owner-reviewed policy pins explicit model names and digests, resource ceilings
and whether ordinary inference is preapproved. The caller cannot select an
endpoint, path, tool, arbitrary options, executable, or filesystem output target.
A request identity includes the canonical policy and all typed fields. An actual
bridge integration must bind that identity to the existing operation journal,
verify owner policy and installed code before admission and again at execution,
enforce a single model job and an outer child deadline, and never automatically
retry an interrupted inference. Prompts and responses may enter the existing
private mailbox/journal; do not submit secrets. No raw-shell network exception.

The transport uses only fixed numeric loopback and three fixed HTTP routes
(tags/version/chat). No redirects or proxies. It validates the exact enrolled
digest before and after inference and rejects remote markers, tool calls,
incomplete results and changed model identity. The checks cannot detect an
ABA tag change during inference or prove the Ollama daemon itself cannot use an
upstream provider. Physical enrolment must establish a local-only service policy
and control model changes during jobs; the next integration must not advertise
local execution before those conditions are established. No model pull or
delete, no arbitrary code execution, no model output interpreted as instructions.

This first slice deliberately uses non-streaming inference. It does not establish
first-token latency, durable partial output, cancellation, project evaluation,
native enrolment, installed manifest binding or maintenance update proposals.
Those remain release gates. Hosted tests use fake transport and actual fixed
HTTP client calls against mocks, not real inference. Do not report live Qwen
acceptance or feature installation from the tests.

## Dispatcher candidate

The subsequent integration binds a typed trusted_operation named local-model with
status/generate action and parameters containing the schema-1 request to the
existing bridge journal. Request identity includes the enrolled policy digest and
all typed fields. It accepts no raw stdin or arbitrary command. The worker is
manifest-pinned in a versioned release and the private config bytes must match
the manifest; only a separately reviewed local-model policy and owner-reviewed
local-only service policy permit use. A fixed Seatbelt profile restricts worker
network to Ollama loopback and prohibits writes; the worker has a clean environment
and no access to agent repository code. The existing outer process timeout and
single-daemon model lock apply. No automatic registration is added here, so a
normal installation still does not advertise the capability. The native owner
profile enrolment and actual local-service qualification are still required.
