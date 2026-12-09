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
approval, verified recovery and physical acceptance. Existing apps may need
reopening if macOS does not deliver arguments to a running app; this remains a
physical UX acceptance item. No second mailbox consumer is introduced.
