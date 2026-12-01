"""Gated operator-only Community-1 delivery; authentication never enters runtime manifests."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import importlib.util
import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

REPOSITORY = "pyannote/speaker-diarization-community-1"
REQUIRED = {
    "config.yaml",
    "segmentation/pytorch_model.bin",
    "embedding/pytorch_model.bin",
    "plda/plda.npz",
    "plda/xvec_transform.npz",
}


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "\\" in value or ":" in value:
        raise ValueError("Bundle path must be relative")
    return path


def inside(root: Path, value: str) -> Path:
    target = root.joinpath(*relative(value).parts)
    target.resolve().relative_to(root.resolve())
    return target


def validate_lock(lock: dict) -> None:
    if lock.get("schema_version") != 1 or lock.get("repository") != REPOSITORY:
        raise ValueError("Unsupported Community-1 lock")
    if not re.fullmatch(r"[a-f0-9]{40}", lock.get("revision", "")):
        raise ValueError("An immutable Community-1 revision is required")
    relative(lock["directory"])
    names = [item["path"] for item in lock["files"]]
    if set(names) != REQUIRED or len(names) != len(REQUIRED):
        raise ValueError("The exact complete Community-1 bundle is required")
    for item in lock["files"]:
        relative(item["path"])
        if not isinstance(item.get("size"), int) or item["size"] < 1:
            raise ValueError("Pinned file size is required")
        if item["path"] == "config.yaml" and "sha256" not in item:
            # Public upstream Git metadata anchors gated configuration bytes even
            # before an authorized operator can retrieve and SHA-256-pin them.
            if not re.fullmatch(r"[a-f0-9]{40}", item.get("git_blob_sha1", "")):
                raise ValueError("Pinned config Git blob identity is required")
        elif not re.fullmatch(r"[a-f0-9]{64}", item.get("sha256", "")):
            raise ValueError("Pinned model SHA-256 is required")


def verify_file(path: Path, item: dict) -> str:
    if path.stat().st_size != item["size"]:
        raise ValueError("Community-1 file size mismatch")
    actual = digest(path)
    if "sha256" in item:
        if actual != item["sha256"]:
            raise ValueError("Community-1 SHA-256 mismatch")
    else:
        raw = path.read_bytes()
        identity = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()
        if identity != item["git_blob_sha1"]:
            raise ValueError("Community-1 config Git blob mismatch")
    return actual


class StripCrossHostAuthorization(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        redirected = super().redirect_request(request, fp, code, message, headers, newurl)
        if redirected is not None and urlparse(request.full_url).netloc != urlparse(newurl).netloc:
            redirected.remove_header("Authorization")
        return redirected


class HuggingFaceAuthentication(urllib.request.BaseHandler):
    def __init__(self, token: str):
        self.token = token

    def https_request(self, request):
        if urlparse(request.full_url).netloc == "huggingface.co":
            request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        return request


def authenticated_downloader(token: str):
    # Reuse the bounded Range downloader, with authorization only on the HF host.
    spec = importlib.util.spec_from_file_location(
        "pinned_whisperx_delivery",
        Path(__file__).with_name("install-whisperx-models.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    opener = urllib.request.build_opener(
        StripCrossHostAuthorization(), HuggingFaceAuthentication(token)
    )
    return lambda url, target: module._download(url, target, open_url=opener.open)


def install_bundle(lock: dict, models_root: Path, *, downloader=None) -> dict:
    validate_lock(lock)
    models_root.mkdir(parents=True, exist_ok=True)
    root = models_root.resolve(strict=True)
    destination = inside(root, lock["directory"])
    hashes = {}
    if destination.exists():
        for item in lock["files"]:
            hashes[item["path"]] = verify_file(inside(destination, item["path"]), item)
        if {
            p.relative_to(destination).as_posix() for p in destination.rglob("*") if p.is_file()
        } != REQUIRED:
            raise ValueError("Unlisted files in Community-1 bundle")
    else:
        if downloader is None:
            token = os.environ.get("HF_TOKEN") or getpass.getpass(
                "Hugging Face read token (accept Community-1 conditions first; not saved): "
            )
            if not token.strip():
                raise ValueError("A read token and accepted upstream conditions are required")
            downloader = authenticated_downloader(token.strip())
        with tempfile.TemporaryDirectory(prefix=".community-delivery-", dir=root) as directory:
            staging = Path(directory) / "bundle"
            staging.mkdir()
            for item in lock["files"]:
                print(f"Community-1: {item['path']} ({item['size']:,} bytes)", flush=True)
                target = inside(staging, item["path"])
                target.parent.mkdir(parents=True, exist_ok=True)
                url = (
                    f"https://huggingface.co/{REPOSITORY}/resolve/{lock['revision']}/{item['path']}"
                )
                downloader(url, target)
                hashes[item["path"]] = verify_file(target, item)
            destination.parent.mkdir(parents=True, exist_ok=True)
            staging.rename(destination)
    return {
        "pack_id": lock["pack_id"],
        "model_name": REPOSITORY,
        "directory": lock["directory"],
        "files": hashes,
        "source_revision": lock["revision"],
        "license": "CC-BY-4.0",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models-root", required=True, type=Path)
    parser.add_argument("--base-manifest", required=True, type=Path)
    parser.add_argument("--output-manifest", default="community-whisperx-pack.json")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    arguments = parser.parse_args()
    lock = json.loads(Path(__file__).with_name("community-models.lock.json").read_text("utf-8"))
    root = arguments.models_root.resolve(strict=True)
    base = arguments.base_manifest.resolve(strict=True)
    base.relative_to(root)
    manifest = json.loads(base.read_text("utf-8"))
    if not manifest.get("diarization"):
        parser.error("Base manifest must retain the existing WeSpeaker voice pack")
    try:
        pack = install_bundle(lock, root)
    except urllib.error.HTTPError as error:
        if error.code in {401, 403}:
            raise SystemExit(
                "Access denied: sign in, accept Community-1 conditions, and supply a read token."
            ) from None
        raise
    os.environ.pop("HF_TOKEN", None)
    from local_voice_transcriber.diarization import (
        CommunityDiarizationAdapter,
        CommunityDiarizationParameters,
    )
    from local_voice_transcriber.runtime import load_asr_model_packs

    manifest.update(diarization_engine="community-1", community_diarization=pack)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=".json", dir=root, delete=False
    ) as output:
        json.dump(manifest, output, indent=2)
        temporary = Path(output.name)
    try:
        packs = load_asr_model_packs(temporary, models_root=root)
        print("Loading Community-1 from verified local files...", flush=True)
        CommunityDiarizationAdapter(
            packs.community_diarization,
            models_root=root,
            audio_root=root,
            parameters=CommunityDiarizationParameters(
                device=arguments.device, threads=arguments.threads
            ),
        ).preflight()
        destination = inside(root, arguments.output_manifest)
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(temporary, destination)
        print(f"Verified separate Community-1 manifest: {destination}")
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
