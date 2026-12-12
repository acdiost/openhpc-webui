import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from openhpc_webui.services.partition_config import PartitionConfigManager


class PartitionConfigTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'partition.conf'
        self.manager = PartitionConfigManager(str(self.path))

    def test_update_and_delete_restore_exact_file_and_mode_on_reload_failure(self):
        original = b'# untouched\r\nPartitionName=compute Nodes=n1 Default=NO\r\n'
        for action in ('update', 'delete'):
            with self.subTest(action=action):
                self.path.write_bytes(original)
                self.path.chmod(0o640)
                attempted = []

                def reject_reload():
                    attempted.append(self.path.read_bytes())
                    return False

                self.manager._reconfigure_slurm = reject_reload
                if action == 'update':
                    result = self.manager.update_partition('compute', nodes='n2')
                else:
                    result = self.manager.delete_partition('compute')
                self.assertFalse(result)
                self.assertEqual(len(attempted), 1)
                self.assertNotEqual(attempted[0], original)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)

    def test_add_failure_restores_existing_file_or_removes_new_file(self):
        self.manager._reconfigure_slurm = Mock(return_value=False)
        self.path.write_bytes(b'# original\r\n')
        self.path.chmod(0o600)
        self.assertFalse(self.manager.add_partition('compute', 'n1'))
        self.assertEqual(self.path.read_bytes(), b'# original\r\n')
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

        self.path.unlink()
        self.assertFalse(self.manager.add_partition('compute', 'n1'))
        self.assertFalse(self.path.exists())

    def test_successful_update_and_delete(self):
        self.path.write_text('PartitionName=compute Nodes=n1 Default=NO\n')
        self.manager._reconfigure_slurm = Mock(return_value=True)
        self.assertTrue(self.manager.update_partition('compute', nodes='n2'))
        self.assertIn('Nodes=n2', self.path.read_text())
        self.assertTrue(self.manager.delete_partition('compute'))
        self.assertEqual(self.path.read_text(), '')

    def test_extra_params_parse_update_clear_and_preserve_comment(self):
        self.path.write_text(
            'PartitionName=gpu Nodes=g[1-4] Default=NO State=UP '
            'PriorityTier=100 OverSubscribe=NO # gpu pool\n',
            encoding='utf-8',
        )
        self.manager._reconfigure_slurm = Mock(return_value=True)

        parsed = self.manager.get_partition('gpu')
        self.assertEqual(parsed['extra_params'], 'PriorityTier=100 OverSubscribe=NO')

        # Updating without extra_params preserves existing extra tokens
        self.assertTrue(self.manager.update_partition('gpu', max_time='12:00:00'))
        self.assertEqual(
            self.manager.get_partition('gpu')['extra_params'],
            'PriorityTier=100 OverSubscribe=NO',
        )

        # Updating extra_params replaces old unparsed tokens while keeping inline comment
        self.assertTrue(
            self.manager.update_partition(
                'gpu', extra_params='PriorityTier=200 MaxNodes=2'
            )
        )
        raw = self.path.read_text(encoding='utf-8').strip()
        self.assertIn('PriorityTier=200 MaxNodes=2 # gpu pool', raw)
        self.assertNotIn('OverSubscribe=NO', raw)
        self.assertEqual(
            self.manager.get_partition('gpu')['extra_params'],
            'PriorityTier=200 MaxNodes=2',
        )

        # Empty string clears extra_params while retaining known fields and comment
        self.assertTrue(self.manager.update_partition('gpu', extra_params=''))
        self.assertEqual(self.manager.get_partition('gpu')['extra_params'], '')
        self.assertIn('# gpu pool', self.path.read_text(encoding='utf-8'))

    def test_extra_params_validation_and_add_partition(self):
        self.manager._reconfigure_slurm = Mock(return_value=True)
        self.assertTrue(
            self.manager.add_partition(
                'highmem',
                'm[1-2]',
                state='UP',
                extra_params='PriorityTier=50 PreemptMode=REQUEUE',
            )
        )
        parsed = self.manager.get_partition('highmem')
        self.assertEqual(parsed['extra_params'], 'PriorityTier=50 PreemptMode=REQUEUE')

        # Reject invalid token, managed key collision, duplicate key, or comment char
        for bad in (
            'NotAKeyValue',
            'MaxTime=01:00:00',
            'PriorityTier=1 PriorityTier=2',
            'PriorityTier=1 # comment',
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    PartitionConfigManager.normalize_extra_params(bad)


if __name__ == '__main__':
    unittest.main()
