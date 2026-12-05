#!/usr/bin/env python3
"""Test stand-in for scripts/image_processors/polar_plot.py: writes a small file at argument 9.

Inputs: sat tle start end lat lon min_elev direction output kind.
Example: python3 polar_plot.py "METEOR-M2 3" x.tle 1 2 0 0 30 Northbound out.png direction
"""
import sys

with open(sys.argv[9], "wb") as handle:
    handle.write(b"fake polar plot " + sys.argv[10].encode())
