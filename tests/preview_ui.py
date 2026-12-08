"""Preview bin/web-ui in a browser: the test worker tree (tests/test_ui.py) behind a proxy on 127.0.0.1:9178
that adds the test login, so no password is typed. sudo is the tests' stub: "Run" runs nothing real.

Usage: python3 tests/preview_ui.py [PORT]     (or the launch configuration "web-ui")
Stopping it (Ctrl-C, SIGTERM) stops the UI and removes the temporary tree.
"""

import base64
import getpass
import hashlib
import http.client
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ui  # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 9178


def fixture():
    """The tests' worker tree and running UI, with a few more backups and the setup account's public key."""
    case = test_ui.WebUiTest('test_every_command_line_action_has_its_form')
    case.setUp()
    ssh = case.tree.root / '.ssh'
    ssh.mkdir(exist_ok=True)
    (ssh / 'id_ed25519.pub').write_text('ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPreviewOnlyKey0123456789abcdefABCDEF setup@worker1\n')
    app = case.tree.projects / 'alpha_shop/app'
    stamp = lambda age: time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - age))
    case.tree.backup(app, f'full-prod-{stamp(3 * 86400)}Z.sql.gz', 3 * 86400, 7_340_032)
    case.tree.backup(app, f'alpha-prod-{stamp(5 * 3600)}123.sql.gz', 5 * 3600, 1_200_000)
    # Files backups (BACKUP_FILE_PATHS): two nights, one translation changed, one added, one gone.
    (app / 'env/common.env').write_text('PROJECT_NAME=alpha\nBACKUP_FILE_PATHS="modules/*/translations/ themes/*/lang/"\n')
    lt = "<?php\nglobal $_MODULE;\n$_MODULE = array();\n$_MODULE['<{ps_shoppingcart}prestashop>cart_1'] = 'Krepšelis';\n"
    test_ui.files_archive(app, 'prod', 26 * 3600, {'modules/ps_shoppingcart/translations/lt.php': lt.encode(),
                                                    'modules/ps_contact/translations/lt.php': b'<?php\n$_MODULE = array();\n',
                                                    'themes/classic/lang/old.php': b'<?php\n'})
    test_ui.files_archive(app, 'prod', 2 * 3600, {'modules/ps_shoppingcart/translations/lt.php': (lt.replace('Krepšelis', 'Pirkinių krepšelis') + "$_MODULE['<{ps_shoppingcart}prestashop>cart_2'] = 'Tuščias';\n").encode(),
                                                   'modules/ps_contact/translations/lt.php': b'<?php\n$_MODULE = array();\n',
                                                   'modules/ps_banner/translations/lt.php': b'<?php\n$_MODULE = array();\n',
                                                   'themes/classic/lang/flag.png': b'\x89PNG\r\n\x1a\n\0\0'})
    # More projects, most with prod and stage, as a worker with many shops has them.
    # Deployed here, each with a nightly DB short and a weekly DB full backup, but flowers (none yet) and books (no target).
    for shop in ('wellness', 'amber', 'coffee', 'supplements', 'beta', 'pharmacy', 'pet-shop', 'furniture', 'books', 'flowers'):
        directory = case.tree.project(shop, 'prod', 'stage')
        if shop != 'books':
            (directory.parent / 'target.env').write_text(f'DEPLOY_CONTEXT=default\nDEPLOY_SSH=\nDEPLOY_PATH={directory.parent}\n')
        for environment in ('prod', 'stage') if shop not in ('books', 'flowers') else ():
            # coffee prod is backed up weekly (below): its newest DB short one is 4 days old.
            age = 4 * 86400 if (shop, environment) == ('coffee', 'prod') else 3 * 3600
            case.tree.backup(directory, f'worker-{environment}-{stamp(age)}Z.sql.gz', age, 240_000)
            case.tree.backup(directory, f'full-{environment}-{stamp(2 * 86400)}Z.sql.gz', 2 * 86400, 980_000)
    # A files-only prod (bin/add-project --target prod=files:ssh://…): the client's server has no Docker, a deploy copies only
    # the code; stage stays a Docker stack on this worker.
    catalog = case.tree.project('catalog', 'prod', 'stage')
    (catalog / 'env/common.env').write_text('PROJECT_NAME=catalog\nBACKUP_FILE_PATHS="modules/*/translations/"\n')
    (catalog.parent / 'target.env').write_text(f'DEPLOY_CONTEXT=default\nDEPLOY_SSH=\nDEPLOY_PATH={catalog.parent}\n')
    (catalog.parent / 'target.prod.env').write_text('DEPLOY_MODE=files\nDEPLOY_SSH=catalog@client.example\n'
                                                    'DEPLOY_PATH=/home/catalog/domains/catalog.example/app\n')
    case.tree.backup(catalog, f'worker-stage-{stamp(3 * 3600)}Z.sql.gz', 3 * 3600, 310_000)
    case.tree.backup(catalog, f'full-stage-{stamp(2 * 86400)}Z.sql.gz', 2 * 86400, 1_200_000)
    test_ui.files_archive(catalog, 'prod', 4 * 3600, {'modules/ps_banner/translations/lt.php': b'<?php\n$_MODULE = array();\n'})
    test_ui.files_archive(catalog, 'stage', 4 * 3600, {'modules/ps_banner/translations/lt.php': b'<?php\n$_MODULE = array();\n'})
    deployed = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(time.time() - 6 * 3600))
    case.tree.deployments(catalog, 'prod', [test_ui.entry('v2.3.0', 'e' * 40, deployed)])
    case.tree.deployments(catalog, 'stage', [test_ui.entry('v2.4.0-rc1', 'f' * 40, deployed)])
    # Backup policies (bin/backup-projects --set): DB full only, daily; nothing at all; weekly and monthly; a late DB-full-only one.
    case.tree.backup(case.tree.projects / 'wellness/app', f'full-prod-{stamp(5 * 3600)}Z.sql.gz', 5 * 3600, 1_010_000)
    (case.root / 'config').mkdir(exist_ok=True)
    (case.root / 'config/backup-policy.conf').write_text(
        '# bin/backup-projects --set: how often each series of a project environment is backed up (README: DB backups).\n'
        'wellness prod db-short=off db-full=daily\nbeta stage db-short=off db-full=off files=off\n'
        'coffee prod db-short=weekly db-full=monthly\npharmacy stage db-short=off db-full=daily\nalpha_shop prod files=weekly\n')
    # Developer keys with grants (bin/add-backup-key), their requests, and a setup checkout past its release tag.
    def blob(seed):  # a well-formed ssh-ed25519 public key of its own for each developer
        return base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + hashlib.sha256(seed.encode()).digest()).decode()
    access = case.sbin / 'setup-server-access'  # the UI's SETUP_SERVER_SBIN: bin/add-backup-key knows its entries by it
    (ssh / 'authorized_keys').write_text(
        f'from="10.8.0.0/24",command="{access} --key tomas --pull-all db --pull wellness:prod=fresh --grant alpha_shop:prod=full '
        f'--grant beta_docker:stage=docker --grant shop-two:prod=phpfpm --grant wellness:prod=phpfpm-readonly '
        f'--grant wellness:stage=docker --grant amber:prod=phpfpm-readonly --grant amber:stage=docker '
        f'--grant coffee:prod=phpfpm --grant coffee:stage=docker",restrict,pty ssh-ed25519 {blob("tomas")} tomas\n'
        f'from="10.8.0.0/24",command="{access} --key ona --pull-all none --pull alpha_shop:prod=db '
        f'--pull amber:stage=fresh --grant alpha_shop:prod=phpfpm-readonly '
        f'--grant beta_docker:stage=phpfpm",restrict,pty ssh-ed25519 {blob("ona")} ona\n'
        f'from="10.8.0.0/24,10.9.0.5/32",command="{case.sbin / "setup-server-backup-pull"} --key qa-ci",restrict '
        f'ssh-ed25519 {blob("qa-ci")} qa-ci\n')
    now = lambda age: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - age))
    (case.tree.root / 'access.log').write_text(
        f"{now(7200)} key=tomas from=10.8.0.20 'shell alpha_shop prod' -> started (full): docker exec …\n"
        f"{now(7100)} key=tomas from=10.8.0.20 'shell alpha_shop prod' -> exit 0\n"
        f"{now(90000)} key=ona from=10.8.0.33 'docker beta_docker stage ps' -> refused: needs docker\n")
    with (case.tree.root / 'access.log').open('a') as handle:
        handle.write(f"{now(3000)} key=tomas from=10.8.0.20 'shell wellness prod' -> started (phpfpm-readonly): docker exec -it "
                     f"wellness-prod-php-fpm-1 sh session=20261023T080000Z-4242.log\n"
                     f"{now(2400)} key=tomas from=10.8.0.20 'shell wellness prod' -> exit 0\n"
                     f"{now(1800)} key=tomas from=10.8.0.20 \"exec coffee prod -- php bin/console cache:clear\" -> started (phpfpm): docker exec\n"
                     f"{now(1790)} key=tomas from=10.8.0.20 \"exec coffee prod -- php bin/console cache:clear\" -> exit 1\n"
                     f"{now(600)} key=tomas from=10.8.0.20 'docker amber stage logs --tail 200 php-fpm' -> started (docker): docker logs\n"
                     f"{now(590)} key=tomas from=10.8.0.20 'docker amber stage logs --tail 200 php-fpm' -> exit 0\n")
    sessions = case.tree.root / 'access-sessions/tomas'
    sessions.mkdir(parents=True)
    (sessions / '20261023T080000Z-4242.log').write_bytes(
        b'cd var/logs\rls -la\rtail -n 50 prod-2026-10-23.log | grep -i errr\x7for\r\x1b[Aphp bin/console about\rexit\r')
    (case.tree.root / 'backup-pulls.log').write_text(f'{now(40000)} key=qa-ci from=10.9.0.5 info alpha_shop prod -> ok\n')
    setup = case.tree.root / 'setup'
    git = lambda *arguments: subprocess.run(['git', '-C', str(setup), *arguments], check=True, capture_output=True,
                                            env={**os.environ, 'GIT_AUTHOR_NAME': 'p', 'GIT_AUTHOR_EMAIL': 'p@p',
                                                 'GIT_COMMITTER_NAME': 'p', 'GIT_COMMITTER_EMAIL': 'p@p'})
    setup.mkdir()
    git('init', '-q', '-b', 'master')
    for version in ('2.14.0', '2.14.1', '2.15.0'):
        (setup / 'VERSION').write_text(version + '\n')
        git('add', '-A')
        git('commit', '-q', '-m', version)
        if version != '2.15.0':
            git('tag', f'v{version}')
    git('update-ref', 'refs/remotes/origin/master', 'HEAD')
    git('checkout', '-q', '--detach', 'HEAD')
    testenv(case)
    # "Run" of a key change writes the tree's authorized_keys for real (the test stub only records): the real
    # bin/add-backup-key, as this user, with its root checks answered.
    helper = case.root / 'preview-add-backup-key'
    helper.write_text(f"""#!{sys.executable}
import os, sys
from unittest.mock import patch
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
os.environ['SETUP_SERVER_USER'] = {getpass.getuser()!r}
import test_backup_pull
module = test_backup_pull.load('add_backup_key', {str(test_ui.ROOT / 'bin/add-backup-key')!r})
with patch.object(module.os, 'geteuid', return_value=0), patch.object(module.os, 'chown'):
    sys.exit(module.main(sys.argv[1:]))
""")
    helper.chmod(0o755)
    # An agent's API token (Users → API tokens): the group "Agents" reads the Overview and Projects.
    case.request('POST', '/groups/save', {'csrf': case.csrf(), 'group': '', 'title': 'Agents', 'level:overview': 'view',
                                          'level:projects': 'view'})
    case.request('POST', '/tokens/save', {'csrf': case.csrf(), 'new': '1', 'name': 'release-agent', 'group:agents': '1'})
    case.request('GET', '/api/v1', headers={'Authorization': 'Bearer ' + 'ops_' + 'x' * 43})  # a refused one, in the log
    stub = case.bin / 'sudo'
    stub.write_text(stub.read_text().replace('  */server-status) shift; exec "$SERVER_STATUS" "$@";;',
                                             '  */server-status) shift; exec "$SERVER_STATUS" "$@";;\n'
                                             f'  */add-backup-key) shift; exec {helper} "$@";;'))
    return case


def testenv(case):
    """Tests (/testenv): alpha_shop's ready session with its unified report, an ended one whose create failed (with its
    diagnostics), a finished run with annotated failures, a running one with failures so far, a stopped one."""
    case.testenv_fixture()
    moment = int(time.time())
    directory = case.write_session(created_at=moment - 5400, ready_at=moment - 4800, expires_at=moment + 3600,
                                   framework=True, autotest_prepared_at=moment - 4800, domain='alpha.test.local',
                                   setup={'commit': 'a' * 40, 'tag': 'v10.4.0'}, env_commit='b' * 40, tests_commit='b' * 40,
                                   shop_commit='c' * 40, env_branch='master', memory_mb=4448, playwright_memory_mb=1024,
                                   media={'set': 'dev', 'present': True, 'created_at': '2026-12-01T10:00:00Z', 'files': 4210})
    results = directory / 'repo/app/.generated/test/data/playwright'
    (results / 'report').mkdir(parents=True)
    (directory / 'repo/app/Makefile').write_text('')
    cases = {f'e2e:HOME-{number}': {'id': f'e2e:HOME-{number}', 'kind': 'e2e', 'title': f'[CODE] HOME-{number} opens',
                                     'outcome': 'passed', 'file': 'specs/FO/home.spec.ts', 'line': 3 + number}
             for number in range(40)}
    cases.update({
        'e2e:CART-7': {'id': 'e2e:CART-7', 'kind': 'e2e', 'title': '[CODE] CART-7 pays with a voucher', 'outcome': 'failed',
                       'file': 'specs/FO/cart.spec.ts', 'line': 12, 'project': 'candidate',
                       'error': {'message': 'expect(locator).toHaveText(expected)\nExpected: "10.00"\nReceived: "12.00"'},
                       'annotations': [{'type': 'defect', 'description': 'the cart total ignores the voucher'}]},
        'e2e:GT-6': {'id': 'e2e:GT-6', 'kind': 'e2e', 'title': '[CODE] GT-6 tracks the order', 'outcome': 'failed',
                     'file': 'modules/tracking/FO/order.spec.ts', 'line': 40,
                     'annotations': [{'type': 'environment', 'description': 'no API key on this copy'}]},
        'e2e:REG-3': {'id': 'e2e:REG-3', 'kind': 'e2e', 'title': '[CODE] REG-3 registers twice', 'outcome': 'blocked',
                      'annotations': [{'type': 'question', 'description': 'is a second account with one e-mail allowed?'}]},
        'phpstan:a': {'id': 'phpstan:a', 'kind': 'phpstan', 'title': 'modules/example/example.php:4', 'outcome': 'failed',
                      'file': 'modules/example/example.php', 'line': 4, 'error': {'message': 'Call to an undefined method'}},
        'e2e:SKIP-1': {'id': 'e2e:SKIP-1', 'kind': 'e2e', 'title': '[CODE] SKIP-1 needs a module', 'outcome': 'n/a'}})
    (results / 'report/report.json').write_text(json.dumps({
        'cases': cases, 'gate': {'verdict': 'fail', 'reasons': ['3 failed', '1 blocked']},
        'kinds': {'e2e': {'status': 'failed', 'counts': {'passed': 40, 'failed': 2, 'blocked': 1}},
                  'phpstan': {'status': 'failed', 'counts': {'failed': 1}}},
        'run': {'started': '2026-12-08T09:00:00Z', 'ended': '2026-12-08T09:45:00Z'}}))
    history = case.tree.root / 'test-sessions/.history'
    history.mkdir(parents=True)
    failed = 'ts-00000000000a'
    (history / f'{failed}.json').write_text(json.dumps({
        'id': failed, 'project': 'alpha_shop', 'status': 'failed', 'step': 'autotest-prepare', 'db': 'backup:stage',
        'created_at': moment - 9000, 'ended_at': moment - 7800,
        'error': 'make autotest-prepare failed (see the session log)',
        'diagnostics': {'step': 'autotest-prepare', 'error': 'make autotest-prepare failed (see the session log)',
                        'collected_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(moment - 7900)), 'bytes': 420,
                        'containers': [{'name': 'alpha-0000000a-test-php-fpm-1', 'status': 'running', 'restarts': '0',
                                        'oom': False, 'exit': '0'},
                                       {'name': 'alpha-0000000a-test-nginx-proxy-1', 'status': 'restarting', 'restarts': '7',
                                        'oom': False, 'exit': '1'},
                                       {'name': 'alpha-0000000a-test-database-1', 'status': 'running', 'restarts': '0',
                                        'oom': False, 'exit': '0'}],
                        'shop_logs': ['var/logs/prod-2026-12-08.log']}}))
    (history / f'{failed}.diagnostics').write_text(
        'the session failed at autotest-prepare: make autotest-prepare failed (see the session log)\n'
        '== alpha-0000000a-test-nginx-proxy-1: restarting, restarts 7, OOM-killed false, exit 1\n'
        '  nginx: [emerg] could not build server_names_hash\n'
        '== shop log var/logs/prod-2026-12-08.log (in alpha-0000000a-test-php-fpm-1)\n'
        '  [2026-12-08 09:12:01] app.CRITICAL: Uncaught PrestaShopException: DB_PASSWORD=*** at classes/Db.php:120\n')
    failures = [{'test_id': 'specs/FO/cart.spec.ts › [CODE] CART-7 pays with a voucher', 'id': 'CART-7',
                 'file': 'specs/FO/cart.spec.ts', 'line': 12, 'title': '[CODE] CART-7 pays with a voucher', 'status': 'failed',
                 'attempts': 2, 'error': 'Expected: "10.00"\nReceived: "12.00"', 'step': 'specs/FO/cart.spec.ts:20',
                 'project': 'candidate', 'artifacts': ['001-trace.zip'], 'duration_ms': 41000,
                 'timing': {'totalMs': 41000, 'lockWaitMs': 12000, 'source': 'framework', 'locks': {'customer:shopper': 12000}},
                 'annotations': [{'type': 'defect', 'description': 'the cart total ignores the voucher'}]},
                {'test_id': 'modules/tracking/FO/order.spec.ts › [CODE] GT-6 tracks the order', 'id': 'GT-6',
                 'file': 'modules/tracking/FO/order.spec.ts', 'line': 40, 'title': '[CODE] GT-6 tracks the order',
                 'status': 'timedOut', 'attempts': 1, 'error': 'Test timeout of 30000ms exceeded.', 'project': 'project',
                 'annotations': [{'type': 'environment', 'description': 'no API key on this copy'}], 'artifacts': []}]
    finished = case.write_run('run-0000000000a1', status='timed_out', test_kind='e2e', report='add', workers=3,
                              memory_mb=2048, created_at=moment - 4000, started_at=moment - 3990, finished_at=moment - 1200,
                              env_commit='b' * 40, tests_commit='b' * 40, specs_commit='b' * 40, not_run=212,
                              workers_auto={'base': 3, 'less': [], 'available_mb': 7200, 'gate': None},
                              summary={'passed': 140, 'failed': 2, 'flaky': 1, 'skipped': 212, 'duration_s': 2700},
                              tests_counts={'failed': 1, 'timedOut': 1, 'interrupted': 0, 'flaky': 1, 'skipped': 212,
                                            'passed': 140},
                              tests=failures, artifacts=[{'name': '001-trace.zip', 'size': 120000,
                                                          'content_type': 'application/zip'}])
    (finished / 'log').write_text(''.join(f'  ✓  {number} [project] › specs/FO/home.spec.ts:3 › [CODE] HOME-{number} opens\n'
                                          for number in range(400)))
    running = case.write_run('run-0000000000a2', status='running', test_kind='e2e', report='add', workers=3,
                             rerun_not_run='run-0000000000a1', created_at=moment - 600, started_at=moment - 590,
                             finished_at=None, summary=None, env_commit='b' * 40, tests_commit='b' * 40)
    (running / 'log').write_text('Running 212 tests using 3 workers\n')
    inbox = results / 'report/inbox/e2e'
    inbox.mkdir(parents=True)
    (inbox / '1.json').write_text(json.dumps({
        'title': '[CODE] CHK-4 pays by card', 'file': 'specs/FO/checkout.spec.ts', 'line': 30, 'project': 'candidate',
        'expectedStatus': 'passed', 'annotations': [{'type': 'question', 'description': 'which payment module is live?'}],
        'results': [{'status': 'failed', 'errors': [{'message': 'locator.click: Timeout 15000ms exceeded.'}],
                     'attachments': [{'name': 'screenshot'}, {'name': 'trace'}]}]}))
    case.write_run('run-0000000000a3', status='queued', queued=True, waiting=True, test_kind='phpstan',
                   selection={'module': 'example'}, created_at=moment - 300, finished_at=None, summary=None,
                   queue_note='not enough memory now: 1800 MB free, the run needs 2048 MB')


def main():
    case = fixture()
    upstream = case.port
    login = 'Basic ' + base64.b64encode(f'admin:{test_ui.PASSWORD}'.encode()).decode()

    class Proxy(BaseHTTPRequestHandler):
        def forward(self):
            length = int(self.headers.get('Content-Length') or 0)
            body = self.rfile.read(length) if length else None
            headers = {key: value for key, value in self.headers.items() if key.lower() not in ('host', 'authorization')}
            headers.update(Host=f'127.0.0.1:{upstream}', Authorization=login)
            connection = http.client.HTTPConnection('127.0.0.1', upstream, timeout=120)
            connection.request(self.command, self.path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read()
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in ('content-length', 'transfer-encoding', 'connection'):
                    self.send_header(key, value)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = forward

        def log_message(self, *arguments):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', PORT), Proxy)
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    print(f'web-ui preview on http://127.0.0.1:{PORT}/ (UI on {upstream}, worker tree {case.tree.root})', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        case.doCleanups()  # stops the UI and the fake Bitbucket, removes the tree


if __name__ == '__main__':
    main()
