"""Real Seatbelt + Node permission checks for offline project code."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
import project_model_broker as broker


@unittest.skipUnless(sys.platform == "darwin", "macOS Seatbelt only")
class ProjectSandboxTests(unittest.TestCase):
    def test_actual_driver_cannot_read_unreviewed_data_write_spawn_or_use_loopback(self):
        node = shutil.which("node")
        if node is None:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                self.fail("direct hosted Mac sandbox test requires Node")
            self.skipTest("optional independently installed Node runtime absent")
        runtime = Path(node).resolve()
        version = subprocess.run([str(runtime), "--version"], capture_output=True, text=True,
                                 timeout=10, check=True).stdout.strip()
        if tuple(map(int, version.lstrip("v").split(".")[:2])) < (22, 13):
            if os.environ.get("GITHUB_ACTIONS") == "true":
                self.fail("direct hosted Mac sandbox test requires Node 22.13+")
            self.skipTest("Node 22.13+ required for project capability")
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside, socket.socket() as listener:
            home = Path(tmp).resolve()
            root = home / "repo"
            root.mkdir()
            bundle = home / "sealed"
            bundle.mkdir()
            private = home / "private.txt"
            private.write_text("private")
            external = Path(outside).resolve() / "unreviewed.txt"
            external.write_text("external")
            (root / "source.txt").write_text("source")
            (bundle / "approved.txt").write_text("approved")
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            script = """
import fs from "node:fs";
import net from "node:net";
import { spawnSync } from "node:child_process";
const input = JSON.parse(fs.readFileSync(0, "utf8"));
function blocked(fn) { try { fn(); return false; } catch { return true; } }
const checks = {
    approved: fs.readFileSync(new URL("./approved.txt", import.meta.url), "utf8") === "approved",
    private: blocked(() => fs.readFileSync(input.private)),
    source: blocked(() => fs.readFileSync(input.source)),
    external: blocked(() => fs.readFileSync(input.external)),
    write: blocked(() => fs.writeFileSync(new URL("./write", import.meta.url), "bad")),
    spawn: blocked(() => { const r = spawnSync("/usr/bin/true"); if (r.error) throw r.error; }),
    signal: blocked(() => process.kill(input.fixturePid, "SIGCONT"))
};
checks.loopback = await new Promise(resolve => {
    const client = net.connect({host:"127.0.0.1",port:input.port});
    client.once("error", () => { client.destroy(); resolve(true); });
    client.once("connect", () => { client.destroy(); resolve(false); });
    client.setTimeout(2000, () => { client.destroy(); resolve(false); });
});
console.log(JSON.stringify(checks));
"""
            (bundle / "driver.mjs").write_text(script)
            record = {"runtime": {"path": str(runtime)}, "driver": "driver.mjs"}
            argv = broker.driver_argv(bridge, home, root, bundle, record)
            # Distinguish early loader/runtime failure from project code
            # execution. Both probes use exactly the production restrictions.
            prefix = argv[:argv.index("--permission")]
            startup = subprocess.run([*prefix, "--version"], cwd=bundle,
                                     capture_output=True, text=True, timeout=10)
            self.assertEqual(startup.returncode, 0,
                             f"Node startup failed: {startup.stderr[:2000]}")
            self.assertEqual(startup.stdout.strip(), version)
            smoke = subprocess.run([*argv[:-1], "-e", "console.log('offline-runtime-ready')"],
                                   cwd=bundle, capture_output=True, text=True, timeout=10)
            self.assertEqual(smoke.returncode, 0,
                             f"Node permission startup failed: {smoke.stderr[:2000]}")
            self.assertEqual(smoke.stdout.strip(), "offline-runtime-ready")
            # Use an inert child owned by this test; SIGCONT has no harmful
            # effect if the restriction fails. Never target an ambient PID.
            fixture = subprocess.Popen(["/bin/sleep", "60"])
            try:
                data = json.dumps({"private": str(private), "source": str(root / "source.txt"),
                                   "external": str(external), "port": port, "fixturePid": fixture.pid})
                expected = {key: True for key in
                            ("approved", "private", "source", "external", "write",
                             "spawn", "signal", "loopback")}
                for name, command in (("production", argv),
                                      ("synthetic-seatbelt-only", [*prefix, argv[-1]])):
                    with self.subTest(layer=name):
                        # The second run omits Node permission mode solely for
                        # this fixed synthetic fixture; the OS profile itself
                        # is identical. Otherwise Node could mask OS defects.
                        cp = subprocess.run(command, cwd=bundle, input=data,
                                            capture_output=True, text=True, timeout=20)
                        self.assertEqual(cp.returncode, 0, cp.stderr)
                        self.assertEqual(json.loads(cp.stdout), expected)
                        self.assertFalse((bundle / "write").exists())
                        self.assertIsNone(fixture.poll())
            finally:
                fixture.terminate()
                fixture.wait(timeout=5)
