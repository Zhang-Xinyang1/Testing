import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from changeovers import machine_changeovers, transition
from exact_changeover_bound import full_delivery_changeover_bound
from scheduler import MIN, parse_date


START = "2026-09-01T00:00:00+08:00"
BEFORE = "2026-08-31T23:55:00+08:00"
AFTER = "2026-09-01T00:05:00+08:00"
CUT = "2026-09-02T00:00:00+08:00"


def data_for(jobs, *, machine_types=("CP-A",), fixed=()):
    machines = [
        {"id": f"M{i}", "type": group, "status": "RUN", "recipe": "initial", "card": "initial-card"}
        for i, group in enumerate(machine_types)
    ]
    data = {"meta": {"start": START, "days": 1}, "eqp": machines, "lots": [],
            "flows": {}, "recipes": [], "wip": []}
    for name, recipe, platform, minutes in jobs:
        data["lots"].append([name, name, platform, 1, START])
        data["flows"][name] = [["CP1", recipe, minutes]]
        if not any(row["recipe"] == recipe for row in data["recipes"]):
            data["recipes"].append({"recipe": recipe, "cards": [recipe + "-card"]})
    for i, (machine, recipe, begin, end, inferred) in enumerate(fixed):
        name = f"WIP{i}"
        data["lots"].append([name, name, machine_types[machine], 1, START])
        event = {"lotId": name, "eqp": f"M{machine}", "start": begin, "end": end}
        if recipe:
            event.update(recipe=recipe, card=recipe + "-card", cardInferred=inferred)
        data["wip"].append(event)
    return data


class ExactChangeoverBoundTests(unittest.TestCase):
    def test_pre_month_qtime_can_finish_before_first_resource_opens(self):
        data = data_for([('new', 'R1', 'CP-A', 23 * 60 + 45)])
        data['lots'][0][4] = '2026-08-31T22:30:00+08:00'
        data['flows']['new'].insert(0, ['QTIME1', '28', 28])
        result = full_delivery_changeover_bound(data)
        self.assertEqual(result['requiredMonthlyWafers'], 1)
        self.assertEqual(result['monthlyChangeoversLowerBound'], 0)

    def test_initial_first_event_is_not_a_counted_setup(self):
        result = full_delivery_changeover_bound(data_for([("new", "R1", "CP-A", 60)]))
        self.assertEqual(result["distinctMachineRecipesLowerBound"], 1)
        self.assertEqual(result["firstCountedEventFreeAllowance"], 1)
        self.assertEqual(result["monthlyChangeoversLowerBound"], 0)

    def test_confirmed_pre_month_recipe_counts_even_if_card_was_inferred(self):
        data = data_for([("new", "R1", "CP-A", 60)], fixed=[(0, "R0", BEFORE, AFTER, True)])
        result = full_delivery_changeover_bound(data)
        self.assertEqual(result["firstCountedEventFreeAllowance"], 0)
        self.assertEqual(result["knownMachineRecipesBeforeMonth"], 1)
        category, recipe_minutes, card_minutes = transition("R0", None, "R1", "R1-card", {})
        self.assertEqual(category, "unclassified")
        begin = parse_date(AFTER) + (recipe_minutes + card_minutes) * MIN
        machine = {"initialRecipe": "initial", "initialCard": "initial-card", "wip": data["wip"],
                   "tasks": [{"start": begin, "recipe": "R1", "card": "R1-card", "setupCategory": category,
                              "setup": (recipe_minutes + card_minutes) * MIN}]}
        machine_changeovers(machine, parse_date(START), parse_date(CUT), parse_date, False)
        self.assertEqual(result["monthlyChangeoversLowerBound"], machine["changeoverCount"])
        self.assertEqual(machine["changeoverCount"], 1)

    def test_unknown_recipe_fixed_event_can_absorb_a_first_recipe(self):
        data = data_for([("new", "R1", "CP-A", 60)], fixed=[(0, None, BEFORE, AFTER, False)])
        result = full_delivery_changeover_bound(data)
        self.assertEqual(result["knownMachineRecipesBeforeMonth"], 0)
        self.assertEqual(result["unknownFixedRecipeEventAllowance"], 1)
        self.assertEqual(result["monthlyChangeoversLowerBound"], 0)

    def test_recipe_work_can_require_two_new_machine_touches(self):
        data = data_for(
            [("first", "R1", "CP-A", 18 * 60), ("second", "R1", "CP-A", 18 * 60)],
            machine_types=("CP-A", "CP-A"),
            fixed=[(0, "R0", BEFORE, AFTER, False), (1, "R0", BEFORE, AFTER, False)],
        )
        result = full_delivery_changeover_bound(data)
        witness = result["recipeWitnesses"]["R1"]
        self.assertEqual(witness["additionalMachinesLowerBound"], 2)
        self.assertEqual(result["monthlyChangeoversLowerBound"], 2)

    def test_machine_compatibility_forces_a_change_despite_recipe_already_on_other_group(self):
        data = data_for(
            [("first", "R1", "CP-A", 60), ("second", "R1", "CP-B", 60)],
            machine_types=("CP-A", "CP-B"),
            fixed=[(0, "R1", BEFORE, AFTER, False), (1, "R0", BEFORE, AFTER, False)],
        )
        self.assertEqual(full_delivery_changeover_bound(data)["monthlyChangeoversLowerBound"], 1)

    def test_only_executed_borrow_contracts_available_windows(self):
        data = data_for(
            [("first", "R1", "CP-A", 18 * 60)],
            machine_types=("CP-A", "CP-A"),
            fixed=[(0, "R1", BEFORE, AFTER, False), (1, "R0", BEFORE, AFTER, False)],
        )
        data["borrow"] = [{"eqp": "M0", "start": "2026-09-01T08:00:00+08:00", "hours": 8}]
        self.assertEqual(full_delivery_changeover_bound(data)["monthlyChangeoversLowerBound"], 0)
        data["borrow"][0]["executed"] = True
        self.assertEqual(full_delivery_changeover_bound(data)["monthlyChangeoversLowerBound"], 1)

    def test_wip_at_month_boundary_does_not_join_monthly_cover(self):
        data = data_for(
            [("new", "R1", "CP-A", 60)],
            fixed=[(0, "R0", CUT, "2026-09-02T01:00:00+08:00", False)],
        )
        result = full_delivery_changeover_bound(data)
        self.assertFalse(result["wholeEqualsMonthlyAtFullDelivery"])
        self.assertEqual(result["fixedCpWipStartsAtOrAfterMonthEnd"], 1)
        self.assertEqual(result["monthlyChangeoversLowerBound"], 0)


if __name__ == "__main__":
    unittest.main()
