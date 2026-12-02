import copy
import sys
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from borrow_joint_tail import handoff_targets
from borrow_rules import grace_evidence, two_wafer_balance
from cp_reassignment import Operation
from diagnostics import inspect_run
from scheduler import HOUR, MIN, parse_date, run


def fixture():
    return {
        "meta": {"month": "2026-09", "start": "2026-09-01", "days": 30},
        "mps": [
            {"ppn": "P1", "platform": "CP-A", "mps": 4},
            {"ppn": "P2", "platform": "CP-A", "mps": 18},
        ],
        "eqp": [
            {"type": "CP-A", "id": "M", "card": "T", "recipe": "R", "status": "RUN"}
        ],
        "flows": {"P1": [["CP1", "R", 24]], "P2": [["CP1", "R", 24]]},
        "recipes": [{"recipe": "R", "cards": ["T"]}],
        "pm": [],
        "weekly": [],
        "constraints": [],
        "borrow": [
            {
                "date": "2026-09-30",
                "eqp": "M",
                "hours": 9,
                "start": "2026-09-30T15:00:00+08:00",
            }
        ],
        "lots": [
            [
                "P1-L",
                "P1",
                "CP-A",
                4,
                "2026-09-30T14:01:00+08:00",
                "W5",
                "2026-09-30",
                "2026-10-01",
                1,
            ],
            [
                "P2-L",
                "P2",
                "CP-A",
                18,
                "2026-09-28T00:00:00+08:00",
                "W5",
                "2026-09-30",
                "2026-10-01",
                1,
            ],
        ],
        "wip": [],
    }


def solve(data, enabled=True):
    return run(
        data,
        {"algorithm": "greedy", "bakeWindowHours": 0, "borrowTwoWaferGrace": enabled},
    )


def hard(data, result):
    return {
        issue["code"]
        for issue in inspect_run({"input": data, "result": result})[0]
        if issue["code"].startswith("R")
    }


class BorrowGraceTests(unittest.TestCase):
    def test_joint_final_audit_rejection_keeps_the_ordinary_borrow_winner(self):
        def invalid_joint(ctx, gap, search, nomination):
            _, _, plan, _, trial = nomination
            advertised = plan._replace(completed=Counter({"P1": 1000}))
            after = {**trial["after"], "completedWafers": 1000}
            return (
                copy.deepcopy(ctx),
                {"triggered": True, "applied": True, "after": after},
                advertised,
            )

        target = SimpleNamespace(wafer=4, old_ready=4, ready=3, latest=4)
        with patch("borrow_grace.handoff_targets", return_value=[target]), patch(
            "borrow_grace._joint_candidate", side_effect=invalid_joint
        ):
            result = solve(fixture())
        report = result["optimization"]["borrowTwoWaferGrace"]
        self.assertEqual(result["metrics"]["completedWafers"], 22)
        self.assertEqual(
            result["optimization"]["selectedPlanStage"], "borrow-two-wafer-grace"
        )
        self.assertFalse(report["jointTail"]["applied"])
        self.assertEqual(report["jointTail"]["skipReason"], "joint-final-audit-failed")
        self.assertFalse(hard(fixture(), result))

    def test_joint_handoff_requires_the_borrow_to_move_the_final_cp_inside_the_bound(
        self,
    ):
        route = [0, 1, 2]
        graph = SimpleNamespace(
            lot_routes=[({"key": "lot", "wafer": 25}, route)],
            cutoff=1000,
            operations=[
                Operation({}, "cp", 100, 0),
                Operation({"opIndex": 3}, "cp", 200, 0),
                Operation({}, "qtime", 10, 0),
            ],
            assigned=[0, 0, None],
        )
        strict = SimpleNamespace(end=[790, 1050, 1060])
        grace = SimpleNamespace(end=[789, 1001, 1011])
        (target,) = handoff_targets(graph, strict, grace, 0)
        self.assertEqual(
            (target.op_index, target.old_ready, target.ready, target.latest),
            (3, 790, 789, 790),
        )
        self.assertEqual(handoff_targets(graph, strict, grace, 1), [])
        self.assertEqual(handoff_targets(graph, strict, strict, 0), [])
        grace.end[-1] = 999
        self.assertEqual(handoff_targets(graph, strict, grace, 0), [])

    def test_audit_reconstructs_flexible_nominal_appointment_and_keeps_actual_rows(
        self,
    ):
        data = fixture()
        result = solve(data)
        record = result["borrows"][0]
        task = next(
            t for t in result["cpTasks"] if t["lotKey"] == record["grace"]["lotKey"]
        )
        nominal = record["grace"]["nominalStart"]
        del data["borrow"][0][
            "start"
        ]  # The reconstructed flexible appointment starts at 08:00.
        record["req"] = data["borrow"][0]
        record["grace"] = grace_evidence(
            record, task, nominal, nominal + 9 * HOUR, task["start"], task["end"]
        )
        self.assertTrue(record["grace"])
        self.assertIn("R05", hard(data, result))

        data = fixture()
        data["borrow"][0]["executed"] = True
        result = solve(data)
        self.assertFalse(hard(data, result))
        result["borrows"] = []
        self.assertIn("R05", hard(data, result))

    def test_pure_processing_and_exact_ceil_without_rounding_up_the_limit(self):
        task = {"kind": "cp", "timePerWafer": 24, "wafer": 4, "duration": 96 * MIN}
        nominal = parse_date("2026-09-30T15:00:00+08:00")
        for remaining, expected in (
            (1, 1),
            (24, 1),
            (24.5, 2),
            (48, 2),
            (48 + 1 / MIN, None),
            (96, None),
            (0, None),
        ):
            with self.subTest(remaining=remaining):
                finish = nominal + remaining * MIN
                result = two_wafer_balance(task, nominal, finish - 96 * MIN, finish)
                self.assertEqual(None if result is None else result[0], expected)
        self.assertIsNone(
            two_wafer_balance(
                dict(task, timePerWafer=None),
                nominal,
                nominal - 60 * MIN,
                nominal + 36 * MIN,
            )
        )

    def test_pending_designated_borrow_rescues_a_whole_lot_and_audit_rechecks_witness(
        self,
    ):
        data = fixture()
        off, on = solve(data, False), solve(data)
        self.assertEqual(
            (off["metrics"]["completedWafers"], on["metrics"]["completedWafers"]),
            (18, 22),
        )
        self.assertEqual(
            off["optimization"]["totalDecodes"], on["optimization"]["totalDecodes"]
        )
        borrow = on["borrows"][0]
        evidence = borrow["grace"]
        self.assertEqual(
            (evidence["remainingWafers"], evidence["remainingMinutes"]), (2, 37)
        )
        self.assertEqual(borrow["end"] - borrow["start"], 9 * HOUR)
        self.assertEqual(borrow["delay"], 37 * MIN)
        self.assertTrue(evidence["outsideNominalWindow"])
        self.assertFalse(hard(data, on))
        evidence["remainingWafers"] = 1
        self.assertIn("R05", hard(data, on))

    def test_two_plus_setup_at_start_executed_and_later_reservations_hold_the_strict_plan(
        self,
    ):
        for reason in (
            "above-two",
            "exact-start",
            "preparation",
            "executed",
            "next-borrow",
            "next-pm",
            "downtime",
        ):
            with self.subTest(reason=reason):
                data = fixture()
                if reason == "above-two":
                    data["lots"][0][4] = "2026-09-30T14:12:01+08:00"
                elif reason == "exact-start":
                    data["lots"][0][4] = "2026-09-30T15:00:00+08:00"
                elif reason == "preparation":
                    data["recipes"].append({"recipe": "other", "cards": ["other-card"]})
                    data["flows"]["P1"][0][1] = "other"
                elif reason == "executed":
                    data["borrow"][0]["executed"] = True
                elif reason == "next-borrow":
                    data["borrow"].append(
                        {
                            "date": "2026-10-01",
                            "eqp": "M",
                            "hours": 1,
                            "start": "2026-10-01T00:00:00+08:00",
                        }
                    )
                elif reason == "next-pm":
                    data["pm"].append(
                        {
                            "eqp": "M",
                            "early": "2026-10-01",
                            "due": "2026-10-01",
                            "over": "2026-10-01",
                            "hours": 1,
                            "start": "2026-10-01T00:00:00+08:00",
                        }
                    )
                elif reason == "downtime":
                    data["downtime"] = [
                        {
                            "eqp": "M",
                            "start": "2026-10-01T00:00:00+08:00",
                            "end": "2026-10-01T01:00:00+08:00",
                        }
                    ]
                off, on = solve(data, False), solve(data)
                self.assertEqual(on["borrows"], off["borrows"])
                self.assertEqual(on["pmRecords"], off["pmRecords"])
                self.assertEqual(on["cpTasks"], off["cpTasks"])
                self.assertFalse(hard(data, on))
        data = fixture()
        data["lots"][0][4] = "2026-09-30T14:12:00+08:00"
        self.assertEqual(solve(data)["borrows"][0]["grace"]["remainingMinutes"], 48)

    def test_fixed_wip_keeps_its_clocks_and_needs_explicit_pure_processing_evidence(
        self,
    ):
        data = fixture()
        begin, end = "2026-09-30T14:01:00+08:00", "2026-09-30T15:37:00+08:00"
        data["wip"] = [
            {
                "lotId": "P1-L",
                "eqp": "M",
                "step": "CP1",
                "recipe": "R",
                "card": "T",
                "start": begin,
                "end": end,
            }
        ]
        unknown = solve(data)
        self.assertEqual(unknown["borrows"][0]["status"], "cancel")
        self.assertEqual(
            unknown["optimization"]["borrowTwoWaferGrace"]["unverifiedFixedWip"][0][
                "reason"
            ],
            "pure-evidence-missing",
        )
        data["wip"][0].update(pureStart=begin, pureEnd=end, timePerWafer=24)
        off, on = solve(data, False), solve(data)
        self.assertEqual(off["wip"], on["wip"])
        self.assertEqual(off["cpTasks"], on["cpTasks"])
        self.assertEqual(on["borrows"][0]["grace"]["evidenceSource"], "fixed-wip")
        self.assertEqual(on["borrows"][0]["start"], parse_date(end))
        self.assertFalse(hard(data, on))
        bad = copy.deepcopy(data)
        bad["borrow"][0]["executed"] = True
        with self.assertRaisesRegex(ValueError, "已执行借机"):
            solve(bad)


if __name__ == "__main__":
    unittest.main()
