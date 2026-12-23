#!/usr/bin/env bash
set -euo pipefail

TARGET_DIR="/home/zigaa"

echo "== OpsDeck script 01: environment check =="
printf 'time: '
date '+%Y-%m-%d %H:%M:%S %z'
printf 'host: '
hostname
printf 'user: '
id -un
printf 'working directory: '
pwd

if [[ ! -d "$TARGET_DIR" ]]; then
  echo "ERROR: directory does not exist: $TARGET_DIR" >&2
  exit 1
fi

if [[ ! -w "$TARGET_DIR" ]]; then
  echo "ERROR: directory is not writable: $TARGET_DIR" >&2
  exit 1
fi

echo "target directory: $TARGET_DIR"
ls -ld "$TARGET_DIR"
echo "== script 01 succeeded =="
