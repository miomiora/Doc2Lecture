"""Download Qwen3-TTS, Qwen3-ASR, and Qwen3-ForcedAligner weights via ModelScope."""

from __future__ import annotations

import argparse
from pathlib import Path

from modelscope import snapshot_download

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODELS_DIR = REPO_ROOT / "models"

MODELS = {
    "tts": ("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice", "Qwen3-TTS-12Hz-1.7B-CustomVoice"),
    "asr": ("Qwen/Qwen3-ASR-0.6B", "Qwen3-ASR-0.6B"),
    "aligner": ("Qwen/Qwen3-ForcedAligner-0.6B", "Qwen3-ForcedAligner-0.6B"),
}


def main() -> None:
    parser = argparse.ArgumentParser(description="Download Qwen3 audio models from ModelScope.")
    parser.add_argument(
        "--only",
        nargs="*",
        choices=list(MODELS.keys()),
        default=list(MODELS.keys()),
        help="Which model groups to download (default: tts asr aligner).",
    )
    parser.add_argument("--models-dir", type=Path, default=DEFAULT_MODELS_DIR)
    args = parser.parse_args()

    args.models_dir.mkdir(parents=True, exist_ok=True)
    for key in args.only:
        model_id, folder_name = MODELS[key]
        target_dir = args.models_dir / folder_name
        print(f"==> Downloading {model_id} -> {target_dir} ...")
        downloaded = snapshot_download(model_id=model_id, local_dir=str(target_dir))
        print(f"    Done: {downloaded}")


if __name__ == "__main__":
    main()
