import unittest

from exact_profile_domain_capacity import RequiredCp
from exact_profile_late_wave import earliest_volume_finish, late_wave_anchor
from scheduler import HOUR


class LateWaveAnchorTests(unittest.TestCase):
    def test_certain_calendar_overlaps_are_unioned(self):
        self.assertEqual(earliest_volume_finish([(0, 2), (6, 8)], [(3, 4, 3)], 6), 12)

    def test_the_last_wave_job_holds_another_initial_owner(self):
        routes = [('x', 0, {'A'}, [('CP1','R1',3*HOUR),('CP2','R2',HOUR),('BAKE','T',2*HOUR),('CP3','R3',HOUR)]),
                  ('y', 0, {'A'}, [('CP1','R2',2*HOUR),('QTIME1','7',HOUR),('CP2','R3',HOUR)])]
        jobs = {('x',0):RequiredCp('R1',3*HOUR,1),('x',1):RequiredCp('R2',HOUR,1),
                ('x',3):RequiredCp('R3',HOUR,1),('y',0):RequiredCp('R2',2*HOUR,1),('y',2):RequiredCp('R3',HOUR,1)}
        domains = {key: {'old'} if job.recipe=='R3' else {'new'} for key, job in jobs.items()}
        ready = {key: {name: 0 for name in domain} for key, domain in domains.items()}
        parameters = dict(source_routes=routes,jobs=jobs,domains=domains,device_type={'new','old'},new_pair=('R1','R2'),
                          carried_recipe='R3',possible_carriers={'old'},earliest=ready,origin=0,
                          fixed={'new':[(0,HOUR)],'old':[(0,HOUR)]},movable={},quantum=HOUR)
        result = late_wave_anchor(regions=[({'new','old'},8*HOUR,0)], **parameters)
        self.assertTrue(result['excluded'])
        self.assertEqual(result['waveOperationCount'],2)
        self.assertEqual(result['minimumPrefixLossMs'],10*HOUR)
        self.assertEqual({row['carriedMachine'] for row in result['branches']},{'old'})
        weaker = late_wave_anchor(regions=[({'new','old'},10*HOUR,0)], **parameters)
        self.assertFalse(weaker['excluded'])


if __name__ == '__main__':
    unittest.main()
