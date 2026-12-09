"""Actual macOS Seatbelt restrictions for the local-model worker."""
from pathlib import Path
import os
import socket
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge


@unittest.skipUnless(sys.platform == "darwin", "macOS Seatbelt only")
class ModelSandboxTests(unittest.TestCase):
    def test_actual_profile_allows_only_selected_listener_and_no_home_access(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as allowed, socket.socket() as denied:
            home = Path(tmp).resolve()
            root = home / "repo"
            root.mkdir()
            private = home / "private.txt"
            private.write_text("private")
            source = root / "source.txt"
            source.write_text("agent-controlled code")
            helper = home / "release" / "worker.py"
            helper.parent.mkdir()
            helper.write_text("fixture")
            for listener in (allowed, denied):
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
            port = allowed.getsockname()[1]
            other = denied.getsockname()[1]
            profile = bridge._local_model_sandbox_profile(home, helper, root, port=port)
            self.assertIn('localhost:11434', bridge._local_model_sandbox_profile(home, helper, root))
            code = """
import errno, socket, sys
from pathlib import Path
allowed, denied, helper, private, source, write = sys.argv[1:]
with socket.create_connection(('127.0.0.1', int(allowed)), timeout=2):
    pass
try:
    with socket.create_connection(('127.0.0.1', int(denied)), timeout=2):
        raise AssertionError('unexpected network authority')
except OSError as exc:
    assert exc.errno in (errno.EACCES, errno.EPERM), repr(exc)
assert Path(helper).read_text() == 'fixture'
for path in (private, source):
    try:
        Path(path).read_text()
    except PermissionError:
        pass
    else:
        raise AssertionError('unexpected read authority')
try:
    Path(write).write_text('bad')
except PermissionError:
    pass
else:
    raise AssertionError('unexpected write authority')
print('LOCAL_MODEL_SANDBOX_VERIFIED')
"""
            cp = subprocess.run([str(bridge.SANDBOX_EXEC), "-p", profile, "/usr/bin/env", "-i",
                                 "PATH=/usr/bin:/bin", sys.executable, "-I", "-S", "-B", "-c", code,
                                 str(port), str(other), str(helper), str(private), str(source), str(home/"write")],
                                cwd=Path("/"), capture_output=True, text=True, timeout=15)
            self.assertEqual(cp.returncode, 0, cp.stderr)
            self.assertEqual(cp.stdout.strip(), "LOCAL_MODEL_SANDBOX_VERIFIED")
            self.assertFalse((home/"write").exists())


if __name__ == "__main__":
    unittest.main()
