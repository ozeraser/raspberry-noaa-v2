#!/bin/bash
#
# Purpose: Remove old METEOR recordings kept on the SD card, by age and by total size.
#          Kept for scripts/receive_meteor.sh; the work is done by prune_recordings.sh, which
#          the plugin core also uses for every plugin.
#
# Input parameters:
#   1. Directory holding the recordings (normally $METEOR_AUDIO_OUTPUT, /srv/audio/meteor)
#   2. Keep recordings for this many days (0 = no age limit)
#   3. Keep at most this many MB of recordings in total (0 = no size limit); the oldest go first
#
# Example:
#   ./prune_meteor_recordings.sh /srv/audio/meteor 14 500
#
# Prints one line saying what was removed (nothing if nothing was).

set -u

script_dir="$(cd "$(dirname "$0")" && pwd)"
# no patterns given: prune_recordings.sh uses the METEOR file types (*.cadu *.s *.wav *.gcp *.dat *.bmp)
exec "$script_dir/prune_recordings.sh" "${1:-}" "${2:-0}" "${3:-0}"
