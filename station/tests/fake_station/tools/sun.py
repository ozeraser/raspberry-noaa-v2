#!/usr/bin/env python3
"""Test stand-in for scripts/tools/sun.py: prints the sun elevation for a unix time.

The real script needs the ephem and envbash modules and the station location. This one prints
$FAKE_SUN_ELEVATION (default 20), or, when $FAKE_SUN_NIGHT_FROM is set, -30 for times at or
after that unix time - enough to test the "sun too low" filter.
Inputs: one unix time. Example: FAKE_SUN_ELEVATION=-10 python3 sun.py 1764930000
"""
import os
import sys

moment = int(sys.argv[1])
night_from = os.environ.get("FAKE_SUN_NIGHT_FROM")
if night_from and moment >= int(night_from):
    print(-30)
else:
    print(int(os.environ.get("FAKE_SUN_ELEVATION", "20")))
