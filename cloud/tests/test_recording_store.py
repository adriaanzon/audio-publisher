import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from google.api_core.exceptions import PreconditionFailed

from generate_notes import Notes, SuggestedCut
from recording_store import (
    Decision,
    GcsRecordingFiles,
    Marker,
    ProcessingBusy,
    decide_claim,
    write_ready_json,
)


class TestWriteReadyJson:
    def test_writes_ready_status_with_notes(self):
        bucket = Mock()
        json_blob = Mock()
        bucket.blob.return_value = json_blob

        notes = Notes(
            title="T | ref | speaker",
            description="desc",
            suggested_cut=SuggestedCut(
                start="05:00",
                start_phrase="Goedemorgen",
                end="45:00",
                end_phrase="amen",
            ),
            model="gemini-3-flash-preview",
        )
        write_ready_json(bucket, "R_20260418-120000", notes)

        bucket.blob.assert_called_once_with("R_20260418-120000.json")
        uploaded_json_str = json_blob.upload_from_string.call_args.args[0]
        payload = json.loads(uploaded_json_str)

        assert payload["status"] == "ready"
        assert payload["title"] == "T | ref | speaker"
        assert payload["description"] == "desc"
        assert payload["suggested_cut"] == {
            "start": "05:00",
            "start_phrase": "Goedemorgen",
            "end": "45:00",
            "end_phrase": "amen",
        }
        assert payload["model"] == "gemini-3-flash-preview"
        assert "completed_at" in payload

    def test_writes_nulls_when_notes_empty(self):
        bucket = Mock()
        json_blob = Mock()
        bucket.blob.return_value = json_blob

        write_ready_json(bucket, "R_20260418-120000", Notes.empty())

        uploaded = json.loads(json_blob.upload_from_string.call_args.args[0])
        assert uploaded["status"] == "ready"
        assert uploaded["title"] is None
        assert uploaded["description"] is None
        assert uploaded["suggested_cut"] is None
        assert uploaded["model"] is None


@pytest.mark.parametrize(
    "payload, age, decision, attempt",
    [
        ({"status": "processing"}, 899, Decision.BUSY, 0),
        ({"status": "processing"}, 900, Decision.PROCESS, 2),
        ({"status": "processing", "attempt": 3}, 899, Decision.BUSY, 0),
        ({"status": "processing", "attempt": 3}, 900, Decision.EXPIRED, 0),
        ({"status": "error", "attempt": 3}, 0, Decision.SKIP, 0),
        (
            {"status": "error", "source_generation": 41, "attempt": 3},
            0,
            Decision.PROCESS,
            1,
        ),
        ({"status": "ready"}, 0, Decision.SKIP, 0),
    ],
)
def test_claim_decision(payload, age, decision, attempt):
    now = datetime(2026, 12, 25, tzinfo=UTC)
    previous = Marker(payload, 7, now - timedelta(seconds=age))
    assert decide_claim(previous, 42, now) == (decision, attempt)


def test_claim_race():
    destination = Mock()
    marker = destination.blob.return_value
    marker.upload_from_string.side_effect = PreconditionFailed("lost race")
    files = GcsRecordingFiles(Mock(), destination, "test.wav", 42)
    with pytest.raises(ProcessingBusy):
        files.write_marker({"status": "processing"}, 7)
    assert marker.upload_from_string.call_args.kwargs["if_generation_match"] == 7


def test_storage_preconditions_and_upload_options(tmp_path):
    source, destination = Mock(), Mock()
    files = GcsRecordingFiles(source, destination, "test.wav", 42)
    output = destination.blob.return_value
    destination.blob.assert_called_once_with("test.mp3")
    files.download(tmp_path / "source.wav")
    source.blob.return_value.download_to_filename.assert_called_once_with(
        tmp_path / "source.wav", if_generation_match=42
    )
    files.publish(tmp_path / "result.mp3")
    assert output.chunk_size == 8 * 1024**2
    kwargs = output.upload_from_filename.call_args.kwargs
    assert kwargs["if_generation_match"] == 0
    assert kwargs["timeout"] == 180
    assert kwargs["checksum"] == "crc32c"
    files.delete_source()
    source.blob.return_value.delete.assert_called_once_with(if_generation_match=42)


def test_create_marker_and_read_version():
    destination = Mock()
    files = GcsRecordingFiles(Mock(), destination, "test.wav", 42)
    blob = destination.blob.return_value
    blob.generation = 7
    payload = {"status": "processing"}
    marker = files.write_marker(payload, 0)
    assert marker.version == 7
    assert blob.upload_from_string.call_args.kwargs["if_generation_match"] == 0
    destination.get_blob.return_value = blob
    blob.download_as_text.return_value = json.dumps(payload)
    assert files.read_marker() == marker
    blob.generation = None
    with pytest.raises(ValueError, match="Missing generation"):
        files.read_marker()
