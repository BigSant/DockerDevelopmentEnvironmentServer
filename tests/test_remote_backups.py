"""Remote backup delivery with local SSH stand-ins, isolated from the installed worker."""

import hermetic  # noqa: F401
import json
import os
from pathlib import Path
import shutil
import unittest

from test_backups import BackupFixture


class RemoteBackupsTest(BackupFixture):
    def setUp(self):
        super().setUp()
        self.alpha = self.project('alpha', 'stage', 'prod', 'demo')
        (self.alpha / 'env/common.env').write_text('PROJECT_NAME=sample\nSTAGE_ENVIRONMENTS="demo"\n')
        self.project('beta', 'stage', 'prod', layout='app/docker')
        self.spool = self.root / 'srv/backup-transfers'
        self.destination('vault')

    def cli(self, *args):
        process = self.run_script('backup-remote', *args)
        self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
        return json.loads(process.stdout)

    def state(self):
        return self.cli('status')

    def destination(self, name):
        folder = self.root / name
        folder.mkdir()
        self.cli('destination', 'add', name, f'ssh://user@{name}.example:2222{folder}')

    def test_installed_commands_use_each_other_and_publish_pending_metrics(self):
        root_bin = self.fake_root()
        self.stub('systemctl', 'exit 0\n')
        result = self.run_script('install-backups', PATH=f'{root_bin}:{self.bin}:{os.environ["PATH"]}')
        self.assertEqual(result.returncode, 0, result.stderr)
        remote = self.root / 'host/sbin/setup-server-backup-remote'
        self.assertTrue(remote.is_file())
        self.assertIn("with_name('setup-server-backup')", remote.read_text())
        self.cli('route', 'set', 'alpha', 'prod', 'vault', '--series', 'db-full')
        result = self.run_script(remote, 'create', 'alpha', 'prod', 'db-full')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Destinations: local, vault', result.stdout)
        self.assertEqual(len(self.cli('queue')), 1)
        result = self.run_script('worker-metrics', '--once')
        self.assertIn('setup_worker_backup_remote_pending{destination="vault"} 1', result.stdout)
        self.assertIn('setup_worker_backup_remote_failed{destination="vault"} 0', result.stdout)
        self.assertNotIn('ssh://', result.stdout)

    def test_defaults_apply_once_and_only_to_new_projects(self):
        self.cli('defaults', 'set', 'prod', 'vault', '--series', 'db-full')
        self.cli('defaults', 'set', 'others', 'vault', '--series', 'files')
        self.assertEqual(self.state()['routes'], {})
        new = self.project('gamma', 'stage', 'prod', 'demo')
        (new / 'env/common.env').write_text('STAGE_ENVIRONMENTS="demo"')
        self.cli('register', 'gamma')
        self.assertEqual(self.state()['routes'], {'gamma:prod': {'vault': ['db-full']}, 'gamma:demo': {'vault': ['files']}})
        self.cli('route', 'set', 'gamma', 'prod', 'vault', '--series', 'files')
        self.cli('defaults', 'remove', 'prod', 'vault')
        self.cli('register', 'gamma')
        self.assertEqual(self.state()['routes']['gamma:prod']['vault'], ['files'])
        self.cli('forget', 'gamma')
        self.assertEqual(self.state()['routes'], {})

    def test_add_project_previews_defaults_and_keeps_overrides_when_repeated(self):
        self.cli('defaults', 'set', 'prod', 'vault', '--series', 'db-full,files')
        self.cli('defaults', 'set', 'others', 'vault', '--series', 'db-short')
        root_bin = self.fake_root()
        self.stub('git', r'''
case "$1" in
  clone) mkdir -p "$4/.git" "$4/env"; echo "$3" > "$4/.git/origin"; touch "$4/Makefile"
         echo 'STAGE_ENVIRONMENTS="demo"' > "$4/env/common.env" ;;
  -C) cat "$2/.git/origin" ;;
esac
''')
        def add(*flags):
            result = self.run_script('add-project', *flags, '--target', 'local', 'git@bitbucket.org:example-team/gamma.git',
                                     PATH=f'{root_bin}:{self.bin}:{os.environ["PATH"]}')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout
        self.assertIn('gamma:prod / vault', add('--check'))
        self.assertFalse((self.projects / 'gamma').exists())
        self.assertEqual(self.state()['routes'], {})
        add()
        self.assertEqual(self.state()['routes'], {'gamma:prod': {'vault': ['db-full', 'files']},
                                                  'gamma:demo': {'vault': ['db-short']}})
        self.cli('route', 'remove', 'gamma', 'prod', 'vault')
        add()
        self.assertEqual(self.state()['routes'], {'gamma:demo': {'vault': ['db-short']}})
        result = self.run_script('remove-project', 'gamma', PATH=f'{root_bin}:{self.bin}:{os.environ["PATH"]}')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state()['routes'], {})

    def test_manual_backup_override_is_one_time_and_can_be_local_only(self):
        self.destination('second')
        self.cli('route', 'set', 'alpha', 'prod', 'vault', '--series', 'db-full')
        for once, expected in [('local', []), ('second', ['second']), (None, ['vault'])]:
            args = ['--destinations', once] if once else []
            result = self.run_script('backup-remote', 'create', 'alpha', 'prod', 'db-full', *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([j['destination'] for j in self.cli('queue')], expected)
            for item in self.cli('queue'):
                self.cli('cancel', item['id'])
        self.assertEqual(self.state()['routes']['alpha:prod'], {'vault': ['db-full']})

    def test_file_backups_use_the_job_kind_and_skip_fresh_files(self):
        self.setup_checkout()
        (self.alpha / 'env/common.env').write_text('BACKUP_FILE_PATHS="themes/*/translations/"\n')
        self.cli('route', 'set', 'alpha', 'prod', 'vault', '--series', 'files')
        fresh = self.run_script('backup-projects', '--files', '--fresh', 'alpha', 'prod')
        self.assertEqual(fresh.returncode, 0, fresh.stderr)
        self.assertEqual(self.cli('queue'), [])
        normal = self.run_script('backup-projects', '--files', 'alpha', 'prod', SETUP_SERVER_BACKUP_TIME='20261010T013000')
        self.assertEqual(normal.returncode, 0, normal.stderr)
        self.assertEqual(self.cli('queue')[0]['archive'], 'files-prod-20261010T013000Z.tar.gz')

    def test_queue_limit_is_visible_and_keeps_the_local_copy(self):
        self.cli('settings', 'set', '--reserve-gib', '1000000')
        self.cli('route', 'set', 'alpha', 'prod', 'vault', '--series', 'db-full')
        backup = self.run_script('backup-projects', '--full', 'alpha', 'prod')
        self.assertNotEqual(backup.returncode, 0)
        self.assertIn('local archive saved, remote queue failed', backup.stderr)
        self.assertTrue(list((self.alpha / '.generated/backups').glob('full-prod-*.sql.gz')))
        self.assertEqual(self.cli('queue'), [])
        self.assertEqual(self.cli('history')[0]['state'], 'rejected')

    def test_pending_override_cannot_follow_a_recreated_project_or_destination(self):
        source = self.seed(self.alpha, 'prod', 1)
        name = next(source.glob('worker-*.sql.gz')).name
        self.cli('send', 'alpha', name, 'vault')
        before = self.state()
        preview = self.cli('forget', 'alpha', '--check')
        self.assertIn('Pending transfers to cancel: 1', ' '.join(preview['changes']))
        self.assertEqual(before, self.state())
        self.cli('forget', 'alpha')
        self.cli('register', 'alpha', '--new')
        self.cli('drain')
        self.assertEqual(self.cli('history')[0]['state'], 'cancelled')
        self.cli('destination', 'remove', 'vault')
        self.cli('destination', 'add', 'vault', 'ssh://user@new.example/srv/other')
        once = json.dumps({'vault': before['destinations']['vault']['id']})
        result = self.run_script('backup-remote', 'enqueue', 'alpha', name, SETUP_SERVER_BACKUP_ONCE=once)
        self.assertIn('Destination changed', result.stderr)
        result = self.run_script('backup-remote', 'send', 'alpha', name, 'vault', '--expect=' + before['revision'])
        self.assertIn('Preview again', result.stderr)
        self.assertEqual(self.cli('queue'), [])

    def test_first_host_pin_preserves_jobs_and_identity_edits_keep_the_pin(self):
        self.stub('ssh-keyscan', 'echo "example ssh-ed25519 $(printf stub | base64)"\n')
        self.cli('route', 'set', 'alpha', 'prod', 'vault', '--series', 'db-full')
        self.run_script('backup-projects', '--full', 'alpha', 'prod')
        job, = self.cli('queue')
        fingerprint = self.cli('destination', 'fingerprint', 'vault')['fingerprint']
        self.cli('destination', 'trust', 'vault', fingerprint)
        public = self.cli('key', 'create', 'dedicated')['public']
        self.assertRegex(public, '^ssh-ed25519 [A-Za-z0-9+/]{68}$')
        address = self.state()['destinations']['vault']['uri']
        self.cli('destination', 'edit', 'vault', address, '--key', 'dedicated')
        dest = self.state()['destinations']['vault']
        self.assertEqual(dest['fingerprint'], fingerprint)
        self.assertEqual(dest['id'], job['target'])
        self.stub('ssh-keyscan', 'echo "example ssh-ed25519 $(printf replacement | base64)"\n')
        replacement = self.cli('destination', 'fingerprint', 'vault')['fingerprint']
        self.cli('destination', 'trust', 'vault', replacement)
        self.cli('drain')
        self.assertEqual(self.cli('history')[0]['state'], 'cancelled')

    def test_bulk_selection_previews_without_writing_and_protects_other_destinations(self):
        self.destination('second')
        self.cli('route', 'set', 'alpha', 'prod', 'second', '--series', 'files')
        args = ('bulk', 'set', 'prod', 'vault', '--series', 'db-full')
        before = self.state()
        self.assertEqual(len(self.cli(*args, '--check')['changes']), 2)
        self.assertEqual(self.state(), before)
        self.cli(*args)
        self.assertEqual(self.state()['routes'], {'alpha:prod': {'vault': ['db-full'], 'second': ['files']},
                                                  'beta:prod': {'vault': ['db-full']}})
        self.assertNotEqual(self.run_script('backup-remote', *args, '--expect=' + before['revision']).returncode, 0)
        self.cli('bulk', 'add', 'all', 'vault', '--pairs', 'alpha:prod,alpha:demo', '--series', 'files')
        self.cli('bulk', 'remove', 'prod', 'vault', '--projects', 'beta')
        self.assertEqual(self.state()['routes'], {'alpha:prod': {'vault': ['db-full', 'files'], 'second': ['files']},
                                                  'alpha:demo': {'vault': ['files']}})
        self.cli('bulk', 'remove', 'all', 'vault')
        self.assertEqual(self.state()['routes'], {'alpha:prod': {'second': ['files']}})

    def test_invalid_inputs_and_internal_commands_are_refused(self):
        before = self.state()
        for args in [('bulk', 'set', 'all', 'vault', '--pairs', 'alpha:prod,beta:test', '--series', 'files'),
                     ('route', 'set', 'alpha', 'local', 'vault', '--series', 'db-full'),
                     ('--manage', 'drain'), ('--manage', 'register', 'alpha'),
                     ('destination', 'add', 'local', 'ssh://user@host.example/srv/data'),
                     ('destination', 'add', 'bad', 'ssh://user@host.example/srv/../data'),
                     ('destination', 'add', 'bad', 'ssh://user@host.example/srv/data;echo'),
                     ('destination', 'add', 'bad', 'ssh://user@host.example:0/srv/data'),
                     ('destination', 'trust', 'vault', 'unknown')]:
            self.assertNotEqual(self.run_script('backup-remote', *args).returncode, 0, args)
        self.assertEqual(self.state(), before)

    def test_only_a_completed_selected_archive_is_queued_before_rotation(self):
        self.cli('bulk', 'set', 'prod', 'vault', '--series', 'db-short,files')
        self.project('broken', 'prod')
        self.cli('route', 'set', 'broken', 'prod', 'vault', '--series', 'db-short')
        for args in [('--check', 'alpha', 'prod'), ('--fresh', 'alpha', 'prod'), ('--full', 'alpha', 'prod'),
                     ('alpha', 'stage')]:
            result = self.run_script('backup-projects', *args)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.run_script('backup-projects', 'broken', 'prod').returncode, 0)
        self.assertEqual(self.cli('queue'), [])
        result = self.run_script('backup-projects', 'alpha', 'prod')
        self.assertEqual(result.returncode, 0, result.stderr)
        job, = self.cli('queue')
        backup = self.alpha / '.generated/backups' / job['archive']
        self.assertTrue(backup.samefile(self.spool / job['file']))
        self.cli('cancel', job['id'])
        self.assertTrue(backup.is_file())
        self.assertFalse((self.spool / job['file']).exists())

    def test_pause_resume_and_revocation_during_an_outage(self):
        self.cli('route', 'set', 'alpha', 'prod', 'vault', '--series', 'db-full')
        self.cli('route', 'pause', 'alpha', 'prod', 'vault')
        self.run_script('backup-projects', '--full', 'alpha', 'prod')
        self.cli('drain')
        job, = self.cli('queue')
        self.assertEqual(job['attempts'], 0)
        self.cli('route', 'resume', 'alpha', 'prod', 'vault')
        self.cli('drain')
        job, = self.cli('queue')
        self.assertEqual(job['state'], 'failed')
        self.assertIn('fingerprint', job['error'])
        self.cli('retry', job['id'])
        self.cli('route', 'remove', 'alpha', 'prod', 'vault')
        self.cli('route', 'set', 'alpha', 'prod', 'vault', '--series', 'db-full')
        self.cli('drain')
        self.assertEqual(self.cli('queue'), [])
        self.assertEqual(self.cli('history')[0]['state'], 'cancelled')

    @unittest.skipUnless(shutil.which('rsync'), 'rsync is needed for the local receiver')
    def test_two_receivers_real_rsync_partial_failure_retry_after_local_rotation_and_verify(self):
        self.destination('second')
        self.stub('ssh-keyscan', 'echo "example ssh-ed25519 $(printf stub | base64)"\n')
        self.stub('ssh', r'''
while [ "$#" -gt 0 ]; do
    case "$1" in
      -o|-p|-F|-i|-l) shift 2 ;;
      -*) shift ;;
      *) break ;;
    esac
done
case "$1" in *second.example) [ ! -e "$OFFLINE" ] || exit 255 ;; esac
shift
exec sh -c "$*"
''')
        os.environ['OFFLINE'] = str(self.root / 'offline')
        ssh = self.root / 'srv/.ssh'
        ssh.mkdir()
        (ssh / 'id_ed25519').touch()
        for name in ('vault', 'second'):
            fingerprint = self.cli('destination', 'fingerprint', name)['fingerprint']
            self.cli('destination', 'trust', name, fingerprint)
            self.cli('route', 'set', 'alpha', 'prod', name, '--series', 'db-full')
        self.assertTrue(self.cli('destination', 'test', 'vault')['tested'])
        Path(os.environ['OFFLINE']).touch()
        result = self.run_script('backup-projects', '--full', 'alpha', 'prod')
        self.assertEqual(result.returncode, 0, result.stderr)
        jobs = self.cli('queue')
        self.assertEqual(len(jobs), 2)
        archive = self.alpha / '.generated/backups' / jobs[0]['archive']
        content = archive.read_bytes()
        archive.unlink()
        self.cli('drain')
        job, = self.cli('queue')
        self.assertEqual(job['destination'], 'second')
        self.assertTrue((self.spool / job['file']).exists())
        Path(os.environ['OFFLINE']).unlink()
        self.cli('retry', job['id'])
        self.cli('drain')
        self.assertEqual(self.cli('queue'), [])
        self.assertFalse((self.spool / job['file']).exists())
        self.assertEqual(sorted(j['attempts'] for j in self.cli('history')), [1, 2])
        for name in ('vault', 'second'):
            target = self.root / name / 'alpha/prod/db-full' / archive.name
            self.assertEqual(target.read_bytes(), content)
        self.assertTrue(self.cli('verify', job['id'])['verified'])
        target.write_bytes(b'changed')
        self.assertNotEqual(self.run_script('backup-remote', 'verify', job['id']).returncode, 0)
