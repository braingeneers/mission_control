import csv
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

import source_inventory_snapshot as snapshot


class SnapshotTest(unittest.TestCase):
    def test_roots_fold_overlaps_and_preserve_disjoint_literal_prefixes(self):
        config = {'backup': {'include_paths': [
            's3://production/ephys/study', 's3://production/ephys/',
            's3://production/imaging//', 's3://production-dev',
        ]}}
        self.assertEqual(snapshot.source_roots(config), [
            ('production-dev', ''), ('production', 'ephys/'), ('production', 'imaging//'),
        ])

    def test_missing_and_invalid_roots_fail(self):
        for config in (None, {}, {'backup': None}, {'backup': {'include_paths': ['file:///']}}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                snapshot.source_roots(config)

    def test_one_listing_writes_exactly_equivalent_projections(self):
        sample = [
            {'ModTime': '2026-12-15T15:21:14.012345+00:00', 'Key': 'ephys/study/', 'Size': 5, 'ETag': '"first"'},
            {'ModTime': '2026-12-15T15:21:15+00:00', 'Key': 'ephys/study/a, b', 'Size': 9, 'ETag': '"second-2"'},
        ]
        inventory = io.StringIO()
        identities = io.StringIO()
        client = object()
        with patch.object(snapshot, 'list_inventory', return_value=iter(sample)) as listing:
            total = snapshot.write_snapshot(client, [('production', 'ephys/')], inventory, identities)
        listing.assert_called_once_with(client, bucket='production', prefix='ephys/')
        self.assertEqual(total, 2)
        legacy_rows = list(csv.reader(io.StringIO(inventory.getvalue())))
        identity_rows = list(csv.reader(io.StringIO(identities.getvalue())))
        self.assertEqual(identity_rows[0], ['LastModified', 'BucketKey', 'Size', 'ETag'])
        self.assertEqual([row[:3] for row in identity_rows[1:]], legacy_rows)
        self.assertEqual(legacy_rows[0][1], 'production/ephys/study/')
        self.assertEqual(legacy_rows[1][1], 'production/ephys/study/a, b')
        self.assertEqual(identity_rows[2][-1], '"second-2"')


if __name__ == '__main__':
    unittest.main()
