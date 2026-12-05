import csv
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from tw_storage import CSV_FIELDS, SEEN_LIMIT, Storage


def entry(tweet_id="1"):
    return {"tweet_id": tweet_id, "username": "u", "created_at": "2026-01-01T00:00:00.000Z", "text": "hello, world",
            "mentions_ticker_or_meme": False, "candidate_terms": "", "tone": "neutral", "summary": "Greeting.",
            "analysis_ok": True, "logged_at": "2026-01-01T00:00:01+00:00", "extra": "ignored"}


class StorageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(str(Path(self._tmp.name) / "data"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_creates_data_dir(self):
        self.assertTrue(self.storage.dir.is_dir())

    def test_empty_state_defaults(self):
        state = self.storage.load_state()
        self.assertEqual(state, {"user_ids": {}, "since_id": {}, "seen": [], "baselined": []})

    def test_state_roundtrip_and_seen_limit(self):
        state = self.storage.load_state()
        state["user_ids"]["u"] = "42"
        state["seen"] = [str(i) for i in range(SEEN_LIMIT + 50)]
        self.storage.save_state(state)
        loaded = self.storage.load_state()
        self.assertEqual(loaded["user_ids"], {"u": "42"})
        self.assertEqual(len(loaded["seen"]), SEEN_LIMIT)
        self.assertEqual(loaded["seen"][-1], str(SEEN_LIMIT + 49))
        self.assertFalse(list(self.storage.dir.glob("*.tmp")))

    def test_corrupt_state_is_ignored(self):
        self.storage.state_path.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.storage.load_state()["seen"], [])
        self.assertTrue(self.storage.state_path.with_name("state.json.corrupt").exists())

    def test_jsonl_rejects_duplicate_object_keys_without_truncating_record(self):
        raw = b'{"tweet_id":"first","tweet_id":"second"}'
        self.storage.json_path.write_bytes(raw)

        with self.assertRaisesRegex(ValueError, "duplicate JSON object key"):
            self.storage.read_log()

        self.assertEqual(self.storage.json_path.read_bytes(), raw)

    def test_state_with_duplicate_keys_is_preserved_as_corrupt_backup(self):
        self.storage.state_path.write_text(
            '{"seen":[],"seen":["ambiguous"]}', encoding="utf-8"
        )

        self.assertEqual(self.storage.load_state()["seen"], [])
        self.assertTrue(
            self.storage.state_path.with_name("state.json.corrupt").exists()
        )

    def test_append_entry_writes_json_and_csv(self):
        self.storage.append_entry(entry("1"))
        self.storage.append_entry(entry("2"))
        log = self.storage.read_log()
        self.assertEqual([e["tweet_id"] for e in log], ["1", "2"])
        self.assertEqual(len(self.storage.json_path.read_text(encoding="utf-8").splitlines()), 2)
        rows = list(csv.DictReader(self.storage.csv_path.read_text(encoding="utf-8").splitlines()))
        self.assertEqual(len(rows), 2)
        self.assertEqual(list(rows[0].keys()), CSV_FIELDS)
        self.assertEqual(rows[0]["text"], "hello, world")

    def test_csv_export_neutralizes_formula_like_untrusted_fields(self):
        malicious = entry("formula")
        malicious["text"] = " =HYPERLINK(\\\"https://example.invalid\\\",\\\"open\\\")"
        malicious["summary"] = "\\t=1+1"
        malicious["candidate_terms"] = "@SUM(1,1)"

        self.storage.append_entry(malicious)
        rows = list(csv.DictReader(self.storage.csv_path.read_text(encoding="utf-8").splitlines()))
        self.assertEqual(rows[0]["text"], "'" + malicious["text"])
        self.assertEqual(rows[0]["summary"], "'" + malicious["summary"])
        self.assertEqual(rows[0]["candidate_terms"], "'" + malicious["candidate_terms"])

        # A full rebuild must apply the same protection as incremental append.
        self.storage.export_csv()
        rebuilt = list(csv.DictReader(self.storage.csv_path.read_text(encoding="utf-8").splitlines()))
        self.assertEqual(rebuilt[0]["text"], "'" + malicious["text"])

    def test_has_tweet_uses_the_canonical_log(self):
        self.assertFalse(self.storage.has_tweet("1"))
        self.storage.append_entry(entry("1"))
        self.assertTrue(self.storage.has_tweet("1"))
        self.assertFalse(self.storage.has_tweet("2"))

    def test_duplicate_tweet_id_is_idempotent_and_repairs_csv(self):
        self.storage.append_entry(entry("1"))
        self.storage.append_entry(entry("1"))
        self.storage.csv_path.unlink()

        restarted = Storage(str(self.storage.dir))
        restarted.append_entry(entry("1"))

        self.assertEqual([item["tweet_id"] for item in restarted.read_log()], ["1"])
        rows = list(csv.DictReader(self.storage.csv_path.read_text(encoding="utf-8").splitlines()))
        self.assertEqual([row["tweet_id"] for row in rows], ["1"])

    def test_legacy_json_array_is_read_and_migrated_on_append(self):
        self.storage.legacy_json_path.write_text(json.dumps([entry("old")]), encoding="utf-8")
        self.storage.append_entry(entry("new"))
        self.assertEqual(
            [item["tweet_id"] for item in self.storage.read_log()],
            ["old", "new"],
        )
        rows = list(csv.DictReader(self.storage.csv_path.read_text(encoding="utf-8").splitlines()))
        self.assertEqual([row["tweet_id"] for row in rows], ["old", "new"])

    def test_incomplete_jsonl_tail_is_repaired_before_append(self):
        valid = json.dumps(entry("1"), separators=(",", ":"))
        self.storage.json_path.write_text(valid + chr(10) + "{" + "broken", encoding="utf-8")
        self.assertEqual([item["tweet_id"] for item in self.storage.read_log()], ["1"])
        self.storage.append_entry(entry("2"))
        self.assertEqual([item["tweet_id"] for item in self.storage.read_log()], ["1", "2"])

    def test_read_log_survives_corrupt_file(self):
        self.storage.json_path.write_text("oops", encoding="utf-8")
        self.assertEqual(self.storage.read_log(), [])

    def test_append_repairs_stale_csv_from_canonical_json(self):
        self.storage.append_entry(entry("1"))
        self.storage.csv_path.write_text("partial,csv\n", encoding="utf-8")
        self.storage.append_entry(entry("2"))
        rows = list(csv.DictReader(self.storage.csv_path.read_text(encoding="utf-8").splitlines()))
        self.assertEqual([row["tweet_id"] for row in rows], ["1", "2"])

    def test_same_size_csv_header_edit_with_restored_mtime_is_detected(self):
        self.storage.append_entry(entry("1"))
        stat = self.storage.csv_path.stat()
        original = self.storage.csv_path.read_bytes()
        damaged = original.replace(b"tweet_id", b"tweet_ix", 1)
        self.assertEqual(len(damaged), len(original))
        self.storage.csv_path.write_bytes(damaged)
        os.utime(
            self.storage.csv_path,
            ns=(stat.st_atime_ns, stat.st_mtime_ns),
        )

        self.storage.append_entry(entry("2"))

        rows = list(csv.DictReader(self.storage.csv_path.read_text(encoding="utf-8").splitlines()))
        self.assertEqual([row["tweet_id"] for row in rows], ["1", "2"])

    def test_csv_write_failure_is_repaired_from_jsonl_on_next_append(self):
        self.storage.append_entry(entry("1"))
        with patch.object(csv.DictWriter, "writerow", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.storage.append_entry(entry("2"))

        self.storage.append_entry(entry("3"))
        rows = list(csv.DictReader(self.storage.csv_path.read_text(encoding="utf-8").splitlines()))
        self.assertEqual([row["tweet_id"] for row in rows], ["1", "2", "3"])

    def test_atomic_writes_leave_no_temporary_files(self):
        self.storage.append_entry(entry("1"))
        self.storage.save_state(self.storage.load_state())
        self.assertEqual(list(self.storage.dir.glob("*.tmp")), [])
        self.assertEqual(list(self.storage.dir.glob(".*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
