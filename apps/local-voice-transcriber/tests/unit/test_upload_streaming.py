from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from local_voice_transcriber.auth import ApiError
from local_voice_transcriber.routes.jobs import _MEDIA_FORMATS, _save_upload

MIB = 1024 * 1024


class RepeatedUpload:
    def __init__(self, chunk: bytes, repetitions: int, *, cancel_after_first: bool = False):
        self.chunk, self.remaining = chunk, repetitions
        self.cancel_after_first = cancel_after_first
        self.reads = 0
        self.closed = False

    async def read(self, size):
        assert size == MIB, "uploads must be read in bounded chunks"
        self.reads += 1
        if self.cancel_after_first and self.reads > 1:
            raise asyncio.CancelledError()
        if not self.remaining:
            return b""
        self.remaining -= 1
        return self.chunk

    async def close(self):
        self.closed = True


def test_default_stream_accepts_more_than_old_limit_without_allocating_full_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    destination = tmp_path / "upload" / "source.mp3"
    upload = RepeatedUpload(b"\xff\xfb\x90\x64" + b"\0" * (MIB - 4), 535)
    written = 0

    class CountingSink:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def write(self, chunk):
            nonlocal written
            assert chunk is upload.chunk
            written += len(chunk)

    original_open = Path.open

    def open_file(path, *args, **kwargs):
        return CountingSink() if path == destination else original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    asyncio.run(_save_upload(upload, destination, _MEDIA_FORMATS[".mp3"]))
    assert written == 535 * MIB
    assert upload.reads == 536
    assert upload.closed


@pytest.mark.parametrize("maximum, accepted", [(4, True), (3, False)])
def test_optional_operator_limit_boundary_and_partial_cleanup(tmp_path, maximum, accepted):
    destination = tmp_path / "upload" / "source.mp3"
    upload = RepeatedUpload(b"\xff\xfb\x90\x64", 1)
    if accepted:
        asyncio.run(_save_upload(upload, destination, _MEDIA_FORMATS[".mp3"], max_bytes=maximum))
        assert destination.read_bytes() == upload.chunk
    else:
        with pytest.raises(ApiError) as error:
            asyncio.run(_save_upload(
                upload, destination, _MEDIA_FORMATS[".mp3"], max_bytes=maximum,
            ))
        assert error.value.status_code == 413
        assert error.value.details == {"max_upload_bytes": maximum}
        assert str(maximum) in error.value.message
        assert not destination.parent.exists()
    assert upload.closed


def test_interrupted_upload_removes_partial_file_and_closes_stream(tmp_path):
    destination = tmp_path / "upload" / "source.mp3"
    upload = RepeatedUpload(b"\xff\xfb\x90\x64", 2, cancel_after_first=True)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_save_upload(upload, destination, _MEDIA_FORMATS[".mp3"]))
    assert upload.closed
    assert not destination.parent.exists()


def test_upload_collision_does_not_delete_existing_recording(tmp_path):
    destination = tmp_path / "existing" / "source.mp3"
    destination.parent.mkdir()
    destination.write_bytes(b"existing recording")
    upload = RepeatedUpload(b"\xff\xfb\x90\x64", 1)
    with pytest.raises(FileExistsError):
        asyncio.run(_save_upload(upload, destination, _MEDIA_FORMATS[".mp3"]))
    assert destination.read_bytes() == b"existing recording"
    assert upload.closed


def test_stream_close_failure_removes_complete_but_unregistered_upload(tmp_path):
    destination = tmp_path / "upload" / "source.mp3"

    class CloseFailure(RepeatedUpload):
        async def close(self):
            self.closed = True
            raise OSError("temporary spool close failed")

    upload = CloseFailure(b"\xff\xfb\x90\x64", 1)
    with pytest.raises(OSError, match="spool close"):
        asyncio.run(_save_upload(upload, destination, _MEDIA_FORMATS[".mp3"]))
    assert upload.closed
    assert not destination.parent.exists()
