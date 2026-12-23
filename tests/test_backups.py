"""Nightly database backups of the worker: rotation, per-project isolation, --check and the units.

Nothing here touches a real database: `make` is a stub that writes the backup file it is asked for.
B level (opt-in, SETUP_SERVER_UBUNTU_IMAGE=ubuntu:22.04): install-backups for real inside an Ubuntu
container, systemd-analyze verify of its units, and the sudo path the "backup now" pipeline uses.
"""

import hermetic  # noqa: F401  first: no test touches the installed server (tests/hermetic.py)
from datetime import datetime, timedelta
import gzip
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from test_scripts import DOCKER_RUN, ROOT, ScriptTest, UBUNTU


def load_backup_projects():
    loader = importlib.machinery.SourceFileLoader("backup_projects", str(ROOT / "bin/backup-projects"))
    spec = importlib.util.spec_from_loader("backup_projects", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def nightly(day, environment="prod", time="033000"):
    return f"worker-{environment}-{day:%Y%m%d}T{time}Z.sql.gz"


# Make stub: writes the requested backup (with what it was given), fails for build roots whose name has "broken".
MAKE_STUB = r'''
directory= file= environment=
previous=
for argument; do
    [ "$previous" = -C ] && directory=$argument
    case "$argument" in file=*) file=${argument#file=} ;; ENV=*) environment=${argument#ENV=} ;; esac
    previous=$argument
done
echo "$directory $*" >> "${MAKE_LOG:-/dev/null}"
# What setup's make would read: the environment's env file (a files backup before the first deploy has it written).
[ -f "$directory/env/$environment.env" ] && echo "env/$environment.env: $(tr '\n' '|' < "$directory/env/$environment.env") lock=${SETUP_TEST_LOCK:-}" >> "${MAKE_LOG:-/dev/null}"
case "$directory" in *broken*) echo "Database backup failed; check service/permissions. No backup published." >&2; exit 2 ;; esac
mkdir -p "$(dirname "$file")"
printf '%s secret=%s setup=%s\n' "$environment" "${DATABASE_ROOT_PASSWORD:-}" "${SETUP_DIRECTORY:-}" | gzip > "$file"
echo "Database backup: $file"
'''


# Docker stub: `inspect` finds the secret stores named in STORES (running), any other container is missing.
DOCKER_STUB = r'''
eval "last=\${$#}"
echo "$*" >> "${DOCKER_LOG:-/dev/null}"
case " ${STORES-} " in *" $last "*) echo true ;; *) echo "Error: No such container: $last" >&2; exit 1 ;; esac
'''


PASSWORD = 's3cret "pass\\word#1'

# ssh stub: records the host and the remote command, then runs that command here (its stdin is the client options).
SSH_STUB = r"""
while [ $# -gt 0 ]; do case "$1" in -o) shift 2 ;; *) break ;; esac; done
printf '%s %s\n' "$1" "$2" >> "$SSH_LOG"
shift
exec sh -c "$*"
"""

# Client stubs: the option file must come first; its password must be the stored one, else access is denied.
CLIENT_STUB = r"""
[ "${1:-}" = --help ] && { echo '  --set-gtid-purged[=name]'; echo '  --column-statistics'; exit 0; }
echo "$(basename "$0") $*" >> "$CLIENT_LOG"
case "$1" in --defaults-extra-file=*) options=$(cat "${1#--defaults-extra-file=}") ;; *) echo "no option file" >&2; exit 9 ;; esac
printf 'options %s\n' "$(printf '%s' "$options" | grep '^password=')" >> "$CLIENT_LOG"
case "$options" in *'password="s3cret \"pass\\word#1"'*) ;; *) echo "$(basename "$0"): Got error: 1045: Access denied" >&2; exit 2 ;; esac
"""
MYSQL_STUB = CLIENT_STUB + r"""for table in ps_a ps_log ps16_old; do printf '%s' "$table" | od -An -tx1 | tr -d ' \n' | tr a-f A-F; echo; done
"""
MYSQLDUMP_STUB = CLIENT_STUB + r"""case " $* " in
    *" --no-data "*) printf -- '-- MySQL dump\nCREATE TABLE `ps_log` (id int);\n-- Dump completed on 2026-10-09\n' ;;
    *) printf -- '-- MySQL dump\nCREATE TABLE `t` (id int);\nINSERT INTO `t` VALUES (1);\n-- Dump completed on 2026-10-09\n' ;;
esac
"""
# MariaDB 10.3's mysqldump (no mariadb-dump beside it): its help names --gtid, and MySQL's own options are unknown to it.
MARIADB_MYSQLDUMP_STUB = r"""
[ "${1:-}" = --help ] && { echo '  --gtid              Used together with --master-data=1 or --dump-slave=1'; exit 0; }
for option in "$@"; do case "$option" in --set-gtid-purged*|--column-statistics*|--get-server-public-key*)
    option=${option#--}; echo "mysqldump: unknown variable '$option'" >&2; exit 7 ;; esac; done
""" + MYSQLDUMP_STUB

# setup's database modules, as far as bin/backup-projects uses them: its registry passes over the stand-in project.
SETUP_DATABASE_BACKUP = r"""import json, os


def keep_existing(structure):
    return structure.replace(b'CREATE TABLE `', b'CREATE TABLE IF NOT EXISTS `')


def registry_passes(project, database):
    tables = [bytes.fromhex(row[0]).decode() for row in project.database.query('SELECT HEX(TABLE_NAME) …')]
    with open(os.environ['SETUP_SEEN'], 'w') as seen:
        json.dump({'database': database, 'extra': project.settings['DATABASE_EXTRA_SCHEMAS'],
                   'schema': project.settings['SCHEMA_DIRECTORY'], 'profile': project.settings.get('PROFILE')}, seen)
    skipped = [table for table in tables if table.endswith('_log')]
    return [(database, [f'--ignore-table={database}.{table}' for table in skipped]),
            (database, ['--no-data', '--skip-add-drop-table', *skipped])]
"""


class RotationTest(unittest.TestCase):
    """Keep the newest backup of each of the 7 latest days, then of 4 more ISO weeks; delete the rest."""

    def setUp(self):
        self.module = load_backup_projects()

    def test_env_files_are_read_as_setup_reads_them(self):
        module = load_backup_projects()
        text = ('# comment\nPROJECT_NAME=alpha  # inline\nexport DOMAIN = alpha.local\n'
                'APP_ENVIRONMENT="\n  ALPHA_TOKEN ERP_API_KEY\n  HTPASSWD_WEB\n"\n'
                "CACHE_CLEAR_COMMAND=\"sh -c 'kill -USR2 1'\"\nHASH='$apr1$x$y'\nEMPTY=\nESCAPED=\"a\\\"b\\nc\"\n")
        values = module.parse_env(text, "common.env")
        self.assertEqual(values["PROJECT_NAME"], "alpha")
        self.assertEqual(values["DOMAIN"], "alpha.local")
        self.assertEqual(values["APP_ENVIRONMENT"].split(), ["ALPHA_TOKEN", "ERP_API_KEY", "HTPASSWD_WEB"])
        self.assertEqual(values["CACHE_CLEAR_COMMAND"], "sh -c 'kill -USR2 1'")
        self.assertEqual(values["HASH"], "$apr1$x$y")
        self.assertEqual(values["EMPTY"], "")
        self.assertEqual(values["ESCAPED"], 'a"b\nc')
        for broken, line in (("just words\n", 1), ("A=1\nB=\"never closed\nC=2\n", 2)):
            with self.subTest(text=broken), self.assertRaisesRegex(module.Refused, f"line {line} is not NAME=value"):
                module.parse_env(broken, "common.env")

    def test_sixty_nights_keep_seven_daily_and_four_weekly(self):
        last = datetime(2026, 10, 9)  # a Friday, ISO week 41
        names = [nightly(last - timedelta(days=n)) for n in range(60)]
        keep, remove = self.module.rotation(names)
        daily = [nightly(datetime(2026, 10, d)) for d in (9, 8, 7, 6, 5, 4, 3)]
        # Weeks 41 and 40 are already kept by the dailies; the weeklies are the Sundays before.
        weekly = [nightly(datetime(2026, 9, d)) for d in (27, 20, 13, 6)]
        self.assertEqual(keep, daily + weekly)
        self.assertEqual(sorted(remove), sorted(set(names) - set(keep)))
        self.assertEqual(len(remove), 49)

    def test_the_newest_backup_of_a_day_is_the_daily_one(self):
        day = datetime(2026, 10, 9)
        names = [nightly(day), nightly(day, time="141500"), nightly(day - timedelta(days=1))]
        keep, remove = self.module.rotation(names)
        self.assertEqual(keep, [nightly(day, time="141500"), nightly(day - timedelta(days=1))])
        self.assertEqual(remove, [nightly(day)])

    def test_a_gap_does_not_cost_the_last_good_backups(self):
        # Backups failed for two weeks: the last seven that exist stay, whatever their age.
        names = [nightly(datetime(2026, 9, 20) - timedelta(days=n)) for n in range(10)]
        keep, _ = self.module.rotation(names)
        self.assertEqual(keep[:7], names[:7])
        self.assertEqual(self.module.rotation(names[:3]), (names[:3], []))


class BackupFixture(ScriptTest):
    """Build roots under a temporary worker root, with make and docker stubs."""

    def setUp(self):
        super().setUp()
        self.projects = self.root / "srv/projects"
        self.stub("make", MAKE_STUB)
        self.stub("docker", DOCKER_STUB)
        self.make_log = self.root / "make.log"
        self.docker_log = self.root / "docker.log"
        os.environ["MAKE_LOG"] = str(self.make_log)
        os.environ["DOCKER_LOG"] = str(self.docker_log)
        os.environ["SETUP_SERVER_BACKUP_TIME"] = "20261009T013000"
        os.environ["SETUP_SERVER_CONFIG"] = str(self.root / "etc")
        os.environ["STORES"] = "sample-prod-secrets sample-stage-secrets"
        for key in ("MAKE_LOG", "DOCKER_LOG", "SETUP_SERVER_BACKUP_TIME", "SETUP_SERVER_CONFIG", "STORES"):
            self.addCleanup(os.environ.pop, key)
        for key in ("DATABASE_ROOT_PASSWORD", "CI"):
            os.environ.pop(key, None)

    def project(self, name, *environments, layout="app"):
        directory = self.projects / name / layout
        (directory / "env").mkdir(parents=True)
        (directory / "Makefile").write_text("include $(SETUP_DIRECTORY)/docker/project.mk\n")
        (directory / "env/common.env").write_text("PROJECT_NAME=sample\n")
        for environment in environments:
            (directory / f"env/{environment}.env.example").write_text("DOMAIN=example.test\n")
            (directory / f"env/{environment}.env").write_text("DOMAIN=example.test\n")
        return directory

    def seed(self, directory, environment, nights):
        backups = directory / ".generated/backups"
        backups.mkdir(parents=True, exist_ok=True)
        for n in range(1, nights + 1):
            (backups / nightly(datetime(2026, 10, 9) - timedelta(days=n), environment, "013000")).write_text("old")
        return backups

    def tree(self):
        return sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*")
                      if path.name not in ("make.log", "docker.log"))

    def setup_checkout(self, files=True):
        """A setup checkout whose project.mk has (or, an older release, lacks) make files-backup."""
        setup = self.root / ("setup" if files else "old-setup")
        (setup / "docker").mkdir(parents=True, exist_ok=True)
        (setup / "docker/project.mk").write_text("db-backup:\n\t@true\n" + ("files-backup:\n\t@true\n" if files else ""))
        os.environ["SETUP_DIRECTORY"] = str(setup)
        self.addCleanup(os.environ.pop, "SETUP_DIRECTORY", None)
        return setup


class BackupProjectsTest(BackupFixture):
    def test_every_deployed_environment_is_backed_up_and_rotated(self):
        alpha = self.project("alpha_shop", "prod")
        beta = self.project("beta_docker", "stage", "prod", layout="app/docker")
        self.project("not_deployed")
        backups = self.seed(alpha, "prod", 40)
        # Pre-deploy backups of setup's own naming and stray files are never touched.
        (backups / "alpha-prod-20260101T000000000000.sql.gz").write_text("deploy")
        (backups / "worker-prod-notes.txt").write_text("x")
        result = self.run_script("backup-projects")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        kept = sorted(path.name for path in backups.glob("worker-prod-*.sql.gz"))
        self.assertEqual(len(kept), 11, kept)
        self.assertIn("worker-prod-20261009T013000Z.sql.gz", kept)
        self.assertTrue((backups / "alpha-prod-20260101T000000000000.sql.gz").exists())
        self.assertTrue((backups / "worker-prod-notes.txt").exists())
        for environment in ("stage", "prod"):
            self.assertTrue((beta / f".generated/backups/worker-{environment}-20261009T013000Z.sql.gz").is_file())
        self.assertIn("not_deployed: no env/<env>.env (not deployed from here)", result.stdout)
        self.assertIn("removed 30", result.stdout)
        self.assertIn("Backups: 3 ok, 0 failed", result.stdout)

    def test_a_monorepo_build_root_is_backed_up_from_its_app(self):
        # bin/add-project --monorepo: the repository is the build root, a target of its own per environment.
        gamma = self.project("gamma", "stage", "prod")
        (self.projects / "gamma/.git").mkdir()
        for environment in ("stage", "prod"):
            (self.projects / f"gamma/target.{environment}.env").write_text(
                f"DEPLOY_CONTEXT=default\nDEPLOY_SSH=\nDEPLOY_PATH=/home/user/Projects/runtime/gamma/{environment}\n")
        result = self.run_script("backup-projects")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for environment in ("stage", "prod"):
            self.assertTrue((gamma / f".generated/backups/worker-{environment}-20261009T013000Z.sql.gz").is_file())
        self.assertIn("Backups: 2 ok, 0 failed", result.stdout)

    def test_an_environment_the_project_lists_in_stage_environments_is_backed_up_like_stage(self):
        os.environ["STORES"] += " sample-demo-secrets"
        shop = self.project("shop", "prod", "demo", "old")
        (shop / "env/common.env").write_text('PROJECT_NAME=sample\nSTAGE_ENVIRONMENTS="demo, test bad_Name"\n')
        self.seed(shop, "demo", 40)
        result = self.run_script("backup-projects")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        made = sorted(path.name for path in (shop / ".generated/backups").glob("worker-*-20261009T013000Z.sql.gz"))
        self.assertEqual(made, ["worker-demo-20261009T013000Z.sql.gz", "worker-prod-20261009T013000Z.sql.gz"],
                         "old has an env file but is not listed; test is reserved")
        self.assertEqual(len(list((shop / ".generated/backups").glob("worker-demo-*"))), 11, "rotated as any series")
        one = self.run_script("backup-projects", "shop", "demo")
        self.assertEqual(one.returncode, 0, one.stdout + one.stderr)
        self.assertIn("ENV=demo", self.make_log.read_text())
        self.assertEqual(self.run_script("backup-projects", "shop", "old").returncode, 65)

    def test_one_failing_project_does_not_stop_the_others_and_keeps_its_backups(self):
        broken = self.project("a_broken", "prod")
        healthy = self.project("b_healthy", "prod")
        broken_backups = self.seed(broken, "prod", 40)
        self.seed(healthy, "prod", 40)
        result = self.run_script("backup-projects")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Database backup failed", result.stderr)
        self.assertIn("Backups: 1 ok, 1 failed: a_broken/prod", result.stdout)
        self.assertEqual(len(list(broken_backups.glob("worker-prod-*"))), 40, "no rotation after a failure")
        self.assertEqual(len(list((healthy / ".generated/backups").glob("worker-prod-*"))), 11)

    def test_check_changes_nothing(self):
        directory = self.project("alpha_shop", "prod")
        self.seed(directory, "prod", 40)
        before = self.tree()
        result = self.run_script("backup-projects", "--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("would back up alpha_shop prod into", result.stdout)
        self.assertIn("would delete 30:", result.stdout)
        self.assertEqual(self.tree(), before)
        self.assertFalse(self.make_log.exists(), "--check runs no backup")

    def test_one_project_by_build_root_for_the_backup_now_pipeline(self):
        self.project("alpha_shop", "stage", "prod")
        self.project("other", "prod")
        result = self.run_script("backup-projects", str(self.projects / "alpha_shop"), "prod")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.make_log.read_text().count("db-backup"), 1)
        self.assertIn("ENV=prod", self.make_log.read_text())
        self.assertIn("Backups: 1 ok, 0 failed", result.stdout)
        for arguments, message in ((["missing"], "No build root"), (["Bad.Name"], "NAME must be"),
                                   (["../etc"], "not a build root under"),
                                   ([str(self.root)], f"not a build root under {self.projects}"),
                                   (["alpha_shop", "local"], "ENV must be stage, prod or one of"),
                                   (["alpha_shop", "demo"], "ENV must be stage, prod or one of"),
                                   (["other", "stage"], "other has no env/stage.env")):
            with self.subTest(arguments=arguments):
                refused = self.run_script("backup-projects", *arguments)
                self.assertEqual(refused.returncode, 65, refused.stdout + refused.stderr)
                self.assertIn(message, refused.stderr)

    def test_the_secrets_come_from_the_stack_store_and_a_missing_store_is_named(self):
        import gzip
        directory = self.project("alpha_shop", "prod")
        check = self.run_script("backup-projects", "--check")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("secrets: from sample-prod-secrets (running)", check.stdout)
        result = self.run_script("backup-projects")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        backup = directory / ".generated/backups/worker-prod-20261009T013000Z.sql.gz"
        self.assertIn("prod secret= setup=", gzip.decompress(backup.read_bytes()).decode(),
                      "no secret is handed to make: setup reads the store itself")
        # Not deployed with a store yet: named, nothing runs.
        os.environ["STORES"] = ""
        os.environ["SETUP_SERVER_BACKUP_TIME"] = "20261010T013000"
        missing = self.run_script("backup-projects")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("no secret store sample-prod-secrets: deploy alpha_shop prod once with setup 2.5.0", missing.stderr)
        self.assertNotIn("20261010", self.make_log.read_text())
        self.assertEqual(self.run_script("backup-projects", "--check").returncode, 1)
        # A deployment step's own variables need no store.
        step = self.run_script("backup-projects", "alpha_shop", "prod", DATABASE_ROOT_PASSWORD="from-the-step", CI="true")
        self.assertEqual(step.returncode, 0, step.stdout + step.stderr)
        backup = directory / ".generated/backups/worker-prod-20261010T013000Z.sql.gz"
        self.assertIn("secret=from-the-step", gzip.decompress(backup.read_bytes()).decode())
        self.assertNotIn("from-the-step", step.stdout + step.stderr, "secrets are never printed")

    def test_the_store_is_looked_up_through_the_deploy_context(self):
        directory = self.project("beta_docker", "prod")
        (directory / "env/prod.env").write_text("DEPLOY_CONTEXT=shop-live\n")
        self.assertEqual(self.run_script("backup-projects", "--check").returncode, 0)
        self.assertIn("--context shop-live inspect --type container", self.docker_log.read_text())

    def test_unknown_options_are_a_usage_error(self):
        self.assertEqual(self.run_script("backup-projects", "--bogus").returncode, 64)

    def test_full_backups_are_a_series_of_their_own_with_two_kept(self):
        directory = self.project("alpha_shop", "prod")
        backups = self.seed(directory, "prod", 3)
        for day in (1, 8, 15):
            (backups / f"full-prod-202609{day:02d}T043000Z.sql.gz").write_text("old full")
        result = self.run_script("backup-projects", "--full", "alpha_shop", "prod")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("full=1", self.make_log.read_text())
        self.assertEqual(sorted(path.name for path in backups.glob("full-prod-*")),
                         ["full-prod-20260915T043000Z.sql.gz", "full-prod-20261009T013000Z.sql.gz"])
        self.assertEqual(len(list(backups.glob("worker-prod-*"))), 3, "the nightly series is not touched")
        nightly = self.run_script("backup-projects", "alpha_shop", "prod")
        self.assertEqual(nightly.returncode, 0)
        self.assertEqual(len(list(backups.glob("full-prod-*"))), 2, "the nightly run does not rotate the full series")
        check = self.run_script("backup-projects", "--check", "--full")
        self.assertIn("into", check.stdout)
        self.assertIn("full-prod-20261009T013000Z.sql.gz", check.stdout)

    def test_a_fresh_backup_is_made_once_and_a_recent_one_is_handed_out(self):
        directory = self.project("alpha_shop", "prod")
        result = self.run_script("backup-projects", "--fresh", "--progress", "alpha_shop", "prod")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        backups = directory / ".generated/backups"
        made = backups / "fresh-prod-20261009T013000Z.sql.gz"
        self.assertTrue(made.is_file())
        self.assertIn(f"progress backup {made.stat().st_size} {made.stat().st_size}", result.stderr)
        self.assertEqual(result.stdout, "", "with --progress everything goes to stderr")
        calls = self.make_log.read_text().count("db-backup")
        again = self.run_script("backup-projects", "--fresh", "alpha_shop", "prod")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("used instead of a new fresh backup", again.stdout)
        self.assertEqual(self.make_log.read_text().count("db-backup"), calls, "no second backup within 30 minutes")
        # A full fresh backup is not answered by a registry one.
        full = self.run_script("backup-projects", "--fresh", "--full", "alpha_shop", "prod")
        self.assertEqual(full.returncode, 0, full.stdout + full.stderr)
        self.assertTrue((backups / "fresh-full-prod-20261009T013000Z.sql.gz").is_file())
        self.assertTrue((backups / ".lock-prod").is_file())

    def test_a_targeted_local_refresh_replaces_no_existing_file_and_ignores_the_reuse_window(self):
        folder = self.project("alpha_shop", "prod") / ".generated/backups"
        folder.mkdir(parents=True)
        earlier = folder / "fresh-prod-20261009T012959Z.sql.gz"
        earlier.write_bytes(b"earlier")
        for args in (("alpha_shop", "prod"), ("--fresh",), ("--fresh", "alpha_shop")):
            self.assertEqual(self.run_script("backup-projects", "--no-reuse", *args).returncode, 64)
        args = ("backup-projects", "--fresh", "--no-reuse", "alpha_shop", "prod")
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(earlier.read_bytes(), b"earlier")
        self.assertTrue((folder / "fresh-prod-20261009T013000Z.sql.gz").is_file())
        self.assertNotEqual(self.run_script(*args).returncode, 0)
        self.assertEqual(self.make_log.read_text().count("db-backup"), 1)

    def test_files_backups_follow_backup_file_paths_and_need_no_secret_store(self):
        self.setup_checkout()
        os.environ["STORES"] = ""  # a files backup reads the target, not the database
        shop = self.project("shop", "stage", "prod")
        (shop / "env/common.env").write_text('PROJECT_NAME=sample\nBACKUP_FILE_PATHS="modules/*/translations/ config/local.php"\n')
        (shop / "env/stage.env").write_text("DOMAIN=example.test\nBACKUP_FILE_PATHS=\n")  # an env file wins
        other = self.project("other", "prod")
        backups = shop / ".generated/backups"
        backups.mkdir(parents=True)
        for n in range(1, 41):
            (backups / f"files-prod-{datetime(2026, 10, 9) - timedelta(days=n):%Y%m%d}T013000Z.tar.gz").write_text("old")
        (backups / nightly(datetime(2026, 10, 8))).write_text("db")
        check = self.run_script("backup-projects", "--check", "--files")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn(f"would back up shop prod into {backups}/files-prod-20261009T013000Z.tar.gz", check.stdout)
        self.assertIn("paths: modules/*/translations/ config/local.php", check.stdout)
        self.assertNotIn("secrets", check.stdout + check.stderr)
        self.assertFalse(self.make_log.exists(), "--check runs no backup")
        result = self.run_script("backup-projects", "--files")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.make_log.read_text()
        self.assertIn(f"files-backup ENV=prod file={backups}/files-prod-20261009T013000Z.tar.gz", calls)
        self.assertNotIn("ENV=stage", calls)
        self.assertNotIn("db-backup", calls)
        self.assertIn("other: no BACKUP_FILE_PATHS of a deployed environment; skipped", result.stdout)
        self.assertEqual(len(list(backups.glob("files-prod-*.tar.gz"))), 11, "7 daily + 4 weekly, as the nightly series")
        self.assertTrue((backups / nightly(datetime(2026, 10, 8))).exists(), "the database series is not touched")
        self.assertTrue((backups / ".lock-files-prod").is_file(), "a lock of its own: it does not wait for a database backup")
        self.assertIn("Backups: 1 ok, 0 failed", result.stdout)
        refused = self.run_script("backup-projects", "--files", "other")
        self.assertEqual(refused.returncode, 65)
        self.assertIn("other sets no BACKUP_FILE_PATHS", refused.stderr)
        self.assertEqual(self.run_script("backup-projects", "--files", "--full").returncode, 64)
        # A PrestaShop project needs no BACKUP_FILE_PATHS: setup's profile backs its translations up.
        (other / "env/common.env").write_text("PROJECT_NAME=other\nPROFILE=prestashop\n")
        profile = self.run_script("backup-projects", "--check", "--files", "other")
        self.assertEqual(profile.returncode, 0, profile.stdout + profile.stderr)
        self.assertIn("would back up other prod", profile.stdout)
        self.assertIn("paths: modules/*/translations/ themes/*/modules/*/translations/ mails/*/lang.php "
                      "themes/*/mails/*/lang.php translations/*-*/", profile.stdout)
        # A developer's fresh one (bin/backup-pull fresh … files) joins the series; a recent one is handed out.
        os.environ["SETUP_SERVER_BACKUP_TIME"] = "20261009T120000"
        hour_ago = datetime.now().timestamp() - 3600  # older than the 30 minutes a fresh one reuses
        for path in backups.glob("files-prod-*"):
            os.utime(path, (hour_ago, hour_ago))
        fresh = self.run_script("backup-projects", "--files", "--fresh", "--progress", "shop", "prod")
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
        self.assertTrue((backups / "files-prod-20261009T120000Z.tar.gz").is_file())
        self.assertEqual(fresh.stdout, "", "with --progress everything goes to stderr")
        again = self.run_script("backup-projects", "--files", "--fresh", "shop", "prod")
        self.assertIn("used instead of a new fresh-files backup", again.stdout)
        self.assertEqual(self.make_log.read_text().count("files-backup"), 2)

    def test_a_files_deploy_target_without_db_settings_is_skipped_and_named(self):
        # bin/add-project --target prod=files:ssh://…: no Docker there, so no secret store; until a deployment step stores
        # its DB settings (--store-database) its DB series are skipped, and --check says so. stage is Docker.
        self.setup_checkout()
        os.environ["STORES"] = "sample-stage-secrets"
        shop = self.project("shop", "stage", "prod")
        (shop / "env/common.env").write_text("PROJECT_NAME=sample\nBACKUP_FILE_PATHS=modules/*/translations/\n")
        (self.projects / "shop/target.env").write_text("DEPLOY_CONTEXT=default\nDEPLOY_SSH=\nDEPLOY_PATH=/srv/shop\n")
        (self.projects / "shop/target.prod.env").write_text(
            "DEPLOY_MODE=files\nDEPLOY_SSH=deploy@client.example\nDEPLOY_PATH=/var/www/shop\n")
        skipped = "==> shop prod: skipped: files deploy target without DB settings; store them with backup-projects --store-database"
        backups = shop / ".generated/backups"
        for arguments in ((), ("--full",), ("--check",), ("--fresh", "shop", "prod"), ("--fresh", "--full", "shop", "prod"),
                          ("shop", "prod"), ("shop",)):
            with self.subTest(arguments=arguments):
                result = self.run_script("backup-projects", *arguments)
                self.assertEqual(result.returncode, 1 if "--check" in arguments else 0, result.stdout + result.stderr)
                self.assertIn(skipped, result.stdout)
                self.assertNotIn("secret store", result.stdout + result.stderr)
                self.assertEqual(list(backups.glob("*prod-*.sql.gz")) if backups.exists() else [], [])
        self.assertIn("Nothing to back up: files deploy targets without DB settings",
                      self.run_script("backup-projects", "shop", "prod").stdout)
        self.assertNotIn("sample-prod-secrets", self.docker_log.read_text(), "no secret store is looked for")
        self.assertNotIn("ENV=prod", self.make_log.read_text())
        self.assertIn("ENV=stage", self.make_log.read_text(), "the Docker environment is backed up as before")
        files = self.run_script("backup-projects", "--files")
        self.assertEqual(files.returncode, 0, files.stdout + files.stderr)
        self.assertNotIn("skipped: files deploy target", files.stdout)
        self.assertTrue((backups / "files-prod-20261009T013000Z.tar.gz").is_file(), "its files are backed up as today")
        # Its own target file decides, not the shared one: a Docker prod beside a files-only target.env is backed up.
        (self.projects / "shop/target.prod.env").write_text("DEPLOY_CONTEXT=default\nDEPLOY_SSH=\nDEPLOY_PATH=/srv/shop-prod\n")
        (self.projects / "shop/target.env").write_text("DEPLOY_MODE=files\nDEPLOY_SSH=deploy@client.example\nDEPLOY_PATH=/var/www/s\n")
        os.environ["STORES"] = "sample-prod-secrets"
        mixed = self.run_script("backup-projects", "--check")
        self.assertIn("==> shop stage: skipped: files deploy target without DB settings", mixed.stdout)
        self.assertIn("would back up shop prod", mixed.stdout)

    def files_target_fixture(self):
        """A project whose stage deploys files only (over ssh), a stub ssh that runs the target's script here, stub
        mysql/mysqldump clients that take their options from the option file they are given, and a setup checkout whose
        database modules stand in for setup's registry passes."""
        setup = self.setup_checkout()
        (setup / "docker/database_backup.py").write_text(SETUP_DATABASE_BACKUP)
        (setup / "docker/database_registry.py").write_text("def load(project):\n    return ['ps_a', 'ps_log']\n\n\n"
                                                           "def unknown_tables(entries, tables):\n"
                                                           "    return [table for table in tables if table not in entries]\n")
        self.stub("ssh", SSH_STUB)
        self.stub("mysql", MYSQL_STUB)
        self.stub("mysqldump", MYSQLDUMP_STUB)
        self.client_log, self.ssh_log = self.root / "client.log", self.root / "ssh.log"
        os.environ.update(CLIENT_LOG=str(self.client_log), SSH_LOG=str(self.ssh_log), SETUP_SEEN=str(self.root / "seen"))
        for key in ("CLIENT_LOG", "SSH_LOG", "SETUP_SEEN"):
            self.addCleanup(os.environ.pop, key)
        shop = self.project("shop", "stage")
        (shop / "env/common.env").write_text("PROJECT_NAME=sample\nPROFILE=prestashop\n")
        (shop / "env/stage.env.example").write_text("DATABASE_NAME=shop_live\n")
        (shop / ".git").mkdir()
        (shop / ".git/config").write_text('[remote "origin"]\n\turl = git@bitbucket.org:ws/shop-docker.git\n')
        (self.projects / "shop/target.stage.env").write_text(
            "DEPLOY_MODE=files\nDEPLOY_SSH=deploy@client.example\nDEPLOY_PATH=/var/www/shop\n")
        return shop

    def store(self, password=PASSWORD, *arguments, **variables):
        """--store-database as a Bitbucket deployment step runs it: its repository and deployment environment, the
        Deployment variables in its environment."""
        step = {"BITBUCKET_REPO_SLUG": "shop-docker", "BITBUCKET_REPO_FULL_NAME": "ws/shop-docker",
                "BITBUCKET_DEPLOYMENT_ENVIRONMENT": "Staging", "DATABASE_USER": "shop", "DATABASE_PASSWORD": password,
                **variables}
        return self.run_script("backup-projects", "--store-database", *arguments, **step)

    def test_a_deployment_step_stores_a_files_targets_db_settings_never_showing_the_password(self):
        shop = self.files_target_fixture()
        result = self.store()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("==> shop stage: DB settings shop_live as shop@127.0.0.1:3306 (the password not shown): new", result.stdout)
        path = shop / ".generated/setup-server/database-stage.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        stored = json.loads(path.read_text())
        self.assertEqual({key: stored[key] for key in ("DATABASE_HOST", "DATABASE_PORT", "DATABASE_NAME", "DATABASE_USER",
                                                       "DATABASE_PASSWORD")},
                         {"DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "3306", "DATABASE_NAME": "shop_live",
                          "DATABASE_USER": "shop", "DATABASE_PASSWORD": PASSWORD})
        self.assertNotIn(PASSWORD, result.stdout + result.stderr)
        # The next run refreshes it (a password changed in Bitbucket); the names that changed are said, not the values.
        again = self.store("an0ther pass", DATABASE_HOST="db.internal", DATABASE_PORT="3307")
        self.assertIn("changed DATABASE_HOST DATABASE_PORT DATABASE_PASSWORD", again.stdout)
        self.assertNotIn("an0ther pass", again.stdout + again.stderr)
        self.assertEqual(json.loads(path.read_text())["DATABASE_PASSWORD"], "an0ther pass")
        self.assertIn("unchanged", self.store("an0ther pass", DATABASE_HOST="db.internal", DATABASE_PORT="3307").stdout)
        # The build root is found by the repository when it is named otherwise; the env file wins over the variable.
        found = self.store(BITBUCKET_REPO_SLUG="elsewhere", DATABASE_NAME="ignored")
        self.assertEqual(found.returncode, 0, found.stdout + found.stderr)
        self.assertEqual(json.loads(path.read_text())["DATABASE_NAME"], "shop_live")
        before = path.read_text()
        for arguments, variables, message in (
                (("shop", "prod"), {}, "ENV prod is not the deployment environment of this step (Staging: stage)"),
                ((), {"DATABASE_PASSWORD": "", "DATABASE_USER": ""}, "DATABASE_USER DATABASE_PASSWORD missing or empty"),
                ((), {"DATABASE_PORT": "99999"}, "DATABASE_PORT not valid"),
                ((), {"DATABASE_PASSWORD": "two\nlines"}, "DATABASE_PASSWORD not valid"),
                ((), {"BITBUCKET_REPO_SLUG": "x", "BITBUCKET_REPO_FULL_NAME": "ws/other"}, "No build root")):
            with self.subTest(arguments=arguments, variables=variables):
                refused = self.store(PASSWORD, *arguments, **variables)
                self.assertEqual(refused.returncode, 65, refused.stdout + refused.stderr)
                self.assertIn(message, refused.stderr)
                self.assertEqual(path.read_text(), before, "a refused run changes nothing")
        # A Docker environment keeps its Deployment variables in its stack: nothing is stored for it.
        (shop / "env/prod.env").write_text("DOMAIN=example.test\n")
        docker = self.store(PASSWORD, "shop", "prod", BITBUCKET_DEPLOYMENT_ENVIRONMENT="Production")
        self.assertEqual(docker.returncode, 0, docker.stderr)
        self.assertIn("not a files deploy target", docker.stdout)
        self.assertFalse((shop / ".generated/setup-server/database-prod.json").exists())

    # setup's own modules as the files backup uses them before a first deploy (the real ones: project_attempts'
    # environment_lock and project_pipeline's Step.write_env); stand-ins with the same interface.
    SETUP_ATTEMPTS = (
        "import contextlib, fcntl, os\nfrom pathlib import Path\nfrom types import SimpleNamespace\n"
        "LOCK_VARIABLE = 'SETUP_TEST_LOCK'\n\n\n@contextlib.contextmanager\n"
        "def environment_lock(directory, environment, environ=None):\n"
        "    path = Path(directory) / '.generated/release' / environment / 'deploy.lock'\n"
        "    path.parent.mkdir(parents=True, exist_ok=True)\n"
        "    with open(path, 'a') as handle:\n"
        "        fcntl.flock(handle, fcntl.LOCK_EX)\n"
        "        yield SimpleNamespace(path=path, fd=handle.fileno())\n")
    SETUP_PIPELINE = (
        "import os\nfrom pathlib import Path\n\n\nclass Refusal(Exception):\n    pass\n\n\nclass Step:\n"
        "    def __init__(self, directory, root, environment, environ, out, err):\n"
        "        self.directory, self.root, self.environment = Path(directory), Path(root), environment\n"
        "        assert environ.get('SETUP_TEST_LOCK') is None\n\n"
        "    def write_env(self):\n"
        "        example = self.directory / f'env/{self.environment}.env.example'\n"
        "        target = self.root / f'target.{self.environment}.env'\n"
        "        if 'REFUSE' in example.read_text():\n"
        "            raise Refusal('env/stage.env.example sets DEPLOY_PATH, but the deploy target is the server\\'s')\n"
        "        text = example.read_text() + '# Added by make pipeline-deploy\\n' + target.read_text()\n"
        "        path = self.directory / f'env/{self.environment}.env'\n"
        "        path.write_text(text)\n        path.chmod(0o600)\n")

    def test_a_files_backup_before_the_first_deploy_writes_the_env_file_as_a_deploy_would_and_removes_it(self):
        """delta's case: a files target never deployed from here (no env/stage.env). The files backup writes
        env/stage.env from the checked-out example with setup's own Step.write_env, under setup's deploy lock, runs
        make files-backup with it, and removes it again: nothing then counts stage as deployed from here."""
        shop = self.files_target_fixture()
        setup = Path(os.environ["SETUP_DIRECTORY"])
        (setup / "docker/project_attempts.py").write_text(self.SETUP_ATTEMPTS)
        (setup / "docker/project_pipeline.py").write_text(self.SETUP_PIPELINE)
        (shop / "env/stage.env").unlink()
        (shop / "env/stage.env.example").write_text("BACKUP_FILE_PATHS=img/cms/\n")
        check = self.run_script("backup-projects", "--check", "--files", "shop", "stage")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("env/stage.env would be written from its example for the backup", check.stdout)
        self.assertIn("img/cms/", check.stdout, "the paths the example sets")
        self.assertFalse((shop / "env/stage.env").exists(), "--check writes nothing")
        result = self.run_script("backup-projects", "--files", "shop", "stage")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("env/stage.env written from its example for this backup", result.stdout + result.stderr)
        made = self.make_log.read_text()
        self.assertIn("files-backup ENV=stage", made)
        self.assertIn("env/stage.env: BACKUP_FILE_PATHS=img/cms/|# Added by make pipeline-deploy|DEPLOY_MODE=files|", made)
        self.assertIn(f"lock={shop}/.generated/release/stage/deploy.lock", made, "make runs under the held deploy lock")
        self.assertEqual(len(list((shop / ".generated/backups").glob("files-stage-*.tar.gz"))), 1)
        self.assertFalse((shop / "env/stage.env").exists(), "removed after the backup: stage is still not deployed from here")
        self.assertFalse((shop / ".generated/release/stage/deployments.json").exists(), "no deploy history")
        # A deploy's own file is never touched, and setup's refusal is passed on with nothing written.
        (shop / "env/stage.env").write_text("DOMAIN=deployed.example\n")
        again = self.run_script("backup-projects", "--files", "shop", "stage")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual((shop / "env/stage.env").read_text(), "DOMAIN=deployed.example\n")
        (shop / "env/stage.env").unlink()
        (shop / "env/stage.env.example").write_text("REFUSE=1\n")
        refused = self.run_script("backup-projects", "--files", "shop", "stage")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("env/stage.env cannot be written from its example: env/stage.env.example sets DEPLOY_PATH",
                      refused.stdout + refused.stderr)
        self.assertFalse((shop / "env/stage.env").exists())

    def test_the_nightly_files_backup_takes_a_files_target_before_its_first_deploy(self):
        """A files target whose database the nightly backup already takes (never deployed from here: no env/stage.env)
        gets its files backed up every night too, from its example, instead of "no BACKUP_FILE_PATHS ...; skipped"."""
        shop = self.files_target_fixture()
        setup = Path(os.environ["SETUP_DIRECTORY"])
        (setup / "docker/project_attempts.py").write_text(self.SETUP_ATTEMPTS)
        (setup / "docker/project_pipeline.py").write_text(self.SETUP_PIPELINE)
        (shop / "env/stage.env").unlink()
        (shop / "env/stage.env.example").write_text("BACKUP_FILE_PATHS=img/cms/\n")
        result = self.run_script("backup-projects", "--files")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("files-backup ENV=stage", self.make_log.read_text())
        self.assertNotIn("shop: no BACKUP_FILE_PATHS of a deployed environment; skipped", result.stdout)
        self.assertFalse((shop / "env/stage.env").exists(), "still not deployed from here")
        (shop / "env/stage.env.example").unlink()
        skipped = self.run_script("backup-projects", "--files")
        self.assertIn("no BACKUP_FILE_PATHS of a deployed environment; skipped", skipped.stdout, "no example: as before")

    def test_a_files_targets_files_need_setup_7_whose_code_root_is_deploy_path(self):
        """setup before 7.0.0 used DEPLOY_PATH/app/<env>/public for a files target; from 7.0.0 DEPLOY_PATH is the code root.
        With an older setup a files target's files backup is refused (and --check says why); a Docker one is not."""
        shop = self.files_target_fixture()
        setup = Path(os.environ["SETUP_DIRECTORY"])
        (setup / "VERSION").write_text("6.0.0\n")
        check = self.run_script("backup-projects", "--check", "--files", "shop", "stage")
        self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
        self.assertIn("setup 6.0.0 would use DEPLOY_PATH/app/stage/public instead; update setup to 7.0.0", check.stderr)
        refused = self.run_script("backup-projects", "--files", "shop", "stage")
        self.assertNotEqual(refused.returncode, 0)
        self.assertNotIn("files-backup", self.make_log.read_text() if self.make_log.exists() else "")
        (setup / "VERSION").write_text("7.0.0\n")
        done = self.run_script("backup-projects", "--files", "shop", "stage")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("files-backup ENV=stage", self.make_log.read_text())

    def test_a_files_backup_without_the_example_is_refused_with_why(self):
        """Without env/stage.env.example nothing can be written: refused before anything runs, saying what is missing
        (and, when origin has the example on a newer commit, that the build root is not moved for a backup)."""
        shop = self.files_target_fixture()
        self.assertEqual(self.store().returncode, 0)
        (shop / "env/stage.env").unlink()
        (shop / "env/stage.env.example").unlink()
        refused = self.run_script("backup-projects", "--files", "shop", "stage")
        self.assertIn("its environment repository has no env/stage.env.example either: the project must add it before its "
                      "first deploy", refused.stderr)
        self.assertFalse(list((shop / ".generated/backups").glob("files-*")) if (shop / ".generated/backups").is_dir() else [])
        check = self.run_script("backup-projects", "--check", "shop", "stage")
        self.assertNotIn("not deployed", check.stdout + check.stderr, "its database is still backed up (stored settings)")
        # origin has the example on a newer commit than the checkout: said, and the build root is not moved.
        shutil.rmtree(shop / ".git")
        git = lambda *arguments: subprocess.run(["git", "-C", str(shop), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                                 *arguments], check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q", "-b", "main")
        git("add", "env/common.env")
        git("commit", "-q", "-m", "checked out")
        checked_out = git("rev-parse", "HEAD")
        (shop / "env/stage.env.example").write_text("DOMAIN=stage.example\n")
        git("add", "env/stage.env.example")
        git("commit", "-q", "-m", "newer")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git("reset", "-q", "--hard", checked_out)
        refused = self.run_script("backup-projects", "--files", "shop", "stage")
        self.assertIn("env/stage.env.example is only on origin/main, newer than the build root's checkout, which a backup "
                      "does not move", refused.stderr)
        self.assertEqual(git("rev-parse", "HEAD"), checked_out)

    def test_a_files_targets_database_is_dumped_on_the_target_with_setups_registry_passes(self):
        shop = self.files_target_fixture()
        backups = shop / ".generated/backups"
        self.assertEqual(self.store().returncode, 0)
        check = self.run_script("backup-projects", "--check")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("database: shop_live as shop@127.0.0.1:3306, dumped on deploy@client.example over ssh", check.stdout)
        self.assertNotIn("secret", check.stdout)
        result = self.run_script("backup-projects")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        made = backups / "worker-stage-20261009T013000Z.sql.gz"
        dump = gzip.decompress(made.read_bytes()).decode()
        # setup's passes: the data of every table but the skip ones (gzipped there), then their structure (rewritten here).
        self.assertIn("INSERT INTO `t` VALUES (1);", dump)
        self.assertIn("CREATE TABLE IF NOT EXISTS `ps_log`", dump)
        self.assertEqual(dump.count("-- Dump completed"), 2)
        calls = [call for call in self.client_log.read_text().splitlines() if not call.startswith("options")]
        self.assertIn("mysql --defaults-extra-file=/dev/stdin --connect-timeout=15 --batch --skip-column-names "
                      "--database=shop_live", calls[0])
        self.assertIn("--set-gtid-purged=OFF --column-statistics=0 --single-transaction --quick --hex-blob --routines --events "
                      "--triggers --no-tablespaces shop_live --ignore-table=shop_live.ps_log", calls[1])
        self.assertIn("--no-data --skip-add-drop-table ps_log", calls[2])
        self.assertTrue(all(call.split()[1] == "--defaults-extra-file=/dev/stdin" for call in calls))
        self.assertIn("options password=\"s3cret \\\"pass\\\\word#1\"", self.client_log.read_text(),
                      "the password reaches the client in its option file, quoted")
        self.assertNotIn(PASSWORD, self.ssh_log.read_text() + "\n".join(calls),
                         "never an argument there")
        self.assertIn("deploy@client.example", self.ssh_log.read_text())
        seen = json.loads((self.root / "seen").read_text())
        self.assertEqual(seen, {"database": "shop_live", "extra": "", "schema": "app/database/schema", "profile": "prestashop"},
                         "setup's passes read the project's settings, DATABASE_NAME only")
        self.assertIn("Warning: 1 tables are not in the table registry (ps16_old)", result.stdout)
        self.assertNotIn(PASSWORD, result.stdout + result.stderr)
        # The full backup: every table's data, no setup passes.
        full = self.run_script("backup-projects", "--full", "shop", "stage")
        self.assertEqual(full.returncode, 0, full.stdout + full.stderr)
        self.assertNotIn("--ignore-table", [call for call in self.client_log.read_text().splitlines()
                                            if not call.startswith("options")][-1])
        self.assertTrue((backups / "full-stage-20261009T013000Z.sql.gz").is_file())
        # A failed dump (the password changed on the target): nothing published, the old backups kept, no temporary file.
        self.store("wrong")
        os.environ["SETUP_SERVER_BACKUP_TIME"] = "20261010T013000"
        failed = self.run_script("backup-projects", "--full", "shop", "stage")
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("backup failed (the dump on the target failed (exit 2): mysqldump: Got error: 1045: Access denied",
                      failed.stderr)
        self.assertEqual(sorted(path.name for path in backups.iterdir() if not path.name.startswith(".lock")),
                         ["full-stage-20261009T013000Z.sql.gz", "worker-stage-20261009T013000Z.sql.gz"])
        # Stored settings declare the environment before its first deploy (no env/stage.env yet).
        (shop / "env/stage.env").unlink()
        self.assertIn("would back up shop stage", self.run_script("backup-projects", "--check").stdout)

    def test_a_mariadb_mysqldump_gets_no_mysql_only_options(self):
        shop = self.files_target_fixture()
        self.stub("mysqldump", MARIADB_MYSQLDUMP_STUB)
        self.assertEqual(self.store().returncode, 0)
        result = self.run_script("backup-projects")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        dump = gzip.decompress((shop / ".generated/backups/worker-stage-20261009T013000Z.sql.gz").read_bytes()).decode()
        self.assertIn("INSERT INTO `t` VALUES (1);", dump)
        self.assertIn("mysqldump --defaults-extra-file=/dev/stdin --single-transaction", self.client_log.read_text())

    def test_a_setup_without_make_files_backup_is_named_and_nothing_runs(self):
        self.setup_checkout(files=False)
        shop = self.project("shop", "prod")
        (shop / "env/common.env").write_text("BACKUP_FILE_PATHS=modules/*/translations/\n")
        check = self.run_script("backup-projects", "--check", "--files")
        self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
        self.assertIn("setup has no make files-backup; update it", check.stderr)
        result = self.run_script("backup-projects", "--files")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("shop prod: setup has no make files-backup", result.stderr)
        self.assertFalse(self.make_log.exists())


class BackupPolicyTest(BackupFixture):
    """How often the timers back up each series of a project environment: backup-policy.conf, --set."""

    def policy(self, text):
        path = self.root / "etc/backup-policy.conf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def backup(self, directory, name):
        backups = directory / ".generated/backups"
        backups.mkdir(parents=True, exist_ok=True)
        (backups / name).write_text("old")
        return backups

    def made(self, *files):
        """The backups of this run (SETUP_SERVER_BACKUP_TIME) under the projects."""
        return sorted(f"{path.parents[3].name}/{path.name}" for path in self.projects.glob("*/app/.generated/backups/*")
                      if "20261009T013000Z" in path.name)

    def test_the_nightly_run_follows_each_environments_policy_and_makes_the_daily_fulls(self):
        for name in ("alpha", "beta", "gamma", "delta", "epsilon"):
            self.project(name, "prod")
        # delta's newest DB short backup is 3 days old (weekly: not due), epsilon's 7 days (due).
        self.backup(self.projects / "delta/app", "worker-prod-20261006T013000Z.sql.gz")
        self.backup(self.projects / "epsilon/app", "worker-prod-20261002T013000Z.sql.gz")
        # A fresh one does not count for the due rule.
        self.backup(self.projects / "epsilon/app", "fresh-prod-20261008T120000Z.sql.gz")
        self.policy("# notes\nbeta prod db-short=off db-full=daily\ngamma prod db-short=off db-full=off files=off  # archived\n"
                    "delta prod db-short=weekly\nepsilon prod db-short=weekly bogus=1 db-full=yearly\nremoved_project prod db-short=off\n")
        check = self.run_script("backup-projects", "--check")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("==> beta prod: skipped: db-short off\n", check.stdout)
        self.assertIn("==> gamma prod: skipped: db-short off\n", check.stdout)
        self.assertIn("==> delta prod: not due: db-short weekly, newest 3 d ago\n", check.stdout)
        self.assertIn("would back up beta prod into", check.stdout)
        self.assertIn("full-prod-20261009T013000Z.sql.gz", check.stdout)
        self.assertFalse(self.make_log.exists(), "--check runs no backup")
        result = self.run_script("backup-projects")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.made(), ["alpha/worker-prod-20261009T013000Z.sql.gz", "beta/full-prod-20261009T013000Z.sql.gz",
                                       "epsilon/worker-prod-20261009T013000Z.sql.gz"])
        self.assertIn("full=1", [line for line in self.make_log.read_text().splitlines() if "/beta/" in line][0])
        self.assertIn("Backups: 3 ok, 0 failed", result.stdout)
        # Nothing due anywhere: said, and no failure.
        self.policy("alpha prod db-short=off\nbeta prod db-short=off\ngamma prod db-short=off\ndelta prod db-short=off\nepsilon prod db-short=off\n")
        none = self.run_script("backup-projects")
        self.assertEqual(none.returncode, 0, none.stdout + none.stderr)
        self.assertIn("Nothing to back up in this run", none.stdout)

    def test_the_full_series_of_db_full_daily_keeps_seven_daily_and_four_weekly(self):
        beta = self.project("beta", "prod")
        alpha = self.project("alpha", "prod")
        for directory in (alpha, beta):
            for n in range(1, 41):
                self.backup(directory, f"full-prod-{datetime(2026, 10, 9) - timedelta(days=n):%Y%m%d}T013000Z.sql.gz")
        self.policy("beta prod db-short=off db-full=daily\n")
        check = self.run_script("backup-projects", "--check")
        self.assertIn("would delete 30:", check.stdout)
        result = self.run_script("backup-projects")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(list((beta / ".generated/backups").glob("full-prod-*"))), 11)
        self.assertEqual(len(list((alpha / ".generated/backups").glob("full-prod-*"))), 40, "the nightly run makes no weekly full")
        # "Backup now" of a full one keeps the series' rotation; the default keeps the newest 2.
        os.environ["SETUP_SERVER_BACKUP_TIME"] = "20261009T150000"
        self.assertEqual(self.run_script("backup-projects", "--full", "beta", "prod").returncode, 0)
        self.assertEqual(len(list((beta / ".generated/backups").glob("full-prod-*"))), 11)
        self.assertEqual(self.run_script("backup-projects", "--full", "alpha", "prod").returncode, 0)
        self.assertEqual(len(list((alpha / ".generated/backups").glob("full-prod-*"))), 2)

    def test_the_weekly_run_backs_up_weekly_fulls_and_monthly_ones_when_due(self):
        for name in ("alpha", "beta", "gamma", "delta", "epsilon"):
            self.project(name, "prod")
        self.backup(self.projects / "alpha/app", "full-prod-20261008T013000Z.sql.gz")  # weekly: every weekly run
        self.backup(self.projects / "delta/app", "full-prod-20260929T013000Z.sql.gz")  # 10 days: not due
        self.backup(self.projects / "epsilon/app", "full-prod-20260909T013000Z.sql.gz")  # 30 days: due
        self.policy("beta prod db-full=daily\ngamma prod db-full=off\ndelta prod db-full=monthly\nepsilon prod db-full=monthly\n")
        result = self.run_script("backup-projects", "--full")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("==> beta prod: skipped: db-full daily (the nightly run makes it)\n", result.stdout)
        self.assertIn("==> gamma prod: skipped: db-full off\n", result.stdout)
        self.assertIn("==> delta prod: not due: db-full monthly, newest 10 d ago\n", result.stdout)
        self.assertEqual(self.made(), ["alpha/full-prod-20261009T013000Z.sql.gz", "epsilon/full-prod-20261009T013000Z.sql.gz"])

    def test_the_files_run_follows_the_files_policy(self):
        self.setup_checkout()
        for name in ("alpha", "beta", "gamma"):
            (self.project(name, "prod") / "env/common.env").write_text("BACKUP_FILE_PATHS=modules/*/translations/\n")
        self.backup(self.projects / "beta/app", "files-prod-20261007T013000Z.tar.gz")  # 2 days: not due
        self.policy("beta prod files=weekly\ngamma prod files=off\n")
        result = self.run_script("backup-projects", "--files")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("==> beta prod: not due: files weekly, newest 2 d ago\n", result.stdout)
        self.assertIn("==> gamma prod: skipped: files off\n", result.stdout)
        self.assertEqual(self.made(), ["alpha/files-prod-20261009T013000Z.tar.gz"])

    def test_backup_now_and_fresh_backups_ignore_the_policy(self):
        self.project("gamma", "prod")
        self.policy("gamma prod db-short=off db-full=off files=off\n")
        # The fresh one first: a registry backup younger than 30 minutes would be handed out instead.
        self.assertEqual(self.run_script("backup-projects", "--fresh", "gamma", "prod").returncode, 0)
        self.assertEqual(self.run_script("backup-projects", "gamma", "prod").returncode, 0)
        self.assertEqual(self.run_script("backup-projects", "--full", "gamma").returncode, 0)
        self.assertEqual(self.made(), ["gamma/fresh-prod-20261009T013000Z.sql.gz", "gamma/full-prod-20261009T013000Z.sql.gz",
                                       "gamma/worker-prod-20261009T013000Z.sql.gz"])

    def test_set_merges_writes_atomically_and_keeps_the_other_lines(self):
        alpha = self.project("alpha", "prod")
        self.project("beta", "stage", "prod")
        path = self.policy("# my notes\nbeta prod db-short=off db-full=daily  # DB full only\nremoved_project prod db-short=off\n")
        check = self.run_script("backup-projects", "--set", "alpha", "prod", "db-short=off", "db-full=daily", "--check")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertEqual(check.stdout, "alpha prod: db-short daily → off, db-full weekly → daily\n")
        self.assertEqual(path.read_text(), "# my notes\nbeta prod db-short=off db-full=daily  # DB full only\nremoved_project prod db-short=off\n")
        result = self.run_script("backup-projects", "--set", "alpha", "prod", "db-short=off", "db-full=daily")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, f"alpha prod: db-short daily → off, db-full weekly → daily\n    written to {path}\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(sorted(item.name for item in path.parent.iterdir()), [".backup-policy.conf.lock", "backup-policy.conf"],
                         "no temporary file is left")
        # Series not given keep their value; SERIES=default drops back to the default; a default line goes.
        self.assertEqual(self.run_script("backup-projects", "--set", "alpha", "prod", "files=weekly").returncode, 0)
        self.assertEqual(self.run_script("backup-projects", "--set", "beta", "prod", "db-short=default").returncode, 0)
        self.assertEqual(path.read_text(), "# my notes\nbeta prod db-full=daily  # DB full only\nremoved_project prod db-short=off\n"
                                           "alpha prod db-short=off db-full=daily files=weekly\n")
        again = self.run_script("backup-projects", "--set", "alpha", "prod", "db-short=off")
        self.assertEqual(again.stdout, "alpha prod: no change\n")
        self.assertEqual(self.run_script("backup-projects", "--set", "beta", "prod", "db-full=weekly").returncode, 0)
        self.assertEqual(path.read_text(), "# my notes\nremoved_project prod db-short=off\nalpha prod db-short=off db-full=daily files=weekly\n")
        # An environment of the project's STAGE_ENVIRONMENTS or with a target file of its own.
        (alpha / "env/common.env").write_text('STAGE_ENVIRONMENTS="demo"\n')
        (self.projects / "alpha/target.preview.env").write_text("DEPLOY_CONTEXT=default\n")
        for environment in ("demo", "preview"):
            with self.subTest(environment=environment):
                self.assertEqual(self.run_script("backup-projects", "--set", "alpha", environment, "db-short=weekly").returncode, 0)
        # A new file starts with its header.
        path.unlink()
        self.assertEqual(self.run_script("backup-projects", "--set", "beta", "stage", "db-full=off").returncode, 0)
        self.assertEqual(path.read_text().splitlines(),
                         ["# bin/backup-projects --set: how often each series of a project environment is backed up "
                          "(README: DB backups).", "beta stage db-full=off"])

    def test_set_refuses_unknown_projects_environments_and_bad_items(self):
        self.project("alpha", "prod")
        for arguments, code, message in ((["missing", "prod", "db-short=off"], 65, "No build root"),
                                         (["alpha", "demo", "db-short=off"], 65, "alpha has no environment demo"),
                                         (["alpha", "local", "db-short=off"], 65, "alpha has no environment local"),
                                         (["Bad.Name", "prod", "db-short=off"], 65, "NAME must be"),
                                         (["alpha", "prod", "db-short=monthly"], 64, "db-short=daily|weekly|off|default"),
                                         (["alpha", "prod", "bogus=daily"], 64, "SERIES=FREQUENCY"),
                                         (["alpha", "prod", "db=off"], 64, "SERIES=FREQUENCY"),
                                         (["alpha", "prod", "full=daily"], 64, "SERIES=FREQUENCY"),
                                         (["alpha", "prod", "db-short"], 64, "SERIES=FREQUENCY"),
                                         (["alpha", "prod"], 64, "Usage"),
                                         (["alpha", "prod", "db-short=off", "--full"], 64, "Usage")):
            with self.subTest(arguments=arguments):
                result = self.run_script("backup-projects", "--set", *arguments)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                self.assertIn(message, result.stderr)
        self.assertFalse((self.root / "etc/backup-policy.conf").exists())
        if os.getuid() != 0:
            # Without a test configuration directory it writes the real root-owned file: only as root.
            env = {key: value for key, value in os.environ.items() if key != "SETUP_SERVER_CONFIG"}
            refused = subprocess.run([str(ROOT / "bin/backup-projects"), "--set", "alpha", "prod", "db-short=off"], capture_output=True,
                                     text=True, timeout=60, env={**env, "SETUP_SERVER_ROOT": str(self.root / "srv")})
            self.assertEqual(refused.returncode, 77, refused.stdout + refused.stderr)
            self.assertIn("Run as root", refused.stderr)

    def test_the_shared_reader_takes_the_defaults_for_what_a_line_does_not_set(self):
        module = load_backup_projects()
        config = self.root / "etc"
        self.assertEqual(module.backup_policy(config, "alpha", "prod"), {"db-short": "daily", "db-full": "weekly", "files": "daily"})
        self.policy("alpha prod db-short=off db-full=monthly files=hourly full=daily # db-short=weekly\nalpha prodx db-short=weekly\nalpha\n")
        self.assertEqual(module.backup_policy(config, "alpha", "prod"), {"db-short": "off", "db-full": "monthly", "files": "daily"})
        self.assertEqual(module.backup_policy(config, "alpha", "stage"), module.BACKUP_DEFAULT)


class InstallBackupsTest(ScriptTest):
    def setUp(self):
        super().setUp()
        os.environ["SETUP_SERVER_SYSTEMD"] = str(self.root / "systemd")
        os.environ["SETUP_SERVER_SBIN"] = str(self.root / "sbin")
        os.environ["SETUP_SERVER_SUDOERS"] = str(self.root / "sudoers.d")
        for key in ("SETUP_SERVER_SYSTEMD", "SETUP_SERVER_SBIN", "SETUP_SERVER_SUDOERS"):
            self.addCleanup(os.environ.pop, key)

    def test_check_shows_the_units_and_changes_nothing(self):
        result = self.run_script("install-backups", "--check", "--at", "02:15")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OnCalendar=*-*-* 02:15:00", result.stdout)
        self.assertIn("Persistent=true", result.stdout)
        self.assertIn(f"would write {self.root}/systemd/setup-server-backup.timer", result.stdout)
        self.assertIn(f"ExecStart={self.root}/sbin/setup-server-backup-remote drain", result.stdout)
        self.assertIn(f"PathChanged={self.root}/srv/backup-transfers/wake", result.stdout)
        self.assertIn("would enable setup-server-backup-remote.timer and setup-server-backup-remote.path", result.stdout)
        self.assertIn(f"setup-test-account-missing ALL=(root) NOPASSWD: {self.root}/sbin/setup-server-backup",
                      result.stdout)
        for name in ("systemd", "sbin", "sudoers.d", "srv"):
            self.assertFalse((self.root / name).exists(), "--check changes nothing")

    def test_the_sudo_rule_allows_only_the_backup_now_form(self):
        rule = f"setup-test-account-missing ALL=(root) NOPASSWD: {self.root}/sbin/setup-server-backup "
        projects = f"{self.root}/srv/projects/"
        # sudo 1.9.10+ matches the arguments with a regular expression: optionally --full, the build root,
        # optionally stage/prod.
        self.stub("sudo", 'echo "Sudo version 1.9.15p5"\n')
        exact = self.run_script("install-backups", "--check")
        self.assertIn(rule + f"^(--full )?{projects}[a-z0-9][a-z0-9_-]*( [a-z][a-z0-9]*)?$\n", exact.stdout)
        # Older sudo (Ubuntu 22.04: 1.9.9) has only wildcards: the first argument must be a build root (or
        # --full and then a build root), the command refuses anything else after it.
        self.stub("sudo", 'echo "Sudo version 1.9.9"\n')
        wildcard = self.run_script("install-backups", "--check")
        self.assertIn(rule + f"{projects}[a-z0-9]*, {self.root}/sbin/setup-server-backup --full {projects}[a-z0-9]*\n",
                      wildcard.stdout)

    def test_the_weekly_full_timer_runs_the_full_backup_and_keeps_its_day(self):
        result = self.run_script("install-backups", "--check", "--full-at", "Sat 05:15")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"ExecStart={self.root}/sbin/setup-server-backup --full\n", result.stdout)
        self.assertIn("OnCalendar=Sat *-*-* 05:15:00", result.stdout)
        self.assertIn("would enable setup-server-backup.timer, setup-server-backup-full.timer and "
                      "setup-server-backup-files.timer", result.stdout)
        default = self.run_script("install-backups", "--check")
        self.assertIn("OnCalendar=Sun *-*-* 04:30:00", default.stdout)
        # A rerun without --full-at keeps the installed day and time.
        (self.root / "systemd").mkdir()
        (self.root / "systemd/setup-server-backup-full.timer").write_text("[Timer]\nOnCalendar=Wed *-*-* 01:05:00\n")
        self.assertIn("OnCalendar=Wed *-*-* 01:05:00", self.run_script("install-backups", "--check").stdout)
        for bad in ("Sunday 04:30", "Sun 4:30", "04:30", "Sun 04:30; rm"):
            with self.subTest(bad=bad):
                self.assertEqual(self.run_script("install-backups", "--check", "--full-at", bad).returncode, 64)

    def test_the_files_timer_runs_the_files_backup_at_the_nightly_time_unless_told_otherwise(self):
        result = self.run_script("install-backups", "--check", "--at", "02:15")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"ExecStart={self.root}/sbin/setup-server-backup --files\n", result.stdout)
        files_timer = result.stdout.split("setup-server-backup-files.timer")[1]
        self.assertIn("OnCalendar=*-*-* 02:15:00", files_timer, "by default with the nightly database backup")
        self.assertIn("Tonight's files run:", result.stdout)
        own = self.run_script("install-backups", "--check", "--files-at", "23:40")
        self.assertIn("OnCalendar=*-*-* 23:40:00", own.stdout.split("setup-server-backup-files.timer")[1])
        # A rerun without --files-at keeps the installed time.
        (self.root / "systemd").mkdir()
        (self.root / "systemd/setup-server-backup-files.timer").write_text("[Timer]\nOnCalendar=*-*-* 01:05:00\n")
        kept = self.run_script("install-backups", "--check")
        self.assertIn("OnCalendar=*-*-* 01:05:00", kept.stdout.split("setup-server-backup-files.timer")[1])
        for bad in ("1:05", "24:00", "01:05; rm"):
            with self.subTest(bad=bad):
                self.assertEqual(self.run_script("install-backups", "--check", "--files-at", bad).returncode, 64)

    def test_a_rerun_keeps_the_installed_time_and_refresh_only_touches_an_installed_copy(self):
        (self.root / "systemd").mkdir()
        (self.root / "systemd/setup-server-backup.timer").write_text("[Timer]\nOnCalendar=*-*-* 02:15:00\n")
        result = self.run_script("install-backups", "--check")
        self.assertIn("OnCalendar=*-*-* 02:15:00", result.stdout)
        refresh = self.run_script("install-backups", "--check", "--refresh")
        self.assertEqual(refresh.returncode, 0, refresh.stdout + refresh.stderr)
        self.assertIn("is not installed; nothing to refresh", refresh.stdout)

    def test_installing_needs_root_and_a_valid_time(self):
        if os.getuid() != 0:
            self.assertEqual(self.run_script("install-backups").returncode, 77)
        self.assertEqual(self.run_script("install-backups", "--check", "--at", "25:00").returncode, 64)


@unittest.skipUnless(UBUNTU, "Set SETUP_SERVER_UBUNTU_IMAGE (e.g. ubuntu:22.04) to check on a real Ubuntu")
class RealUbuntuBackupTest(unittest.TestCase):
    def test_installed_units_verify_and_the_runner_account_backs_up_one_project_through_sudo(self):
        # The stubs travel inside the script: Docker Desktop shares no temporary directories.
        script = """set -eu
mkdir -p /stubs
cat > /stubs/make <<'STUB'
#!/bin/sh""" + MAKE_STUB + """STUB
printf '#!/bin/sh\\nexit 0\\n' > /stubs/systemctl
printf '#!/bin/sh\\necho true\\n' > /stubs/docker
chmod +x /stubs/make /stubs/systemctl /stubs/docker
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null && apt-get install -y -qq systemd sudo python3 make >/dev/null
useradd --system --create-home --home-dir /srv/setup-server --shell /bin/bash setup
# systemctl is a stub (no systemd in the container); the units are verified below.
PATH=/stubs:$PATH /setup-server/bin/install-backups
echo REINSTALL
PATH=/stubs:$PATH /setup-server/bin/install-backups
# verify only warns (exit 0) about a bad setting: any output is a finding.
systemd-analyze verify /etc/systemd/system/setup-server-backup*.{service,timer,path} >/tmp/verify.log 2>&1 || true
cat /tmp/verify.log; [ ! -s /tmp/verify.log ]
echo UNITS_VERIFIED
visudo -cf /etc/sudoers.d/setup-server-backup && echo SUDOERS_VALID
# What the rule lets the runner account start (sudo -l: allowed or not, nothing runs).
build_root=/srv/setup-server/projects/alpha_shop
for arguments in "$build_root" "$build_root prod" "--full $build_root" "--full $build_root prod" "" "--check" "/etc" \\
        "--job alpha_shop prod" "/srv/setup-server/projects/../../etc" "$build_root --check" "--fresh $build_root" \\
        "--full --check"; do
    if sudo -u setup sudo -n -l /usr/local/sbin/setup-server-backup $arguments >/dev/null 2>&1; then
        echo "SUDO ALLOWED [$arguments]"
    else
        echo "SUDO REFUSED [$arguments]"
    fi
done
grep -q ' \\^' /etc/sudoers.d/setup-server-backup && echo SUDO_REGEX
cp /stubs/make /stubs/docker /usr/local/bin/
app=/srv/setup-server/projects/alpha_shop/app
mkdir -p $app/env && touch $app/Makefile $app/env/prod.env && chown -R setup:setup /srv/setup-server/projects
cd /srv/setup-server
# The "backup now" pipeline step, as the runner account with Bitbucket's DOCKER_HOST.
sudo -u setup env DOCKER_HOST=tcp://localhost:2375 sh -c \\
    'unset DOCKER_HOST; BUILD_ROOT=/srv/setup-server/projects/alpha_shop; sudo -n /usr/local/sbin/setup-server-backup "$BUILD_ROOT"'
stat -c '%U %a %n' $app/.generated/backups/worker-prod-*.sql.gz
zcat $app/.generated/backups/worker-prod-*.sql.gz
/usr/local/sbin/setup-server-backup --check
"""
        result = subprocess.run([*DOCKER_RUN, "-v", f"{ROOT}:/setup-server:ro", UBUNTU, "bash", "-c", script], capture_output=True, text=True, timeout=900)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        first, _, second = result.stdout.partition("\nREINSTALL\n")
        written = [line.removeprefix("==> wrote ") for line in first.splitlines() if line.startswith("==> wrote ")]
        unchanged = [line.removeprefix("==> ").removesuffix(": unchanged") for line in second.splitlines()
                     if line.startswith("==> ") and line.endswith(": unchanged")]
        for suffix in ("", "-full", "-files"):
            for kind in ("service", "timer"):
                self.assertIn(f"/etc/systemd/system/setup-server-backup{suffix}.{kind}", written)
        self.assertNotIn("==> wrote ", second)
        self.assertCountEqual(unchanged, written, "a second install changes nothing")
        self.assertIn("UNITS_VERIFIED", output)
        self.assertIn("SUDOERS_VALID", output)
        build_root = "/srv/setup-server/projects/alpha_shop"
        for arguments in (build_root, f"{build_root} prod", f"--full {build_root}", f"--full {build_root} prod"):
            self.assertIn(f"SUDO ALLOWED [{arguments}]", result.stdout)
        refused = ["", "--check", "/etc", "--job alpha_shop prod", "/srv/setup-server/projects/../../etc",
                   f"--fresh {build_root}", "--full --check"]
        if "SUDO_REGEX" in result.stdout:  # sudo 1.9.10+: nothing after the build root but stage or prod
            refused.append(f"{build_root} --check")
        for arguments in refused:
            self.assertIn(f"SUDO REFUSED [{arguments}]", result.stdout)
        self.assertRegex(result.stdout, r"setup 600 /srv/setup-server/projects/alpha_shop/app/\.generated/backups/worker-prod-")
        self.assertIn("prod secret= setup=/srv/setup-server/setup", result.stdout)
        self.assertIn("Backups: 1 ok, 0 failed", result.stdout)
        self.assertIn("secrets: from alpha_shop-prod-secrets (running)", result.stdout)


if __name__ == "__main__":
    unittest.main()
