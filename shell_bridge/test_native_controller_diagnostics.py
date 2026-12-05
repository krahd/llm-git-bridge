"""Execute the native app's actual bounded process runner, without GUI clicks.

Fixed disposable children prove that nonzero results and diagnostics survive
the Foundation pipe, and that incomplete/oversized output never becomes success.
No operator controller, live service, or user files are touched.
"""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent


class NativeControllerDiagnostics(unittest.TestCase):
    def test_actual_native_process_runner(self):
        source = (ROOT / "maintenance_app.swift").read_text()
        block = source.split("private final class BoundedCapture {",1)[1].split(
            "// Read-only check of precisely the GUI startup identity",1)[0]
        driver = r'''
let cwd = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
let shell = URL(fileURLWithPath: "/bin/sh")
func run(_ command: String) -> (Int32, String) {
    runControllerProcess(executable: shell, arguments: ["-c",command], directory: cwd, home: cwd.path)
}
let good = run("printf 'qualification complete'")
precondition(good.0 == 0 && good.1 == "qualification complete")
let bad = run("printf 'test stdout\\n'; printf 'AF_UNIX failure marker\\n' >&2; exit 19")
precondition(bad.0 == 19 && bad.1.contains("test stdout") && bad.1.contains("AF_UNIX failure marker"))
let large = run("/usr/bin/yes x | /usr/bin/head -c 2100000")
precondition(large.0 == 3 && large.1.contains("oversized output") && large.1.utf8.count < 10000)
let missing = runControllerProcess(executable: cwd.appendingPathComponent("missing"),
    arguments: [], directory: cwd, home: cwd.path)
precondition(missing.0 == 3 && missing.1.contains("failed to start"))
print("NATIVE_CONTROLLER_DIAGNOSTICS_VERIFIED")
'''
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp).resolve()
            swift = directory / "main.swift"
            exe = directory / "native-diagnostics"
            swift.write_text("import Foundation\nprivate final class BoundedCapture {" + block + driver)
            subprocess.run(["/usr/bin/xcrun","swiftc",str(swift),"-o",str(exe)],check=True,timeout=90)
            completed = subprocess.run([str(exe),str(directory)],check=True,timeout=30,
                                       capture_output=True,text=True)
            self.assertIn("NATIVE_CONTROLLER_DIAGNOSTICS_VERIFIED",completed.stdout)


if __name__ == "__main__":
    unittest.main()
