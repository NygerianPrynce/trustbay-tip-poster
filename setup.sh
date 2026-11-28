#!/bin/bash
# One-time setup on a Mac. Needs Homebrew (https://brew.sh).
set -e
cd "$(dirname "$0")"
command -v ffmpeg >/dev/null || brew install ffmpeg
command -v whisper-cli >/dev/null || brew install whisper-cpp
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
mkdir -p models fonts
[ -f models/ggml-base.en.bin ] || curl -L -o models/ggml-base.en.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin
[ -f fonts/Montserrat.ttf ] || curl -L -o fonts/Montserrat.ttf "https://github.com/google/fonts/raw/main/ofl/montserrat/Montserrat%5Bwght%5D.ttf"
[ -f .env ] || cp .env.example .env
echo "Setup done."
