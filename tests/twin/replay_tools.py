#!/usr/bin/env python3
"""replay_tools.py - helper for replay_meteor_pass.sh (the plugin-system twin replay test).

What it does
    Three small jobs that are easier to read in Python than in bash:

    run-stage NAME -- COMMAND...
        Run a command, time it and record its peak memory as the stage NAME.
    wrap TOOL REAL_PROGRAM ARGS...
        Stand-in for a program the plugin calls (satdump, meteordemod, wkhtmltoimage, convert).
        It runs the real program, records seconds and peak memory in the stats folder and passes
        the exit code on. For "satdump live" it swaps the radio for the recorded slice (see
        replay_satdump below). This lets the real plugin scripts run unchanged on a machine
        without an SDR, and gives per-stage numbers without touching the plugin code.
    finish ...
        Reads everything the run left behind, applies the pass/fail checks, compares the stage
        timings with the baseline, writes result.json and summary.txt, and exits non-zero on failure.

Inputs
    Environment: REPLAY_STATS_DIR (where records are kept), REPLAY_FILE (the .cu8 slice) and
    REPLAY_DEMOD_CEILING (longest allowed demodulation, seconds). `finish` takes its options on
    the command line (see replay_meteor_pass.sh, which is the only caller).

Outputs
    $REPLAY_STATS_DIR/stages.jsonl, $REPLAY_STATS_DIR/wrap.jsonl; with `finish`: result.json,
    summary.txt and the baseline file when it is created or updated.

Example
    python3 replay_tools.py run-stage slice -- dd if=a of=b bs=1M count=10
    python3 replay_tools.py finish --stats-dir /tmp/stats --out-dir /tmp/out ...
"""
import argparse
import glob
import json
import os
import re
import resource
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

# How long the decoder gets to finish its queue after the last byte of the slice was read.
DRAIN_SECONDS = 20

# Budget rules (also explained in replay_meteor_pass.sh and baseline.json):
#   FAIL when a stage is slower than baseline x BUDGET_FACTOR (default 1.30),
#   WARN when slower than baseline x WARN_FACTOR (default 1.15).
# A few seconds of slack are added so that tiny stages (a 2 s check) do not fail on noise.
DEFAULT_BUDGET_FACTOR = 1.30
DEFAULT_WARN_FACTOR = 1.15
SLACK_SECONDS = 5
SLACK_MB = 8

# The stages in the order they are reported.
STAGE_NAMES = ["slice", "demod_cadu", "decode_pictures", "annotate_thumbnails", "db_web_check"]


def peak_megabytes_of_children() -> int:
    """Largest resident memory (MB) of any child this process has waited for (Linux: kB)."""
    return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024


def append_json_line(path: str, record: dict) -> None:
    with open(path, "a") as handle:
        handle.write(json.dumps(record) + "\n")


def read_json_lines(path: str) -> list:
    if not os.path.exists(path):
        return []
    with open(path) as handle:
        return [json.loads(line) for line in handle if line.strip()]


# ---------------------------------------------------------------------------------------------
# run-stage
# ---------------------------------------------------------------------------------------------
def used_memory_mb() -> int:
    """System memory in use: MemTotal minus MemAvailable, in MB (from /proc/meminfo)."""
    values = {}
    with open("/proc/meminfo") as handle:
        for line in handle:
            name, _, rest = line.partition(":")
            values[name] = int(rest.split()[0])
    return (values["MemTotal"] - values["MemAvailable"]) // 1024


def sample_memory_until_stopped(stop_event, samples_path: str) -> None:
    """Write "epoch used_mb" once a second. The annotation step calls programs by absolute path, so
    the stand-ins cannot see them; this whole-system figure is how its memory use is measured."""
    with open(samples_path, "w") as handle:
        while not stop_event.is_set():
            handle.write(f"{time.time():.0f} {used_memory_mb()}\n")
            handle.flush()
            stop_event.wait(1.0)


def command_run_stage(arguments) -> int:
    import threading
    stop_event = threading.Event()
    sampler = threading.Thread(target=sample_memory_until_stopped, daemon=True, args=(
        stop_event, os.path.join(os.environ["REPLAY_STATS_DIR"], f"memory-{arguments.name}.txt")))
    sampler.start()
    start = time.time()
    exit_code = subprocess.call(arguments.command)
    stop_event.set()
    sampler.join(timeout=5)
    record = {"stage": arguments.name, "seconds": round(time.time() - start, 1),
              "peak_mb": peak_megabytes_of_children(), "exit": exit_code}
    append_json_line(os.path.join(os.environ["REPLAY_STATS_DIR"], "stages.jsonl"), record)
    return exit_code


# ---------------------------------------------------------------------------------------------
# wrap (tool stand-ins)
# ---------------------------------------------------------------------------------------------
def find_open_file_position(process_id: int, file_path: str):
    """Read position of `file_path` in the process, or None when it is not open (Linux /proc)."""
    descriptor_dir = f"/proc/{process_id}/fd"
    try:
        for descriptor in os.listdir(descriptor_dir):
            if os.path.realpath(os.path.join(descriptor_dir, descriptor)) == file_path:
                with open(f"/proc/{process_id}/fdinfo/{descriptor}") as info:
                    for line in info:
                        if line.startswith("pos:"):
                            return int(line.split()[1])
    except OSError:
        pass
    return None


def replay_satdump(real_satdump: str, arguments: list) -> int:
    """Run `satdump live` on the recorded slice instead of a radio and stop it when the file is used up.

    Why this is needed: in live mode SatDump never stops at the end of a file, so a plain
    --timeout would always cost the full timeout. Here the timeout is only a ceiling: once the whole
    file has been read (plus a short drain time), SatDump is told to finish
    (SIGINT, which makes it write its files and exit). Then the stage time means "time to decode
    this slice", which is what a baseline can compare.
    Why --baseband_type cu8: without it SatDump silently ignores the format (SNR 0, empty .cadu).
    """
    pipeline, output_dir = arguments[1], arguments[2]
    slice_path = os.path.realpath(os.environ["REPLAY_FILE"])
    slice_bytes = os.path.getsize(slice_path)
    ceiling_seconds = int(os.environ.get("REPLAY_DEMOD_CEILING", "3000"))
    command = [real_satdump, "live", pipeline, output_dir, "--source", "file", "--file_path", slice_path,
               "--baseband_type", "cu8", "--samplerate", "1.024e6", "--frequency", "137.9e6",
               "--fill_missing", "--timeout", str(ceiling_seconds)]
    print(f"[replay] {' '.join(command)}", file=sys.stderr, flush=True)
    process = subprocess.Popen(command)
    cadu_path = os.path.join(output_dir, f"{pipeline}.cadu")

    # SatDump's file source starts again from the beginning when it reaches the end of the file
    # (seen on 1.2.1: the .cadu keeps growing with duplicate frames). So "the file has been read
    # completely" shows up as the read position jumping backwards (or touching the end).
    # A short drain time then lets the decoder finish what is still queued.
    highest_position = 0
    finished_reading_at = None
    while process.poll() is None:
        time.sleep(2)
        position = find_open_file_position(process.pid, slice_path)
        if position is not None:
            wrapped_around = position < highest_position - 1024 * 1024
            highest_position = max(highest_position, position)
            if finished_reading_at is None and (wrapped_around or position >= slice_bytes):
                finished_reading_at = time.time()
                print("[replay] slice read completely, draining the decoder", file=sys.stderr, flush=True)
        if finished_reading_at is not None and time.time() - finished_reading_at >= DRAIN_SECONDS:
            print("[replay] stopping SatDump", file=sys.stderr, flush=True)
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()
            break
    process.wait()
    # SatDump stopped by our SIGINT is a normal end here
    return 0 if os.path.exists(cadu_path) else process.returncode


def command_wrap(arguments) -> int:
    start = time.time()
    if arguments.tool == "satdump" and arguments.args[:1] == ["live"] and os.environ.get("REPLAY_FILE"):
        exit_code = replay_satdump(arguments.real, arguments.args)
    else:
        exit_code = subprocess.call([arguments.real] + arguments.args)
    append_json_line(os.path.join(os.environ["REPLAY_STATS_DIR"], "wrap.jsonl"),
                     {"tool": arguments.tool, "start": round(start), "end": round(time.time()),
                      "seconds": round(time.time() - start, 1),
                      "peak_mb": peak_megabytes_of_children(), "exit": exit_code})
    return exit_code


# ---------------------------------------------------------------------------------------------
# finish: checks, budgets, report
# ---------------------------------------------------------------------------------------------
def http_status(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            response.read(1)
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, OSError):
        return 0


def check_picture(path: str, min_lit_percent: float, min_spread: float) -> dict:
    """A real picture is not black and not flat: enough lit pixels, and those vary in brightness.

    Projected METEOR pictures are mostly black (the area the satellite did not see), so the test
    looks at the lit pixels only. Pure noise would pass the spread test but is excluded by the
    neighbour test: in an image neighbouring pixels are alike, in noise they are not.
    """
    from PIL import Image  # imported here so run-stage/wrap work without Pillow
    picture = Image.open(path).convert("L")
    picture.thumbnail((400, 400))
    pixels = list(picture.getdata())
    lit = [value for value in pixels if value > 16]
    lit_percent = 100.0 * len(lit) / max(1, len(pixels))
    if len(lit) < 2:
        return {"file": os.path.basename(path), "ok": False, "lit_percent": round(lit_percent, 2),
                "spread": 0, "neighbour_difference": 0}
    mean = sum(lit) / len(lit)
    spread = (sum((value - mean) ** 2 for value in lit) / len(lit)) ** 0.5
    width = picture.size[0]
    differences = [abs(pixels[i] - pixels[i + 1]) for i in range(len(pixels) - 1)
                   if (i + 1) % width and pixels[i] > 16 and pixels[i + 1] > 16]
    neighbour_difference = sum(differences) / max(1, len(differences))
    is_real = (lit_percent >= min_lit_percent and spread >= min_spread
               and neighbour_difference < 0.5 * spread + 10)
    return {"file": os.path.basename(path), "ok": is_real, "lit_percent": round(lit_percent, 2),
            "spread": round(spread, 1), "neighbour_difference": round(neighbour_difference, 1)}


def load_baseline(path: str) -> dict:
    if os.path.exists(path):
        with open(path) as handle:
            return json.load(handle)
    return {}


def judge_stage(name: str, measured: dict, expected: dict, ceilings: dict, budget_factor: float,
                warn_factor: float) -> dict:
    """PASS / WARN / FAIL for one stage; time and memory are both judged."""
    seconds, peak_mb = measured["seconds"], measured["peak_mb"]
    verdict = {"stage": name, "status": "PASS", "seconds": seconds, "peak_mb": peak_mb, "details": []}
    ceiling = ceilings[name]
    verdict["absolute_ceiling_seconds"] = ceiling
    if seconds > ceiling:
        verdict["status"] = "FAIL"
        verdict["details"].append(f"{seconds} s is over the absolute ceiling of {ceiling} s")
    if expected:
        budget_seconds = round(expected["expected_seconds"] * budget_factor + SLACK_SECONDS, 1)
        warn_seconds = expected["expected_seconds"] * warn_factor + SLACK_SECONDS
        budget_mb = round(expected["max_peak_mb"] * budget_factor + SLACK_MB)
        verdict.update({"baseline_seconds": expected["expected_seconds"], "budget_seconds": budget_seconds,
                        "baseline_peak_mb": expected["max_peak_mb"], "budget_peak_mb": budget_mb})
        if seconds > budget_seconds:
            verdict["status"] = "FAIL"
            verdict["details"].append(f"{seconds} s is over the budget of {budget_seconds} s")
        elif seconds > warn_seconds and verdict["status"] == "PASS":
            verdict["status"] = "WARN"
            verdict["details"].append(f"{seconds} s is slower than {warn_factor}x the baseline")
        if peak_mb > budget_mb:
            verdict["status"] = "FAIL"
            verdict["details"].append(f"peak memory {peak_mb} MB is over the budget of {budget_mb} MB")
    return verdict


def command_finish(arguments) -> int:
    stats_dir = arguments.stats_dir
    budget_factor = float(os.environ.get("REPLAY_BUDGET_FACTOR", DEFAULT_BUDGET_FACTOR))
    warn_factor = float(os.environ.get("REPLAY_WARN_FACTOR", DEFAULT_WARN_FACTOR))
    stage_records = {record["stage"]: record for record in read_json_lines(os.path.join(stats_dir, "stages.jsonl"))}
    tool_records = read_json_lines(os.path.join(stats_dir, "wrap.jsonl"))

    def tool_total(tool: str) -> dict:
        records = [record for record in tool_records if record["tool"] == tool]
        return {"seconds": round(sum(record["seconds"] for record in records), 1),
                "peak_mb": max([record["peak_mb"] for record in records] or [0]), "runs": len(records)}

    with open(arguments.run_log) as handle:
        run_log = handle.read()
    checks = []

    def add_check(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "status": "PASS" if ok else "FAIL", "detail": detail})

    # --- the run itself ---
    add_check("job_finished", arguments.run_exit == 0, f"run-now exit code {arguments.run_exit}")

    # --- stage timings from the runner's own log lines ---
    acquire_match = re.search(r"acquire worked in (\d+) s - Recorded (\d+) kB to (\S+)\.cadu", run_log)
    process_match = re.search(r"process (?:worked|failed after|finished) ?(?:in )?(\d+) s", run_log)
    file_base = acquire_match.group(3) if acquire_match else ""
    cadu_kb = int(acquire_match.group(2)) if acquire_match else 0
    process_seconds = float(process_match.group(1)) if process_match else 0.0
    demod_tool, decode_tool = tool_total("satdump"), tool_total("meteordemod")

    measured = {name: stage_records[name] for name in ("slice", "db_web_check") if name in stage_records}
    measured["demod_cadu"] = {"seconds": float(acquire_match.group(1)) if acquire_match else 0.0,
                              "peak_mb": demod_tool["peak_mb"]}
    measured["decode_pictures"] = {"seconds": decode_tool["seconds"], "peak_mb": decode_tool["peak_mb"]}
    # Annotation = the rest of the process step after MeteorDemod (annotate, thumbnails, polar plots,
    # the 2 s pause the plugin leaves after MeteorDemod).
    # Its memory is the highest system-wide use sampled after MeteorDemod finished (see
    # sample_memory_until_stopped); that includes the rest of the system, so it reads a little high.
    decode_end = max([record["end"] for record in tool_records if record["tool"] == "meteordemod"] or [0])
    samples_path = os.path.join(stats_dir, "memory-run_now_total.txt")
    annotate_samples = []
    if os.path.exists(samples_path):
        with open(samples_path) as handle:
            annotate_samples = [int(line.split()[1]) for line in handle
                                if len(line.split()) == 2 and int(line.split()[0]) >= decode_end]
    measured["annotate_thumbnails"] = {"seconds": round(max(0.0, process_seconds - decode_tool["seconds"]), 1),
                                       "peak_mb": max(annotate_samples or [0])}
    measured.setdefault("slice", {"seconds": 0.0, "peak_mb": 0})

    # --- recording checks ---
    add_check("cadu_size", cadu_kb >= arguments.min_cadu_kb, f"{cadu_kb} kB (minimum {arguments.min_cadu_kb} kB)")
    acquire_logs = [os.path.join(arguments.jobs_dir, "acquire.log")]
    snr_values = []
    synced = False
    for log_path in acquire_logs:
        if not os.path.exists(log_path):
            continue
        with open(log_path, errors="replace") as handle:
            text = handle.read()
        snr_values += [float(value) for value in re.findall(r"Peak SNR: ([0-9.]+)dB", text)]
        synced = synced or "Deframer : SYNCED" in text
    best_snr = max(snr_values or [0.0])
    add_check("decoder_lock", synced and best_snr >= arguments.min_snr_db,
              f"deframer synced={synced}, peak SNR {best_snr} dB (minimum {arguments.min_snr_db} dB)")

    # --- pictures ---
    pictures = sorted(path for path in glob.glob(os.path.join(arguments.images_dir, f"{file_base}-*.jpg"))
                      if "website-thumbnail" not in path) if file_base else []
    picture_results = [check_picture(path, arguments.min_lit_percent, arguments.min_spread) for path in pictures]
    good_pictures = [result for result in picture_results if result["ok"]]
    add_check("pictures_made", len(pictures) >= arguments.min_pictures,
              f"{len(pictures)} picture(s) (minimum {arguments.min_pictures})")
    add_check("pictures_not_blank_or_noise", len(good_pictures) >= arguments.min_pictures,
              f"{len(good_pictures)} of {len(picture_results)} pass the lit-pixel and spread test")
    thumbnails = glob.glob(os.path.join(arguments.images_dir, "thumb", f"{file_base}-*.jpg")) if file_base else []
    add_check("thumbnails_made", len(thumbnails) >= arguments.min_pictures, f"{len(thumbnails)} thumbnail(s)")

    # --- database row and web panel (timed as the db_web_check stage) ---
    web_start = time.time()
    row = None
    if file_base and os.path.exists(arguments.db_file):
        connection = sqlite3.connect(arguments.db_file)
        row = connection.execute("SELECT id, file_path, img_count FROM decoded_passes WHERE file_path = ?",
                                 (file_base,)).fetchone()
        connection.close()
    # (img_count is left empty by the classic scripts too - the web panel counts the files itself)
    add_check("gallery_db_row", row is not None, f"decoded_passes row {row}")
    web_ok, web_detail = False, "no row to look up"
    if row is not None:
        statuses = {"captures list": http_status(f"{arguments.web_url}/captures"),
                    "capture page": http_status(f"{arguments.web_url}/captures/{row[0]}"),
                    "image list": http_status(f"{arguments.web_url}/captures/listImages?pass_id={row[0]}")}
        if pictures:
            statuses["picture"] = http_status(f"{arguments.web_url}/images/{os.path.basename(pictures[0])}")
            statuses["thumbnail"] = http_status(f"{arguments.web_url}/images/thumb/{os.path.basename(pictures[0])}")
        web_ok = all(code == 200 for code in statuses.values())
        web_detail = ", ".join(f"{name} HTTP {code}" for name, code in statuses.items())
        listing = urllib.request.urlopen(f"{arguments.web_url}/captures", timeout=60).read().decode("utf-8", "replace")
        listed = file_base in listing
        images_page = urllib.request.urlopen(f"{arguments.web_url}/captures/listImages?pass_id={row[0]}",
                                             timeout=60).read().decode("utf-8", "replace")
        images_listed = all(os.path.basename(path) in images_page for path in pictures)
        web_ok = web_ok and listed and images_listed
        web_detail += f", pass listed on /captures: {listed}, pictures listed on its page: {images_listed}"
    add_check("web_panel", web_ok, web_detail)
    measured["db_web_check"] = {"seconds": round(measured["db_web_check"]["seconds"] + time.time() - web_start, 1)
                                if "db_web_check" in stage_records else round(time.time() - web_start, 1),
                                "peak_mb": 0}

    # --- budgets against the baseline kept for this machine and slice ---
    baseline_file = load_baseline(arguments.baseline_file)
    key = arguments.baseline_key
    expected_stages = baseline_file.get(key, {}).get("stages", {})
    ceilings = {"slice": 300, "demod_cadu": int(os.environ.get("REPLAY_DEMOD_CEILING", "3000")) + 120,
                "decode_pictures": 1800, "annotate_thumbnails": 900, "db_web_check": 120}
    stage_verdicts = [judge_stage(name, measured[name], expected_stages.get(name), ceilings, budget_factor, warn_factor)
                      for name in STAGE_NAMES]
    total_seconds = round(sum(stage["seconds"] for stage in stage_verdicts), 1)

    checks_failed = [check for check in checks if check["status"] == "FAIL"]
    stages_failed = [stage for stage in stage_verdicts if stage["status"] == "FAIL"]
    functional_ok = not checks_failed
    baseline_note = "compared with baseline"
    if not expected_stages or arguments.update_baseline:
        # Only a run whose checks all passed may become the reference.
        if functional_ok:
            baseline_file[key] = {
                "machine": arguments.machine, "cpu": arguments.cpu_description, "ram_mb": arguments.ram_mb,
                "slice_seconds": arguments.slice_seconds, "recorded": time.strftime("%Y-%m-%d"),
                "note": "Budgets: FAIL above expected x 1.30 (+5 s / +8 MB slack), WARN above x 1.15. "
                        "Emulated twin numbers; never compare with a real Pi (keyed by machine).",
                "stages": {stage["stage"]: {"expected_seconds": stage["seconds"],
                                            "max_peak_mb": stage["peak_mb"]} for stage in stage_verdicts}}
            with open(arguments.baseline_file, "w") as handle:
                json.dump(baseline_file, handle, indent=2)
                handle.write("\n")
            baseline_note = "baseline updated" if expected_stages else "baseline created"
            stages_failed = []  # nothing to compare with
            for stage in stage_verdicts:
                if stage["status"] == "FAIL" and not stage["details"][0].startswith("absolute"):
                    stage["status"] = "PASS"
        else:
            baseline_note = "no baseline written because the checks failed"

    overall = "PASS" if functional_ok and not stages_failed else "FAIL"
    result = {"status": overall, "baseline": baseline_note, "baseline_key": key, "total_seconds": total_seconds,
              "file_base": file_base, "stages": stage_verdicts, "checks": checks, "pictures": picture_results,
              "slice_seconds": arguments.slice_seconds, "machine": arguments.machine}
    os.makedirs(arguments.out_dir, exist_ok=True)
    with open(os.path.join(arguments.out_dir, "result.json"), "w") as handle:
        json.dump(result, handle, indent=2)
        handle.write("\n")

    lines = [f"Meteor replay on {arguments.machine}: {overall} ({baseline_note}), total {total_seconds} s"]
    for stage in stage_verdicts:
        if "baseline_seconds" in stage:
            lines.append(f"  {stage['stage']} {stage['seconds']} s (baseline {stage['baseline_seconds']} s, budget "
                         f"{stage['budget_seconds']} s), peak {stage['peak_mb']} MB (budget {stage['budget_peak_mb']} MB) "
                         f"{stage['status']}")
        else:
            lines.append(f"  {stage['stage']} {stage['seconds']} s, peak {stage['peak_mb']} MB (no baseline) {stage['status']}")
        lines += [f"      {detail}" for detail in stage["details"]]
    lines += [f"  check {check['check']}: {check['status']} - {check['detail']}" for check in checks]
    summary = "\n".join(lines)
    with open(os.path.join(arguments.out_dir, "summary.txt"), "w") as handle:
        handle.write(summary + "\n")
    print(summary)
    return 0 if overall == "PASS" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="subcommand", required=True)

    run_stage = commands.add_parser("run-stage")
    run_stage.add_argument("name")
    run_stage.add_argument("command", nargs=argparse.REMAINDER)

    wrap = commands.add_parser("wrap")
    wrap.add_argument("tool")
    wrap.add_argument("real")
    wrap.add_argument("args", nargs=argparse.REMAINDER)

    finish = commands.add_parser("finish")
    for option, kind, default in [
            ("--stats-dir", str, None), ("--out-dir", str, None), ("--run-log", str, None),
            ("--run-exit", int, 1), ("--jobs-dir", str, None), ("--images-dir", str, "/srv/images"),
            ("--db-file", str, None), ("--web-url", str, "http://localhost"), ("--baseline-file", str, None),
            ("--baseline-key", str, None), ("--machine", str, None), ("--cpu-description", str, ""),
            ("--ram-mb", int, 0), ("--slice-seconds", int, 0), ("--min-cadu-kb", int, 300),
            ("--min-snr-db", float, 5.0), ("--min-pictures", int, 2), ("--min-lit-percent", float, 2.0),
            ("--min-spread", float, 10.0)]:
        finish.add_argument(option, type=kind, default=default)
    finish.add_argument("--update-baseline", action="store_true")
    return parser


def main() -> int:
    arguments = build_parser().parse_args()
    if arguments.subcommand == "run-stage":
        if arguments.command[:1] == ["--"]:
            arguments.command = arguments.command[1:]
        return command_run_stage(arguments)
    if arguments.subcommand == "wrap":
        return command_wrap(arguments)
    return command_finish(arguments)


if __name__ == "__main__":
    sys.exit(main())
