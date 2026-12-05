"""The station core: schedules and runs observation plugins.

What it does:
    Each kind of observation (a METEOR-M weather picture, an ISS radio recording, later a
    telescope image) lives in its own folder under plugins/. This package finds those plugins,
    works out when each one should run, queues the runs with `at`, runs them step by step
    (prepare -> acquire -> process) and files the results where the web panel looks for them.

Inputs:
    ~/.noaa-v2.conf (the station settings written by the installer), config/plugins.yml
    (optional plugin overrides) and the plugin folders under plugins/.

Example:
    cd ~/raspberry-noaa-v2
    python3 -m station list-plugins
    python3 -m station schedule --dry-run

See docs/plugins.md for the full description.
"""
