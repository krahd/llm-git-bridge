# Application modules: first typed contract and Blender worker

Tracking: [#121](https://github.com/krahd/llm-git-bridge/issues/121).
This source checkpoint does not register an installed capability.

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

## Validation and scope

Run from a repository checkout:

```sh
python3 -m unittest discover -s shell_bridge/tests -p test_application_modules.py -v
```

All 25 focused tests (eight original module/socket, eleven mail and six shared-contract tests) passed in an isolated Linux development environment using a
disposable real TCP listener. The test redirects only the fixed connection
destination to that listener and checks the precise emitted wire request.
It exercises fragmented UTF-8, timeouts, bounded reads, validation, no retry,
minimal projection and object identity. This is not an actual Blender
process or physical Mac test. Complete repository regression, installed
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
