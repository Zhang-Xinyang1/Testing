"""Lower bound card mounting by each machine type's actual recipe card choices."""

from fractions import Fraction
from functools import lru_cache
from math import floor, isfinite

from changeovers import REFERENCE_MINUTES
from exact_weighted_changeover_bound import _components
from platforms import card_type_allows, dedicated_card_types
from scheduler import MIN


def type_card_requirements(data, types, initial, unknown_mask):
    """Prepare relaxed sets of novel usable cards, with any known carry-in free."""
    allowed_types = dedicated_card_types(data)
    durations = data.get('cardSetupMinutes') or {}
    if any(not isfinite(duration) or duration < 0 for duration in durations.values()):
        raise ValueError('Card mounting duration must be finite and nonnegative')
    costs = {}
    for card in {card for row in data.get('recipes', ()) for card in row['cards']}:
        duration = durations.get(card, REFERENCE_MINUTES)
        costs[card] = min(floor(duration * MIN), floor(Fraction(str(duration)) * MIN))
    requirements = []
    for index, kind in enumerate(types):
        uncovered = {}
        if not unknown_mask & (1 << index):
            for row in data.get('recipes', ()):
                cards = {card for card in row['cards'] if card_type_allows(allowed_types, card, kind)}
                if cards and cards.isdisjoint(initial.get(index, ())):
                    uncovered[row['recipe']] = cards
        requirements.append(uncovered)
    return tuple(requirements), costs


def minimum_card_mount(requirements, costs, selected):
    """Find the minimum cost of covering selected recipes with novel cards.

    A card may cover several recipes and is charged only once on the whole
    type, even if real production must mount it on several devices.
    """
    needed = {recipe: requirements[recipe] for recipe in selected if recipe in requirements}
    total = 0
    for recipes, cards in _components(needed, needed.keys(), True):
        covered = {card: frozenset(recipe for recipe in recipes if card in needed[recipe]) for card in cards}

        @lru_cache(maxsize=None)
        def cost(uncovered):
            if not uncovered:
                return 0
            first = min(uncovered, key=lambda recipe: (len(needed[recipe]), recipe))
            return min(costs[card] + cost(uncovered - covered[card]) for card in needed[first])

        total += cost(frozenset(recipes))
    return total
