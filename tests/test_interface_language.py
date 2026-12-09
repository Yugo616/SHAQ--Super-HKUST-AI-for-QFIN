import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_research_lab_foundation as foundation
from shaq_daily_oracle.desktop import DesktopBridge
from shaq_daily_oracle.lab_service import LabService
from shaq_daily_oracle.research_settings import ResearchSettingsStore
from shaq_daily_oracle.settings import SettingsError, _atomic_json


class InterfaceLanguageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = foundation.ResearchLabFoundationTests().paths(Path(temporary.name))
        self.store = ResearchSettingsStore(self.paths)
        self.preferences_file = self.paths.config_root / 'interface-preferences.json'
        guard = patch.object(ResearchSettingsStore, '_keyring',
                             side_effect=AssertionError('Language settings must not access Keychain'))
        keyring = guard.start()
        self.addCleanup(guard.stop)
        self.addCleanup(keyring.assert_not_called)

    def write_settings(self, value):
        self.paths.research_settings_file.write_text(json.dumps(value), encoding='utf-8')

    def test_new_install_defaults_to_simplified_chinese_without_writing_settings(self):
        self.assertEqual(self.store.load().get('ui_language'), 'zh-CN')
        self.assertEqual(self.store.public_settings().get('ui_language'), 'zh-CN')
        self.assertFalse(self.paths.research_settings_file.exists())
        self.assertFalse(self.preferences_file.exists())

    def test_invalid_saved_language_falls_back_without_rewriting_the_file(self):
        for language in ('fr', '', 'en-US', ' zh-TW ', None, False, 1, [], {}):
            with self.subTest(language=language):
                self.write_settings({'ui_language': language})
                before = self.paths.research_settings_file.read_bytes()
                self.assertEqual(self.store.load().get('ui_language'), 'zh-CN')
                self.assertEqual(self.paths.research_settings_file.read_bytes(), before)

    def test_legacy_settings_without_language_default_without_migration(self):
        self.write_settings({'github_login': 'fixture-user', 'active_model_profile_id': 'saved'})
        before = self.paths.research_settings_file.read_bytes()
        self.assertEqual(self.store.load().get('ui_language'), 'zh-CN')
        self.assertEqual(self.paths.research_settings_file.read_bytes(), before)

    def test_existing_inline_language_is_used_only_when_preferences_are_absent(self):
        self.write_settings({'ui_language': 'zh-TW'})
        self.assertEqual(self.store.load()['ui_language'], 'zh-TW')
        self.preferences_file.write_text('{"ui_language":"en"}', encoding='utf-8')
        self.assertEqual(self.store.load()['ui_language'], 'en')

    def test_invalid_or_corrupt_preferences_fall_back_without_rewriting_files(self):
        self.write_settings({'ui_language': 'zh-TW'})
        research_before = self.paths.research_settings_file.read_bytes()
        documents = [json.dumps({'ui_language': language}).encode('utf-8')
                     for language in ('fr', '', 'en-US', ' zh-TW ', None, False, 1, [], {})]
        documents.extend((b'not-json', b'[]', b'null', b'{}', b'\xff'))
        for content in documents:
            with self.subTest(content=content):
                self.preferences_file.write_bytes(content)
                self.assertEqual(self.store.load()['ui_language'], 'zh-CN')
                self.assertEqual(self.preferences_file.read_bytes(), content)
                self.assertEqual(self.paths.research_settings_file.read_bytes(), research_before)

    def test_unreadable_preferences_fall_back_without_breaking_startup(self):
        self.write_settings({'ui_language': 'zh-TW'})
        read_text = Path.read_text
        def denied(path, *args, **kwargs):
            if path == self.preferences_file:
                raise PermissionError('unreadable preferences')
            return read_text(path, *args, **kwargs)
        with patch.object(Path, 'read_text', denied):
            self.assertEqual(self.store.public_settings()['ui_language'], 'zh-CN')

    def test_language_preference_survives_a_later_stale_research_settings_save(self):
        self.write_settings({'ui_language': 'zh-CN', 'sec_identity': 'original contact'})
        stale_research_settings = self.store.load()
        self.store.save_interface_language('en')
        stale_research_settings['sec_identity'] = 'updated contact'
        self.store._save(stale_research_settings)
        reopened = ResearchSettingsStore(self.paths)
        self.assertEqual(reopened.load()['ui_language'], 'en')
        self.assertEqual(reopened.load()['sec_identity'], 'updated contact')

    def test_language_save_preserves_research_updates_during_publication(self):
        self.write_settings({'sec_identity': 'original contact'})
        def concurrent_research_save(path, value):
            _atomic_json(self.paths.research_settings_file, {'sec_identity': 'updated contact'})
            _atomic_json(path, value)
        with patch('shaq_daily_oracle.research_settings._atomic_json',
                   side_effect=concurrent_research_save):
            self.store.save_interface_language('en')
        reopened = ResearchSettingsStore(self.paths)
        self.assertEqual(reopened.load()['sec_identity'], 'updated contact')
        self.assertEqual(reopened.load()['ui_language'], 'en')

    def test_all_languages_survive_reload_without_changing_other_settings(self):
        saved = {
            'setup_complete': True,
            'active_model_profile_id': 'saved-profile',
            'model_profiles': [{'profile_id': 'saved-profile', 'protocol': 'codex-cli',
                                'base_url': '', 'model': 'fixture-model'}],
            'model_execution_policy': {'maximum_attempts': 4},
            'credential_state': {'github_token_saved': True,
                                 'model_secret_saved': {'saved-profile': True}},
            'github_login': 'fixture-user',
            'data_profile': {'profile_id': 'saved-data', 'maximum_candidates': 3},
            'sec_identity': 'fixture research contact',
            'research_readiness': {'status': 'ready', 'data_profile_sha256': 'saved-identity'},
            'batch': {'forecast_cutoff_et': '09:20:00'},
            'future_preference': {'preserve': ['unknown', 'fields']},
        }
        self.write_settings(saved)
        research_before = self.paths.research_settings_file.read_bytes()
        schedule = self.paths.research_root / 'schedule.json'
        schedule.write_bytes(b'{"enabled":true,"model_profile_id":"saved-profile"}')
        history = self.paths.batches_root / 'saved-result.json'
        history.write_bytes(b'{"batch_id":"historical-fixture","frozen":true}')
        for language in ('zh-CN', 'zh-TW', 'en'):
            with self.subTest(language=language):
                self.assertEqual(self.store.save_interface_language(language),
                                 {'ui_language': language})
                reopened = ResearchSettingsStore(self.paths)
                self.assertEqual(reopened.load()['ui_language'], language)
                self.assertEqual(reopened.public_settings()['ui_language'], language)
                self.assertEqual(self.paths.research_settings_file.read_bytes(), research_before)
                self.assertEqual(json.loads(self.preferences_file.read_text()),
                                 {'ui_language': language})
                self.assertEqual(schedule.read_bytes(),
                                 b'{"enabled":true,"model_profile_id":"saved-profile"}')
                self.assertEqual(history.read_bytes(),
                                 b'{"batch_id":"historical-fixture","frozen":true}')

    def test_first_language_save_is_persisted_without_existing_settings(self):
        self.assertEqual(self.store.save_interface_language('en'), {'ui_language': 'en'})
        self.assertEqual(ResearchSettingsStore(self.paths).load()['ui_language'], 'en')
        self.assertFalse(self.paths.research_settings_file.exists())

    def test_invalid_request_is_rejected_without_file_mutation(self):
        self.write_settings({'ui_language': 'zh-TW', 'active_model_profile_id': 'saved'})
        before = self.paths.research_settings_file.read_bytes()
        self.preferences_file.write_text('{"ui_language":"en"}', encoding='utf-8')
        preference_before = self.preferences_file.read_bytes()
        for language in ('fr', '', 'en-US', ' zh-TW ', None, False, 1, [], {}):
            with self.subTest(language=language), self.assertRaises(SettingsError):
                self.store.save_interface_language(language)
            self.assertEqual(self.paths.research_settings_file.read_bytes(), before)
            self.assertEqual(self.preferences_file.read_bytes(), preference_before)

    def test_invalid_request_does_not_create_settings(self):
        with self.assertRaises(SettingsError):
            self.store.save_interface_language('unsupported')
        self.assertFalse(self.paths.research_settings_file.exists())
        self.assertFalse(self.preferences_file.exists())

    def test_failed_atomic_replacement_preserves_previous_language_and_settings(self):
        self.write_settings({'ui_language': 'zh-CN', 'active_model_profile_id': 'saved'})
        before = self.paths.research_settings_file.read_bytes()
        self.preferences_file.write_text('{"ui_language":"zh-TW"}', encoding='utf-8')
        preference_before = self.preferences_file.read_bytes()
        with patch('shaq_daily_oracle.settings.os.replace', side_effect=OSError('disk failure')):
            with self.assertRaisesRegex(OSError, 'disk failure'):
                self.store.save_interface_language('en')
        self.assertEqual(self.paths.research_settings_file.read_bytes(), before)
        self.assertEqual(self.preferences_file.read_bytes(), preference_before)
        self.assertEqual(self.store.load()['ui_language'], 'zh-TW')
        self.assertEqual(list(self.paths.config_root.glob('*.tmp')), [])

    def test_bridge_returns_compact_result_and_errors_without_loading_history(self):
        bridge = DesktopBridge.__new__(DesktopBridge)
        def unavailable():
            raise AssertionError('Language changes must not reload history')
        bridge.lab = SimpleNamespace(settings=self.store, state=unavailable)
        self.write_settings({'sec_identity': 'saved contact'})
        before = self.paths.research_settings_file.read_bytes()
        self.assertEqual(bridge.save_interface_language('zh-TW'),
                         {'ok': True, 'value': {'ui_language': 'zh-TW'}})
        self.assertEqual(ResearchSettingsStore(self.paths).load()['ui_language'], 'zh-TW')
        preference_before = self.preferences_file.read_bytes()
        result = bridge.save_interface_language('unsupported')
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_type'], 'SettingsError')
        self.assertEqual(self.paths.research_settings_file.read_bytes(), before)
        self.assertEqual(self.preferences_file.read_bytes(), preference_before)

    def test_language_is_available_in_full_and_bootstrap_state(self):
        self.write_settings({'ui_language': 'zh-CN'})
        self.preferences_file.write_text('{"ui_language":"en"}', encoding='utf-8')
        service = LabService.__new__(LabService)
        service.paths = self.paths
        service.settings = self.store
        service.registry = SimpleNamespace(list_drafts=lambda **kwargs: [],
                                           selectable_versions=lambda: [])
        service.history_linked_versions = lambda: []
        service.dashboard = SimpleNamespace(overview=lambda: {}, cached_overview=lambda: {})
        service.data_status = lambda: {}
        service.job_statuses = lambda **kwargs: []
        service.result_refresh_status = lambda: {}
        with patch('shaq_daily_oracle.lab_service.today_collection_status', return_value={}):
            for include_history in (True, False):
                with self.subTest(include_history=include_history):
                    self.assertEqual(service.state(include_history=include_history)
                                     ['settings']['ui_language'], 'en')


if __name__ == '__main__':
    unittest.main()
