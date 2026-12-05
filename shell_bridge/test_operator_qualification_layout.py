"""CI-only: exercise the actual operator qualification runner with a local source.

The canonical snapshot transport and installed release identity are separately
tested. Here we intentionally substitute only source transport and release
verification; the scratch allocation, isolated environment, full core suite,
process supervision and failure report are real. Never operate live services.
"""
from pathlib import Path
import json
import os
import subprocess
import sys
from unittest.mock import patch

import operator_stage as stage

repo = Path(__file__).resolve().parents[1]
head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


def local_snapshot(parent, commit):
    assert commit == head
    dest = parent / "source"
    env = stage.git_env(stage.private_dir(parent / "git-home"))
    git = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    subprocess.run([*git, "clone", "--local", "--no-hardlinks", "--no-checkout",
                    str(repo), str(dest)], cwd=parent, env=env, check=True, timeout=120)
    subprocess.run([*git, "-C", str(dest), "checkout", "--detach", head],
                   cwd=parent, env=env, check=True, timeout=120)
    actual = subprocess.check_output([*git, "-C", str(dest), "rev-parse", "HEAD"],
                                     cwd=parent, env=env, text=True).strip()
    assert actual == head
    return dest


if __name__ == "__main__":
    with patch.object(stage, "plan_for"), patch.object(stage.v6, "verify_release"), \
         patch.object(stage, "verify_python"), patch.object(stage, "snapshot", side_effect=local_snapshot):
        result = stage.qualify(Path.home().resolve(), {"allowed_root": str(repo)},
                               head, "bridge-core-tests")
    print(json.dumps(result, sort_keys=True))
    sys.exit(0 if result.get("passed") is True and result.get("process_group_verified") is True else 3)
