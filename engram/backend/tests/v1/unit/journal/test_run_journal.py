import json
from pathlib import Path

from engram.backend.agents.journal.run_journal import RunJournal


def test_run_journal_writes_event_jsonl(tmp_path: Path) -> None:
    temp_dir = tmp_path / "test-logs"
    temp_dir.mkdir(parents=True, exist_ok=True)
    journal = RunJournal(run_id="run-1", events_path=temp_dir / "events.jsonl")

    journal.append("run.started", {"mode": "general"})

    content = (temp_dir / "events.jsonl").read_text(encoding="utf-8")
    # Events are now pretty-printed JSON blocks separated by blank lines.
    blocks = [b for b in content.split("\n\n") if b.strip()]
    assert json.loads(blocks[0])["event_type"] == "run.started"
