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
import plistlib
import shlex
import stat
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


def inventory(directory):
    """Byte, type, ownership and mode inventory, without following symlinks."""
    entries = {}
    for path in [directory, *sorted(directory.rglob("*"))]:
        st = path.lstat()
        data = (os.readlink(path) if path.is_symlink() else
                hashlib.sha256(path.read_bytes()).hexdigest() if stat.S_ISREG(st.st_mode) else None)
        entries[str(path.relative_to(directory))] = (st.st_mode, st.st_uid, st.st_gid, data)
    return entries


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
    previous = "b"*40
    old_release = HOME / ".local/share/local-executor-bridge-releases" / previous
    config = HOME / ".config/local-executor-bridge-releases" / previous / "config.json"
    old_bridge = old_release / "bridge.py"
    old_helper = old_release / "conversation_workflows.py"
    write(old_bridge,b"# previous keeper\n",0o700)
    write(old_helper,b"# previous enrolled helper\n",0o700)
    old_helper_sha = hashlib.sha256(old_helper.read_bytes()).hexdigest()
    old_manifest = json.dumps({"source_commit":previous,
                               "bridge_sha256":hashlib.sha256(old_bridge.read_bytes()).hexdigest(),
                               "conversation_workflows_sha256":old_helper_sha}).encode()
    write(old_release/"install-manifest.json",old_manifest)
    (old_release.parent.parent/"local-executor-bridge").symlink_to(old_release)
    cfg = {"remote":"fixture:", "base_path":"Local Executor Bridge",
           "drive_root_folder_id":"fixture_root", "requests_folder_id":"fixture_requests",
           "results_folder_id":"fixture_results", "bridge_instance_id":"fixture_instance",
           "allowed_root":str(root), "state_dir":str(state), "shell":"/bin/zsh"}
    cfg["trusted_operations"] = {"conversation-workflows": {
        "executable": str(old_helper), "executable_sha256":old_helper_sha,
        "permitted_roots":[str(root)],
        "permitted_actions":["bridge-health","bridge-disk","bridge-worktrees",
                             "bridge-core-tests","bridge-mac-smoke","bridge-static"]}}
    raw = json.dumps(cfg).encode()
    write(config, raw)
    health = json.dumps(dict(cfg, publisher_pid=123, build_source_commit=previous,
                            build_code_integrity="matches_manifest",
                            build_manifest_sha256=hashlib.sha256(old_manifest).hexdigest())).encode()
    registration = HOME/"Library/LaunchAgents"/(stage.KEEPER+".plist")
    args = [sys.executable,str(old_bridge),"daemon","--config",str(config)]
    write(registration,plistlib.dumps({"Label":stage.KEEPER,"ProgramArguments":args}))
    class ReadOnlyKeeper:
        def launchctl_list(self):
            return {stage.KEEPER:123}
        def processes(self):
            return {123:(1,123,shlex.join(args))}
    host = ReadOnlyKeeper()
    def keeper_read(home):
        return original_read(home,host)
    original_read = stage.read_current_config
    write(state / "health.json", health)
    write(state / "journal-preservation-sentinel", b"unchanged")
    require(keeper_read(HOME)==(config,cfg),"real keeper identity rejected fixture")
    tools = HOME / "bridge-rehearsal-tools"
    tools.mkdir(mode=0o700)
    # Marker survives a caller swallowing a failed command (e.g. `|| true`).
    unexpected = tools / "unexpected-operation"
    # Exact read-only mailbox calls only. Unexpected calls fail the rehearsal.
    write(tools / "rclone", b"""#!/bin/sh
case "$*" in
  listremotes) echo 'fixture:' ;;
  'lsjson fixture: --dirs-only --max-depth 1') echo '[{"Name":"Local Executor Bridge","ID":"fixture_root","IsDir":true}]' ;;
  'cat fixture:Local Executor Bridge/bridge-instance.json') echo '{"protocol":1,"kind":"shell_bridge_instance","bridge_instance_id":"fixture_instance"}' ;;
  'config redacted fixture') echo 'client_id = synthetic' ;;
  '--drive-root-folder-id fixture_root lsjson fixture: --dirs-only --max-depth 1') echo '[{"Name":"requests","ID":"fixture_requests","IsDir":true},{"Name":"results","ID":"fixture_results","IsDir":true}]' ;;
  *) printf "%s\n" "$*" >> "$(dirname "$0")/unexpected-operation"; echo "unexpected fake Drive operation: $*" >&2; exit 97 ;;
esac
""", 0o700)
    write(tools / "launchctl", b"""#!/bin/sh
printf "%s\n" "$*" >> "$(dirname "$0")/unexpected-operation"
echo "Unexpected launchctl invocation in inert rehearsal" >&2
exit 98
""", 0o700)
    # Reproduce the field installation: legacy mkdir(parents=True, mode=0700)
    # left the intermediate consolidation vault at 0755.
    vault = HOME/"Library/Application Support/llm-git-bridge/consolidation"
    legacy_run = vault/"20261025T100431Z"
    legacy_run.mkdir(parents=True,mode=0o700)
    vault.chmod(0o755)
    events = legacy_run/"events.jsonl"
    write(events, (json.dumps({"event":"begin","run_dir":str(legacy_run)})+"\n"+
                   json.dumps({"event":"complete"})+"\n").encode())
    protected = [state,config.parent,old_release,registration.parent,vault]
    before = {str(p):inventory(p) for p in protected}
    with patch.object(stage, "PATH", str(tools)+":"+stage.PATH), \
         patch.object(stage, "snapshot", side_effect=local_snapshot), \
         patch.object(stage, "read_current_config", side_effect=keeper_read):
        staged = stage.stage(HOME, config, cfg, HEAD)
        require(staged["native_identity_verified"] is True and staged["live_daemon_unchanged"] is True,
                "staging did not verify")
        try:
            stage.stage(HOME, config, cfg, HEAD)
        except stage.v6.Hold as exc:
            require("already staged" in str(exc), "unexpected repeated-stage refusal")
        else:
            raise RuntimeError("existing immutable release was accepted")
    require(not unexpected.exists(),"unexpected transport or launchctl call, even if ignored")
    require({str(p):inventory(p) for p in protected}==before,
            "inert installer modified prior keeper, config, journal or registrations")
    plan_path = Path(staged["plan_path"])
    plan_raw = plan_path.read_bytes()
    digest = hashlib.sha256(plan_raw).hexdigest()
    plan = json.loads(plan_raw)
    release = Path(plan["release_dir"])
    # Verify the compiled native startup gate, not an extracted Swift fragment.
    # Deliberate mutations are confined to the new disposable release.
    candidate_helper = release/"conversation_workflows.py"
    candidate_config = HOME/".config/local-executor-bridge-releases"/HEAD/"config.json"
    for artifact in (candidate_helper,candidate_config,plan_path,release/"operator_quiescence.py",release/"operator_retirement.py",release/"Retire One Workspace.command",
                     release/"project_model_protocol.py",release/"project_model_profiles.py",
                     release/"project_model_broker.py"):
        data = artifact.read_bytes()
        try:
            artifact.write_bytes(data+b"\n")
            if artifact == plan_path:
                # Valid JSON whitespace is permitted by startup; invalid identity is not.
                bad = json.loads(data)
                bad["release_commit"] = "0"*40
                artifact.write_text(json.dumps(bad))
            try:
                stage.verify_native_stage(HOME,release,HEAD)
            except stage.v6.Hold as exc:
                require("native maintenance verification failed" in str(exc),
                        "unexpected native refusal")
            else:
                raise RuntimeError("native startup accepted tampered artifact: "+artifact.name)
            if artifact in (candidate_config, release / "operator_quiescence.py", release / "project_model_protocol.py",
                            release / "project_model_profiles.py", release / "project_model_broker.py"):
                try:
                    stage.verify_bridge_menu(HOME, release, HEAD)
                except stage.v6.Hold as exc:
                    require("bridge menu verification failed" in str(exc), "unexpected bridge menu refusal")
                else:
                    raise RuntimeError("bridge menu accepted tampered artifact: " + artifact.name)
        finally:
            artifact.write_bytes(data)
        stage.verify_native_stage(HOME,release,HEAD)
    new_cfg = json.loads(candidate_config.read_bytes())
    require(new_cfg["bridge_menu_schema"] == 1 and
            new_cfg["conversation_permission_schema"] == 1 and
            new_cfg["operator_confirmation_mode"] == "reject",
            "integrated permissions or legacy rejection policy missing")
    operation = new_cfg["trusted_operations"]["conversation-workflows"]
    require(operation["executable"]==str(candidate_helper)
            and operation["executable_sha256"]==hashlib.sha256(candidate_helper.read_bytes()).hexdigest()
            and operation["permitted_roots"]==[str(root)]
            and set(cfg["trusted_operations"]["conversation-workflows"]["permitted_actions"])
                <= set(operation["permitted_actions"]),
            "prior enrolled capability not preserved and repinned")
    # Reload from actual installed artifacts, not the original source module.
    sys.path.insert(0, str(release))
    for name in ("operator_stage", "v6_consolidate", "conversation_workflows", "operator_quiescence"):
        sys.modules.pop(name, None)
    installed = importlib.import_module("operator_stage")
    require(Path(installed.__file__).resolve() == release / "operator_stage.py", "wrong qualification controller")
    quiescence = importlib.import_module("operator_quiescence")
    require(Path(quiescence.__file__).resolve() == release / "operator_quiescence.py", "wrong quiescence controller")
    reviewed = installed.reviewed_migration_plan(HOME, cfg, HEAD, plan_path, digest)
    require(reviewed == plan, "reviewed plan differs")
    try:
        installed.reviewed_migration_plan(HOME,cfg,HEAD,plan_path,"0"*64)
    except installed.v6.Hold:
        pass
    else:
        raise RuntimeError("wrong reviewed digest accepted")
    # Exercise installed permission preview/repair CLI with the real fixture.
    # Keep original children byte-for-byte and modify only the vault mode.
    def permission_command(command, extra=()):
        with patch.object(installed,"read_current_config",side_effect=keeper_read):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = installed.main([command,"--expected",HEAD,"--plan",str(plan_path),
                                     "--plan-sha256",digest,*extra])
            require(rc==0,"installed permission command failed")
            return json.loads(out.getvalue())
    review = permission_command("recovery-permissions-preview")
    require(review["current_mode"]=="0755","legacy mode not reproduced")
    require(review["history_all_reconciled"] is True and
            review["history"][0]["status"]=="terminal","legacy completed run not recognised")
    try:
        permission_command("recovery-permissions-repair",("--fingerprint","0"*64))
    except installed.v6.Hold:
        pass
    else:
        raise RuntimeError("stale permission review accepted")
    require(stat.S_IMODE(vault.stat().st_mode)==0o755,"stale review changed mode")
    result = permission_command("recovery-permissions-repair",("--fingerprint",review["fingerprint"]))
    require(result["status"]=="recovery_permissions_verified" and result["changed"] is True,
            "permission repair not verified")
    old_inventory = before[str(vault)]
    mode, uid, gid, payload = old_inventory["."]
    old_inventory["."] = (stat.S_IFDIR|0o700, uid, gid, payload)
    require(inventory(vault)==old_inventory,"permission repair changed historical evidence")
    installed.v6.require_reconciled_runs(HOME)
    # Exercise both startup verifiers. The historical app is inert during
    # the integrated flow and remains available for legacy recovery evidence.
    app_review = installed.applications_entry_preview(HOME,root,plan)
    app_result = installed.install_applications_entry(HOME,root,plan,app_review["fingerprint"])
    stable = Path(app_result["path"])
    require(stable.is_symlink() and stable.resolve()==release/installed.APPLICATION_NAME,
            "stable Applications entry did not resolve")
    startup = subprocess.run([str(stable/"Contents/MacOS/local-executor-maintenance"),"--verify-staged"],
                             capture_output=True,text=True,timeout=45,cwd=release,
                             env=installed.git_env(HOME))
    require(startup.returncode==0 and startup.stdout.strip()=="NATIVE_STAGED_VERIFIED "+HEAD,
            "stable path native startup refused: "+startup.stderr[-2000:])
    menu_review = installed.applications_entry_preview(HOME, root, plan, bridge_menu=True)
    menu_result = installed.install_applications_entry(
        HOME, root, plan, menu_review["fingerprint"], bridge_menu=True)
    stable_menu = Path(menu_result["path"])
    require(stable_menu.is_symlink() and stable_menu.resolve() == release / installed.BRIDGE_MENU_BUNDLE,
            "stable bridge menu did not resolve to the exact release")
    startup = subprocess.run([str(stable_menu/"Contents/MacOS/local-executor-approval"), "--verify-bridge-menu"],
                             capture_output=True,text=True,timeout=45,cwd=release,
                             env=installed.git_env(HOME))
    require(startup.returncode == 0 and startup.stdout.strip() == "BRIDGE_MENU_VERIFIED " + HEAD,
            "bridge menu startup refused: " + startup.stderr[-2000:])
    require(installed.existing_staged_receipt(HOME,cfg,HEAD)["already_staged"] is True,
            "verified stage could not be reopened")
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
         patch.object(installed,"read_current_config",side_effect=keeper_read):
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
    # Exercise combined preparation on the real staged release and qualified
    # runtime, including exact stale review rejection and both concrete guarded
    # effects. Reset only disposable fixture mode/link, not historical bytes.
    vault.chmod(0o755)
    stable.unlink()
    with patch.object(installed,"canonical_sha",return_value=HEAD), \
         patch.object(installed,"read_current_config",side_effect=keeper_read), \
         patch.object(installed,"require_deployment_ci",side_effect=lambda commit: require(commit==HEAD,"wrong release gate")):
        def preparation_command(command, extra=()):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = installed.main([command,"--expected",HEAD,"--plan",str(plan_path),
                                     "--plan-sha256",digest,*extra])
            require(rc==0,"installed combined preparation command failed")
            return json.loads(out.getvalue())
        prep = preparation_command("prepare-preview")
        require(prep["recovery"]["current_mode"]=="0755" and
                not prep["applications"]["already_current"],"preparation fixture missing effects")
        try:
            preparation_command("prepare-reviewed",("--fingerprint","0"*64))
        except installed.v6.Hold:
            pass
        else:
            raise RuntimeError("stale combined preparation review accepted")
        require(stat.S_IMODE(vault.stat().st_mode)==0o755 and not os.path.lexists(stable),
                "stale combined preparation changed fixture")
        combined = preparation_command("prepare-reviewed",("--fingerprint",prep["fingerprint"]))
        require(combined["status"]=="prepared_verified" and
                combined["qualification"]["already_qualified"] is True and
                combined["applications_verified"] is True and
                combined["recovery_history_reconciled"] is True and
                combined["service_changes"] is False,"combined preparation did not verify")
        require(stable.resolve()==release/installed.APPLICATION_NAME and inventory(vault)==old_inventory,
                "combined preparation did not preserve exact expected effects")
        reuse = preparation_command("prepare-preview")
        require(reuse["applications"]["already_current"] and reuse["recovery"]["current_mode"]=="0700",
                "combined preparation not idempotently observable")
        again_combined = preparation_command("prepare-reviewed",("--fingerprint",reuse["fingerprint"]))
        require(again_combined["status"]=="prepared_verified","combined preparation reuse failed")
    require({str(p):inventory(p) for p in protected}==before
            and (old_release.parent.parent/"local-executor-bridge").resolve()==old_release
            and not unexpected.exists(),"inert rehearsal changed keeper state or invoked unexpected operation")
    print(json.dumps({"source_commit":HEAD,"python":sys.version,"os":os.uname().release,
                      "staged_manifest_sha256":identity["manifest_sha256"],
                      "lanes":list(installed.ACTIONS),"native_startup_verified":True,"native_tamper_refusal_verified":True,
                      "prior_enrollment_repinned":True,"keeper_inventory_unchanged":True,
                      "legacy_recovery_permissions_repaired":True,
                      "stable_applications_entry_verified":True,
                      "combined_preparation_verified":True,
                      "combined_preparation_stale_refused":True,
                      "failed_lane_refused":True,"repeat_stage_refused":True,
                      "exact_receipt_verified":True,"production_accepted":False,
                      "substitutions":["local exact Git clone","synthetic keeper process/launchctl census",
                                       "read-only Drive fixture","exact CI gate substitution for candidate rehearsal","no live launchd cutover"]},
                     sort_keys=True))


if __name__ == "__main__":
    main()
