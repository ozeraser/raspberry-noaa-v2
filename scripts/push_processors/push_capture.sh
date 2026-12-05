#!/bin/bash
#
# Purpose: Send one finished capture to every push service that is switched on in settings.yml
#          (Pushover, Slack, Twitter, Facebook, Mastodon, Bluesky, Instagram, Matrix, email,
#          Discord). Called by the plugin core after it has filed the capture in the database,
#          so the web-panel link can carry the capture's id. The calls are the same as the
#          push block at the end of receive_meteor.sh.
#
# Input parameters:
#   1... The picture files to send
# Environment:
#   PUSH_PASS_ID     decoded_passes id of the capture (for the "browser link")
#   PUSH_SAT_NAME    satellite name, e.g. "METEOR-M2 3"
#   PUSH_ANNOTATION  one line of text describing the capture
#
# Example:
#   PUSH_PASS_ID=42 PUSH_SAT_NAME="METEOR-M2 3" PUSH_ANNOTATION="METEOR-M2 3 54 deg" \
#     ./push_capture.sh /srv/images/METEOR-M2-3-20261203-114302-equidistant_321.jpg

set -u

# import common lib and settings
. "$HOME/.noaa-v2.conf"
. "$NOAA_HOME/scripts/common.sh"

pass_id="${PUSH_PASS_ID:-0}"
sat_name="${PUSH_SAT_NAME:-}"
annotation="${PUSH_ANNOTATION:-$sat_name}"
push_files=( "$@" )
push_file_list="${push_files[*]}"

if [ "${#push_files[@]}" -eq 0 ]; then
  log "push_capture.sh: no files to send" "INFO"
  exit 0
fi

if [ "${ENABLE_PUSHOVER_PUSH:-false}" == "true" ]; then
  log "Pushing to Pushover" "INFO"
  pushover_annotation="${annotation} <a href=${PUSHOVER_LINK_URL}?pass_id=${pass_id}>BROWSER LINK</a>"
  "${PUSH_PROC_DIR}/push_pushover.sh" "${pushover_annotation}" "${sat_name}" "$push_file_list" >> "$NOAA_LOG" 2>&1
fi

if [ "${ENABLE_SLACK_PUSH:-false}" == "true" ]; then
  log "Pushing to Slack" "INFO"
  "${PUSH_PROC_DIR}/push_slack.sh" "${annotation} <${SLACK_LINK}?pass_id=${pass_id}>\n" "${push_files[@]}" >> "$NOAA_LOG" 2>&1
fi

if [ "${ENABLE_TWITTER_PUSH:-false}" == "true" ]; then
  log "Pushing to Twitter" "INFO"
  "${PUSH_PROC_DIR}/push_twitter.sh" "${annotation}" "${push_files[@]}" >> "$NOAA_LOG" 2>&1
fi

if [ "${ENABLE_FACEBOOK_PUSH:-false}" == "true" ]; then
  log "Pushing to Facebook" "INFO"
  python3 "${PUSH_PROC_DIR}/push_facebook.py" "${annotation}" "$push_file_list" >> "$NOAA_LOG" 2>&1
fi

if [ "${ENABLE_MASTODON_PUSH:-false}" == "true" ]; then
  log "Pushing to Mastodon" "INFO"
  python3 "${PUSH_PROC_DIR}/push_mastodon.py" "${annotation}" "${push_files[@]}" >> "$NOAA_LOG" 2>&1
fi

if [ "${ENABLE_BLUESKY_PUSH:-false}" == "true" ]; then
  log "Pushing to Bluesky" "INFO"
  python3 "${PUSH_PROC_DIR}/push_bluesky.py" "${annotation}" "${push_files[@]}" >> "$NOAA_LOG" 2>&1
fi

if [ "${ENABLE_INSTAGRAM_PUSH:-false}" == "true" ]; then
  # Instagram wants one picture in 1080x1350; use the first one
  log "Pushing to Instagram" "INFO"
  first_file="${push_files[0]}"
  instagram_file="${first_file%.*}-instagram.jpg"
  $CONVERT "$first_file" -resize "1080x1350>" -gravity center -background black -extent 1080x1350 "$instagram_file"
  python3 "${PUSH_PROC_DIR}/push_instagram.py" "${annotation}" "$(basename "$instagram_file")" "${WEB_SERVER_NAME}" >> "$NOAA_LOG" 2>&1
  rm -f "$instagram_file"
fi

if [ "${ENABLE_MATRIX_PUSH:-false}" == "true" ]; then
  log "Pushing to Matrix" "INFO"
  "${PUSH_PROC_DIR}/push_matrix.sh" "${annotation}" "${push_files[@]}" >> "$NOAA_LOG" 2>&1
fi

if [ "${ENABLE_EMAIL_PUSH:-false}" == "true" ]; then
  log "Emailing pictures" "INFO"
  for push_file in "${push_files[@]}"; do
    "${PUSH_PROC_DIR}/push_email.sh" "${EMAIL_PUSH_ADDRESS}" "$push_file" "${annotation}" >> "$NOAA_LOG" 2>&1
  done
fi

if [ "${ENABLE_DISCORD_PUSH:-false}" == "true" ]; then
  log "Pushing pictures to Discord" "INFO"
  for push_file in "${push_files[@]}"; do
    "${PUSH_PROC_DIR}/push_discord.sh" "$DISCORD_METEOR_WEBHOOK" "$push_file" "${annotation}" >> "$NOAA_LOG" 2>&1
  done
fi
