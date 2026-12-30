#!/bin/sh
# Regenerate requirements.txt, the hashed lock the Docker image installs from.
#
#   scripts/lock-requirements.sh                        re-lock, keep current pins
#   scripts/lock-requirements.sh --upgrade              move every package
#   scripts/lock-requirements.sh --upgrade-package X    move one package
#
# The extras must match the ones the Dockerfile installs. Runs in the image's
# own Python so the result does not depend on the host.
set -eu
cd "$(dirname "$0")/.."
UV_VERSION=0.14.0
# Run as the caller, or the lock ends up owned by root on Linux.
exec docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/w" -w /w python:3.12-slim sh -c '
  pip install -q --disable-pip-version-check --no-warn-script-location "uv==$1" && shift &&
  python -m uv pip compile pyproject.toml --extra vad --extra qe-onnx --extra lid \
    --universal --python-version 3.12 --generate-hashes --quiet \
    --custom-compile-command "scripts/lock-requirements.sh" \
    -o requirements.txt "$@"' sh "$UV_VERSION" "$@"
