# v6.1 advisory update proposals

A conversation may publish a versioned, data-only update proposal for an exact
installed source commit and a different exact target commit. The proposal
cannot contain a shell command, path, executable, URL, raw stdin, capability
changes or service-management actions. The existing logical operation and
STARTED/FINISHED journal protects the publication. Immutable proposal bytes and
the latest convenience pointer live in private bridge state.

Health advertises advisory proposals only from a verified versioned release.
Production maintenance remains operator_only. The native approval menu displays
a non-authorizing hint; a deliberate local click opens the fixed sibling
Maintenance app. Its independent controller verifies the exact completed
receipt, proposal digest, installed manifest, mailbox, expiry, exact canonical
main and required hosted CI before showing the normal inert-stage review. The
target cannot silently move after review. No proposal invokes launchctl,
changes configuration, installs anything, stages a release, or approves itself.

This is a bounded implementation of the proposal-to-native-review path, not
a replacement for the independent qualification and cutover procedure. The
currently installed app must first be upgraded using the existing independent
operator path. A proposal does not constitute an authorisation to bypass
staging, preparation, fresh census or activation review. The final v6.1 gate
still requires the independently controlled draining, one meaningful activation
approval, verified recovery and physical acceptance. The reviewed stage/reopen now hands the exact private plan to the candidate app as an open-document event rather than requiring a manual preparation-button click. A new candidate launched normally by an older stage-only app can also open the preparation review using the different-installed-release hint; the independent controller must confirm the actual state. The proposal-to-current-app launch argument, actual candidate document delivery and legacy startup hint remain physical UX acceptance items. The handoff opens a review only; it never grants consent. Preauthorised staging/qualification and one final activation approval still require independently reviewed release-trust policy, not merely green CI. No second mailbox consumer is introduced.

## End-to-end activation canary

For a reviewed drained activation, after the exact target acknowledges open
admission, the native controller submits one fixed preapproved bridge-health
request into the pinned requests folder, with its immutable ID and request
bytes bound to the upgrade nonce. It verifies the exact local STARTED and
FINISHED journal, zero exit, release-bound helper, returned target and sole
owner observation, and byte-identical result in the pinned results folder
with no pending or duplicate name. It records a private verification receipt
before marking the migration complete. A lost upload or missing result is not
retried; recovery can only observe the same exact request. Failure retains the
upgrade intent, leaves the new owner running rather than blindly rolling it
back, and requires independent reconciliation. Legacy first cutover still
requires an independently verified physical mailbox canary. Hosted tests use
substituted mailbox transport; physical acceptance remains mandatory.
