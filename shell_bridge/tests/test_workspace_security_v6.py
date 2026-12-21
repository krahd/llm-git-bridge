import importlib.util
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("workspace_v6", ROOT / "workspace.py")
workspace = importlib.util.module_from_spec(spec); spec.loader.exec_module(workspace)

class WorkspaceV6SecurityTests(unittest.TestCase):
    def test_profile_denies_network_and_other_home_reads(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            # Not necessarily a Git repo; profile must still confine to cwd + temp.
            profile = workspace._workspace_sandbox_profile(p, p)
            self.assertIn("(deny network*)", profile)
            self.assertIn("(deny file-read*", profile)
            self.assertIn(str(Path.home().resolve()), profile)

    def test_profile_allows_only_required_literal_home_ancestor_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve() / 'home with "quotes"'
            repo = home / "projects" / "repo"
            common = home / "canonical" / "repo" / ".git"
            gitdir = common / "worktrees" / "job"
            outside = Path(td).resolve() / "outside"
            scratch = outside / "scratch"
            roots = [repo, gitdir, common, outside]
            with patch.object(workspace.Path, "home", return_value=home), \
                    patch.object(workspace, "_workspace_git_roots", return_value=roots):
                profile = workspace._workspace_sandbox_profile(repo, scratch)
            expected = {home, home / "projects", home / "canonical",
                        home / "canonical" / "repo"}
            clause = "(allow file-read-metadata " + " ".join(
                f'(literal "{workspace._sbpl_string(str(p))}")'
                for p in sorted(expected, key=str)) + ")"
            self.assertIn(clause, profile)
            self.assertEqual(profile.count("(allow file-read-metadata "), 1)
            self.assertIn(f'(deny file-read* (subpath "{workspace._sbpl_string(str(home))}"))', profile)
            self.assertIn("(deny file-write*)", profile)
            self.assertIn("(deny network*)", profile)
            self.assertNotIn(f'(literal "{workspace._sbpl_string(str(home.parent))}")', profile)
            self.assertNotIn(f'(literal "{workspace._sbpl_string(str(outside))}")', profile)
            self.assertNotIn(f'(allow file-read* (subpath "{workspace._sbpl_string(str(home))}")', profile)

    def test_profile_outside_home_does_not_add_unneeded_metadata_grant(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            home, repo, scratch = base / "home", base / "repo", base / "scratch"
            with patch.object(workspace.Path, "home", return_value=home), \
                    patch.object(workspace, "_workspace_git_roots", return_value=[repo]):
                profile = workspace._workspace_sandbox_profile(repo, scratch)
            self.assertNotIn("(allow file-read-metadata ", profile)


@unittest.skipUnless(
    sys.platform == "darwin" and workspace.SANDBOX_EXEC.is_file()
    and os.environ.get("_LOCAL_EXECUTOR_NESTED_VALIDATION") != "1",
    "direct macOS workspace sandbox required",
)
class WorkspaceNodeSandboxTests(unittest.TestCase):
    """Exercise the real child policy, with fixtures inside its denied home."""

    def _node(self):
        node = shutil.which("node")
        if node is None:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                self.fail("direct hosted Mac workspace sandbox test requires Node")
            self.skipTest("independently installed Node runtime absent")
        return str(Path(node).resolve())

    def _git(self, root, *args):
        return subprocess.run(
            ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args],
            text=True, capture_output=True, check=True, timeout=20,
            env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull,
                 "GIT_CONFIG_SYSTEM": os.devnull},
        ).stdout.strip()

    def _exercise(self, linked):
        node = self._node()
        # Ordinary tempfile fixtures outside the denied home missed the field
        # failure. Use our private fixture as that home, so Node itself may
        # live in the hosted runner's tool cache without unrelated privileges.
        # The actual production profile and child runner remain under test.
        with tempfile.TemporaryDirectory(prefix="workspace-node sandbox-", dir=Path.home()) as td, \
                socket.socket() as listener:
            fixture = Path(td).resolve()
            source = fixture / "projects" / "source with spaces"
            source.mkdir(parents=True)
            self._git(source, "init", "-q", "-b", "main")
            (source / "tracked.txt").write_text("tracked source\n")
            self._git(source, "add", "tracked.txt")
            self._git(source, "-c", "user.name=Fixture", "-c",
                      "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
            if linked:
                repo = fixture / "worktrees" / "job with spaces"
                self._git(source, "worktree", "add", "--detach", str(repo), "HEAD")
            else:
                repo = source
            private = fixture / "private.txt"
            private.write_text("private fixture data")
            private_dir = fixture / "private directory"
            private_dir.mkdir()
            (repo / "private-link").symlink_to(private)
            common = Path(self._git(repo, "rev-parse", "--git-common-dir"))
            if not common.is_absolute():
                common = repo / common
            common = common.resolve()
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            config = {
                "fixture": str(fixture), "private": str(private),
                "privateDir": str(private_dir), "commonHead": str(common / "HEAD"),
                "port": listener.getsockname()[1], "repo": str(repo),
                "ancestors": [str(p) for p in repo.parents if p.is_relative_to(fixture)],
            }
            (repo / "fixture.json").write_text(json.dumps(config))
            body = r'''
const input = JSON.parse(fs.readFileSync("fixture.json", "utf8"));
const denied = fn => { try { fn(); return false; }
  catch (e) { return e.code === "EPERM" || e.code === "EACCES"; } };
const checks = {
  entrypoint: fs.realpathSync(process.argv[1]) === path.join(input.repo, path.basename(process.argv[1])),
  source: fs.readFileSync("tracked.txt", "utf8") === "tracked source\n",
  git: fs.readFileSync(input.commonHead, "utf8").startsWith("ref:"),
  ancestors: input.ancestors.every(p => fs.statSync(p).isDirectory()),
  privateData: denied(() => fs.readFileSync(input.private)),
  privateMetadata: denied(() => fs.statSync(input.privateDir)),
  ancestorListing: denied(() => fs.readdirSync(input.fixture)),
  escapedSymlink: denied(() => fs.readFileSync("private-link")),
  outsideWrite: denied(() => fs.writeFileSync(path.join(input.fixture, "escaped-write"), "bad"))
};
fs.writeFileSync("permitted-write", "allowed");
checks.repoWrite = fs.readFileSync("permitted-write", "utf8") === "allowed";
fs.writeFileSync(path.join(process.env.TMPDIR, "permitted-scratch"), "scratch");
checks.scratchWrite = fs.readFileSync(path.join(process.env.TMPDIR, "permitted-scratch"), "utf8") === "scratch";
checks.network = await new Promise(resolve => {
  const client = net.connect({host: "127.0.0.1", port: input.port});
  client.once("error", e => { client.destroy(); resolve(e.code === "EPERM" || e.code === "EACCES"); });
  client.once("connect", () => { client.destroy(); resolve(false); });
  client.setTimeout(2000, () => { client.destroy(); resolve(false); });
});
console.log(JSON.stringify(checks));
'''
            scripts = {
                "entry.cjs": 'const fs=require("node:fs"), path=require("node:path"), net=require("node:net");\n'
                             + '(async () => {\n' + body + '\n})().catch(e => { console.error(e); process.exitCode=1; });\n',
                "entry.mjs": 'import fs from "node:fs"; import path from "node:path"; import net from "node:net";\n' + body,
            }
            expected = {key: True for key in (
                "entrypoint", "source", "git", "ancestors", "privateData",
                "privateMetadata", "ancestorListing", "escapedSymlink", "outsideWrite",
                "repoWrite", "scratchWrite", "network",
            )}
            for filename, script in scripts.items():
                with self.subTest(layout="linked" if linked else "repository", entrypoint=filename):
                    (repo / filename).write_text(script)
                    with patch.object(workspace.Path, "home", return_value=fixture):
                        rc, stdout, stderr = workspace._run_job_shell(
                            "/bin/bash", shlex.join([node, filename]), repo, 20)
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(json.loads(stdout), expected)
                    self.assertFalse((fixture / "escaped-write").exists())
                    self.assertEqual(private.read_text(), "private fixture data")

    def test_node_repository_entrypoints_preserve_home_and_network_boundaries(self):
        self._exercise(linked=False)

    def test_node_linked_worktree_entrypoints_preserve_home_and_network_boundaries(self):
        self._exercise(linked=True)

if __name__ == "__main__": unittest.main()
