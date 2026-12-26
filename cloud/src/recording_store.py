"""Recording state shared by normalization, notes and the public listing."""

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from generate_notes import Notes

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


@dataclass(frozen=True)
class Marker:
    payload: dict
    version: int
    updated: datetime | None


class Decision(Enum):
    PROCESS = auto()
    SKIP = auto()
    BUSY = auto()
    EXPIRED = auto()


def decide_claim(
    previous: Marker | None, generation: int, now: datetime
) -> tuple[Decision, int]:
    """Return the action and attempt number without consulting storage or a clock."""
    if previous is None:
        return Decision.PROCESS, 1
    state = previous.payload
    if state["status"] == "ready":
        return Decision.SKIP, 0
    # Legacy markers have no source generation or attempt counter.
    if state.get("source_generation", generation) != generation:
        return Decision.PROCESS, 1
    processing = state["status"] == "processing"
    if processing and previous.updated and now - previous.updated < CLAIM_TTL:
        return Decision.BUSY, 0
    if state.get("error_code") == "zero_byte_file":
        # A legacy error cannot identify which WAV was empty.
        if state.get("source_generation") is None:
            return Decision.PROCESS, 1
        return Decision.SKIP, 0
    attempt = state.get("attempt", 1) + 1
    if attempt > MAX_ATTEMPTS:
        return (Decision.EXPIRED if processing else Decision.SKIP), 0
    return Decision.PROCESS, attempt


class RecordingFiles(Protocol):
    """Storage operations scoped to a single WAV generation and its outputs."""

    name: str
    generation: int

    def current(self) -> bool: ...
    def published(self) -> bool: ...
    def read_marker(self) -> Marker | None: ...
    def write_marker(self, payload: dict, version: int) -> Marker: ...
    def download(self, path: Path) -> None: ...
    def publish(self, path: Path) -> None: ...
    def delete_source(self) -> None: ...


def claim(files: RecordingFiles) -> Marker | None:
    # Snapshot the marker first so a newer claim invalidates our conditional write.
    previous = files.read_marker()
    if not files.current() or files.published():
        return None
    now = datetime.now(UTC)
    decision, attempt = decide_claim(previous, files.generation, now)
    if decision == Decision.BUSY:
        raise ProcessingBusy
    if decision == Decision.EXPIRED and previous:
        mark_failed(files, previous, "worker_timeout")
    if decision != Decision.PROCESS:
        return None
    payload = {
        "status": "processing",
        "source_file": files.name,
        "source_generation": files.generation,
        "started_at": now.isoformat(),
        "attempt": attempt,
    }
    return files.write_marker(payload, previous.version if previous else 0)


def mark_failed(files: RecordingFiles, marker: Marker, code: str):
    failure = dict(
        marker.payload,
        status="error",
        error_code=code,
        failed_at=datetime.now(UTC).isoformat(),
    )
    try:
        files.write_marker(failure, marker.version)
    except ProcessingBusy:
        logging.info("Marker already replaced for %s", files.name)


def _version(blob: storage.Blob) -> int:
    if blob.generation is None:
        raise ValueError(f"Missing generation for {blob.name}")
    return blob.generation


class GcsRecordingFiles:
    def __init__(
        self,
        source: storage.Bucket,
        destination: storage.Bucket,
        name: str,
        generation: int,
    ):
        self.name = name
        self.generation = generation
        self.source = source
        self.destination = destination
        base = Path(name).stem
        self.marker_name = f"{base}.json"
        self.output = destination.blob(f"{base}.mp3")

    def current(self) -> bool:
        blob = self.source.get_blob(self.name)
        return blob is not None and blob.generation == self.generation

    def published(self) -> bool:
        return self.output.exists()

    def read_marker(self) -> Marker | None:
        blob = self.destination.get_blob(self.marker_name)
        if blob is None:
            return None
        return Marker(json.loads(blob.download_as_text()), _version(blob), blob.updated)

    def write_marker(self, payload: dict, version: int) -> Marker:
        blob = self.destination.blob(self.marker_name)
        try:
            blob.upload_from_string(
                json.dumps(payload),
                content_type="application/json",
                if_generation_match=version,
            )
        except PreconditionFailed as exc:
            raise ProcessingBusy from exc
        return Marker(payload, _version(blob), blob.updated)

    def download(self, path: Path) -> None:
        self.source.blob(self.name).download_to_filename(
            path, if_generation_match=self.generation
        )

    def publish(self, path: Path) -> None:
        self.output.chunk_size = 8 * 1024 * 1024
        self.output.upload_from_filename(
            path,
            content_type="audio/mpeg",
            if_generation_match=0,
            timeout=180,
            retry=UPLOAD_RETRY,
            checksum="crc32c",
        )

    def delete_source(self) -> None:
        self.source.blob(self.name).delete(if_generation_match=self.generation)


def read_metadata(blob: storage.Blob) -> dict:
    """Best-effort display metadata. Claims must read the exact version or fail."""
    try:
        return json.loads(blob.download_as_text())
    except Exception:
        logging.warning(
            "Could not read recording metadata for %s", blob.name, exc_info=True
        )
        return {}


def recording_status(bucket: storage.Bucket, base_name: str) -> str | None:
    blob = bucket.blob(f"{base_name}.json")
    return read_metadata(blob).get("status") if blob.exists() else None


def write_ready_json(bucket: storage.Bucket, base_name: str, notes: "Notes") -> None:
    """Overwrite `{base_name}.json` in the destination bucket with a `ready` payload."""
    payload = {
        "status": "ready",
        "completed_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "title": notes.title,
        "description": notes.description,
        "suggested_cut": notes.suggested_cut.to_dict() if notes.suggested_cut else None,
        "model": notes.model,
    }
    blob = bucket.blob(f"{base_name}.json")
    blob.upload_from_string(json.dumps(payload), content_type="application/json")
