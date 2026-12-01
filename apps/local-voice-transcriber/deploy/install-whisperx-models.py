"""Operator-only pinned delivery. Runtime code must never import this downloader."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

_DOWNLOAD_CHUNK_BYTES = 8 * 1024 * 1024


def _relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "\\" in value or ":" in value:
        raise ValueError("Package path must remain relative")
    return path


def _inside(root: Path, value: str) -> Path:
    target = root.joinpath(*_relative(value).parts)
    target.resolve().relative_to(root.resolve())
    return target


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def validate_lock(lock: dict) -> None:
    if lock.get("schema_version") != 1 or lock.get("engine") != "whisperx":
        raise ValueError("Unsupported delivery lock")
    if set(lock["packages"]) != {"asr", "alignment", "vad", "tokenizer"}:
        raise ValueError("Incomplete WhisperX delivery lock")
    destinations: set[str] = set()
    for pack in lock["packages"].values():
        _relative(pack["directory"])
        if not pack["files"]:
            raise ValueError("Empty package")
        for item in pack["files"]:
            _relative(item["path"])
            destination = f"{pack['directory']}/{item['path']}".casefold()
            if destination in destinations:
                raise ValueError("Duplicate package destination")
            destinations.add(destination)
            url = urlparse(item["url"])
            pinned = re.search(r"/[0-9a-f]{40}/", url.path)
            if (
                url.scheme != "https"
                or url.netloc not in {"huggingface.co", "raw.githubusercontent.com"}
                or not pinned
                or url.query
                or url.fragment
            ):
                raise ValueError("Delivery URLs must use an immutable upstream revision")
            for key in ("sha256", "archive_sha256"):
                if key in item and not re.fullmatch(r"[0-9a-f]{64}", item[key]):
                    raise ValueError("Invalid SHA-256")
            if "sha256" not in item or not isinstance(item.get("size"), int) or item["size"] < 0:
                raise ValueError("Missing file checksum or size")
            if "archive_member" in item:
                _relative(item["archive_member"])
                if "archive_sha256" not in item:
                    raise ValueError("Archive checksum is required")


def _download(url: str, destination: Path, *, open_url=None) -> None:
    # Some large-file gateways stall full-body GETs. Bounded, validated ranges
    # also retry a failed chunk without restarting a multi-gigabyte model.
    offset, total = 0, None
    with destination.open("wb") as output:
        while total is None or offset < total:
            for attempt in range(3):
                request = urllib.request.Request(
                    url,
                    headers={
                        "User-Agent": "TranscriptionNext-installer",
                        "Range": f"bytes={offset}-{offset + _DOWNLOAD_CHUNK_BYTES - 1}",
                        "Accept-Encoding": "identity",
                    },
                )
                try:
                    with (open_url or urllib.request.urlopen)(request, timeout=30) as response:
                        if response.status == 200:
                            # A server without Range support may return a complete file.
                            # Stream it only from byte zero, never append a full response.
                            if offset:
                                raise OSError("Server ignored a subsequent byte range")
                            output.seek(0)
                            output.truncate()
                            shutil.copyfileobj(response, output)
                            expected = response.headers.get("Content-Length")
                            if expected is not None and output.tell() != int(expected):
                                raise OSError("Incomplete full download")
                            return
                        match = re.fullmatch(
                            r"bytes (\d+)-(\d+)/(\d+)",
                            response.headers.get("Content-Range", ""),
                        )
                        if response.status != 206 or match is None:
                            raise OSError("Missing or invalid partial download response")
                        start, end, file_size = map(int, match.groups())
                        if (
                            start != offset
                            or end < start
                            or end >= file_size
                            or end - start + 1 > _DOWNLOAD_CHUNK_BYTES
                            or (total is not None and file_size != total)
                        ):
                            raise OSError("Unexpected download byte range")
                        data = response.read(end - start + 2)
                        if len(data) != end - start + 1:
                            raise OSError("Incomplete download chunk")
                    output.seek(offset)
                    output.write(data)
                    offset, total = end + 1, file_size
                    if total > _DOWNLOAD_CHUNK_BYTES:
                        print(f"    Downloaded {offset:,}/{total:,} bytes", flush=True)
                    break
                except (OSError, ValueError):
                    if attempt == 2:
                        raise
                    print(f"    Retrying download chunk ({attempt + 1}/2)...", flush=True)
                    time.sleep(attempt + 1)


def install(lock: dict, models_root: Path, *, downloader=_download) -> dict:
    """Fetch into a private staging directory, verify every byte, then publish file sets."""
    validate_lock(lock)
    models_root.mkdir(parents=True, exist_ok=True)
    root = models_root.resolve(strict=True)
    manifest = {key: lock[key] for key in ("schema_version", "engine", "profile_id", "language")}
    if "vad_options" in lock:
        manifest["vad_options"] = lock["vad_options"]
    with tempfile.TemporaryDirectory(prefix=".whisperx-delivery-", dir=root) as temporary:
        staging = Path(temporary)
        archives: dict[str, Path] = {}
        for field, pack in lock["packages"].items():
            print(f"Package {field}: {pack['pack_id']}", flush=True)
            destination = _inside(root, pack["directory"])
            staged = _inside(staging, field)
            staged.mkdir()
            for index, item in enumerate(pack["files"]):
                print(
                    f"  [{index + 1}/{len(pack['files'])}] {item['path']} "
                    f"({item['size']:,} bytes): verifying or downloading",
                    flush=True,
                )
                existing = _inside(destination, item["path"])
                target = _inside(staged, item["path"])
                target.parent.mkdir(parents=True, exist_ok=True)
                if existing.is_file() and _digest(existing) == item["sha256"]:
                    shutil.copyfile(existing, target)
                elif "archive_member" in item:
                    archive_hash = item["archive_sha256"]
                    if archive_hash not in archives:
                        archive = staging / f"archive-{archive_hash}.zip"
                        downloader(item["url"], archive)
                        if _digest(archive) != archive_hash:
                            raise ValueError("Archive SHA-256 mismatch")
                        archives[archive_hash] = archive
                    with zipfile.ZipFile(archives[archive_hash]) as archive:
                        member = archive.getinfo(item["archive_member"])
                        if member.file_size != item["size"]:
                            raise ValueError("Archive member size mismatch")
                        with archive.open(member) as source, target.open("wb") as output:
                            shutil.copyfileobj(source, output)
                else:
                    downloader(item["url"], target)
                if target.stat().st_size != item["size"] or _digest(target) != item["sha256"]:
                    raise ValueError(f"File checksum or size mismatch in {field}, file {index}")
                print("    SHA-256 verified", flush=True)
            # Existing versions must be complete and immutable; never repair in place.
            if destination.exists():
                for item in pack["files"]:
                    existing = _inside(destination, item["path"])
                    if not existing.is_file() or _digest(existing) != item["sha256"]:
                        raise ValueError(
                            "Existing model version is incomplete or corrupt; use a new directory"
                        )
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                staged.rename(destination)
            manifest[field] = {
                "pack_id": pack["pack_id"],
                "model_name": pack["model_name"],
                "directory": pack["directory"],
                "files": {item["path"]: item["sha256"] for item in pack["files"]},
            }
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models-root", required=True, type=Path)
    parser.add_argument(
        "--base-manifest", type=Path, help="Reuse only its existing diarization section"
    )
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--compute-type", default="int8")
    arguments = parser.parse_args()
    lock = json.loads(Path(__file__).with_name("whisperx-models.lock.json").read_text("utf-8"))
    manifest = install(lock, arguments.models_root)
    if arguments.base_manifest:
        base = json.loads(arguments.base_manifest.read_text("utf-8"))
        if "diarization" in base:
            manifest["diarization"] = base["diarization"]
    # A separate manifest never changes the installed default or running service.
    root = arguments.models_root.resolve(strict=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=".json", dir=root, delete=False
    ) as output:
        json.dump(manifest, output, indent=2)
        temporary = Path(output.name)
    try:
        from local_voice_transcriber.asr import create_asr_adapter
        from local_voice_transcriber.runtime import load_asr_model_packs

        packs = load_asr_model_packs(temporary, models_root=root)
        print("All files verified. Loading the local WhisperX runtime for preflight...", flush=True)
        create_asr_adapter(
            packs, models_root=root, device=arguments.device, compute_type=arguments.compute_type
        ).preflight()
        destination = root / "whisperx-pack.json"
        os.replace(temporary, destination)
        print(f"Verified offline WhisperX profile: {destination}")
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
