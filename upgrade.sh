#!/bin/bash -p
# Independent operator entrypoint. Run after git pull --ff-only.
set -eu
umask 077
export PATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin
hold() { printf 'HOLD: %s\n' "$*" >&2; exit 3; }
[[ "$(/usr/bin/uname -s)" == Darwin && -t 0 && -t 1 ]] || hold "Run locally in a Mac Terminal."
[[ -z "${CHATGPT_SHELL_BRIDGE_REQUEST_ID:-}${LOCAL_EXECUTOR_CALLER_BRIDGE_INSTANCE_ID:-}${_LOCAL_EXECUTOR_NESTED_VALIDATION:-}" ]] || hold "Mailbox execution prohibited."
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
g() { /usr/bin/git "$@"; }
[[ "$(g branch --show-current)" == main ]] || hold "Use the main checkout."
[[ -z "$(g status --porcelain=v1 --untracked-files=no)" ]] || hold "Tracked changes present; preserve them before upgrading."
case "$(g remote get-url origin)" in
  https://github.com/krahd/llm-git-bridge|https://github.com/krahd/llm-git-bridge.git|git@github.com:krahd/llm-git-bridge.git) ;;
  *) hold "Unexpected origin." ;;
esac
commit="$(g rev-parse HEAD)"
python=""
for candidate in /usr/local/bin/python3 /opt/homebrew/bin/python3 /usr/bin/python3; do
  if [[ -x "$candidate" ]] && "$candidate" -I -S -B -c 'import sys; sys.exit(sys.version_info < (3,11))'; then
    python="$candidate"; break
  fi
done
[[ -n "$python" ]] || hold "Python 3.11+ required."
command -v rclone >/dev/null || hold "rclone required."
sdk_root="$(/usr/bin/xcode-select -p)"
[[ -d "$sdk_root/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk" ]] || hold "Select full Xcode with macOS SDK."
for p in "$HOME/.local/share/local-executor-bridge-releases/$commit" "$HOME/.config/local-executor-bridge-releases/$commit"; do
  [[ ! -e "$p" && ! -L "$p" ]] || hold "Release already exists; inspect staged state before retrying: $p"
done
exec /usr/bin/env -i HOME="$HOME" PATH="$PATH" "$python" -I -S -B -c '
import hashlib,json,re,subprocess,sys,urllib.request
commit=sys.argv[1]
def hold(message):
    raise SystemExit("HOLD: "+message)
if not re.fullmatch(r"[0-9a-f]{40}",commit):
    hold("Invalid Git commit.")
api="https://api.github.com/repos/krahd/llm-git-bridge"
def get(path):
    request=urllib.request.Request(api+path,headers={"Accept":"application/vnd.github+json","User-Agent":"llm-git-bridge-upgrade"})
    with urllib.request.urlopen(request,timeout=30) as response:
        data=response.read(2_000_001)
    if len(data)>2_000_000:
        hold("GitHub response exceeded limit.")
    return json.loads(data)
if get("/git/ref/heads/main")["object"]["sha"] != commit:
    hold("Checkout differs from canonical main; git pull --ff-only first.")
runs=get("/actions/workflows/bridge-v6-qualification.yml/runs?event=push&head_sha="+commit+"&per_page=10")["workflow_runs"]
if not any(r.get("head_sha")==commit and r.get("head_branch")=="main" and r.get("event")=="push" and r.get("conclusion")=="success" for r in runs):
    hold("Exact main commit has not passed release CI.")
blob=get("/contents/shell_bridge/operator_bootstrap.py?ref="+commit)["sha"]
raw=subprocess.check_output(["/usr/bin/git","cat-file","blob",commit+":shell_bridge/operator_bootstrap.py"],timeout=15)
if hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()!=blob:
    hold("Bootstrap blob does not match canonical GitHub.")
ns={"__name__":"operator_bootstrap"}
exec(compile(raw,"operator_bootstrap.py","exec"),ns)
ns["execute"](commit)
' "$commit"
