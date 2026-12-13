#!/bin/sh
# Install the pinned SVG rasteriser and imaging library into the Work image.
# Work commands run offline on a read-only root, so the wheels must be baked
# in at build time; the pins are the same as requirements-dev.txt (the
# orchestrator's pictures-by-code path), so the Work sandbox renders SVG with
# the same resvg build as the host. Binary wheels only, no dependency
# resolution, no cache.
set -eu

pip install --no-cache-dir --only-binary :all: --no-deps \
    resvg-py==0.5.0 \
    Pillow==13.0.0
