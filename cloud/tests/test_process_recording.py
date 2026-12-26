from datetime import UTC, datetime, timedelta

import pytest

import process_recording as workflow
from recording_store import Marker, ProcessingBusy, claim, mark_failed


class MemoryFiles:
    name = "test.wav"
    generation = 42

    def __init__(self):
        self.wav = b"wav"
        self.mp3 = None
        self.marker = None
        self.source_generation = 42

    def current(self):
        return self.wav is not None and self.generation == self.source_generation

    def published(self):
        return self.mp3 is not None

    def read_marker(self):
        return self.marker

    def write_marker(self, payload, version):
        if version != (self.marker.version if self.marker else 0):
            raise ProcessingBusy
        self.marker = Marker(payload, version + 1, datetime.now(UTC))
        return self.marker

    def download(self, path):
        path.write_bytes(self.wav)

    def publish(self, path):
        assert self.mp3 is None
        self.mp3 = path.read_bytes()

    def delete_source(self):
        self.wav = None


@pytest.fixture
def files(monkeypatch):
    def convert(source, result):
        assert source.read_bytes() == b"wav"
        result.write_bytes(b"mp3")

    monkeypatch.setattr(workflow, "normalize_audio_file", convert)
    return MemoryFiles()


def test_timeout_then_redelivery(files, monkeypatch):
    def timeout(path):
        raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(files, "publish", timeout)
        with pytest.raises(TimeoutError):
            workflow.process_recording(files)
    assert files.wav == b"wav"
    assert files.marker.payload["status"] == "error"
    workflow.process_recording(files)
    assert files.marker.payload["attempt"] == 2
    assert files.mp3 == b"mp3"
    assert files.wav is None


def test_abandoned_worker(files):
    first = claim(files)
    with pytest.raises(ProcessingBusy):
        workflow.process_recording(files)
    files.marker = Marker(
        first.payload, first.version, first.updated - timedelta(minutes=16)
    )
    workflow.process_recording(files)
    assert files.mp3 == b"mp3"
    mark_failed(files, first, "normalization_failed")
    assert files.marker.payload["status"] == "processing"
    assert files.marker.payload["attempt"] == 2


@pytest.mark.parametrize("status", ["processing", "error"])
def test_exhausted_attempts(files, status):
    files.marker = Marker(
        {"status": status, "attempt": 3}, 7, datetime.now(UTC) - timedelta(minutes=16)
    )
    workflow.process_recording(files)
    assert files.wav == b"wav"
    assert files.mp3 is None
    assert files.marker.payload["status"] == "error"
    if status == "processing":
        assert files.marker.payload["error_code"] == "worker_timeout"


def test_lost_upload_response(files, monkeypatch):
    def lost_response(path):
        files.mp3 = path.read_bytes()
        raise TimeoutError

    monkeypatch.setattr(files, "publish", lost_response)
    workflow.process_recording(files)
    assert files.wav == b"wav"
    assert files.mp3 == b"mp3"
    assert files.marker.payload["status"] == "processing"


def test_replaced_source(files):
    files.source_generation = 43
    workflow.process_recording(files)
    assert files.marker is None
    assert files.wav == b"wav"


def test_zero_byte_source_is_terminal(files):
    files.wav = b""
    workflow.process_recording(files)
    workflow.process_recording(files)
    assert files.marker.payload["error_code"] == "zero_byte_file"
    assert files.marker.payload["attempt"] == 1
    assert files.wav == b""
    assert files.mp3 is None


def test_completed_output_is_untouched(files):
    files.mp3 = b"existing"
    workflow.process_recording(files)
    assert files.marker is None
    assert files.wav == b"wav"
    assert files.mp3 == b"existing"


def test_stale_delivery_cannot_replace_newer_claim(files, monkeypatch):
    newer = Marker(
        {"status": "processing", "source_generation": 43, "attempt": 2},
        8,
        datetime.now(UTC),
    )

    def read_after_replacement():
        files.source_generation = 43
        files.marker = newer
        return newer

    monkeypatch.setattr(files, "read_marker", read_after_replacement)
    assert claim(files) is None
    assert files.marker is newer


@pytest.mark.parametrize("wav", [b"wav", b""])
def test_legacy_zero_byte_error_is_rechecked_once(files, wav):
    files.wav = wav
    files.marker = Marker(
        {"status": "error", "error_code": "zero_byte_file"}, 7, datetime.now(UTC)
    )
    workflow.process_recording(files)
    checked = files.marker
    assert checked.payload["source_generation"] == 42
    assert checked.payload["attempt"] == 1
    if wav:
        assert files.mp3 == b"mp3"
    else:
        assert checked.payload["error_code"] == "zero_byte_file"
        assert files.wav == b""
    workflow.process_recording(files)
    assert files.marker is checked
