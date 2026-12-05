#!/bin/bash
#
# Purpose: Small helpers for plugin step programs written in bash. Source it at the top:
#              . "$STATION_HOME/station/plugin_helpers.sh"
#
# Provides:
#   plugin_log LEVEL "message"   one line in the station's normal log (same format as
#                                scripts/common.sh), e.g. plugin_log INFO "Recording for 900 s"
#   write_result ARGS...         writes $RESULT_FILE through station/result_file.py, e.g.
#                                write_result --success --message "Recorded" --file "$recording_path"
#   first_raw_file               prints the first file the acquire step produced ($RAW_FILES)
#
# Inputs (set by the core): LOG_FILE, LOG_LEVEL, PLUGIN_NAME, STEP, RESULT_FILE, STATION_HOME, RAW_FILES
#
# Example:
#   . "$STATION_HOME/station/plugin_helpers.sh"
#   plugin_log INFO "Starting"
#   write_result --failure --message "Nothing recorded"

declare -A plugin_log_levels=([DEBUG]=0 [INFO]=1 [WARN]=2 [ERROR]=3)

plugin_log() {
  local level="$1"
  local message="$2"
  local wanted="${LOG_LEVEL:-INFO}"
  # unknown level names are logged as INFO rather than dropped
  [ -n "${plugin_log_levels[$level]:-}" ] || level="INFO"
  [ -n "${plugin_log_levels[$wanted]:-}" ] || wanted="INFO"
  if [ "${plugin_log_levels[$level]}" -lt "${plugin_log_levels[$wanted]}" ]; then
    return 0
  fi
  echo "${level} : ${message}"
  if [ -n "${LOG_FILE:-}" ]; then
    echo "$(date '+%d-%m-%Y %H:%M') ${PLUGIN_NAME:-plugin}/${STEP:-step} ${level} : ${message}" >> "$LOG_FILE" 2>/dev/null
  fi
  return 0
}

write_result() {
  # PYTHONPATH is set by the core so `station` can be imported from any working folder
  python3 -m station.result_file "$@"
}

first_raw_file() {
  printf '%s\n' "${RAW_FILES:-}" | head -n 1
}
