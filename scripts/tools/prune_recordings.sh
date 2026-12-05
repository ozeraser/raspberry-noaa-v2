#!/bin/bash
#
# Purpose: Remove old recordings from a folder on the SD card, by age and by total size.
#          Used by the plugin core for every plugin's raw-data folder, and (through
#          prune_meteor_recordings.sh) by the classic receive_meteor.sh.
#
# Input parameters:
#   1. Folder holding the recordings (for example /srv/audio/meteor)
#   2. Keep recordings for this many days (0 = no age limit)
#   3. Keep at most this many MB of recordings in total (0 = no size limit); the oldest go first
#   4... File name patterns the limits apply to (default: the files a METEOR recording leaves:
#        *.cadu *.s *.wav *.gcp *.dat *.bmp). Other files in the folder are never touched.
#
# Example:
#   ./prune_recordings.sh /srv/audio/meteor 14 500
#   ./prune_recordings.sh /srv/audio/iss 14 0 '*.wav' '*.png' '*.txt'
#
# Prints one line saying what was removed (nothing if nothing was).

set -u

folder="${1:-}"
keep_days="${2:-0}"
max_mb="${3:-0}"
shift 3 2>/dev/null || shift $#

[ -n "$folder" ] && [ -d "$folder" ] || exit 0
case "$keep_days" in ''|*[!0-9]*) keep_days=0 ;; esac
case "$max_mb" in ''|*[!0-9]*) max_mb=0 ;; esac

if [ "$#" -eq 0 ]; then
  set -- '*.cadu' '*.s' '*.wav' '*.gcp' '*.dat' '*.bmp'
fi

# Build the find expression: \( -name 'a' -o -name 'b' ... \)
name_test=( '(' )
for pattern in "$@"; do
  if [ "${#name_test[@]}" -gt 1 ]; then
    name_test+=( -o )
  fi
  name_test+=( -name "$pattern" )
done
name_test+=( ')' )

removed_count=0
freed_bytes=0

# 1. by age
if [ "$keep_days" -gt 0 ]; then
  while IFS= read -r -d '' old_file; do
    file_size=$(stat -c %s "$old_file")
    if rm -f "$old_file"; then
      freed_bytes=$(( freed_bytes + file_size ))
      removed_count=$(( removed_count + 1 ))
    fi
  done < <(find "$folder" -maxdepth 1 -type f "${name_test[@]}" -mtime +"$keep_days" -print0)
fi

# 2. by total size, oldest first
if [ "$max_mb" -gt 0 ]; then
  limit_bytes=$(( max_mb * 1024 * 1024 ))
  total_bytes=$(find "$folder" -maxdepth 1 -type f "${name_test[@]}" -printf '%s\n' | awk '{ total += $1 } END { print total + 0 }')
  # each line: size modification-time path (sorted by time, oldest first)
  while [ "$total_bytes" -gt "$limit_bytes" ] && IFS= read -r line; do
    file_size="${line%% *}"
    old_file="${line#* }"
    old_file="${old_file#* }"
    rm -f "$old_file" || continue
    total_bytes=$(( total_bytes - file_size ))
    freed_bytes=$(( freed_bytes + file_size ))
    removed_count=$(( removed_count + 1 ))
  done < <(find "$folder" -maxdepth 1 -type f "${name_test[@]}" -printf '%s %T@ %p\n' | sort -k2,2n)
fi

if [ "$removed_count" -gt 0 ]; then
  echo "Removed $removed_count old recording file(s) from $folder, freeing $(( freed_bytes / 1024 / 1024 )) MB"
fi
