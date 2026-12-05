import json
from pathlib import Path

from engram.backend.agents.journal.events import RunEvent
from engram.backend.agents.journal.run_journal import RunJournal


def test_run_journal_appends_jsonl_events(tmp_path: Path) -> None:
    temp_dir = tmp_path / "test-logs"
    temp_dir.mkdir(parents=True, exist_ok=True)
    journal = RunJournal(run_id="run-1", events_path=temp_dir / "events.jsonl")

    event = journal.append("run.started", {"mode": "general"})

    assert isinstance(event, RunEvent)
    assert event.run_id == "run-1"
    content = (temp_dir / "events.jsonl").read_text(encoding="utf-8")
    blocks = [b for b in content.split("\n\n") if b.strip()]
    assert len(blocks) == 1
    payload = json.loads(blocks[0])
    assert payload["event_type"] == "run.started"
    assert payload["payload"] == {"mode": "general"}
