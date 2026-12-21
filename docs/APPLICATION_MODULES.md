# Application modules: first typed contract and Blender worker

Tracking: [#121](https://github.com/krahd/llm-git-bridge/issues/121).
This source checkpoint does not register an installed capability.

Prove the first three workflows in order. Modelito must run a pinned local
Qwen4 model and the Ursula/Kleguin A/C evaluation. Browser testing must exercise
A Room Ahead and retain screenshots, traces and diagnostics. Blender must load
an enrolled scene, apply one typed edit, render and verify the saved result.

Desktop computer use, ComfyUI, video and Resolve, and audio/MIDI/Ableton follow
those workflows. Remote compute and local documents/data are lower priority.
Mail and communications require a supported authorized account interface.
Sending requires a separate approval.

## Boundary

The existing mailbox, single daemon, approval channel, journals and
independent Maintenance controller remain authoritative. The application
module registry is a static collection of reviewed declarations; it cannot
grant privileges. Each action has a symbolic name, schema-specific validator,
effect classification, maximum duration and maximum result size. Preparing a
request canonicalises validated parameters into immutable bytes. It does not
execute code or establish operator consent.

Both modules now also accept the existing typed trusted-operation envelope at their internal worker entry points. For example, `inspect_trusted` accepts `{"name":"blender","action":"inspect-object","parameters":{"schema":1,"action":"inspect-object","name":"Cube"}}`. This is an envelope adapter, not a new mailbox operation or admission decision. Multiple schema versions may coexist. The older worker-internal request shape remains supported:

```json
{"module":"blender","schema":1,"action":"inspect-object","parameters":{"name":"Cube"}}
```

This is not yet a protocol-1 mailbox request. Do not submit it to the installed
daemon or invoke the worker via raw shell to avoid network restrictions.

The next integration step must bind the module declaration, normalised
request, independently enrolled profile, worker identity and runtime identity
to the existing durable admission/approval machinery. Reuse the existing
local-model path as an implementation precedent, rather than making new
approval and journalling systems for each application. Discovery must advertise
only verified, installed and currently enrolled actions. Modules remain
inert without an independently reviewed policy. Keep the existing protocol
and deployment lifecycle compatible.

## Native admission and initial executable canary (candidate)

The first bridge integration is **additive, release-bound and fail-closed**.
A new protocol-1 `application_module` field contains one typed action,
a fixed profile identifier and its current private profile SHA-256. It cannot
be combined with `command`, `trusted_operation`, project-model evaluation,
maintenance proposals, local-model control, raw stdin, a non-`auto` write
scope, or an absent durable `operation_id`. Requests use the **existing**
STARTED/FINISHED journal, result publication, deduplication and exact
operation hash. Validation, private profile admission, worker hash and
resource identity are rechecked at execution; the module registry alone
never grants execution.

The immutable release carries and SHA-pins the reviewed typed validators
and worker sources. The **independent native Maintenance app** includes
`Application modules`, which can review and enable/revoke the
`synthetic-mail` fixture profile by one exact fingerprinted local approval.
Records live in an owner-private profile directory, outside the agent root;
changes are atomic and prior bytes retained in private history. Revocation
changes the enabled profile to a disabled one rather than deleting journal
or historical evidence. All recurring grants are restricted to the exact
displayed actions and modelled with the existing `module_permissions` and
`module_catalog` contracts.

The first executable action is intentionally **synthetic-only**. It contains
three fictional fixture messages, cannot access Outlook, macOS mail, accounts
or networking and produces bounded read results. For example, after a
separately reviewed enablement, a conversation may send this full request:

```json
{
  "protocol": 1,
  "id": "module-check-unique-id",
  "operation_id": "module-check-unique-id",
  "cwd": "/operator/enrolled/root",
  "explanation": "Read only the reviewed fictional mail fixture",
  "write_scope": "auto",
  "timeout_seconds": 1,
  "application_module": {
    "schema": 1,
    "action": "dispatch",
    "profile_id": "synthetic-mail",
    "profile_sha256": "<exact private installed profile digest>",
    "module": "mail-fixture",
    "module_schema": 1,
    "module_action": "health",
    "parameters": {}
  }
}
```

The example is illustrative, not a submitted request. The profile digest
must come from **live health discovery** after real native enrolment. The
user does not enter arbitrary helper paths, selected network hosts or shell
commands. No use of the raw repository shell to gain local-network
privilege is permitted.

**Not yet activated by merging source:** the current deployed release must
be replaced only through the independent native approved update, and its
installed profile must be reviewed locally. Until then, the capability is
absent from the live catalogue and cannot be invoked. The private browser
and Blender schema declarations deliberately refuse *execution* even when
a syntactically valid profile is present: there is no independent native
process/listener/sandbox/artifact proof yet. Do not claim this first
synthetic dispatch establishes live Blender, browser or real-mail execution.

## Permission scopes

The module grant matcher uses identities resolved by the local supervisor.
Every grant covers one enrolled resource and client, and binds the module
schema, installed worker and reviewed profile. A changed identity requires a
new review.

| Choice | Authority |
| --- | --- |
| Allow once | The exact resolved operation digest and action. Durable admission owns consumption. |
| Allow for this session | The displayed action set for the currently verified client session. |
| Allow all reviewed actions | The explicitly displayed, recurring actions for this enrolled project until revocation or an identity change. |

The profile must explicitly permit any action covered by a reusable grant.
The mailbox message cannot establish a client or session identity. The
approval UI, durable grant store, revocation and admission integration are
required before any of these choices can authorize a live request.

## Browser visual checks

The browser declaration accepts one local relative path, exact accessible
role interactions, a small set of keyboard actions and bounded screenshots.
The project profile supplies the loopback origin. The Playwright worker
creates a fresh context and refuses requests and HTTP redirects outside the
enrolled origin. Its outputs are PNG bytes and bounded JavaScript diagnostics.
The browser executable, process containment and artifact storage still need
supervisor integration before the bridge can expose this module.

## Private browser visual evidence receipts (source candidate)

The Playwright runner has a bounded local artifact-publishing entry point,
runVisualCheckToArtifacts(browser, origin, plan, directory). It runs the
existing reviewed plan and records one to six PNG captures, local
diagnostics.json, and a terminal receipt.json. Every output is written
exclusively with owner-only permissions and verified against SHA-256; the
manifest is written and synced last. The public return value contains only
filenames, counts, dimensions, sizes and digests, **not** console strings or
private absolute paths. A stale/nonempty, symlinked or nonprivate output
directory is rejected. Failed or interrupted writes preserve any private
partial files for independent native reconciliation. Reusing a nonempty
directory is refused; no automatic cleanup or replay is authorised.

This is **not a production browser supervisor or an enrolment grant**. The
independent native controller must first resolve and pin the actual Node and
Chromium binaries, local server/project identity, owner-private output root
and operating-system process/network containment. It must also verify the
reported output digests and own cancellation, process cleanup and recovery.
The screenshot header check bounds dimensions; it is not a PNG decoder or
proof against a dishonest producer. A filesystem receiver must not treat a
partially written artifact without the final receipt as completed evidence.
Do not accept artifact paths or browser options from mailbox parameters.

The browser supervisor also has a separately implemented Python
verify_visual_evidence(directory, artifact_root=...) receipt reader. It checks
the complete private directory inventory, exact signed-off file names,
single-link owner-private regular files, no-follow file-descriptor identity,
capture dimensions, receipt counts and SHA-256 of every artifact. The Node
producer and independent Python reader agree in disposable cross-language
tests, and neither exposes local diagnostics in its returned metadata.
Filesystem receipts are content-integrity evidence, not proof of an
enrolled browser executable or of process identity.

The offline Node and Python tests run through
shell_bridge/tests/test_browser_visual_artifacts.py,
shell_bridge/tests/browser_visual_artifacts.test.mjs and
shell_bridge/tests/test_browser_visual_evidence_verify.py. They prove the
local evidence contract, not that A Room Ahead has been tested through an
installed ChatGPT-to-Mac browser module.

## Blender inspection

`shell_bridge/blender_inspection.py` implements a bounded JSON socket client
for the upstream Blender MCP add-on protocol. It connects only to numeric
IPv4 loopback port 9876 and maps two typed actions to fixed wire operations:

| Action | Wire operation | Result |
| --- | --- | --- |
| inspect-scene | get_scene_info | Scene name, object/material counts, bounded object metadata, truncation flag |
| inspect-object | get_object_info | Named object's type, transform, visibility, materials and optional mesh counts |

No arbitrary Python, file paths, screenshot/export writes, remote endpoints,
asset downloads or unrestricted MCP passthrough. The worker strips unknown
result fields and rejects invalid shapes, mismatched object names, duplicate
JSON keys, non-finite vectors, explicit service errors, excessive responses and
missing complete JSON. It uses one connection and no retry, with a monotonic
deadline, a 256 KiB incoming wire cap and 64 KiB projected result cap. Upstream
uses unframed JSON on a persistent connection, so reception of a syntactically
complete document is not a separate terminal receipt or proof against a late
trailer. Only read operations are supported. Blender's object lookup may
address datablocks outside the active scene; operator review must scope the
open project accordingly.

The upstream inspected add-on blob is
`9526af29ac1122fd372b52aa13b0baa17bf8e54d` from
[upstream addon.py](https://github.com/ahujasid/mcp-for-blender/blob/main/addon.py).
The operator's actual installed add-on has not been inspected. Loopback is
not authentication. Native enrolment must verify the exact installed add-on,
Blender executable, listener/process identity, protocol compatibility and
approved data scope. A restricted worker must have only the approved endpoint
available; do not modify the raw-shell network policy.

## Scope-bound schema 2 (candidate)

For native enrolment, prefer `inspect_scoped` with an independently reviewed
`SceneScope(project_id, scene)`, passed by the local supervisor, never by the
mailbox caller. Upstream `get_world_state_snapshot` reports a salted 16-hex
project ID derived from the open .blend path, the active scene, explicit
object inventory/truncation and a native-source marker. In one response,
schema 2 verifies the scope and projects scene metadata or the exact named
object from that same scene inventory. It never uses the global
`bpy.data.objects` lookup, global material counts or project paths/hashes in
external results. Unknown/unsaved/mismatched scope refuses disclosure; a
missing object in a truncated snapshot is explicitly not a complete search.
The schema-1 routes remain controlled-fixture compatibility only, not a safe
native enrolment fallback.

This is an upstream-reported project identity, not cryptographic server
authentication or a file digest. Actual installed add-on/version/listener
identity and native scope review are still mandatory. The wire cap may
refuse large snapshots. The underlying protocol still lacks independent
terminal framing, so this is not a mutation or rendering contract.

## Blender edit and render

The schema-3 worker changes one named object’s translation in the enrolled
scene. It writes a new Blender file and a bounded PNG render into a new
private artifact directory. It reopens the saved project, checks the
translation and returns artifact sizes and SHA-256 digests. It uses fixed
Blender operations rather than the add-on’s generic code endpoint. macOS
qualification used an actual Blender 5.3.1 session with a disposable scene.
The bridge supervisor still needs to bind the exact Blender executable,
project bytes and artifact directory and establish process containment.

## Validation and scope

Run from a repository checkout:

```sh
python3 -m unittest discover -s shell_bridge/tests -p test_application_modules.py -v
```

All 30 focused tests (eight original module/socket, eleven mail, six shared-contract and five scoped Blender tests) passed in an isolated Linux development environment using a
disposable real TCP listener. The test redirects only the fixed connection
destination to that listener and checks the precise emitted wire request.
It exercises fragmented UTF-8, timeouts, bounded reads, validation, no retry,
minimal projection and object identity. This is not an actual Blender
process or physical Mac test. Scoped projection tests substitute the response, not a real Blender session. Complete repository regression, installed
worker isolation, service substitution/revocation tests and native acceptance
remain necessary before enabling the capability.

## Other modules

- Local-model: retain the independently progressing v6.1 release qualification.
  Use Modelito as the single maintained inference/runtime implementation after
  upstreaming missing reusable mechanisms and proving parity; preserve both
  BatLLM interfaces. Keep bridge-only policy/approval, containment and durable
  execution evidence in the bridge.
- Mail: the synthetic-only prototype in #119 is preserved and now uses the same
  typed validators, JSON decoder and bounds as Blender. Its old standalone CLI
  is only a local compatibility harness; the module name is `mail-fixture`, not `mail`.
  Supported authorised local access and permitted disclosure are separate
  prerequisites for Outlook; no institutional restriction is bypassed.
- Scene mutation/rendering: require a typed operation and a separately reviewed
  effect policy, including target identity and reconciliation. Do not expose
  execute_code as a bounded scene operation.

No multi-host routing, second daemon, dynamic plugin loader, new transport or
production permission changes are part of this checkpoint.
