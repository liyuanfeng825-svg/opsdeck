#!/usr/bin/env bash
set -euo pipefail

TARGET_DIR="/home/zigaa"
DEMO_DIR="$TARGET_DIR/opsdeck-script-test"
SOURCE_DIR="$DEMO_DIR/source"
COPY_DIR="$DEMO_DIR/copy"

echo "== OpsDeck script 02: file processing =="
mkdir -p "$SOURCE_DIR" "$COPY_DIR"

cat > "$SOURCE_DIR/demo.txt" <<'EOF'
OpsDeck script file processing demo.
This file was created under /home/zigaa.
EOF

cp "$SOURCE_DIR/demo.txt" "$COPY_DIR/demo.txt"
printf 'copy completed at %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" \
  >> "$COPY_DIR/demo.txt"

echo "created: $SOURCE_DIR/demo.txt"
echo "copied:  $COPY_DIR/demo.txt"
echo "--- copied file content ---"
cat "$COPY_DIR/demo.txt"
echo "--- directory listing ---"
ls -l "$SOURCE_DIR" "$COPY_DIR"
echo "== script 02 succeeded =="
