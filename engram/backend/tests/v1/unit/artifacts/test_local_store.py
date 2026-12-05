from pathlib import Path

from engram.backend.agents.artifacts.local_store import LocalArtifactStore


def test_local_artifact_store_saves_final_report(tmp_path: Path) -> None:
    temp_dir = tmp_path / "test-logs"
    temp_dir.mkdir(parents=True, exist_ok=True)
    store = LocalArtifactStore()

    artifact = store.save_artifact(
        content="# Report",
        output_dir=temp_dir,
        title="Final Report",
        filename="final_report.md",
        metadata={"mode": "general"},
    )

    assert artifact.artifact_id == "final_report"
    assert artifact.artifact_type == "report_markdown"
    assert artifact.path == str(temp_dir / "artifacts" / "final_report.md")
    assert (temp_dir / "artifacts" / "final_report.md").read_text(encoding="utf-8") == "# Report"
