import csv
from dataclasses import replace
import gzip
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from archive_generations import Generation
from lifecycle_constants import ARCHIVE_GENERATION_CATALOG_KEY_PREFIX
from source_generation_plan import (
    SourceIdentity, changed_source_identities, file_sha256, load_generation_plan, load_reviewed_repairs, open_source_identities,
    write_generation_plan,
)
from source_inventory_snapshot import IDENTITY_COLUMNS


OLD_TIME = '2026-12-15T10:30:15.001234+00:00'
HEAD_TIME = '2026-12-15T10:30:15+00:00'
LAST_TIME = '2026-12-15T10:30:15.002345+00:00'
SOURCE = SourceIdentity('braingeneers/ephys/study/data.nwb', OLD_TIME, 8000, '"aaa-2"')


class SourceGenerationPlanTest(unittest.TestCase):
    def write_identities(self, path, records):
        with gzip.open(path, 'wt', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(IDENTITY_COLUMNS)
            writer.writerows((item.last_modified, item.key, item.size, item.etag) for item in records)

    def test_equal_size_same_second_version_change_is_visible_and_persists(self):
        later = replace(SOURCE, etag='"bbb-2"', last_modified=LAST_TIME)
        for _ in range(2):
            result = list(changed_source_identities(iter([SOURCE]), iter([later])))
            self.assertEqual(result, [('changed', later)])

    def test_no_change_after_canonical_full_rfc3339_time_projection(self):
        item = replace(SOURCE, last_modified='2026-12-15T02:30:15.001234-08:00')
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'snap.csv.gz'
            self.write_identities(path, [item])
            self.assertEqual(len(file_sha256(path)), 64)
            with open_source_identities(path) as parsed:
                self.assertEqual(list(changed_source_identities(iter([SOURCE]), parsed)), [])

    def test_new_sources_remain_new_as_other_keys_disappear(self):
        earlier = replace(SOURCE, key='braingeneers/ephys/earlier.nwb')
        later = replace(SOURCE, key='braingeneers/ephys/zz-later.nwb')
        result = list(changed_source_identities(iter([SOURCE]), iter([earlier, later])))
        self.assertEqual(result, [('new', earlier), ('new', later)])

    def test_draining_baseline_detects_corruption_with_no_matching_current_rows(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'snap.csv.gz'
            self.write_identities(path, [SOURCE, SOURCE])
            with open_source_identities(path) as parsed, self.assertRaisesRegex(ValueError, 'duplicate'):
                list(changed_source_identities(parsed, iter([])))

    def test_excludes_the_reserved_catalog_path_but_preserves_lookalike(self):
        catalog = replace(SOURCE, key=ARCHIVE_GENERATION_CATALOG_KEY_PREFIX + 'v1/catalog/batch.json')
        lookalike = replace(SOURCE, key=ARCHIVE_GENERATION_CATALOG_KEY_PREFIX.rstrip('/') + 'x/file.json')
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'snap.csv.gz'
            self.write_identities(path, [SOURCE, catalog, lookalike])
            with open_source_identities(path) as parsed:
                self.assertEqual(list(parsed), [SOURCE, lookalike])

    def test_plan_binds_baseline_digest_and_exact_live_inventory_projection(self):
        newer = replace(SOURCE, etag='"bbb-2"')
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            baseline, identities = root / 'baseline.csv.gz', root / 'identities.csv.gz'
            inventory, plan = root / 'inventory.csv', root / 'plan.csv'
            self.write_identities(baseline, [SOURCE])
            self.write_identities(identities, [newer])
            inventory.write_text(f'{newer.last_modified},{newer.key},{newer.size}\n')
            with self.assertRaisesRegex(ValueError, 'pinned digest'):
                write_generation_plan(plan, baseline=baseline, baseline_sha256='0' * 64,
                                      current=identities, inventory=inventory, eligible=lambda _: True)
            self.assertFalse(plan.exists())
            digest = file_sha256(baseline)
            keys = write_generation_plan(plan, baseline=baseline, baseline_sha256=digest,
                                         current=identities, inventory=inventory, eligible=lambda _: True)
            self.assertEqual(keys, {newer.key: newer.size})
            self.assertEqual(load_generation_plan(plan), {newer.key: ('changed', newer)})
            inventory.write_text(inventory.read_text() + inventory.read_text())
            with self.assertRaisesRegex(ValueError, 'ended before'):
                write_generation_plan(plan, baseline=baseline, baseline_sha256=digest,
                                      current=identities, inventory=inventory, eligible=lambda _: True)

    def test_reviewed_repair_is_size_and_digest_bounded_and_keeps_the_frozen_identity(self):
        replacing = replace(SOURCE, etag='"new-current"')
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            baseline, identities = root / 'baseline.csv.gz', root / 'identities.csv.gz'
            inventory, plan, reviewed = root / 'inventory.csv', root / 'plan.csv', root / 'reviewed.csv'
            self.write_identities(baseline, [SOURCE])
            self.write_identities(identities, [replacing])
            with inventory.open('w', newline='') as output:
                csv.writer(output).writerow((replacing.last_modified, replacing.key, replacing.size))
            with reviewed.open('w', newline='') as output:
                writer = csv.writer(output)
                writer.writerow(('bucket_key', 'last_modified', 'size', 'etag', 'change'))
                writer.writerow((SOURCE.key, SOURCE.last_modified, SOURCE.size, SOURCE.etag, 'repair'))
            digest = file_sha256(reviewed)
            with self.assertRaisesRegex(ValueError, 'byte ceiling'):
                load_reviewed_repairs(reviewed, digest=digest, max_bytes=100)
            repairs = load_reviewed_repairs(reviewed, digest=digest, max_bytes=SOURCE.size)
            write_generation_plan(plan, baseline=baseline, baseline_sha256=file_sha256(baseline),
                                  current=identities, inventory=inventory, eligible=lambda _: True, repair=repairs)
            self.assertEqual(load_generation_plan(plan), {SOURCE.key: ('repair', SOURCE)})
            with self.assertRaisesRegex(ValueError, 'outside the current allowed backup scope'):
                write_generation_plan(plan, baseline=baseline, baseline_sha256=file_sha256(baseline),
                                      current=identities, inventory=inventory, eligible=lambda _: False,
                                      repair=repairs)

    def test_populated_enrolled_root_cannot_disappear_behind_unrelated_inventory_rows(self):
        unrelated = replace(SOURCE, key='other-bucket/data')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            baseline, identities = root / 'baseline.gz', root / 'current.gz'
            inventory, plan = root / 'inventory.csv', root / 'plan.csv'
            self.write_identities(baseline, [SOURCE, unrelated])
            self.write_identities(identities, [unrelated])
            inventory.write_text(f'{unrelated.last_modified},{unrelated.key},{unrelated.size}\n')
            common = dict(baseline=baseline, baseline_sha256=file_sha256(baseline), current=identities,
                          inventory=inventory, source_prefixes=('braingeneers/ephys/', 'other-bucket/', 'new-bucket/'))
            with self.assertRaisesRegex(ValueError, 'no objects.*braingeneers/ephys/'):
                write_generation_plan(plan, eligible=lambda _: True, **common)
            # A root that was empty at enrollment may stay empty.
            self.write_identities(baseline, [unrelated])
            common['baseline_sha256'] = file_sha256(baseline)
            self.assertEqual(write_generation_plan(plan, eligible=lambda _: True, **common), {})

    def test_catalog_generation_binds_exact_key_size_etag_and_head_second(self):
        generation = Generation(SOURCE.key, SOURCE.size, HEAD_TIME, SOURCE.etag, None)
        self.assertTrue(SOURCE.matches_generation(generation))
        self.assertFalse(replace(SOURCE, size=1).matches_generation(generation))
        self.assertFalse(replace(SOURCE, etag='"bbb-2"').matches_generation(generation))
        self.assertFalse(replace(SOURCE, key=SOURCE.key + '/').matches_generation(generation))
        self.assertFalse(replace(SOURCE, last_modified='2026-12-15T10:30:14.001234+00:00')
                         .matches_generation(generation))


if __name__ == '__main__':
    unittest.main()
