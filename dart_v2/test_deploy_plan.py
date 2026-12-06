"""DART-011C deploy plan: layout A restarts no v1 service; layout B would need a deploy tool change."""
import unittest
from unittest.mock import patch

from . import deploy_plan as dp


class DeployPlanTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))

    def test_plan_lists_v2_files_and_no_v1_restart(self):
        out = dp.plan('HEAD', 'HEAD')
        self.assertIn('dart_v2/parallel.py', out['v2_files']['runtime'])
        self.assertEqual(out['v1_restarts_if_these_paths_reached_v1'], {'pipeline': [], 'legacy': []})
        self.assertGreater(out['v2_files']['bytes'], 0)

    def test_v1_rules_on_every_v2_path(self):
        import deploy_pi
        paths = [p for p, _ in dp.tree('HEAD') if p.startswith('dart_v2/')]
        self.assertEqual(deploy_pi.required_restarts(paths, pipeline=True), set())
        self.assertEqual(deploy_pi.required_restarts(paths, pipeline=False), set())
        # Layout B (v2 inside the v1 checkout) would be stopped by the current tool: that is why A is recommended.
        with self.assertRaises(deploy_pi.DeployError):
            deploy_pi.validate_service_scope(['dart_v2/parallel.py'])


if __name__ == '__main__':
    unittest.main()
