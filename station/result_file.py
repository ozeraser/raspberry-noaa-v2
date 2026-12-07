"""Read and write the small JSON result file every plugin step leaves behind.

What it does:
    Each step (prepare, acquire, process) writes $RESULT_FILE, for example:
        {
          "success": true,
          "message": "Recorded 912 s to METEOR-M2-3-20261203-114302.cadu",
          "files": ["/var/ramfs/station/meteor-lrpt-20261203-114302/METEOR-M2-3-20261203-114302.cadu"]
        }
    `acquire` may add:
        "partial": true                                the recorder stopped with an error but
                                                       left a usable part of the pass
    `process` may add:
        "file_base": "ISS-20261203-114302-elev41"     name filed in decoded_passes.file_path
        "decoded_pass": {"daylight_pass": 1, ...}      extra decoded_passes columns
        "push_annotation": "METEOR-M2 3 ..."           text for the push notifications
    Plugins in any language can write the JSON themselves. Shell plugins can use this module:
        python3 -m station.result_file --success --message "Recorded" --file "$recording_path"
        python3 -m station.result_file --failure --message "SatDump wrote nothing"
        python3 -m station.result_file --success --partial --message "Recorded, but SatDump exited with 1" --file x.cadu
        python3 -m station.result_file --success --message "3 pictures" --file a.jpg \
            --db daylight_pass=1 --db gain=29.7 --push-annotation "METEOR-M2 3 ..."

Inputs:
    RESULT_FILE environment variable (set by the core for every step), or --output PATH.

Example:
    RESULT_FILE=/tmp/acquire.json python3 -m station.result_file --success --message "ok" --file /tmp/x.cadu
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class StepResult:
    """What the core knows about a finished step."""

    step: str
    success: bool
    message: str = ""
    files: list[str] = field(default_factory=list)
    exit_code: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"step": self.step, "success": self.success, "message": self.message,
                "files": self.files, "exit_code": self.exit_code, **self.extra}


def read_step_result(step: str, result_path: Path, exit_code: int) -> StepResult:
    """Combine the result file with the exit code.

    The step counts as successful only if the program exited with 0 AND (when it wrote a result
    file) the file says success. No result file: the exit code decides.
    """
    if not result_path.exists():
        message = "finished" if exit_code == 0 else f"exited with code {exit_code}"
        return StepResult(step, exit_code == 0, f"{message} (no result file written)", [], exit_code)
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
        problem = result_file_problem(data)
    except (OSError, ValueError) as error:
        return StepResult(step, False, f"result file {result_path} is not valid JSON ({error})", [], exit_code)
    if problem:
        # a wrong type must never count as success or crash the core later on
        return StepResult(step, False, f"result file {result_path} is not usable: {problem}", [], exit_code)

    files = list(data.get("files", []))
    success = data["success"] is True and exit_code == 0
    message = str(data.get("message", ""))
    if exit_code != 0 and data["success"] is True:
        message = f"{message} (but the program exited with code {exit_code})"
    extra = {key: value for key, value in data.items() if key not in ("success", "message", "files", "step", "exit_code")}
    return StepResult(step, success, message, files, exit_code, extra)


def result_file_problem(data: Any) -> str:
    """What is wrong with the content of a result file, or '' when it is usable.

    The rules: a JSON object; "success" must be true or false (not "false", not 1); "files",
    when present, a list of file names (strings); "decoded_pass", when present, an object;
    "partial", when present, true or false.
    """
    if not isinstance(data, dict):
        return "not a JSON object"
    if not isinstance(data.get("success"), bool):
        return f'"success" must be true or false, not {json.dumps(data.get("success"))}'
    files = data.get("files", [])
    if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
        return f'"files" must be a list of file names, not {json.dumps(files)[:80]}'
    if not isinstance(data.get("decoded_pass", {}), dict):
        return '"decoded_pass" must be an object of column names and values'
    if not isinstance(data.get("partial", False), bool):
        return '"partial" must be true or false'
    return ""


def parse_db_values(pairs: list[str]) -> dict[str, Any]:
    """--db name=value pairs; numbers become numbers so SQLite stores them as such."""
    values: dict[str, Any] = {}
    for pair in pairs:
        if "=" not in pair:
            raise ValueError(f"--db needs COLUMN=VALUE, not '{pair}'")
        name, text = pair.split("=", 1)
        values[name.strip()] = number_or_text(text.strip())
    return values


def number_or_text(text: str) -> Any:
    for convert in (int, float):
        try:
            return convert(text)
        except ValueError:
            continue
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m station.result_file",
                                     description="Write a plugin step result file.")
    outcome = parser.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--success", action="store_true", help="the step worked")
    outcome.add_argument("--failure", action="store_true", help="the step did not work")
    parser.add_argument("--message", default="", help="one line saying what happened")
    parser.add_argument("--partial", action="store_true",
                        help="only part of the pass was recorded (the recorder stopped with an error)")
    parser.add_argument("--file", action="append", default=[], help="a file the step produced (repeat)")
    parser.add_argument("--file-base", default="", help="name to file in decoded_passes.file_path")
    parser.add_argument("--db", action="append", default=[], help="decoded_passes COLUMN=VALUE (repeat)")
    parser.add_argument("--push-annotation", default="", help="text for push notifications")
    parser.add_argument("--output", default="", help="result file (default: $RESULT_FILE)")
    return parser


def main(arguments: list[str] | None = None) -> int:
    options = build_parser().parse_args(arguments)
    output = options.output or os.environ.get("RESULT_FILE", "")
    if not output:
        print("result_file: no --output and RESULT_FILE is not set", file=sys.stderr)
        return 2
    result: dict[str, Any] = {"success": bool(options.success), "message": options.message,
                              "files": [file for file in options.file if file]}
    if options.partial:
        result["partial"] = True
    if options.file_base:
        result["file_base"] = options.file_base
    if options.db:
        result["decoded_pass"] = parse_db_values(options.db)
    if options.push_annotation:
        result["push_annotation"] = options.push_annotation
    Path(output).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
