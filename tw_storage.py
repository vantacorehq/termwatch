"""Append-only JSONL event log, recoverable CSV export and atomic state storage."""

import csv
import hashlib
import json
import os
import tempfile
from pathlib import Path

CSV_FIELDS = [
    "tweet_id", "username", "created_at", "text", "mentions_ticker_or_meme",
    "candidate_terms", "tone", "summary", "analysis_ok", "logged_at",
]
SEEN_LIMIT = 1000


def _csv_safe_row(entry: dict) -> dict:
    """Neutralize spreadsheet formulas in untrusted text before CSV export."""
    safe = {}
    for field in CSV_FIELDS:
        value = entry.get(field, "")
        if isinstance(value, str):
            stripped = value.lstrip()
            if value.startswith(("\\t", "\\r", "\\n")) or stripped.startswith(("=", "+", "-", "@")):
                value = "'" + value
        safe[field] = value
    return safe


class _DuplicateJSONKey(ValueError):
    """Raised when a JSON object repeats a key and would otherwise be ambiguous."""


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJSONKey(f"duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def _fsync_directory(path: Path) -> None:
    if os.name != "posix":
        return
    directory_fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _atomic_write(path: Path, write_callback) -> None:
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as stream:
            write_callback(stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, path)
        _fsync_directory(path.parent)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def _write_json_atomic(path: Path, data) -> None:
    """Write state through a unique same-directory temporary file."""
    _atomic_write(path, lambda stream: json.dump(data, stream, indent=2, ensure_ascii=False))


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as stream:
            return json.load(stream, object_pairs_hook=_unique_json_object)
    except (ValueError, OSError):
        # Preserve damaged state for manual recovery instead of silently
        # overwriting the only copy on the next save.
        backup = path.with_name(path.name + ".corrupt")
        suffix = 1
        while backup.exists():
            backup = path.with_name(f"{path.name}.corrupt.{suffix}")
            suffix += 1
        os.replace(path, backup)
        return default


class Storage:
    def __init__(self, data_dir: str = "data"):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir / "state.json"
        self.json_path = self.dir / "sentiment_log.jsonl"
        self.legacy_json_path = self.dir / "sentiment_log.json"
        self.csv_path = self.dir / "sentiment_log.csv"
        self._known_ids: set[str] | None = None
        self._csv_ids: set[str] | None = None
        self._csv_signature: bytes | None = None

    def load_state(self) -> dict:
        state = _read_json(self.state_path, {})
        if not isinstance(state, dict):
            state = {}
        if not isinstance(state.get("user_ids"), dict):
            state["user_ids"] = {}
        if not isinstance(state.get("since_id"), dict):
            state["since_id"] = {}
        if not isinstance(state.get("seen"), list):
            state["seen"] = []
        if not isinstance(state.get("baselined"), list):
            state["baselined"] = []
        return state

    def save_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            raise ValueError("state must be a dictionary")
        normalized = dict(state)
        seen = normalized.get("seen", [])
        normalized["seen"] = list(seen)[-SEEN_LIMIT:] if isinstance(seen, list) else []
        _write_json_atomic(self.state_path, normalized)

    def _read_jsonl(self) -> list[dict]:
        if not self.json_path.exists():
            return []
        raw = self.json_path.read_bytes()
        lines = raw.splitlines(keepends=True)
        entries = []
        valid_bytes = 0

        for index, line in enumerate(lines):
            if not line.strip():
                valid_bytes += len(line)
                continue
            try:
                value = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_json_object)
            except (UnicodeDecodeError, ValueError) as error:
                if isinstance(error, _DuplicateJSONKey):
                    raise ValueError(
                        f"Corrupt JSONL event at line {index + 1}: {error}"
                    ) from error
                is_incomplete_tail = index == len(lines) - 1 and not line.endswith((b"\n", b"\r"))
                if is_incomplete_tail:
                    with open(self.json_path, "r+b") as stream:
                        stream.truncate(valid_bytes)
                    break
                raise ValueError(f"Corrupt JSONL event at line {index + 1}: {error}") from error
            if not isinstance(value, dict):
                raise ValueError(f"JSONL event at line {index + 1} is not an object")
            entries.append(value)
            valid_bytes += len(line)
        return entries

    def read_log(self) -> list:
        """Read legacy JSON-array data plus the append-only JSONL journal."""
        entries = []
        if self.legacy_json_path.exists():
            try:
                legacy = json.loads(
                    self.legacy_json_path.read_text(encoding="utf-8"),
                    object_pairs_hook=_unique_json_object,
                )
            except (OSError, ValueError) as error:
                raise ValueError(f"Cannot read legacy sentiment log: {error}") from error
            if not isinstance(legacy, list) or any(not isinstance(item, dict) for item in legacy):
                raise ValueError("Legacy sentiment log must contain a list of objects")
            entries.extend(legacy)
        entries.extend(self._read_jsonl())

        deduplicated = []
        seen = set()
        for entry in entries:
            tweet_id = str(entry.get("tweet_id", ""))
            if tweet_id and tweet_id in seen:
                continue
            if tweet_id:
                seen.add(tweet_id)
            deduplicated.append(entry)
        return deduplicated

    def _current_csv_signature(self) -> bytes | None:
        """Stream a content fingerprint so large exports do not need to fit in RAM."""
        digest = hashlib.sha256()
        try:
            with self.csv_path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        except FileNotFoundError:
            return None
        return digest.digest()

    def _load_csv_ids(self) -> set[str]:
        if not self.csv_path.exists() or self.csv_path.stat().st_size == 0:
            if self.read_log():
                self.export_csv()
                return self._csv_ids or set()
            self._csv_signature = self._current_csv_signature()
            return set()
        try:
            with open(self.csv_path, newline="", encoding="utf-8") as stream:
                reader = csv.DictReader(stream)
                if reader.fieldnames != CSV_FIELDS:
                    self.export_csv()
                    return self._csv_ids or set()
                rows = list(reader)
            ids = {str(row.get("tweet_id", "")) for row in rows if row.get("tweet_id")}
            if self._known_ids is not None and (ids != self._known_ids or len(rows) != len(ids)):
                self.export_csv()
                return self._csv_ids or set()
            self._csv_signature = self._current_csv_signature()
            return ids
        except (OSError, UnicodeDecodeError, csv.Error):
            self.export_csv()
            with open(self.csv_path, newline="", encoding="utf-8") as stream:
                return {
                    str(row.get("tweet_id", ""))
                    for row in csv.DictReader(stream)
                    if row.get("tweet_id")
                }

    def export_csv(self) -> None:
        """Rebuild the human-friendly CSV from the authoritative event log."""
        entries = self.read_log()

        def write(stream):
            writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(_csv_safe_row(item) for item in entries)

        _atomic_write(self.csv_path, write)
        self._csv_ids = {str(item["tweet_id"]) for item in entries if item.get("tweet_id")}
        self._csv_signature = self._current_csv_signature()

    def has_tweet(self, tweet_id: str) -> bool:
        """Check the canonical log so a crash before state.json is saved cannot trigger re-analysis."""
        if self._known_ids is None:
            self._known_ids = {
                str(item["tweet_id"])
                for item in self.read_log()
                if item.get("tweet_id")
            }
        return str(tweet_id) in self._known_ids

    def append_entry(self, entry: dict) -> None:
        """Idempotently append one event; JSONL is the source of truth.

        If a process stops between writing JSONL and CSV, the next append
        repairs the missing CSV row without duplicating the event.
        """
        if not isinstance(entry, dict):
            raise ValueError("entry must be a dictionary")
        tweet_id = str(entry.get("tweet_id", "")).strip()
        if not tweet_id:
            raise ValueError("entry must include a non-empty tweet_id")

        if self._known_ids is None:
            self._known_ids = {
                str(item["tweet_id"])
                for item in self.read_log()
                if item.get("tweet_id")
            }

        if tweet_id not in self._known_ids:
            encoded = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
            log_was_missing = not self.json_path.exists()
            with open(self.json_path, "a+b") as stream:
                if stream.tell() > 0:
                    stream.seek(0, os.SEEK_END)
                    stream.seek(stream.tell() - 1)
                    if stream.read(1) != b"\n":
                        stream.seek(0, os.SEEK_END)
                        stream.write(b"\n")
                stream.seek(0, os.SEEK_END)
                stream.write(encoded.encode("utf-8") + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            if log_was_missing:
                _fsync_directory(self.dir)
            self._known_ids.add(tweet_id)

        if self._csv_ids is None or self._csv_signature != self._current_csv_signature():
            self._csv_ids = self._load_csv_ids()
        if tweet_id not in self._csv_ids:
            write_header = not self.csv_path.exists() or self.csv_path.stat().st_size == 0
            try:
                with open(self.csv_path, "a", newline="", encoding="utf-8") as stream:
                    writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction="ignore")
                    if write_header:
                        writer.writeheader()
                    writer.writerow(_csv_safe_row(entry))
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                # JSONL is already durable. Force the next append to reconcile
                # the CSV from that canonical log, even if this write changed
                # no bytes and therefore left the file fingerprint unchanged.
                self._csv_ids = None
                self._csv_signature = None
                raise
            self._csv_ids.add(tweet_id)
            self._csv_signature = self._current_csv_signature()
