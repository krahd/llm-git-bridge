"""Disposable hosted macOS release rehearsal; never run on a production Mac.

Actual inert installer, native app startup verifier, installed Python helpers,
reviewed plan, direct qualification of every suite and durable receipt.
Substitutions: GitHub source transport, synthetic keeper read, read-only fake
Drive, and no launchd mutation. Does not claim physical Mac acceptance.
"""
import contextlib
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
from unittest.mock import patch

import operator_stage as stage

REPO = Path(__file__).resolve().parents[1]
HOME = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
HEAD = subprocess.check_output(["/usr/bin/git", "-C", str(REPO), "rev-parse", "HEAD"], text=True).strip()


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def write(path, raw, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("xb") as out:
        out.write(raw)
    path.chmod(mode)


def local_snapshot(parent, commit):
    require(commit == HEAD, "fixture source differs from tested revision")
    dest = parent / "source"
    env = stage.git_env(stage.private_dir(parent / "git-home"))
    cmd = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    subprocess.run([*cmd, "clone", "--local", "--no-hardlinks", "--no-checkout",
                    str(REPO), str(dest)], cwd=parent, env=env, check=True, timeout=120)
    subprocess.run([*cmd, "-C", str(dest), "checkout", "--detach", HEAD],
                   cwd=parent, env=env, check=True, timeout=120)
    require(subprocess.check_output([*cmd, "-C", str(dest), "rev-parse", "HEAD"],
            cwd=parent, env=env, text=True).strip() == HEAD, "fixture checkout changed")
    return dest


def main():
    require(sys.platform == "darwin" and os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
            and HOME == Path("/Users/runner"), "only a disposable hosted Mac runner is allowed")
    require(sys.version_info >= (3, 11), "unsupported Python")
    # No reuse of any real configuration, journal, release or registration.
    for path in (HOME / ".config/local-executor-bridge",
                 HOME / ".config/local-executor-bridge-releases",
                 HOME / ".local/share/local-executor-bridge",
                 HOME / ".local/share/local-executor-bridge-releases",
                 HOME / ".local/state/chatgpt-shell-bridge",
                 HOME / "Library/Application Support/llm-git-bridge",
                 HOME / "Library/LaunchAgents/net.laurenzo.local-executor-bridge.plist",
                 HOME / "Library/LaunchAgents/com.tom.chatgpt-shell-bridge.plist",
                 HOME / "Library/LaunchAgents/io.llm-git-bridge.daemon.plist",
                 HOME / "bridge-rehearsal-tools"):
        require(not os.path.lexists(path), "existing production-like fixture: " + str(path))
    root = HOME / "bridge-rehearsal repository with spaces"
    root.mkdir(mode=0o700)
    state = HOME / ".local/state/chatgpt-shell-bridge"
    state.mkdir(mode=0o700, parents=True)
    config = HOME / ".config/local-executor-bridge/config.json"
    cfg = {"remote":"fixture:", "base_path":"Local Executor Bridge",
           "drive_root_folder_id":"fixture_root", "requests_folder_id":"fixture_requests",
           "results_folder_id":"fixture_results", "bridge_instance_id":"fixture_instance",
           "allowed_root":str(root), "state_dir":str(state), "shell":"/bin/zsh"}
    raw = json.dumps(cfg).encode()
    write(config, raw)
    health = json.dumps({"publisher_pid":123, "build_source_commit":"b"*40,
                         "build_manifest_sha256":"c"*64}).encode()
    write(state / "health.json", health)
    write(state / "journal-preservation-sentinel", b"unchanged")
    tools = HOME / "bridge-rehearsal-tools"
    tools.mkdir(mode=0o700)
    # Exact read-only mailbox calls only. Unexpected calls fail the rehearsal.
    write(tools / "rclone", b"""#!/bin/sh
case "$*" in
  listremotes) echo 'fixture:' ;;
  'lsjson fixture: --dirs-only --max-depth 1') echo '[{"Name":"Local Executor Bridge","ID":"fixture_root","IsDir":true}]' ;;
  'cat fixture:Local Executor Bridge/bridge-instance.json') echo '{"protocol":1,"kind":"shell_bridge_instance","bridge_instance_id":"fixture_instance"}' ;;
  'config redacted fixture') echo 'client_id = synthetic' ;;
  '--drive-root-folder-id fixture_root lsjson fixture: --dirs-only --max-depth 1') echo '[{"Name":"requests","ID":"fixture_requests","IsDir":true},{"Name":"results","ID":"fixture_results","IsDir":true}]' ;;
  *) echo "unexpected fake Drive operation: $*" >&2; exit 97 ;;
esac
""", 0o700)
    write(tools / "launchctl", b"""#!/bin/sh
echo "Unexpected launchctl invocation in inert rehearsal" >&2
exit 98
""", 0o700)
    with patch.object(stage, "PATH", str(tools)+":"+stage.PATH), \
         patch.object(stage, "snapshot", side_effect=local_snapshot), \
         patch.object(stage, "read_current_config", return_value=(config,cfg)):
        staged = stage.stage(HOME, config, cfg, HEAD)
        require(staged["native_identity_verified"] is True and staged["live_daemon_unchanged"] is True,
                "staging did not verify")
        try:
            stage.stage(HOME, config, cfg, HEAD)
        except stage.v6.Hold as exc:
            require("already staged" in str(exc), "unexpected repeated-stage refusal")
        else:
            raise RuntimeError("existing immutable release was accepted")
    plan_path = Path(staged["plan_path"])
    plan_raw = plan_path.read_bytes()
    digest = hashlib.sha256(plan_raw).hexdigest()
    plan = json.loads(plan_raw)
    release = Path(plan["release_dir"])
    # Reload from actual installed artifacts, not the original source module.
    sys.path.insert(0, str(release))
    for name in ("operator_stage", "v6_consolidate", "conversation_workflows"):
        sys.modules.pop(name, None)
    installed = importlib.import_module("operator_stage")
    require(Path(installed.__file__).resolve() == release / "operator_stage.py", "wrong qualification controller")
    reviewed = installed.reviewed_migration_plan(HOME, cfg, HEAD, plan_path, digest)
    require(reviewed == plan, "reviewed plan differs")
    try:
        installed.reviewed_migration_plan(HOME,cfg,HEAD,plan_path,"0"*64)
    except installed.v6.Hold:
        pass
    else:
        raise RuntimeError("wrong reviewed digest accepted")
    # Exercise actual failed-suite reporting and refusal before allowing any receipt.
    identity = installed.qualification_identity(HOME,cfg,plan)
    receipt = installed._qualification_path(HOME,cfg,identity,create=True)
    with installed.qualification_scratch(cfg) as scratch:
        import conversation_workflows as flow
        failed = flow.run_bounded([sys.executable,"-I","-c",
             "import sys; print('REHEARSAL_FAILURE_MARKER'); sys.exit(19)"],
             scratch, installed.git_env(scratch), 20, scratch/"failure.log")
    failed.update(action="bridge-core-tests",source_commit=HEAD,
                  environment="direct operator Mac, isolated canonical snapshot, no nested bypass",
                  python_version=sys.version.split()[0])
    original = installed.qualify
    def injected(home, cfg, commit, action):
        return failed if action == "bridge-core-tests" else original(home,cfg,commit,action)
    with patch.object(installed,"snapshot",side_effect=local_snapshot), \
         patch.object(installed,"qualify",side_effect=injected):
        try:
            installed.qualify_reviewed(HOME,cfg,plan)
        except installed.v6.Hold as exc:
            require("REHEARSAL_FAILURE_MARKER" in str(exc) and "Exit code: 19" in str(exc),
                    "failed lane diagnostics lost")
        else:
            raise RuntimeError("failed lane qualified")
    require(not receipt.exists(), "failed lane published qualification")
    # Execute the actual installed CLI's review path, all three suites, and its
    # receipt verification. Only source transport and synthetic keeper reads
    # are substituted. No service mutation is invoked.
    with patch.object(installed,"snapshot",side_effect=local_snapshot), \
         patch.object(installed,"canonical_sha",return_value=HEAD), \
         patch.object(installed,"read_current_config",return_value=(config,cfg)):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = installed.main(["qualify-reviewed","--expected",HEAD,"--plan",str(plan_path),
                                  "--plan-sha256",digest])
        require(rc == 0, "installed qualification CLI failed")
        qualified = json.loads(out.getvalue())
        require(qualified["status"] == "qualified_verified", "qualification receipt missing")
        evidence = installed.require_qualification(HOME,cfg,plan)
        require([r["action"] for r in evidence["reports"]] == list(installed.ACTIONS),
                "qualification lanes missing")
        again = installed.qualify_reviewed(HOME,cfg,plan)
        require(again["already_qualified"] is True, "exact receipt reuse failed")
    require(config.read_bytes()==raw and (state/"health.json").read_bytes()==health
            and (state/"journal-preservation-sentinel").read_bytes()==b"unchanged"
            and not (HOME/"Library/LaunchAgents/net.laurenzo.local-executor-bridge.plist").exists(),
            "inert rehearsal changed keeper state")
    print(json.dumps({"source_commit":HEAD,"python":sys.version,"os":os.uname().release,
                      "staged_manifest_sha256":identity["manifest_sha256"],
                      "lanes":list(installed.ACTIONS),"native_startup_verified":True,
                      "failed_lane_refused":True,"repeat_stage_refused":True,
                      "exact_receipt_verified":True,"production_accepted":False,
                      "substitutions":["local exact Git clone","synthetic keeper read",
                                       "read-only Drive fixture","no live launchd cutover"]},
                     sort_keys=True))


if __name__ == "__main__":
    main()
