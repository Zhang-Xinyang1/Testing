"""CP card-domain dominance for full wafer and conditional monthly proofs.

Card IDs denote stocked types in this production model, so there is no
shared stock-capacity restriction to add when IDs are merged. The mapping
preserves card presence and every source state whose card is known.
"""
from collections import defaultdict
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from changeovers import REFERENCE_MINUTES
from exact_partition import IDENTITY_FREE_BRANCHES, parse_branch
from platforms import card_type_allows, dedicated_card_types, normalize_platforms


_WAFERS = 'completedWafers'
_MONTHLY = 'monthlyChangeovers'
_CARD_INDEPENDENT_BRANCHES = frozenset(('lot-in-month', 'cp-start-before', 'cp-machine', 'cp-machine-in')) | IDENTITY_FREE_BRANCHES


@dataclass(frozen=True)
class CardDominance:
    """An immutable projection over normalized card IDs, plus solver domains."""

    mapping: Mapping[str, str]
    cards_by_recipe: Mapping[str, tuple[str, ...]]
    anchors: frozenset[str]
    classes: tuple[tuple[str, ...], ...]

    def map_card(self, card):
        return self.mapping.get(card, card)

    @property
    def removed_cards(self):
        return frozenset(card for card, target in self.mapping.items() if card != target)


def _validate_scope(mode, objective, strict_improve, fixed_wafers, partition, pin_hint, pinned_cards):
    if mode != 'full':
        raise ValueError('CP card dominance requires the full scheduling domain')
    if pin_hint or pinned_cards:
        raise ValueError('CP card dominance requires unpinned card decisions')
    if objective == _WAFERS:
        if strict_improve not in (None, _WAFERS):
            raise ValueError('Strict improvement must target the same objective')
    elif objective == _MONTHLY:
        if strict_improve != _MONTHLY or type(fixed_wafers) is not int or fixed_wafers < 0:
            raise ValueError('Monthly changeover dominance requires a fixed wafer prefix and strict improvement')
    else:
        raise ValueError('CP card dominance is unavailable for this objective')
    for branch in partition:
        decision, _ = parse_branch(branch)
        if decision['kind'] not in _CARD_INDEPENDENT_BRANCHES:
            raise ValueError('CP card dominance requires card-independent partition predicates')


def _known_cards(data):
    anchors = {row['card'] for row in data.get('eqp', ()) if row.get('card')}
    anchors.update(row['card'] for row in data.get('wip', ())
                   if row.get('card') and not row.get('cardInferred'))
    return frozenset(anchors)


def build_card_dominance(data, *, mode, objective, strict_improve=None, fixed_wafers=None,
                         partition=(), pin_hint=False, pinned_cards=()):
    """Return reduced CP candidate domains without modifying the frozen input.

    Use the returned cards only for the authorized objective, not a subsequent
    lexicographic stage on the same solver model. A full wafer model may
    optimize or challenge wafers. A monthly model must challenge monthly
    changeovers under a fixed wafer prefix. Partitions may test the current
    machine, pure CP start or strict month membership.

    Each class has the same recipe membership, actual EQP.TYPE eligibility
    and incoming-card preparation minutes. A source initial or known WIP
    card is its own image. Unknown/inferred cards and empty setup state are
    unchanged. Equal known cards stay equal; unequal ones may become equal.
    This can only remove card preparation and counted changes. The clock,
    pure processing, route, calendars and chosen machine remain unchanged;
    any shortened preparation interval ends at the same pure CP start.
    """
    _validate_scope(mode, objective, strict_improve, fixed_wafers, partition, pin_hint, pinned_cards)
    data = normalize_platforms(data)
    recipe_cards = {row['recipe']: tuple(row['cards']) for row in data.get('recipes', ())}
    memberships = defaultdict(set)
    for recipe, cards in recipe_cards.items():
        for card in cards:
            memberships[card].add(recipe)
    all_types = sorted({machine['type'] for machine in data.get('eqp', ())})
    restriction = dedicated_card_types(data)
    minutes = data.get('cardSetupMinutes') or {}
    equivalences = defaultdict(list)
    for card, recipes in sorted(memberships.items()):
        types = tuple(kind for kind in all_types if card_type_allows(restriction, card, kind))
        signature = frozenset(recipes), types, minutes.get(card, REFERENCE_MINUTES)
        equivalences[signature].append(card)
    classes = tuple(tuple(cards) for cards in equivalences.values())
    anchors = _known_cards(data)
    mapping = {card: card for card in sorted(anchors)}
    for cards in classes:
        representative = next((card for card in cards if card in anchors), cards[0])
        for card in cards:
            mapping.setdefault(card, representative)
    reduced = {recipe: tuple(dict.fromkeys(mapping[card] for card in cards))
               for recipe, cards in recipe_cards.items()}
    return CardDominance(MappingProxyType(mapping), MappingProxyType(reduced), anchors, classes)
