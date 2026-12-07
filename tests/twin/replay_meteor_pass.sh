#!/bin/bash
#
# Purpose: End-to-end replay test of the station's plugin system on the QEMU "twin" of the
#          weather-satellite Pi. It feeds a slice of a REAL recorded METEOR-M2 pass (raw 8-bit IQ)
#          through the real meteor-lrpt plugin - SatDump to .cadu, MeteorDemod to pictures,
#          annotation, thumbnails, gallery database row - and checks that the web panel serves the
#          result. It must pass before the plugin system is pushed.
#
# What is faked: only the radio. A stand-in `satdump` (replay_tools.py wrap) swaps the SDR for the
#          recorded slice; every other program and every plugin script is the real one.
#
# Where it runs: INSIDE the twin as user pi (the pipeline starts it over SSH from the builder).
#          Copy tests/twin/ to the twin first, e.g.
#            scp -r -P 2222 tests/twin pi@localhost:~/replay-test
#            ssh -p 2222 pi@localhost '~/replay-test/replay_meteor_pass.sh'
#          Afterwards copy back $REPLAY_OUT_DIR/result.json (and baseline.json when the result says
#          "baseline created"/"baseline updated" - commit it deliberately).
#
# Inputs (environment variables, all optional; flag: --update-baseline):
#   REPLAY_RECORDING       raw recording, unsigned 8-bit IQ, 1.024 MS/s, 137.9 MHz
#                          (default /srv/audio/baseband/METEOR-M2-4-20261205-054826_1024000Hz_137900000.cu8)
#   REPLAY_SLICE_START     seconds into the recording where the slice starts   (default 340, mid-pass)
#   REPLAY_SLICE_SECONDS   slice length in seconds                              (default 45)
#   REPLAY_TARGET          satellite name the job is made for                   (default "METEOR-M2 4")
#   REPLAY_ELEVATION       maximum elevation the job pretends                   (default 83)
#   REPLAY_MIN_CADU_KB, REPLAY_MIN_SNR_DB, REPLAY_MIN_PICTURES
#                          minimum outputs for a pass                           (defaults 300, 5, 2)
#   REPLAY_DEMOD_CEILING   longest SatDump run in seconds                       (default 3000)
#   REPLAY_BUDGET_FACTOR, REPLAY_WARN_FACTOR
#                          a stage FAILS above baseline x factor (default 1.30) and WARNS above
#                          baseline x 1.15; see baseline.json
#   REPLAY_OUT_DIR         where result.json and summary.txt go (default ~/replay-results/<time>)
#   STATION_HOME           the station checkout (default ~/raspberry-noaa-v2)
#   --update-baseline      accept this run's timings as the new baseline (after a known change)
#
# Outputs: $REPLAY_OUT_DIR/result.json (stage, status, seconds, peak_mb, budgets, checks),
#          summary.txt, run.log, sample pictures. Exit code 0 = pass, 1 = fail, 2 = could not start.
#          The new pass stays in the twin's gallery (database row and pictures) as reference.
#          The slice and the stand-in programs are always removed. Station settings are not touched.
#          The slice gets a unique name next to the recording, so two runs never share one.
#          It refuses to start (exit 2) while the station is busy: jobs queued in `at`, a station job
#          still running (tmp/station/running/), or satdump / meteordemod running.
#
# Stages timed (seconds and peak MB each): slice, demod_cadu, decode_pictures,
#          annotate_thumbnails, db_web_check. Twin (emulated) numbers and real-Pi numbers are
#          different scales, so baselines are keyed by machine name and slice length.
#
# Example:  REPLAY_SLICE_SECONDS=30 ./replay_meteor_pass.sh --update-baseline

set -u

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tools="$script_dir/replay_tools.py"
baseline_file="$script_dir/baseline.json"

station_home="${STATION_HOME:-$HOME/raspberry-noaa-v2}"
recording="${REPLAY_RECORDING:-/srv/audio/baseband/METEOR-M2-4-20261205-054826_1024000Hz_137900000.cu8}"
slice_start="${REPLAY_SLICE_START:-340}"
slice_seconds="${REPLAY_SLICE_SECONDS:-45}"
target_name="${REPLAY_TARGET:-METEOR-M2 4}"
elevation="${REPLAY_ELEVATION:-83}"
demod_ceiling="${REPLAY_DEMOD_CEILING:-3000}"
out_dir="${REPLAY_OUT_DIR:-$HOME/replay-results/$(date +%Y%m%d-%H%M%S)}"
update_baseline_flag=""
[ "${1:-}" == "--update-baseline" ] && update_baseline_flag="--update-baseline"

slice_file=""      # made with a unique name once the recording has been checked
work_dir="$(mktemp -d /tmp/replay-work.XXXXXX)"
stats_dir="$work_dir/stats"
shim_dir="$work_dir/bin"
mkdir -p "$stats_dir" "$shim_dir" "$out_dir"

# Always remove the slice (about 90 MB per 45 s) and the stand-ins, whatever happens.
cleanup() {
  [ -n "$slice_file" ] && rm -f "$slice_file"
  rm -rf "$work_dir"
}
trap cleanup EXIT

# --- safety: the twin must never record by itself ---
if [ -n "$(atq 2>/dev/null)" ]; then
  echo "ERROR: the at queue is not empty; refusing to run next to queued jobs" >&2
  exit 2
fi
# an empty queue is not enough: a job that already started is no longer in it
for running_entry in "$station_home"/tmp/station/running/*.json; do
  [ -e "$running_entry" ] || continue
  running_pid="$(python3 -c 'import json, sys; print(int(json.load(open(sys.argv[1])).get("pid", 0)))' "$running_entry" 2>/dev/null)"
  if [ -n "$running_pid" ] && [ "$running_pid" -gt 0 ] && kill -0 "$running_pid" 2>/dev/null; then
    echo "ERROR: a station job is running ($(basename "$running_entry" .json), pid $running_pid); refusing to run next to it" >&2
    exit 2
  fi
done
if pgrep -x satdump >/dev/null || pgrep -x meteordemod >/dev/null; then
  echo "ERROR: satdump or meteordemod is running; refusing to run next to it" >&2
  exit 2
fi
if [ ! -f "$recording" ]; then
  echo "ERROR: recording not found: $recording" >&2
  exit 2
fi
if ! slice_file="$(mktemp --suffix=.cu8 "$(dirname "$recording")/replay-slice.XXXXXX")"; then
  slice_file=""
  echo "ERROR: cannot make the slice file next to $recording" >&2
  exit 2
fi

# The pictures are written to /srv/images and its thumb folder as the user running this script.
for image_folder in /srv/images /srv/images/thumb; do
  if [ ! -w "$image_folder" ]; then
    echo "ERROR: $image_folder is not writable for $(id -un); fix with: sudo chown -R $(id -un):www-data /srv/images" >&2
    exit 2
  fi
done

# --- stand-in programs: the plugin finds these first on PATH, each runs the real one and
#     records time and peak memory. (The annotation programs are called by absolute path, so they
#     are measured by memory sampling instead, see replay_tools.py.) ---
for tool in satdump meteordemod; do
  real_program="$(command -v "$tool")"
  if [ -z "$real_program" ]; then
    echo "ERROR: $tool is not installed" >&2
    exit 2
  fi
  printf '#!/bin/bash\nexec python3 %q wrap %s %q "$@"\n' "$tools" "$tool" "$real_program" > "$shim_dir/$tool"
  chmod +x "$shim_dir/$tool"
done

export REPLAY_STATS_DIR="$stats_dir"
export REPLAY_FILE="$slice_file"
export REPLAY_DEMOD_CEILING="$demod_ceiling"

# --- stage 1: cut the slice (2 bytes per sample x 1,024,000 samples per second) ---
bytes_per_second=$(( 2 * 1024000 ))
if ! python3 "$tools" run-stage slice -- dd if="$recording" of="$slice_file" bs=1M \
    iflag=skip_bytes,count_bytes skip=$(( slice_start * bytes_per_second )) \
    count=$(( slice_seconds * bytes_per_second )) status=none; then
  echo "ERROR: cutting the slice failed (dd); is the disk full?" >&2
  exit 2
fi
if [ ! -s "$slice_file" ]; then
  echo "ERROR: the slice is empty (is REPLAY_SLICE_START beyond the recording?)" >&2
  exit 2
fi

# --- stages 2-4: the real plugin, run by the core exactly as `at` would, for a job starting now.
#     --seconds is only the time limit of the acquire step; the stand-in satdump stops earlier,
#     as soon as the slice is fully decoded. ---
cd "$station_home" || exit 2
PATH="$shim_dir:$PATH" python3 "$tools" run-stage run_now_total -- \
  python3 -m station run-now meteor-lrpt --target "$target_name" --seconds "$demod_ceiling" \
  --elevation "$elevation" 2>&1 | tee "$out_dir/run.log"
pipe_status=( "${PIPESTATUS[@]}" )
run_exit=${pipe_status[0]}
if [ "${pipe_status[1]}" -ne 0 ]; then
  echo "ERROR: could not write $out_dir/run.log (tee exit code ${pipe_status[1]}); the result cannot be checked" >&2
  exit 2
fi
job_id="$(grep -o 'made job [^ ]*' "$out_dir/run.log" | head -1 | cut -d' ' -f3)"

# --- stage 5 and the verdict: checks, database, web panel, budgets, result.json ---
machine="$(hostname)"
python3 "$tools" finish \
  --stats-dir "$stats_dir" --out-dir "$out_dir" --run-log "$out_dir/run.log" --run-exit "$run_exit" \
  --jobs-dir "$station_home/tmp/station/jobs/$job_id" --db-file "$station_home/db/panel.db" \
  --baseline-file "$baseline_file" --baseline-key "$machine/slice${slice_seconds}s" --machine "$machine" \
  --cpu-description "$(nproc) x $(lscpu | awk -F: '/Model name/ {gsub(/^ +/, "", $2); print $2; exit}') ($(uname -m))" \
  --ram-mb "$(free -m | awk '/^Mem:/ {print $2}')" --slice-seconds "$slice_seconds" \
  --min-cadu-kb "${REPLAY_MIN_CADU_KB:-300}" --min-snr-db "${REPLAY_MIN_SNR_DB:-5}" \
  --min-pictures "${REPLAY_MIN_PICTURES:-2}" $update_baseline_flag
verdict_exit=$?

# keep two small sample pictures next to the result (thumbnails are already small)
file_base="$(python3 -c "import json,sys; print(json.load(open('$out_dir/result.json'))['file_base'])" 2>/dev/null)"
if [ -n "$file_base" ]; then
  ls /srv/images/thumb/"$file_base"-*.jpg 2>/dev/null | grep -v website-thumbnail | head -2 \
    | while read -r sample; do cp "$sample" "$out_dir/"; done
fi
exit "$verdict_exit"
