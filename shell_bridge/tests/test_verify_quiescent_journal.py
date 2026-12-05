import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
import verify_quiescent_journal
from verify_quiescent_journal import verify, UnresolvedJournalError

CUTOVER = Path(__file__).resolve().parents[1] / "cutover.sh"
VERIFY = Path(__file__).resolve().parents[1] / "verify_quiescent_journal.py"


class QuiescentJournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"
        self.journal = self.state / "requests"
        self.journal.mkdir(parents=True)

    def record(self, name: str, status: str, *, started: bool = True):
        d = self.journal / name
        d.mkdir()
        sha = hashlib.sha256(name.encode()).hexdigest()
        if started:
            (d / "request.json").write_bytes(name.encode())
            (d / "started.json").write_text(json.dumps({"request_sha256": sha}))
        (d / "result.json").write_text(json.dumps(
            {"protocol": 1, "kind": "result", "id": name, "status": status,
             "request_sha256": sha}))
        (d / "finished.json").write_text(json.dumps(
            {"status": status, "request_sha256": sha}))
        return d

    def test_all_valid_finished_states_are_quiescent(self):
        self.record("success", "completed")
        self.record("rejected", "rejected", started=False)
        result = verify(self.state)
        self.assertEqual(result["finished"], 2)
        self.assertEqual(result["indeterminate"], 0)
        self.assertEqual(result["unverifiable_finished"], 0)
        self.assertEqual(result["started_without_finished"], 0)

    def test_finished_but_indeterminate_blocks_cutover(self):
        self.record("unresolved", "indeterminate")
        self.assertEqual(bridge._result_state_counts({"state_dir": str(self.state)})
                         ["started_without_finished"], 0)
        with self.assertRaisesRegex(UnresolvedJournalError, "indeterminate"):
            verify(self.state)
        result = subprocess.run([sys.executable, str(VERIFY), str(self.state)],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn("JOURNAL_HANDOVER_HOLD", result.stderr)

    def test_started_without_finished_is_not_quiescent(self):
        d = self.journal / "started"
        d.mkdir()
        (d / "started.json").write_text("{}")
        with self.assertRaisesRegex(UnresolvedJournalError, "unresolved"):
            verify(self.state)

    def test_corrupt_unknown_or_symlink_finished_blocks(self):
        for text in ("not json", '{"status":"unknown"}', "[]"):
            with self.subTest(text=text):
                d = self.journal / "corrupt"
                d.mkdir(exist_ok=True)
                (d / "finished.json").write_text(text)
                with self.assertRaises(UnresolvedJournalError):
                    verify(self.state)
                (d / "finished.json").unlink()
        d = self.journal / "corrupt"
        (d / "finished.json").symlink_to(self.journal / "missing")
        with self.assertRaises(UnresolvedJournalError):
            verify(self.state)

    def test_symlinked_or_nonexistent_state_rejected(self):
        link = self.state.parent / "linked"
        link.symlink_to(self.state, target_is_directory=True)
        with self.assertRaises(UnresolvedJournalError):
            verify(link)
        with self.assertRaises(UnresolvedJournalError):
            verify(self.state.parent / "missing")

    def test_finished_marker_without_result_must_hold(self):
        folder = self.record("lost-result", "completed")
        (folder / "result.json").unlink()
        with self.assertRaisesRegex(UnresolvedJournalError, "no matching local result"):
            verify(self.state)

    def test_persisted_result_without_finished_must_hold(self):
        folder = self.record("lost-finished", "completed")
        (folder / "finished.json").unlink()
        with self.assertRaisesRegex(UnresolvedJournalError, "no durable FINISHED"):
            verify(self.state)

    def test_mismatched_status_sha_and_request_id_must_hold(self):
        folder = self.record("mismatch", "completed")
        original = json.loads((folder / "result.json").read_text())
        for changes in (
            {"status": "rejected"},
            {"request_sha256": hashlib.sha256(b"other").hexdigest()},
            {"id": "different-id"},
            {"protocol": 2},
            {"kind": "unknown"},
        ):
            with self.subTest(changes=changes):
                (folder / "result.json").write_text(json.dumps({**original, **changes}))
                with self.assertRaisesRegex(UnresolvedJournalError, "disagree"):
                    verify(self.state)
        (folder / "result.json").write_text(json.dumps(original))

    def test_started_and_finished_request_sha_must_match(self):
        folder = self.record("started-sha", "completed")
        (folder / "started.json").write_text(json.dumps(
            {"request_sha256": hashlib.sha256(b"other").hexdigest()}))
        with self.assertRaisesRegex(UnresolvedJournalError, "request identities disagree"):
            verify(self.state)
        (folder / "started.json").unlink()
        (folder / "started.json").symlink_to(self.journal / "missing")
        with self.assertRaisesRegex(UnresolvedJournalError, "symlinked"):
            verify(self.state)

    def test_missing_modified_or_symlinked_executed_request_blocks_handover(self):
        folder = self.record("executed", "completed")
        request = folder / "request.json"
        request.unlink()
        with self.assertRaisesRegex(UnresolvedJournalError, "payload is absent"):
            verify(self.state)
        request.write_bytes(b"modified")
        with self.assertRaisesRegex(UnresolvedJournalError, "request bytes disagree"):
            verify(self.state)
        request.unlink()
        request.symlink_to(self.journal / "outside")
        with self.assertRaisesRegex(UnresolvedJournalError, "payload is absent or symlinked"):
            verify(self.state)

    def test_rejected_without_started_remains_quiescent_without_raw_request(self):
        self.record("rejected-no-start", "rejected", started=False)
        self.assertEqual(verify(self.state)["finished"], 1)

    def test_completed_without_started_is_not_a_prestart_rejection(self):
        self.record("lost-started", "completed", started=False)
        with self.assertRaisesRegex(UnresolvedJournalError, "no STARTED"):
            verify(self.state)

    def test_completed_logical_replay_requires_original_result_evidence(self):
        original = self.record("original", "completed")
        replay = self.record("logical-replay", "completed", started=False)
        original_result = original / "result.json"
        source_sha = hashlib.sha256(original_result.read_bytes()).hexdigest()
        replay_result = replay / "result.json"
        original_replay_data = json.loads(replay_result.read_text())
        valid_replay = {
            **original_replay_data,
            "replayed": True,
            "logical_operation_id": "logical-key",
            "original_request_id": "original",
            "original_result_sha256": source_sha,
        }
        replay_result.write_text(json.dumps(valid_replay))
        self.assertEqual(verify(self.state)["finished"], 2)
        for modifications, error in (
            ({"replayed": False}, "replay proof"),
            ({"original_request_id": "../escape"}, "replay proof"),
            ({"original_request_id": "logical-replay"}, "replay proof"),
            ({"logical_operation_id": ""}, "replay proof"),
            ({"original_result_sha256": "0" * 64}, "SHA disagrees"),
            ({"original_request_id": "missing"}, "source receipt is missing"),
        ):
            with self.subTest(modifications=modifications):
                replay_result.write_text(json.dumps({**valid_replay, **modifications}))
                with self.assertRaisesRegex(UnresolvedJournalError, error):
                    verify(self.state)
        replay_result.write_text(json.dumps(valid_replay))
        (original / "started.json").unlink()
        # Both receipts are now invalid. Which HOLD is reported first depends
        # on directory enumeration order (hash order on Linux ext4), so accept
        # either fail-closed diagnosis.
        with self.assertRaisesRegex(UnresolvedJournalError,
                                    "no STARTED|replay source receipt is missing"):
            verify(self.state)

    def test_completed_replay_does_not_accept_tampered_original(self):
        original = self.record("original", "completed")
        replay = self.record("logical-replay", "completed", started=False)
        replay_result = replay / "result.json"
        data = json.loads(replay_result.read_text())
        data.update({
            "replayed": True,
            "logical_operation_id": "logical-key",
            "original_request_id": "original",
            "original_result_sha256": hashlib.sha256(
                (original / "result.json").read_bytes()).hexdigest(),
        })
        replay_result.write_text(json.dumps(data))
        (original / "request.json").write_bytes(b"tampered")
        with self.assertRaisesRegex(UnresolvedJournalError, "request bytes disagree"):
            verify(self.state)

    def test_stale_active_marker_or_symlinked_result_holds(self):
        folder = self.record("active", "completed")
        active = folder / "active.json"
        active.write_text(json.dumps({"pgid": 123, "request_id": "active"}))
        with self.assertRaisesRegex(UnresolvedJournalError, "active process evidence"):
            verify(self.state)
        active.unlink()
        result = folder / "result.json"
        result.unlink()
        result.symlink_to(self.journal / "outside")
        with self.assertRaisesRegex(UnresolvedJournalError, "symlinked"):
            verify(self.state)

    def test_too_large_result_fails_before_read(self):
        # Real file-size boundary under the direct qualification runner's
        # inherited RLIMIT_FSIZE. Exercise the same production decision
        # without lifting the process resource ceiling.
        folder = self.record("oversize", "completed")
        path = folder / "result.json"
        with path.open("ab") as handle:
            handle.truncate(4097)
        original_read = Path.read_text
        def read_text(candidate, *args, **kwargs):
            if candidate == path:
                self.fail("oversized result was read before rejection")
            return original_read(candidate, *args, **kwargs)
        with patch.object(verify_quiescent_journal, "_MAX_RESULT_BYTES", 4096), \
             patch.object(Path, "read_text", read_text):
            with self.assertRaisesRegex(UnresolvedJournalError, "bounded audit"):
                verify(self.state)

    def test_production_result_size_limit_rejected_before_read(self):
        # Independently test the exact production threshold without creating
        # a file larger than the qualification runner permits.
        import os
        self.assertEqual(verify_quiescent_journal._MAX_RESULT_BYTES, 48 * 1024 * 1024)
        folder = self.record("production-oversize", "completed")
        path = folder / "result.json"
        original_stat, original_read = Path.stat, Path.read_text
        def stat_result(candidate, *args, **kwargs):
            value = original_stat(candidate, *args, **kwargs)
            if candidate != path:
                return value
            fields = list(value)
            fields[6] = 48 * 1024 * 1024 + 1
            return os.stat_result(fields)
        def read_text(candidate, *args, **kwargs):
            if candidate == path:
                self.fail("production oversized result was read before rejection")
            return original_read(candidate, *args, **kwargs)
        with patch.object(Path, "stat", stat_result), patch.object(Path, "read_text", read_text):
            with self.assertRaisesRegex(UnresolvedJournalError, "bounded audit"):
                verify(self.state)

    def test_more_than_ten_thousand_request_folders_are_not_truncated(self):
        # Regression: the existing production journal has >10,000 entries.
        # Empty directories carry no FINISHED claim and exercise enumeration
        # without inflating CI with 30,000 synthetic receipt files.
        self.record("completed", "completed")
        for index in range(10001):
            (self.journal / ("empty-%05d" % index)).mkdir()
        counters = verify(self.state)
        self.assertEqual(counters["finished"], 1)
        self.assertEqual(counters["started_without_finished"], 0)

    def test_large_journal_holds_at_bounded_entry_limit(self):
        for index in range(4):
            self.record("req-%d" % index, "completed")
        with patch.object(verify_quiescent_journal, "_MAX_JOURNAL_ENTRIES", 3):
            with self.assertRaisesRegex(UnresolvedJournalError, "entry audit limit"):
                verify(self.state)

    def test_large_journal_holds_at_wall_clock_budget(self):
        self.record("completed", "completed")
        with patch.object(verify_quiescent_journal, "_MAX_JOURNAL_AUDIT_SECONDS", -1):
            with self.assertRaisesRegex(UnresolvedJournalError, "wall-clock audit limit"):
                verify(self.state)

    def test_unfinished_started_remains_unsafe_in_streaming_scan(self):
        folder = self.journal / "pending-effect"
        folder.mkdir()
        (folder / "started.json").write_text("{}")
        with self.assertRaisesRegex(UnresolvedJournalError, "unresolved STARTED"):
            verify(self.state)

    def admission(self, *, operation_id="single-operation", source_id="original"):
        """Construct a bound, fully terminal logical admission for verifier tests."""
        original = self.record(source_id, "completed")
        payload = json.dumps({"protocol": 1, "id": source_id,
                              "operation_id": operation_id}).encode("utf-8")
        sha = hashlib.sha256(payload).hexdigest()
        (original / "request.json").write_bytes(payload)
        (original / "started.json").write_text(json.dumps({"request_sha256": sha}))
        (original / "finished.json").write_text(
            json.dumps({"status": "completed", "request_sha256": sha}))
        (original / "result.json").write_text(json.dumps(
            {"protocol": 1, "kind": "result", "id": source_id,
             "status": "completed", "request_sha256": sha}))
        opdir = self.state / "operations" / hashlib.sha256(operation_id.encode()).hexdigest()
        opdir.mkdir(parents=True)
        admitted = opdir / "admitted.json"
        admitted.write_text(json.dumps({
            "operation_id": operation_id, "original_request_id": source_id,
            "payload_sha256": hashlib.sha256(b"canonical-payload").hexdigest(),
        }))
        return original, admitted

    def test_complete_logical_admission_is_accepted(self):
        self.admission()
        self.assertEqual(verify(self.state)["finished"], 1)

    def test_admission_before_started_or_request_receipt_blocks_handover(self):
        # The admission is written before STARTED. Without this gate the
        # empty request journal was incorrectly certified as quiescent.
        opid = "crashed-before-start"
        opdir = self.state / "operations" / hashlib.sha256(opid.encode()).hexdigest()
        opdir.mkdir(parents=True)
        (opdir / "admitted.json").write_text(json.dumps({
            "operation_id": opid, "original_request_id": "never-recorded",
            "payload_sha256": hashlib.sha256(b"payload").hexdigest(),
        }))
        with self.assertRaisesRegex(UnresolvedJournalError, "no complete source receipt"):
            verify(self.state)

    def test_missing_or_linked_logical_admission_blocks_handover(self):
        original, admitted = self.admission()
        admitted.unlink()
        with self.assertRaisesRegex(UnresolvedJournalError, "missing an immutable admission"):
            verify(self.state)
        admitted.symlink_to(original / "result.json")
        with self.assertRaisesRegex(UnresolvedJournalError, "missing an immutable admission"):
            verify(self.state)

    def test_admission_source_mismatch_or_tamper_blocks_handover(self):
        original, admitted = self.admission()
        baseline = json.loads(admitted.read_text())
        for change in (
            {"operation_id": "different"},
            {"original_request_id": "not-the-original"},
            {"payload_sha256": "broken"},
        ):
            with self.subTest(change=change):
                admitted.write_text(json.dumps({**baseline, **change}))
                with self.assertRaises(UnresolvedJournalError):
                    verify(self.state)
        admitted.write_text(json.dumps(baseline))
        # The FINISHED request hash has not changed. A locally changed
        # operation_id may not silently inherit another operation's receipt.
        request = original / "request.json"
        request.write_text(json.dumps({"id": "original",
                                       "operation_id": "another-operation"}))
        new_sha = hashlib.sha256(request.read_bytes()).hexdigest()
        (original / "started.json").write_text(json.dumps({"request_sha256": new_sha}))
        (original / "finished.json").write_text(
            json.dumps({"status": "completed", "request_sha256": new_sha}))
        (original / "result.json").write_text(json.dumps({
            "protocol": 1, "kind": "result", "id": "original",
            "status": "completed", "request_sha256": new_sha}))
        with self.assertRaisesRegex(UnresolvedJournalError, "identities disagree"):
            verify(self.state)

    def test_logical_admission_directory_symlink_blocks_handover(self):
        operations = self.state / "operations"
        operations.symlink_to(self.state.parent, target_is_directory=True)
        with self.assertRaisesRegex(UnresolvedJournalError, "symlinked"):
            verify(self.state)

    def test_cutover_checks_journal_before_and_after_old_owner_shutdown(self):
        content = CUTOVER.read_text()
        gate = 'verify_quiescent_journal.py" "$LEGACY_STATE_DIR"'
        # Both v5 and v6 source restorations independently reverify the
        # old journal on a failed/ambiguous stop. Plus pre-stop and
        # post-stop admission checks, there are four full gates.
        self.assertEqual(content.count(gate), 4)
        first = content.index(gate)
        stop = content.index('# Stop old consumers first.')
        second = content.rindex(gate)
        boot = content.index('launchctl bootstrap "gui/${UID_NOW}" "$NEW_PLIST"')
        self.assertLess(first, stop)
        self.assertLess(stop, second)
        self.assertLess(second, boot)


if __name__ == "__main__":
    unittest.main()
