# v6.1 advisory update proposals

A conversation may publish a versioned, data-only update proposal for an exact
installed source commit and a different exact target commit. The proposal
cannot contain a shell command, path, executable, URL, raw stdin, capability
changes or service-management actions. The existing logical operation and
STARTED/FINISHED journal protects the publication. Immutable proposal bytes and
the latest convenience pointer live in private bridge state.

Health advertises advisory proposals from verified versioned releases.
The bridge menu displays the proposed commit. Selecting it locally makes the
integrated controller verify the terminal receipt, proposal digest, installed
manifest, mailbox, expiry, exact canonical main and required hosted CI. The
bridge stages and qualifies the exact candidate before presenting a restart
review. A changed commit or review requires a fresh check.

The proposal carries no staging or restart authority. Automatic updates are
a distinct, locally enabled policy that checks canonical main independently
of proposals. Both modes require the same qualification, single-owner drain,
verified restart, and mailbox canary. See the
[production runbook](../shell_bridge/V6_PRODUCTION_OPERATIONS.md) for the
first transition and recovery.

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
