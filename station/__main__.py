"""Entry point so the core can be started with `python3 -m station`.

What it does:
    Hands the command line over to station.cli.main().
Inputs:
    The command line (see `python3 -m station --help`).
Example:
    cd ~/raspberry-noaa-v2 && python3 -m station validate
"""
import sys

from station.cli import main

if __name__ == "__main__":
    sys.exit(main())
