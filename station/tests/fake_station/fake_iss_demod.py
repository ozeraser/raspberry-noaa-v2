#!/usr/bin/env python3
"""Test stand-in for plugins/iss/iss_iq_demod.py, for machines without numpy/scipy/Pillow.

What it does:
    Same command line as the real demodulator; writes small but real files with the same names:
    PREFIX-145800.wav, PREFIX-145825.wav (one second of silence), PREFIX-waterfall.png and
    PREFIX-packets.txt. Each call is appended to $FAKE_TOOLS_LOG.
Inputs:
    fake_iss_demod.py RAW.cs8 OUT_PREFIX [--start EPOCH] [--title TEXT]
Example:
    python3 fake_iss_demod.py /tmp/iq.cs8 /tmp/ISS-test --start 1764762185 --title ISS-test
"""
import argparse
import json
import os
import wave
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("raw")
parser.add_argument("prefix")
parser.add_argument("--start", type=int, default=0)
parser.add_argument("--title", default="ISS")
options = parser.parse_args()

log_path = os.environ.get("FAKE_TOOLS_LOG")
if log_path:
    with open(log_path, "a") as handle:
        handle.write(json.dumps({"tool": "iss_demod", "raw": options.raw, "prefix": options.prefix,
                                 "start": options.start, "title": options.title,
                                 "raw_size": Path(options.raw).stat().st_size}) + "\n")

for channel in ("145800", "145825"):
    with wave.open(f"{options.prefix}-{channel}.wav", "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(25000)
        audio.writeframes(bytes(50000))
Path(f"{options.prefix}-waterfall.png").write_bytes(b"fake waterfall")
Path(f"{options.prefix}-packets.txt").write_text("2 packets decoded on 145.825 MHz\n\n11:43:10  TEST>APRS:hello\n11:44:10  TEST>APRS:again\n")
print("1 s of signal, 2 packets, 0 s of processing")
