"""Files written by the tracker: JSON log, CSV log and a small state file."""

import csv
import json
import os
import tempfile
from pathlib import Path

CSV_FIELDS = [
    "tweet_id", "username", "created_at", "text", "mentions_ticker_or_meme",
    "candidate_terms", "tone", "summary", "analysis_ok", "logged_at",
]
SEEN_LIMIT = 1000  # how many analyzed tweet IDs to remember


def _atomic_write(path: Path, writer) -> None:
    """Write beside the destination, flush it, then atomically replace the file."""
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            writer(stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def _write_json_atomic(path: Path, data) -> None:
    """Replace JSON atomically; a failed write leaves the previous file intact."""
    _atomic_write(
        path,
        lambda stream: json.dump(data, stream, indent=2, ensure_ascii=False),
    )


def _write_csv_atomic(path: Path, entries: list[dict]) -> None:
    """Rebuild the CSV snapshot from the canonical JSON log atomically."""
    def write(stream):
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(entries)

    _atomic_write(path, write)


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


class Storage:
    def __init__(self, data_dir: str = "data"):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir / "state.json"
        self.json_path = self.dir / "sentiment_log.json"
        self.csv_path = self.dir / "sentiment_log.csv"

    def load_state(self) -> dict:
        state = _read_json(self.state_path, {})
        if not isinstance(state, dict):
            state = {}
        state.setdefault("user_ids", {})
        state.setdefault("since_id", {})
        state.setdefault("seen", [])
        state.setdefault("baselined", [])
        return state

    def save_state(self, state: dict) -> None:
        state = dict(state)
        state["seen"] = list(state.get("seen", []))[-SEEN_LIMIT:]
        _write_json_atomic(self.state_path, state)

    def read_log(self) -> list:
        log = _read_json(self.json_path, [])
        return log if isinstance(log, list) else []

    def append_entry(self, entry: dict) -> None:
        """Append to the canonical JSON log and refresh its CSV projection.

        CSV is rebuilt from JSON rather than appended independently, so a
        retry after an interrupted write repairs a stale or partial CSV file.
        """
        log = self.read_log()
        log.append(entry)
        _write_json_atomic(self.json_path, log)
        _write_csv_atomic(self.csv_path, log)
