#!/usr/bin/env python3
"""Test helper: build a fake raw ISS recording from a packet-radio audio file.

Inputs:
    make_test_iq.py PACKETS.wav OUT.cs8 [signal_amplitude] [noise_sigma]
    Needs numpy and scipy.

Puts the audio as an FM signal on "145.825" (+12.5 kHz) with a Doppler drift from +3.3 kHz to
-3.3 kHz, a plain carrier on "145.800" (-12.5 kHz) with the same drift, and receiver noise.
The output is what the iss plugin's acquire step records, so iss_iq_demod.py can be tried
without a radio.

Example:
    python3 make_test_iq.py packets.wav /tmp/test.cs8 20 6
    python3 ../iss_iq_demod.py /tmp/test.cs8 /tmp/test --title test
"""
import sys
import wave

import numpy as np
from scipy import signal

FS = 250_000
src, out = sys.argv[1], sys.argv[2]
amp = float(sys.argv[3]) if len(sys.argv) > 3 else 20.0
sigma = float(sys.argv[4]) if len(sys.argv) > 4 else 6.0

w = wave.open(src, "rb")
rate = w.getframerate()
audio = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32)
audio /= np.abs(audio).max()
rng = np.random.default_rng(1)
total = int(len(audio) * FS / rate)
phase_a = phase_b = 0.0
done = 0
step = rate * 5                                   # five seconds of audio at a time
with open(out, "wb") as f:
    for i in range(0, len(audio), step):
        a = signal.resample_poly(audio[i:i + step], FS, rate).astype(np.float64)
        n = len(a)
        doppler = 3300.0 - 6600.0 * (done + np.arange(n)) / total
        pa = phase_a + 2 * np.pi * np.cumsum(12_500.0 + doppler + 3000.0 * a) / FS
        pb = phase_b + 2 * np.pi * np.cumsum(-12_500.0 + doppler) / FS
        phase_a, phase_b = pa[-1] % (2 * np.pi), pb[-1] % (2 * np.pi)
        iq = amp * np.exp(1j * pa) + 0.5 * amp * np.exp(1j * pb)
        iq += sigma * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
        buf = np.empty(2 * n, np.int8)
        buf[0::2] = np.clip(np.round(iq.real), -127, 127)
        buf[1::2] = np.clip(np.round(iq.imag), -127, 127)
        f.write(buf.tobytes())
        done += n
print(f"{done / FS:.0f} s written to {out}")
