# Plugins: one folder per kind of observation

This build can run its captures in two ways, chosen with `scheduler_engine` in `config/settings.yml`:

| `scheduler_engine` | What plans and runs the captures |
|---|---|
| `classic` (default) | `scripts/schedule.sh` + `schedule_captures.sh` queue `receive_meteor.sh` jobs, as always. |
| `plugins` | `scripts/schedule.sh` downloads the TLE files and hands over to the **station core** (`station/`), which runs the plugins in `plugins/`. |

With `plugins`, each kind of observation is a self-contained folder under `plugins/`. Two come with the repo:

| Plugin | What it does | On by default |
|---|---|---|
| `meteor-lrpt` | METEOR-M2 3 / M2 4 weather pictures - what `receive_meteor.sh` does, same file names, folders and database rows | yes |
| `iss` | ISS 2 m recordings: 145.800 MHz voice/SSTV and 145.825 MHz APRS packets; waterfall, spectrograms and packet text | no |

The core is written so later plugins can drive other devices - a telescope mount and a camera - not just the SDR.

## How it works

```
schedule.sh -t (cron, nightly)          downloads weather.txt / amateur.txt TLEs
  └─ python3 -m station schedule        for each enabled plugin:
       ├─ plan source "local"           predict passes of the plugin's satellites (tmp/<plugin>.tle)
       │   (or "external")              ... or take a ready-made plan (Home Assistant, later)
       ├─ clash resolution              same device never twice at once; memory budget; best wins
       ├─ at -q p                       one job per kept event:  python3 -m station run <job id>
       └─ predict_passes                one row per job, so the web panel's Passes page shows it

at (at the start of the pass)
  └─ python3 -m station run <job id>
       ├─ prepare   (optional)          e.g. point a mount            ┐ the plugin's devices are
       ├─ acquire                       record / take pictures        ┘ locked during these two
       ├─ save raw data to the SD card + retention limits
       ├─ process   (optional)          decode / make pictures (waits for memory if needed)
       └─ decoded_passes row, Passes tick, push notifications
```

Everything is logged in plain words to the normal log (`/var/log/raspberry-noaa-v2/output.log`). Each job also has a
folder `$NOAA_HOME/tmp/station/jobs/<job id>/` with the result file and the full output of each step.

### What the core owns - and what it never touches

* It queues jobs only in **`at` queue `p`**. The classic scheduler uses queue `a`, the old stand-alone ISS recorder used `i`.
* It writes down every job it creates in `$NOAA_HOME/tmp/station/jobs/<job id>.json` (plugin, pass, `at` job number, state).
* When it re-plans (every `schedule.sh` run) it removes **only** its own jobs that have not started yet: the `at` job
  (only if it is in queue `p` and in its records) and the `predict_passes` row (only if pass start, satellite name and
  `at` job number all match its record).
* It works the new plan out **before** it removes anything. When that fails (a bad setting in `config/plugins.yml`,
  an external plan that cannot be read, `predict` not working) the existing schedule stays as it is and
  `station schedule` exits with an error. When only one plugin's plan fails, that plugin keeps its existing jobs.
* A job is only forgotten when its `at` job is known to be gone: when `atq` or `atrm` fails, the job keeps its record,
  its row and its time slot.
* `predict_passes` rows it did not create (the classic scheduler, a pass added by hand, anything else) are left alone
  and treated as "the SDR is busy then", so the core never double-books the receiver. A row is never overwritten:
  if one already exists with the same start time, the core gives that slot up.

### Clash rules

Candidates are taken best first; each is kept only if it fits next to those already kept:

1. **Devices**: two jobs that need the same device (`sdr`, `mount`, `camera`, ...) never overlap. A job holds its devices
   from the start of its minute (`at` starts jobs on the minute) to the end of the pass plus `job_gap_seconds` (120).
2. **Memory**: jobs whose busy time overlaps - pass plus `process_minutes` - must fit together in `memory_budget_mb` (300),
   so a 512 MB board never runs two heavy decoders at once. Only jobs that run at the same moment are added up, and
   the core's own jobs that are already running or about to start count too. At run time `process` also waits (up to 30 minutes) until
   the memory of the other running jobs leaves room.
3. **Best** means: higher plugin `priority` wins, then the higher pass (larger maximum elevation), then the earlier one.

## plugin.yaml reference

```yaml
name: my-plugin              # required; lower-case, digits, '-'; must equal the folder name
description: What it does    # required; one line
enabled_by_default: true     # used when config/plugins.yml does not say (default true)

targets:                     # required; what to observe and when - a list of blocks
  - type: satellite_pass     # the only type worked out today (see "Planned target types")
    tle_source: weather      # which downloaded TLE group: weather (weather.txt) or amateur (amateur.txt)
    satellites: ["METEOR-M2 3"]   # TLE names, exactly as in the TLE file
    enabled_setting: schedule_m2_3   # optional: a bool setting that switches this block on/off

devices: [sdr]               # devices the plugin needs; later e.g. [mount, camera]
memory_mb: 150               # required; rough peak memory of the plugin's programs
priority: 50                 # required; higher wins a clash
process_minutes: 10          # how long processing usually takes after the pass (memory check) - default 10
process_nice: 0              # run `process` with this nice level (0-19) - default 0
work_dir: disk               # ram: work in $RAMFS_AUDIO when at least ram_min_free_mb is free; disk: on the SD card
ram_min_free_mb: 10          # default 10

raw_data:                    # optional; where raw recordings are kept and what the retention limits cover
  folder: meteor             # a folder under the station's audio folder (/srv/audio/meteor)
  patterns: ["*.cadu"]       # only files matching these are ever removed by the retention limits

settings:                    # what a user may adjust (Home Assistant will offer exactly this list later)
  gain:
    type: float              # int, float, bool, choice or text
    default: 29.7            # required; must fit type/min/max/choices
    min: 0                   # optional, int/float only
    max: 60                  # optional, int/float only
    choices: [a, b]          # required for choice, not allowed otherwise
    description: Receiver gain in dB.   # required; one line
    station_config: METEOR_M2_3_GAIN    # optional; follow this ~/.noaa-v2.conf variable unless overridden
```

Every field is checked when the plugin loads; a mistake gives a message naming the file and the field, for example
`plugins/iss/plugin.yaml: field 'settings.gain.default': must be a number, not 'high'`. Unknown fields are errors too,
so a typo never goes unnoticed. A broken plugin does not stop the others.

### Settings the core itself understands

A plugin may declare any settings it likes. If it declares one of these names, the core uses it as well:

| Setting | Type | Used by the core for |
|---|---|---|
| `min_elevation` | int | passes whose highest point is lower are not scheduled |
| `schedule_sun_min_elevation` | int | passes starting while the sun is lower are not scheduled (uses `scripts/tools/sun.py`) |
| `delete_raw_data` | bool | when false, the files `acquire` produced are copied to the raw-data folder right after acquire |
| `raw_keep_days` | int | retention: delete raw files older than this (0 = no limit) |
| `raw_max_mb` | int | retention: keep at most this many MB, oldest first (0 = no limit) |
| `push_results` | bool | send the files `process` produced to the push services switched on in `settings.yml` |

### Where a setting's value comes from

1. `config/plugins.yml` (`plugins: <name>: settings: <setting>: value`) - checked against the setting's type and limits,
2. the station settings file `~/.noaa-v2.conf`, when the setting has `station_config` (this is how `meteor-lrpt` follows the
   classic METEOR settings in `settings.yml`),
3. the `default` in `plugin.yaml`.

`python3 -m station list-plugins` shows every setting with its current value; `--json` gives the same as data.

### config/plugins.yml

Optional; copy `config/plugins.example.yml`. All fields are optional:

```yaml
memory_budget_mb: 300        # memory jobs running at the same time may use together
job_gap_seconds: 120         # gap between two jobs on the same device
plan_source: local           # local (predict on the station) or external (a JSON plan file)
external_plan_file: ''       # for plan_source: external
plugins:
  iss:
    enabled: true
    settings:
      min_elevation: 25
```

### Planned target types

Only `satellite_pass` is worked out today. The schema leaves room for these; a plugin using them is refused with
"planned but not supported yet" until they are added:

```yaml
  - type: fixed_time         # at set times, e.g. a nightly all-sky camera frame
    times: ["21:30", "03:00"]   # local time
    duration_seconds: 300

  - type: sky_target         # while an object is up - for a telescope
    object: Jupiter          # a planet, the Moon or the Sun ...
    # ... or fixed coordinates:
    ra_hours: 5.5881
    dec_degrees: -5.3911
    min_altitude: 25         # degrees; observe while higher than this
    dark_sky_only: true      # only when the sun is below -12 degrees
```

A sky target becomes an event exactly like a pass (start, end, highest altitude), so clash resolution, the `at` jobs, the
runner and the web panel rows need no change; only a new plan-source branch that works out rise and set times.

## The step programs and their environment

A plugin has up to three programs in its folder, in any language: **`prepare`** (optional), **`acquire`** (required)
and **`process`** (optional). They must be executable files. Each runs with its working folder set to `WORK_DIR`; its
output goes to `$NOAA_HOME/tmp/station/jobs/<job id>/<step>.log` (the first 5 MB and the last 64 kB of it, so a noisy
program cannot fill the SD card).

Each step runs in its own process group. When the step ends, hits its time limit, or the runner is stopped (SIGTERM
at shutdown, SIGHUP, Ctrl-C), every process still in that group is stopped: SIGINT first, SIGKILL 20 s later. The
device locks are only let go after that. `acquire` is skipped (and the job fails, saying why) when waiting for the
devices and `prepare` left less than 30 s of the pass. A job that is already being run is not started a second time.

| Variable | Example | Meaning |
|---|---|---|
| `PLUGIN_NAME` | `meteor-lrpt` | the plugin |
| `PLUGIN_DIR` | `/home/pi/raspberry-noaa-v2/plugins/meteor-lrpt` | the plugin's folder |
| `JOB_ID` | `meteor-lrpt-20261203-114302` | plugin + pass start in UTC |
| `JOB_DIR` | `.../tmp/station/jobs/meteor-lrpt-20261203-114302` | result files and step output |
| `STEP` | `acquire` | prepare, acquire or process |
| `RESULT_FILE` | `.../jobs/<job id>/acquire.json` | where the step writes its result (below) |
| `TARGET_TYPE` | `satellite_pass` | the target block's type |
| `TARGET_NAME` | `METEOR-M2 3` | satellite (TLE name) |
| `NORAD_ID` | `57166` | catalogue number (may be empty) |
| `TLE_FILE` | `/home/pi/raspberry-noaa-v2/tmp/meteor-lrpt.tle` | orbit data for the plugin's satellites |
| `PASS_START_UNIX` | `1764762182` | start of the pass (seconds since 1970) |
| `PASS_END_UNIX` | `1764763094` | end of the pass |
| `PASS_DURATION_SECONDS` | `912` | end minus start |
| `MAX_ELEVATION` | `54` | highest point of the pass, degrees |
| `START_AZIMUTH` | `12` | azimuth at the start (may be empty for external plans) |
| `AZIMUTH_AT_MAX` | `95` | azimuth at the highest point (may be empty) |
| `DIRECTION` | `Southbound` | Southbound / Northbound (may be empty) |
| `PASS_SIDE` | `E` | E or W: side of the sky at the highest point |
| `FILE_BASE` | `METEOR-M2-3-20261203-114302` | suggested base name for files (the classic naming) |
| `WORK_DIR` | `/var/ramfs/station/<job id>` | scratch folder shared by the steps, removed afterwards |
| `WORK_DIR_IN_RAM` | `true` | whether `WORK_DIR` is on the RAM disk |
| `RAW_DATA_DIR` | `/srv/audio/meteor` | where raw data is kept on the SD card |
| `OUTPUT_DIR` | `/srv/images` | where the web panel looks for pictures |
| `THUMB_DIR` | `/srv/images/thumb` | thumbnails |
| `ACQUIRE_SECONDS` | `905` | acquire only: seconds from now to the end of the pass |
| `RAW_FILES` | `/var/ramfs/station/.../X.cadu` | process only: files acquire produced, one per line |
| `ACQUIRE_RESULT_FILE` | `.../jobs/<job id>/acquire.json` | process only: acquire's result file |
| `STATION_HOME` | `/home/pi/raspberry-noaa-v2` | the repo (`$NOAA_HOME`) |
| `STATION_CONFIG` | `/home/pi/.noaa-v2.conf` | the station settings file |
| `STATION_DB_FILE` | `/home/pi/raspberry-noaa-v2/db/panel.db` | the web panel database |
| `STATION_LATITUDE`, `STATION_LONGITUDE`, `STATION_ALTITUDE` | | the station location from `settings.yml` |
| `LOG_FILE`, `LOG_LEVEL` | | the station log and its level |
| `SETTING_<NAME>` | `SETTING_GAIN=29.7` | one per plugin setting; booleans are `true`/`false` |

`PYTHONPATH` includes the repo, so steps can call `python3 -m station.result_file`. Desktop-session variables that `at`
would copy (DISPLAY, WAYLAND_..., XDG_...) are removed, as `schedule.sh` does, because picture annotation fails with them.

### The result file

Each step writes a small JSON file to `$RESULT_FILE`:

```json
{
  "success": true,
  "message": "Recorded 3071 kB to METEOR-M2-3-20261203-114302.cadu",
  "files": ["/var/ramfs/station/meteor-lrpt-20261203-114302/METEOR-M2-3-20261203-114302.cadu"]
}
```

`process` may add `"file_base"` (the name filed in `decoded_passes.file_path`; default `FILE_BASE`), `"decoded_pass"`
(extra `decoded_passes` columns: `daylight_pass`, `is_noaa`, `sat_type`, `img_count`, `has_spectrogram`, `has_pristine`,
`has_polar_az_el`, `has_polar_direction`, `has_histogram`, `gain`) and `"push_annotation"` (text for push notifications).

`acquire` may add `"partial": true` when the recorder stopped with an error but left part of the pass; the job goes
on and its message starts with "partial recording".

A step counts as successful only when it exits with 0 **and** its result file (if it wrote one) says `"success": true`.
With no result file the exit code decides. The file is checked strictly: `"success"` must be `true` or `false` (not
`"false"`), `"files"` a list of file names and `"decoded_pass"` an object; anything else counts as a failed step.
Shell steps can use the helper:

```bash
. "$STATION_HOME/station/plugin_helpers.sh"
write_result --success --message "Recorded" --file "$recording_path"
write_result --failure --message "SatDump wrote nothing"
write_result --success --partial --message "Recorded, but SatDump exited with code 1" --file "$recording_path"
write_result --success --message "3 pictures" --file a.jpg --db daylight_pass=1 --push-annotation "..."
```

What the core does with the results: after `acquire`, the files listed are copied to `RAW_DATA_DIR` (unless
`delete_raw_data` is true) and the retention limits are applied. When that copy fails, the work folder is kept
(it holds the only copy) and the job message says where. After `process`, if it succeeded and listed at least
one file, a `decoded_passes` row is filed (or updated, when a job is run again) for the pass, the pass is marked done
on the Passes page and, with `push_results`, the files are pushed. If the row cannot be filed (database locked or
broken) the job counts as failed; the pictures stay in `OUTPUT_DIR`.

## Writing a new plugin

A minimal plugin that records ten seconds of raw radio from the FUNcube-1 amateur satellite with SatDump and keeps the file:

`plugins/raw-recorder/plugin.yaml`

```yaml
name: raw-recorder
description: Keep ten seconds of raw radio from every FUNcube-1 pass (example plugin)
enabled_by_default: false
targets:
  - type: satellite_pass
    tle_source: amateur
    satellites: ["FUNCUBE-1 (AO-73)"]
devices: [sdr]
memory_mb: 40
priority: 5
raw_data:
  folder: raw-recorder
  patterns: ["*.cs8"]
settings:
  min_elevation:
    type: int
    default: 40
    min: 0
    max: 90
    description: Only schedule passes at least this high.
  raw_keep_days:
    type: int
    default: 3
    min: 0
    description: Days to keep recordings.
```

`plugins/raw-recorder/acquire` (`chmod +x` it)

```bash
#!/bin/bash
# acquire step of raw-recorder: ten seconds of raw radio at the start of the pass.
# Inputs: WORK_DIR, FILE_BASE, STATION_HOME, RESULT_FILE (set by the station core).
# Example: python3 -m station run-now raw-recorder --seconds 10
set -u
. "$STATION_HOME/station/plugin_helpers.sh"
satdump record "$WORK_DIR/$FILE_BASE" --source rtlsdr --samplerate 250e3 --frequency 145.935e6 \
  --baseband_format cs8 --timeout 10
if [ -s "$WORK_DIR/$FILE_BASE.cs8" ]; then
  write_result --success --message "10 s recorded" --file "$WORK_DIR/$FILE_BASE.cs8"
else
  write_result --failure --message "nothing recorded"
fi
```

Then:

```bash
python3 -m station validate                    # does it load?
python3 -m station list-plugins                # settings and values
# enable it in config/plugins.yml (plugins: raw-recorder: enabled: true), then
python3 -m station schedule --dry-run          # when would it run, what clashes?
python3 -m station run-now raw-recorder --seconds 10   # try it now
```

It has no `process` step, so no `decoded_passes` row is filed and nothing appears on the Captures page; the recording
is in `/srv/audio/raw-recorder/`.

## Towards a telescope: mount and camera plugins

The pieces are already general:

* `devices: [mount, camera]` - the device locks and the clash rules work for any device names, so a telescope job and an
  SDR job can run at the same time, but two telescope jobs cannot.
* `prepare` is where a mount is pointed (or a dome opened, a focuser moved) before acquisition starts; `acquire` takes
  the exposures and lists the frames in its result; `process` stacks or calibrates them and writes a picture to
  `OUTPUT_DIR`. The station location is in `STATION_LATITUDE` / `STATION_LONGITUDE` / `STATION_ALTITUDE`.
* `memory_mb` and `process_minutes` keep a stacking job from running next to MeteorDemod on a small board.
* What is still to do: the `sky_target` and `fixed_time` target types (rise/set maths in a plan source), and probably a
  `finish` step for parking the mount. Pictures of non-satellite targets would also need a `sat_type` value the web
  panel knows how to show.

## Plan sources

* **local** (default): predict passes on the station, as above.
* **external**: a ready-made plan, a JSON list of entries:
  ```json
  [{"norad": 57166, "name": "METEOR-M2 3", "start_unix": 1764762182, "end_unix": 1764763094,
    "max_elevation": 54, "record": true}]
  ```
  Entries with `"record": false` are skipped. Each entry goes to the enabled plugin that observes that satellite (by
  name, or by NORAD number through the plugin's TLE file), but only to a target that is switched on (its
  `enabled_setting`). An entry with a missing or unusable value is skipped with a warning; the rest is used. Today the plan comes from a file
  (`python3 -m station schedule --plan-source external --plan-file plan.json`, or `plan_source`/`external_plan_file`
  in `config/plugins.yml`); a later step will deliver Home Assistant's capture plan over MQTT into the same interface
  (`station/plan_sources.py`, `ExternalPlanSource(entries=...)`). Clash resolution still applies.

## Debugging with the command line

Run from the repo folder (`cd ~/raspberry-noaa-v2`):

| Command | What it does |
|---|---|
| `python3 -m station validate` | load every plugin and `config/plugins.yml`; every problem names its file and field |
| `python3 -m station list-plugins [--json]` | plugins, enabled or not, targets, devices, settings with current values |
| `python3 -m station schedule --dry-run` | show the plan and every clash decision; changes nothing |
| `python3 -m station schedule` | plan and queue (what `schedule.sh` calls) |
| `python3 -m station jobs` | the core's jobs: state, `at` job number, last message |
| `python3 -m station run <job id>` | run a scheduled job now (what `at` calls); a finished job is not run again |
| `python3 -m station run-now <plugin> [--target NAME] [--seconds N]` | make a job starting now and run it |
| `python3 -m station unschedule [--dry-run]` | remove all of the core's own future jobs and rows |
| `python3 -m station clear-classic [--dry-run]` | remove queued classic `receive_meteor.sh` jobs and their rows |

Where to look when a job went wrong:

1. `python3 -m station jobs` - its state and last message.
2. `grep <job id> /var/log/raspberry-noaa-v2/output.log` - every step in plain words; the last lines of a failed step's
   output are copied there.
3. `$NOAA_HOME/tmp/station/jobs/<job id>/` - `acquire.json`, `process.json` (the result files) and `acquire.log`,
   `process.log` (everything the programs printed).
4. `STATION_KEEP_WORK_DIR=1 python3 -m station run <job id>` keeps the work folder for a look afterwards.
5. `atq -q p` lists the queued plugin jobs; `at -c <number>` shows the command of one.

The unit tests need no radio and no satdump/predict (they use stand-ins in `station/tests/fake_tools`):
`python3 -m unittest discover -s station/tests -t . -v`

## Switching a station to plugins - and back

### Classic to plugins

1. In `config/settings.yml` set `scheduler_engine: 'plugins'`, then run `./install_and_upgrade.sh` so
   `~/.noaa-v2.conf` gets `SCHEDULER_ENGINE=plugins` (and `AUDIO_OUTPUT`).
2. Optional: `cp config/plugins.example.yml config/plugins.yml` and adjust (for example enable `iss`).
3. Check: `python3 -m station validate` and `python3 -m station schedule --dry-run`.
4. Remove the classic jobs that are already queued (they would otherwise still run for up to
   `days_to_schedule_passes` days): `python3 -m station clear-classic --dry-run`, then without `--dry-run`.
5. If the stand-alone ISS recorder ran on this station and you enable the `iss` plugin: remove its cron line
   (`crontab -e`, the `schedule_iss.sh` line) and its queued jobs (`for j in $(atq -q i | cut -f1); do atrm "$j"; done`).
6. Run `scripts/schedule.sh` once (or wait for the nightly cron run).

What changes on the station:

| | Classic | Plugins |
|---|---|---|
| Files | - | `~/.noaa-v2.conf` gets `SCHEDULER_ENGINE=plugins`; the core writes `$NOAA_HOME/tmp/<plugin>.tle`, job records and locks in `$NOAA_HOME/tmp/station/`; optional `config/plugins.yml` |
| cron | `schedule.sh -t` nightly and at boot | unchanged - the same entries; `schedule.sh` hands over after the TLE download |
| `at` queues | `a`: `receive_meteor.sh ...` | `p`: `cd $NOAA_HOME && python3 -m station run <job id>` |
| `predict_passes` | written by `schedule_captures.sh`, cleared with `-x` | written by the core; only its own rows are removed |
| `decoded_passes` | written by `receive_meteor.sh` | written by the core from the plugin's result - same values |
| Pictures and recordings | `/srv/images`, `/srv/audio/meteor` | the same names and folders; ISS in `/srv/audio/iss` as before |
| Not used | | `select_best_overlapping_passes.py` (the core resolves clashes), the `-x` wipe, the schedule e-mail |

### Plugins back to classic

1. `python3 -m station unschedule` - removes the core's own future jobs and rows.
2. In `config/settings.yml` set `scheduler_engine: 'classic'` and run `./install_and_upgrade.sh`.
3. `scripts/schedule.sh -x` - the classic scheduler plans afresh. (Note that the classic `-x` removes **all** queued
   `at` jobs and future `predict_passes` rows, whoever made them - that is how it has always worked.)
4. If you had enabled the `iss` plugin and want the ISS recordings back, reinstate the stand-alone recorder.

## Files

| Path | What |
|---|---|
| `station/` | the core (Python, standard library + PyYAML); every module starts with what it does and an example |
| `station/tests/` | unit tests and the stand-in tools they use |
| `plugins/meteor-lrpt/`, `plugins/iss/` | the bundled plugins |
| `config/plugins.example.yml` | example overrides file |
| `scripts/tools/prune_recordings.sh` | retention limits (by age and total size, by file pattern) |
| `scripts/push_processors/push_capture.sh` | sends one capture to every push service switched on |
