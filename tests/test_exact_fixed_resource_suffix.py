"""Check suffix selection and frozen business details independently of the solver."""

import unittest
from copy import deepcopy

from exact_fixed_resource_suffix import check_fixed_resource_suffix, select_fixed_resource_suffix


def cp(begin, end):
    return dict(opIndex=0, step='CP1', recipe='R', machine='M', card='C', fromRecipe='P', fromCard='P-card',
                blockStart=begin, start=begin+2, end=end, recipePrepMs=2, cardPrepMs=0, setupCategory='recipe-only')


def bake():
    return dict(opIndex=0, step='BAKE', recipe='R', chamber='C1', batchId='batch', start=80,
                processStart=82, end=98, resourceEnd=103)


def source_schedule():
    routes = (('free', cp(30, 100)), ('cross', cp(95, 110)), ('grace', cp(35, 50)),
              ('bake1', bake()), ('bake2', bake()))
    return dict(lots=[dict(key=key, routeTasks=[work]) for key, work in routes],
                pmRecords=[dict(id='p1', eqp='M', start=65, end=79, resources=['M'], status='window')],
                borrows=[dict(id='b1', eqp='M', start=50, end=55, status='delayed',
                              grace=dict(evidenceSource='scheduled-cp', lotKey='grace', opIndex=0))])


class FixedResourceSuffixTests(unittest.TestCase):
    def test_crossings_include_oven_cooldown_and_grace_cp(self):
        source = source_schedule()
        scope = select_fixed_resource_suffix(source, 100)
        self.assertEqual(scope.fixed_operations, (('bake1', 0), ('bake2', 0), ('cross', 0), ('grace', 0)))
        self.assertEqual(scope.movable_cp, (('free', 0),))
        self.assertEqual(scope.first_fixed_preparation, ((('grace', 0), 'P', 'P-card'),))
        open_batch = select_fixed_resource_suffix(source, 100, unlock_bakes=['batch'])
        self.assertEqual(open_batch.movable_bake, (('bake1', 0), ('bake2', 0)))
        with self.assertRaisesRegex(ValueError, 'must exist'):
            select_fixed_resource_suffix(source, 100, unlock_bakes=['other'])

    def test_changed_first_preparation_furnace_members_and_booking_are_reported(self):
        source = source_schedule()
        scope = select_fixed_resource_suffix(source, 100)
        candidate = deepcopy(source)
        self.assertEqual(check_fixed_resource_suffix(source, candidate, scope), [])
        candidate['lots'][2]['routeTasks'][0]['fromCard'] = 'another'
        candidate['lots'][4]['routeTasks'][0]['batchId'] = 'other'
        candidate['borrows'][0]['start'] = 51
        problems = check_fixed_resource_suffix(source, candidate, scope)
        self.assertEqual({row['field'] for row in problems},
                         {'first-fixed-preparation', 'batch-membership', 'borrows'})


if __name__ == '__main__':
    unittest.main()
