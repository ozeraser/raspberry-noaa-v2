#!/bin/bash
#
# Purpose: Test stand-in for scripts/image_processors/meteor_normalize_annotate.sh.
#          Copies the input picture to the output and records the annotation variables the
#          real script reads, so tests can check the plugin set them.
# Inputs:  1. input .jpg  2. output .jpg  3. quality
# Example: ./meteor_normalize_annotate.sh in.jpg out.jpg 90
set -u
cp "$1" "$2"
if [ -n "${FAKE_TOOLS_LOG:-}" ]; then
  printf '{"tool": "annotate", "output": "%s", "sat_name": "%s", "sat_max_elevation": "%s", "pass_direction": "%s", "pass_side": "%s", "gain": "%s", "sun_elev": "%s"}\n' \
    "$2" "${SAT_NAME:-}" "${SAT_MAX_ELEVATION:-}" "${PASS_DIRECTION:-}" "${PASS_SIDE:-}" "${GAIN:-}" "${SUN_ELEV:-}" >> "$FAKE_TOOLS_LOG"
fi
