import importlib.util
import logging
import subprocess
import sys
import types
from pathlib import Path

import pytest

WORKER_ROOT = Path(__file__).resolve().parents[1] / "worker"
if str(WORKER_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKER_ROOT))

# Allow running tests without optional worker runtime packages installed locally.
if importlib.util.find_spec("torf") is None:
    torf_stub = types.ModuleType("torf")
    torf_stub.Torrent = object
    sys.modules["torf"] = torf_stub

if importlib.util.find_spec("kiwix_uploader") is None:
    ku_pkg = types.ModuleType("kiwix_uploader")
    ku_api = types.ModuleType("kiwix_uploader.api")
    ku_api.multi_file_upload = lambda *args, **kwargs: None
    ku_pkg.api = ku_api
    sys.modules["kiwix_uploader"] = ku_pkg
    sys.modules["kiwix_uploader.api"] = ku_api

from tasks.create import CreateTask  # noqa: E402
from utils.setting import Setting  # noqa: E402


def _make_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CreateTask:
    monkeypatch.setattr(Setting, "working_dir", tmp_path)
    task = CreateTask()
    task.task = {
        "_id": "task-1",
        "fname": "test-image",
        "media_duration": 7,
        "upload_uris": ["s3://example.com/bucket"],
        "download_uris": ["https://example.com/bucket"],
    }
    task.logger = logging.getLogger("test_create")
    task.img_path.write_bytes(b"fake image contents")
    return task


def test_failed_torrent_upload_deletes_both_files_and_skips_image_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    task = _make_task(tmp_path, monkeypatch)
    upload_calls = []

    def fake_build_torrent(uploader_logger):
        uploader_logger.info("creating torrent")
        task.torrent_path.write_bytes(b"torrent bytes")

    def fake_upload(uploader_logger, file_path: Path, delete_after: int = -1):
        upload_calls.append((file_path, delete_after))
        return False

    monkeypatch.setattr(task, "build_torrent_file", fake_build_torrent)
    monkeypatch.setattr(task, "upload_file_to_dest", fake_upload)

    with pytest.raises(subprocess.SubprocessError, match="File upload failed"):
        task.upload_image()

    assert upload_calls == [(task.torrent_path, 7)]
    assert not task.torrent_path.exists()
    assert not task.img_path.exists()
    assert "creating torrent" in task.logs["uploader_log"]


def test_torrent_creation_error_deletes_both_files_and_preserves_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    task = _make_task(tmp_path, monkeypatch)
    upload_calls = []

    def failing_build_torrent(uploader_logger):
        uploader_logger.info("partial torrent write")
        task.torrent_path.write_bytes(b"partial")
        raise RuntimeError("boom creating torrent")

    def fake_upload(uploader_logger, file_path: Path, delete_after: int = -1):
        upload_calls.append(file_path)
        return True

    monkeypatch.setattr(task, "build_torrent_file", failing_build_torrent)
    monkeypatch.setattr(task, "upload_file_to_dest", fake_upload)

    with pytest.raises(RuntimeError, match="boom creating torrent"):
        task.upload_image()

    assert upload_calls == []
    assert not task.torrent_path.exists()
    assert not task.img_path.exists()
    assert "partial torrent write" in task.logs["uploader_log"]


def test_failed_image_upload_deletes_both_files_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    task = _make_task(tmp_path, monkeypatch)
    upload_calls = []

    def fake_build_torrent(uploader_logger):
        task.torrent_path.write_bytes(b"torrent bytes")

    def fake_upload(uploader_logger, file_path: Path, delete_after: int = -1):
        upload_calls.append(file_path)
        return file_path == task.torrent_path

    monkeypatch.setattr(task, "build_torrent_file", fake_build_torrent)
    monkeypatch.setattr(task, "upload_file_to_dest", fake_upload)

    with pytest.raises(subprocess.SubprocessError, match="File upload failed"):
        task.upload_image()

    assert upload_calls == [task.torrent_path, task.img_path]
    assert not task.torrent_path.exists()
    assert not task.img_path.exists()


def test_torrent_unlink_error_does_not_prevent_image_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    task = _make_task(tmp_path, monkeypatch)
    orig_unlink = Path.unlink

    def fake_build_torrent(uploader_logger):
        task.torrent_path.write_bytes(b"torrent bytes")

    def fake_unlink(self: Path, missing_ok: bool = False):
        if self == task.torrent_path:
            raise OSError("locked torrent file")
        return orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(task, "build_torrent_file", fake_build_torrent)
    monkeypatch.setattr(task, "upload_file_to_dest", lambda *args, **kwargs: False)
    monkeypatch.setattr(Path, "unlink", fake_unlink)

    with pytest.raises(subprocess.SubprocessError, match="File upload failed"):
        task.upload_image()

    assert task.torrent_path.exists()
    assert not task.img_path.exists()


def test_uploader_log_handler_is_detached_between_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    uploader_logger = logging.getLogger("uploader_log")
    baseline_handlers = len(uploader_logger.handlers)

    first = _make_task(tmp_path, monkeypatch)
    monkeypatch.setattr(
        first,
        "build_torrent_file",
        lambda lgr: (
            lgr.info("first run"),
            first.torrent_path.write_bytes(b"t1"),
        ),
    )
    monkeypatch.setattr(first, "upload_file_to_dest", lambda *args, **kwargs: False)
    with pytest.raises(subprocess.SubprocessError):
        first.upload_image()
    assert len(uploader_logger.handlers) == baseline_handlers

    second = _make_task(tmp_path, monkeypatch)
    monkeypatch.setattr(
        second,
        "build_torrent_file",
        lambda lgr: (
            lgr.info("second run"),
            second.torrent_path.write_bytes(b"t2"),
        ),
    )
    monkeypatch.setattr(second, "upload_file_to_dest", lambda *args, **kwargs: True)
    second.upload_image()

    assert len(uploader_logger.handlers) == baseline_handlers
    assert "second run" in second.logs["uploader_log"]
    assert not second.torrent_path.exists()
    assert not second.img_path.exists()
