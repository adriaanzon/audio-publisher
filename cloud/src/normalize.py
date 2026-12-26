import subprocess
from pathlib import Path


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
