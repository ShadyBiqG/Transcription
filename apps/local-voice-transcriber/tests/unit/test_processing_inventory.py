from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

from local_voice_transcriber.config import Settings
from local_voice_transcriber.runtime.inspection import processing_inventory


def test_inventory_reports_hashes_and_readiness_without_local_paths(
    settings: Settings, tmp_path: Path,
) -> None:
    models = tmp_path / "private-model-root"
    model = models / "asr"
    model.mkdir(parents=True)
    (model / "model.onnx").write_bytes(b"verified weights")
    digest = hashlib.sha256(b"verified weights").hexdigest()
    manifest = models / "manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 1, "language": "ru", "engine": "onnx-asr",
        "profile_id": "gigaam-meeting", "asr": {
            "pack_id": "gigaam-v3", "model_name": "gigaam-v3-rnnt",
            "directory": "asr", "files": {"model.onnx": digest},
        },
    }))
    configured = replace(settings, models_dir=models, asr_manifest_path=manifest)
    inventory = processing_inventory(configured, asr_ready=True, voice_ready=False)
    assert inventory["active_profile"] == "gigaam-meeting"
    assert inventory["runtime"]["effective_device"] == "cpu"
    assert inventory["packs"] == [{
        "role": "asr", "pack_id": "gigaam-v3", "model": "gigaam-v3-rnnt",
        "verified_at_startup": True, "files": [{"name": "model.onnx", "sha256": digest}],
    }]
    encoded = json.dumps(inventory)
    assert str(tmp_path) not in encoded
    assert "private-model-root" not in encoded
    assert "directory" not in encoded
    unavailable = processing_inventory(configured, asr_ready=False, voice_ready=False)
    assert unavailable["packs"][0]["verified_at_startup"] is False
    assert unavailable["profiles"][0]["ready"] is False
