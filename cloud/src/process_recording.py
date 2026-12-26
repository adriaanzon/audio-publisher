"""Process one source delivery. Eventarc redelivers unhandled failures."""

import logging
import tempfile
from pathlib import Path

from normalize import normalize_audio_file
from recording_store import RecordingFiles, claim, mark_failed


def process_recording(files: RecordingFiles) -> None:
    marker = claim(files)
    if marker is None:
        return
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "source.wav"
            files.download(source)
            if source.stat().st_size == 0:
                mark_failed(files, marker, "zero_byte_file")
                return
            result = Path(tmpdir) / "result.mp3"
            normalize_audio_file(source, result)
            files.publish(result)
    except Exception:
        logging.exception(
            "Normalization attempt %s failed for %s",
            marker.payload["attempt"],
            files.name,
        )
        # A lost response can mean the MP3 was committed despite the exception.
        if files.published():
            return
        mark_failed(files, marker, "normalization_failed")
        raise

    files.delete_source()
