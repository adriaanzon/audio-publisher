import json
import logging
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from os.path import basename, splitext
from pathlib import Path

from google.api_core.exceptions import PreconditionFailed
from google.cloud import storage
from google.cloud.storage.retry import (
    DEFAULT_RETRY,
    ConditionalRetryPolicy,
    is_generation_specified,
)


# Match the Cloud Run request timeout in gcp.tf.
CLAIM_TTL = timedelta(minutes=15)
MAX_ATTEMPTS = 3
UPLOAD_RETRY = ConditionalRetryPolicy(
    DEFAULT_RETRY.with_timeout(240), is_generation_specified, ["query_params"]
)


class ProcessingBusy(Exception):
    """Keep the Eventarc delivery pending until the active worker finishes."""


def claim_job(
    bucket: storage.Bucket,
    output: storage.Blob,
    marker_name: str,
    source_object: str,
    generation: int,
):
    """Acquire the marker atomically. A fresh delivery can reclaim an abandoned job."""
    previous = bucket.get_blob(marker_name)
    if output.exists():
        return None

    now = datetime.now(UTC)
    attempt = 1
    if previous:
        state = json.loads(previous.download_as_text())
        if state["status"] == "ready":
            return None
        if state.get("source_generation", generation) == generation:
            if (
                state["status"] == "processing"
                and previous.updated
                and now - previous.updated < CLAIM_TTL
            ):
                raise ProcessingBusy
            if state.get("error_code") == "zero_byte_file":
                return None
            attempt = state.get("attempt", 1) + 1
            if attempt > MAX_ATTEMPTS:
                if state["status"] == "processing":
                    mark_failed(previous, state, "worker_timeout")
                return None

    marker = bucket.blob(marker_name)
    state = {
        "status": "processing",
        "source_file": source_object,
        "source_generation": generation,
        "started_at": now.isoformat(),
        "attempt": attempt,
    }
    try:
        marker.upload_from_string(
            json.dumps(state),
            content_type="application/json",
            if_generation_match=previous.generation if previous else 0,
        )
    except PreconditionFailed as exc:
        raise ProcessingBusy from exc
    return marker, state


def mark_failed(marker: storage.Blob, state: dict, code: str):
    # Never overwrite a newer claim or the notes handler's ready JSON.
    failure = dict(
        state, status="error", error_code=code, failed_at=datetime.now(UTC).isoformat()
    )
    try:
        marker.upload_from_string(
            json.dumps(failure),
            content_type="application/json",
            if_generation_match=marker.generation,
        )
    except PreconditionFailed:
        logging.info("Marker already replaced for %s", marker.name)


def normalize_audio_file(source_path: Path, output_path: Path):
    """Run FFmpeg to normalize audio loudness and remove silences."""
    print(f"Normalizing audio: {source_path} -> {output_path}")
    subprocess.run(
        [
            "ffmpeg",
            "-i",
            str(source_path),
            # Normalize loudness to -16dB LUFS and remove long silences
            "-af",
            "loudnorm=I=-16,silenceremove=stop_periods=-1:stop_duration=10:stop_threshold=-50dB",
            str(output_path),
        ],
        check=True,
    )


def upload_mp3(blob: storage.Blob, path: Path):
    blob.chunk_size = 8 * 1024 * 1024
    blob.upload_from_filename(
        path,
        content_type="audio/mpeg",
        if_generation_match=0,
        timeout=180,
        retry=UPLOAD_RETRY,
        checksum="crc32c",
    )


def normalize(
    source_bucket: str, source_object: str, destination_bucket: str, generation: int
) -> str:
    client = storage.Client()
    base = splitext(basename(source_object))[0]
    bucket = client.bucket(destination_bucket)
    output_name = f"{base}.mp3"
    output = bucket.blob(output_name)
    source = client.bucket(source_bucket).get_blob(source_object)
    if source is None or source.generation != generation:
        # A late delivery for a deleted or replaced WAV.
        return output_name

    claim = claim_job(bucket, output, f"{base}.json", source_object, generation)
    if claim is None:
        return output_name
    marker, state = claim
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "source.wav"
            source.download_to_filename(path, if_generation_match=generation)
            if path.stat().st_size == 0:
                mark_failed(marker, state, "zero_byte_file")
                return output_name
            result = Path(tmpdir) / output_name
            normalize_audio_file(path, result)
            upload_mp3(output, result)
    except Exception:
        logging.exception(
            "Normalization attempt %s failed for %s", state["attempt"], source_object
        )
        # A lost response can mean the MP3 was committed despite the exception.
        if not output.exists():
            mark_failed(marker, state, "normalization_failed")
            raise
        return output_name

    # A replacement WAV must survive cleanup of an older delivery.
    source.delete(if_generation_match=generation)
    return output_name
