#!/bin/bash
set -euo pipefail

APP_NAME="local-executor-bridge"
LABEL="${LOCAL_EXECUTOR_LABEL:-net.laurenzo.local-executor-bridge}"
OLD_LABEL_1="com.tom.chatgpt-shell-bridge"
OLD_LABEL_2="io.llm-git-bridge.daemon"
INSTALL_DIR="${INSTALL_DIR:-$HOME/.local/share/$APP_NAME}"
CONFIG_DIR="${CONFIG_DIR:-$HOME/.config/$APP_NAME}"
STATE_DIR="${STATE_DIR:-$HOME/.local/state/$APP_NAME}"
PLIST="${PLIST:-$HOME/Library/LaunchAgents/$LABEL.plist}"
ALLOWED_ROOT="${ALLOWED_ROOT:-}"
BASE_PATH="${BASE_PATH:-Local Executor Bridge}"
SHELL_BIN="${SHELL_BIN:-/bin/zsh}"
SMOKE_ATTEMPTS="${SMOKE_ATTEMPTS:-30}"
SMOKE_SLEEP="${SMOKE_SLEEP:-2}"
UID_NOW="$(id -u)"
STARTED_AGENT=0
STAGE_ONLY=0
UPGRADE_STAGE=0
TMP_REQ=""
RESULT_TMP=""
TMP_MARKER=""
INSTALL_LOCK_DIR=""
INSTALL_LOCK_HELD=0

usage(){ echo "Usage: install.sh [--stage-only | --upgrade-stage-only]"; }
while [ "$#" -gt 0 ]; do
  case "$1" in
    --stage-only) STAGE_ONLY=1 ;;
    --upgrade-stage-only) STAGE_ONLY=1; UPGRADE_STAGE=1 ;;
    --retire-old-after-smoke) echo "ERROR: first-install smoke is not production retirement acceptance" >&2; exit 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

need(){ command -v "$1" >/dev/null 2>&1 || { echo "ERROR: missing required command: $1" >&2; exit 1; }; }
cleanup(){
  rc=$?
  [ -n "$TMP_REQ" ] && rm -f "$TMP_REQ" || true
  [ -n "$RESULT_TMP" ] && rm -f "$RESULT_TMP" || true
  [ -n "$TMP_MARKER" ] && rm -f "$TMP_MARKER" || true
  if [ "$rc" -ne 0 ] && [ "$STARTED_AGENT" -eq 1 ]; then
    launchctl bootout "gui/${UID_NOW}" "$PLIST" >/dev/null 2>&1 || true
  fi
  if [ "$INSTALL_LOCK_HELD" -eq 1 ]; then
    if ! rmdir "$INSTALL_LOCK_DIR"; then
      echo "HOLD: installer lock not removable; reconcile installed state before retry: $INSTALL_LOCK_DIR" >&2
      [ "$rc" -ne 0 ] || exit 1
    fi
  fi
}
trap cleanup EXIT

[ "$(uname -s)" = Darwin ] || { echo "ERROR: this installer is for macOS" >&2; exit 1; }
need python3; need rclone; need git; need launchctl
if [ "$UPGRADE_STAGE" -eq 1 ]; then
  [ -n "${SOURCE_CONFIG_FILE:-}" ] && [ -n "${RCLONE_REMOTE:-}" ] &&
  [ -n "$ALLOWED_ROOT" ] && [ -n "$STATE_DIR" ] && [ -n "$BASE_PATH" ] || {
    echo "ERROR: upgrade staging requires source config, remote, mailbox path, allowed root and existing state" >&2; exit 2;
  }
  [ -f "$SOURCE_CONFIG_FILE" ] && [ ! -L "$SOURCE_CONFIG_FILE" ] || {
    echo "ERROR: live source config unavailable or symlinked" >&2; exit 2;
  }
fi
[ -x "$SHELL_BIN" ] || { echo "ERROR: shell is not executable: $SHELL_BIN" >&2; exit 1; }

fail(){ echo "ERROR: $*" >&2; exit 1; }
if [ "$UPGRADE_STAGE" -eq 1 ]; then
  # A staged RunAtLoad plist in ~/Library/LaunchAgents can become live at
  # the next login even without bootstrap. Keep it inside the inert install
  # directory until the guarded owner handover explicitly loads it.
  [ "$PLIST" = "$INSTALL_DIR/launchagent.plist" ] ||
    fail "upgrade staging LaunchAgent plist must remain inert under its fresh installation directory"
fi
# Installation targets are immutable. Reusing a loaded v6 install directory
# rewrites its Python files and manifest before the old process is stopped.
# That is neither an atomic upgrade nor a recoverable rollback.
for protected_target in "$INSTALL_DIR" "$CONFIG_DIR" "$PLIST"; do
  if [ -e "$protected_target" ] || [ -L "$protected_target" ]; then
    fail "existing bridge install target; use a fresh stage-only installation and guarded cutover: $protected_target"
  fi
done
if [ "$STAGE_ONLY" -eq 0 ] && { [ -e "$STATE_DIR" ] || [ -L "$STATE_DIR" ]; }; then
  fail "direct install cannot adopt an existing durable journal; stage a verified handover instead"
fi
# A global per-user reservation closes the check-then-copy race between
# simultaneous installer processes, even if they choose different install
# directories but the same state, config, mailbox or LaunchAgent label.
# Stale reservations after SIGKILL are intentionally not stolen automatically.
INSTALL_LOCK_PARENT="$HOME/.local/state"
mkdir -p "$INSTALL_LOCK_PARENT"
if ! python3 - "$INSTALL_LOCK_PARENT" <<'PYINSTALLLOCK'
import os,stat,sys
item=os.lstat(sys.argv[1])
if not stat.S_ISDIR(item.st_mode) or item.st_uid!=os.getuid() or item.st_mode & 0o022:
    raise SystemExit(1)
PYINSTALLLOCK
then
  fail "installer lock parent is not an operator-owned non-writable-by-others directory"
fi
INSTALL_LOCK_DIR="$INSTALL_LOCK_PARENT/bridge-installer-active.lock"
# Exclusive creation must come from mkdir(2) itself. Some mkdir(1)
# implementations (uutils coreutils 0.10 on Ubuntu 26.04) report success when
# a concurrent caller created the directory first, giving two winners.
(umask 077; python3 -c 'import os,sys; os.mkdir(sys.argv[1], 0o700)' "$INSTALL_LOCK_DIR" 2>/dev/null) ||
  fail "another installer is active or previous installation ended indeterminately; inspect before retry"
INSTALL_LOCK_HELD=1
normalize_remote(){ case "$1" in *:) printf '%s\n' "$1";; *) printf '%s:\n' "$1";; esac; }
marker_for(){ rclone cat "$1$2/bridge-instance.json" 2>/dev/null || true; }
valid_marker(){ python3 - "$1" <<'PY'
import json,sys
try: o=json.loads(sys.argv[1])
except Exception: raise SystemExit(1)
raise SystemExit(0 if o.get('protocol')==1 and o.get('kind')=='shell_bridge_instance' and isinstance(o.get('bridge_instance_id'),str) and o.get('bridge_instance_id') else 1)
PY
}

choose_allowed_root() {
  if [ -z "$ALLOWED_ROOT" ]; then
    [ -t 0 ] || fail "ALLOWED_ROOT is required for non-interactive installation"
    printf 'Local directory ChatGPT may access (for example %s/repos): ' "$HOME"
    IFS= read -r ALLOWED_ROOT || ALLOWED_ROOT=''
    [ -n "$ALLOWED_ROOT" ] || fail "an allowed root is required"
  fi
  case "$ALLOWED_ROOT" in
    '~') ALLOWED_ROOT="$HOME" ;;
    '~/'*) ALLOWED_ROOT="$HOME/${ALLOWED_ROOT#~/}" ;;
  esac
  [ -d "$ALLOWED_ROOT" ] || fail "allowed root does not exist: $ALLOWED_ROOT"
  ALLOWED_ROOT="$(cd "$ALLOWED_ROOT" && pwd -P)"
}

choose_remote() {
  if [ -n "${RCLONE_REMOTE:-}" ]; then
    REMOTE="$(normalize_remote "$RCLONE_REMOTE")"
    rclone listremotes | grep -Fxq "$REMOTE" || fail "configured RCLONE_REMOTE does not exist: $REMOTE"
    return
  fi

  local remotes=() matches=() remote marker selection
  while IFS= read -r remote; do
    [ -n "$remote" ] || continue
    remotes+=("$remote")
    marker="$(marker_for "$remote" "$BASE_PATH")"
    if [ -n "$marker" ] && valid_marker "$marker"; then
      matches+=("$remote")
    fi
  done < <(rclone listremotes)

  if [ "${#matches[@]}" -eq 1 ]; then
    REMOTE="${matches[0]}"
    return
  fi
  [ "${#matches[@]}" -eq 0 ] || fail "multiple rclone remotes contain a valid $BASE_PATH mailbox; set RCLONE_REMOTE explicitly"
  [ "${#remotes[@]}" -gt 0 ] || fail "no rclone remotes are configured; run 'rclone config' first"
  if [ "${#remotes[@]}" -eq 1 ]; then
    REMOTE="${remotes[0]}"
    return
  fi

  [ -t 0 ] || fail "multiple rclone remotes are configured; set RCLONE_REMOTE for non-interactive installation"
  echo "Choose the rclone remote that should carry the Shell Bridge mailbox:"
  local i=1
  for remote in "${remotes[@]}"; do printf '  %d) %s\n' "$i" "$remote"; i=$((i+1)); done
  printf 'Remote number: '
  IFS= read -r selection || selection=''
  case "$selection" in *[!0-9]*|'') fail "invalid remote selection" ;; esac
  [ "$selection" -ge 1 ] && [ "$selection" -le "${#remotes[@]}" ] || fail "invalid remote selection"
  REMOTE="${remotes[$((selection-1))]}"
}

ensure_mailbox() {
  local root_json count marker instance
  root_json="$(rclone lsjson "$REMOTE" --dirs-only --max-depth 1)"
  count="$(python3 - "$BASE_PATH" "$root_json" <<'PYCOUNT'
import json,sys
name,raw=sys.argv[1:]
print(sum(1 for x in json.loads(raw) if x.get('IsDir') and x.get('Name')==name))
PYCOUNT
)"
  [ "$count" -le 1 ] || fail "multiple Drive folders are named exactly '$BASE_PATH'; keep one live mailbox and archive the others"
  if [ "$count" -eq 1 ] && [ "$STAGE_ONLY" -eq 0 ]; then
    fail "direct installation cannot adopt an existing mailbox; stage-only plus guarded owner/journal handover required"
  fi
  if [ "$UPGRADE_STAGE" -eq 1 ] && [ "$count" -ne 1 ]; then
    fail "upgrade stage requires exactly one pre-existing production mailbox"
  fi
  if [ "$count" -eq 0 ]; then
    echo "Creating Drive mailbox: $BASE_PATH"
    rclone mkdir "${REMOTE}${BASE_PATH}"
    instance="shell-bridge-$(python3 - <<'PYID'
import uuid
print(uuid.uuid4().hex)
PYID
)"
    TMP_MARKER="$(mktemp)"
    python3 - "$TMP_MARKER" "$instance" <<'PYMARKER'
import json,sys
path,instance=sys.argv[1:]
with open(path,'w',encoding='utf-8') as f:
    json.dump({'protocol':1,'kind':'shell_bridge_instance','bridge_instance_id':instance},f,separators=(',',':'),sort_keys=True)
    f.write('\n')
PYMARKER
    rclone copyto "$TMP_MARKER" "${REMOTE}${BASE_PATH}/bridge-instance.json"
  else
    marker="$(marker_for "$REMOTE" "$BASE_PATH")"
    valid_marker "$marker" || fail "'$BASE_PATH' already exists but has no valid bridge-instance.json; refusing to adopt it implicitly"
  fi
}

choose_allowed_root
RCLONE_BIN="$(command -v rclone)"; PYTHON_BIN="$(command -v python3)"
# The daemon, its PATH and the approval app run these binaries with the
# operator's full authority. One resolved from inside the agent-writable
# allowed root (for example a project virtualenv on PATH) would let any
# repository-scoped request replace the executor itself.
for runtime_bin in "$PYTHON_BIN" "$RCLONE_BIN"; do
  python3 - "$runtime_bin" "$ALLOWED_ROOT" <<'PYTRUSTEDBIN' ||
import os,sys
binary,root=sys.argv[1:]
roots={os.path.abspath(root), os.path.realpath(root)}
for candidate in (os.path.abspath(binary), os.path.realpath(binary)):
    for item in roots:
        if os.path.commonpath([candidate, item]) == item:
            raise SystemExit(1)
PYTRUSTEDBIN
    fail "runtime binary lies inside the agent-writable allowed root; put a system interpreter first on PATH: $runtime_bin"
done
choose_remote
# Never rewrite or launch a v6 instance while an unresolved legacy or other
# v6 LaunchAgent may claim the mailbox. This is read-only and happens BEFORE
# even creating/adopting remote mailbox directories.
OWNER_INSPECTOR="$(cd "$(dirname "$0")" && pwd -P)/bridge_service_ownership.py"
if [ "$STAGE_ONLY" -eq 0 ]; then
  [ -f "$OWNER_INSPECTOR" ] && [ ! -L "$OWNER_INSPECTOR" ] ||
    fail "read-only LaunchAgent ownership inspector unavailable"
  PYTHONDONTWRITEBYTECODE=1 python3 "$OWNER_INSPECTOR" >/dev/null ||
    fail "loaded bridge ownership is ambiguous; stage an isolated build, do not run an in-place install"
fi
ensure_mailbox

# Inspect only rclone's redacted view; never print OAuth material.
if ! rclone config redacted "${REMOTE%:}" 2>/dev/null | grep -Eq '^[[:space:]]*client_id[[:space:]]*='; then
  echo "WARNING: Drive remote $REMOTE has no private OAuth client_id; rclone's shared client is being retired during 2026." >&2
fi

ROOT_JSON="$(rclone lsjson "$REMOTE" --dirs-only --max-depth 1)"
ROOT_ID="$(python3 - "$BASE_PATH" "$ROOT_JSON" <<'PY'
import json,sys
name,raw=sys.argv[1:]
items=[x for x in json.loads(raw) if x.get('IsDir') and x.get('Name')==name and x.get('ID')]
if len(items)!=1: raise SystemExit(2)
print(items[0]['ID'])
PY
)" || { echo "ERROR: could not resolve exactly one Drive folder ID for $BASE_PATH" >&2; exit 1; }
MARKER="$(marker_for "$REMOTE" "$BASE_PATH")"
valid_marker "$MARKER" || { echo "ERROR: invalid bridge instance marker" >&2; exit 1; }
INSTANCE_ID="$(python3 - "$MARKER" <<'PY'
import json,sys; print(json.loads(sys.argv[1])['bridge_instance_id'])
PY
)"

verify_unclaimed_target_mailbox() {
  local inventory
  inventory="$(PYTHONDONTWRITEBYTECODE=1 python3 "$OWNER_INSPECTOR")" ||
    fail "loaded LaunchAgent mailbox ownership changed or is unverifiable"
  python3 - "$inventory" "$ROOT_ID" "$STATE_DIR" <<'PYOWNER'
import json,sys
report=json.loads(sys.argv[1])
root,state=sys.argv[2:]
from pathlib import Path
state=str(Path(state).expanduser().resolve(strict=False))
if report.get("kind") != "loaded_bridge_ownership" or report.get("mutations_performed") is not False:
    raise SystemExit("HOLD: invalid loaded bridge identity evidence")
if report.get("problems") or report.get("safe_to_stage") is not True:
    raise SystemExit("HOLD: conflicting loaded bridge; do not modify a running installation")
claimants=[r.get("label") for r in report.get("loaded", [])
           if r.get("drive_root_folder_id")==root]
if claimants:
    raise SystemExit("HOLD: target mailbox already has loaded consumer(s); stage-only and guarded cutover required")
shared_state=[r.get("label") for r in report.get("loaded", [])
              if isinstance(r.get("state_dir"), str) and
                 str(Path(r["state_dir"]).expanduser().resolve(strict=False))==state]
if shared_state:
    raise SystemExit("HOLD: direct install reuses a loaded bridge durable journal directory; stage-only and guarded handover required")
PYOWNER
}

# A new direct install is allowed only when no already loaded LaunchAgent
# claims this exact mailbox. Stage-only may prepare an isolated replacement,
# but is never permission to start it beside the current owner.
if [ "$STAGE_ONLY" -eq 0 ]; then
  verify_unclaimed_target_mailbox ||
    fail "fresh target mailbox ownership cannot be verified for direct install"
fi

R=(rclone --drive-root-folder-id "$ROOT_ID")
if [ "$UPGRADE_STAGE" -ne 1 ]; then
  "${R[@]}" mkdir "${REMOTE}requests"
  "${R[@]}" mkdir "${REMOTE}results"
fi
DIRS_JSON="$("${R[@]}" lsjson "$REMOTE" --dirs-only --max-depth 1)"
read -r REQUESTS_ID RESULTS_ID < <(python3 - "$DIRS_JSON" <<'PY'
import json,sys
m={x.get('Name'):x.get('ID') for x in json.loads(sys.argv[1]) if x.get('IsDir')}
print(m.get('requests',''),m.get('results',''))
PY
)
[ -n "$REQUESTS_ID" ] && [ -n "$RESULTS_ID" ] || { echo "ERROR: request/result folder IDs unavailable" >&2; exit 1; }
if [ "$UPGRADE_STAGE" -eq 1 ]; then
  # Do not touch the existing state or remote mailbox when preparing a
  # replacement. All identities must exactly match the trusted source.
  PYTHONDONTWRITEBYTECODE=1 python3 "$(cd "$(dirname "$0")" && pwd)/verify_upgrade_stage_source.py" \
    "$SOURCE_CONFIG_FILE" "$REMOTE" "$BASE_PATH" "$ROOT_ID" \
    "$REQUESTS_ID" "$RESULTS_ID" "$INSTANCE_ID" "$STATE_DIR" \
    "$ALLOWED_ROOT" "$SHELL_BIN" ||
    fail "upgrade candidate identities differ from the existing production service"
fi

echo "Using verified Drive remote: $REMOTE"
echo "Pinned Drive root ID: $ROOT_ID"
if [ "$UPGRADE_STAGE" -eq 1 ]; then
  # Existing production state is *read only* for the entire staging path.
  mkdir -p "$INSTALL_DIR" "$CONFIG_DIR" "$HOME/Library/LaunchAgents"
  chmod 700 "$INSTALL_DIR" "$CONFIG_DIR"
else
  mkdir -p "$INSTALL_DIR" "$CONFIG_DIR" "$STATE_DIR" "$HOME/Library/LaunchAgents"
  chmod 700 "$INSTALL_DIR" "$CONFIG_DIR" "$STATE_DIR"
fi
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cp "$SCRIPT_DIR/bridge.py" "$INSTALL_DIR/bridge.py"
cp "$SCRIPT_DIR/workspace.py" "$INSTALL_DIR/workspace.py"
cp "$SCRIPT_DIR/workspace_retirement.py" "$INSTALL_DIR/workspace_retirement.py"
cp "$SCRIPT_DIR/approval_helper.py" "$INSTALL_DIR/approval_helper.py"
cp "$SCRIPT_DIR/trusted_operations.py" "$INSTALL_DIR/trusted_operations.py"
cp "$SCRIPT_DIR/bridge_mailbox_inspector.py" "$INSTALL_DIR/bridge_mailbox_inspector.py"
cp "$SCRIPT_DIR/ssh_pinned_helper.py" "$INSTALL_DIR/ssh_pinned_helper.py"
cp "$SCRIPT_DIR/conversation_workflows.py" "$INSTALL_DIR/conversation_workflows.py"
cp "$SCRIPT_DIR/local_model.py" "$INSTALL_DIR/local_model.py"
chmod 700 "$INSTALL_DIR/local_model.py"
cp "$SCRIPT_DIR/project_model_protocol.py" "$INSTALL_DIR/project_model_protocol.py"
chmod 700 "$INSTALL_DIR/project_model_protocol.py"
cp "$SCRIPT_DIR/project_model_profiles.py" "$INSTALL_DIR/project_model_profiles.py"
chmod 700 "$INSTALL_DIR/project_model_profiles.py"
cp "$SCRIPT_DIR/project_model_broker.py" "$INSTALL_DIR/project_model_broker.py"
chmod 700 "$INSTALL_DIR/project_model_broker.py"
# Code alone is not a grant. Independent native review must first create
# private profile records; no network, Blender or browser privilege is enabled
# by copying these schema validators and the synthetic-only canary dispatcher.
for module_file in application_modules.py module_catalog.py module_permissions.py application_module_profiles.py application_module_native.py application_module_dispatch.py browser_visual.py browser_visual_worker.mjs blender_inspection.py blender_edit.py mail_fixture.py; do
  cp "$SCRIPT_DIR/$module_file" "$INSTALL_DIR/$module_file"
  chmod 700 "$INSTALL_DIR/$module_file"
done
cp "$SCRIPT_DIR/v6_consolidate.py" "$INSTALL_DIR/v6_consolidate.py"
cp "$SCRIPT_DIR/operator_stage.py" "$INSTALL_DIR/operator_stage.py"
cp "$SCRIPT_DIR/operator_quiescence.py" "$INSTALL_DIR/operator_quiescence.py"
cp "$SCRIPT_DIR/operator_retirement.py" "$INSTALL_DIR/operator_retirement.py"
chmod 700 "$INSTALL_DIR/bridge.py" "$INSTALL_DIR/workspace.py" "$INSTALL_DIR/workspace_retirement.py" "$INSTALL_DIR/approval_helper.py" "$INSTALL_DIR/trusted_operations.py" "$INSTALL_DIR/bridge_mailbox_inspector.py" "$INSTALL_DIR/ssh_pinned_helper.py" "$INSTALL_DIR/conversation_workflows.py" "$INSTALL_DIR/v6_consolidate.py" "$INSTALL_DIR/operator_stage.py" "$INSTALL_DIR/operator_quiescence.py" "$INSTALL_DIR/operator_retirement.py"
SOURCE_COMMIT="$(git -C "$SCRIPT_DIR/.." rev-parse HEAD)"
SOURCE_UPDATED_AT="$(git -C "$SCRIPT_DIR/.." show -s --format=%cI HEAD)"
BRIDGE_VERSION="$(tr -d '\r\n' < "$SCRIPT_DIR/VERSION")"
python3 - "$INSTALL_DIR/install-manifest.json" "$SOURCE_COMMIT" "$INSTALL_DIR/bridge.py" "$INSTALL_DIR/workspace.py" "$INSTALL_DIR/approval_helper.py" "$INSTALL_DIR/trusted_operations.py" "$INSTALL_DIR/bridge_mailbox_inspector.py" "$INSTALL_DIR/ssh_pinned_helper.py" <<'PYMAN'
import hashlib,json,sys
manifest_path,source_commit,bridge_path,workspace_path,approval_helper_path,trusted_path,inspector_path,ssh_path=sys.argv[1:]
def sha256(path):
    with open(path,'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()
manifest={
    'schema':1,
    'source_commit':source_commit,
    'bridge_sha256':sha256(bridge_path),
    'workspace_sha256':sha256(workspace_path),
    'approval_helper_sha256':sha256(approval_helper_path),
    'trusted_operations_sha256':sha256(trusted_path),
    'bridge_mailbox_inspector_sha256':sha256(inspector_path),
    'ssh_pinned_helper_sha256':sha256(ssh_path),
}
with open(manifest_path,'w',encoding='utf-8') as f:
    json.dump(manifest,f,indent=2,sort_keys=True)
    f.write('\n')
PYMAN
chmod 600 "$INSTALL_DIR/install-manifest.json"

UPGRADE_STAGE="$UPGRADE_STAGE" SOURCE_CONFIG_FILE="${SOURCE_CONFIG_FILE:-}" python3 - "$CONFIG_DIR/config.json" "$REMOTE" "$BASE_PATH" "$ROOT_ID" "$REQUESTS_ID" "$RESULTS_ID" "$INSTANCE_ID" "$ALLOWED_ROOT" "$STATE_DIR" "$SHELL_BIN" "$INSTALL_DIR" <<'PY'
import hashlib,json,os,sys
from pathlib import Path
path,remote,base,root_id,req_id,res_id,instance,allowed,state,shell,install_dir=sys.argv[1:]
try:
    old=json.load(open(os.environ['SOURCE_CONFIG_FILE'] if os.environ.get('UPGRADE_STAGE')=='1' else path,encoding='utf-8'))
except Exception:
    old={}
cfg=dict(old)
cfg.pop('operator_approval_public_key', None)
cfg.pop('operator_approval_public_key_sha256', None)
cfg.update({
 'remote':remote,'base_path':base,'drive_root_folder_id':root_id,
 'requests_folder_id':req_id,'results_folder_id':res_id,'bridge_instance_id':instance,
 'allowed_root':allowed,'state_dir':state,'shell':shell,
 'max_timeout_seconds':300,'rclone_timeout_seconds':30,'poll_seconds':2.0,
 'max_active_requests':cfg.get('max_active_requests','auto'),'health_seconds':60.0,
 'max_request_bytes':2*1024*1024,'max_command_bytes':256*1024,
 'max_stdin_bytes':1024*1024,'max_output_bytes':16*1024*1024,
 'operator_confirmation_mode':'reject',
 'bridge_menu_schema':1,
 'conversation_permission_schema':1,
 'operator_confirmation_timeout_seconds':cfg.get('operator_confirmation_timeout_seconds',300),
 'operator_approval_app': str(Path(install_dir)/'Local Executor Approval.app'),
 'wake_lease_enabled':cfg.get('wake_lease_enabled',True),
 'wake_grace_seconds':cfg.get('wake_grace_seconds',3600.0),
})
# Only an out-of-band installer may opt into the fixed, read-only
# inspector. Its executable is outside the agent-writable repository roots,
# pinned to a SHA-256, and every invocation still requires operator approval.
if os.environ.get("REGISTER_MAILBOX_INSPECTOR") == "1":
    executable=Path(install_dir)/"bridge_mailbox_inspector.py"
    root=Path(allowed).resolve()
    try:
        executable.resolve().relative_to(root)
    except ValueError:
        pass
    else:
        raise SystemExit("refusing agent-writable inspector registration")
    if executable.is_symlink() or not executable.is_file():
        raise SystemExit("inspector install is missing or symlinked")
    ops=cfg.get("trusted_operations",{})
    if not isinstance(ops,dict) or "bridge-mailbox-inspect" in ops:
        raise SystemExit("existing or malformed trusted helper registry; manual reconciliation required")
    ops=dict(ops)
    ops["bridge-mailbox-inspect"]={
        "executable":str(executable),
        "executable_sha256":hashlib.sha256(executable.read_bytes()).hexdigest(),
        "permitted_roots":[str(Path.home())],
        "permitted_actions":["inspect"],
    }
    cfg["trusted_operations"]=ops
# Operator-installed fixed actions remove recurring Terminal copy/paste.
# This opt-in runs only in the independent installer, not through the mailbox.
# The helper code is immutable within the staged release and its exact bytes
# are SHA-256 pinned in the manifest-covered production config.
if os.environ.get("REGISTER_CONVERSATION_WORKFLOWS") == "1":
    executable=Path(install_dir)/"conversation_workflows.py"
    root=Path(allowed).resolve()
    if executable.is_symlink() or not executable.is_file():
        raise SystemExit("fixed conversation workflow helper unavailable")
    try:
        executable.resolve().relative_to(root)
    except ValueError:
        pass
    else:
        raise SystemExit("refusing agent-writable helper registration")
    previous_actions=["bridge-health","bridge-disk","bridge-worktrees",
                      "bridge-core-tests","bridge-mac-smoke","bridge-static"]
    actions=previous_actions+["bridge-runtime-status","bridge-config-status"]
    ops=cfg.get("trusted_operations",{})
    if not isinstance(ops,dict):
        raise SystemExit("trusted operation registry is malformed")
    existing=ops.get("conversation-workflows")
    if existing is not None and (
            not isinstance(existing,dict) or
            existing.get("permitted_roots") != [str(root)] or
            existing.get("permitted_actions") not in (previous_actions,actions)):
        raise SystemExit("conflicting conversation workflow registration; manual reconciliation required")
    if existing is not None:
        old_exec=Path(existing.get("executable",""))
        old_release=old_exec.parent
        release_parent=Path.home()/".local/share/local-executor-bridge-releases"
        if (old_exec.name!="conversation_workflows.py" or old_release.parent!=release_parent
                or len(old_release.name)!=40 or any(c not in "0123456789abcdef" for c in old_release.name)
                or old_exec.resolve()!=old_exec or not old_exec.is_file()
                or old_exec.is_relative_to(root) or old_exec.stat().st_size>1024*1024):
            raise SystemExit("existing workflow is not a recognised pinned release; reconcile manually")
        old_manifest=json.load(open(old_release/"install-manifest.json",encoding="utf-8"))
        old_digest=hashlib.sha256(old_exec.read_bytes()).hexdigest()
        if (old_manifest.get("source_commit")!=old_release.name or
                old_manifest.get("conversation_workflows_sha256")!=old_digest or
                existing.get("executable_sha256")!=old_digest):
            raise SystemExit("existing workflow identity differs; reconcile manually")
    ops=dict(ops)
    ops["conversation-workflows"]={
        "executable":str(executable),
        "executable_sha256":hashlib.sha256(executable.read_bytes()).hexdigest(),
        "permitted_roots":[str(root)],
        "permitted_actions":actions,
    }
    cfg["trusted_operations"]=ops
    # Only filesystem capacity and fixed local health reads are preapproved.
    # Git-derived inspections and source execution retain native approval.
    cfg["preapproved_conversation_inspection"]=True
    # The model descriptor is inert until a separate private native-reviewed
    # profile exists. Upgrade only the previously pinned helper identity;
    # the operator profile remains outside the immutable release config.
    model=Path(install_dir)/"local_model.py"
    if model.is_symlink() or not model.is_file() or model.resolve().is_relative_to(root):
        raise SystemExit("invalid installed local-model helper")
    old_model=ops.get("local-model")
    if old_model is not None:
        if (not isinstance(old_model,dict) or
                old_model.get("permitted_roots")!=[str(root)] or
                old_model.get("permitted_actions")!=["status","generate"] or
                type(cfg.get("local_model_profile_schema")) is not int or
                cfg["local_model_profile_schema"]!=1):
            raise SystemExit("conflicting local-model descriptor; reconcile independently")
        old_exec=Path(old_model.get("executable",""))
        old_release=old_exec.parent
        release_parent=Path.home()/".local/share/local-executor-bridge-releases"
        if (old_exec.name!="local_model.py" or old_release.parent!=release_parent or
                len(old_release.name)!=40 or any(c not in "0123456789abcdef" for c in old_release.name)
                or old_exec.resolve()!=old_exec or not old_exec.is_file() or
                old_exec.is_relative_to(root) or old_exec.stat().st_size>1024*1024):
            raise SystemExit("existing local-model helper is not a pinned release")
        old_manifest=json.load(open(old_release/"install-manifest.json",encoding="utf-8"))
        old_digest=hashlib.sha256(old_exec.read_bytes()).hexdigest()
        if (old_manifest.get("source_commit")!=old_release.name or
                old_manifest.get("local_model_sha256")!=old_digest or
                old_model.get("executable_sha256")!=old_digest):
            raise SystemExit("existing local-model helper identity changed")
    elif "local_model_profile_schema" in cfg:
        raise SystemExit("orphaned model profile schema; reconcile independently")
    ops["local-model"]={
        "executable":str(model),
        "executable_sha256":hashlib.sha256(model.read_bytes()).hexdigest(),
        "permitted_roots":[str(root)],
        "permitted_actions":["status","generate"],
    }
    cfg["trusted_operations"]=ops
    cfg["local_model_profile_schema"]=1
# An opt-in operator-owned, host-pinned SSH policy may register a fixed,
# no-arbitrary-command remote status helper. No host or command is chosen by
# the agent's request.
ssh_dir=os.environ.get("REGISTER_PINNED_SSH_POLICY_DIR")
if ssh_dir:
    import importlib.util
    directory=Path(ssh_dir)
    executable=Path(install_dir)/"ssh_pinned_helper.py"
    if not directory.is_absolute() or directory.is_symlink():
        raise SystemExit("SSH policy directory must be absolute and non-symlinked")
    root=Path(allowed).resolve()
    for item in (directory.resolve(),executable.resolve()):
        try:
            item.relative_to(root)
        except ValueError:
            pass
        else:
            raise SystemExit("refusing agent-writable SSH capability")
    if executable.is_symlink() or not executable.is_file():
        raise SystemExit("pinned SSH helper unavailable")
    module=importlib.util.spec_from_file_location("pinned_ssh_helper",str(executable))
    helper=importlib.util.module_from_spec(module)
    module.loader.exec_module(helper)
    policy=json.loads((directory/"ssh-policy.json").read_text(encoding="utf-8"))
    commands=policy.get("commands",{})
    if not isinstance(commands,dict):
        raise SystemExit("invalid pinned SSH command map")
    registered_actions=["status","identity",*sorted(commands)]
    for action in registered_actions:
        helper.load_policy(directory,action)
    ssh_identity=Path(json.loads((directory/"ssh-policy.json").read_text(encoding="utf-8"))["identity_file"])
    try:
        ssh_identity.resolve().relative_to(root)
    except ValueError:
        pass
    else:
        raise SystemExit("refusing agent-writable SSH private identity")
    ops=cfg.get("trusted_operations",{})
    if not isinstance(ops,dict) or "ssh-pinned-readonly" in ops:
        raise SystemExit("existing or malformed SSH trusted helper registration")
    ops=dict(ops)
    ops["ssh-pinned-readonly"]={
        "executable":str(executable),
        "executable_sha256":hashlib.sha256(executable.read_bytes()).hexdigest(),
        "permitted_roots":[str(directory)],
        "permitted_actions":registered_actions,
    }
    cfg["trusted_operations"]=ops
    cfg["preapproved_pinned_ssh_readonly"]=True
    cfg["pinned_ssh_policy_sha256"]=hashlib.sha256((directory/"ssh-policy.json").read_bytes()).hexdigest()
    cfg["pinned_ssh_known_hosts_sha256"]=hashlib.sha256((directory/"known_hosts").read_bytes()).hexdigest()
    if ssh_identity.stat().st_size > 131072:
        raise SystemExit("SSH private identity too large to pin safely")
    cfg["pinned_ssh_identity_sha256"]=hashlib.sha256(ssh_identity.read_bytes()).hexdigest()
with open(path,'w',encoding='utf-8') as f: json.dump(cfg,f,indent=2,sort_keys=True); f.write('\n')
PY
chmod 600 "$CONFIG_DIR/config.json"

APP_BUNDLE="$INSTALL_DIR/Local Executor Approval.app"
DEVELOPER_DIR_VALUE="${DEVELOPER_DIR:-$(/usr/bin/xcode-select -p 2>/dev/null || true)}"
DIRECT_SWIFTC="$DEVELOPER_DIR_VALUE/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc"
if [ -x "$DIRECT_SWIFTC" ]; then SWIFTC_BIN="$DIRECT_SWIFTC"; else SWIFTC_BIN="$(command -v swiftc)" || fail "swiftc is required to build the native approval menu-bar app"; fi
SWIFT_SDK="$DEVELOPER_DIR_VALUE/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk"
[ -d "$SWIFT_SDK" ] || fail "macOS SDK is required to build the native approval menu-bar app: $SWIFT_SDK"
mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"
install -m 644 "$SCRIPT_DIR/assets/bridge-menubar.png" "$APP_BUNDLE/Contents/Resources/bridge-menubar.png"
APPROVAL_ROOT="$STATE_DIR/approvals"
python3 - "$APP_BUNDLE/Contents/Info.plist" "$APPROVAL_ROOT" "$INSTALL_DIR/approval_helper.py" "$PYTHON_BIN" "$LABEL" "$BRIDGE_VERSION" "$SOURCE_COMMIT" "$SOURCE_UPDATED_AT" <<'PYAPPPLIST'
import datetime,hashlib,plistlib,re,sys
path,approval_root,helper_path,python_path,label,version,source_commit,source_updated_at=sys.argv[1:]
if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)*',version) or not re.fullmatch(r'[0-9a-f]{40}',source_commit):
    raise SystemExit('invalid bridge version or source build')
try:
    source_updated_at=datetime.datetime.fromisoformat(source_updated_at)
    if source_updated_at.tzinfo is None:
        raise ValueError('source date requires timezone')
except ValueError as exc:
    raise SystemExit('invalid source commit update date') from exc
source_updated_at=source_updated_at.astimezone(datetime.timezone.utc).isoformat().replace('+00:00','Z')
# Each installed LaunchAgent must have a distinct native approval app identity.
# Otherwise Launch Services can activate an older staging app for production.
bundle_id='net.laurenzo.local-executor-approval.'+hashlib.sha256(label.encode('utf-8')).hexdigest()[:16]
obj={'CFBundleIdentifier':bundle_id,'CFBundleName':'Local Executor Bridge','CFBundleDisplayName':'Local Executor Bridge','CFBundlePackageType':'APPL','CFBundleExecutable':'local-executor-approval','CFBundleVersion':version,'CFBundleShortVersionString':version if '.' in version else version+'.0','BridgeVersion':version,'BridgeSourceCommit':source_commit,'BridgeSourceUpdatedAt':source_updated_at,'BridgeMenuSchema':1,'LSUIElement':True,'NSHighResolutionCapable':True,'ApprovalRoot':approval_root,'ApprovalHelperPath':helper_path,'ApprovalPythonPath':python_path,'ApprovalInstanceLabel':label}
with open(path,'wb') as f: plistlib.dump(obj,f,fmt=plistlib.FMT_XML,sort_keys=True)
PYAPPPLIST
"$SWIFTC_BIN" -sdk "$SWIFT_SDK" "$SCRIPT_DIR/approval_gui.swift" -framework AppKit -framework Foundation -framework CryptoKit -o "$APP_BUNDLE/Contents/MacOS/local-executor-approval"
chmod 700 "$APP_BUNDLE/Contents/MacOS/local-executor-approval"

# A separate local operator app, never a second daemon or mailbox consumer.
# It is staged inertly beside the release and is launched only by the operator.
MAINTENANCE_BUNDLE="$INSTALL_DIR/Local Executor Maintenance.app"
mkdir -p "$MAINTENANCE_BUNDLE/Contents/MacOS"
python3 - "$MAINTENANCE_BUNDLE/Contents/Info.plist" "$PYTHON_BIN" \
  "$INSTALL_DIR/v6_consolidate.py" "$INSTALL_DIR/operator_stage.py" "$INSTALL_DIR/operator_quiescence.py" "$INSTALL_DIR/conversation_workflows.py" "$INSTALL_DIR/workspace.py" "$STATE_DIR" "$ALLOWED_ROOT" "$BRIDGE_VERSION" "$SOURCE_COMMIT" <<'PYMAINTENANCE'
import os,plistlib,sys
path,python,controller,stage,quiescence,workflow,workspace,state,allowed,version,commit=sys.argv[1:]
obj={
 'CFBundleIdentifier':'net.laurenzo.local-executor-maintenance.'+commit,
 'MaintenanceSourceCommit':commit,
 'CFBundleName':'Local Executor Maintenance',
 'CFBundleDisplayName':'Local Executor Maintenance',
 'CFBundlePackageType':'APPL',
 'CFBundleExecutable':'local-executor-maintenance',
 'CFBundleVersion':version.split('.')[0],
 'CFBundleShortVersionString':version if '.' in version else version+'.0',
 'NSHighResolutionCapable':True,
 'MaintenancePythonPath':os.path.realpath(python),
 'MaintenanceControllerPath':controller,
 'MaintenanceStagePath':stage,
 'MaintenanceQuiescencePath':quiescence,
 'MaintenanceWorkflowPath':workflow,
 'MaintenanceWorkspacePath':workspace,
 'MaintenanceStateDir':state,
 'MaintenanceAllowedRoot':allowed
}
with open(path,'wb') as output: plistlib.dump(obj,output,sort_keys=True)
PYMAINTENANCE
"$SWIFTC_BIN" -sdk "$SWIFT_SDK" "$SCRIPT_DIR/maintenance_app.swift" \
  -framework AppKit -framework Foundation \
  -o "$MAINTENANCE_BUNDLE/Contents/MacOS/local-executor-maintenance"
chmod 700 "$MAINTENANCE_BUNDLE/Contents/MacOS/local-executor-maintenance"



# Inert, fixed local Terminal handoff. No job ID, repository, consent or
# service-management argument can be supplied by the app or the mailbox.
python3 - "$INSTALL_DIR/Retire One Workspace.command" "$PYTHON_BIN" "$INSTALL_DIR/operator_retirement.py" "$HOME" <<'PYRETIRE'
import os,shlex,sys
dest,python,script,home=sys.argv[1:]
launcher="import runpy,sys; from pathlib import Path; sys.path.insert(0,str(Path(sys.argv[1]).parent)); sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0],run_name='__main__')"
argv=["/usr/bin/env","-i","HOME="+home,"PATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",os.path.realpath(python),"-I","-S","-B","-c",launcher,script]
header='''#!/bin/bash -p
set -e
umask 077
if [[ ! -t 0 || ! -t 1 || -n "$CHATGPT_SHELL_BRIDGE_REQUEST_ID" || -n "$LOCAL_EXECUTOR_CALLER_BRIDGE_INSTANCE_ID" || -n "$_LOCAL_EXECUTOR_NESTED_VALIDATION" || "$#" -ne 0 ]]; then
  echo "HOLD: independent operator Terminal only; no arguments or mailbox execution." >&2
  exit 3
fi
'''
fd=os.open(dest,os.O_CREAT|os.O_EXCL|os.O_WRONLY|getattr(os,"O_NOFOLLOW",0),0o700)
with os.fdopen(fd,"w") as out:
    out.write(header+"exec "+shlex.join(argv)+"\n")
    out.flush(); os.fsync(out.fileno())
PYRETIRE


PATH_VALUE="$(dirname "$RCLONE_BIN"):$(dirname "$PYTHON_BIN"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
python3 - "$PLIST" "$LABEL" "$PYTHON_BIN" "$INSTALL_DIR/bridge.py" "$CONFIG_DIR/config.json" "$PATH_VALUE" "$STATE_DIR" "$HOME" <<'PY'
import plistlib,sys
plist,label,python,bridge,config,path_value,state,home=sys.argv[1:]
obj={'Label':label,'ProgramArguments':[python,bridge,'daemon','--config',config],
'EnvironmentVariables':{'PATH':path_value,'HOME':home,'LOCAL_EXECUTOR_BRIDGE_STATE_DIR':state,'CHATGPT_SHELL_BRIDGE_STATE_DIR':state},'RunAtLoad':True,'KeepAlive':True,'Umask':0o077,
'StandardOutPath':state+'/stdout.log','StandardErrorPath':state+'/stderr.log'}
with open(plist,'wb') as f: plistlib.dump(obj,f,fmt=plistlib.FMT_XML,sort_keys=True)
PY
chmod 600 "$PLIST"

python3 - "$INSTALL_DIR/install-manifest.json" "$CONFIG_DIR/config.json" "$PLIST" "$APP_BUNDLE/Contents/Info.plist" "$APP_BUNDLE/Contents/MacOS/local-executor-approval" "$PYTHON_BIN" "$BRIDGE_VERSION" <<'PYGENERATED'
import hashlib,json,os,sys,tempfile
manifest_path,config_path,plist_path,app_info_path,app_exec_path,python,version=sys.argv[1:]
def sha256(path):
    with open(path,'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()
with open(manifest_path,encoding='utf-8') as f:
    manifest=json.load(f)
manifest.update({
    'bridge_version':version,
    'config_sha256':sha256(config_path),
    'launchagent_plist_sha256':sha256(plist_path),
    'approval_app_info_sha256':sha256(app_info_path),
    'approval_app_executable_sha256':sha256(app_exec_path),
})
install_dir=os.path.dirname(manifest_path)
manifest.update({
    'workspace_retirement_sha256':sha256(os.path.join(install_dir,'workspace_retirement.py')),
    'conversation_workflows_sha256':sha256(os.path.join(install_dir,'conversation_workflows.py')),
    'local_model_sha256':sha256(os.path.join(install_dir,'local_model.py')),
    'project_model_protocol_sha256':sha256(os.path.join(install_dir,'project_model_protocol.py')),
    'project_model_profiles_sha256':sha256(os.path.join(install_dir,'project_model_profiles.py')),
    'project_model_broker_sha256':sha256(os.path.join(install_dir,'project_model_broker.py')),
    **{name.replace('.','_')+'_sha256': sha256(os.path.join(install_dir,name)) for name in (
      'application_modules.py', 'module_catalog.py', 'module_permissions.py', 'application_module_profiles.py', 'application_module_native.py',
      'application_module_dispatch.py', 'browser_visual.py',
      'browser_visual_worker.mjs', 'blender_inspection.py',
      'blender_edit.py', 'mail_fixture.py'
    )},
    'v6_consolidate_sha256':sha256(os.path.join(install_dir,'v6_consolidate.py')),
    'operator_stage_sha256':sha256(os.path.join(install_dir,'operator_stage.py')),
    'operator_quiescence_sha256':sha256(os.path.join(install_dir,'operator_quiescence.py')),
    'operator_retirement_sha256':sha256(os.path.join(install_dir,'operator_retirement.py')),
    'retirement_launcher_sha256':sha256(os.path.join(install_dir,'Retire One Workspace.command')),
    'maintenance_python_path':os.path.realpath(python),
    'maintenance_python_sha256':sha256(os.path.realpath(python)),
    'maintenance_app_info_sha256':sha256(os.path.join(install_dir,'Local Executor Maintenance.app/Contents/Info.plist')),
    'maintenance_app_executable_sha256':sha256(os.path.join(install_dir,'Local Executor Maintenance.app/Contents/MacOS/local-executor-maintenance')),
})
parent=os.path.dirname(manifest_path)
fd,tmp=tempfile.mkstemp(prefix='.install-manifest.',dir=parent)
try:
    with os.fdopen(fd,'w',encoding='utf-8') as f:
        json.dump(manifest,f,indent=2,sort_keys=True); f.write(chr(10)); f.flush(); os.fsync(f.fileno())
    os.chmod(tmp,0o600)
    os.replace(tmp,manifest_path)
finally:
    if os.path.exists(tmp): os.unlink(tmp)
PYGENERATED

if [ "$STAGE_ONLY" -eq 1 ]; then
  echo "SHELL_BRIDGE_STAGED=1"
  echo "ROOT_ID:   $ROOT_ID"
  echo "REQUESTS:  $REQUESTS_ID"
  echo "RESULTS:   $RESULTS_ID"
  echo "CONFIG:    $CONFIG_DIR/config.json"
  echo "WORKSPACE: $INSTALL_DIR/workspace.py"
  echo "LABEL:     $LABEL"
  exit 0
fi

# Never start v6 beside an active v5 daemon when both point at the same mailbox.
# Same-mailbox upgrades must be staged, then switched out-of-band with cutover.sh.
LEGACY_SHELL_CONFIG="$HOME/.config/chatgpt-shell-bridge/config.json"
if [ -f "$LEGACY_SHELL_CONFIG" ] && launchctl print "gui/${UID_NOW}/${OLD_LABEL_1}" >/dev/null 2>&1; then
  LEGACY_ROOT_ID="$(python3 - "$LEGACY_SHELL_CONFIG" <<'PYLEGACY'
import json,sys
try: c=json.load(open(sys.argv[1],encoding='utf-8'))
except Exception: c={}
v=c.get('drive_root_folder_id','')
print(v if isinstance(v,str) else '')
PYLEGACY
)"
  if [ -n "$LEGACY_ROOT_ID" ] && [ "$LEGACY_ROOT_ID" = "$ROOT_ID" ]; then
    fail "active v5 uses this same mailbox; run install.sh --stage-only, then run cutover.sh out-of-band"
  fi
fi
# Close the read-to-write race: check loaded owner identity again immediately
# before launchctl changes. A failed check leaves only a staged candidate.
verify_unclaimed_target_mailbox ||
  fail "new or changed loaded mailbox owner; activation forbidden"

# v6 never retires the old service before the new service passes its smoke test.
launchctl bootout "gui/${UID_NOW}" "$PLIST" >/dev/null 2>&1 || true
launchctl bootstrap "gui/${UID_NOW}" "$PLIST"
STARTED_AGENT=1
launchctl kickstart -k "gui/${UID_NOW}/${LABEL}"
sleep 1
launchctl print "gui/${UID_NOW}/${LABEL}" >/dev/null 2>&1 || { echo "ERROR: LaunchAgent did not start" >&2; exit 1; }

python3 "$INSTALL_DIR/bridge.py" doctor --config "$CONFIG_DIR/config.json" >/dev/null || { echo "ERROR: doctor failed" >&2; exit 1; }
RID="install-smoke-$(date +%Y%m%d%H%M%S)-$$"
TMP_REQ="$(mktemp)"; RESULT_TMP="$(mktemp)"
python3 - "$TMP_REQ" "$RID" "$ALLOWED_ROOT" <<'PY'
import json,sys
path,rid,root=sys.argv[1:]
json.dump({'protocol':1,'id':rid,'cwd':root,'explanation':'Verify the newly installed Shell Bridge can execute a harmless repository smoke test.','command':"printf 'SHELL_BRIDGE_OK\\n'; git --version; pwd",'timeout_seconds':30},open(path,'w'),separators=(',',':'),sort_keys=True)
PY
"${R[@]}" copyto "$TMP_REQ" "${REMOTE}requests/${RID}.json"
FOUND=0
for ((i=0;i<SMOKE_ATTEMPTS;i++)); do
  if "${R[@]}" copyto "${REMOTE}results/${RID}.json" "$RESULT_TMP" >/dev/null 2>&1; then FOUND=1; break; fi
  sleep "$SMOKE_SLEEP"
done
[ "$FOUND" -eq 1 ] || { echo "ERROR: end-to-end smoke test produced no result" >&2; exit 1; }
python3 - "$RESULT_TMP" <<'PY'
import json,sys
r=json.load(open(sys.argv[1]))
if r.get('status')!='completed' or r.get('exit_code')!=0 or 'SHELL_BRIDGE_OK' not in r.get('stdout_text',''):
 print(json.dumps(r,indent=2)); raise SystemExit('ERROR: smoke test failed')
print('SHELL_BRIDGE_INSTALLED=1')
PY
"${R[@]}" deletefile "${REMOTE}results/${RID}.json" >/dev/null 2>&1 || true
STARTED_AGENT=0

echo "ROOT_ID:   $ROOT_ID"
echo "REQUESTS:  $REQUESTS_ID"
echo "RESULTS:   $RESULTS_ID"
echo "CONFIG:    $CONFIG_DIR/config.json"
echo "WORKSPACE: $INSTALL_DIR/workspace.py"
