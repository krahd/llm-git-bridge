"""Hosted-only diagnostic for an early sandboxed Node loader abort.

Never launch project code or accept user paths. All variants execute only
the runner's installed Node --version with networking disabled. These are
diagnostic substitutions, not production sandbox profiles or acceptance.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import bridge
import project_model_broker as broker


def main():
    if (sys.platform != "darwin" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise RuntimeError("only disposable hosted Mac diagnostics are allowed")
    runtime = Path(shutil.which("node")).resolve(strict=True)
    env = {"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        agent = home / "repo"
        bundle = home / "sealed"
        agent.mkdir()
        bundle.mkdir()
        record = {"runtime": {"path": str(runtime)}, "driver": "driver.mjs"}
        argv = broker.driver_argv(bridge, home, agent, bundle, record)
        profile = argv[2]
        launcher = argv[3:argv.index("--permission")]
        variants = [
            ("production", profile, launcher),
            ("direct_exec", profile, [str(runtime)]),
            ("without_general_read_data_deny", profile.replace("(deny file-read-data)", ""), launcher),
            ("without_process_exec_deny", profile.replace("(deny process-exec)", ""), launcher),
            ("without_process_fork_deny", profile.replace("(deny process-fork)", ""), launcher),
            ("without_write_deny", profile.replace("(deny file-write*)", ""), launcher),
            ("network_deny_only", "(version 1)(allow default)(deny network*)", launcher),
            ("network_deny_and_read_data_deny",
             "(version 1)(allow default)(deny network*)(deny file-read-data)" +
             '(allow file-read-data (subpath "/System") (subpath "/usr") (subpath "/private/preboot/Cryptexes/OS") (subpath "' +
             bridge._sbpl_string(str(runtime.parent.parent)) + '"))', launcher),
        ]
        for name, rules, command in variants:
            p = subprocess.Popen([str(bridge.SANDBOX_EXEC), "-p", rules, *command, "--version"],
                                 cwd=bundle, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            stdout, stderr = p.communicate(timeout=10)
            print(json.dumps({"diagnostic_only": True, "name": name, "pid": p.pid,
                              "exit": p.returncode, "stdout": stdout[:500].decode("utf-8", "replace"),
                              "stderr": stderr[:2000].decode("utf-8", "replace")}), flush=True)
            if p.returncode < 0:
                # Query only this disposable process's exact PID. A missing
                # record is not evidence that no sandbox denial occurred.
                predicate = f'eventMessage CONTAINS "node({p.pid})" OR eventMessage CONTAINS "env({p.pid})"'
                try:
                    log = subprocess.run(["/usr/bin/log", "show", "--last", "1m", "--style", "compact",
                                          "--predicate", predicate], env=env,
                                         capture_output=True, timeout=8)
                    print(log.stdout[:4000].decode("utf-8", "replace"), flush=True)
                except subprocess.TimeoutExpired:
                    print("bounded log query timed out", flush=True)


if __name__ == "__main__":
    main()
