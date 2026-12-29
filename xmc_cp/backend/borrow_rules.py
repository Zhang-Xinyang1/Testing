"""Evidence and original window for the two-wafer borrow exception."""

from math import isclose, isfinite

from input_rules import flow_product, parse_datetime, row_key

MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
RULE = "finish-at-most-two-unfinished-wafers"


def nominal_window(request):
    if request.get("start"):
        expected = parse_datetime(request["start"]).timestamp() * 1000
        return expected, expected
    day = parse_datetime(request["date"]).timestamp() * 1000
    day -= (day + 8 * HOUR) % DAY
    return day + 8 * HOUR, day + 15 * HOUR


def two_wafer_balance(task, nominal, start, finish):
    """Return remaining count and minutes from a verified pure-CP interval."""
    rate, quantity, duration = (
        task.get(key) for key in ("timePerWafer", "wafer", "duration")
    )
    if not all(
        type(value) in (int, float) and isfinite(value) and value > 0
        for value in (rate, quantity, duration)
    ):
        return None
    if (
        task.get("kind") != "cp"
        or quantity != int(quantity)
        or not start < nominal < finish
    ):
        return None
    per = rate * MINUTE
    if not isclose(duration, quantity * per, rel_tol=0, abs_tol=0.01) or not isclose(
        finish - start, duration, rel_tol=0, abs_tol=0.01
    ):
        return None
    # Compare absolute clocks so subtracting two epoch timestamps cannot round a boundary upward.
    if finish > nominal + 2 * per:
        return None
    count = 1 if finish <= nominal + per else 2
    return count, (finish - nominal) / MINUTE


def observed_cp_task(wip, source_lot, flows):
    """Verify a fixed CP WIP snapshot with explicit pure-process evidence."""
    if not source_lot or wip.get("chamber") or not wip.get("eqp"):
        return None
    step = wip.get("step")
    route = flows.get(flow_product(source_lot[0], source_lot[1], flows), ())
    steps = [
        i
        for i, op in enumerate(route)
        if op[0] == step and step in ("CP1", "CP2", "CP3", "CP4")
    ]
    if len(steps) != 1 or not wip.get("pureStart") or not wip.get("pureEnd"):
        return None
    try:
        begin, end, pure, finish = (
            parse_datetime(wip[k]).timestamp() * 1000
            for k in ("start", "end", "pureStart", "pureEnd")
        )
    except (TypeError, ValueError, OverflowError):
        return None
    if not begin <= pure < finish == end:
        return None
    return {
        "kind": "cp",
        "evidenceSource": "fixed-wip",
        "machine": wip["eqp"],
        "lotKey": wip["lotKey"],
        "lotId": wip["lotId"],
        "step": step,
        "opIndex": steps[0],
        "start": pure,
        "end": finish,
        "timePerWafer": wip.get("timePerWafer"),
        "wafer": source_lot[3],
        "duration": finish - pure,
    }


def observed_lots(data):
    return {row_key(i): lot for i, lot in enumerate(data.get("lots", ()))}


def scheduled_cp_matches_source(task, source, flows):
    if not source or task.get("lotId") != source[0] or task.get("wafer") != source[3]:
        return False
    route = flows.get(flow_product(source[0], source[1], flows), ())
    index = task.get("opIndex")
    return (
        type(index) is int
        and 0 <= index < len(route)
        and list(route[index])
        == [task.get("step"), task.get("recipe"), task.get("timePerWafer")]
    )


def grace_evidence(record, task, nominal, nominal_end, start, finish):
    request = record["req"]
    if request.get("executed") or task.get("machine") != record["eqp"]:
        return None
    low, high = nominal_window(request)
    balance = two_wafer_balance(task, nominal, start, finish)
    duration = request["hours"] * HOUR
    if (
        balance is None
        or not low <= nominal <= high
        or nominal_end != nominal + duration
    ):
        return None
    count, minutes = balance
    return {
        "rule": RULE,
        "borrowId": record["id"],
        "machine": record["eqp"],
        "lotId": task["lotId"],
        "lotKey": task["lotKey"],
        "step": task["step"],
        "opIndex": task["opIndex"],
        "evidenceSource": task.get("evidenceSource", "scheduled-cp"),
        "timePerWafer": task["timePerWafer"],
        "remainingWafers": count,
        "remainingMinutes": minutes,
        "processingStart": start,
        "processingEnd": finish,
        "nominalStart": nominal,
        "nominalEnd": nominal_end,
        "actualStart": finish,
        "actualEnd": finish + duration,
        "nominalWindowStart": low,
        "nominalWindowEnd": high,
        "outsideNominalWindow": not low <= finish <= high,
    }
