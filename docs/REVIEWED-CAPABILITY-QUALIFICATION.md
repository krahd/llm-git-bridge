# Reviewed capability qualification

An approval is consent to one exact admitted operation. It is not a
generic exemption from the sandbox, a permanent policy change, or a bridge
upgrade. An unknown capability remains unavailable. A new capability must
be registered locally with a typed schema, fixed implementation and exact
resolved resources, and independently qualified before being exposed to
mailbox clients. No caller-supplied shell, environment overrides, helper
paths, arbitrary entitlements, or profile changes.

The native review begins with the agent's explicitly unverified summary,
then the resolved effect, accessible resources and network status, expiry,
and the exact action. Request identifiers and fingerprints remain visible
but are not the primary explanation. “Allow once” admits only the request
whose hash, nonce and approved scope were reviewed; the decision is
rechecked before STARTED. Old timed grants cannot authorize execution.
Persistent exact-action denials can be lifted by the operator.

## Xcode qualification prototype (not executable)

The source-only `shell_bridge/xcode_capability_preview.py` is a deliberately
non-dispatched compiler for two separate exact actions. An independently
enrolled profile pins canonical source/output roots, the complete source
snapshot, the project and shared scheme's explicit target and product,
configuration, signing team, device, app identifier and executable hashes.
The build preview fixes the argv, disables automatic package resolution,
and requires an empty output directory. The install preview requires the
exact hash of a single app bundle with the expected bundle identifier.
Caller fields cannot override any enrolled resources. The preview returns
`execution_authorized: false` even if every check passes.

This prototype does NOT verify Apple developer credentials or real build
settings and does not launch any executable. Before integrating a real
executor, prove the following on an independently reviewed macOS fixture:

- The snapshot is immutable to the agent during approval and execution
  (including scheme, scripts, package plugins and dependencies); reject
  mutable inputs and recheck at the admission boundary.
- Resolve and verify actual build settings (target, team, bundle identifier,
  signing identity and device) from the pinned Xcode installation. Pin the
  Apple tool executable and verify its signature. Do not pass provisioning
  update flags or enable account/network access without separate review.
- Build phases and tool subprocesses must operate under bounded resources.
  Identify precisely which Xcode caches and signing/device services need
  access; prove no arbitrary home, keychain, system or network authority.
  A general unsandboxed xcodebuild invocation is not an accepted recipe.
- Verify the produced app's actual signature/team and bundle ID, then
  independently present the exact artifact hash and device for install.
  Revalidate the protected artifact at admission to prevent substitution.
- Exercise device disconnect, expired/rejected/duplicate decisions,
  interrupted build/install, never-auto-replay, and receipt integrity.
- Qualify native review rendering, accessibility and approval across Spaces
  on the physical Mac; run both full suites and hosted deployment rehearsal
  against exact integrated main before any independently authorised update.

The preview's tests run with synthetic profiles and fixture executable
files only. They establish schema and digest binding, not Mac isolation,
signing, installation, or release readiness.
