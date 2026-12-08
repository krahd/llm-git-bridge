# Independent service quiescence: admission hold foundation

This candidate adds a persistent, mailbox-bound local admission hold. It is not a
mailbox action, an approval grant, a launchd controller or authority to delete
worktrees. Do not create hold files manually. Until a separate native operator
controller is implemented and accepted, no routine service suspension is
authorised by this change.

The keeper checks the private durable-lock directory before listing and again
before admitting each request. Existing workers continue normally, including
their final receipt publication. The daemon publishes an immediate health
transition: open, draining, drained, or invalid_hold. A drained acknowledgement
requires all admitted worker threads to have returned. It carries the exact
hold nonce and byte digest, in addition to the existing PID and manifest-bound
health identity. It does not assert absence of unresolved journal entries,
pending approvals, other processes or lock holders. Invalid evidence blocks
admission without claiming a drained state. The once entry point also refuses
admission under a hold.

The subsequent independent native controller must acquire the existing
operator mutation lock; verify exact installed qualified release, canonical
registration, live single-owner health and configuration; persist a unique
reviewed hold without replacement and a durable operation intent; await a
fresh PID/manifest/nonce/digest-bound drained acknowledgement; recheck journal,
approvals, queue and lock ownership; then explicitly review any actual service
stop or retirement. It must hold the admission marker across restart and
prove exact owner restoration before reviewed removal of the marker. A stale,
invalid or partially executed operation requires reconciliation, never replay.
Do not substitute a successful health check for the existing native preservation
or approval gates. Test cancellation, delayed workers, post-review drift,
interrupted stop/restart, unexpected owner, and recovery before real deletion.

The hold uses a private owner-only regular file in the already established
durable mailbox lock directory, keyed to the pinned Drive root. No content or
nonce grants consent; the native controller must ensure unique never-reused
nonce, exact immutable byte identity and private disjoint paths. A marker is
not an authentication boundary against the logged-in user. The raw sandbox
must not be broadened to allow agent writes to it. No auto-expiry or timeout
removes a hold.
