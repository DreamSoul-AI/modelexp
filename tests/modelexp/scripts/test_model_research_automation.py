import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'scripts'))
import model_research_automation as automation
import model_research_sync as sync
from research_sources import collect


class ChannelDiscoveryTests(unittest.TestCase):
    def test_legacy_discovery_skips_repository_search_and_keeps_release_collection(self):
        requested = []

        def fetch(url):
            requested.append(url)
            if url.endswith('/robots.txt'):
                return b'User-agent: *\nAllow: /\n'
            if url == 'https://github.com':
                return b'<html></html>'
            if url == 'https://api.github.com/repos/Example/Model/releases?per_page=2':
                return b'[{"tag_name":"v1","html_url":"https://github.com/Example/Model/releases/tag/v1"}]'
            self.fail(f'Unexpected request: {url}')

        config = {
            'discovery': {'github_queries': ['topic:model-zoo'], 'limit': 10},
            'sources': [{'type': 'github_releases', 'channel': 'GitHub', 'repo': 'Example/Model', 'limit': 1}],
        }
        report = collect(config, {'GitHub': 'https://github.com'}, get=fetch)

        self.assertIn('https://api.github.com/repos/Example/Model/releases?per_page=2', requested)
        self.assertEqual(report['model_leads'][0]['tag'], 'v1')
        self.assertEqual(report['errors'], [])
        self.assertTrue(report['notices'])

    def test_collect_uses_registered_targets_to_report_coverage(self):
        def fetch(url):
            if url.endswith('/robots.txt'):
                return b'User-agent: *\nAllow: /\n'
            return b'<html></html>'

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            db_path = folder / 'library.db'
            with closing(sqlite3.connect(db_path)) as db, db:
                db.executescript((sync.ROOT / 'sql/schema.sql').read_text(encoding='utf-8'))
                db.executemany('INSERT INTO channels (name, url, channel_types, collection_targets) VALUES (?, ?, ?, ?)', [
                    ('Model Hub', 'https://hub.example.org', '["聚合"]', '["原生模型","模型变体"]'),
                    ('Untagged', 'https://catalog.example.org', None, None),
                ])

            args = argparse.Namespace(action='collect', config=None)
            summary = {}
            with patch.object(automation, 'collect', side_effect=lambda config, channels: collect(config, channels, get=fetch)):
                self.assertEqual(automation.run(args, db_path, folder, summary), 0)
            report = json.loads((folder / 'collection.json').read_text(encoding='utf-8'))

            self.assertEqual(report['channel_target_coverage'], {
                'Benchmark': [], '原生模型': ['Model Hub'], '模型变体': ['Model Hub'],
            })
            self.assertEqual(summary['channels_by_target'], {'Benchmark': 0, '原生模型': 1, '模型变体': 1})
            coverage = {channel['channel']: channel for channel in report['channel_coverage']}
            self.assertEqual(coverage['Model Hub']['channel_types'], ['聚合'])
            self.assertEqual(coverage['Untagged']['collection_targets'], [])
            self.assertEqual(coverage['Untagged']['status'], 'scanned')


if __name__ == '__main__':
    unittest.main()
