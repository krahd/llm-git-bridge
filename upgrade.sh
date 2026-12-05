#!/bin/bash -p
# Independent operator entrypoint. Run after git pull --ff-only.
set -eu
umask 077
export PATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin
hold() { printf 'HOLD: %s\n' "$*" >&2; exit 3; }
[[ $# -eq 0 ]] || hold "No arguments required."
[[ "$(/usr/bin/uname -s)" == Darwin && -t 0 && -t 1 ]] || hold "Run locally in a Mac Terminal."
[[ -z "${CHATGPT_SHELL_BRIDGE_REQUEST_ID:-}${LOCAL_EXECUTOR_CALLER_BRIDGE_INSTANCE_ID:-}${LOCAL_EXECUTOR_CALLER_STATE_DIR:-}${LOCAL_EXECUTOR_CALLER_DRIVE_ROOT_FOLDER_ID:-}${_LOCAL_EXECUTOR_NESTED_VALIDATION:-}" ]] || hold "Mailbox execution prohibited."
cd -- "$(/usr/bin/dirname -- "${BASH_SOURCE[0]}")" || hold "Cannot locate checkout."
g() {
  /usr/bin/env -i HOME="$HOME" PATH="$PATH" GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_OPTIONAL_LOCKS=0     /usr/bin/git -c core.hooksPath=/dev/null -c core.fsmonitor=false "$@"
}
branch="$(g branch --show-current)" || hold "Cannot inspect branch."
[[ "$branch" == main ]] || hold "Use the main checkout."
status="$(g status --porcelain=v1 --untracked-files=no)" || hold "Cannot inspect checkout."
[[ -z "$status" ]] || hold "Tracked changes present; preserve them before upgrading."
case "$(g remote get-url origin)" in
  https://github.com/krahd/llm-git-bridge|https://github.com/krahd/llm-git-bridge.git|git@github.com:krahd/llm-git-bridge.git) ;;
  *) hold "Unexpected origin." ;;
esac
commit="$(g rev-parse HEAD)" || hold "Cannot identify checkout."
python=""
for candidate in /usr/local/bin/python3 /opt/homebrew/bin/python3 /usr/bin/python3; do
  if [[ -x "$candidate" ]] && /usr/bin/env -i PATH="$PATH" "$candidate" -I -S -B -c 'import sys; sys.exit(sys.version_info < (3,11))'; then
    python="$candidate"; break
  fi
done
[[ -n "$python" ]] || hold "Python 3.11+ required."
command -v rclone >/dev/null || hold "rclone required."
sdk_root="$(/usr/bin/env -i PATH=/usr/bin:/bin /usr/bin/xcode-select -p)" || hold "Select full Xcode."
[[ -d "$sdk_root/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk" ]] || hold "Select full Xcode with macOS SDK."
exec /usr/bin/env -i HOME="$HOME" PATH="$PATH" "$python" -I -S -B -c '
# BEGIN UPGRADE PYTHON
import hashlib,json,os,pwd,re,subprocess,sys
from pathlib import Path

API = "https://api.github.com/repos/krahd/llm-git-bridge"
REQUIRED_JOBS = {"bridge-v6-regressions", "core-repository-regressions", "maintenance-bootstrap-artifact",
                 "deployment-rehearsal (3.11)", "deployment-rehearsal (3.13)"}

class Hold(RuntimeError):
    pass

def need(ok, message):
    if not ok:
        raise Hold(message)

def get(path):
    # Use macOS curl and its trust store, not Python framework CA installation.
    # No personal curl config, credentials, redirects or insecure TLS fallback.
    data = subprocess.check_output([
        "/usr/bin/curl", "-q", "--fail", "--silent", "--show-error",
        "--proto", "=https", "--connect-timeout", "10", "--max-time", "30",
        "--max-filesize", "2000000", "-H", "Accept: application/vnd.github+json",
        API + path
    ], timeout=35)
    need(len(data) <= 2000000, "GitHub response exceeded limit.")
    return json.loads(data)

def qualified(commit, fetch=get):
    need(re.fullmatch(r"[0-9a-f]{40}", commit), "Invalid Git commit.")
    need(fetch("/git/ref/heads/main")["object"]["sha"] == commit,
         "Checkout differs from canonical main; git pull --ff-only first.")
    runs = fetch("/actions/workflows/bridge-v6-qualification.yml/runs?event=push&head_sha="+commit+"&per_page=10")["workflow_runs"]
    exact = [r for r in runs if r.get("head_sha") == commit and
             r.get("head_branch") == "main" and r.get("event") == "push"]
    need(bool(exact), "No exact-main release CI.")
    run = max(exact, key=lambda r: r.get("id", 0))
    rid, attempt = run.get("id"), run.get("run_attempt")
    need(type(rid) is int and rid > 0 and type(attempt) is int and attempt > 0
         and run.get("status") == "completed" and run.get("conclusion") == "success",
         "Latest exact-main release CI has not passed.")
    jobs = fetch("/actions/runs/"+str(rid)+"/attempts/"+str(attempt)+"/jobs?per_page=100")["jobs"]
    for name in REQUIRED_JOBS:
        matches = [j for j in jobs if j.get("name") == name]
        need(len(matches) == 1 and matches[0].get("status") == "completed"
             and matches[0].get("conclusion") == "success",
             "Required release job not verified: "+name)
    need(fetch("/git/ref/heads/main")["object"]["sha"] == commit,
         "Canonical main changed during release CI review.")


def verified_bootstrap(commit, fetch=get):
    entry = fetch("/contents/shell_bridge/operator_bootstrap.py?ref="+commit)
    need(entry.get("type") == "file" and entry.get("path") == "shell_bridge/operator_bootstrap.py",
         "Unexpected bootstrap file identity.")
    blob = entry["sha"]
    raw = subprocess.check_output([
        "/usr/bin/git", "cat-file", "blob", commit+":shell_bridge/operator_bootstrap.py"
    ], timeout=15, env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home()),
                        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
    need(hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest() == blob,
         "Bootstrap blob does not match canonical GitHub.")
    return compile(raw, "operator_bootstrap.py", "exec")

def main(commit):
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    need(re.fullmatch(r"[0-9a-f]{40}", commit), "Invalid Git commit.")
    for path in (home / ".local/share/local-executor-bridge-releases" / commit,
                 home / ".config/local-executor-bridge-releases" / commit):
        need(not path.exists() and not path.is_symlink(),
             "Release already exists; inspect staged state before retrying: "+str(path))
    print("Checking canonical release and CI qualification...", flush=True)
    qualified(commit)
    code = verified_bootstrap(commit)
    ns = {"__name__": "operator_bootstrap"}
    exec(code, ns)
    try:
        ns["execute"](commit)
    except ns["Hold"] as exc:
        raise Hold(str(exc)) from exc

if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (Hold, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print("HOLD: "+str(exc), file=sys.stderr)
        sys.exit(3)
# END UPGRADE PYTHON
' "$commit"
