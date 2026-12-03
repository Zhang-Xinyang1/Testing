import unittest

from exact_profile_device_groups import RecipeGroup, enumerate_device_groups, solve_device_cover_cuts, solve_exact_device_cover


class PhysicalGroupTests(unittest.TestCase):
    def test_card_cost_precedence_and_carried_time_reduce_candidate_groups(self):
        arguments = dict(recipes=('first', 'second'), work=(3, 4), requirements={'first': {'new'}, 'second': {'new'}},
                         card_costs={'new': 1}, predecessors=(0, 1), allowed_mask=3, capacity=13, recipe_setup=1,
                         initial_card='old', flexible_carry=True, month_end=14, earliest=(4, 0), latest=(8, 14))
        groups = {group.mask: group for group in enumerate_device_groups(**arguments)}
        self.assertEqual(groups[3], RecipeGroup(mask=3, productive=7, recipe_setup=2, card_setup=1,
                                                held_capacity=0, flexible_carry_capacity=3))
        self.assertNotIn(3, {group.mask for group in enumerate_device_groups(**(arguments | {'predecessors': (2, 1)}))})
        self.assertNotIn(3, {group.mask for group in enumerate_device_groups(**(arguments | {'latest': (6, 14)}))})

    def test_every_recipe_appears_on_one_physical_device(self):
        available = {
            'M1': (RecipeGroup(1, 4, 1, 1, 0, 3), RecipeGroup(3, 7, 2, 1, 0, 0)),
            'M2': (RecipeGroup(0, 0, 0, 0, 0, 3), RecipeGroup(2, 3, 1, 1, 0, 1)),
        }
        solved = solve_exact_device_cover(available, 2, 4, wall_seconds=2, colocated_caps=(((3,), 0),))
        self.assertEqual(solved['status'], 'OPTIMAL')
        self.assertEqual(solved['groupChoices'], {'M1': 0, 'M2': 1})
        rejected = solve_exact_device_cover(available, 2, 5, wall_seconds=2)
        self.assertEqual(rejected['status'], 'INFEASIBLE')

    def test_ordered_card_relaxation_pays_for_return_to_an_earlier_card(self):
        arguments = dict(recipes=('first','second','third'), work=(1,1,1),
                         requirements={'first':{'X'}, 'second':{'Y'}, 'third':{'X'}},
                         card_costs={'X':2,'Y':3}, predecessors=(0,1,2), allowed_mask=7,
                         capacity=20, recipe_setup=1, initial_card='X')
        simple = {g.mask:g for g in enumerate_device_groups(**arguments)}
        ordered = {g.mask:g for g in enumerate_device_groups(**arguments, ordered_cards=True)}
        self.assertEqual(simple[7].card_setup, 3)
        self.assertEqual(ordered[7].card_setup, 5)

    def test_compact_groups_cut_infeasible_assignments_or_initial_work(self):
        empty = RecipeGroup(0,0,0,0,0,7)
        groups = {'M1': (empty,RecipeGroup(1,4,1,0,0,1),RecipeGroup(2,4,1,0,0,1)),
                  'M2': (empty,RecipeGroup(1,4,1,0,0,1),RecipeGroup(2,4,1,0,0,1))}
        record = dict(recipeOrder=['A','B'], compulsoryProcessingMs=[4,4], recipeSetupMs=1,
                      recipeCards={'A':['mounted'],'B':['mounted']}, initialCards={'M1':'mounted','M2':'mounted'},
                      cardSetupMs={'mounted':0}, deviceCapacityMs={'M1':12,'M2':12}, flexibleCarryMs=3, colocatedCaps=[])
        rejected = solve_device_cover_cuts(groups, record, wall_seconds=2)
        self.assertEqual(rejected['status'],'INFEASIBLE')
        self.assertGreater(rejected['carryCuts']+rejected['groupCuts'],0)
        accepted = solve_device_cover_cuts(groups, record|{'flexibleCarryMs':2}, wall_seconds=2)
        self.assertEqual(accepted['status'],'OPTIMAL')
        self.assertEqual(sorted(accepted['groupChoices'].values()),[1,2])


if __name__ == '__main__':
    unittest.main()
