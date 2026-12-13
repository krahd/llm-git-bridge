# Release assurance and adversarial test adequacy

This is a mandatory release contract for the bridge, not a checklist that can
be waived by green component tests. Failure on a user's physical Mac reopens
the affected release and its test model. The operator is not a test runner for
known, reproducible defects.

## Evidence levels

1. Source regression: exact source and unit/integration tests, Linux and Mac.
2. Disposable deployment rehearsal: real installer, versioned filesystem
   layout, native binary's startup gate, installed helpers, all direct
   qualification lanes, failed-lane refusal and diagnostics, repeat staging
   refusal and exact durable qualification receipt. Run on hosted Mac with
   Python 3.11 and 3.13. Substituted Drive/keeper/source transport must be
   explicitly named. This is not a live launchd or GUI interaction test.
3. Physical Mac qualification: exact staged artifact, runtime and OS,
   existing configuration; separate local approval and no mutation until
   qualification succeeds.
4. Production acceptance: exact owner, preserved state and mailbox identities,
   no replay, verified functional requests after the independent local cutover.

Do not call a release deployment-tested or ready for staging before levels
1 and 2 pass on the exact main revision. Do not call it installed or accepted
before levels 3 and 4. A green result for a parent, branch, different runtime,
or synthetic fixture is not evidence for a later release or real Mac.

## Required test-adequacy review

Before merge of any operator, installer, release, or maintenance change, record
in the PR or issue: the actual operator journey, environment differences
(OS, CPU, Python path/version, checkout and home path bytes, permissions,
existing installation and capabilities, inherited environment), the tested
boundaries and exact substitutions, negative cases and recovery semantics,
and residual untested boundaries. Explicitly challenge the tests: what bug
could pass every current test? For each material hypothesis either reproduce
and add a regression, or identify the missing safe environment as a release
hold. Verify that a deliberately failing lane cannot publish success, that
the operator sees actionable failure output, and that an interrupted or
repeated operation cannot replay a mutation. Do not weaken safety checks,
skip failing production-relevant tests, or substitute a mock for the component
under test to achieve green CI.

A field failure must be traced to a missing test assumption and followed by
a representative regression and a new exact-revision rehearsal, not only a
patch. Keep a compact incident-to-test map in the canonical issue.
Audit the final diff separately from its author's proposed acceptance claims.

## Safety and remaining coverage

The hosted rehearsal deliberately does not perform a live LaunchAgent
cutover, use real Drive credentials, or manufacture operator approval.
The operator may explicitly delegate the native Maintenance app's preparation
and activation clicks for one exact release commit to a local desktop automation
session. The session must inspect each current native review, confirm the exact
release and effects, and stop on a HOLD or changed review. The delegation is
limited to that release and operation. Preserve the journal, single-owner, and
no-automatic-replay boundaries. Real macOS GUI interaction, real prior
installations and framework Python ownership, stale/partial handover,
migration interruption at every durable boundary, and rollback/retirement
remain separate acceptance surfaces: extend the disposable test matrix and
failure injection for each changed surface. Never claim those surfaces
tested solely from the rehearsal. Source merge requires adversarial review
and exact-head required jobs; operator notification additionally requires
the exact-main push jobs and bootstrap packaging. Unresolved material defects
or missing relevant deployment evidence block deployment.

## Recovery and diagnostic regressions

The fake-host migration interruption matrix exercises twelve durable boundaries, including before the first service mutation, archive intent, pre-bootstrap seal, and post-bootstrap verification. It must preserve registration bytes and historical journal records, refuse replay of an unresolved migration or rollback, and permit only the sealed pre-bootstrap inverse with separate review. The actual native Foundation process runner is exercised with a failing fixed child, merged stdout/stderr, oversize refusal, and failed launch. These are not a live cutover or a GUI input test. Historical incomplete consolidation runs require explicit local reconciliation, not a new migration attempt.

## Historical recovery layouts

Rehearse the legacy 0755 intermediate consolidation directory with private historical runs. The native permission review may tighten only the exact operator-owned directory inode from 0755 to 0700; never recursively chmod, chown, modify recovery evidence or certify an unresolved run. Reject stale review and redirected or writable paths. The installed CLI rehearsal verifies preservation of all historical children. The recovery-history gate remains separate.

## Operator launch and reopen

Test initial stable user Applications entry, stale-review refusal, exact managed-link update, foreign item preservation and redirected parent refusal. The hosted Mac rehearsal invokes the real native startup verifier through the stable entry and reopens the exact previously staged receipt. This tests path identity, not Spotlight indexing or actual interactive LaunchServices behaviour; physical acceptance must include reopening the app from Applications and transitioning to the new verified release without a duplicate window. Exercise Update Bridge from installed and staged apps; exact-plan document handoff at launch and while already running; duplicate/wrong/symlinked plan refusal; legacy stage-only app opening a new candidate; missing/stale/invalid local health hint, already-installed refusal for automatic preparation; busy/modal refusal; deliberate local retry after cancellation (never automatic retry); cancellation at each review and stale canonical revision. Verify advisory events cannot approve preparation or activation. Native identity tests exercise the actual Swift file/manifest verifier; source assertions and hosted compilation do not establish interactive delivery. Record the actual operator actions and outstanding one-approval goal.

## Persistent menu-bar acceptance

The Bridge 6.1 menu replaces the ordinary command approval queue for new
installations. The local policy defaults to review of each exact release and
can explicitly opt in to automatic updates. Verify default refusal of
approval-required commands, preserved local records, automatic-policy
revocation, failed-attempt refusal, changed configuration refusal, and stale
restart-review refusal. Rehearse the packaged bootstrap and installed
menu executable on both Python versions. Physical acceptance includes one
exact menu review, survival of the fixed controller after its initiating
menu is stopped, exact owner and canary receipts, the verified Applications
entry, and the replacement menu's version display. Exercise automatic
activation under explicitly selected local policy and verify its one-attempt
receipt separately from manual activation.

Migration deliberately stops obsolete menu-bar processes. The exact managed
daemon requests launch of its own manifest-verified menu after positive
mailbox lock ownership. Source-tree runs and non-Mac hosts skip the UI.
LaunchServices acknowledgement is advisory. Physical acceptance includes
menu-bar presence after cutover and after relaunch.

### Approval application activation policy

The approval application must remain an LSUIElement/accessory app at idle, while foregrounding a new exact-command review, while reviewing from its menu, and after allowing, rejecting, deferring or expiring a request. The menu-bar icon stays available; the Dock and Command-Tab switcher must not show the approval application. Preserve foreground presentation, exact payload inspection, click-only decisions and fail-closed expiry. Source regression and hosted compilation are necessary but not physical GUI acceptance: on the qualified operator Mac, exercise a harmless bounded approval and deferral/reopen; check the Dock and switcher during and after review, and verify the exact decision receipt. Do not infer visibility from successful compilation or daemon health.

### Approval application display selection

A field report on 8 December 2026 identified two defects on the operator Mac: the approval app appeared in Command-Tab and clicking its laptop menu-bar icon opened the review on the external screen. The reported live daemon commit was `0069d3262e03f109bb32b1524073478171bc5300`, whose approval source still promotes itself to regular activation. The prior activation-policy correction was not in that release; fresh health is advisory and does not certify the exact running UI executable. New and existing review and About windows must use the display of the menu opening; automatic reviews use the current pointer display. Preserve click-only decisions, focus, exact inspection and accessory activation. Test negative-origin and vertically arranged screens, missing displays and visible-frame geometry using the actual Swift helper; check all four presentation paths in source. On the physical Mac verify both menu bars, repeat inspection on the opposite display, defer and reopen, disconnect/reconnect the external display, and confirm Dock/Command-Tab absence at idle and throughout review. Hosted geometry and compilation cannot prove LaunchServices, menu tracking, Spaces, or physical visibility. Do not deploy before exact-main qualification/rehearsal and independent operator review; no mailbox self-upgrade.
