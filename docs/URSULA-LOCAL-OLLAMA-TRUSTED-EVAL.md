# Ursula local-Qwen tests via the pinned Mac bridge

**Status:** source implementation prepared, not yet enrolled or accepted on the operator's Mac. Never claim remote Ollama inference is working until the native approval and first live result have both been observed.

## Why a trusted action is necessary

Local Executor Bridge v6 intentionally blocks raw repository shell commands from contacting localhost, and an explicit `system` request cannot elevate a safe shell command. The installed v6 build supports owner-enrolled `trusted_operation` descriptors: immutable helper path/SHA, fixed action names, permitted roots, and mandatory native click-only approval per invocation.

This capability does **not** modify the v6 daemon, permit generic remote shell, or allow an agent to enroll a helper. Only the operator's **interactive Terminal** may provision it.

## Safe installation: a guarded, immutable v6 release

**Do not run `shell_bridge/enrol_ursula_ollama_eval.py --apply` on the
production Mac.** That older mutable-install helper is incompatible with the
legitimate `~/.local/share/local-executor-bridge` symlink to the immutable
`local-executor-bridge-releases/<commit>/` directory. Its historical unit tests
do not establish a safe release migration. Never unlink the canonical symlink,
patch the active release's code or config, or run `launchctl kickstart` from
a mailbox request.

This integration must follow the canonical
[`shell_bridge/V6_PRODUCTION_OPERATIONS.md`](../shell_bridge/V6_PRODUCTION_OPERATIONS.md)
procedure in an **interactive operator Terminal**. Its staging and cutover
checks exist specifically to prevent duplicate owners and loss of queued work.

1. **Prepare source:** Update a clean checkout to the exact CI-validated
   `origin/main` commit. Review `install.sh`, the pinned helper, and the
   current registered operations. Inspect the *actual* sole keeper LaunchAgent
   `net.laurenzo.local-executor-bridge` to obtain the active `--config`
   path; never assume the legacy config at
   `~/.config/local-executor-bridge/config.json` is active.
2. **Stage a fresh release:** Use `install.sh --upgrade-stage-only` with the
   **canonical production procedure's** `INSTALL_DIR` and `CONFIG_DIR` named
   for the exact commit, `PLIST` parked inside the release, and the existing
   `SOURCE_CONFIG_FILE`, `RCLONE_REMOTE`, `BASE_PATH`, `ALLOWED_ROOT`,
   and `STATE_DIR` copied from the active config. Set
   **`REGISTER_URSULA_OLLAMA_EVAL=1`** for this stage only. Any other
   flag value is invalid; the opted-in capability is rejected for a direct
   or non-upgrade install.
3. **Verify the inert candidate:** The newly staged release has a real,
   non-symlinked `ursula_ollama_eval_helper.py` and exact
   `ursula_ollama_eval_helper_sha256` manifest digest. The separate
   `config.json` names **only** the six fixed actions listed below and pins
   the executable to that release's absolute path. Its configuration hash
   matches the manifest. No new LaunchAgent is loaded, and the production
   mailbox, original release and durable journal remain untouched.
4. **Review the cutover:** Prepare the exact plan and perform the read-only
   `v6_consolidate.py census`. Only an unchanged census plus manifest,
   approval, single-owner, in-flight-request and pinned-identity gates may
   allow the separate `migrate --plan ... --fingerprint ...` step. It records
   reversible installation evidence and preserves historical indeterminate
   results. Stop on any HOLD; do not disable its guards.
5. **Accept the live capability:** The new keeper must publish health with
   the expected release commit and `build_code_integrity=matches_manifest`,
   retain the same mailbox and journal identities, and be the sole daemon.
   A unique `ollama-status` trusted operation must receive explicit
   native **Allow** approval and return the installed model tag. Only then
   submit a short `core-c3` or `kleguin-ac3` run and verify its ignored
   report by a second read-only request. Every real-Qwen call still requires
   explicit operator approval.

Release staging and migration are a **one-time owner-only action**. Afterwards,
all supported short evaluations can be submitted from this conversation with
a unique request/operation ID, without copying an `npm` command to Terminal.

## Exact trusted request contract

For each action, submit raw UTF-8 `<id>.json` to the **already pinned** v6 request folder (never use historical mailbox IDs):

```json
{
  "protocol": 1,
  "id": "ursula-core-c3-unique-run-id",
  "operation_id": "ursula-core-c3-unique-operation-id",
  "cwd": "/Users/tom/tom-repos/projects/ursula/apps/storytelling/prototype-0",
  "trusted_operation": {
    "name": "ursula-ollama-eval",
    "action": "core-c3"
  },
  "explanation": "Run the exact three-turn local Qwen core C study using the administrator-pinned helper, keeping the report in ignored local data. Native approval required.",
  "timeout_seconds": 290
}
```

No `command`, `stdin_b64`, model string, output path, or `write_scope` may be supplied. `id` and `operation_id` must be unique per new run. Avoid replaying an indeterminate operation.

Owner-pinned action set:

| Action | Effect |
|---|---|
| `ollama-status` | Check that local Ollama responds and the expected Qwen tag is installed |
| `core-c3` | Run C-only, 3-turn core scenario |
| `core-abc2` | Run A/B/C, 2-turn core scenario |
| `social-c3` | Run C-only, 3-turn social scenario |
| `kleguin-c3` | Run C-only, first 3 adapted Kleguin historical probes |
| `kleguin-ac3` | Compare A/C on the first 3 Kleguin probes |

All study actions use `qwen3:30b-a3b-instruct-2507-q4_K_M`, a 16,384-token context, and an isolated output under `data/local/evals/`. Tests never overwrite prior evaluations. Each helper invocation is limited to 250 seconds, inside the bridge's maximum 300-second request deadline.

## Extra restrictions inside the trusted helper

- Validates the clean tracked checkout and canonical Ursula origin; it cannot execute an arbitrary repository or choose an arbitrary executable/model.
- Removes inherited credentials and environment variables, and launches npm with a fixed argv (never a shell string).
- Requires macOS `sandbox-exec` (no unsandboxed fallback), denies home-directory reads outside the Ursula repository (the web status endpoint requires read-only access to its parent `.git`), and denies filesystem writes outside the ignored `dist/` and `data/local/evals/` trees.
- Denies arbitrary network connections, permitting only localhost Ollama TCP/11434 and the fixed local Ursula studio TCP/41731; the studio's port is pinned by `URSULA_STUDY_WEB_PORT`. These local endpoints are still trusted services and must be regarded as a bounded security exposure.
- The native approval UI will display the registered helper's pinned digest and action. The helper never returns arbitrary secrets or credentials; study results stay local and are inspected afterwards using an ordinary read-only bridge request.

## Qualification gates before declaring live

1. Offline unit tests of the helper and enrollment script pass.
2. GitHub CI for the Ursula fixed-port runner passes.
3. Operator reviews and performs the one-time enrollment locally, out of band.
4. Approved `ollama-status` request completes with expected model.
5. Approved `core-c3` request completes, or fails with a preserved report and useful diagnostics, and the output is verified via a **separate** read-only bridge request.
6. Confirm no writes beyond intended ignored paths, no network outside localhost allowlist, and existing experiments remain untouched.

macOS sandbox profiles can fail at runtime even when syntactically plausible. A nested sandbox probe through the existing read-only v6 shell returned `sandbox_apply: Operation not permitted`, which does not establish whether this helper's profile works when launched directly after native approval. Treat Mac acceptance as a remaining blocker, not a passing test.
