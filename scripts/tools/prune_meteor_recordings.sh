#!/bin/bash
#
# Purpose: Remove old METEOR recordings kept on the SD card, by age and by total size.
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

dir="$1"
keep_days="${2:-0}"
max_mb="${3:-0}"

[ -d "$dir" ] || exit 0
case "$keep_days" in ''|*[!0-9]*) keep_days=0 ;; esac
case "$max_mb" in ''|*[!0-9]*) max_mb=0 ;; esac

# the files a recording can leave behind
pattern=( \( -name "*.cadu" -o -name "*.s" -o -name "*.wav" -o -name "*.gcp" -o -name "*.dat" -o -name "*.bmp" \) )

removed=0
freed=0

if [ "$keep_days" -gt 0 ]; then
  while IFS= read -r -d '' f; do
    freed=$(( freed + $(stat -c %s "$f") ))
    rm -f "$f" && removed=$(( removed + 1 ))
  done < <(find "$dir" -maxdepth 1 -type f "${pattern[@]}" -mtime +"$keep_days" -print0)
fi

if [ "$max_mb" -gt 0 ]; then
  limit=$(( max_mb * 1024 * 1024 ))
  total=$(find "$dir" -maxdepth 1 -type f "${pattern[@]}" -printf '%s\n' | awk '{s += $1} END {print s + 0}')
  # oldest first
  while [ "$total" -gt "$limit" ] && IFS= read -r line; do
    size=${line%% *}
    f=${line#* }
    f=${f#* }
    rm -f "$f" || continue
    total=$(( total - size ))
    freed=$(( freed + size ))
    removed=$(( removed + 1 ))
  done < <(find "$dir" -maxdepth 1 -type f "${pattern[@]}" -printf '%s %T@ %p\n' | sort -k2,2n)
fi

if [ "$removed" -gt 0 ]; then
  echo "Removed $removed old recording file(s) from $dir, freeing $(( freed / 1024 / 1024 )) MB"
fi
