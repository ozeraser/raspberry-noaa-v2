"""Retention limits for the plugins' raw-data folders.

What it does:
    After a plugin has recorded, the core keeps the folder within the plugin's limits by
    running scripts/tools/prune_recordings.sh (the generalised METEOR pruning script) with the
    plugin's settings raw_keep_days and raw_max_mb and the file patterns from plugin.yaml's
    raw_data.patterns. Only files matching those patterns are ever removed.

Inputs:
    The scripts folder, the raw-data folder, the two limits and the patterns.

Example:
    message = prune_raw_data(station.scripts_dir, Path("/srv/audio/meteor"), 14, 500, ["*.cadu"])
    # "Removed 3 old recording file(s) from /srv/audio/meteor, freeing 9 MB" or ""
"""
from __future__ import annotations

import subprocess
from pathlib import Path


def prune_raw_data(scripts_dir: Path, raw_data_dir: Path, keep_days: int, max_mb: int,
                   patterns: list[str]) -> str:
    """Apply the limits; returns the script's one-line summary ('' when nothing was removed)."""
    if keep_days <= 0 and max_mb <= 0:
        return ""
    prune_script = scripts_dir / "tools" / "prune_recordings.sh"
    command = [str(prune_script), str(raw_data_dir), str(keep_days), str(max_mb), *patterns]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"could not run {prune_script}: {error}"
    return (completed.stdout + completed.stderr).strip()
