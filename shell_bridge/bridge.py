#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
from contextlib import ExitStack
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from trusted_operations import registered_operation_from_config, TrustedOperationPolicyError
from ssh_pinned_helper import load_policy as load_pinned_ssh_policy, SSHPolicyError

PROTOCOL = 1
VERSION = "6.1"
DEFAULT_MAX_TIMEOUT = 300
DEFAULT_POLL_SECONDS = 2.0
DEFAULT_RCLONE_TIMEOUT = 30
DEFAULT_HEALTH_SECONDS = 60.0
DEFAULT_SHELL = "/bin/zsh" if Path("/bin/zsh").exists() else "/bin/bash"
DEFAULT_MAX_REQUEST_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_COMMAND_BYTES = 256 * 1024
DEFAULT_MAX_STDIN_BYTES = 1024 * 1024
DEFAULT_MAX_OUTPUT_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_ACTIVE_CAP = 32
DEFAULT_OPERATOR_CONFIRMATION_TIMEOUT = 300
DEFAULT_WAKE_GRACE_SECONDS = 3600.0
PRODUCT_NAME = "Local Executor Bridge"
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
DEFAULT_CAFFEINATE = Path("/usr/bin/caffeinate")
WRITE_SCOPES = {"auto", "read_only", "repository", "system"}
WORKSPACE_COORDINATOR = Path(__file__).resolve().with_name("workspace.py")
ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z")

PROHIBITED_COMMAND_RULES = (
    (
        "public_repository_create",
        re.compile(r"(?im)(?<![\w-])gh\s+repo\s+create\b(?:(?!--private\b)[^\n;])*(?:--public\b|$)"),
    ),
    (
        "public_repository_visibility",
        re.compile(r"(?im)(?<![\w-])gh\s+repo\s+edit\b[^\n;]*--visibility(?:=|\s+)public\b"),
    ),
    (
        "public_repository_api",
        re.compile(r"(?im)(?<![\w-])gh\s+api\b[^\n;]*(?:visibility(?:=|\s+|[\"']\s*:\s*[\"'])public|private(?:=|\s+|[\"']\s*:\s*)false)"),
    ),
)


HIGH_IMPACT_COMMAND_RULES = (
    (
        "github_repository_control_plane",
        re.compile(r"(?im)(?<![\w-])gh\s+repo\s+(?:create|delete|rename|archive|unarchive|edit)\b"),
    ),
    (
        "github_api_mutation",
        re.compile(r"(?im)(?<![\w-])gh\s+api\b[^\n;]*(?:(?:-X|--method(?:=|\s+))\s*(?:POST|PUT|PATCH|DELETE))\b"),
    ),
    (
        "github_content_control_plane",
        re.compile(
            r"(?im)(?<![\w-])gh\s+(?:"
            r"issue\s+(?:create|close|delete|edit|reopen|transfer|comment|lock|unlock|pin|unpin)|"
            r"pr\s+(?:create|close|edit|merge|ready|reopen|review|comment|lock|unlock)|"
            r"release\s+(?:create|delete|edit|upload|delete-asset)|"
            r"workflow\s+(?:run|enable|disable)|"
            r"secret\s+(?:set|delete)|variable\s+(?:set|delete)|"
            r"gist\s+(?:create|delete|edit)"
            r")\b"
        ),
    ),
    (
        "http_mutation",
        re.compile(
            r"(?im)(?<![\w-])(?:"
            r"curl\b[^\n;]*(?:(?:-X\s*(?:POST|PUT|PATCH|DELETE)\b)|(?:--request(?:=|\s+)(?:POST|PUT|PATCH|DELETE)\b)|(?:\s-(?:d|F|T)(?:\s|[^A-Za-z]))|(?:--(?:data(?:-[\w-]+)?|form(?:-string)?|upload-file)(?:=|\s+)))|"
            r"wget\b[^\n;]*(?:(?:--method(?:=|\s+)(?:POST|PUT|PATCH|DELETE)\b)|(?:--post-(?:data|file)(?:=|\s+)))"
            r")"
        ),
    ),
    (
        "remote_shell_or_copy",
        re.compile(r"(?im)(?:^|[;&|]\s*|\n)\s*(?:ssh|scp|sftp|rsync)\b"),
    ),
    (
        "git_destructive_push",
        re.compile(r"(?im)(?<![\w-])git\s+push\b[^\n;]*(?:--force(?:-with-lease)?\b|--delete\b|(?:^|\s)-f(?:\s|$))"),
    ),
    (
        "git_destructive_local",
        re.compile(r"(?im)(?<![\w-])git\s+(?:reset\s+--hard\b|clean\s+-[A-Za-z]*f[A-Za-z]*\b)"),
    ),
    (
        "filesystem_recursive_delete",
        re.compile(r"(?im)(?:^|[;&|]\s*|\n)\s*(?:sudo\s+)?rm\s+(?:-[A-Za-z]*r[A-Za-z]*f[A-Za-z]*|-[A-Za-z]*f[A-Za-z]*r[A-Za-z]*)\b"),
    ),
)

NON_REPOSITORY_WRITE_RULES = (
    (
        "filesystem_mutation",
        re.compile(r"(?im)(?:^|[;&|]\s*|\n)\s*(?:sudo\s+)?(?:cp|mv|rm|mkdir|rmdir|touch|chmod|chown|ln|install|tee)\b"),
    ),
    (
        "system_configuration",
        re.compile(r"(?im)(?<![\w-])(?:defaults\s+(?:write|delete|rename|import)|launchctl\s+(?:bootstrap|bootout|kickstart|enable|disable|setenv|unsetenv))\b"),
    ),
    (
        "package_management",
        re.compile(r"(?im)(?<![\w-])(?:brew|pip3?|npm|pnpm|yarn)\s+(?:install|uninstall|upgrade|update|link|unlink|add|remove)\b"),
    ),
)

_TRANSPORT_LOCK = threading.RLock()
_ACTIVE_LOCK = threading.RLock()
_ACTIVE: dict[str, dict] = {}
_SHUTDOWN = threading.Event()
_LOCAL_MODEL_LOCK = threading.Lock()
_MODEL_CONTROL_LOCK = threading.RLock()
_MODEL_LIVE_ATTEMPT = None
_WAKE_LEASE = None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _sync_directory(path: Path) -> None:
    """Make the directory entry for a completed rename durable on POSIX.

    Raising is intentional: an I/O error after a rename leaves an ambiguous
    visible effect. Callers must not advance to external execution/acknowledge
    it as durable on that error.
    """
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_directory_durable(path: Path, *, mode: int = 0o777,
                             sync_existing: bool = True) -> None:
    """Persist a request/operation folder's name before admitting work.

    The bridge creates these folders *before* it calls atomic_write, so
    syncing the marker's containing folder alone would not persist the
    folder's name under requests/ or operations/.
    """
    missing = []
    ancestor = path
    while not ancestor.exists():
        if ancestor == ancestor.parent:
            raise OSError("cannot establish durable directory ancestry")
        missing.append(ancestor)
        ancestor = ancestor.parent
    path.mkdir(mode=mode, parents=True, exist_ok=True)
    for created in reversed(missing):
        _sync_directory(created.parent)
    if sync_existing and not missing:
        # A preexisting directory may have been created by an interrupted
        # prior writer. Do not assume its parent entry was persisted.
        _sync_directory(path.parent)


def atomic_write(path: Path, data: bytes) -> None:
    parent = path.parent
    ensure_directory_durable(parent, sync_existing=False)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        # Rename is atomic, but without syncing directory metadata the
        # STARTED/FINISHED or admission marker can roll back after power loss.
        _sync_directory(parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def atomic_create(path: Path, data: bytes) -> None:
    """Durably create a marker that must never replace an existing one.

    link(2) fails with FileExistsError when the name exists, unlike rename.
    """
    parent = path.parent
    ensure_directory_durable(parent, sync_existing=False)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    _sync_directory(parent)


def load_json_bytes(data: bytes) -> dict:
    # A raw Google Drive upload or Google Docs export may carry the single
    # permitted UTF-8 BOM. Keep the original bytes for request SHA/idempotency,
    # but decode that optional prefix before strict JSON object validation.
    value = json.loads(data.decode("utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("request must be a JSON object")
    return value


def validate_request_name(name: str) -> str:
    if not isinstance(name, str) or not name.endswith(".json"):
        raise ValueError("request filename must be <id>.json")
    rid = name[:-5]
    if rid in {"", ".", ".."} or not ID_RE.fullmatch(rid):
        raise ValueError("invalid request filename/id")
    return rid


def conversation_identity(req):
    proof = req.get('conversation_proof')
    if 'conversation_proof' not in req:
        return None
    if (not isinstance(proof, dict) or set(proof) != {'key', 'signature'} or
            not isinstance(proof['key'], str) or not re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/]{68}', proof['key']) or
            not isinstance(proof['signature'], str) or len(proof['signature']) > 2048):
        raise ValueError('invalid conversation proof')
    payload = {key: value for key, value in req.items() if key != 'conversation_proof'}
    with tempfile.TemporaryDirectory() as folder:
        signers = Path(folder) / 'signers'
        signature = Path(folder) / 'signature'
        signers.write_text('conversation ' + proof['key'] + '\n', encoding='ascii')
        signature.write_text(proof['signature'], encoding='ascii')
        try:
            subprocess.run(['/usr/bin/ssh-keygen', '-Y', 'verify', '-f', str(signers),
                            '-I', 'conversation', '-n', 'bridge-request-v1', '-s', str(signature)],
                           input=json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False).encode(),
                           capture_output=True, timeout=5, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError('conversation signature verification failed') from exc
    return sha256_bytes(proof['key'].encode())


def validate_request(req: dict, request_name: str, allowed_root: Path, max_timeout: int,
                     max_command_bytes: int = DEFAULT_MAX_COMMAND_BYTES,
                     max_stdin_bytes: int = DEFAULT_MAX_STDIN_BYTES) -> dict:
    rid_from_name = validate_request_name(request_name)
    if req.get("protocol") != PROTOCOL:
        raise ValueError("unsupported protocol")
    rid = req.get("id")
    if not isinstance(rid, str) or rid != rid_from_name:
        raise ValueError("request filename must equal <id>.json")
    cwd_raw = req.get("cwd")
    if not isinstance(cwd_raw, str) or not cwd_raw:
        raise ValueError("cwd is required")
    cwd = Path(cwd_raw).expanduser().resolve()
    root = allowed_root.expanduser().resolve()
    try:
        cwd.relative_to(root)
    except ValueError as exc:
        raise ValueError("cwd must resolve under allowed_root") from exc
    if not cwd.is_dir():
        raise ValueError("cwd does not exist or is not a directory")
    trusted = req.get("trusted_operation")
    proposal = req.get("maintenance_proposal")
    model_control = req.get("local_model_control")
    evaluation = req.get("project_model_evaluation")
    binding = req.get("project_model_binding")
    application = req.get("application_module")
    command = req.get("command")
    if binding is not None:
        from project_model_broker import validate_binding
        validate_binding(binding)
        if (type(trusted) is not dict or trusted.get("name") != "local-model"
                or trusted.get("action") != "generate" or evaluation is not None
                or proposal is not None or model_control is not None or application is not None):
            raise ValueError("project binding requires one exact local-model generation")
    if evaluation is not None:
        from project_model_broker import validate_evaluation
        if (proposal is not None or trusted is not None or command is not None
                or model_control is not None or application is not None or "stdin_b64" in req):
            raise ValueError("project evaluation cannot contain executable instructions")
        validate_evaluation(evaluation)
        command = "advance reviewed offline project evaluation"
    elif model_control is not None:
        if proposal is not None or trusted is not None or command is not None or application is not None or "stdin_b64" in req:
            raise ValueError("local-model control cannot contain executable instructions")
        validate_local_model_control(model_control)
        command = "request cancellation of exact local inference"
    elif proposal is not None:
        if trusted is not None or command is not None or application is not None or "stdin_b64" in req:
            raise ValueError("maintenance proposal cannot contain executable instructions")
        validate_maintenance_proposal(proposal)
        command = "advisory bridge update proposal"
    elif application is not None:
        from application_module_profiles import parse_operation
        allowed_fields = {"protocol", "id", "cwd", "explanation",
                          "timeout_seconds", "operation_id", "write_scope",
                          "application_module"}
        if set(req) - allowed_fields:
            raise ValueError("application module request contains unexpected authority fields")
        if trusted is not None or command is not None or "stdin_b64" in req:
            raise ValueError("application module cannot contain executable instructions")
        parse_operation(application)
        command = "dispatch operator-reviewed typed application module"
    elif trusted is not None:
        if command is not None:
            raise ValueError("cannot combine trusted_operation with shell command")
        if isinstance(trusted, dict) and trusted.get("name") == "local-model":
            if (set(trusted) != {"name", "action", "parameters"}
                    or trusted.get("action") not in ("status", "generate")
                    or type(trusted["parameters"]) is not dict
                    or trusted["parameters"].get("action") != trusted["action"]
                    or "stdin_b64" in req):
                raise ValueError("local-model requires typed parameters and no raw stdin")
        elif (not isinstance(trusted, dict) or set(trusted) != {"name", "action"} or
                any(not isinstance(value, str) for value in trusted.values())):
            raise ValueError("trusted_operation must specify only name and action")
        # This is a human-readable descriptor, never interpreted as shell text.
        command = f"trusted-operation {trusted['name']} action {trusted['action']}"
    elif not isinstance(command, str) or not command:
        raise ValueError("command is required" )
    if len(command.encode("utf-8")) > max_command_bytes:
        raise ValueError("command is too large")
    explanation = req.get("explanation")
    if not isinstance(explanation, str) or not explanation.strip():
        raise ValueError("explanation is required and must be a non-empty string")
    explanation = explanation.strip()
    if len(explanation.encode("utf-8")) > 4096:
        raise ValueError("explanation is too large")
    timeout = req.get("timeout_seconds", 60)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1 or timeout > max_timeout:
        raise ValueError(f"timeout_seconds must be an integer in 1..{max_timeout}")
    stdin_b64 = req.get("stdin_b64")
    if stdin_b64 is None:
        stdin = b""
    elif isinstance(stdin_b64, str):
        try:
            stdin = base64.b64decode(stdin_b64, validate=True)
        except Exception as exc:
            raise ValueError("stdin_b64 is not valid base64") from exc
    else:
        raise ValueError("stdin_b64 must be a base64 string")
    if len(stdin) > max_stdin_bytes:
        raise ValueError("stdin is too large")
    write_scope = req.get("write_scope", "auto")
    if (trusted is not None or proposal is not None or model_control is not None or evaluation is not None or application is not None) and (write_scope != "auto" or stdin):
        raise ValueError("trusted operations require auto scope and no arbitrary stdin")
    if write_scope not in WRITE_SCOPES:
        raise ValueError("write_scope must be auto, read_only, repository, or system")
    operation_id = req.get("operation_id")
    if operation_id is not None and (not isinstance(operation_id, str) or not ID_RE.fullmatch(operation_id)):
        raise ValueError("operation_id must be a stable lowercase ASCII identifier")
    if (trusted is not None or proposal is not None or model_control is not None or evaluation is not None or application is not None) and operation_id is None:
        raise ValueError("trusted operations require a durable logical operation_id")
    identity = conversation_identity(req)
    permission_requested = req.get("permission_requested", False)
    if type(permission_requested) is not bool:
        raise ValueError("permission_requested must be a boolean")
    return {
        **({'conversation_key': identity} if identity else {}),
        **({"permission_requested": True} if permission_requested else {}),
        "id": rid, "cwd": cwd, "command": command, "timeout": timeout, "stdin": stdin,
        "write_scope": write_scope, "explanation": explanation, "operation_id": operation_id,
        "trusted_operation": trusted,
        **({"maintenance_proposal": proposal} if proposal is not None else {}),
        **({"local_model_control": model_control} if model_control is not None else {}),
        **({"project_model_evaluation": evaluation} if evaluation is not None else {}),
        **({"project_model_binding": binding} if binding is not None else {}),
        **({"application_module": application} if application is not None else {}),
    }


def prohibited_command_reason(command: str) -> str | None:
    """Return a non-waivable policy reason for commands agents must never execute."""
    for reason, pattern in PROHIBITED_COMMAND_RULES:
        if pattern.search(command):
            return reason
    return None


def high_impact_command_category(command: str) -> str | None:
    # Avoid obvious shell option-splitting omissions in the direct-command
    # classifier. This is a high-impact alert heuristic, NOT a proof that
    # arbitrary shell text is reversible or safe.
    if re.search(
        r"(?im)(?<![\w-])git(?:\s+-C\s+\S+)*\s+(?:reset\b[^\n;|&]*--hard\b|clean\b[^\n;|&]*(?:--force\b|\s-[A-Za-z]*f[A-Za-z]*\b))",
        command,
    ):
        return "git_destructive_local"
    # Git commands that can discard local edits, force-remove modified
    # tracked files, or delete unmerged refs need consequences-specific review.
    # Plain staging/unstaging, checkout of an existing branch, and git status
    # remain approval-free. This is a warning heuristic, not a shell parser.
    for match in re.finditer(
        r"(?im)(?<![\w-])git(?:\s+-C\s+\S+)*\s+(restore|checkout|switch|rm|stash|branch)\b([^\n;|&]*)",
        command,
    ):
        sub, args = match.group(1).lower(), match.group(2)
        if re.search(r"(^|\s)--(?:help|version)\b", args):
            continue
        if sub == "restore":
            # --staged-only changes the index but preserves working files.
            if (re.search(r"(?<!\S)(?:--staged|-S)\b", args)
                    and not re.search(r"(?<!\S)(?:--worktree|-W|--source(?:=|\s))", args)):
                continue
            if args.strip():
                return "git_destructive_local"
        elif sub == "checkout" and re.search(r"(^|\s)(?:--\s+\S|(?:-f|--force|--discard-changes)\b)", args):
            return "git_destructive_local"
        elif sub == "switch" and re.search(r"(^|\s)(?:-f\b|--force\b|--discard-changes\b)", args):
            return "git_destructive_local"
        elif sub == "rm" and re.search(r"(^|\s)(?:--force\b|-[a-zA-Z]*f[a-zA-Z]*\b)", args):
            return "git_destructive_local"
        elif sub == "stash" and re.search(r"^\s+(?:drop|clear)\b", args):
            return "git_destructive_local"
        elif sub == "branch" and re.search(r"(^|\s)-[A-Za-z]*D[A-Za-z]*\b", args):
            return "git_destructive_local"
    if re.search(
        r"(?im)(?:^|[;&|]\s*|\n)\s*(?:sudo\s+)?rm\b[^\n;]*\s+(?:--recursive\b|-[A-Za-z]*[rR][A-Za-z]*\b)",
        command,
    ):
        return "filesystem_recursive_delete"
    # Pure help/version queries are inert; don't fatigue the operator.
    if re.fullmatch(r"(?is)\s*(?:rm|unlink)\s+(?:--help|--version|-h)\s*", command):
        return None
    # Even a single rm/unlink can irreversibly remove an untracked file.
    # Git containment does not make this operation automatically undoable.
    if re.search(
        r"(?im)(?:^|[;&|]\s*|\n)\s*(?:sudo\s+)?(?:rm|unlink)\b",
        command,
    ):
        return "filesystem_delete"
    # Network/control-plane effects cannot be made read-only by a filesystem sandbox.
    # These rules are therefore an additional approval gate, not the primary sandbox.
    for category, pattern in HIGH_IMPACT_COMMAND_RULES:
        if pattern.search(command):
            return category
    return None


def non_repository_write_category(command: str) -> str | None:
    for category, pattern in NON_REPOSITORY_WRITE_RULES:
        if pattern.search(command):
            return category
    return None


def _path_under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _git_repository_write_roots(cwd: Path, allowed_root: Path) -> list[Path] | None:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        cp = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=3, check=False, env=env,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if cp.returncode != 0:
        return None
    lines = [line.strip() for line in cp.stdout.splitlines() if line.strip()]
    if len(lines) != 3:
        return None
    roots: list[Path] = []
    for index, raw in enumerate(lines):
        value = Path(raw).expanduser()
        if not value.is_absolute():
            value = (cwd / value).resolve()
        else:
            value = value.resolve()
        if not _path_under(value, allowed_root):
            return None
        if value not in roots:
            roots.append(value)
    return roots


def _trusted_workspace_coordinator(command: str, allowed_root: Path, state_dir: Path) -> bool:
    """Recognise exactly one workspace.py invocation with no outer-shell control operators.

    The coordinator itself is privileged because it must fetch/push and manage worktrees.
    Remote shell text carried by `workspace exec` is sandboxed *inside* workspace.py.
    """
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>`$()")
        lexer.whitespace_split = True
        tokens = list(lexer)
        if any(token and all(ch in ";&|<>`$()" for ch in token) for token in tokens):
            return False
        argv = shlex.split(command, posix=True)
    except ValueError:
        return False
    if len(argv) < 3 or not Path(argv[0]).name.startswith("python"):
        return False
    try:
        script = Path(argv[1]).expanduser().resolve()
    except OSError:
        return False
    if script != WORKSPACE_COORDINATOR.expanduser().resolve():
        return False
    subcommand = argv[2]
    allowed_subcommands = {"create", "ensure", "exec", "ready", "integrate", "show", "list", "lifecycle", "recover", "mark-reconciled", "finish"}
    if subcommand not in allowed_subcommands:
        return False

    def option(name: str) -> str | None:
        try:
            i = argv.index(name)
        except ValueError:
            return None
        return argv[i + 1] if i + 1 < len(argv) else None

    root = allowed_root.expanduser().resolve()
    if subcommand in {"create", "ensure", "recover", "lifecycle"}:
        raw_repo = option("--repo")
        if not raw_repo:
            return False
        try:
            Path(raw_repo).expanduser().resolve().relative_to(root)
        except (ValueError, OSError):
            return False
    elif subcommand in {"exec", "ready", "integrate", "finish", "show", "mark-reconciled"}:
        job_id = option("--job")
        if not job_id or not ID_RE.fullmatch(job_id):
            return False
        job_file = state_dir.expanduser().resolve() / "workspaces" / "jobs" / f"{job_id}.json"
        try:
            job = json.loads(job_file.read_text("utf-8"))
            Path(job["repo"]).expanduser().resolve().relative_to(root)
        except (OSError, ValueError, KeyError, json.JSONDecodeError):
            return False
    return True

CONVERSATION_PREAPPROVED_ACTIONS = frozenset({
    "bridge-health", "bridge-disk"
})


def conversation_helper_matches_release(operation, cfg: dict) -> bool:
    """A symbolic name alone never confers the installed capability."""
    install = Path(__file__).resolve().parent
    try:
        manifest_path = install / "install-manifest.json"
        if manifest_path.is_symlink():
            return False
        manifest = json.loads(manifest_path.read_bytes())
        return (operation.executable == install / "conversation_workflows.py"
                and operation.permitted_roots == (Path(cfg["allowed_root"]).resolve(),)
                and operation.executable_sha256 == manifest.get("conversation_workflows_sha256")
                and installed_build_identity()["build_code_integrity"] == "matches_manifest")
    except (OSError, ValueError, TypeError, KeyError):
        return False


def conversation_inspection_preapproved(request: dict, cfg: dict, plan: dict) -> bool:
    """Exact read-only operator-installed actions; never a general approval bypass.

    resolve_write_plan already verified the installed executable and its
    operator-pinned digest. This additionally binds preapproval to the exact
    local policy opt-in, action name and trusted operation identity.
    Executing repository tests is *never* silently preapproved.
    """
    operation = request.get("trusted_operation")
    return (
        cfg.get("preapproved_conversation_inspection") is True
        and isinstance(operation, dict)
        and operation.get("name") == "conversation-workflows"
        and operation.get("action") in CONVERSATION_PREAPPROVED_ACTIONS
        and plan.get("effective") == "trusted_operation"
        and plan.get("trusted_operation_name") == "conversation-workflows"
        and plan.get("trusted_operation_action") == operation.get("action")
        and plan.get("trusted_operation_release_bound") is True
        and bool(plan.get("trusted_operation_sha256"))
    )


def _private_release_bytes(path: Path, home: Path, limit: int = 65536) -> bytes:
    # Fixed operator-managed path, never a request-supplied path. Refuse
    # symlinks, foreign ownership, writable ancestors and special files.
    if not path.is_absolute() or home not in path.parents or path.resolve() != path:
        raise TrustedOperationPolicyError("noncanonical local-model release path")
    for parent in path.parents:
        st = parent.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
            raise TrustedOperationPolicyError("unsafe local-model release ancestor")
        if parent == home:
            break
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & 0o077 or st.st_nlink != 1 or st.st_size >= limit):
            raise TrustedOperationPolicyError("unsafe local-model release evidence")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(limit)
        after = os.fstat(fd)
        current = path.lstat()
        def identity(info):
            return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                    info.st_ctime_ns, info.st_mode, info.st_uid, info.st_nlink)
        if (len(raw) != st.st_size or len(raw) >= limit
                or identity(st) != identity(after) or identity(st) != identity(current)):
            raise TrustedOperationPolicyError("local-model release evidence changed")
        return raw
    finally:
        os.close(fd)


def validate_maintenance_proposal(value):
    if (type(value) is not dict or set(value) != {"schema", "action", "current_commit", "target_commit"}
            or type(value["schema"]) is not int or value["schema"] != 1
            or value["action"] != "propose-update"
            or not all(type(value[key]) is str and re.fullmatch(r"[0-9a-f]{40}", value[key])
                       for key in ("current_commit", "target_commit"))
            or value["current_commit"] == value["target_commit"]):
        raise ValueError("invalid advisory update proposal")
    return dict(value)


def update_proposal_context(cfg):
    """An advisory publication is not service management or update authority."""
    home = Path.home().resolve()
    install = Path(__file__).resolve().parent
    identity = installed_build_identity()
    if (sys.platform != "darwin" or install.parent != home / ".local/share/local-executor-bridge-releases"
            or re.fullmatch(r"[0-9a-f]{40}", install.name) is None
            or identity.get("build_source_commit") != install.name
            or identity.get("build_code_integrity") != "matches_manifest"):
        raise ValueError("advisory proposal requires a verified installed release")
    raw_manifest = _private_release_bytes(install / "install-manifest.json", home)
    manifest = json.loads(raw_manifest)
    raw_cfg = _private_release_bytes(
        home / ".config/local-executor-bridge-releases" / install.name / "config.json", home)
    if (sha256_bytes(raw_manifest) != identity.get("build_manifest_sha256")
            or manifest.get("config_sha256") != sha256_bytes(raw_cfg)
            or json.loads(raw_cfg) != cfg):
        raise ValueError("advisory proposal release configuration mismatch")
    state = home / ".local/state/chatgpt-shell-bridge"
    allowed = Path(cfg["allowed_root"]).resolve()
    if (Path(cfg["state_dir"]) != state or state.resolve() != state
            or state.is_relative_to(allowed) or allowed.is_relative_to(state)):
        raise ValueError("advisory proposal state path is not independent")
    for node in (state, *state.parents):
        st = node.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & (0o077 if node == state else 0o022)):
            raise ValueError("advisory proposal state is not private")
        if node == home:
            break
    return state, identity


def publish_update_proposal(request, request_sha, cfg, plan):
    """Publish data only, after existing durable STARTED admission."""
    state, identity = update_proposal_context(cfg)
    proposal = validate_maintenance_proposal(request["maintenance_proposal"])
    if (proposal["current_commit"] != identity["build_source_commit"]
            or identity["build_manifest_sha256"] != plan["current_manifest_sha256"]
            or proposal != plan["maintenance_proposal"]):
        raise ValueError("advisory proposal identity changed")
    root = state / "maintenance-proposals"
    ensure_directory_durable(root, mode=0o700)
    info = root.lstat()
    if (root.resolve() != root or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("advisory proposal vault is not private")
    now = int(time.time())
    record = {"schema": 1, "kind": "bridge_update_proposal", "proposal_id": request["id"],
              "request_sha256": request_sha, "current_commit": proposal["current_commit"],
              "target_commit": proposal["target_commit"],
              "current_manifest_sha256": identity["build_manifest_sha256"],
              "bridge_instance_id": cfg["bridge_instance_id"],
              "drive_root_folder_id": cfg["drive_root_folder_id"],
              "created_at": now, "expires_at": now + 86400}
    raw = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("ascii")
    # Never replace an immutable proposal record. The latest pointer is
    # convenience only and confers no authority even if publication is torn.
    atomic_create(root / ("proposal-" + request["id"] + ".json"), raw)
    atomic_write(root / "latest.json", raw)
    return {"exit_code": 0, "proposal_id": request["id"],
            "proposal_sha256": sha256_bytes(raw), "target_commit": proposal["target_commit"],
            "service_changes": False, "operator_review_required": True}


def validate_local_model_control(value):
    if (type(value) is not dict or set(value) != {"schema", "action", "target_request_id",
            "target_request_sha256", "target_operation_id"}
            or type(value["schema"]) is not int or value["schema"] != 1 or value["action"] != "cancel"
            or not all(type(value[k]) is str and ID_RE.fullmatch(value[k])
                       for k in ("target_request_id", "target_operation_id"))
            or type(value["target_request_sha256"]) is not str
            or re.fullmatch(r"[0-9a-f]{64}", value["target_request_sha256"]) is None):
        raise ValueError("invalid exact local-model cancellation")
    return dict(value)


def local_model_control_context(cfg):
    op = registered_operation_from_config(cfg, "local-model", "status",
                                         Path(cfg["allowed_root"]).resolve())
    local_model_release_evidence(op, cfg)
    return installed_build_identity()["build_manifest_sha256"]


def local_model_register_live(directory, cfg, attempt):
    global _MODEL_LIVE_ATTEMPT
    with _MODEL_CONTROL_LOCK:
        record, raw = local_model_active(directory, cfg)
        if raw != attempt or _MODEL_LIVE_ATTEMPT is not None:
            raise ValueError("cannot establish exact live local inference")
        event = threading.Event()
        _MODEL_LIVE_ATTEMPT = (raw, event)
        return event


def local_model_unregister_live(event):
    global _MODEL_LIVE_ATTEMPT
    with _MODEL_CONTROL_LOCK:
        if _MODEL_LIVE_ATTEMPT is not None and _MODEL_LIVE_ATTEMPT[1] is event:
            _MODEL_LIVE_ATTEMPT = None


def local_model_cancel(request, request_sha, cfg, plan):
    from local_model import canonical
    control = validate_local_model_control(request["local_model_control"])
    if (plan["local_model_control"] != control or
            plan["current_manifest_sha256"] != local_model_control_context(cfg)):
        raise ValueError("local-model control release or target changed")
    directory = _model_gate_directory(cfg, create=False)
    with _MODEL_CONTROL_LOCK:
        record, raw = local_model_active(directory, cfg)
        exact = (record is not None and
                 record["request_id"] == control["target_request_id"] and
                 record["request_sha256"] == control["target_request_sha256"] and
                 record["operation_id"] == control["target_operation_id"])
        result = {"exit_code": 0, "local_model_control": control,
                  "cancellation_requested": False, "server_stopped_verified": False}
        if not exact or _MODEL_LIVE_ATTEMPT is None or _MODEL_LIVE_ATTEMPT[0] != raw:
            return {**result, "disposition": "no_exact_live_attempt"}
        path = directory / ("cancel-" + record["request_id"] + ".json")
        intent = {"schema": 1, "kind": "local_model_cancel_intent",
                  "target": control, "attempt_sha256": sha256_bytes(raw),
                  "cancel_request_id": request["id"], "cancel_request_sha256": request_sha}
        if os.path.lexists(path):
            existing = load_json_bytes(_private_release_bytes(path, Path.home().resolve()))
            if (existing.get("target") != control or existing.get("attempt_sha256") != sha256_bytes(raw)
                    or existing.get("kind") != "local_model_cancel_intent"):
                raise ValueError("conflicting cancellation intent; hold")
        else:
            atomic_create(path, canonical(intent))
        # Only the supervisor owning this Popen may terminate its own child.
        _MODEL_LIVE_ATTEMPT[1].set()
        return {**result, "cancellation_requested": True, "disposition": "requested"}


def local_model_release_evidence(operation, cfg):
    install = Path(__file__).resolve().parent
    home = Path.home().resolve()
    if (sys.platform != "darwin" or not SANDBOX_EXEC.is_file()
            or install.parent != home / ".local/share/local-executor-bridge-releases"
            or re.fullmatch(r"[0-9a-f]{40}", install.name) is None
            or operation.executable != install / "local_model.py"
            or operation.permitted_roots != (Path(cfg["allowed_root"]).resolve(),)
            or operation.permitted_actions != ("status", "generate")):
        raise TrustedOperationPolicyError("local-model helper is not an exact installed release capability")
    manifest = json.loads(_private_release_bytes(install / "install-manifest.json", home))
    cfg_path = home / ".config/local-executor-bridge-releases" / install.name / "config.json"
    raw_cfg = _private_release_bytes(cfg_path, home)
    if (manifest.get("source_commit") != install.name
            or manifest.get("local_model_sha256") != operation.executable_sha256
            or manifest.get("config_sha256") != sha256_bytes(raw_cfg)
            or json.loads(raw_cfg) != cfg
            or installed_build_identity()["build_code_integrity"] != "matches_manifest"
            or type(cfg.get("local_model_profile_schema")) is not int
            or cfg["local_model_profile_schema"] != 1):
        raise TrustedOperationPolicyError("local-model manifest or profile schema is not verified")
    python = Path(sys.executable).resolve()
    if (python.is_relative_to(home) or manifest.get("maintenance_python_path") != str(python)
            or manifest.get("maintenance_python_sha256") != sha256_file(python)):
        raise TrustedOperationPolicyError("local-model interpreter differs from reviewed runtime")
    profile = home / "Library/Application Support/llm-git-bridge/local-model-profile.json"
    root = Path(cfg["allowed_root"]).resolve()
    if profile.is_relative_to(root) or root.is_relative_to(profile.parent):
        raise TrustedOperationPolicyError("local-model profile overlaps the agent root")
    return home, profile, manifest


def _model_listener_pid(raw: str) -> int:
    """Parse fixed lsof field output, requiring one loopback-only listener."""
    pids = set()
    endpoints = []
    pid = None
    for line in raw.splitlines():
        if not line:
            continue
        if line.startswith("p"):
            value = line[1:]
            if not value.isascii() or not value.isdigit() or int(value) <= 1:
                raise ValueError("invalid Ollama listener PID")
            pid = int(value)
            pids.add(pid)
        elif line.startswith("n"):
            if pid is None:
                raise ValueError("Ollama listener lacks process identity")
            endpoints.append((pid, line[1:]))
        elif not line.startswith(("f", "c")):
            raise ValueError("unexpected Ollama listener evidence")
    if (len(pids) != 1 or not endpoints
            or any(endpoint not in ("127.0.0.1:11434", "[::1]:11434")
                   for _, endpoint in endpoints)
            or not any(endpoint == "127.0.0.1:11434" for _, endpoint in endpoints)):
        raise ValueError("Ollama must have exactly one IPv4 loopback-only listener owner")
    return next(iter(pids))


def _model_process_start(pid: int) -> str | None:
    if type(pid) is not int or pid <= 1:
        raise ValueError("invalid model process identity")
    result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "uid=", "-o", "lstart="],
                            capture_output=True, text=True, timeout=5,
                            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return None
    fields = result.stdout.strip().split(None, 1)
    if (result.returncode != 0 or len(fields) != 2 or fields[0] != str(os.getuid())
            or not fields[1] or len(fields[1]) > 80 or "\n" in fields[1]):
        raise ValueError("cannot verify owner of local model service")
    return fields[1]


def _model_listener():
    result = subprocess.run(["/usr/sbin/lsof", "-b", "-w", "-nP", "-a", "-iTCP:11434",
                             "-sTCP:LISTEN", "-Fpn"], capture_output=True,
                            text=True, timeout=5, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    if result.returncode != 0 or len(result.stdout) > 16384 or result.stderr.strip():
        raise ValueError("cannot establish exact local Ollama listener")
    return _model_listener_pid(result.stdout)


def local_model_service_identity(cfg):
    """Pin the owner-installed listener, not an arbitrary service on localhost.

    This is an OS process identity and executable check; the worker separately
    verifies Ollama's effective cloud policy. Neither claims isolation from a
    malicious same-user process or proves an immutable model store.
    """
    if sys.platform != "darwin":
        raise ValueError("local model service identity requires macOS")
    import ctypes
    pid = _model_listener()
    started = _model_process_start(pid)
    if started is None:
        raise ValueError("Ollama listener disappeared")
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    proc_path = lib.proc_pidpath
    proc_path.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    proc_path.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(4096)
    n = proc_path(pid, buf, len(buf))
    if not 0 < n < len(buf):
        raise ValueError("cannot identify local Ollama executable")
    executable = Path(os.fsdecode(buf.value))
    root = Path(cfg["allowed_root"]).resolve()
    if (not executable.is_absolute() or executable.resolve(strict=True) != executable
            or executable.name.casefold() != "ollama" or executable.is_relative_to(root)):
        raise ValueError("Ollama executable is not an independently installed canonical binary")
    for parent in executable.parents:
        st = parent.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, os.getuid())
                or st.st_mode & 0o002):
            raise ValueError("Ollama executable has an unsafe ancestor")
    fd = os.open(executable, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid not in (0, os.getuid())
                or st.st_mode & 0o022 or not 0 < st.st_size <= 512 * 1024 * 1024):
            raise ValueError("Ollama executable is not an owned, bounded, non-writable-by-others binary")
        h = hashlib.sha256()
        remaining = st.st_size
        while remaining:
            data = os.read(fd, min(1048576, remaining))
            if not data:
                raise ValueError("Ollama executable changed during verification")
            h.update(data)
            remaining -= len(data)
        after = os.fstat(fd)
        current = executable.lstat()
        def identity(info):
            return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if identity(st) != identity(after) or identity(st) != identity(current):
            raise ValueError("Ollama executable identity changed")
    finally:
        os.close(fd)
    if _model_listener() != pid or _model_process_start(pid) != started:
        raise ValueError("Ollama listener changed during verification")
    return {"pid": pid, "started": started,
            "pin": {"executable": str(executable), "sha256": h.hexdigest()}}


def _model_gate_directory(cfg, *, create=True):
    home = Path.home().resolve()
    state = Path(cfg["state_dir"])
    allowed = Path(cfg["allowed_root"]).resolve()
    if (state != home / ".local/state/chatgpt-shell-bridge" or state.resolve() != state
            or state.is_relative_to(allowed) or allowed.is_relative_to(state)):
        raise ValueError("model state is not outside the agent root")
    for node in (state, *state.parents):
        st = node.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & (0o077 if node == state else 0o022)):
            raise ValueError("model state ancestry is not private and owned")
        if node == home:
            break
    directory = state / "local-model-operations"
    if create:
        ensure_directory_durable(directory, mode=0o700)
    elif not os.path.lexists(directory):
        return directory
    st = directory.lstat()
    if (directory.resolve() != directory or not stat.S_ISDIR(st.st_mode)
            or st.st_uid != os.getuid() or st.st_mode & 0o077):
        raise ValueError("model operation directory is unsafe")
    return directory


def _open_model_lock(path, *, create=False, shared=False, blocking=False):
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK |
                 (os.O_CREAT if create else 0), 0o600)
    try:
        st = os.fstat(fd)
        current = path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & 0o077 or st.st_nlink != 1
                or (st.st_dev, st.st_ino) != (current.st_dev, current.st_ino)):
            raise ValueError("model operation lock is unsafe")
        flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fd, flags if blocking else flags | fcntl.LOCK_NB)
        return os.fdopen(fd, "r+b")
    except BaseException:
        os.close(fd)
        raise


def local_model_operation_gate(cfg):
    directory = _model_gate_directory(cfg)
    return directory, _open_model_lock(directory / "gate.lock", create=True)


def local_model_active(directory, cfg):
    pointer = directory / "active.json"
    if not os.path.lexists(pointer):
        return None, None
    raw = _private_release_bytes(pointer, Path.home().resolve())
    record = load_json_bytes(raw)
    keys = {"schema", "kind", "request_id", "request_sha256", "operation_id",
            "profile_sha256", "model_request_sha256", "model_policy_sha256", "service", "mailbox",
            "created_at"}
    from local_model import mailbox_identity, model_digest, service_pin
    if (set(record) != keys or type(record["schema"]) is not int or record["schema"] != 1
            or record["kind"] != "local_model_attempt"
            or not all(type(record[k]) is str and ID_RE.fullmatch(record[k])
                       for k in ("request_id", "operation_id"))
            or type(record["created_at"]) is not int
            or record["mailbox"] != mailbox_identity(cfg)):
        raise ValueError("model attempt identity is invalid")
    for key in ("request_sha256", "profile_sha256", "model_request_sha256", "model_policy_sha256"):
        model_digest(record[key])
    service = record["service"]
    if (type(service) is not dict or set(service) != {"pid", "started", "pin"}
            or type(service["pid"]) is not int or service["pid"] <= 1
            or type(service["started"]) is not str or not service["started"]
            or len(service["started"]) > 80):
        raise ValueError("model attempt service identity is invalid")
    service_pin(service["pin"])
    if _private_release_bytes(directory / ("intent-" + record["request_id"] + ".json"),
                              Path.home().resolve()) != raw:
        raise ValueError("model attempt pointer differs from immutable intent")
    return record, raw


def local_model_begin(directory, cfg, request, request_sha, plan, service):
    from local_model import canonical, mailbox_identity
    if local_model_active(directory, cfg)[0] is not None:
        raise ValueError("previous local model attempt requires reconciliation")
    record = {"schema": 1, "kind": "local_model_attempt", "request_id": request["id"],
              "operation_id": request["operation_id"], "request_sha256": request_sha,
              "profile_sha256": plan["local_model_profile_sha256"],
              "model_request_sha256": plan["local_model_request_sha256"],
              "model_policy_sha256": plan["local_model_policy_sha256"],
              "service": service, "mailbox": mailbox_identity(cfg), "created_at": int(time.time())}
    raw = canonical(record)
    atomic_create(directory / ("intent-" + request["id"] + ".json"), raw)
    atomic_create(directory / "active.json", raw)
    return raw


class LocalModelStreamCapture:
    """Private, append-only evidence; the child has no writable file path."""
    def __init__(self, path, limit):
        self.path = path
        self.limit = limit
        self.count = 0
        self.digest = hashlib.sha256()
        self.lock = threading.Lock()
        self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.fsync(self.fd)
            _sync_directory(path.parent)
        except BaseException:
            os.close(self.fd)
            self.fd = None
            raise

    def append(self, data):
        with self.lock:
            if self.fd is None or self.count + len(data) > self.limit:
                raise ValueError("local model stream capture exceeds bound or is closed")
            view = memoryview(data)
            while view:
                written = os.write(self.fd, view)
                if written <= 0:
                    raise OSError("local model stream capture made no progress")
                view = view[written:]
            os.fsync(self.fd)
            self.digest.update(data)
            self.count += len(data)

    def close(self):
        with self.lock:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None


def _model_stream_expected(plan, request):
    params = request["trusted_operation"]["parameters"]
    expected = {"action": params["action"], "request_sha256": plan["local_model_request_sha256"],
                "policy_sha256": plan["local_model_policy_sha256"]}
    if params["action"] == "generate":
        expected.update(model=params["model"], digest=params["digest"])
    return expected


def model_stream_evidence(path, plan, request, *, partial=False, preflight=False):
    from local_model import MAX_CAPTURE_BYTES, parse_worker_stream, parse_preflight_refusal
    raw = _private_release_bytes(path, Path.home().resolve(), MAX_CAPTURE_BYTES + 1)
    expected = _model_stream_expected(plan, request)
    result = parse_preflight_refusal(raw, expected) if preflight else parse_worker_stream(raw, expected, partial=partial)
    return {"local_model_stream_sha256": sha256_bytes(raw), "local_model_stream_bytes": len(raw),
            **({"local_model_partial": result} if partial and result is not None else {})}


def recovered_model_stream(cfg, rid, request_sha, request_dir, raw_request):
    try:
        directory = _model_gate_directory(cfg, create=False)
        record, _ = local_model_active(directory, cfg)
        if record is None or record["request_id"] != rid or record["request_sha256"] != request_sha:
            return {}
    except (OSError, ValueError, TypeError, KeyError):
        return {}
    details = {"local_model_reconciliation_required": True}
    try:
        request = load_json_bytes(raw_request)
        if request.get("operation_id") != record["operation_id"]:
            return details
        plan = {"local_model_request_sha256": record["model_request_sha256"],
                "local_model_policy_sha256": record["model_policy_sha256"]}
        details.update(model_stream_evidence(request_dir / "model-stream.ndjson",
                                             plan, request, partial=True))
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return details


def _verified_model_stdout(result, exit_code):
    if (type(result.get("exit_code")) is not int or result["exit_code"] != exit_code
            or result.get("timed_out") is not False
            or result.get("aborted_by_daemon_shutdown") is not False
            or result.get("streams_incomplete") is not False
            or result.get("output_limited") is not False
            or result.get("stdout_capture_failed") is not False
            or result.get("local_model_worker_cancelled", False) is not False):
        raise ValueError("local model worker has no complete successful response")
    raw = base64.b64decode(result["stdout_b64"], validate=True)
    if len(raw) != result.get("stdout_bytes") or sha256_bytes(raw) != result.get("stdout_sha256"):
        raise ValueError("local model worker receipt digest mismatch")
    if (result.get("local_model_stream_bytes") != len(raw)
            or result.get("local_model_stream_sha256") != sha256_bytes(raw)):
        raise ValueError("durable model stream differs from worker output")
    return raw


def local_model_worker_result(result, plan, request):
    from local_model import parse_worker_stream
    payload = parse_worker_stream(_verified_model_stdout(result, 0), _model_stream_expected(plan, request))
    params = request["trusted_operation"]["parameters"]
    if params["action"] == "generate":
        if (type(payload.get("context")) is not int or payload["context"] != params["context"]
                or type(payload.get("max_tokens")) is not int or payload["max_tokens"] != params["max_tokens"]
                or type(payload.get("thinking_setting")) is not type(params["thinking"])
                or payload["thinking_setting"] != params["thinking"]
                or type(payload.get("metrics")) is not dict
                or type(payload["metrics"].get("eval_count")) is not int
                or not 0 <= payload["metrics"]["eval_count"] <= params["max_tokens"]):
            raise ValueError("local model result differs from request bounds")
        if params["schema"] == 2 and (type(payload.get("request_schema")) is not int
                or payload["request_schema"] != 2 or "response_format" not in payload
                or payload["response_format"] != params["response_format"]
                or "temperature_milli" not in payload
                or type(payload["temperature_milli"]) is not type(params["temperature_milli"])
                or payload["temperature_milli"] != params["temperature_milli"]):
            raise ValueError("local model result differs from requested format")
    return payload


def local_model_preflight_result(result, plan, request):
    from local_model import parse_preflight_refusal
    return parse_preflight_refusal(_verified_model_stdout(result, 2), _model_stream_expected(plan, request))



def local_model_complete(directory, cfg, attempt, local_result):
    record, raw = local_model_active(directory, cfg)
    if raw != attempt:
        raise ValueError("local model attempt changed before completion")
    result = load_json_bytes(_private_release_bytes(local_result, Path.home().resolve(), 64 << 20))
    finished = load_json_bytes(_private_release_bytes(local_result.with_name("finished.json"),
                                                       Path.home().resolve()))
    status = result.get("status")
    success = status == "completed" and result.get("exit_code") == 0
    refused = (status == "rejected" and result.get("exit_code") == 2
               and type(result.get("local_model_result")) is dict
               and result["local_model_result"].get("event") == "preflight-refused"
               and result["local_model_result"].get("inference_submitted") is False)
    if (not (success or refused)
            or result.get("id") != record["request_id"]
            or result.get("request_sha256") != record["request_sha256"]
            or finished != {"status": status, "request_sha256": record["request_sha256"]}
            or result.get("local_model_receipt_verified") is not True
            or result.get("local_model_reconciliation_required") is not False
            or type(result.get("local_model_result")) is not dict
            or result["local_model_result"].get("request_sha256") != record["model_request_sha256"]):
        raise ValueError("model completion is not backed by a verified terminal receipt")
    receipt = {"schema": 1, "kind": "local_model_attempt_completed",
               "intent_sha256": sha256_bytes(raw), "result_sha256": sha256_file(local_result)}
    atomic_create(directory / ("completed-" + record["request_id"] + ".json"),
                  json.dumps(receipt, sort_keys=True).encode("ascii"))
    if local_model_active(directory, cfg)[1] != raw:
        raise ValueError("model attempt changed before releasing active pointer")
    (directory / "active.json").unlink()
    _sync_directory(directory)


def local_model_policy_for_release(operation, cfg):
    home, profile, _ = local_model_release_evidence(operation, cfg)
    from local_model import profile_policy, service_pin
    raw = _private_release_bytes(profile, home)
    profile_digest = sha256_bytes(raw)
    history = profile.parent / "local-model-profile-history" / (profile_digest + ".json")
    if _private_release_bytes(history, home) != raw:
        raise TrustedOperationPolicyError("local-model profile history does not match")
    record = json.loads(raw)
    policy = profile_policy(record, cfg)
    if policy is None:
        raise TrustedOperationPolicyError("owner has disabled local-model access")
    return policy, profile_digest, service_pin(record["service_pin"])


def _local_model_sandbox_profile(home: Path, helper: Path, agent_root: Path, *, port: int = 11434) -> str:
    # port is a private test seam for a disposable listener; the dispatcher
    # never accepts a port from the request, profile or operator config.
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid sandbox test port")
    profile = [
        "(version 1)", "(allow default)", "(deny network*)",
        f'(allow network-outbound (remote ip "localhost:{port}"))',
        "(deny file-write*)", '(allow file-write* (literal "/dev/null"))',
        f'(deny file-read* (subpath "{_sbpl_string(str(home))}"))',
        f'(deny file-read* (subpath "{_sbpl_string(str(agent_root))}"))',
        f'(allow file-read* (literal "{_sbpl_string(str(helper))}"))',
    ]
    for ancestor in helper.parents:
        profile.append(f'(allow file-read-metadata (literal "{_sbpl_string(str(ancestor))}"))')
        if ancestor == home.parent:
            break
    return "".join(profile)


def local_model_prompt_bytes(params):
    """Approval display must use the same typed content as the worker."""
    if params["schema"] == 2:
        return sum(len(message["content"].encode("utf-8")) for message in params["messages"])
    return len(params["prompt"].encode("utf-8"))


def local_model_invocation(operation, cfg, request, plan):
    policy, profile_digest, pin = local_model_policy_for_release(operation, cfg)
    from local_model import canonical, request_identity
    parameters = request["trusted_operation"]["parameters"]
    if (profile_digest != plan.get("local_model_profile_sha256")
            or policy.identity != plan.get("local_model_policy_sha256")
            or request_identity(parameters, policy) != plan.get("local_model_request_sha256")):
        raise TrustedOperationPolicyError("local-model policy or request changed after admission")
    python = Path(sys.executable).resolve()
    home = Path.home().resolve()
    if python.is_relative_to(home):
        raise TrustedOperationPolicyError("local-model worker requires an independently installed system interpreter")
    helper = operation.executable
    profile = _local_model_sandbox_profile(home, helper, Path(cfg["allowed_root"]).resolve())
    argv = [str(SANDBOX_EXEC), "-p", profile, "/usr/bin/env", "-i",
            "PATH=/usr/bin:/bin", "LANG=en_US.UTF-8", str(python), "-I", "-S", "-B",
            str(helper)]
    service = local_model_service_identity(cfg)
    if service["pin"] != pin:
        raise TrustedOperationPolicyError("local Ollama executable changed; review enrolment again")
    return argv, canonical({"policy": policy.as_dict(), "request": parameters}), service


def resolve_write_plan(request: dict, cfg: dict) -> dict:
    allowed_root = Path(cfg["allowed_root"]).expanduser().resolve()
    state_dir = Path(cfg["state_dir"]).expanduser().resolve()
    requested = request.get("write_scope", "auto")
    if request.get("application_module") is not None:
        from application_module_dispatch import preview
        approval = preview(sys.modules[__name__], cfg,
                           request["application_module"], request["timeout"], request["operation_id"])
        return {"requested": requested, "effective": "application_module",
                "write_roots": None, "read_roots": None, "allow_network": False,
                "confirmation_category": None, "application_module_plan": approval}
    if request.get("project_model_evaluation") is not None:
        from project_model_broker import evaluation_plan
        return {"requested": requested, "effective": "project_model_evaluation",
                "write_roots": None, "read_roots": None, "allow_network": False,
                "confirmation_category": None,
                **evaluation_plan(sys.modules[__name__], cfg, request["project_model_evaluation"])}
    if request.get("local_model_control") is not None:
        control = validate_local_model_control(request["local_model_control"])
        return {"requested": requested, "effective": "local_model_control",
                "write_roots": None, "read_roots": None, "allow_network": False,
                "confirmation_category": None, "local_model_control": control,
                "current_manifest_sha256": local_model_control_context(cfg)}
    if request.get("maintenance_proposal") is not None:
        proposal = validate_maintenance_proposal(request["maintenance_proposal"])
        _, identity = update_proposal_context(cfg)
        if proposal["current_commit"] != identity["build_source_commit"]:
            raise ValueError("advisory update proposal has stale installed source")
        return {"requested": requested, "effective": "maintenance_proposal",
                "write_roots": None, "read_roots": None, "allow_network": False,
                "confirmation_category": None, "maintenance_proposal": proposal,
                "current_manifest_sha256": identity["build_manifest_sha256"],
                "service_changes": False, "operator_review_required": True}
    if request.get("trusted_operation") is not None:
        requested_op = request["trusted_operation"]
        operation = registered_operation_from_config(
            cfg, requested_op["name"], requested_op["action"], allowed_root
        )
        if operation.name == "local-model":
            policy, profile_digest, pin = local_model_policy_for_release(operation, cfg)
            from local_model import canonical, request_identity
            if request["timeout"] > policy.max_seconds:
                raise TrustedOperationPolicyError("local-model request timeout exceeds enrolled ceiling")
            binding = request.get("project_model_binding")
            if binding is not None:
                from project_model_broker import load_context
                _, _, _, enrolled, record, _ = load_context(
                    sys.modules[__name__], cfg, binding["project_id"], binding["profile_sha256"])
                if enrolled.identity != policy.identity or record["model_profile_sha256"] != profile_digest:
                    raise ValueError("project binding differs from current model profile")
            return {
                "requested": requested, "effective": "trusted_operation",
                "trusted_operation_release_bound": True,
                "write_roots": None, "read_roots": None, "deny_home_reads": True,
                "allow_network": False, "network_scope": "ollama_loopback_only",
                "confirmation_category": None if policy.preapproved else "trusted_operation",
                "trusted_operation_name": operation.name,
                "trusted_operation_action": requested_op["action"],
                "trusted_operation_sha256": operation.executable_sha256,
                "trusted_operation_roots": [str(root) for root in operation.permitted_roots],
                "local_model_policy_sha256": policy.identity,
                "local_model_profile_sha256": profile_digest,
                "local_model_service_pin_sha256": sha256_bytes(canonical(pin)),
                "local_model_request_sha256": request_identity(requested_op["parameters"], policy),
                "local_model_preapproved": policy.preapproved,
                **({"project_model_binding": binding} if binding is not None else {}),
            }
        release_bound = operation.name == "conversation-workflows"
        if release_bound and not conversation_helper_matches_release(operation, cfg):
            raise TrustedOperationPolicyError("conversation workflow is not bound to installed release")
        return {
            "requested": requested, "effective": "trusted_operation",
            **({"trusted_operation_release_bound": True} if release_bound else {}),
            "write_roots": None, "read_roots": None, "deny_home_reads": False,
            "allow_network": True,
            "confirmation_category": "trusted_operation",
            "trusted_operation_name": operation.name,
            "trusted_operation_action": requested_op["action"],
            "trusted_operation_sha256": operation.executable_sha256,
            "trusted_operation_roots": [str(root) for root in operation.permitted_roots],
        }
    if requested not in WRITE_SCOPES:
        raise ValueError("write_scope must be auto, read_only, repository, or system")

    if requested == "system":
        # Requested authority is not itself a reason to prompt or grant broad authority.
        # Resolve the concrete effect first, then retain system scope only for operations
        # that are actually dangerous or escape the reversible repository workflow.
        impact = high_impact_command_category(request["command"])
        outside_write = non_repository_write_category(request["command"])
        if impact is not None or outside_write is not None:
            return {
                "requested": requested, "effective": "system", "write_roots": None,
                "read_roots": None, "deny_home_reads": False, "allow_network": True,
                "confirmation_category": impact or f"non_repository_{outside_write}",
            }
        repo_roots = _git_repository_write_roots(request["cwd"], allowed_root)
        if repo_roots is not None:
            return {
                "requested": requested, "effective": "repository", "write_roots": repo_roots,
                "read_roots": [allowed_root], "deny_home_reads": True, "allow_network": False,
                "authority_downgraded": True,
            }
        return {
            "requested": requested, "effective": "read_only", "write_roots": [],
            "read_roots": [allowed_root], "deny_home_reads": True, "allow_network": False,
            "authority_downgraded": True,
        }
    if requested == "read_only":
        return {
            "requested": requested, "effective": "read_only", "write_roots": [],
            "read_roots": [allowed_root], "deny_home_reads": True, "allow_network": False,
        }

    if _trusted_workspace_coordinator(request["command"], allowed_root, state_dir):
        return {
            "requested": requested, "effective": "repository", "write_roots": None,
            "read_roots": None, "deny_home_reads": False, "allow_network": True,
            "trusted_coordinator": True,
        }

    repo_roots = _git_repository_write_roots(request["cwd"], allowed_root)
    if requested == "repository":
        if repo_roots is None:
            raise ValueError("write_scope=repository requires cwd inside a Git repository/worktree or an exact trusted workspace coordinator invocation")
        return {
            "requested": requested, "effective": "repository", "write_roots": repo_roots,
            "read_roots": [allowed_root], "deny_home_reads": True, "allow_network": False,
        }

    if repo_roots is not None:
        return {
            "requested": requested, "effective": "repository", "write_roots": repo_roots,
            "read_roots": [allowed_root], "deny_home_reads": True, "allow_network": False,
        }

    write_hint = non_repository_write_category(request["command"])
    if write_hint is not None:
        return {
            "requested": requested, "effective": "system", "write_roots": None,
            "read_roots": None, "deny_home_reads": False, "allow_network": True,
            "confirmation_category": f"non_repository_{write_hint}",
        }
    return {
        "requested": requested, "effective": "read_only", "write_roots": [],
        "read_roots": [allowed_root], "deny_home_reads": True, "allow_network": False,
    }

def pinned_ssh_readonly_preapproved(request: dict, cfg: dict, plan: dict) -> bool:
    """Only built-in read actions may skip a popup after enrollment."""
    operation = request.get("trusted_operation")
    return (isinstance(operation, dict)
            and operation.get("action") in {"status", "identity"}
            and pinned_ssh_material_unchanged(request, cfg, plan))


def pinned_ssh_material_unchanged(request: dict, cfg: dict, plan: dict) -> bool:
    """Every SSH action requires the exact installed host, policy and identity pins."""
    operation = request.get("trusted_operation")
    if not (
        isinstance(operation, dict)
        and operation.get("name") == "ssh-pinned-readonly"
        and cfg.get("preapproved_pinned_ssh_readonly") is True
        and plan.get("effective") == "trusted_operation"
    ):
        return False
    desc = cfg.get("trusted_operations", {}).get("ssh-pinned-readonly", {})
    roots = desc.get("permitted_roots") if isinstance(desc, dict) else None
    if not isinstance(roots, list) or len(roots) != 1 or not isinstance(roots[0], str):
        return False
    policy_root = Path(roots[0])
    if not policy_root.is_absolute() or policy_root.is_symlink():
        return False
    for name, field in (
        ("ssh-policy.json", "pinned_ssh_policy_sha256"),
        ("known_hosts", "pinned_ssh_known_hosts_sha256"),
    ):
        expected = cfg.get(field)
        path = policy_root / name
        if not isinstance(expected, str) or len(expected) != 64 or path.is_symlink():
            return False
        try:
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return False
        if not secrets.compare_digest(actual, expected):
            return False
    # The identity key is not agent-writable, but replacing/rotating it
    # must still revoke the previous no-prompt authorization.
    expected_key = cfg.get("pinned_ssh_identity_sha256")
    if not isinstance(expected_key, str) or len(expected_key) != 64:
        return False
    try:
        data = json.loads((policy_root / "ssh-policy.json").read_text(encoding="utf-8"))
        identity_raw = data.get("identity_file")
        if not isinstance(identity_raw, str):
            return False
        identity = Path(identity_raw)
        if not identity.is_absolute() or identity.is_symlink() or not identity.is_file():
            return False
        with identity.open("rb") as stream:
            identity_bytes = stream.read(131073)
        if len(identity_bytes) > 131072:
            return False
        actual_key = hashlib.sha256(identity_bytes).hexdigest()
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return secrets.compare_digest(actual_key, expected_key)


def public_write_plan(plan: dict) -> dict:
    return {k: v for k, v in plan.items() if k not in {"write_roots", "read_roots"}}


def _sbpl_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def sandbox_profile(write_roots: list[Path], *, allow_network: bool = True,
                    read_roots: list[Path] | None = None,
                    deny_home_reads: bool = False) -> str:
    roots: list[Path] = []
    # Only caller-provisioned scratch directories may be writable. Granting
    # tempfile.gettempdir() permits writes to unrelated caller-owned files and
    # makes a read-only request writable whenever cwd is below macOS TMPDIR.
    scratch_roots = list(write_roots)
    for root in scratch_roots:
        try:
            resolved = root.expanduser().resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    write_clauses = " ".join(f'(subpath "{_sbpl_string(str(root))}")' for root in roots)
    parts = ["(version 1)", "(allow default)", "(deny file-write*)"]
    if not allow_network:
        parts.append("(deny network*)")
    if deny_home_reads:
        home = Path.home().resolve()
        parts.append(f'(deny file-read* (subpath "{_sbpl_string(str(home))}"))')
        parts.append(
            f'(allow file-read-metadata '
            f'(literal "{_sbpl_string(str(home.parent))}") '
            f'(literal "{_sbpl_string(str(home))}"))'
        )
        allowed_reads: list[Path] = []
        for root in read_roots or []:
            try:
                resolved = root.expanduser().resolve()
            except OSError:
                continue
            if resolved not in allowed_reads:
                allowed_reads.append(resolved)
        read_clauses = " ".join(f'(subpath "{_sbpl_string(str(root))}")' for root in allowed_reads)
        git_config = home / ".gitconfig"
        git_config_dir = home / ".config" / "git"
        git_global_excludes = home / ".gitignore_global"
        git_config_clauses = (
            f'(literal "{_sbpl_string(str(git_config))}") '
            f'(subpath "{_sbpl_string(str(git_config_dir))}") '
            f'(literal "{_sbpl_string(str(git_global_excludes))}")'
        )
        combined_read_clauses = " ".join(x for x in (read_clauses, git_config_clauses) if x)
        if combined_read_clauses:
            parts.append(f"(allow file-read* {combined_read_clauses})")
    parts.append(f'(allow file-write* (literal "/dev/null") {write_clauses})')
    return "".join(parts)

def operator_confirmation_mode(cfg: dict) -> str:
    configured = cfg.get("operator_confirmation_mode", "auto")
    if configured not in {"auto", "dialog", "reject", "off"}:
        raise ValueError("operator_confirmation_mode must be auto, dialog, reject, or off")
    if cfg.get("bridge_menu_schema") == 1:
        return ("menu" if configured == "reject" and cfg.get("conversation_permission_schema") == 1
                and sys.platform == "darwin" else "reject")
    if configured == "auto":
        return "dialog" if sys.platform == "darwin" else "reject"
    return configured


def _confirmation_command_excerpt(command: str, limit: int = 6000) -> str:
    if len(command) <= limit:
        return command
    return command[:limit] + "\n… [command truncated in dialogue; full request remains journalled]"



def _approval_payload_hash(*, request_id: str, cwd: Path, command: str, category: str, explanation: str) -> str:
    payload = json.dumps({
        "request_id": request_id, "cwd": str(cwd), "command": command,
        "category": category, "explanation": explanation,
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _atomic_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    tmp = path.with_name(path.name + ".tmp-" + secrets.token_hex(6))
    data = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try: tmp.unlink()
        except FileNotFoundError: pass


def _read_json_file(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8")
        obj = json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _launch_operator_approval_helper(app_path: Path, pending_path: Path, decision_path: Path) -> tuple[bool, str]:
    if not app_path.is_dir():
        return False, f"operator approval helper is not installed: {app_path}"
    try:
        cp = subprocess.run(
            ["/usr/bin/open", str(app_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return False, f"operator approval helper could not be launched: {exc}"
    if cp.returncode != 0:
        detail = cp.stderr.strip() or cp.stdout.strip() or f"open exited {cp.returncode}"
        return False, f"operator approval helper could not be launched: {detail}"
    return True, ""


def launch_idle_approval_app(cfg: dict) -> str:
    """Restore the persistent native menu bar after an installed daemon starts.

    No request or approval is created; no service is registered. Source-tree
    tests and non-Mac hosts never launch a UI. Older releases use dialog mode.
    An accepted LaunchServices open is not proof of a visible status item.
    """
    if sys.platform != "darwin" or not (
            cfg.get("bridge_menu_schema") == 1 or operator_confirmation_mode(cfg) == "dialog"):
        return "not_applicable"
    install = Path(__file__).resolve().parent
    releases = Path.home().resolve() / ".local/share/local-executor-bridge-releases"
    if install.parent != releases or not re.fullmatch(r"[0-9a-f]{40}", install.name):
        return "not_managed_release"
    expected = install / "Local Executor Approval.app"
    configured = cfg.get("operator_approval_app")
    try:
        root = Path(cfg["allowed_root"]).resolve(strict=True)
        if (configured != str(expected) or expected.resolve(strict=True) != expected
                or install.is_relative_to(root) or root.is_relative_to(install)):
            return "identity_refused"
        identity = installed_build_identity()
        if (identity.get("build_code_integrity") != "matches_manifest"
                or identity.get("build_source_commit") != install.name):
            return "identity_refused"
        cp = subprocess.run(["/usr/bin/open", str(expected)], capture_output=True,
                            timeout=10, check=False)
        return "launch_requested" if cp.returncode == 0 else "launch_failed"
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired):
        return "launch_failed"


def permission_context(request, plan, category, command):
    key = request.get('conversation_key')
    scope = {'conversation': key, 'directory': str(request['cwd']), 'category': category,
             'effective': plan['effective'], 'roots': sorted(map(str, plan.get('write_roots') or [])),
             'reads': sorted(map(str, plan.get('read_roots') or [])), 'network': plan.get('allow_network')}
    # Denials are bound to the exact action too; approvals are never reusable.
    scope['exact_action'] = command
    scope['input_sha256'] = sha256_bytes(request['stdin'])
    scope['timeout_seconds'] = request.get('timeout')
    return {'scope': scope, 'scope_id': sha256_bytes(json.dumps(scope, sort_keys=True).encode())}


def menu_permission_root(cfg):
    state = Path(cfg["state_dir"]).expanduser().resolve(strict=True)
    allowed = Path(cfg["allowed_root"]).resolve(strict=True)
    if state.is_relative_to(allowed) or allowed.is_relative_to(state):
        raise ValueError("permission state overlaps the agent workspace")
    root = state / "approvals/menu-v1"
    if root.resolve() != root:
        raise ValueError("permission directory is redirected")
    ensure_directory_durable(root, mode=0o700, sync_existing=False)
    info = root.lstat()
    if root.resolve(strict=True) != root or not stat.S_ISDIR(info.st_mode) or (
            info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("permission directory is unsafe")
    return root


def permission_rules(root, scope_id=None):
    now = time.time()
    rules = []
    directory = root / 'rules'
    if scope_id:
        directory = directory / scope_id
    if not directory.exists():
        return rules
    paths = directory.glob('*.json') if scope_id else directory.glob('*/*.json')
    for path in paths:
        if (root / 'revoked' / path.name).exists():
            continue
        rule = load_json_bytes(path.read_bytes())
        if (rule['scope_id'] != path.parent.name or rule['payload_sha256'] != path.stem or
                rule['decision'] not in ('temporary', 'forever')):
            raise ValueError('invalid saved permission')
        # Retain old preview records as evidence, but never honor reusable grants.
        if rule['decision'] == 'forever':
            rules.append(rule)
    return sorted(rules, key=lambda rule: rule['decision'])


def menu_decide(root, request_id, fingerprint, choice):
    if not ID_RE.fullmatch(request_id) or choice not in ('allow', 'cancel', 'forever'):
        raise ValueError('invalid decision')
    pending = load_json_bytes((root / 'pending' / (request_id + '.json')).read_bytes())
    now = time.time()
    finished = root.parent.parent / 'requests' / request_id / 'finished.json'
    if (pending['payload_sha256'] != fingerprint or pending['request_id'] != request_id or
            not pending['created_at'] <= now < pending['expires_at'] or
            os.path.lexists(finished)):
        raise ValueError('review changed or expired')
    record = {key: pending[key] for key in ('request_id', 'payload_sha256', 'nonce', 'scope', 'scope_id')}
    record.update(protocol=1, kind='operator_approval_decision', decision=choice, decided_at=now)
    data = json.dumps(record, sort_keys=True).encode()
    path = root / 'decisions' / (request_id + '.json')
    rule = root / 'rules' / pending['scope_id'] / (fingerprint + '.json')
    if path.exists() or rule.exists():
        raise ValueError('request already decided')
    if choice == 'forever':
        path = rule
    atomic_create(path, data)


def request_operator_confirmation(*, request_id: str, cwd: Path, command: str, category: str,
                                  cfg: dict, explanation: str, context=None) -> dict:
    mode = operator_confirmation_mode(cfg)
    record = {"required": True, "category": category, "mode": mode, "approved": False}
    if mode == "off":
        return {**record, "message": "operator approval is disabled; required elevation is denied"}
    if mode == "reject":
        return {**record, "message": "operator confirmation required; interactive approval is unavailable or disabled"}

    timeout = cfg.get("operator_confirmation_timeout_seconds", DEFAULT_OPERATOR_CONFIRMATION_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
        return {**record, "message": "operator confirmation timeout configuration is invalid"}
    state_dir = Path(cfg.get("state_dir", "")).expanduser()
    if not str(state_dir):
        return {**record, "message": "operator confirmation state directory is unavailable"}
    app_path = Path(cfg.get("operator_approval_app", Path(__file__).resolve().parent / "Local Executor Approval.app"))
    approval_root = state_dir / "approvals"
    if mode == 'menu':
        if not context:
            return {**record, 'message': 'missing permission scope'}
        approval_root = menu_permission_root(cfg)
        rules = permission_rules(approval_root, context['scope_id'])
        if rules:
            rule = rules[0]
            return {**record, 'approved': False,
                    'permission_id': rule['payload_sha256'], 'message': 'Saved decision: ' + rule['decision']}
    pending_path = approval_root / "pending" / f"{request_id}.json"
    decision_path = approval_root / "decisions" / f"{request_id}.json"
    payload_hash = _approval_payload_hash(
        request_id=request_id, cwd=cwd, command=command, category=category, explanation=explanation
    )
    if mode == 'menu':
        payload_hash = sha256_bytes((payload_hash + context['scope_id'] + context['request_sha256']).encode())
    now = time.time()
    pending = _read_json_file(pending_path)
    if pending is not None:
        if pending.get("request_id") != request_id or pending.get("payload_sha256") != payload_hash:
            return {**record, "message": "operator approval state does not match this request; request was not started"}
        nonce = pending.get("nonce")
        expires_at = pending.get("expires_at")
        if not isinstance(nonce, str) or not nonce or not isinstance(expires_at, (int, float)):
            return {**record, "message": "operator approval state is invalid; request was not started"}
        if expires_at <= now:
            return {**record, "message": "operator confirmation timed out; request was not started"}
    else:
        nonce = secrets.token_hex(24)
        expires_at = now + timeout
        pending = {
            "protocol": 1, "kind": "operator_approval_request", "request_id": request_id,
            "nonce": nonce, "payload_sha256": payload_hash, "category": category,
            "cwd": str(cwd), "command": command,
            "explanation": explanation, "created_at": now, "expires_at": expires_at,
        }
        if mode == 'menu':
            pending.update(context)
            atomic_create(pending_path, json.dumps(pending).encode())
        else:
            _atomic_json(pending_path, pending)

    def consume_decision() -> dict | None:
        decision = _read_json_file(decision_path)
        if mode == 'menu' and decision is None:
            decision = _read_json_file(approval_root / 'rules' / context['scope_id'] / (payload_hash + '.json'))
        if decision is None:
            return None
        if (decision.get("protocol") != 1 or decision.get("kind") != "operator_approval_decision" or
            decision.get("request_id") != request_id or decision.get("nonce") != nonce or
            decision.get("payload_sha256") != payload_hash):
            return {**record, "message": "operator approval decision failed request binding; request was not started"}
        value = decision.get("decision")
        if mode == 'menu' and value == 'forever':
            return {**record, 'message': 'operator denied this scope until revoked'}
        if value == "allow":
            return {**record, "approved": True, "message": "operator approved this exact request once",
                    **({"expires_at": expires_at} if mode == "menu" else {})}
        if value == "cancel":
            return {**record, "message": "operator declined elevated request; request was not started"}
        return {**record, "message": "operator approval decision is invalid; request was not started"}

    existing = consume_decision()
    if existing is not None:
        return existing
    if mode == 'menu':
        launched = launch_idle_approval_app(cfg) == 'launch_requested'
        message = 'verified bridge menu unavailable'
    else:
        launched, message = _launch_operator_approval_helper(app_path, pending_path, decision_path)
    if not launched:
        return {**record, "message": message}
    deadline = min(float(expires_at), time.time() + timeout)
    while time.time() < deadline:
        result = consume_decision()
        if result is not None:
            return result
        time.sleep(0.2)
    return {**record, "message": "operator confirmation timed out; request was not started"}


def _terminate_pgid(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            # macOS may report EPERM when probing a process group after its
            # original leader has exited even though TERM was already delivered.
            # Stop polling and make one best-effort KILL attempt instead of
            # turning a successful timeout containment into a bridge failure.
            break
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _terminate_process_group(p: subprocess.Popen) -> None:
    _terminate_pgid(p.pid)


def child_environment(request_id: str | None = None, *, sandboxed: bool = False,
                      caller_bridge_instance_id: str | None = None,
                      caller_drive_root_folder_id: str | None = None,
                      caller_state_dir: str | None = None) -> dict:
    env = os.environ.copy()
    if request_id:
        env["CHATGPT_SHELL_BRIDGE_REQUEST_ID"] = request_id
    for key, value in [
        ("LOCAL_EXECUTOR_CALLER_BRIDGE_INSTANCE_ID", caller_bridge_instance_id),
        ("LOCAL_EXECUTOR_CALLER_DRIVE_ROOT_FOLDER_ID", caller_drive_root_folder_id),
        ("LOCAL_EXECUTOR_CALLER_STATE_DIR", caller_state_dir),
    ]:
        if isinstance(value, str) and value:
            env[key] = value
    if sandboxed:
        env["GIT_OPTIONAL_LOCKS"] = "0"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    if sys.platform == "darwin" and Path("/bin/launchctl").is_file():
        try:
            cp = subprocess.run(
                ["/bin/launchctl", "getenv", "SSH_AUTH_SOCK"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=2, check=False,
            )
            value = cp.stdout.decode("utf-8", errors="strict").strip()
            if value:
                env["SSH_AUTH_SOCK"] = value
        except Exception:
            pass
    return env


def run_shell(cwd: Path, command: str, stdin: bytes, timeout: int, shell: str = DEFAULT_SHELL,
              max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
              request_id: str | None = None,
              caller_bridge_instance_id: str | None = None,
              caller_drive_root_folder_id: str | None = None,
              caller_state_dir: str | None = None,
              on_spawn=None,
              sandbox_write_roots: list[Path] | None = None,
              sandbox_allow_network: bool = True,
              sandbox_read_roots: list[Path] | None = None,
              sandbox_deny_home_reads: bool = False,
              argv_override: list[str] | None = None, on_stdout=None, cancel_event=None) -> dict:
    shell_path = Path(shell)
    if not shell_path.is_absolute() or not shell_path.is_file() or not os.access(shell_path, os.X_OK):
        raise ValueError("configured shell must be an existing absolute file")
    if max_output_bytes < 1:
        raise ValueError("max_output_bytes must be positive")

    sandboxed = sandbox_write_roots is not None
    sandbox_temp: Path | None = None
    argv = list(argv_override) if argv_override is not None else [str(shell_path), "-lc", command]
    env = child_environment(
        request_id, sandboxed=sandboxed,
        caller_bridge_instance_id=caller_bridge_instance_id,
        caller_drive_root_folder_id=caller_drive_root_folder_id,
        caller_state_dir=caller_state_dir,
    )
    if sandboxed:
        if sys.platform != "darwin" or not SANDBOX_EXEC.is_file() or not os.access(SANDBOX_EXEC, os.X_OK):
            raise ValueError("execution sandbox is unavailable; refusing non-system shell execution")
        sandbox_temp = Path(tempfile.mkdtemp(prefix=f"chatgpt-shell-{request_id or 'request'}-"))
        profile_roots = [sandbox_temp, *sandbox_write_roots]
        argv = [str(SANDBOX_EXEC), "-p", sandbox_profile(
            profile_roots,
            allow_network=sandbox_allow_network,
            read_roots=[sandbox_temp, *(sandbox_read_roots or [])],
            deny_home_reads=sandbox_deny_home_reads,
        ), *argv]
        env["TMPDIR"] = str(sandbox_temp)
        env["TMP"] = str(sandbox_temp)
        env["TEMP"] = str(sandbox_temp)
        env["TMPPREFIX"] = str(sandbox_temp / "zsh")

    started = time.time()
    try:
        p = subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=env,
        )
    except Exception:
        if sandbox_temp is not None:
            shutil.rmtree(sandbox_temp, ignore_errors=True)
        raise
    try:
        if on_spawn is not None:
            on_spawn(p.pid, started)
    except BaseException:
        _terminate_process_group(p)
        p.wait()
        for stream in (p.stdin, p.stdout, p.stderr):
            if stream is not None:
                stream.close()
        if sandbox_temp is not None:
            shutil.rmtree(sandbox_temp, ignore_errors=True)
        raise
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    limit_event = threading.Event()
    capture_failed = threading.Event()
    kill_lock = threading.Lock()

    def request_termination() -> None:
        with kill_lock:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def reader(stream, buf, capture=None):
        try:
            while True:
                chunk = stream.read1(65536) if capture is not None else stream.read(65536)
                if not chunk:
                    return
                remaining = max_output_bytes - len(buf)
                if remaining > 0:
                    accepted = chunk[:remaining]
                    if capture is not None:
                        try:
                            capture(accepted)
                        except Exception:
                            capture_failed.set()
                            request_termination()
                            return
                    buf.extend(accepted)
                if len(chunk) > remaining:
                    limit_event.set()
                    request_termination()
                    return
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def writer():
        if p.stdin is None:
            return
        try:
            if stdin:
                p.stdin.write(stdin)
                p.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                p.stdin.close()
            except Exception:
                pass

    readers = [
        threading.Thread(target=reader, args=(p.stdout, stdout_buf, on_stdout), daemon=True),
        threading.Thread(target=reader, args=(p.stderr, stderr_buf), daemon=True),
    ]
    writer_thread = threading.Thread(target=writer, daemon=True)
    for t in readers:
        t.start()
    writer_thread.start()

    timed_out = False
    aborted = False
    cancelled = False
    deadline = time.monotonic() + timeout
    try:
        while p.poll() is None:
            if _SHUTDOWN.is_set():
                aborted = True
                _terminate_process_group(p)
                break
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _terminate_process_group(p)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _terminate_process_group(p)
                break
            try:
                p.wait(timeout=min(0.2, remaining))
            except subprocess.TimeoutExpired:
                continue
        if p.poll() is None:
            p.wait()
    finally:
        if p.poll() is None:
            _terminate_process_group(p)
            p.wait()
        # One absolute deadline for all streams: joining stdout for three
        # seconds and then stderr for another three hides inherited-pipe
        # descendants by giving them twice the intended drain window.
        drain_deadline = time.monotonic() + 3.0
        for t in [*readers, writer_thread]:
            t.join(timeout=max(0.0, drain_deadline - time.monotonic()))
    # A detached grandchild may have inherited the stdout/stderr pipes even
    # after the recorded child process exited. Incomplete pipes MUST NOT be
    # reported as a verified completed result, especially for effects whose
    # receipt could be lost and whose replay would be dangerous.
    streams_incomplete = any(t.is_alive() for t in readers) or writer_thread.is_alive()

    finished = time.time()
    stdout = bytes(stdout_buf)
    stderr = bytes(stderr_buf)
    if sandbox_temp is not None:
        shutil.rmtree(sandbox_temp, ignore_errors=True)
    return {
        "exit_code": p.returncode,
        "timed_out": timed_out,
        "aborted_by_daemon_shutdown": aborted,
        **({"local_model_worker_cancelled": cancelled} if cancel_event is not None else {}),
        "streams_incomplete": streams_incomplete,
        "output_limited": limit_event.is_set(),
        **({"stdout_capture_failed": capture_failed.is_set()} if on_stdout is not None else {}),
        "duration_seconds": round(finished - started, 6),
        "stdout_b64": base64.b64encode(stdout).decode("ascii"),
        "stderr_b64": base64.b64encode(stderr).decode("ascii"),
        "stdout_text": stdout.decode("utf-8", errors="replace"),
        "stderr_text": stderr.decode("utf-8", errors="replace"),
        "stdout_bytes": len(stdout),
        "stderr_bytes": len(stderr),
        "stdout_sha256": sha256_bytes(stdout),
        "stderr_sha256": sha256_bytes(stderr),
        "filesystem_sandboxed": sandboxed,
        "network_sandboxed": sandboxed and not sandbox_allow_network,
        "sandbox_write_roots": None if sandbox_write_roots is None else [str(Path(root).resolve()) for root in sandbox_write_roots],
        "sandbox_read_roots": None if sandbox_read_roots is None else [str(Path(root).resolve()) for root in sandbox_read_roots],
        "home_read_restricted": bool(sandboxed and sandbox_deny_home_reads),
    }


def _rclone_prefix(cfg: dict) -> list[str]:
    args: list[str] = []
    root_id = cfg.get("drive_root_folder_id")
    if root_id:
        args.extend(["--drive-root-folder-id", root_id])
    return args


def rclone_target(remote: str, base: str, leaf: str = "", root_pinned: bool = False) -> str:
    remote = remote.rstrip(":") + ":"
    parts = [p.strip("/") for p in ([leaf] if root_pinned else [base, leaf]) if p]
    return remote + "/".join(parts)


def run_rclone(args, cfg: dict | None = None, check=True, capture=True):
    timeout = int((cfg or {}).get("rclone_timeout_seconds", DEFAULT_RCLONE_TIMEOUT))
    argv = ["rclone", *_rclone_prefix(cfg or {}), *args]
    try:
        cp = subprocess.run(
            argv,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"rclone command timed out after {timeout}s") from exc
    if check and cp.returncode != 0:
        err = cp.stderr.decode("utf-8", errors="replace") if cp.stderr else ""
        raise RuntimeError(f"rclone command failed rc={cp.returncode}: {err}")
    return cp


def _target(cfg: dict, leaf: str = "") -> str:
    return rclone_target(
        cfg["remote"], cfg.get("base_path", ""), leaf,
        root_pinned=bool(cfg.get("drive_root_folder_id")),
    )


def ensure_remote_dirs(cfg: dict) -> None:
    for leaf in ["requests", "results"]:
        run_rclone(["mkdir", _target(cfg, leaf)], cfg)


def list_requests_cfg(cfg: dict):
    cp = run_rclone(["lsf", _target(cfg, "requests"), "--files-only"], cfg)
    names = []
    for line in cp.stdout.decode("utf-8", errors="strict").splitlines():
        name = line.strip()
        if not name.endswith(".json") or "/" in name:
            continue
        try:
            validate_request_name(name)
        except ValueError:
            continue
        names.append(name)
    return sorted(names)


def list_requests(remote: str, base: str):
    # Legacy compatibility used by v4 tests.
    return list_requests_cfg({"remote": remote, "base_path": base})


def copy_from_remote_cfg(cfg: dict, leaf: str, local: Path) -> None:
    run_rclone(["copyto", _target(cfg, leaf), str(local)], cfg)


def copy_to_remote_cfg(local: Path, cfg: dict, leaf: str) -> None:
    run_rclone(["copyto", str(local), _target(cfg, leaf)], cfg)


def delete_remote_cfg(cfg: dict, leaf: str) -> None:
    run_rclone(["deletefile", _target(cfg, leaf)], cfg)


def copy_from_remote(remote: str, base: str, leaf: str, local: Path) -> None:
    run_rclone(["copyto", rclone_target(remote, base, leaf), str(local)])


def copy_to_remote(local: Path, remote: str, base: str, leaf: str) -> None:
    run_rclone(["copyto", str(local), rclone_target(remote, base, leaf)])


def delete_remote(remote: str, base: str, leaf: str) -> None:
    run_rclone(["deletefile", rclone_target(remote, base, leaf)])


def result_envelope(rid: str, request_sha: str, status: str, extra: dict) -> dict:
    out = {
        "protocol": PROTOCOL,
        "kind": "result",
        "id": rid,
        "status": status,
        "request_sha256": request_sha,
        "processed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    out.update(extra)
    return out


def _write_upload_delete(result: dict, local_path: Path, name: str, cfg: dict) -> None:
    atomic_write(local_path, json.dumps(result, indent=2, sort_keys=True).encode("utf-8"))
    if cfg.get("drive_root_folder_id"):
        copy_to_remote_cfg(local_path, cfg, f"results/{name}")
        delete_remote_cfg(cfg, f"requests/{name}")
    else:
        copy_to_remote(local_path, cfg["remote"], cfg["base_path"], f"results/{name}")
        delete_remote(cfg["remote"], cfg["base_path"], f"requests/{name}")


def _persist_then_publish(result: dict, local_result: Path, finished_marker: Path,
                          name: str, cfg: dict, *, after_local_persist=None) -> None:
    atomic_write(local_result, json.dumps(result, indent=2, sort_keys=True).encode("utf-8"))
    atomic_write(finished_marker, json.dumps({
        "status": result["status"],
        "request_sha256": result["request_sha256"],
    }, sort_keys=True).encode("utf-8"))
    if after_local_persist is not None:
        after_local_persist()
    if cfg.get("drive_root_folder_id"):
        copy_to_remote_cfg(local_result, cfg, f"results/{name}")
        delete_remote_cfg(cfg, f"requests/{name}")
    else:
        copy_to_remote(local_result, cfg["remote"], cfg["base_path"], f"results/{name}")
        delete_remote(cfg["remote"], cfg["base_path"], f"requests/{name}")


def _stored_sha(marker: Path):
    try:
        value = json.loads(marker.read_text("utf-8"))
    except Exception:
        return None
    sha = value.get("request_sha256") if isinstance(value, dict) else None
    return sha if isinstance(sha, str) else None


def _copy_request(cfg: dict, leaf: str, local: Path) -> None:
    if cfg.get("drive_root_folder_id"):
        copy_from_remote_cfg(cfg, leaf, local)
    else:
        copy_from_remote(cfg["remote"], cfg["base_path"], leaf, local)


def _publish_stored(local_result: Path, name: str, cfg: dict) -> None:
    if cfg.get("drive_root_folder_id"):
        copy_to_remote_cfg(local_result, cfg, f"results/{name}")
        delete_remote_cfg(cfg, f"requests/{name}")
    else:
        copy_to_remote(local_result, cfg["remote"], cfg["base_path"], f"results/{name}")
        delete_remote(cfg["remote"], cfg["base_path"], f"requests/{name}")


def _active_marker_matches(marker: Path, rid: str) -> int | None:
    try:
        v = json.loads(marker.read_text("utf-8"))
        pid = int(v["pgid"])
        if v.get("request_id") != rid or pid <= 1:
            return None
        return pid
    except Exception:
        return None


def _boot_time() -> float | None:
    """Wall-clock time of the current OS boot, or None when unknown."""
    try:
        if sys.platform == "darwin":
            cp = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"],
                                capture_output=True, text=True, timeout=5, check=False)
            match = re.search(r"\bsec\s*=\s*(\d+)", cp.stdout)
            return float(match.group(1)) if match else None
        with open("/proc/stat", encoding="ascii") as f:
            for line in f:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def _recorded_spawn_predates_boot(marker: Path) -> bool:
    # A process group recorded before the current boot cannot still exist.
    # Its numeric PGID may since have been reused by an unrelated process.
    try:
        spawned_at = float(json.loads(marker.read_text("utf-8"))["spawned_at"])
    except Exception:
        return False
    boot = _boot_time()
    return boot is not None and spawned_at < boot


def _claim_request(state_dir: Path, rid: str):
    """Hold an exclusive per-request claim for the whole admission/execution.

    The STARTED existence check and its creation are otherwise separate steps,
    so two workers or processes sharing a journal could both execute.
    Returns None when another holder is already processing this request.
    """
    claims = state_dir / "request-claims"
    ensure_directory_durable(claims, mode=0o700)
    handle = _open_instance_lock_file(claims / f"{rid}.lock")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    except BaseException:
        handle.close()
        raise
    return handle


def _contain_recorded_active(active_marker: Path, rid: str) -> None:
    pgid = _active_marker_matches(active_marker, rid)
    if pgid is None:
        return
    if _recorded_spawn_predates_boot(active_marker):
        return
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return
    except PermissionError:
        # Existence is ambiguous on macOS; make the same best-effort
        # containment attempt used by the timeout path.
        pass
    _terminate_pgid(pgid)


def _process_one_request(name: str, cfg: dict, preloaded_raw: bytes | None = None) -> None:
    rid_guess = validate_request_name(name)
    claim = _claim_request(Path(cfg["state_dir"]).expanduser(), rid_guess)
    if claim is None:
        # Another worker or process owns this exact request right now.
        # Leave the Drive request for that owner; never execute or publish.
        return
    try:
        _process_claimed_request(name, cfg, preloaded_raw)
    finally:
        claim.close()


def _process_claimed_request(name: str, cfg: dict, preloaded_raw: bytes | None = None) -> None:
    rid_guess = validate_request_name(name)
    state_dir = Path(cfg["state_dir"]).expanduser()
    allowed_root = Path(cfg["allowed_root"]).expanduser()
    max_timeout = int(cfg.get("max_timeout_seconds", DEFAULT_MAX_TIMEOUT))
    max_request_bytes = int(cfg.get("max_request_bytes", DEFAULT_MAX_REQUEST_BYTES))
    max_command_bytes = int(cfg.get("max_command_bytes", DEFAULT_MAX_COMMAND_BYTES))
    max_stdin_bytes = int(cfg.get("max_stdin_bytes", DEFAULT_MAX_STDIN_BYTES))
    max_output_bytes = int(cfg.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES))

    request_dir = state_dir / "requests" / rid_guess
    ensure_directory_durable(request_dir)
    local_request = request_dir / "request.json"
    local_result = request_dir / "result.json"
    started_marker = request_dir / "started.json"
    finished_marker = request_dir / "finished.json"
    active_marker = request_dir / "active.json"

    if preloaded_raw is None:
        fd, tmp = tempfile.mkstemp(prefix="lsb-request-", suffix=".json")
        os.close(fd)
        tmp_path = Path(tmp)
        try:
            _copy_request(cfg, f"requests/{name}", tmp_path)
            raw = tmp_path.read_bytes()
        finally:
            tmp_path.unlink(missing_ok=True)
    else:
        raw = preloaded_raw
    if len(raw) > max_request_bytes:
        request_sha = sha256_bytes(raw)
        result = result_envelope(rid_guess, request_sha, "rejected", {"message": "request is too large"})
        _write_upload_delete(result, request_dir / "oversize-result.json", name, cfg)
        return
    request_sha = sha256_bytes(raw)

    prior_sha = _stored_sha(started_marker) if started_marker.exists() else None
    if prior_sha is None and local_request.exists():
        prior_sha = sha256_bytes(local_request.read_bytes())
    if prior_sha is not None and prior_sha != request_sha:
        result = result_envelope(rid_guess, request_sha, "rejected", {
            "message": "request id was reused with different bytes",
            "prior_request_sha256": prior_sha,
        })
        _write_upload_delete(result, request_dir / "conflict-result.json", name, cfg)
        return

    if finished_marker.exists() and local_result.exists():
        _publish_stored(local_result, name, cfg)
        return

    if started_marker.exists() and not finished_marker.exists():
        _contain_recorded_active(active_marker, rid_guess)
        active_marker.unlink(missing_ok=True)
        result = result_envelope(rid_guess, request_sha, "indeterminate", {
            "message": "daemon previously recorded STARTED without FINISHED; active process was contained if still present; request was not re-executed",
            **recovered_model_stream(cfg, rid_guess, request_sha, request_dir, raw),
        })
        _persist_then_publish(result, local_result, finished_marker, name, cfg)
        return

    atomic_write(local_request, raw)
    try:
        req = load_json_bytes(raw)
        v = validate_request(req, name, allowed_root, max_timeout, max_command_bytes, max_stdin_bytes)
    except Exception as exc:
        result = result_envelope(rid_guess, request_sha, "rejected", {"message": str(exc)})
        _persist_then_publish(result, local_result, finished_marker, name, cfg)
        return

    prohibited_reason = prohibited_command_reason(v["command"])
    if prohibited_reason is not None:
        result = result_envelope(v["id"], request_sha, "rejected", {
            "cwd": str(v["cwd"]),
            "message": "repository visibility policy forbids agents from creating a public repository or making a repository public",
            "policy_reason": prohibited_reason,
        })
        _persist_then_publish(result, local_result, finished_marker, name, cfg)
        return

    # Raw SSH/network copy is not an approved capability: the ordinary shell
    # has network denied, while broad system-shell authority is prohibited.
    # Reject before the native approval UI so operators are not asked to
    # approve an operation that could never execute under this policy.
    if high_impact_command_category(v["command"]) == "remote_shell_or_copy" and v.get("trusted_operation") is None:
        result = result_envelope(v["id"], request_sha, "rejected", {
            "cwd": str(v["cwd"]),
            "message": "raw SSH/SCP/SFTP/rsync cannot be authorized by a popup; use a separately installed, host- and action-pinned trusted operation",
            "policy_reason": "remote_shell_requires_pinned_capability",
        })
        _persist_then_publish(result, local_result, finished_marker, name, cfg)
        return

    try:
        write_plan = resolve_write_plan(v, cfg)
    except Exception as exc:
        result = result_envelope(v["id"], request_sha, "rejected", {"cwd": str(v["cwd"]), "message": str(exc)})
        _persist_then_publish(result, local_result, finished_marker, name, cfg)
        return

    if write_plan.get("effective") == "system":
        result = result_envelope(v["id"], request_sha, "rejected", {
            "cwd": str(v["cwd"]),
            "message": "unbounded system shell is not an agent capability; use a narrowly scoped trusted helper",
            "policy_reason": "unbounded_system_authority_prohibited",
            "write_scope": public_write_plan(write_plan),
        })
        _persist_then_publish(result, local_result, finished_marker, name, cfg)
        return

    confirmation = None
    high_impact_category = high_impact_command_category(v["command"])
    category = high_impact_category or write_plan.get("confirmation_category")
    approval_command = v["command"]
    if v.get("trusted_operation") is not None:
        try:
            approved_op = registered_operation_from_config(
                cfg, v["trusted_operation"]["name"], v["trusted_operation"]["action"], allowed_root
            )
        except (TrustedOperationPolicyError, OSError, ValueError) as exc:
            result = result_envelope(v["id"], request_sha, "rejected", {
                "message": f"trusted operation pre-approval verification failed: {exc}",
            })
            _persist_then_publish(result, local_result, finished_marker, name, cfg)
            return
        approval_command = (
            f"Trusted helper: {approved_op.executable}\\n"
            f"Action: {v['trusted_operation']['action']}\\n"
            f"SHA-256: {approved_op.executable_sha256}\\n"
            f"Permitted roots: {', '.join(str(root) for root in approved_op.permitted_roots)}"
        )
        if approved_op.name == "local-model":
            approval_command += (
                f"\nEnrolled model policy: {write_plan['local_model_policy_sha256']}"
                f"\nExact profile record: {write_plan['local_model_profile_sha256']}"
                f"\nExact typed request: {write_plan['local_model_request_sha256']}"
                "\nNetwork: local Ollama only; no model management or tool execution."
            )
            if v["trusted_operation"]["action"] == "generate":
                params = v["trusted_operation"]["parameters"]
                approval_command += (
                    f"\nModel: {params['model']}\nModel digest: {params['digest']}"
                    f"\nContext: {params['context']}; max output tokens: {params['max_tokens']}"
                    f"\nThinking: {params['thinking']}; timeout: {v['timeout']}s"
                    f"\nPrompt bytes: {local_model_prompt_bytes(params)}"
                )
            if write_plan["local_model_preapproved"]:
                confirmation = {"required": False, "category": "local_model",
                                "mode": "operator_installed_capability", "approved": True,
                                "message": "bounded local-model operation preapproved by owner policy"}
        if approved_op.name == "ssh-pinned-readonly":
            try:
                ssh_argv, _ = load_pinned_ssh_policy(
                    approved_op.permitted_roots[0],
                    v["trusted_operation"]["action"],
                )
            except (SSHPolicyError, OSError, IndexError) as exc:
                result = result_envelope(v["id"], request_sha, "rejected", {
                    "message": "pinned SSH action cannot be reviewed: " + str(exc),
                })
                _persist_then_publish(result, local_result, finished_marker, name, cfg)
                return
            if len(ssh_argv[-1]) > 1024:
                result = result_envelope(v["id"], request_sha, "rejected", {
                    "message": "SSH profile command too long for meaningful operator review",
                })
                _persist_then_publish(result, local_result, finished_marker, name, cfg)
                return
            approval_command += (
                f"\\nRemote destination: {ssh_argv[-2]}"
                f"\\nExact reviewed remote command: {ssh_argv[-1]}"
            )
    # Installation-time consent applies only to these exact pinned,
    # read-only SSH helper actions. Every other trusted operation must still
    # pass the independent native operator approval gate.
    if (v.get("trusted_operation") is not None
            and v["trusted_operation"]["name"] == "ssh-pinned-readonly"
            and not pinned_ssh_material_unchanged(v, cfg, write_plan)):
        result = result_envelope(v["id"], request_sha, "rejected", {
            "message": "pinned SSH policy or known-host material changed since operator installation; re-provision locally",
            "policy_reason": "ssh_policy_pin_mismatch",
        })
        _persist_then_publish(result, local_result, finished_marker, name, cfg)
        return
    if pinned_ssh_readonly_preapproved(v, cfg, write_plan):
        category = None
        confirmation = {
            "required": False, "category": "pinned_ssh_readonly",
            "mode": "operator_installed_capability", "approved": True,
            "message": "fixed read-only action preapproved at installation",
        }
    if conversation_inspection_preapproved(v, cfg, write_plan):
        category = None
        confirmation = {
            "required": False, "category": "conversation_readonly_inspection",
            "mode": "operator_installed_capability", "approved": True,
            "message": "exact non-mutating action preapproved by local operator",
        }
    if (operator_confirmation_mode(cfg) == 'menu' and (v.get('conversation_key') or v.get('permission_requested'))
            and write_plan['effective'] in ('repository', 'read_only')):
        category = category or 'conversation_' + write_plan['effective']
    permission = None
    if category is not None:
        if operator_confirmation_mode(cfg) == 'menu':
            permission = permission_context(v, write_plan, category, approval_command)
            permission['request_sha256'] = request_sha
            if v['stdin']:
                # Readable UTF-8 input is shown separately. For binary input retain exact
                # bytes, label their representation and never silently truncate.
                try:
                    input_text = v['stdin'].decode('utf-8', errors='strict')
                    if any(ord(c) < 32 and c not in '\n\t' for c in input_text):
                        raise UnicodeError('binary control bytes')
                    approval_command += '\n\nStandard input (UTF-8 text):\n' + input_text
                except UnicodeError:
                    approval_command += '\n\nStandard input (binary, exact base64):\n' + base64.b64encode(v['stdin']).decode()
        try:
            confirmation = request_operator_confirmation(
                request_id=v["id"], cwd=v["cwd"], command=approval_command, category=category, cfg=cfg,
                explanation=v.get("explanation"),
                **({'context': permission} if permission else {}),
            )
        except (OSError, ValueError, KeyError):
            if permission is None:
                raise
            confirmation = {"approved": False, "required": True, "mode": "menu",
                            "category": category, "message": "Local permission state could not be verified"}
        if not confirmation["approved"]:
            result = result_envelope(v["id"], request_sha, "rejected", {
                "cwd": str(v["cwd"]),
                "message": confirmation["message"],
                "write_scope": public_write_plan(write_plan),
                "operator_confirmation": confirmation,
            })
            _persist_then_publish(result, local_result, finished_marker, name, cfg)
            return
        # Approval does not grant arbitrary network/credential access to a raw
        # shell, which could circumvent mandatory repository-visibility policy.
        # Trusted Git lifecycle capabilities have separate restricted network access.

    trusted_argv = None
    execution_cwd = v["cwd"]
    execution_stdin = v["stdin"]
    if v.get("trusted_operation") is not None:
        try:
            installed_op = registered_operation_from_config(
                cfg, v["trusted_operation"]["name"], v["trusted_operation"]["action"], allowed_root
            )
            if (installed_op.executable_sha256 != write_plan.get("trusted_operation_sha256")
                    or [str(root) for root in installed_op.permitted_roots] != write_plan.get("trusted_operation_roots")):
                raise TrustedOperationPolicyError("trusted operation changed after approval")
            trusted_argv = [
                str(installed_op.executable), v["trusted_operation"]["action"],
                *(str(root) for root in installed_op.permitted_roots),
            ]
            if installed_op.name == "local-model":
                # Actual policy and service recheck happens under the shared
                # native-profile gate immediately before durable admission.
                execution_cwd = installed_op.executable.parent
            if installed_op.name == "conversation-workflows":
                if not conversation_helper_matches_release(installed_op, cfg):
                    raise TrustedOperationPolicyError("conversation workflow release changed after approval")
                trusted_argv = [sys.executable, "-I", *trusted_argv]
                execution_cwd = installed_op.executable.parent
        except (TrustedOperationPolicyError, OSError, ValueError) as exc:
            result = result_envelope(v["id"], request_sha, "rejected", {
                "message": f"trusted helper integrity changed before execution: {exc}",
                "operator_confirmation": confirmation,
            })
            _persist_then_publish(result, local_result, finished_marker, name, cfg)
            return

    model_locked = False
    model_gate = None
    profile_gate = None
    model_directory = None
    model_attempt = None
    model_service = None
    model_capture = None
    model_cancel_event = None
    model_verified = False
    model_refused = False
    project_gate = ExitStack()
    if write_plan.get("trusted_operation_name") == "local-model":
        model_locked = _LOCAL_MODEL_LOCK.acquire(blocking=False)
        if not model_locked:
            result = result_envelope(v["id"], request_sha, "rejected", {
                "message": "another bridge local-model operation is active",
                "policy_reason": "local_model_busy",
            })
            _persist_then_publish(result, local_result, finished_marker, name, cfg)
            return
    try:
        if model_locked:
            try:
                model_directory, model_gate = local_model_operation_gate(cfg)
                _, profile_path, _ = local_model_release_evidence(installed_op, cfg)
                profile_gate = _open_model_lock(profile_path.parent / ".local-model-profile.lock", shared=True)
                previous, _ = local_model_active(model_directory, cfg)
                if previous is not None and v["trusted_operation"]["action"] == "generate":
                    raise ValueError("previous local inference requires independent reconciliation")
                trusted_argv, execution_stdin, model_service = local_model_invocation(installed_op, cfg, v, write_plan)
                if v.get("project_model_binding") is not None:
                    from project_model_broker import admit_inference
                    if write_plan.get("project_model_binding") != v["project_model_binding"]:
                        raise ValueError("project binding changed after review")
                    project_gate.enter_context(admit_inference(sys.modules[__name__], cfg,
                                                               v["project_model_binding"], raw))
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
                result = result_envelope(v["id"], request_sha, "rejected", {
                    "message": f"local model admission refused: {exc}",
                    "policy_reason": "local_model_admission_hold",
                })
                _persist_then_publish(result, local_result, finished_marker, name, cfg)
                return
        try:
            with ExitStack() as admission:
                if permission:
                    root = menu_permission_root(cfg)
                    admission.enter_context(_open_model_lock(root / 'policy.lock', create=True, shared=True, blocking=True))
                    rules = permission_rules(root, permission['scope_id'])
                    grant = confirmation.get('permission_id')
                    if ((rules and rules[0]['decision'] == 'forever') or
                            (grant and not any(rule['payload_sha256'] == grant for rule in rules)) or
                            time.time() >= confirmation.get('expires_at', 0)):
                        result = result_envelope(v['id'], request_sha, 'rejected', {
                            'message': 'Permission denied, expired or revoked before admission'})
                        _persist_then_publish(result, local_result, finished_marker, name, cfg)
                        return
                atomic_create(started_marker, json.dumps({
                    "request_sha256": request_sha,
                    "started_at": time.time(),
                }, sort_keys=True).encode("utf-8"))
        except FileExistsError:
            # STARTED appeared after the earlier check: some other executor
            # admitted this request. Never run it a second time here.
            print(f"request {name}: STARTED already exists; refusing duplicate execution", flush=True)
            return

        def on_spawn(pgid: int, spawned_at: float) -> None:
            atomic_write(active_marker, json.dumps({
                "request_id": v["id"],
                "request_sha256": request_sha,
                "pgid": pgid,
                "spawned_at": spawned_at,
            }, sort_keys=True).encode("utf-8"))
            with _ACTIVE_LOCK:
                _ACTIVE[v["id"]] = {"pgid": pgid, "started_at": spawned_at, "name": name}

        try:
            if model_locked:
                if v["trusted_operation"]["action"] == "generate":
                    model_attempt = local_model_begin(model_directory, cfg, v, request_sha,
                                                      write_plan, model_service)
                    model_cancel_event = local_model_register_live(model_directory, cfg, model_attempt)
                # The exact policy was verified and STARTED is durable while
                # holding a shared profile lock. A later disable affects only
                # new admissions, not this admitted operation.
                project_gate.close()
                profile_gate.close()
                profile_gate = None
                from local_model import MAX_CAPTURE_BYTES
                model_capture = LocalModelStreamCapture(
                    request_dir / "model-stream.ndjson", min(max_output_bytes, MAX_CAPTURE_BYTES))
            if write_plan.get("effective") == "application_module":
                from application_module_dispatch import execute
                exec_result = execute(sys.modules[__name__], cfg,
                                      v["application_module"], write_plan["application_module_plan"],
                                      v["timeout"], v["operation_id"])
            elif write_plan.get("effective") == "project_model_evaluation":
                from project_model_broker import advance
                project_plan = {key: write_plan[key] for key in
                                ("project_model_evaluation", "project_policy_sha256",
                                 "project_model_profile_sha256", "project_model_policy_sha256")}
                exec_result = advance(sys.modules[__name__], cfg, v["project_model_evaluation"],
                                      project_plan, v["timeout"], on_spawn)
            elif write_plan.get("effective") == "local_model_control":
                exec_result = local_model_cancel(v, request_sha, cfg, write_plan)
            elif write_plan.get("effective") == "maintenance_proposal":
                exec_result = publish_update_proposal(v, request_sha, cfg, write_plan)
            else:
                exec_result = run_shell(
                    execution_cwd, v["command"], execution_stdin, v["timeout"],
                    cfg.get("shell", DEFAULT_SHELL), max_output_bytes,
                    request_id=v["id"],
                    caller_bridge_instance_id=cfg.get("bridge_instance_id"),
                    caller_drive_root_folder_id=cfg.get("drive_root_folder_id"),
                    caller_state_dir=cfg.get("state_dir"),
                    on_spawn=on_spawn,
                    sandbox_write_roots=write_plan["write_roots"],
                    sandbox_allow_network=write_plan.get("allow_network", True),
                    sandbox_read_roots=write_plan.get("read_roots"),
                    sandbox_deny_home_reads=bool(write_plan.get("deny_home_reads", False)),
                    argv_override=trusted_argv,
                    **({"on_stdout": model_capture.append} if model_capture is not None else {}),
                    **({"cancel_event": model_cancel_event} if model_cancel_event is not None else {}),
                )
            if model_cancel_event is not None:
                local_model_unregister_live(model_cancel_event)
            if model_locked:
                model_capture.close()
                try:
                    exec_result.update(model_stream_evidence(model_capture.path, write_plan, v,
                        preflight=model_attempt is not None and exec_result.get("exit_code") == 2))
                    if model_attempt is not None and exec_result.get("exit_code") == 2:
                        payload = local_model_preflight_result(exec_result, write_plan, v)
                        model_refused = True
                    else:
                        payload = local_model_worker_result(exec_result, write_plan, v)
                    if local_model_service_identity(cfg) != model_service:
                        raise ValueError("Ollama service identity changed during execution")
                    exec_result["local_model_receipt_verified"] = True
                    exec_result["local_model_result"] = payload
                    exec_result["local_model_reconciliation_required"] = False
                    model_verified = True
                except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                    model_refused = False
                    exec_result["local_model_receipt_verified"] = False
                    exec_result["local_model_reconciliation_required"] = model_attempt is not None
                    try:
                        exec_result.update(model_stream_evidence(model_capture.path, write_plan, v, partial=True))
                    except (OSError, ValueError, TypeError, KeyError):
                        pass
            if model_refused and model_verified:
                result = result_envelope(v["id"], request_sha, "rejected", {
                    "message": "verified preflight refusal; no inference submitted",
                    "write_scope": public_write_plan(write_plan), **exec_result})
            elif (exec_result.get("aborted_by_daemon_shutdown") or exec_result.get("streams_incomplete")
                    or (model_locked and not model_verified)):
                reason = ("daemon shutdown aborted a STARTED request; request was not replayed"
                          if exec_result.get("aborted_by_daemon_shutdown") else
                          "local model inference completion is uncertain; independent reconciliation required"
                          if model_attempt is not None and not model_verified else
                          "local model status could not be verified"
                          if model_locked and not model_verified else
                          "stdout/stderr/stdin drain incomplete after child exit; effect is indeterminate")
                result = result_envelope(v["id"], request_sha, "indeterminate", {
                    "cwd": str(v["cwd"]),
                    "message": reason,
                    **exec_result,
                })
            else:
                result = result_envelope(v["id"], request_sha, "completed", {
                    "cwd": str(v["cwd"]),
                    "write_scope": public_write_plan(write_plan),
                    **({"operator_confirmation": confirmation} if confirmation is not None else {}),
                    **exec_result,
                })
        except Exception as exc:
            partial_details = {}
            if model_capture is not None:
                model_capture.close()
                try:
                    partial_details = model_stream_evidence(model_capture.path, write_plan, v, partial=True)
                except (OSError, ValueError, TypeError, KeyError):
                    pass
            result = result_envelope(v["id"], request_sha, "indeterminate", {
                "message": f"execution raised after STARTED: {type(exc).__name__}: {exc}",
                **partial_details,
                **({"local_model_reconciliation_required": True} if model_attempt is not None else {}),
                "write_scope": public_write_plan(write_plan),
            })
        finally:
            if model_cancel_event is not None:
                local_model_unregister_live(model_cancel_event)
            active_marker.unlink(missing_ok=True)
            with _ACTIVE_LOCK:
                _ACTIVE.pop(v["id"], None)
        if model_attempt is not None and model_verified and result["status"] in ("completed", "rejected"):
            _persist_then_publish(result, local_result, finished_marker, name, cfg,
                                  after_local_persist=lambda: local_model_complete(
                                      model_directory, cfg, model_attempt, local_result))
        else:
            _persist_then_publish(result, local_result, finished_marker, name, cfg)
    finally:
        project_gate.close()
        if model_capture is not None:
            model_capture.close()
        if profile_gate is not None:
            profile_gate.close()
        if model_gate is not None:
            model_gate.close()
        if model_locked:
            _LOCAL_MODEL_LOCK.release()



def canonical_operation_payload(v: dict, cfg: dict) -> str:
    """Stable execution identity independent of Drive/transport request filename.

    The effective scope is included so the same operation cannot be replayed
    with broader authority after config or workspace state changes.
    """
    plan = resolve_write_plan(v, cfg)
    public = public_write_plan(plan)
    payload = {
        "cwd": str(v["cwd"]), "command": v["command"],
        **({"conversation_key": v["conversation_key"]} if v.get("conversation_key") else {}),
        "stdin_sha256": sha256_bytes(v["stdin"]),
        "timeout": v["timeout"], "explanation": v["explanation"],
        "requested_scope": v["write_scope"], "effective_scope": public,
    }
    return sha256_bytes(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8"))



def _verified_logical_original(state: Path, request_id: str,
                               operation_id: str, cfg: dict,
                               expected_digest: str,
                               expected_sha: str | None = None) -> dict | None:
    """Read a terminal logical source only when the request and markers agree.

    The separate write-ahead admission does not authenticate arbitrary local
    result bytes. A malformed/torn source must never be promoted into a
    successful replay. This is a bounded, read-only check; it cannot decide
    whether an indeterminate shell had external effects.
    """
    if not ID_RE.fullmatch(request_id):
        return None
    folder = state / "requests" / request_id
    raw_path = folder / "request.json"
    started = folder / "started.json"
    active = folder / "active.json"
    finished = folder / "finished.json"
    result = folder / "result.json"
    if (folder.is_symlink() or not folder.is_dir()
            or any(p.is_symlink() for p in
                   (raw_path, started, active, finished, result))
            or active.exists()
            or any(not p.is_file() for p in (raw_path, finished, result))):
        return None
    try:
        if (raw_path.stat().st_size > 2 * 1024 * 1024
                or finished.stat().st_size > 65536
                or result.stat().st_size > 48 * 1024 * 1024):
            return None
        raw = raw_path.read_bytes()
        request_sha = sha256_bytes(raw)
        request_data = load_json_bytes(raw)
        finish_data = load_json_bytes(finished.read_bytes())
        result_data = load_json_bytes(result.read_bytes())
        if not all(isinstance(x, dict) for x in
                   (request_data, finish_data, result_data)):
            return None
        # Hash-equal receipt markers do not prove that the source command is
        # the command admitted under this logical operation. All three could
        # refer to a replaced request. Bind the source to the immutable
        # write-ahead admission's canonical execution digest as well.
        validated = validate_request(
            request_data, request_id + ".json", Path(cfg["allowed_root"]),
            int(cfg.get("max_timeout_seconds", DEFAULT_MAX_TIMEOUT)),
            int(cfg.get("max_command_bytes", DEFAULT_MAX_COMMAND_BYTES)),
            int(cfg.get("max_stdin_bytes", DEFAULT_MAX_STDIN_BYTES)),
        )
        if canonical_operation_payload(validated, cfg) != expected_digest:
            return None
        status = result_data.get("status")
        if (request_data.get("id") != request_id
                or request_data.get("operation_id") != operation_id
                or status not in ("completed", "rejected", "indeterminate")
                or result_data.get("kind") != "result"
                or result_data.get("protocol") != 1
                or result_data.get("id") != request_id
                or result_data.get("request_sha256") != request_sha
                or finish_data.get("request_sha256") != request_sha
                or finish_data.get("status") != status
                or (expected_sha is not None and expected_sha != request_sha)):
            return None
        # Completed execution cannot lack STARTED. A pre-STARTED rejection
        # or an admission-only indeterminate may legitimately lack it.
        if status == "completed" and not started.is_file():
            return None
        if started.exists():
            if (not started.is_file() or started.stat().st_size > 65536
                    or _stored_sha(started) != request_sha):
                return None
        return result_data
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, RecursionError):
        return None


def process_one(name: str, cfg: dict) -> None:
    """Deduplicate logical operations across different late-arriving Drive IDs.

    Legacy requests without operation_id retain their per-request-ID journal.
    New clients provide operation_id explicitly. This is not a promise of
    exactly-once external effects; ambiguous executions stay indeterminate.
    """
    validate_request_name(name)
    fd, tmp = tempfile.mkstemp(prefix="lsb-prefetch-", suffix=".json")
    os.close(fd)
    prefetch = Path(tmp)
    try:
        _copy_request(cfg, f"requests/{name}", prefetch)
        raw = prefetch.read_bytes()
    finally:
        prefetch.unlink(missing_ok=True)
    if len(raw) > int(cfg.get("max_request_bytes", DEFAULT_MAX_REQUEST_BYTES)):
        _process_one_request(name, cfg, raw)
        return
    try:
        v = validate_request(load_json_bytes(raw), name, Path(cfg["allowed_root"]),
                             int(cfg.get("max_timeout_seconds", DEFAULT_MAX_TIMEOUT)),
                             int(cfg.get("max_command_bytes", DEFAULT_MAX_COMMAND_BYTES)),
                             int(cfg.get("max_stdin_bytes", DEFAULT_MAX_STDIN_BYTES)))
        operation_id = v.get("operation_id")
    except (ValueError, KeyError, TypeError):
        _process_one_request(name, cfg, raw)
        return
    if not operation_id:
        _process_one_request(name, cfg, raw)
        return
    try:
        digest = canonical_operation_payload(v, cfg)
    except Exception:
        _process_one_request(name, cfg, raw)
        return
    state = Path(cfg["state_dir"]).expanduser()
    opdir = state / "operations" / hashlib.sha256(operation_id.encode()).hexdigest()
    ensure_directory_durable(opdir, mode=0o700)
    opdir.chmod(0o700)
    lock = (opdir / "admission.lock").open("a+")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        admitted = opdir / "admitted.json"
        if admitted.exists():
            try:
                original = load_json_bytes(admitted.read_bytes())
            except (OSError, ValueError):
                original = None
            prior_id = original.get("original_request_id") if isinstance(original, dict) else None
            if (not isinstance(original, dict)
                    or original.get("operation_id") != operation_id
                    or not isinstance(prior_id, str)
                    or ID_RE.fullmatch(prior_id) is None):
                # Never resolve a persisted path through corrupt admission
                # metadata. The incoming transport ID is not an alternative
                # source of truth for the admitted original.
                status, details = "indeterminate", {"message": "logical operation admission record is corrupt; no replay"}
            elif original.get("payload_sha256") != digest:
                status, details = "rejected", {"message": "logical operation ID reused for conflicting canonical payload"}
                if v["id"] == prior_id:
                    # An attempt to reuse the ORIGINAL transport ID with
                    # different bytes must never replace its immutable
                    # STARTED/FINISHED/result evidence, including when the
                    # crash happened before any request folder existed.
                    request_dir = state / "requests" / v["id"]
                    if request_dir.is_symlink():
                        return
                    ensure_directory_durable(request_dir)
                    result = result_envelope(v["id"], sha256_bytes(raw), status, details)
                    _write_upload_delete(
                        result, request_dir / "logical-conflict-result.json", name, cfg
                    )
                    return
            else:
                if v["id"] == prior_id:
                    original_dir = state / "requests" / prior_id
                    original_path = original_dir / "result.json"
                    original_finished = original_dir / "finished.json"
                    original_started = original_dir / "started.json"
                    original_active = original_dir / "active.json"
                    original_request = original_dir / "request.json"
                    # Reconciliation must not follow linked or partial receipt
                    # paths, or overwrite a terminal result with unknown effects.
                    if (original_dir.is_symlink() or
                            any(p.is_symlink() for p in (
                                original_path, original_finished, original_started,
                                original_active, original_request))):
                        return
                    if original_path.is_file() and original_finished.is_file():
                        if _verified_logical_original(
                                state, prior_id, operation_id, cfg, digest,
                                sha256_bytes(raw)) is not None:
                            _publish_stored(original_path, name, cfg)
                        return
                    if original_path.exists() or original_finished.exists():
                        # A partially written terminal pair requires forensic
                        # reconciliation; never replace it automatically.
                        return
                    if original_started.exists():
                        # The legacy per-request recovery path contains a
                        # recorded active PGID and writes indeterminate, without
                        # executing STARTED a second time. It also checks SHA.
                        _process_one_request(name, cfg, raw)
                        return
                    if original_active.exists():
                        # ACTIVE without STARTED is corrupt and must not be
                        # silently discarded by this recovery branch.
                        return
                    # The admission is durable before STARTED and before the
                    # request folder is necessarily created. Returning here
                    # forever strands the original Drive request. Never try
                    # the shell; explicitly finish it as indeterminate.
                    ensure_directory_durable(original_dir)
                    if original_request.exists():
                        if not original_request.is_file() or (
                                original_request.stat().st_size > len(raw)
                                or original_request.read_bytes() != raw):
                            return
                    else:
                        atomic_write(original_request, raw)
                    result = result_envelope(v["id"], sha256_bytes(raw), "indeterminate", {
                        "message": "logical operation was admitted before a provable STARTED/FINISHED result; original request was not executed again",
                        "logical_operation_id": operation_id,
                        "original_request_id": prior_id,
                    })
                    _persist_then_publish(
                        result, original_path, original_finished, name, cfg
                    )
                    return
                original_dir = state / "requests" / prior_id
                terminal_path = original_dir / "result.json"
                finished = original_dir / "finished.json"
                prior = _verified_logical_original(state, prior_id, operation_id, cfg, digest)
                if prior is not None:
                    status = prior["status"]
                    details = {k: value for k, value in prior.items() if k not in
                               {"id", "protocol", "kind", "processed_at", "request_sha256", "status"}}
                    details.update({"logical_operation_id": operation_id, "original_request_id": prior_id,
                                    "replayed": True, "original_result_sha256": sha256_file(terminal_path)})
                else:
                    status, details = "indeterminate", {
                        "message": "logical operation source has no verifiable terminal/request pair; no replay",
                        "logical_operation_id": operation_id, "original_request_id": prior_id,
                    }
            request_sha = sha256_bytes(raw)
            result = result_envelope(v["id"], request_sha, status, details)
            request_dir = state / "requests" / v["id"]
            if request_dir.is_symlink():
                return
            ensure_directory_durable(request_dir)
            local_result = request_dir / "result.json"
            finished = request_dir / "finished.json"
            started = request_dir / "started.json"
            active = request_dir / "active.json"
            prior_request = request_dir / "request.json"
            if any(p.is_symlink() for p in (local_result, finished, started, active, prior_request)):
                return
            if local_result.exists() or finished.exists():
                if (local_result.is_file() and finished.is_file()
                        and _stored_sha(finished) == request_sha):
                    _publish_stored(local_result, name, cfg)
                elif local_result.exists() and finished.exists():
                    _write_upload_delete(
                        result_envelope(v["id"], request_sha, "rejected", {
                            "message": "request id was reused with different bytes or terminal metadata",
                        }),
                        request_dir / "logical-conflict-result.json", name, cfg,
                    )
                # A partial result/FINISHED pair is immutable evidence of
                # unknown effects. Never replace its other half automatically.
                return
            if started.exists():
                _process_one_request(name, cfg, raw)
                return
            if active.exists():
                # ACTIVE without a corresponding STARTED is a corrupt
                # process claim, not proof that a logical reply is safe.
                return
            if prior_request.exists():
                if not prior_request.is_file() or (
                        prior_request.stat().st_size > len(raw)
                        or prior_request.read_bytes() != raw):
                    _write_upload_delete(
                        result_envelope(v["id"], request_sha, "rejected", {
                            "message": "request id was reused with different bytes",
                        }),
                        request_dir / "logical-conflict-result.json", name, cfg,
                    )
                    return
            _persist_then_publish(result, local_result, finished, name, cfg)
            return
        atomic_write(admitted, json.dumps({
            "operation_id": operation_id, "payload_sha256": digest,
            "original_request_id": v["id"], "admitted_at": time.time(),
        }, sort_keys=True).encode("utf-8"))
        _process_one_request(name, cfg, raw)
    finally:
        lock.close()


def _auto_active_limit() -> int:
    cpus = os.cpu_count() or 2
    return max(4, min(DEFAULT_MAX_ACTIVE_CAP, cpus * 2))


def max_active_requests(cfg: dict) -> int:
    value = cfg.get("max_active_requests", "auto")
    if value == "auto":
        return _auto_active_limit()
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 256:
        raise ValueError("max_active_requests must be 'auto' or an integer in 1..256")
    return value


def load_config(path: Path) -> dict:
    cfg = json.loads(path.read_text("utf-8"))
    for key in ["remote", "allowed_root", "state_dir"]:
        if not isinstance(cfg.get(key), str) or not cfg[key]:
            raise ValueError(f"missing config key: {key}")
    folder = cfg.get("drive_root_folder_id")
    if folder is not None and folder != "" and (
            not isinstance(folder, str) or
            re.fullmatch(r"[A-Za-z0-9_-]{1,128}", folder) is None):
        raise ValueError("drive_root_folder_id must be a canonical Drive folder token")
    if not folder:
        if not isinstance(cfg.get("base_path"), str) or not cfg["base_path"]:
            raise ValueError("missing config key: base_path (or drive_root_folder_id)")
    if not Path(cfg["allowed_root"]).expanduser().resolve().is_dir():
        raise ValueError("allowed_root does not exist or is not a directory")
    shell = cfg.get("shell", DEFAULT_SHELL)
    if not isinstance(shell, str) or not Path(shell).is_absolute() or not Path(shell).is_file() or not os.access(shell, os.X_OK):
        raise ValueError("configured shell must be an existing absolute file")
    poll = cfg.get("poll_seconds", DEFAULT_POLL_SECONDS)
    if isinstance(poll, bool) or not isinstance(poll, (int, float)) or poll <= 0:
        raise ValueError("poll_seconds must be positive")
    for key, default in [
        ("max_timeout_seconds", DEFAULT_MAX_TIMEOUT),
        ("rclone_timeout_seconds", DEFAULT_RCLONE_TIMEOUT),
        ("max_request_bytes", DEFAULT_MAX_REQUEST_BYTES),
        ("max_command_bytes", DEFAULT_MAX_COMMAND_BYTES),
        ("max_stdin_bytes", DEFAULT_MAX_STDIN_BYTES),
        ("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES),
        ("operator_confirmation_timeout_seconds", DEFAULT_OPERATOR_CONFIRMATION_TIMEOUT),
    ]:
        value = cfg.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{key} must be a positive integer")
    max_active_requests(cfg)
    operator_confirmation_mode(cfg)
    return cfg


def _lock_digest(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


def _instance_lock_path(cfg: dict) -> Path:
    """Return a per-user lock path stable across state-dir/config migrations."""
    folder = cfg.get("drive_root_folder_id")
    if isinstance(folder, str) and folder.strip():
        identity = f"drive-mailbox:{folder.strip()}"
    else:
        # A missing canonical folder ID is not a safe production identity.
        # Legacy testing may use a remote + base path, but NEVER an instance ID.
        remote = str(cfg.get("remote", ""))
        base = str(cfg.get("base_path", ""))
        identity = f"mailbox:{remote}|{base}"
    lock_root = Path(tempfile.gettempdir()) / f"chatgpt-shell-bridge-{os.getuid()}"
    # Pure path derivation; _open_instance_lock_file performs owner-verified,
    # no-follow creation rather than chmodding pre-existing directories.
    return lock_root / f"{_lock_digest(identity)}.lock"


def _stable_instance_lock_path(cfg: dict) -> Path:
    # Canonical per-user location, independent of launchd TMPDIR.
    old_path = _instance_lock_path(cfg)
    return Path("/tmp") / old_path.parent.name / old_path.name


def _durable_lock_root() -> Path:
    # Temporary directories are periodically cleaned on macOS; an unlinked
    # lock file lets a later claimant flock a NEW inode while the old owner
    # still runs. This per-user location is never cleaned automatically.
    return Path.home() / ".local" / "state" / "local-executor-bridge-locks"


def _maintenance_hold(cfg: dict) -> dict | None:
    """Observe an independent local operator's persistent admission hold.

    A missing marker means ordinary service. Unreadable or malformed evidence
    blocks admission, but is never acknowledged as a valid drained hold.
    No request action creates, removes or changes this marker.
    """
    folder = cfg.get("drive_root_folder_id")
    if not isinstance(folder, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", folder):
        return None  # unpinned legacy/test config, not a qualified production keeper
    root = _durable_lock_root()
    name = "maintenance-" + _lock_digest("drive-mailbox:" + folder) + ".json"
    invalid = {"state": "invalid_hold"}
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        return invalid
    try:
        meta = os.fstat(root_fd)
        if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077 or root.resolve() != root):
            return invalid
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                    or meta.st_mode & 0o077 or meta.st_nlink != 1
                    or not 0 < meta.st_size < 4096):
                return invalid
            raw = stream.read(4096)
            final = os.fstat(stream.fileno())
            current = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            if (len(raw) != meta.st_size or
                    (meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns) !=
                    (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns) or
                    (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) !=
                    (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns)):
                return invalid
        def unique_pairs(pairs):
            obj = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError("duplicate hold key")
                obj[key] = value
            return obj
        obj = json.loads(raw, object_pairs_hook=unique_pairs)
        if (not isinstance(obj, dict) or set(obj) != {
                "schema", "kind", "drive_root_folder_id", "bridge_instance_id", "nonce"}
                or type(obj["schema"]) is not int or obj["schema"] != 1
                or obj["kind"] != "operator_maintenance_hold"
                or obj["drive_root_folder_id"] != folder
                or not isinstance(obj["bridge_instance_id"], str)
                or obj["bridge_instance_id"] != cfg.get("bridge_instance_id")
                or not isinstance(obj["nonce"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", obj["nonce"])):
            return invalid
        return {"state": "draining", "nonce": obj["nonce"],
                "hold_sha256": hashlib.sha256(raw).hexdigest()}
    except (OSError, ValueError, TypeError, RuntimeError):
        return invalid
    finally:
        os.close(root_fd)


def _maintenance_admission(cfg: dict, *, busy: bool) -> dict:
    hold = _maintenance_hold(cfg)
    if hold is None:
        return {"state": "open"}
    if hold["state"] == "draining" and not busy:
        return {**hold, "state": "drained"}
    return hold


def _mailbox_lock_identities(cfg: dict) -> list[str]:
    """Every identity under which any released build has locked this mailbox.

    Builds before the pinned-ID lock (v5 and early v6) locked
    ``instance:<bridge_instance_id>``; later v6 builds locked
    ``drive-mailbox:<root>``. Two such builds on one mailbox therefore held
    disjoint locks and both executed requests. Holding the union makes any
    historical build sharing the instance, root or named mailbox contend.
    """
    identities = []
    folder = cfg.get("drive_root_folder_id")
    if isinstance(folder, str) and folder.strip():
        identities.append(f"drive-mailbox:{folder.strip()}")
    remote, base = cfg.get("remote"), cfg.get("base_path")
    if not identities or (remote and base):
        identities.append(f"mailbox:{remote or ''}|{base or ''}")
    instance = cfg.get("bridge_instance_id")
    if isinstance(instance, str) and instance.strip():
        identities.append(f"instance:{instance.strip()}")
    return identities


def _mailbox_lock_paths(cfg: dict) -> list[Path]:
    lock_dir = f"chatgpt-shell-bridge-{os.getuid()}"
    roots = [Path(tempfile.gettempdir()) / lock_dir, Path("/tmp") / lock_dir,
             _durable_lock_root()]
    # /tmp and /private/tmp can name the same directory on macOS.
    # Deduplicate by canonical parent identity to avoid double-flocking an inode.
    unique_paths = {}
    for identity in _mailbox_lock_identities(cfg):
        for root in roots:
            path = root / f"{_lock_digest(identity)}.lock"
            unique_paths.setdefault(path.parent.resolve(strict=False) / path.name, path)
    return sorted(unique_paths.values(), key=str)


def _open_instance_lock_file(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    meta = path.parent.lstat()
    if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid()
            or meta.st_mode & 0o077):
        raise RuntimeError("bridge lock directory is not exclusively owned")
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or meta.st_nlink != 1):
            raise RuntimeError("bridge lock file is not a private regular file")
        return os.fdopen(fd, "r+")
    except BaseException:
        os.close(fd)
        raise


def _flock_lock_path(path: Path):
    handle = _open_instance_lock_file(path)
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise RuntimeError("another shell-bridge instance already holds the instance lock") from exc
    except BaseException:
        handle.close()
        raise
    meta = os.fstat(handle.fileno())
    return handle, (meta.st_dev, meta.st_ino)


def _record_lock_owner(handle) -> None:
    handle.seek(0)
    handle.truncate()
    handle.write("pid=" + str(os.getpid()) + chr(10))
    handle.flush()


class _HeldMailboxLocks:
    def __init__(self, held):
        # held: list of [path, handle, (st_dev, st_ino)]
        self.held = held
        self.superseded = []

    @property
    def files(self):
        return [handle for _, handle, _ in self.held]

    def verify(self) -> bool:
        """Confirm every lock path still names a flocked inode we hold.

        A path that was unlinked or replaced (for example by temporary-file
        cleanup) is re-asserted on its new inode. If another process already
        holds the new inode, exclusive ownership is lost: return False.
        """
        for entry in self.held:
            path, _, identity = entry
            try:
                meta = os.stat(path, follow_symlinks=False)
                if (meta.st_dev, meta.st_ino) == identity:
                    continue
            except FileNotFoundError:
                pass
            except OSError:
                return False
            try:
                handle, identity = _flock_lock_path(path)
            except (OSError, RuntimeError):
                return False
            _record_lock_owner(handle)
            # Keep the superseded descriptor: closing it gains nothing and a
            # lingering legacy claimant may still be blocked on that inode.
            self.superseded.append(entry[1])
            entry[1], entry[2] = handle, identity
        return True

    def close(self):
        for handle in reversed(self.files + self.superseded):
            handle.close()
        self.held.clear()
        self.superseded.clear()


def acquire_instance_lock(cfg: dict):
    # Hold every historical lock identity (pinned root, named mailbox and
    # bridge instance) in the launchd TMPDIR, the fixed /tmp directory and a
    # durable per-user directory until shutdown. Any build that ever served
    # this mailbox therefore contends for at least one of the same inodes.
    held = []
    try:
        for path in _mailbox_lock_paths(cfg):
            handle, identity = _flock_lock_path(path)
            held.append([path, handle, identity])
        for _, handle, _ in held:
            _record_lock_owner(handle)
        return _HeldMailboxLocks(held)
    except BaseException:
        for _, handle, _ in reversed(held):
            handle.close()
        raise



def _result_state_counts(cfg: dict) -> dict:
    root = Path(cfg["state_dir"]).expanduser() / "requests"
    out = {"started_without_finished": 0, "finished": 0,
           "indeterminate": 0, "unverifiable_finished": 0}
    if not root.exists():
        return out
    try:
        children = list(root.iterdir())
    except OSError:
        out["unverifiable_finished"] += 1
        return out
    for d in children:
        if d.is_symlink() or not d.is_dir():
            out["unverifiable_finished"] += 1
            continue
        started_marker = d / "started.json"
        result = d / "finished.json"
        if started_marker.is_symlink() or result.is_symlink():
            out["unverifiable_finished"] += 1
            continue
        started = started_marker.exists()
        finished = result.exists()
        if started and not finished:
            out["started_without_finished"] += 1
        if finished:
            out["finished"] += 1
            try:
                if result.is_symlink() or result.stat().st_size > 65536:
                    raise ValueError("unsafe finished marker")
                record = json.loads(result.read_text(encoding="utf-8"))
                status = record.get("status") if isinstance(record, dict) else None
                if status == "indeterminate":
                    out["indeterminate"] += 1
                elif status not in ("completed", "rejected"):
                    out["unverifiable_finished"] += 1
            except (OSError, UnicodeError, ValueError, TypeError):
                out["unverifiable_finished"] += 1
    return out


def _private_oauth_client_configured(cfg: dict) -> bool | None:
    """Return whether the rclone remote has its own client_id, without exposing it."""
    remote = str(cfg.get("remote", "")).rstrip(":")
    if not remote:
        return None
    safe_cfg = dict(cfg)
    # `rclone config redacted` is local config inspection; Drive backend flags do not apply.
    safe_cfg.pop("drive_root_folder_id", None)
    try:
        cp = run_rclone(["config", "redacted", remote], safe_cfg, check=False)
    except Exception:
        return None
    if cp.returncode != 0:
        return None
    text = (cp.stdout or b"").decode("utf-8", errors="replace")
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "client_id":
            return bool(value.strip())
    return False


class WakeLease:
    """Own one macOS idle-sleep assertion while executor work is active or in grace."""

    def __init__(self, cfg: dict):
        self.enabled = bool(cfg.get("wake_lease_enabled", True))
        self.grace_seconds = float(cfg.get("wake_grace_seconds", DEFAULT_WAKE_GRACE_SECONDS))
        self.caffeinate = Path(cfg.get("caffeinate_path", str(DEFAULT_CAFFEINATE))).expanduser()
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._state = "off"
        self._reason: str | None = None
        self._acquired_at: float | None = None
        self._idle_since: float | None = None
        self._release_at_mono: float | None = None

    def _ensure_process(self) -> None:
        if not self.enabled or self._proc is not None:
            return
        if sys.platform != "darwin" or not self.caffeinate.is_file() or not os.access(self.caffeinate, os.X_OK):
            return
        self._proc = subprocess.Popen(
            [str(self.caffeinate), "-i", "-w", str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._acquired_at = time.time()

    def acquire(self, reason: str) -> None:
        with self._lock:
            self._ensure_process()
            if self._proc is None:
                return
            self._state = "busy"
            self._reason = reason
            self._idle_since = None
            self._release_at_mono = None

    def enter_idle_grace(self) -> None:
        with self._lock:
            if self._proc is None or self._state == "grace":
                return
            self._state = "grace"
            self._reason = "idle_grace"
            self._idle_since = time.time()
            self._release_at_mono = time.monotonic() + max(0.0, self.grace_seconds)

    def tick(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is not None:
                self._proc = None
                self._state = "off"
                self._reason = None
                self._release_at_mono = None
            if self._proc is not None and self._release_at_mono is not None and time.monotonic() >= self._release_at_mono:
                self._release_locked()

    def _release_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._state = "off"
        self._reason = None
        self._idle_since = None
        self._release_at_mono = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._release_locked()

    def snapshot(self) -> dict:
        with self._lock:
            remaining = None
            if self._release_at_mono is not None:
                remaining = max(0.0, self._release_at_mono - time.monotonic())
            return {
                "enabled": self.enabled,
                "state": self._state,
                "reason": self._reason,
                "acquired_at": None if self._acquired_at is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._acquired_at)),
                "idle_since": None if self._idle_since is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._idle_since)),
                "grace_seconds": self.grace_seconds,
                "grace_remaining_seconds": None if remaining is None else round(remaining, 3),
                "mechanism": "caffeinate -i -w <daemon-pid>",
                "pid": None if self._proc is None else self._proc.pid,
            }


def installed_build_identity() -> dict:
    """Report the running code's manifest identity without asserting release acceptance.

    A manifest names the source revision, but does not authenticate itself. The
    identity is useful only when its recorded file digests match the installed
    code and an independent release record binds that build to qualification.
    """
    install = Path(__file__).resolve().parent
    manifest_path = install / "install-manifest.json"
    if not manifest_path.is_file():
        return {"build_source_commit": None, "build_manifest_sha256": None,
                "build_code_integrity": "unpackaged_source"}
    try:
        raw = manifest_path.read_bytes()
        manifest = json.loads(raw)
        expected = {
            "bridge_sha256": install / "bridge.py",
            "workspace_sha256": install / "workspace.py",
            "workspace_retirement_sha256": install / "workspace_retirement.py",
            "approval_helper_sha256": install / "approval_helper.py",
            "trusted_operations_sha256": install / "trusted_operations.py",
            "bridge_mailbox_inspector_sha256": install / "bridge_mailbox_inspector.py",
            "ssh_pinned_helper_sha256": install / "ssh_pinned_helper.py",
            "approval_app_info_sha256": install / "Local Executor Approval.app/Contents/Info.plist",
            "approval_app_executable_sha256": install / "Local Executor Approval.app/Contents/MacOS/local-executor-approval",
        }
        valid = manifest.get("schema") == 1
        source = manifest.get("source_commit")
        valid = valid and isinstance(source, str) and bool(re.fullmatch(r"[0-9a-f]{40}", source))
        for key, path in expected.items():
            if not path.is_file() or manifest.get(key) != hashlib.sha256(path.read_bytes()).hexdigest():
                valid = False
        # Newer releases also pin independent operator UI assets. Older
        # manifests remain readable; newly declared entries must match.
        optional = {
            "conversation_workflows_sha256": install / "conversation_workflows.py",
            "local_model_sha256": install / "local_model.py",
            "project_model_protocol_sha256": install / "project_model_protocol.py",
            "project_model_profiles_sha256": install / "project_model_profiles.py",
            "project_model_broker_sha256": install / "project_model_broker.py",
            "module_catalog_py_sha256": install / "module_catalog.py",
            "module_permissions_py_sha256": install / "module_permissions.py",
            "application_modules_py_sha256": install / "application_modules.py",
            "application_module_profiles_py_sha256": install / "application_module_profiles.py",
            "application_module_dispatch_py_sha256": install / "application_module_dispatch.py",
            "application_module_native_py_sha256": install / "application_module_native.py",
            "browser_visual_py_sha256": install / "browser_visual.py",
            "browser_visual_worker_mjs_sha256": install / "browser_visual_worker.mjs",
            "blender_inspection_py_sha256": install / "blender_inspection.py",
            "blender_edit_py_sha256": install / "blender_edit.py",
            "mail_fixture_py_sha256": install / "mail_fixture.py",
            "v6_consolidate_sha256": install / "v6_consolidate.py",
            "operator_stage_sha256": install / "operator_stage.py",
            "operator_quiescence_sha256": install / "operator_quiescence.py",
            "operator_retirement_sha256": install / "operator_retirement.py",
            "retirement_launcher_sha256": install / "Retire One Workspace.command",
            "maintenance_app_info_sha256":
                install / "Local Executor Maintenance.app/Contents/Info.plist",
            "maintenance_app_executable_sha256":
                install / "Local Executor Maintenance.app/Contents/MacOS/local-executor-maintenance",
        }
        for key, path in optional.items():
            if key in manifest and (
                    not path.is_file() or
                    manifest[key] != hashlib.sha256(path.read_bytes()).hexdigest()):
                valid = False
        return {"build_source_commit": source if isinstance(source, str) else None,
                "build_manifest_sha256": hashlib.sha256(raw).hexdigest(),
                "build_code_integrity": "matches_manifest" if valid else "mismatch"}
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {"build_source_commit": None, "build_manifest_sha256": None,
                "build_code_integrity": "manifest_invalid"}


def conversation_capabilities(cfg: dict) -> dict:
    """Advisory, non-secret inventory of currently valid installed actions.

    This is never authority: a request must still pass the descriptor checks,
    hash verification, scope resolution and native approval at execution time.
    Do not publish paths, executable digests, credentials or resource roots.
    """
    registered = cfg.get("trusted_operations", {})
    advertised = []
    # Malformed or huge operator configuration is not a reason to publish an
    # unbounded health payload or interrupt the daemon's heartbeat.
    if isinstance(registered, dict) and len(registered) <= 32:
        root = Path(cfg["allowed_root"]).expanduser().resolve()
        for name in sorted(registered, key=str):
            descriptor = registered[name]
            if not isinstance(name, str) or not isinstance(descriptor, dict):
                continue
            actions = descriptor.get("permitted_actions")
            if (not isinstance(actions, list) or not actions or len(actions) > 32
                    or not all(isinstance(action, str) for action in actions)):
                continue
            try:
                operation = registered_operation_from_config(
                    cfg, name, actions[0], root
                )
            except (TrustedOperationPolicyError, OSError, ValueError):
                # Invalid/missing/changed helpers are never advertised as
                # installed capabilities; their requests still fail closed.
                continue
            if operation.name == "conversation-workflows" and not conversation_helper_matches_release(operation, cfg):
                continue
            entry = {
                "name": operation.name,
                "actions": list(operation.permitted_actions),
                "approval": "operator_policy",
            }
            if (operation.name == "conversation-workflows"
                    and cfg.get("preapproved_conversation_inspection") is True):
                entry["preapproved_actions"] = sorted(
                    CONVERSATION_PREAPPROVED_ACTIONS.intersection(operation.permitted_actions)
                )
            if operation.name == "local-model":
                try:
                    policy, _, _ = local_model_policy_for_release(operation, cfg)
                except (OSError, ValueError, TypeError, KeyError):
                    continue
                entry["parameter_schema"] = 1
                if policy.schema == 2 and policy.allow_chat_messages:
                    entry["generation_parameter_schemas"] = [1, 2]
                    entry["response_formats"] = ["text", "json"]
                    entry["temperature_milli_range"] = [0, 2000]
                entry["service_checks"] = "verify_at_execution"
                try:
                    directory = _model_gate_directory(cfg, create=False)
                    active, _ = local_model_active(directory, cfg)
                    if active is not None:
                        entry["actions"] = ["status"]
                        entry["generation_state"] = "busy_or_reconciliation_required"
                    else:
                        entry["generation_state"] = "available_if_service_verified"
                except (OSError, ValueError, TypeError, KeyError):
                    entry["actions"] = ["status"]
                    entry["generation_state"] = "reconciliation_required"
                if policy.preapproved:
                    entry["preapproved_actions"] = list(entry["actions"])
            advertised.append(entry)
    try:
        from application_module_dispatch import discover_profiles
        module_capability = discover_profiles(sys.modules[__name__], cfg)
    except (OSError, ValueError, TypeError, KeyError, ImportError):
        module_capability = None
    try:
        local_model_control_context(cfg)
        model_control_capability = {"schema": 1, "actions": ["cancel"],
                                    "exact_target_required": True, "server_stop_not_guaranteed": True}
    except (OSError, ValueError, TypeError, KeyError):
        model_control_capability = None
    try:
        update_proposal_context(cfg)
        proposal_capability = {"schema": 1, "actions": ["propose-update"],
                               "service_changes": False, "operator_review_required": True}
    except (OSError, ValueError, TypeError, KeyError):
        proposal_capability = None
    try:
        from project_model_broker import discover_profiles
        project_capability = discover_profiles(sys.modules[__name__], cfg)
    except (OSError, ValueError, TypeError, KeyError, ImportError):
        project_capability = None
    return {
        "schema": 1,
        "advisory_only": True,
        **({"project_model_evaluations": project_capability} if project_capability else {}),
        **({"application_modules": module_capability} if module_capability else {}),
        **({"maintenance_proposals": proposal_capability} if proposal_capability else {}),
        **({"local_model_controls": model_control_capability} if model_control_capability else {}),
        "raw_shell": ["read_only", "repository"],
        "trusted_operations": advertised,
        "unbounded_system_shell": False,
        "production_maintenance": "operator_only",
        "worktree_retirement": "operator_only",
    }


def doctor(cfg: dict, *, probe_transport: bool = True) -> dict:
    info = {
        "protocol": PROTOCOL,
        "bridge_version": VERSION,
        **installed_build_identity(),
        "bridge_instance_id": cfg.get("bridge_instance_id"),
        "remote": cfg["remote"],
        "base_path": cfg.get("base_path"),
        "drive_root_folder_id": cfg.get("drive_root_folder_id"),
        "requests_folder_id": cfg.get("requests_folder_id"),
        "results_folder_id": cfg.get("results_folder_id"),
        "allowed_root": str(Path(cfg["allowed_root"]).expanduser().resolve()),
        "max_active_requests": max_active_requests(cfg),
        "operator_confirmation_mode": operator_confirmation_mode(cfg),
        "operator_confirmation_timeout_seconds": cfg.get("operator_confirmation_timeout_seconds", DEFAULT_OPERATOR_CONFIRMATION_TIMEOUT),
        "product_name": PRODUCT_NAME,
        "default_write_scope": "auto",
        "conversation_capabilities": conversation_capabilities(cfg),
        "raw_repository_network_default": "deny",
        "raw_home_read_default": "deny_except_allowed_root",
        "filesystem_sandbox_available": bool(sys.platform == "darwin" and SANDBOX_EXEC.is_file() and os.access(SANDBOX_EXEC, os.X_OK)),
        "filesystem_sandbox_path": str(SANDBOX_EXEC),
        "rclone_timeout_seconds": int(cfg.get("rclone_timeout_seconds", DEFAULT_RCLONE_TIMEOUT)),
        "state_dir": str(Path(cfg["state_dir"]).expanduser().resolve()),
        "state_counter_semantics": "current_state_dir_journal_snapshot",
        "health_interval_seconds": float(cfg.get("health_seconds", DEFAULT_HEALTH_SECONDS)),
        "health_stale_after_seconds": max(
            2.0 * float(cfg.get("health_seconds", DEFAULT_HEALTH_SECONDS)),
            float(cfg.get("health_seconds", DEFAULT_HEALTH_SECONDS))
            + float(cfg.get("rclone_timeout_seconds", DEFAULT_RCLONE_TIMEOUT))
            + 10.0,
        ),
        "health_staleness_semantics": "advisory; a stale heartbeat alone does not prove daemon death",
        "state": _result_state_counts(cfg),
    }
    with _ACTIVE_LOCK:
        info["active_requests"] = sorted(_ACTIVE)
    info["wake_lease"] = _WAKE_LEASE.snapshot() if _WAKE_LEASE is not None else {
        "enabled": bool(cfg.get("wake_lease_enabled", True)), "state": "off", "reason": None,
        "grace_seconds": float(cfg.get("wake_grace_seconds", DEFAULT_WAKE_GRACE_SECONDS)),
    }
    if probe_transport:
        try:
            cp = run_rclone(["version"], cfg, check=False)
            text = (cp.stdout or b"").decode("utf-8", errors="replace")
            info["rclone_version"] = text.splitlines()[0] if text else None
        except Exception as exc:
            info["rclone_version_error"] = str(exc)
        try:
            cp = run_rclone(["about", _target(cfg)], cfg, check=False)
            err = (cp.stderr or b"").decode("utf-8", errors="replace")
            info["drive_connectivity_ok"] = cp.returncode == 0
            info["shared_oauth_client_warning"] = "shared Google Drive client_id" in err
            if cp.returncode != 0:
                info["drive_error"] = err[-2000:]
        except Exception as exc:
            info["drive_connectivity_ok"] = False
            info["drive_error"] = str(exc)
        info["private_oauth_client_configured"] = _private_oauth_client_configured(cfg)
    return info


def publish_health(cfg: dict, *, admission: dict | None = None) -> None:
    state_dir = Path(cfg["state_dir"]).expanduser()
    payload = doctor(cfg, probe_transport=False)
    payload["kind"] = "shell_bridge_health"
    if admission is not None:
        payload["maintenance_admission"] = admission
    payload["publisher_pid"] = os.getpid()
    payload["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    local = state_dir / "health.json"
    atomic_write(local, json.dumps(payload, indent=2, sort_keys=True).encode("utf-8"))
    try:
        health_cfg = dict(cfg)
        health_cfg["rclone_timeout_seconds"] = min(5, int(cfg.get("rclone_timeout_seconds", DEFAULT_RCLONE_TIMEOUT)))
        if cfg.get("drive_root_folder_id"):
            copy_to_remote_cfg(local, health_cfg, "health.json")
        else:
            # Legacy helper has no cfg timeout override; v5 installations pin root ID.
            copy_to_remote(local, cfg["remote"], cfg["base_path"], "health.json")
    except Exception as exc:
        print(f"health publish error: {type(exc).__name__}: {exc}", flush=True)


def sweep_incomplete_processes(cfg: dict) -> int:
    """Contain any recorded process groups before polling after daemon restart.

    Do not manufacture FINISHED without the remote request bytes; process_one will
    publish the hash-bound indeterminate result when that request is rediscovered.
    """
    root = Path(cfg["state_dir"]).expanduser() / "requests"
    swept = 0
    if not root.is_dir():
        return swept
    for d in root.iterdir():
        if not d.is_dir() or not (d / "started.json").exists() or (d / "finished.json").exists():
            continue
        active = d / "active.json"
        if active.exists():
            _contain_recorded_active(active, d.name)
            active.unlink(missing_ok=True)
            swept += 1
    return swept


def _worker(name: str, cfg: dict, active_names: set[str], active_lock: threading.Lock, wake: WakeLease | None = None) -> None:
    try:
        process_one(name, cfg)
    except Exception as exc:
        print(f"request {name}: {type(exc).__name__}: {exc}", flush=True)
    finally:
        with active_lock:
            active_names.discard(name)
            if not active_names and wake is not None:
                wake.enter_idle_grace()


def _signal_shutdown(_signum, _frame):
    _SHUTDOWN.set()
    with _ACTIVE_LOCK:
        pgids = [int(v["pgid"]) for v in _ACTIVE.values() if v.get("pgid")]
    for pgid in pgids:
        _terminate_pgid(pgid)


def _drain_workers_before_unlock(threads: set[threading.Thread]) -> None:
    """Never release the mailbox lock while a request worker can still run.

    A five-second join timeout was unsafe: a worker may still be publishing a
    result or holding a side-effecting child process when a new daemon acquires
    the released lock. We deliberately prefer a held service during shutdown
    to two concurrently executing mailbox consumers.
    """
    for worker in list(threads):
        worker.join()


def daemon(config_path: Path) -> None:
    global _WAKE_LEASE
    cfg = load_config(config_path)
    lock_file = acquire_instance_lock(cfg)
    wake = WakeLease(cfg)
    _WAKE_LEASE = wake
    ensure_remote_dirs(cfg)
    if _result_state_counts(cfg).get("started_without_finished", 0):
        wake.acquire("recovery")
    swept = sweep_incomplete_processes(cfg)
    if swept:
        print(f"startup contained {swept} recorded incomplete process group(s)", flush=True)
    poll = float(cfg.get("poll_seconds", DEFAULT_POLL_SECONDS))
    limit = max_active_requests(cfg)
    health_seconds = float(cfg.get("health_seconds", DEFAULT_HEALTH_SECONDS))
    active_names: set[str] = set()
    active_lock = threading.Lock()
    threads: set[threading.Thread] = set()
    last_health = 0.0
    _SHUTDOWN.clear()
    old_handlers = {}
    lock_lost = False
    approval_startup_checked = False
    last_admission = None
    for sig in (signal.SIGTERM, signal.SIGINT):
        old_handlers[sig] = signal.signal(sig, _signal_shutdown)
    try:
        while not _SHUTDOWN.is_set():
            threads = {t for t in threads if t.is_alive()}
            if not lock_file.verify():
                # Another claimant may own the mailbox. Stop admitting new
                # requests at once, but let admitted work finish rather than
                # aborting it into an indeterminate result.
                print("MAILBOX_LOCK_LOST: stopping admission; draining admitted work", flush=True)
                lock_lost = True
                break
            if not approval_startup_checked:
                approval_startup_checked = True
                # Do this only after positive lock ownership. The existing
                # request approval path may still reopen a manually closed UI.
                approval_status = launch_idle_approval_app(cfg)
                print("APPROVAL_UI_STARTUP: " + approval_status, flush=True)
            names: list[str] = []
            try:
                if _maintenance_hold(cfg) is None:
                    names = list_requests_cfg(cfg)
                if names:
                    wake.acquire("request_queue")
                for name in names:
                    if _SHUTDOWN.is_set() or _maintenance_hold(cfg) is not None:
                        break
                    with active_lock:
                        if name in active_names:
                            continue
                        if len(active_names) >= limit:
                            break
                        active_names.add(name)
                    t = threading.Thread(target=_worker, args=(name, cfg, active_names, active_lock, wake), daemon=True)
                    threads.add(t)
                    t.start()
            except Exception as exc:
                print(f"poll error: {type(exc).__name__}: {exc}", flush=True)
            with active_lock:
                if not active_names and not names:
                    wake.enter_idle_grace()
            wake.tick()
            now = time.monotonic()
            # Observe only after the admission pass. A drained acknowledgement
            # requires every admitted worker, including result publication, to
            # have returned; it is not inferred from the running-child counter.
            with active_lock:
                busy = bool(active_names) or any(t.is_alive() for t in threads)
            admission = _maintenance_admission(cfg, busy=busy)
            if now - last_health >= health_seconds or admission != last_admission:
                publish_health(cfg, admission=admission)
                last_health = now
                last_admission = admission
            _SHUTDOWN.wait(poll)
    finally:
        if not lock_lost:
            _SHUTDOWN.set()
            _signal_shutdown(signal.SIGTERM, None)
        try:
            # This intentionally has no duration cap. A still-running request
            # worker makes a clean ownership handover impossible.
            _drain_workers_before_unlock(threads)
        finally:
            _SHUTDOWN.set()
            wake.close()
            _WAKE_LEASE = None
            lock_file.close()
            for sig, handler in old_handlers.items():
                signal.signal(sig, handler)
    if lock_lost:
        raise SystemExit(75)


def once(config_path: Path) -> None:
    cfg = load_config(config_path)
    lock_file = acquire_instance_lock(cfg)
    try:
        if _maintenance_hold(cfg) is not None:
            raise SystemExit(75)
        ensure_remote_dirs(cfg)
        for name in list_requests_cfg(cfg):
            if _maintenance_hold(cfg) is not None:
                raise SystemExit(75)
            process_one(name, cfg)
    finally:
        lock_file.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["daemon", "once", "doctor"])
    ap.add_argument("--config", required=True)
    args = ap.parse_args()
    path = Path(args.config).expanduser()
    if args.mode == "daemon":
        daemon(path)
    elif args.mode == "once":
        once(path)
    else:
        print(json.dumps(doctor(load_config(path)), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
