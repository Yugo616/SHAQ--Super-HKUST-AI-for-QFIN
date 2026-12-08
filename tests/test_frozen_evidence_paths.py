import json
import tempfile
from pathlib import Path
import unittest

import test_research_batch as fixtures
from shaq_daily_oracle.research_batch import load_frozen_evidence, ResearchBatchError
from shaq_daily_oracle.hashing import sha256_payload


class FrozenEvidencePathsTests(unittest.TestCase):
    def test_manifest_rejects_windows_paths_on_every_platform(self):
        with tempfile.TemporaryDirectory() as name:
            frozen = fixtures.ResearchBatchTests().evidence(Path(name)/'evidence')
            manifest_path = frozen.root/'evidence_manifest.json'
            for unsafe in (r'..\outside.json', r'C:\outside.json', 'C:/outside.json',
                           'C:outside.json', r'raw\market.json', r'\\server\share\file.json'):
                with self.subTest(path=unsafe):
                    manifest = dict(frozen.manifest)
                    digest = next(iter(manifest['file_sha256'].values()))
                    manifest['file_sha256'] = {unsafe: digest}
                    unsigned = {k: v for k, v in manifest.items() if k != 'evidence_hash'}
                    manifest['evidence_hash'] = sha256_payload(unsigned)
                    manifest_path.write_text(json.dumps(manifest))
                    with self.assertRaisesRegex(ResearchBatchError, 'unsafe path'):
                        load_frozen_evidence(frozen.root)

    def symlink(self, source, target, *, directory=False):
        try:
            source.symlink_to(target, target_is_directory=directory)
        except OSError as error:
            if getattr(error, 'winerror', None) == 1314:
                self.skipTest('Windows runner does not permit symbolic links')
            raise

    def test_regular_and_in_root_alias_read_the_same_evidence(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name)/'evidence'
            expected=fixtures.ResearchBatchTests().evidence(root)
            root=expected.root
            source=root/'raw/market.json'
            target=root/'market-copy.json'
            source.replace(target)
            self.symlink(source, target)
            actual=load_frozen_evidence(root)
            self.assertEqual(actual.manifest,expected.manifest)
            self.assertEqual(actual.candidate_intake,expected.candidate_intake)

    def test_leaf_alias_cannot_read_outside_frozen_root(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name)/'evidence'
            root=fixtures.ResearchBatchTests().evidence(root).root
            source=root/'raw/market.json';target=Path(name)/'outside.json'
            source.replace(target);self.symlink(source, target)
            with self.assertRaises(ResearchBatchError):load_frozen_evidence(root)

    def test_parent_alias_cannot_read_outside_frozen_root(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name)/'evidence'
            root=fixtures.ResearchBatchTests().evidence(root).root
            source=root/'raw';target=Path(name)/'outside'
            source.replace(target);self.symlink(source, target, directory=True)
            with self.assertRaises(ResearchBatchError):load_frozen_evidence(root)

    def test_mutated_normal_file_still_fails_integrity_check(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name)/'evidence'
            root=fixtures.ResearchBatchTests().evidence(root).root
            source=root/'raw/market.json'
            source.write_text('{}')
            with self.assertRaises(ResearchBatchError):load_frozen_evidence(root)
