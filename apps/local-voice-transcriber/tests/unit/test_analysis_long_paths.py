from pathlib import Path

import pytest

from local_voice_transcriber.analysis.models import AnalysisConflictError
from local_voice_transcriber.analysis.publisher import AnalysisPublisher


def test_immutable_publication_supports_long_artifact_roots(tmp_path: Path):
    root = tmp_path / ("nested-a-" * 10) / ("nested-b-" * 10) / ("nested-c-" * 10)
    publisher = AnalysisPublisher(root)
    result = {
        "summary": {"text": "", "evidence": []},
        "topics": [], "decisions": [], "action_items": [],
        "open_questions": [], "key_moments": [], "warnings": [],
    }
    run = {"job_id": "job", "id": "run", "snapshot_hash": "snapshot", "profile_hash": "profile"}
    manifest = publisher.publish(run, {"segments": []}, result)
    assert publisher.load_result(manifest) == result
    assert all(not record["path"].startswith("\\\\?\\")
               for record in manifest["files"].values())
    with pytest.raises(AnalysisConflictError):
        publisher._path("../outside")
