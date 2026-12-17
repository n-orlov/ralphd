#!/usr/bin/env python3
"""The rise-only coverage floor (docs/ci.md "Coverage floor"): `ci/coverage-floor.json` holds, per
source area, the lowest line and branch percentage the gate may measure, one decimal each.

    ci/coverage_floor.py check [--areas coverage/areas.json] [--floor ci/coverage-floor.json]
                               [--base <floor file of origin/main>] [--only-stages <names>]
    ci/coverage_floor.py stages [--only-stages <names>]
    ci/coverage_floor.py raise [--areas coverage/areas.json] [--floor ci/coverage-floor.json]

The floor file is `{"areas": {"<area>": {"lines": 94.1, "branches": 89.3}, ...}}`. The areas are the
ones of `ci/coverage_areas.py` (tests/data/layers/area-table.json), and the measurement is that
script's `coverage/areas.json`.

`check` fails (exit 1, naming the area and the kind) when

  * a measured percentage is more than 0.1 percentage points below its floor (the allowance for
    rounding: a measurement within 0.1 pp of the floor passes), or
  * the floor file lowers a number against `--base`, the floor file of origin/main (a floor that
    lost an area or a kind counts as lowered). Without `--base`, or with a base that is not a floor
    file, nothing is compared and the output says so.

`check` skips the measurement, reports why, and still runs the comparison with the base, when
`--only-stages` names at least one stage (a build limited to some stages measured only some shards).
`--only-stages` is read the way the Jenkinsfile reads ONLY_STAGES (`splitWords`: split on runs of
commas and whitespace, empty pieces dropped), so a value of separators only (`" , , "`) names no
stage: the Jenkinsfile runs the full gate for it, and `check` treats it as one. A build that is not
limited has every shard's data, so a missing areas file is a failure there: a full gate whose
coverage step produced no data fails, naming the file, and never passes as a floor it did not
measure.

`stages` prints the stage names `--only-stages` holds and exits 0 when it names at least one (a
limited build), 1 when it names none (a full gate): the controller's shell asks it rather than
testing the raw string, so every part of the coverage step parses the selector one way.

`raise` writes the floor file with every number at least the measured one: a number the
measurement is higher than moves up to it, one it is lower than stays, and an area or kind the
file lacks is added. It never lowers a number. A floor falls only by editing the file by hand,
which `check --base` refuses on the next build.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
KINDS = ("lines", "branches")
# The allowance for rounding, in percentage points: a measurement this far below its floor, or less,
# passes.
TOLERANCE = Decimal("0.1")


class FloorError(Exception):
    """A file that is not what its name promises."""


def _read(path: Path, what: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise FloorError(f"{what} {path}: {err}") from err
    if not isinstance(data, dict) or not isinstance(data.get("areas"), dict):
        raise FloorError(f'{what} {path}: no "areas" object')
    return data


def read_floor(path: Path, what: str = "floor file") -> dict[str, dict[str, Decimal]]:
    """The floor file as `{area: {kind: percentage}}`; every number is checked to be a percentage
    of one decimal."""
    out: dict[str, dict[str, Decimal]] = {}
    for area, row in _read(path, what)["areas"].items():
        if not isinstance(row, dict):
            raise FloorError(f"{what} {path}: area {area} is not an object")
        out[area] = {}
        for kind, value in row.items():
            if kind not in KINDS:
                raise FloorError(f"{what} {path}: area {area} has an unknown kind {kind!r}")
            number = _percentage(value, f"{what} {path}: {area} {kind}")
            if number != number.quantize(Decimal("0.1")):
                raise FloorError(f"{what} {path}: {area} {kind} {value} has more than one decimal")
            out[area][kind] = number
    return out


def read_measured(path: Path) -> dict[str, dict[str, Decimal]]:
    """`coverage/areas.json` as `{area: {kind: percentage}}`."""
    out: dict[str, dict[str, Decimal]] = {}
    for area, row in _read(path, "areas file")["areas"].items():
        try:
            out[area] = {kind: _percentage(row[kind]["percent"], f"areas file {path}: {area} {kind}")
                         for kind in KINDS}
        except (KeyError, TypeError) as err:
            raise FloorError(f"areas file {path}: area {area} has no {err} percentage") from err
    return out


def _percentage(value: object, where: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FloorError(f"{where} is not a number: {value!r}")
    number = Decimal(str(value))
    if not Decimal(0) <= number <= Decimal(100):
        raise FloorError(f"{where} is not a percentage: {value}")
    return number


def _show(number: Decimal) -> str:
    return str(number.quantize(Decimal("0.1")))


def lowered(floor: dict, base: dict) -> list[str]:
    """One line for each number `floor` lowers (or drops) against `base`."""
    lines = []
    for area in sorted(base):
        for kind in sorted(base[area]):
            was = base[area][kind]
            now = floor.get(area, {}).get(kind)
            if now is None:
                lines.append(f"FAIL {area} {kind}: the floor file drops the base's floor of {_show(was)}")
            elif now < was:
                lines.append(f"FAIL {area} {kind}: the floor file lowers the base's {_show(was)} to {_show(now)}")
    return lines


def below(floor: dict, measured: dict, *, partial: bool = False) -> tuple[list[str], list[str]]:
    """(failures, notes): every measured number more than TOLERANCE under its floor fails. An area
    with a floor and no measurement fails, unless `partial` (a limited build): then it is a note."""
    failures, notes = [], []
    for area in sorted(floor):
        if area not in measured:
            (notes if partial else failures).append(
                f"{'note' if partial else 'FAIL'} {area}: no measurement for the area")
            continue
        for kind in sorted(floor[area]):
            got, want = measured[area][kind], floor[area][kind]
            gap = want - got
            if gap > TOLERANCE:
                failures.append(f"FAIL {area} {kind}: measured {_show(got)} is {_show(gap)} pp below the "
                                f"floor {_show(want)} (allowed: {_show(TOLERANCE)} pp)")
            else:
                notes.append(f"ok {area} {kind}: measured {_show(got)}, floor {_show(want)}")
    for area in sorted(set(measured) - set(floor)):
        notes.append(f"note {area}: measured, but the floor file has no floor for it")
    return failures, notes


# The Jenkinsfile's splitWords (onlyStages), `/[\s,]+/`: the separators between ONLY_STAGES' stage
# names. Java's \s is the ASCII whitespace class, spelled out so Python's Unicode \s cannot differ.
STAGE_SEPARATORS = re.compile(r"[ \t\n\x0b\f\r,]+")


def stage_words(only_stages: str) -> list[str]:
    """The stage names ONLY_STAGES holds, as the Jenkinsfile's splitWords reads them: split on runs
    of commas and whitespace, empty pieces dropped. No name: the build is a full gate."""
    return [word for word in STAGE_SEPARATORS.split(only_stages or "") if word]


def check(areas: Path, floor_path: Path, base: Path | None, only_stages: str) -> int:
    try:
        floor = read_floor(floor_path)
        failures: list[str] = []
        if base is None or not Path(base).is_file():
            print("coverage floor: no comparison with the base: it has no floor file")
        else:
            try:
                base_floor = read_floor(base, "base floor file")
            except FloorError as err:
                print(f"coverage floor: no comparison with the base: {err}")
            else:
                failures += lowered(floor, base_floor)
                print(f"coverage floor: compared with the base floor file {base}: "
                      f"{'lowers a number' if failures else 'no number lowered'}")
        limited = stage_words(only_stages)
        if limited:
            print(f"coverage floor: skipped the measurement: ONLY_STAGES ({' '.join(limited)}) "
                  "measured only some shards")
        elif not Path(areas).is_file():
            failures.append(f"FAIL no measurement: the coverage step produced no data ({areas}), so the "
                            "floor was not checked; only an ONLY_STAGES build may skip the measurement")
        else:
            bad, notes = below(floor, read_measured(areas))
            failures += bad
            for line in notes:
                print(f"coverage floor: {line}")
    except FloorError as err:
        print(f"coverage floor: {err}", file=sys.stderr)
        return 2
    for line in failures:
        print(f"coverage floor: {line}")
    if failures:
        print(f"coverage floor: failed ({len(failures)})")
        return 1
    print("coverage floor: passed")
    return 0


def raise_floor(areas: Path, floor_path: Path) -> int:
    try:
        measured = read_measured(areas)
        floor = read_floor(floor_path) if Path(floor_path).is_file() else {}
    except FloorError as err:
        print(f"coverage floor: {err}", file=sys.stderr)
        return 2
    risen = 0
    for area in sorted(measured):
        for kind in KINDS:
            got = measured[area][kind].quantize(Decimal("0.1"))
            was = floor.get(area, {}).get(kind)
            if was is None or got > was:
                floor.setdefault(area, {})[kind] = got
                risen += 1
                print(f"coverage floor: {area} {kind}: {'new floor' if was is None else _show(was) + ' ->'} {_show(got)}")
    body = {"areas": {a: {k: float(floor[a][k]) for k in KINDS if k in floor[a]} for a in sorted(floor)}}
    Path(floor_path).write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    print(f"coverage floor: raised {risen} number(s) in {floor_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    stages = sub.add_parser("stages")
    stages.add_argument("--only-stages", default="", help="the build's ONLY_STAGES")
    for name in ("check", "raise"):
        p = sub.add_parser(name)
        p.add_argument("--areas", type=Path, default=Path("coverage/areas.json"),
                       help="the measurement (ci/coverage_areas.py)")
        p.add_argument("--floor", type=Path, default=REPO_ROOT / "ci" / "coverage-floor.json")
        if name == "check":
            p.add_argument("--base", type=Path, help="the floor file of origin/main")
            p.add_argument("--only-stages", default="", help="the build's ONLY_STAGES; naming a stage skips the measurement")
    args = ap.parse_args(argv)
    if args.command == "stages":
        words = stage_words(args.only_stages)
        print(f"ONLY_STAGES: {' '.join(words)}" if words else "ONLY_STAGES: no stage named, a full gate")
        return 0 if words else 1
    if args.command == "check":
        return check(args.areas, args.floor, args.base, args.only_stages)
    return raise_floor(args.areas, args.floor)


if __name__ == "__main__":
    sys.exit(main())
