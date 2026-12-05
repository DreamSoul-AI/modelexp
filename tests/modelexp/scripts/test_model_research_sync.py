import argparse
from contextlib import closing
from copy import deepcopy
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'scripts'))
import model_research_sync as sync


class MemoryBase:
    token = 'ExampleBase'

    def __init__(self):
        self.ids = {table: f'tbl{index}' for index, table in enumerate(sync.TABLES, 1)}
        self.revisions = {table: 1 for table in sync.TABLES}
        self.rows = {
            'publishers': {'recPub': {'record_id': 'recPub', '名称': 'Publisher'}},
            'channels': {'recChan': {'record_id': 'recChan', '名称': 'Channel'}},
            'models': {'recBase': {'record_id': 'recBase', '名称': 'Base', '版本': 'default',
                                  '发布方': [{'id': 'recPub'}], '渠道': [{'id': 'recChan'}]}},
        }
        self.lose_create_response = False

    def tables(self):
        return [{'id': self.ids[table], 'name': name, 'rev': self.revisions[table],
                 'records_count': len(self.rows[table])} for table, name in sync.TABLES.items()]

    def table_for(self, table_id):
        return next(table for table, identifier in self.ids.items() if identifier == table_id)

    def fields(self, table_id):
        table = self.table_for(table_id)
        fields = []
        for column, name in sync.FIELDS[table].items():
            spec = {'id': column, 'name': name, 'type': 'text'}
            if column in sync.LINKS:
                spec.update(type='link', link_table=self.ids[sync.LINKS[column]])
            if column in sync.SINGLE | sync.MULTI:
                spec.update(type='select', multiple=column in sync.MULTI, options=[{'name': 'MIT'}])
            fields.append(spec)
        return fields

    def records(self, table_id, revision, fields):
        return deepcopy(tuple(self.rows[self.table_for(table_id)].values()))

    def create(self, table_id, records):
        table = self.table_for(table_id)
        for record in records:
            identifier = f'rec{table}{len(self.rows[table])}'
            self.rows[table][identifier] = {'record_id': identifier}
            self.update(table_id, {identifier: record})
        if self.lose_create_response:
            raise ValueError('simulated network timeout after create')

    def update(self, table_id, records):
        table = self.table_for(table_id)
        for identifier, fields in records.items():
            self.rows[table][identifier].update({sync.FIELDS[table][column]: value
                                                 for column, value in fields.items()})
        self.revisions[table] += 1


class ModelResearchSyncTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'research.db'
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript((sync.ROOT / 'sql/schema.sql').read_text(encoding='utf-8'))
        self.remote = MemoryBase()

    def command(self, action, **options):
        return sync.run(argparse.Namespace(action=action, **options), self.remote, self.path)

    def edit(self, statement):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(statement)

    def test_import_dry_run_and_repeated_import(self):
        expected = {'added': 1, 'different': 0}
        self.assertEqual(self.command('import', dry_run=True)['counts']['models'], expected)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM models').fetchone(), (0,))
        self.assertEqual(self.command('import', dry_run=False)['counts']['models'], expected)
        self.assertEqual(self.command('import', dry_run=False)['counts']['models']['added'], 0)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM model_channels').fetchone(), (1,))

    def test_both_edited_field_is_skipped_and_uncontested_edit_is_pushed(self):
        self.command('import', dry_run=False)
        self.edit("UPDATE models SET description='local', scale='9B'")
        self.remote.update('tbl3', {'recBase': {'description': 'remote'}})
        preview = self.command('preview')
        self.assertEqual(preview['conflicts'][0]['field'], 'description')
        self.assertEqual(preview['update'][0]['values'], {'scale': '9B'})
        self.command('push', plan=preview['plan'])
        self.assertEqual(self.remote.rows['models']['recBase']['简介'], 'remote')
        self.assertEqual(self.remote.rows['models']['recBase']['规模'], '9B')

    def test_new_preview_must_be_reviewed_after_remote_edit(self):
        self.command('import', dry_run=False)
        self.edit("UPDATE models SET scale='9B'")
        preview = self.command('preview')
        self.remote.update('tbl3', {'recBase': {'scale': '8B'}})
        with self.assertRaisesRegex(ValueError, '重新预览'):
            self.command('push', plan=preview['plan'])
        self.assertEqual(self.remote.rows['models']['recBase']['规模'], '8B')

    def test_lost_create_response_does_not_duplicate_and_can_complete_links(self):
        self.command('import', dry_run=False)
        self.edit("INSERT INTO models (id,name,version,publisher_id) VALUES (2,'Variant','v1',1);"
                  "INSERT INTO model_parents VALUES (2,1);")
        preview = self.command('preview')
        self.remote.lose_create_response = True
        with self.assertRaisesRegex(ValueError, 'simulated network timeout'):
            self.command('push', plan=preview['plan'])
        refreshed = self.command('preview')
        self.assertEqual(refreshed['create'], [])
        self.assertEqual(len(refreshed['update']), 1)
        self.command('push', plan=refreshed['plan'])
        self.assertEqual(len(self.remote.rows['models']), 2)
        written = self.remote.rows['models']['recmodels1']
        self.assertEqual(written['发布方'], [{'id': 'recPub'}])
        self.assertEqual(written['主模型'], [{'id': 'recBase'}])

    def test_new_models_can_link_to_other_new_records_in_the_same_push(self):
        self.edit("INSERT INTO channels (id,name) VALUES (2,'New Channel');"
                  "INSERT INTO models (id,name,version) VALUES (4,'New Base','default'),(5,'New Variant','v2');"
                  "INSERT INTO model_channels VALUES (5,2); INSERT INTO model_parents VALUES (5,4);")
        preview = self.command('preview')
        self.assertEqual(self.command('push', plan=preview['plan'])['created'], 3)
        remote = sync.remote_snapshot(self.remote).records
        record = remote['models']['["New Variant","v2"]']
        self.assertEqual(record.values['parents'], ['["New Base","default"]'])
        self.assertEqual(record.values['channels'], ['["New Channel"]'])


if __name__ == '__main__':
    unittest.main()
