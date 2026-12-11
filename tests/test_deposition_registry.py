"""Exercise registry transactions and command orchestration without remote services."""

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
import importlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from deposition_toolkit.commands import deposit
from deposition_toolkit.ledger.depositions import find_session_id, save_deposition
from deposition_toolkit.ledger.models import Base, DepositionRegistry
from deposition_toolkit.stages.common.manifest import load_manifest, write_manifest
from deposition_toolkit.stages.deposit.deposition import DepositionResult


class RegistryFixture(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        Base.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        engine_patch = patch('deposition_toolkit.ledger.database.get_engine', return_value=self.engine)
        engine_patch.start()
        self.addCleanup(engine_patch.stop)
        self.record = {
            'dep_id': 'D_1234', 'dataset': 'dataset', 'structure_id': 'model',
            'session_id': 'session-1',
        }


class RegistryTests(RegistryFixture):
    def test_insert_lookup_and_reupload_update_one_registry_row(self):
        self.assertIsNone(find_session_id('dataset', 'model'))
        save_deposition(self.record)
        with Session(self.engine) as session, session.begin():
            entry = session.scalar(select(DepositionRegistry))
            original_id = entry.id
            self.assertTrue(entry.automated_depostion)
            self.assertIsNotNone(entry.deposited_on)
            entry.deposited_on = datetime(2000, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(find_session_id('dataset', 'model'), 'session-1')
        save_deposition({**self.record, 'session_id': 'session-2'})
        with Session(self.engine) as session:
            entries = session.scalars(select(DepositionRegistry)).all()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].id, original_id)
            self.assertEqual(entries[0].session_id, 'session-2')
            self.assertEqual(entries[0].dep_id, 'D_1234')
            self.assertGreater(entries[0].deposited_on.year, 2000)

    def test_lookup_is_scoped_to_dataset_and_structure(self):
        save_deposition(self.record)
        save_deposition({**self.record, 'dataset': 'other', 'dep_id': 'D_other', 'session_id': 'other-session'})
        self.assertEqual(find_session_id('dataset', 'model'), 'session-1')
        self.assertEqual(find_session_id('other', 'model'), 'other-session')
        self.assertIsNone(find_session_id('dataset', 'other-model'))

    def test_manual_entry_without_session_blocks_duplicate_deposition(self):
        with Session(self.engine) as session, session.begin():
            session.add(DepositionRegistry(
                dataset='dataset', structure_id='model', dep_id='D_manual',
                automated_depostion=False,
            ))
        with self.assertRaisesRegex(ValueError, 'no saved OneDep session'):
            find_session_id('dataset', 'model')

    def test_invalid_records_fail_before_database_access(self):
        with patch('deposition_toolkit.ledger.depositions.session_scope') as scope:
            for key in ('dep_id', 'dataset', 'structure_id', 'session_id'):
                with self.subTest(key=key), self.assertRaises(ValidationError):
                    save_deposition({**self.record, key: ''})
            with self.assertRaises(ValidationError):
                find_session_id('', 'model')
            scope.assert_not_called()

    def test_migration_upgrade_and_downgrade(self):
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        migration = importlib.import_module(
            'deposition_toolkit.ledger.migrations.versions.0002_deposition_registry'
        )
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            self.assertIn('deposition_registry', inspect(connection).get_table_names())
            self.assertEqual(
                inspect(connection).get_unique_constraints('deposition_registry')[0]['column_names'],
                ['dataset', 'structure_id'],
            )
            migration.downgrade()
            self.assertNotIn('deposition_registry', inspect(connection).get_table_names())


class DepositCommandRegistryTests(RegistryFixture):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work_dir = Path(directory.name)
        self.structure_dir = self.work_dir / 'model-directory'
        self.structure_dir.mkdir()
        write_manifest(self.structure_dir, {
            'structure_id': 'model',
            'steps': {'prepare_dataset': {'source_tarball': '/incoming/dataset.tgz'}},
        })
        self.args = argparse.Namespace(
            work_dir=str(self.work_dir), email='', users='', country='UK',
            experiment_type='XRAY', no_poll=True, poll_interval=5, max_polls=64, dry_run=False,
        )

    def result(self, **overrides):
        return DepositionResult(
            **{'structure_id': 'model', 'dataset': 'dataset', 'session_id': 'session-1',
               'deposition_id': 'D_1234', 'status': 'done', **overrides}
        )

    def test_default_command_retries_failed_deposition_with_registry_session(self):
        with patch.object(deposit, 'deposit_structure', side_effect=[
            self.result(status='failed', error='upload interrupted'), self.result(),
        ]) as stage:
            self.assertEqual(deposit.run(self.args), 1)
            self.assertEqual(deposit.run(self.args), 0)
        self.assertEqual([call.kwargs['session_id'] for call in stage.call_args_list], [None, 'session-1'])
        self.assertEqual(find_session_id('dataset', 'model'), 'session-1')
        manifest = load_manifest(self.structure_dir)
        self.assertEqual(manifest['steps']['deposition']['deposition_id'], 'D_1234')
        self.assertEqual(manifest['steps']['deposition']['deposition_record'], self.record)
        with Session(self.engine) as session:
            self.assertEqual(len(session.scalars(select(DepositionRegistry)).all()), 1)

    def test_completed_rerun_skips_registry_upload_and_preserves_manifest_and_logs(self):
        with patch.object(deposit, 'deposit_structure', return_value=self.result()):
            self.assertEqual(deposit.run(self.args), 0)
        manifest_before = (self.structure_dir / 'manifest.json').read_bytes()
        logs_before = {path: path.read_bytes() for path in self.work_dir.rglob('*.log')}
        output = io.StringIO()
        with patch('deposition_toolkit.ledger.depositions.find_session_id') as lookup, \
             patch('deposition_toolkit.ledger.depositions.save_deposition') as save, \
             patch.object(deposit, 'deposit_structure') as stage, \
             patch.object(deposit, 'BatchProgress') as progress, redirect_stdout(output):
            self.assertEqual(deposit.run(self.args), 0)
        lookup.assert_not_called()
        save.assert_not_called()
        stage.assert_not_called()
        progress.assert_not_called()
        self.assertIn('Skipping 1 entries as they are marked as deposited; 0 entries to deposit.', output.getvalue())
        self.assertEqual((self.structure_dir / 'manifest.json').read_bytes(), manifest_before)
        self.assertEqual({path: path.read_bytes() for path in self.work_dir.rglob('*.log')}, logs_before)

    def test_mixed_batch_only_deposits_entries_without_completed_deposition(self):
        manifest = load_manifest(self.structure_dir)
        manifest['steps']['deposition'] = {'status': 'done'}
        write_manifest(self.structure_dir, manifest)
        manifest_before = (self.structure_dir / 'manifest.json').read_bytes()
        retry_dirs = []
        for status in ('failed', 'running', None):
            directory = self.work_dir / str(status)
            directory.mkdir()
            payload = {'structure_id': str(status), 'source_tarball': '/incoming/dataset.tgz', 'steps': {}}
            if status is not None:
                payload['steps']['deposition'] = {'status': status}
            write_manifest(directory, payload)
            retry_dirs.append(directory)
        # Structures discovered from files alone must also remain eligible.
        unrun = self.work_dir / 'unrun'
        unrun.mkdir()
        (unrun / 'unrun_struc.cif').touch()
        retry_dirs.append(unrun)
        output = io.StringIO()
        with patch.object(deposit, 'deposit_structure', return_value=self.result()) as stage, \
             patch('deposition_toolkit.ledger.depositions.save_deposition'), redirect_stdout(output):
            self.assertEqual(deposit.run(self.args, session_lookup=lambda *_: None), 0)
        self.assertCountEqual([call.args[0] for call in stage.call_args_list], [path.resolve() for path in retry_dirs])
        self.assertIn('Skipping 1 entries as they are marked as deposited; 4 entries to deposit.', output.getvalue())
        self.assertIn('deposition: 4 structures; 4 succeeded', output.getvalue())
        self.assertEqual((self.structure_dir / 'manifest.json').read_bytes(), manifest_before)

    def test_successful_dry_run_remains_eligible_for_real_deposition(self):
        self.args.dry_run = True
        with patch.object(deposit, 'deposit_structure', return_value=self.result(
            deposition_id='', session_id='', reports={'dry_run': True},
        )):
            self.assertEqual(deposit.run(self.args), 0)
        self.args.dry_run = False
        output = io.StringIO()
        with patch.object(deposit, 'deposit_structure', return_value=self.result()) as stage, redirect_stdout(output):
            self.assertEqual(deposit.run(self.args), 0)
        stage.assert_called_once()
        self.assertIn('Skipping 0 entries as they are marked as deposited; 1 entries to deposit.', output.getvalue())

    def test_lookup_failure_prevents_upload(self):
        with patch('deposition_toolkit.ledger.depositions.find_session_id',
                   side_effect=OperationalError('query', {}, Exception('offline'))), \
             patch.object(deposit, 'deposit_structure') as stage, \
             self.assertLogs('deposition_toolkit', level='ERROR'):
            self.assertEqual(deposit.run(self.args), 1)
        stage.assert_not_called()

    def test_missing_registry_table_reports_reason_without_driver_details(self):
        # A successful connection check does not guarantee the registry exists.
        class MissingTable(Exception):
            sqlstate = '42P01'

        failure = OperationalError('sensitive query', {'secret': 'private-value'},
                                   MissingTable('private-driver-details'))
        with patch('deposition_toolkit.ledger.depositions.find_session_id', side_effect=failure), \
             patch.object(deposit, 'deposit_structure') as stage, \
             self.assertLogs('deposition_toolkit', level='ERROR') as logs:
            self.assertEqual(deposit.run(self.args), 1)
        stage.assert_not_called()
        error = load_manifest(self.structure_dir)['steps']['deposition']['error']
        self.assertIn('Registry table is missing', error)
        self.assertIn('ledger current/upgrade', error)
        for secret in ('sensitive query', 'private-value', 'private-driver-details'):
            self.assertNotIn(secret, error + '\n'.join(logs.output))

    def test_missing_manifest_dataset_reports_identity_failure(self):
        write_manifest(self.structure_dir, {'structure_id': 'model', 'steps': {}})
        with patch.object(deposit, 'deposit_structure') as stage, \
             self.assertLogs('deposition_toolkit', level='ERROR'):
            self.assertEqual(deposit.run(self.args), 1)
        stage.assert_not_called()
        error = load_manifest(self.structure_dir)['steps']['deposition']['error']
        self.assertIn('fields: dataset', error)
        self.assertIn('source_tarball', error)

    def test_existing_entry_without_session_reports_reconciliation(self):
        with Session(self.engine) as session, session.begin():
            session.add(DepositionRegistry(
                dataset='dataset', structure_id='model', dep_id='D_manual',
                automated_depostion=False,
            ))
        with patch.object(deposit, 'deposit_structure') as stage, \
             self.assertLogs('deposition_toolkit', level='ERROR'):
            self.assertEqual(deposit.run(self.args), 1)
        stage.assert_not_called()
        error = load_manifest(self.structure_dir)['steps']['deposition']['error']
        self.assertIn('no saved OneDep session ID', error)

    def test_registry_diagnostics_classify_schema_and_permission_errors(self):
        for sqlstate, expected in (('42703', 'Registry column is missing'),
                                   ('42501', 'lacks permission'),
                                   ('08006', 'OperationalError')):
            with self.subTest(sqlstate=sqlstate):
                driver_error = Exception('private-driver-details')
                driver_error.sqlstate = sqlstate
                reason = deposit._registry_lookup_failure_reason(
                    OperationalError('private query', {}, driver_error)
                )
                self.assertIn(expected, reason)
                self.assertNotIn('private', reason)

    def test_save_failure_keeps_recovery_details_in_manifest(self):
        with patch('deposition_toolkit.ledger.depositions.save_deposition',
                   side_effect=OperationalError('query', {}, Exception('offline'))), \
             patch.object(deposit, 'deposit_structure', return_value=self.result()), \
             self.assertLogs('deposition_toolkit', level='ERROR'):
            self.assertEqual(deposit.run(self.args), 1)
        manifest = load_manifest(self.structure_dir)
        self.assertEqual(manifest['deposition_id'], 'D_1234')
        self.assertEqual(manifest['session_id'], 'session-1')
        self.assertEqual(manifest['steps']['deposition']['deposition_record'], self.record)

    def test_dry_run_skips_registry_reads_and_writes(self):
        self.args.dry_run = True
        with patch('deposition_toolkit.ledger.depositions.find_session_id') as lookup, \
             patch('deposition_toolkit.ledger.depositions.save_deposition') as save, \
             patch.object(deposit, 'deposit_structure', return_value=self.result(deposition_id='', session_id='')):
            self.assertEqual(deposit.run(self.args), 0)
        lookup.assert_not_called()
        save.assert_not_called()

    def test_failure_without_remote_id_does_not_register(self):
        with patch.object(deposit, 'deposit_structure', return_value=self.result(
            status='failed', deposition_id='', error='validation failed',
        )), patch('deposition_toolkit.ledger.depositions.save_deposition') as save:
            self.assertEqual(deposit.run(self.args), 1)
        save.assert_not_called()

    def test_partial_upload_failure_retains_registry_identity_for_retry(self):
        with patch.object(deposit, 'deposit_structure', return_value=self.result(
            status='failed', error='upload interrupted after remote creation',
        )):
            self.assertEqual(deposit.run(self.args), 1)
        self.assertEqual(find_session_id('dataset', 'model'), 'session-1')


if __name__ == '__main__':
    unittest.main()
