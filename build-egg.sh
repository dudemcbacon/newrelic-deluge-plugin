#!/usr/bin/env bash
#
# Build the plugin egg inside the Deluge image, so the Python tag and
# setuptools version match the daemon that will load it.
#
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${IMAGE:-linuxserver/deluge:latest}"

docker run --rm -v "${HERE}:/src" -w /src --entrypoint sh "${IMAGE}" -c '
  set -e
  # bdist_egg is deprecated in setuptools 81+, and Deluge only loads eggs.
  pip install -q "setuptools<81" wheel
  rm -rf build dist ./*.egg-info
  python3 setup.py -q bdist_egg
  chmod -R a+rX dist
'

ls -l "${HERE}/dist"
