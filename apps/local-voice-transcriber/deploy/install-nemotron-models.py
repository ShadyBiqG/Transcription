"""Deliver the pinned native CPU Nemotron pack; never switch the running service."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse


def _relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "\\" in value or ":" in value:
        raise ValueError("Bundle path must remain relative")
    return path


def _inside(root: Path, value: str) -> Path:
    target = root.joinpath(*_relative(value).parts)
    target.resolve().relative_to(root.resolve())
    return target


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def validate_lock(lock: dict) -> None:
    if (
        lock.get("schema_version") != 1
        or lock.get("engine") != "nemotron-3"
        or lock.get("model_name") != "nvidia/Nemotron-3-Diarization"
        or lock.get("runtime_version") != "0.2.0"
    ):
        raise ValueError("Unsupported native Nemotron lock")
    _relative(lock["directory"])
    revision = lock.get("source_revision", "")
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("An immutable model revision is required")
    archive, model = lock["runtime_archive"], lock["model"]
    expected_archive = "https://github.com/NVIDIA/NeMo-Speech.cpp/releases/download/v0.2.0/"
    if not archive["url"].startswith(expected_archive):
        raise ValueError("Unapproved runtime archive")
    expected_model = f"https://huggingface.co/nvidia/Nemotron-3-Diarization/resolve/{revision}/"
    if not model["url"].startswith(expected_model):
        raise ValueError("Unapproved model URL")
    for artifact in (archive, model):
        _relative(artifact["filename"])
        if urlparse(artifact["url"]).query or urlparse(artifact["url"]).fragment:
            raise ValueError("Artifact URLs cannot contain dynamic parameters")
    if model.get("path") != "model.gguf":
        raise ValueError("Explicit local GGUF name required")
    destinations = set()
    for item in (archive, model, *lock["runtime_files"]):
        if not re.fullmatch(r"[a-f0-9]{64}", item.get("sha256", "")):
            raise ValueError("Every artifact and runtime file requires a pinned SHA-256")
        if "path" not in item:
            continue
        _relative(item["path"])
        if not isinstance(item.get("size"), int) or item["size"] < 1:
            raise ValueError("Pinned size is required")
        name = item["path"].casefold()
        if name in destinations:
            raise ValueError("Duplicate bundle file")
        destinations.add(name)
        if "archive_member" in item:
            _relative(item["archive_member"])
            if not item["path"].startswith("runtime/"):
                raise ValueError("Runtime files must stay under the runtime directory")
    if "runtime/bin/nemo-speech.exe" not in destinations:
        raise ValueError("Native CLI is missing")


def _download(url: str, target: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "bounded_delivery",
        Path(__file__).with_name("install-whisperx-models.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._download(url, target)


def install_bundle(
    lock: dict, models_root: Path, *, source_directory: Path | None = None, downloader=_download
) -> dict:
    validate_lock(lock)
    models_root.mkdir(parents=True, exist_ok=True)
    root = models_root.resolve(strict=True)
    destination = _inside(root, lock["directory"])
    expected = {item["path"]: item for item in (lock["model"], *lock["runtime_files"])}
    if not destination.exists():
        with tempfile.TemporaryDirectory(prefix=".nemotron-delivery-", dir=root) as directory:
            staging = Path(directory)
            artifacts = {}
            for key in ("runtime_archive", "model"):
                item = lock[key]
                target = _inside(staging, item["filename"])
                if source_directory is not None:
                    existing = _inside(source_directory.resolve(strict=True), item["filename"])
                    shutil.copyfile(existing, target)
                else:
                    print(f"Downloading {item['filename']}...", flush=True)
                    downloader(item["url"], target)
                if _digest(target) != item["sha256"]:
                    raise ValueError("Native artifact SHA-256 mismatch")
                artifacts[key] = target
            bundle = staging / "bundle"
            bundle.mkdir()
            shutil.copyfile(artifacts["model"], bundle / "model.gguf")
            with zipfile.ZipFile(artifacts["runtime_archive"]) as archive:
                for item in lock["runtime_files"]:
                    target = _inside(bundle, item["path"])
                    member = archive.getinfo(item["archive_member"])
                    if stat.S_ISLNK(member.external_attr >> 16) or member.file_size != item["size"]:
                        raise ValueError("Invalid native archive member")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as source, target.open("wb") as output:
                        shutil.copyfileobj(source, output)
            for name, item in expected.items():
                target = _inside(bundle, name)
                if target.stat().st_size != item["size"] or _digest(target) != item["sha256"]:
                    raise ValueError("Extracted native file SHA-256/size mismatch")
            destination.parent.mkdir(parents=True, exist_ok=True)
            bundle.rename(destination)
    discovered = {
        path.relative_to(destination).as_posix()
        for path in destination.rglob("*")
        if path.is_file()
    }
    if discovered != set(expected):
        raise ValueError("Unlisted or missing native bundle files")
    for name, item in expected.items():
        target = _inside(destination, name)
        if target.stat().st_size != item["size"] or _digest(target) != item["sha256"]:
            raise ValueError("Existing native bundle is corrupt; it is never repaired in place")
    return {
        "pack_id": lock["pack_id"],
        "model_name": lock["model_name"],
        "directory": lock["directory"],
        "files": {name: item["sha256"] for name, item in expected.items()},
        "source_revision": lock["source_revision"],
        "runtime_version": lock["runtime_version"],
        "license": lock.get("license"),
        "runtime_license": lock.get("runtime_license"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models-root", required=True, type=Path)
    parser.add_argument("--base-manifest", required=True, type=Path)
    parser.add_argument("--output-manifest", default="whisperx-nemotron3.json")
    parser.add_argument(
        "--profile-id", help="Explicit safe identifier for the new approved profile"
    )
    parser.add_argument(
        "--source-directory", type=Path, help="Reuse verified archive/GGUF without any download"
    )
    arguments = parser.parse_args()
    root = arguments.models_root.resolve(strict=True)
    base = arguments.base_manifest.resolve(strict=True)
    base.relative_to(root)
    destination = _inside(root, arguments.output_manifest)
    if destination.resolve() == base:
        parser.error("A separate output manifest is required")
    manifest = json.loads(base.read_text("utf-8"))
    if arguments.profile_id is not None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", arguments.profile_id):
            parser.error("Invalid processing profile ID")
        manifest["profile_id"] = arguments.profile_id
    if not manifest.get("diarization"):
        parser.error("Preserve the existing compatible WeSpeaker voice pack in the base manifest")
    lock = json.loads(Path(__file__).with_name("nemotron-models.lock.json").read_text("utf-8"))
    pack = install_bundle(lock, root, source_directory=arguments.source_directory)
    manifest.update(diarization_engine="nemotron-3", nemotron_diarization=pack)
    manifest.pop("community_diarization", None)
    from local_voice_transcriber.diarization import NemotronDiarizationAdapter
    from local_voice_transcriber.runtime import load_asr_model_packs

    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=".json", dir=root, delete=False
    ) as output:
        json.dump(manifest, output, indent=2)
        temporary = Path(output.name)
    try:
        packs = load_asr_model_packs(temporary, models_root=root)
        NemotronDiarizationAdapter(
            packs.nemotron_diarization, models_root=root, audio_root=root
        ).preflight()
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(temporary, destination)
        print(f"Verified separate Nemotron processing manifest: {destination}")
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
