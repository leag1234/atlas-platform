#!/bin/sh
# Install the pinned Python test runner into the Work image.
# Work commands run offline on a read-only root, so pytest must be baked in at
# build time: without it, a project whose tests are written for pytest
# (fixtures, parametrised cases, plain test functions) could be run neither by
# the work nor by the examiner of its result
# (services/orchestrator/examiner_turn.py, "no_test_runner").
# pytest needs iniconfig, packaging, pluggy and pygments: the pinned base image
# ships packaging and Pygments, the two others are pinned here. Binary wheels
# only, no dependency resolution, no cache, as install-python-svg.sh; the
# import fails the build if a module pytest needs is missing.
set -eu

pip install --no-cache-dir --only-binary :all: --no-deps \
    pytest==9.2.0 \
    pluggy==1.7.0 \
    iniconfig==2.3.1
python3 -c "import iniconfig, packaging, pluggy, pygments, pytest"
