"""Campaign generation keeps the original production input and eligibility."""

from copy import deepcopy
from pathlib import Path
import sys
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_campaign_hint import generate_campaign_hint
from scheduler import input_fingerprint, simulate


def _campaign_input():
    products = [('EXCLUSIVE', 'A', 'SPECTRAL-BLUE'), ('TRANSFER', 'A;C', 'LAYER/EAST'),
                ('RELIEF', 'B;C', 'LAYER/EAST')]
    return dict(
        meta={'start': '2026-09-01', 'days': 3},
        eqp=[dict(id='M-' + group, type=group, status='RUN', recipe='LAYER/EAST', card='PROBE-RED')
             for group in 'ABC'],
        mps=[dict(ppn=product, platform=platform, mps=1) for product, platform, _ in products],
        lots=[[product, product, platform, 1, '2026-09-01', 'W1', '2026-09-03', '2026-09-03', 1]
              for product, platform, _ in products],
        flows={product: [['CP1', recipe, 15]] for product, _, recipe in products},
        recipes=[dict(recipe=recipe, cards=['PROBE-RED']) for recipe in ('SPECTRAL-BLUE', 'LAYER/EAST')],
        pm=[], borrow=[], wip=[], constraints=[],
        bakeResources=dict(ids=['OVEN'], machines=1, chambers=1),
    )


class ExactCampaignHintTest(unittest.TestCase):
    def test_directional_work_keeps_source_platform_and_fingerprint(self):
        data = _campaign_input()
        before = deepcopy(data)
        result = generate_campaign_hint(data, {'bakeWindowHours': 0}, profile='directional-campaign')
        self.assertEqual(data, before)
        self.assertEqual(result['changeovers']['inputSha256'], input_fingerprint(data))
        self.assertEqual(result['campaignHint']['direction'], ['A', 'C', 'B'])
        self.assertEqual(result['campaignHint']['candidateDecodes'], 1)
        self.assertEqual({task['prod']: (task['type'], task['platform']) for task in result['cpTasks']},
                         {'EXCLUSIVE': ('A', 'A'), 'TRANSFER': ('C', 'A;C'), 'RELIEF': ('B', 'B;C')})
        self.assertEqual(result['metrics']['completedWafers'], 3)

    def test_missing_direction_for_one_operation_uses_its_available_group(self):
        data = _campaign_input()
        data['flows']['TRANSFER'].append(['CP2', 'ONLY-ALPHA', 5])
        data['recipes'].append(dict(recipe='ONLY-ALPHA', cards=['ALPHA-CARD']))
        data['explicitCardTypes'] = {'ALPHA-CARD': 'A'}
        result = generate_campaign_hint(data, {'bakeWindowHours': 0}, profile='directional-campaign')
        self.assertEqual(result['metrics']['completedWafers'], 3)
        self.assertEqual({task['step']: task['type'] for task in result['cpTasks'] if task['prod'] == 'TRANSFER'},
                         {'CP1': 'C', 'CP2': 'A'})

    def test_unselected_production_policy_keeps_candidate_stream(self):
        data = _campaign_input()
        options = {'bakeWindowHours': 0, 'explainChanges': True}
        policy = dict(workWeight=.2, tailWeight=.5, recipeAffinity=2, matchTolerance=.1)
        self.assertEqual(simulate(data, options, policy),
                         simulate(data, options, dict(policy, _campaignCpTypes={})))

    def test_optional_operation_bias_changes_the_candidate_order(self):
        data = _campaign_input()
        first = data['lots'][0]
        second = list(first)
        second[0] = 'SECOND'
        data['lots'] = [first, second]
        data['mps'] = [dict(data['mps'][0], mps=2)]
        default = generate_campaign_hint(data, profile='directional-campaign')
        targeted = generate_campaign_hint(data, profile='directional-campaign',
                                          operation_bias={('LOT-000002', 0): -3})
        self.assertEqual(default['cpTasks'][0]['lotKey'], 'LOT-000001')
        self.assertEqual(targeted['cpTasks'][0]['lotKey'], 'LOT-000002')
        self.assertEqual(targeted['campaignHint']['targetedOperations'], 1)
        self.assertEqual(targeted['changeovers']['inputSha256'], input_fingerprint(data))

    def test_delayed_priority_leaves_the_earlier_candidates_unmodified(self):
        data = _campaign_input()
        default = generate_campaign_hint(data, max_decodes=2)
        targeted = generate_campaign_hint(data, max_decodes=4, priority_after_decodes=2,
                                          operation_bias={('LOT-000001', 0): -3})
        original = default['campaignHint']['trials']
        trials = targeted['campaignHint']['trials']
        self.assertEqual([row['score'] for row in original], [row['score'] for row in trials[:2]])
        self.assertEqual([row['priorityScale'] for row in trials], [None, None, .5, 1])


if __name__ == '__main__':
    unittest.main()
