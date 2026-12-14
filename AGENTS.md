# Agent instructions

This repository implements `llm-git-bridge`, a provider-agnostic bridge between LLM/agent clients and local Git repositories.

## Production bridge: exactly one v6 owner

The only supported production architecture is Local Executor Bridge v6 under
the single LaunchAgent `net.laurenzo.local-executor-bridge`. The canonical
install, upgrade, consolidation and recovery procedure is
[`shell_bridge/V6_PRODUCTION_OPERATIONS.md`](shell_bridge/V6_PRODUCTION_OPERATIONS.md)
using `shell_bridge/v6_consolidate.py`. v5 is retired, not a fallback.

- Never create an additional bridge LaunchAgent (no per-candidate,
  staging, verify or rollback labels) and never place a candidate plist in
  `~/Library/LaunchAgents`; stage releases inertly under
  `~/.local/share/local-executor-bridge-releases/<commit>/`.
- Bridge-owned updates start from the local bridge menu or its explicitly
  selected standing update policy. A typed mailbox proposal is advisory.
  Never execute service-management, install or migration commands as mailbox
  work. The exact-release controller must survive the keeper restart and
  preserve interrupted cutover evidence. Keep the legacy CLI for explicitly
  approved emergency recovery.
- Never weaken the mailbox lock union, the per-request claim, the
  no-replace STARTED marker or their regression tests
  (`shell_bridge/tests/test_mailbox_exclusivity_v6.py`): their absence let v5
  and v6, and two staging builds, execute the same requests (issue #39).
- Never delete or rewrite journals, approval records or ledgers, and never
  replay an `indeterminate` request automatically.

When modifying the project:

- preserve provider-neutral terminology in core code and protocol;
- do not broaden raw shell authority beyond the Local Executor Bridge v6 resolved-scope and operator-approval model; repository/workspace execution is sandboxed but the bridge is not an OS security boundary;
- repository visibility is a non-waivable policy boundary: agents must never create public repositories or make repositories public; agent-created repositories must be explicitly private, and enforcement must reject rather than merely request approval;
- local filesystem paths must not appear in the remote repository index;
- retain stale-SHA checks and safe branch-prefix validation;
- minimise mailbox/Drive round trips without racing ambiguous Drive writes; Google Drive permits duplicate filenames;
- every ChatGPT Shell Bridge protocol-1 request must include a concise, non-empty, human-readable `explanation` describing what the command will do and why; this applies to read-only diagnostics as well as mutations;
- keep the standard-library-only runtime unless a dependency has a clear benefit;
- run `PYTHONPATH=src python3 -m unittest discover -s tests -v` and `python3 -m unittest discover -s shell_bridge/tests` before committing.

## Release assurance

Follow [the mandatory release assurance contract](docs/RELEASE_ASSURANCE.md).
A component-level green CI run is not deployment rehearsal or production acceptance.
Before recommending any local upgrade, verify the exact main deployment-rehearsal
jobs and bootstrap packaging; record test adequacy, substitutions, and remaining
acceptance boundaries in the canonical PR/issue. Never ask the operator to test
known reproducible defects.

## Operator discoverability

Provide a stable Local Executor Bridge entry in user Applications, pinned
to the exact verified release and covered by the upgrade review or standing
update policy. Keep immutable release bundles, refuse foreign items at the
stable name, and distinguish reopening a fully verified stage from retrying
a partial stage. Routine maintenance uses the bridge menu.
