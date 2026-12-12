"""Example plugin check for Tabayyun (spec 046; author guide: docs/plugins.md).

A check is a function `(table, params, context) -> list of findings`. It runs in a sandbox:
no network, no files outside this folder and the Python installation, no other programs.
"""

import pyarrow as pa
import pyarrow.compute as pc

HOUR_NS = 3_600_000_000_000
# An hour with fewer values than this says too little about how the source rounds.
MIN_VALUES = 10


def round_numbers(table: pa.Table, params: dict, context: dict) -> list[dict]:
    """Flag the hours in which more than `max_share` of the values are whole multiples of
    `step`: a sign of manual entry, a coarse sensor or a substituted value.

    `table` has the columns `ts` (int64 ns since the epoch, UTC), `value` (float64, null =
    missing) and `quality` (text). Neighbouring flagged hours become one finding.
    """
    step = float(params["step"])
    max_share = float(params["max_share"])
    if step <= 0:
        raise ValueError("step must be above 0")
    present = table.filter(pc.is_valid(table["value"]))
    if present.num_rows == 0:
        return []
    multiples = pc.divide(present["value"], step)
    is_round = pc.less(pc.abs(pc.subtract(multiples, pc.round(multiples))), 1e-9)
    # The start of the UTC hour each sample falls in. Arrow's integer division rounds
    # towards zero, so for timestamps before 1970 the quotient is taken one down unless the
    # sample is exactly on the hour.
    ts = present["ts"]
    quotient = pc.divide(ts, HOUR_NS)
    below = pc.less(pc.subtract(ts, pc.multiply(quotient, HOUR_NS)), 0)
    hours = pc.multiply(pc.if_else(below, pc.subtract(quotient, 1), quotient), HOUR_NS)
    per_hour = (
        pa.table({"hour": hours, "round": pc.cast(is_round, pa.int64())})
        .group_by("hour")
        .aggregate([("round", "sum"), ("round", "count")])
        .sort_by("hour")
        .to_pylist()
    )

    window = context["window"]
    findings: list[dict] = []
    for row in per_hour:
        n_round, n_values = row["round_sum"], row["round_count"]
        if n_values < MIN_VALUES or n_round / n_values <= max_share:
            continue
        last = findings[-1] if findings else None
        if last is not None and last["window"]["end"] == row["hour"]:
            last["window"]["end"] = row["hour"] + HOUR_NS
            last["evidence"]["n_round"] += n_round
            last["evidence"]["n_values"] += n_values
        else:
            findings.append(
                {
                    "window": {"start": row["hour"], "end": row["hour"] + HOUR_NS},
                    "evidence": {"step": step, "max_share": max_share, "n_round": n_round, "n_values": n_values},
                }
            )
    for finding in findings:
        evidence = finding["evidence"]
        share = evidence["n_round"] / evidence["n_values"]
        evidence["share"] = round(share, 4)
        span = finding["window"]["end"] - finding["window"]["start"]
        # The part of the run's window this finding covers; the score weighs it by severity.
        # Only what lies inside the window counts: the host clips the finding to it, and the
        # first and last hour of a run are rarely whole.
        inside = min(finding["window"]["end"], window["end"]) - max(finding["window"]["start"], window["start"])
        finding["affected_fraction"] = max(0.0, min(1.0, inside / (window["end"] - window["start"])))
        finding["summary"] = (
            f"{share:.0%} of {evidence['n_values']} values are whole multiples of {step:g} "
            f"over {span // HOUR_NS} h"
        )
        # No `severity`: the host then takes the `severity` parameter (default: medium).
    return findings
