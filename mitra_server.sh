#!/bin/bash
# Start a local llama.cpp server for MITRA Sanskrit OCR (Dharmamitra's Surya-OCR-2 fine-tune),
# for use with `./launch.sh --mitra`. Local-only: nothing here runs on skrutable.info.
#
# First run downloads the model (~1.3 GB) and its vision projector (~0.2 GB) from
# huggingface.co/buddhist-nlp/mitra-sanskrit-ocr-gguf into $MITRA_MODEL_DIR; later runs reuse them.
# Needs llama.cpp (`brew install llama.cpp`). Stop the server with Ctrl-C.
#
# Flags passed to llama-server, and why:
#   --image-max-tokens 6144  the model card: without it llama.cpp reads the page at about half
#                            the resolution the model was trained at, and small-type errors rise
#   -c 16384                 room for up to 6,144 image tokens + up to 6,144 output tokens
#                            (MITRA_MAX_TOKENS in ocr_service.py) with headroom
#   --jinja                  use the chat template stored in the GGUF, as surya-ocr does
#   --port 8081              8080 stays free for Sansar, so both can run at once
#
# Optional env vars: MITRA_MODEL_DIR (default ~/models/mitra-sanskrit-ocr), MITRA_PORT (8081).
set -euo pipefail

REPO_URL="https://huggingface.co/buddhist-nlp/mitra-sanskrit-ocr-gguf/resolve/main"
MODEL_FILE="mitra-sanskrit-ocr.gguf"
MMPROJ_FILE="mitra-sanskrit-ocr-mmproj.gguf"
DIR="${MITRA_MODEL_DIR:-$HOME/models/mitra-sanskrit-ocr}"
PORT="${MITRA_PORT:-8081}"

if ! command -v llama-server >/dev/null 2>&1; then
	echo "llama-server not found. Install llama.cpp first:  brew install llama.cpp" >&2
	exit 1
fi

mkdir -p "$DIR"
for f in "$MODEL_FILE" "$MMPROJ_FILE"; do
	if [ ! -s "$DIR/$f" ]; then
		echo "Downloading $f to $DIR ..."
		# download to a .part file first, so an interrupted download is never mistaken for a finished one
		curl -fL --retry 3 --progress-bar -o "$DIR/$f.part" "$REPO_URL/$f"
		mv "$DIR/$f.part" "$DIR/$f"
	fi
done

echo "Starting MITRA server on http://127.0.0.1:$PORT (Ctrl-C to stop)."
echo "In another terminal, in this folder:  ./launch.sh --mitra   (or: make launch-mitra)"
exec llama-server \
	-m "$DIR/$MODEL_FILE" \
	--mmproj "$DIR/$MMPROJ_FILE" \
	--image-max-tokens 6144 \
	-c 16384 \
	--jinja \
	--host 127.0.0.1 \
	--port "$PORT"
