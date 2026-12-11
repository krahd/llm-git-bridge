"""Exercise native release identity on a disposable, complete fixture."""
import hashlib
import json
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
COMMIT = "a" * 40


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o600)
    return hashlib.sha256(data).hexdigest()


class NativeIdentityTests(unittest.TestCase):
    def test_native_gate(self):
        source = (ROOT / "maintenance_app.swift").read_text()
        prefix = source.split("/// Independent operator UI.", 1)[0]
        artifacts = dict(re.findall(r'"([^"\n]+)": "([^"\n]+_sha256)"', prefix.split("static let artifacts = [",1)[1].split("]",1)[0]))
        self.assertGreaterEqual(len(artifacts), 15)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "home"
            home.mkdir(mode=0o700)
            base = home / ".local/share/local-executor-bridge-releases" / COMMIT
            cfg = home / ".config/local-executor-bridge-releases" / COMMIT / "config.json"
            root = home / "repos"
            state = home / ".local/state/chatgpt-shell-bridge"
            root.mkdir()
            state.mkdir(parents=True)
            runtime = Path("/usr/bin/true").resolve()
            manifest = {"source_commit": COMMIT, "maintenance_python_path": str(runtime),
                        "maintenance_python_sha256": hashlib.sha256(runtime.read_bytes()).hexdigest()}
            manifest["config_sha256"] = put(cfg, json.dumps({"allowed_root": str(root), "state_dir": str(state)}).encode())
            info = {"CFBundleIdentifier": "net.laurenzo.local-executor-maintenance."+COMMIT,
                    "MaintenanceSourceCommit": COMMIT, "MaintenancePythonPath": str(runtime),
                    "MaintenanceControllerPath": str(base/"v6_consolidate.py"),
                    "MaintenanceStagePath": str(base/"operator_stage.py"),
                    "MaintenanceQuiescencePath": str(base/"operator_quiescence.py"),
                    "MaintenanceWorkflowPath": str(base/"conversation_workflows.py"),
                    "MaintenanceWorkspacePath": str(base/"workspace.py"),
                    "MaintenanceStateDir": str(state), "MaintenanceAllowedRoot": str(root)}
            launch = {"Label": "net.laurenzo.local-executor-bridge",
                      "ProgramArguments": [str(runtime),str(base/"bridge.py"),"daemon","--config",str(cfg)]}
            for relative, key in artifacts.items():
                data = plistlib.dumps(info) if key == "maintenance_app_info_sha256" else (
                    plistlib.dumps(launch) if key == "launchagent_plist_sha256" else b"fixture")
                manifest[key] = put(base/relative, data)
            put(base/"install-manifest.json", json.dumps(manifest).encode())
            plan = home / "Library/Application Support/llm-git-bridge/operator-plans" / (COMMIT + ".json")
            put(plan, json.dumps({"release_commit": COMMIT, "release_dir": str(base),
                                  "state_dir": str(state),
                                  "keeper_label": "net.laurenzo.local-executor-bridge"}).encode())
            plan.parent.chmod(0o700)
            driver = r'''
func test() {
    let home = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
    let commit = String(repeating: "a", count: 40)
    let python = "/Library/Frameworks/Python.framework/Versions/3.11/bin/python3.11"
    precondition(ReleaseIdentity.trustedMode(python, owner: 0, group: 80, mode: 0o775, system: true))
    precondition(ReleaseIdentity.trustedMode(python, owner: 0, group: 0, mode: 0o775, system: true))
    precondition(!ReleaseIdentity.trustedMode(python, owner: 0, group: 20, mode: 0o775, system: true))
    precondition(!ReleaseIdentity.trustedMode(python, owner: 501, group: 80, mode: 0o775, system: true))
    precondition(!ReleaseIdentity.trustedMode(python, owner: 0, group: 80, mode: 0o777, system: true))
    precondition(!ReleaseIdentity.trustedMode(python, owner: 0, group: 80, mode: 0o775, system: false))
    precondition(!ReleaseIdentity.trustedMode(python, owner: 0, group: 80, mode: 0o775, system: true, privateFile: true))
    precondition(!ReleaseIdentity.trustedMode("/Library/Frameworks/Python.framework-evil", owner: 0, group: 80, mode: 0o775, system: true))
    var messages: [String] = []
    precondition(ReleaseIdentity.canonical(home.path) == home.path)
    precondition(ReleaseIdentity.dirs(home, anchor: home))
    let verified = ReleaseIdentity.verify(home: home, commit: commit, report: { messages.append($0) })
    if verified == nil { fputs(messages.joined(separator: "\n") + "\n", stderr); exit(1) }
    let release = verified!
    precondition(release.acceptsUpdatePlan([release.plan]))
    precondition(!release.hasOtherInstalledReleaseHint())
    let health = URL(fileURLWithPath: release.state).appendingPathComponent("health.json")
    func writeHealth(_ installed: String, _ integrity: String) {
        let value = ["kind": "shell_bridge_health", "build_code_integrity": integrity,
                     "build_source_commit": installed]
        try! JSONSerialization.data(withJSONObject: value).write(to: health)
    }
    writeHealth(commit, "matches_manifest")
    precondition(!release.hasOtherInstalledReleaseHint())
    writeHealth(String(repeating: "b", count: 40), "matches_manifest")
    precondition(release.hasOtherInstalledReleaseHint())
    writeHealth("invalid", "matches_manifest")
    precondition(!release.hasOtherInstalledReleaseHint())
    writeHealth(String(repeating: "b", count: 40), "mismatch")
    precondition(!release.hasOtherInstalledReleaseHint())
    precondition(!release.acceptsUpdatePlan([]))
    precondition(!release.acceptsUpdatePlan([release.plan, release.plan]))
    precondition(!release.acceptsUpdatePlan([home.appendingPathComponent("unreviewed.json")]))
    precondition(!release.acceptsUpdatePlan([URL(string: "https://example.invalid/plan.json")!]))
    let planAlias = home.appendingPathComponent("plan-alias.json")
    try! FileManager.default.createSymbolicLink(at: planAlias, withDestinationURL: release.plan)
    precondition(!release.acceptsUpdatePlan([planAlias]))
    let original = try! Data(contentsOf: release.plan)
    try! Data("{}".utf8).write(to: release.plan)
    precondition(!release.acceptsUpdatePlan([release.plan]))
    try! original.write(to: release.plan)
    precondition(release.acceptsUpdatePlan([release.plan]))
    let alias = home.appendingPathComponent("alias")
    try! FileManager.default.createSymbolicLink(at: alias, withDestinationURL: verified!.base)
    precondition(!ReleaseIdentity.dirs(alias, anchor: home))
    let artifact = verified!.base.appendingPathComponent("workspace.py")
    try! Data("tampered".utf8).write(to: artifact)
    precondition(ReleaseIdentity.verify(home: home, commit: commit) == nil)
    precondition(!release.acceptsUpdatePlan([release.plan]))
}
test()
'''
            swift = Path(tmp)/"identity.swift"
            swift.write_text(prefix+driver)
            subprocess.run(["/usr/bin/xcrun", "swift", str(swift), str(home)], check=True, timeout=90)


if __name__ == "__main__":
    unittest.main()
