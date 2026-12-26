import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from google.api_core.exceptions import PreconditionFailed

import normalize as n


@pytest.fixture
def job(monkeypatch):
    client = Mock()
    monkeypatch.setattr(n.storage, "Client", lambda: client)
    src, dst = Mock(), Mock()
    client.bucket.side_effect = {"src": src, "dst": dst}.__getitem__
    source = src.get_blob.return_value
    source.generation = 42
    source.download_to_filename.side_effect = lambda path, **kw: path.write_bytes(
        b"wav"
    )
    output, marker = Mock(), Mock()
    output.exists.return_value = False
    dst.blob.side_effect = {"test.mp3": output, "test.json": marker}.__getitem__
    dst.get_blob.return_value = None
    marker.generation = 7
    monkeypatch.setattr(n, "normalize_audio_file", Mock())
    return source, output, marker, dst


def run():
    return n.normalize("src", "test.wav", "dst", 42)


def test_timeout_then_redelivery(job):
    source, output, marker, dst = job
    output.upload_from_filename.side_effect = [TimeoutError(), None]
    with pytest.raises(TimeoutError):
        run()
    source.delete.assert_not_called()
    claim, failure = marker.upload_from_string.call_args_list
    assert claim.kwargs["if_generation_match"] == 0
    assert failure.kwargs["if_generation_match"] == 7
    assert json.loads(failure.args[0])["status"] == "error"
    dst.get_blob.return_value = marker
    marker.download_as_text.return_value = failure.args[0]
    marker.generation = 8
    assert run() == "test.mp3"
    retry = marker.upload_from_string.call_args
    assert retry.kwargs["if_generation_match"] == 8
    assert json.loads(retry.args[0])["attempt"] == 2
    assert output.chunk_size == 8 * 1024**2
    kwargs = output.upload_from_filename.call_args.kwargs
    assert kwargs["if_generation_match"] == 0
    assert kwargs["timeout"] == 180
    assert kwargs["checksum"] == "crc32c"
    source.delete.assert_called_once_with(if_generation_match=42)


def test_abandoned_worker(job):
    source, output, marker, dst = job
    dst.get_blob.return_value = marker
    marker.download_as_text.return_value = '{"status":"processing"}'
    marker.updated = datetime.now(UTC)
    with pytest.raises(n.ProcessingBusy):
        run()
    source.download_to_filename.assert_not_called()
    marker.updated -= timedelta(minutes=16)
    run()
    output.upload_from_filename.assert_called_once()


@pytest.mark.parametrize("status", ["processing", "error"])
def test_exhausted_attempts(job, status):
    source, output, marker, dst = job
    dst.get_blob.return_value = marker
    marker.download_as_text.return_value = json.dumps({"status": status, "attempt": 3})
    marker.updated = datetime.now(UTC) - timedelta(minutes=16)
    run()
    source.download_to_filename.assert_not_called()
    if status == "processing":
        assert (
            json.loads(marker.upload_from_string.call_args.args[0])["status"] == "error"
        )
    else:
        marker.upload_from_string.assert_not_called()


def test_claim_race(job):
    source, output, marker, dst = job
    marker.upload_from_string.side_effect = PreconditionFailed("lost race")
    with pytest.raises(n.ProcessingBusy):
        run()
    source.download_to_filename.assert_not_called()


def test_lost_upload_response(job):
    source, output, marker, dst = job
    output.exists.side_effect = [False, True]
    output.upload_from_filename.side_effect = TimeoutError()
    run()
    marker.upload_from_string.assert_called_once()
    source.delete.assert_not_called()


def test_replaced_source(job):
    source, output, marker, dst = job
    source.generation = 43
    run()
    marker.upload_from_string.assert_not_called()
    source.delete.assert_not_called()


def test_zero_byte_source_is_terminal(job):
    source, output, marker, dst = job
    source.download_to_filename.side_effect = lambda path, **kw: path.touch()
    run()
    failure = marker.upload_from_string.call_args.args[0]
    assert json.loads(failure)["error_code"] == "zero_byte_file"
    dst.get_blob.return_value = marker
    marker.download_as_text.return_value = failure
    run()
    source.download_to_filename.assert_called_once()
    source.delete.assert_not_called()
    output.upload_from_filename.assert_not_called()


def test_completed_output_is_untouched(job):
    source, output, marker, dst = job
    output.exists.return_value = True
    run()
    marker.upload_from_string.assert_not_called()
    source.download_to_filename.assert_not_called()
    source.delete.assert_not_called()
