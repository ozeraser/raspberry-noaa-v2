#!/usr/bin/env python3
"""Turn one raw ISS recording into two audio files, a waterfall picture and decoded packet text.

Part of the iss plugin (plugins/iss): its acquire step saves a 250 kHz wide slice of radio
spectrum centred between the two ISS frequencies with SatDump, so one recording holds both:

    145.800 MHz  crew voice and picture (SSTV) transmissions      12.5 kHz below the centre
    145.825 MHz  packet radio (APRS) relayed by the station       12.5 kHz above the centre

Inputs:
    iss_iq_demod.py RAW.cs8 OUT_PREFIX [--start EPOCH] [--title TEXT]
    RAW.cs8 is signed 8-bit I/Q at 250000 samples a second (SatDump "cs8").
    Needs numpy, scipy and Pillow; packet decoding uses direwolf's `atest` when installed.

writes  OUT_PREFIX-145800.wav, OUT_PREFIX-145825.wav   FM audio, 25 kHz, 16 bit, mono
        OUT_PREFIX-waterfall.png                        radio spectrum against time
        OUT_PREFIX-packets.txt                          packets decoded from 145.825 (direwolf "atest")

Example:
    python3 iss_iq_demod.py /tmp/iq.cs8 /tmp/ISS-20261203-114302-elev41 --start 1764762185 --title ISS-test
"""
import argparse
import re
import subprocess
import sys
import time
import wave

import numpy as np
from scipy import signal

FS = 250_000            # raw sample rate
DEC1 = 5                # 250 kHz -> 50 kHz, one channel
FS1 = FS // DEC1
DEC2 = 2                # 50 kHz -> 25 kHz audio
FS_AUDIO = FS1 // DEC2
CHUNK = FS              # one second at a time; a multiple of 20, so the mixers below repeat exactly
CHANNELS = (("145800", -12_500.0), ("145825", +12_500.0))
FULL_SCALE_HZ = 15_000.0   # FM deviation that maps to full scale in the audio file

# Channel filter in two steps, which is several times cheaper than one sharp filter at 250 kHz:
#   1. a short filter while dropping to 50 kHz; it only has to stop what would fold back onto
#      the channel (everything more than 37.5 kHz away);
#   2. the sharp filter at 50 kHz, about +-11 kHz flat. Room for the signal (+-8 kHz) plus the
#      Doppler shift (+-3.5 kHz), and it stops short of the neighbouring channel 25 kHz away.
L1 = 41
H1 = signal.firwin(L1, 25_000, fs=FS).astype(np.float32)
LC = 81
HC = signal.firwin(LC, 12_000, fs=FS1).astype(np.float32)
# Audio filter: 101 taps at 50 kHz, flat to about 3.7 kHz (voice, SSTV and 1200 baud packet tones).
L2 = 101
H2 = signal.firwin(L2, 4_500, fs=FS1).astype(np.float32)
assert (L1 - 1) % DEC1 == 0 and (L2 - 1) % DEC2 == 0 and CHUNK % 20 == 0

# Waterfall: 4096-point spectra (61 Hz a bin), the middle +-31.25 kHz, two bins averaged.
NFFT = 4096
WF_HALF_BINS = 512
WINDOW = np.hanning(NFFT).astype(np.float32)


class Channel:
    """One FM channel: shift it to the centre, filter, demodulate, filter the audio."""

    def __init__(self, name, offset_hz, wav_path):
        self.name = name
        n = np.arange(CHUNK)
        self.mixer = np.exp(-2j * np.pi * offset_hz * n / FS).astype(np.complex64)
        self.tail1 = np.zeros(L1 - 1, np.complex64)
        self.tailc = np.zeros(LC - 1, np.complex64)
        self.prev = np.complex64(1)
        self.tail2 = np.zeros(L2 - 1, np.float32)
        self.dc_state = np.zeros(1)
        self.wav = wave.open(wav_path, "wb")
        self.wav.setnchannels(1)
        self.wav.setsampwidth(2)
        self.wav.setframerate(FS_AUDIO)

    def feed(self, x):
        n = len(x) - len(x) % (DEC1 * DEC2)
        if n == 0:
            return
        mixed = x[:n] * self.mixer[:n]
        block = np.concatenate((self.tail1, mixed))
        self.tail1 = block[-(L1 - 1):]
        start = (L1 - 1) // DEC1
        y = signal.upfirdn(H1, block, down=DEC1)[start:start + n // DEC1]

        block = np.concatenate((self.tailc, y))
        self.tailc = block[-(LC - 1):]
        y = signal.upfirdn(HC, block)[LC - 1:LC - 1 + len(y)]

        z = np.concatenate(([self.prev], y))
        self.prev = y[-1]
        hz = np.angle(z[1:] * np.conj(z[:-1])).astype(np.float32) * (FS1 / (2 * np.pi))

        block = np.concatenate((self.tail2, hz))
        self.tail2 = block[-(L2 - 1):]
        start = (L2 - 1) // DEC2
        audio = signal.upfirdn(H2, block, down=DEC2)[start:start + len(hz) // DEC2]

        # Take out the steady offset the Doppler shift leaves behind (a 20 Hz high-pass).
        audio, self.dc_state = signal.lfilter([1.0, -1.0], [1.0, -0.995], audio, zi=self.dc_state)
        pcm = np.clip(audio / FULL_SCALE_HZ, -1.0, 1.0) * 32767.0
        self.wav.writeframes(pcm.astype("<i2").tobytes())

    def close(self):
        self.wav.close()


def spectrum_row(x):
    """Average power spectrum of one second, middle +-31.25 kHz, 512 values, low frequency first."""
    segments = len(x) // NFFT
    if segments == 0:
        return None
    blocks = x[:segments * NFFT].reshape(segments, NFFT) * WINDOW
    power = (np.abs(np.fft.fft(blocks, axis=1)) ** 2).mean(axis=0)
    power = np.fft.fftshift(power)
    mid = NFFT // 2
    power = power[mid - WF_HALF_BINS:mid + WF_HALF_BINS]
    return power.reshape(-1, 2).mean(axis=1).astype(np.float32)


PALETTE = np.array([(0, 0, 0), (10, 10, 80), (60, 20, 140), (160, 30, 120),
                    (230, 80, 40), (250, 180, 40), (255, 255, 200)], np.float32)


def save_waterfall(rows, path, title):
    """rows: one spectrum a second. Picture: time left to right, frequency bottom to top."""
    from PIL import Image, ImageDraw
    if not rows:
        return False
    db = 10 * np.log10(np.array(rows) + 1e-12)          # (seconds, 512)
    db -= np.median(db, axis=0)                          # flatten: remove what never changes
    level = np.clip((db + 1.0) / 16.0, 0.0, 1.0)         # -1 dB .. +15 dB above the usual level
    pos = level * (len(PALETTE) - 1)
    low = np.floor(pos).astype(int).clip(0, len(PALETTE) - 2)
    frac = (pos - low)[..., None]
    rgb = (PALETTE[low] * (1 - frac) + PALETTE[low + 1] * frac).astype(np.uint8)
    rgb = np.repeat(rgb, 2, axis=0)                      # two pixels a second
    rgb = rgb.transpose(1, 0, 2)[::-1]                   # frequency upwards, time to the right
    plot = Image.fromarray(rgb, "RGB")

    left, top, bottom, right = 86, 22, 30, 10
    w, h = plot.size
    img = Image.new("RGB", (left + w + right, top + h + bottom), (0, 0, 0))
    img.paste(plot, (left, top))
    d = ImageDraw.Draw(img)
    white, grey = (235, 235, 235), (150, 150, 150)
    d.text((left, 5), title, fill=white)
    hz_per_px = (FS / NFFT) * 2
    for label, offset in (("145.825", 12_500), ("145.8125", 0), ("145.800", -12_500)):
        y = top + h / 2 - offset / hz_per_px
        d.line((left - 6, y, left - 1, y), fill=white)
        d.text((4, y - 5), label + " MHz", fill=white if offset else grey)
    seconds = len(rows)
    for t in range(0, seconds + 1, 60):
        x = left + t * 2
        d.line((x, top + h, x, top + h + 5), fill=white)
        d.text((x - 8, top + h + 9), f"{t // 60} min", fill=white)
    img.save(path)
    return True


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
DECODED = re.compile(r"^DECODED\[\d+\]\s+(\d+):(\d+(?:\.\d+)?)")


def decode_packets(wav_path, txt_path, start_epoch):
    """Run direwolf's atest over the 145.825 audio and write the frames as plain text."""
    try:
        run = subprocess.run(["atest", "-B", "1200", wav_path], capture_output=True, timeout=1800)
        text = run.stdout.decode("latin-1", "replace") + run.stderr.decode("latin-1", "replace")
    except (OSError, subprocess.TimeoutExpired) as err:
        open(txt_path, "w").write(f"Packet decoder did not run: {err}\n")
        return -1
    frames, at = [], None
    for line in ANSI.sub("", text).splitlines():
        line = line.strip()
        m = DECODED.match(line)
        if m:
            at = int(m.group(1)) * 60 + float(m.group(2))
        elif at is not None and line.startswith("["):
            frame = line.split("]", 1)[1].strip()
            frame = "".join(c if 32 <= ord(c) < 127 else "." for c in frame)[:400]
            if start_epoch:
                stamp = time.strftime("%H:%M:%S", time.localtime(start_epoch + at))
            else:
                stamp = f"+{int(at) // 60}:{int(at) % 60:02d}"
            frames.append(f"{stamp}  {frame}")
            at = None
    with open(txt_path, "w") as out:
        if frames:
            out.write(f"{len(frames)} packet{'s' if len(frames) != 1 else ''} decoded on 145.825 MHz\n\n")
            out.write("\n".join(frames) + "\n")
        else:
            out.write("No packets decoded on 145.825 MHz during this pass.\n")
    return len(frames)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("raw")
    ap.add_argument("prefix")
    ap.add_argument("--start", type=int, default=0, help="recording start, seconds since 1970")
    ap.add_argument("--title", default="ISS")
    args = ap.parse_args()

    channels = [Channel(name, off, f"{args.prefix}-{name}.wav") for name, off in CHANNELS]
    rows = []
    began = time.time()
    with open(args.raw, "rb") as raw:
        while True:
            data = raw.read(CHUNK * 2)
            if len(data) < 2 * NFFT:
                break
            data = data[:len(data) - len(data) % 2]
            x = np.frombuffer(data, np.int8).astype(np.float32).view(np.complex64) / 128.0
            row = spectrum_row(x)
            if row is not None:
                rows.append(row)
            for ch in channels:
                ch.feed(x)
    for ch in channels:
        ch.close()
    seconds = len(rows)
    save_waterfall(rows, f"{args.prefix}-waterfall.png",
                   f"{args.title}   radio spectrum, {seconds} s   (brighter = stronger than usual)")
    count = decode_packets(f"{args.prefix}-145825.wav", f"{args.prefix}-packets.txt", args.start)
    print(f"{seconds} s of signal, {count} packets, {time.time() - began:.0f} s of processing")


if __name__ == "__main__":
    sys.exit(main())
