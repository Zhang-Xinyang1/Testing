import copy
from itertools import product
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from borrow_rules import grace_evidence
from changeovers import CHANGE_TYPES, transition
from exact_card_dominance import build_card_dominance
from scheduler import MIN, parse_date


def reduction(data, **scope):
    return build_card_dominance(data, **({"mode": "full", "objective": "completedWafers"} | scope))


class ExactCardDominanceTests(unittest.TestCase):
    def test_equivalence_uses_recipe_membership_type_eligibility_and_incoming_setup(self):
        data = {
            "eqp": [{"id": "M1", "type": "CP-A"}, {"id": "M2", "type": "cp-b", "status": "DOWN"}],
            "recipes": [{"recipe": "R1", "cards": ["A", "B", "C", "D", "S"]},
                        {"recipe": "R2", "cards": ["A", "B", "C", "D"]}],
            "explicitCardTypes": {"A": "共享类型", "B": "CP-A, CP-B", "C": "CP-A"},
            "cardSetupMinutes": {"B": 120, "D": 90},
        }
        before = copy.deepcopy(data)
        result = reduction(data)
        self.assertEqual(result.cards_by_recipe["R1"], ("A", "C", "D", "S"))
        self.assertEqual(result.cards_by_recipe["R2"], ("A", "C", "D"))
        self.assertEqual(result.removed_cards, frozenset({"B"}))
        self.assertEqual(data, before)

    def test_initial_pin_and_known_wip_remain_identity_anchors(self):
        data = {
            "eqp": [{"id": "M1", "type": "CP-A", "card": "PIN"},
                    {"id": "M2", "type": "CP-A", "card": None, "cardEmpty": True},
                    {"id": "M3", "type": "CP-A", "card": "OUTSIDE"}],
            "recipes": [{"recipe": "R", "cards": ["C", "DISPLAY", "PIN", "WIP"]}],
            "wip": [{"lotId": "1", "card": "WIP"}, {"lotId": "2", "card": "DISPLAY", "cardInferred": True}],
        }
        result = reduction(data)
        self.assertEqual(result.anchors, frozenset({"PIN", "WIP", "OUTSIDE"}))
        self.assertEqual(result.cards_by_recipe["R"], ("PIN", "WIP"))
        self.assertEqual(result.map_card("C"), "PIN")
        self.assertEqual(result.map_card("DISPLAY"), "PIN")
        self.assertEqual(result.map_card("PIN"), "PIN")
        self.assertEqual(result.map_card("WIP"), "WIP")
        self.assertEqual(result.map_card("OUTSIDE"), "OUTSIDE")
        self.assertIsNone(result.map_card(None))

    def test_one_representative_without_anchors(self):
        result = reduction({"recipes": [{"recipe": "R", "cards": ["Z", "C", "A"]}]})
        self.assertEqual(result.cards_by_recipe["R"], ("A",))
        self.assertEqual(result.classes, (("A", "C", "Z"),))

    def test_only_supported_lexicographic_scope_and_card_independent_branches(self):
        data = {"recipes": [{"recipe": "R", "cards": ["C", "D"]}]}
        decisions = (
            {"kind": "cp-machine", "lotKey": "L1", "opIndex": 1, "machine": "CP1"},
            {"kind": "cp-start-before", "lotKey": "L1", "opIndex": 1, "timestampMs": 10},
            {"kind": "lot-in-month", "lotKey": "L1"},
        )
        for decision, polarity in product(decisions, (True, False)):
            result = reduction(data, objective="monthlyChangeovers", strict_improve="monthlyChangeovers",
                               fixed_wafers=101, partition=[{"decision": decision, "positive": polarity}])
            self.assertEqual(result.removed_cards, frozenset({"D"}))

        unsupported = (
            {"mode": "fixed-order"},
            {"objective": "wholeChangeovers"},
            {"objective": "lastLot"},
            {"objective": "occupiedThrough"},
            {"objective": "monthlyChangeovers", "fixed_wafers": 101},
            {"objective": "monthlyChangeovers", "strict_improve": "monthlyChangeovers", "fixed_wafers": True},
            {"pin_hint": True},
            {"pinned_cards": {"L1": "D"}},
            {"partition": [{"decision": {"kind": "cp-card", "lotKey": "L1", "opIndex": 1, "card": "D"},
                            "positive": True}]},
        )
        for scope in unsupported:
            with self.subTest(scope=scope), self.assertRaises(ValueError):
                reduction(data, **scope)

    def test_projection_never_adds_counted_change_or_extends_preparation(self):
        data = {
            "eqp": [{"id": "M", "type": "CP-A", "card": "PIN"}],
            "recipes": [{"recipe": name, "cards": ["PIN", "C", "D", "S"]} for name in ("R1", "R2")],
            "wip": [{"lotId": "W", "card": "D"}],
            "cardSetupMinutes": {"PIN": 90, "C": 90, "D": 90, "S": 100},
        }
        result = reduction(data)
        recipes = (None, "R1", "R2")
        cards = (None, "", "PIN", "C", "D", "S", "unknown-installed-identifier")
        for prior_recipe, recipe, prior, card, empty in product(recipes, recipes, cards, cards, (False, True)):
            old_kind, old_recipe, old_card = transition(
                prior_recipe, prior, recipe, card, data["cardSetupMinutes"], empty
            )
            new_kind, new_recipe, new_card = transition(
                prior_recipe, result.map_card(prior), recipe, result.map_card(card), data["cardSetupMinutes"], empty
            )
            self.assertLessEqual(int(new_kind in CHANGE_TYPES), int(old_kind in CHANGE_TYPES))
            self.assertEqual(new_recipe, old_recipe)
            self.assertLessEqual(new_card, old_card)
            pure_start = 1000 * MIN
            self.assertGreaterEqual(pure_start - (new_recipe + new_card) * MIN,
                                    pure_start - (old_recipe + old_card) * MIN)

    def test_borrow_grace_evidence_is_invariant_at_same_pure_times(self):
        data = {"recipes": [{"recipe": "R", "cards": ["A", "Z"]}]}
        result = reduction(data)
        request = {"eqp": "M", "start": "2026-09-01T09:00:00+08:00", "hours": 1}
        nominal = parse_date(request["start"])
        record = {"id": "B1", "eqp": "M", "req": request}
        task = {
            "kind": "cp", "machine": "M", "lotId": "L1", "lotKey": "L1", "step": "CP1", "opIndex": 0,
            "timePerWafer": 1, "wafer": 5, "duration": 5 * MIN, "card": "Z",
        }
        begin, end = nominal - 3 * MIN, nominal + 2 * MIN
        original = grace_evidence(record, task, nominal, nominal + 60 * MIN, begin, end)
        projected = dict(task, card=result.map_card(task["card"]))
        self.assertIsNotNone(original)
        self.assertEqual(grace_evidence(record, projected, nominal, nominal + 60 * MIN, begin, end), original)


if __name__ == "__main__":
    unittest.main()
