"""The web UI (bin/web-ui), its installer (bin/install-ui) and the read-only status helper (bin/server-status).

The UI runs for real on 127.0.0.1 over a temporary worker tree. sudo is a stub that records every argv and
stdin and runs the real status helper behind it (as this user, with docker, systemctl and journalctl
stubbed); Bitbucket is a fake API on 127.0.0.1. No root, no network.
"""

import hermetic  # noqa: F401  first: no test touches the installed server (tests/hermetic.py)
import atexit
import base64
import contextlib
import io
from pathlib import Path
from urllib.parse import quote
import getpass
import gzip
import hashlib
import html
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest.mock import patch
from urllib.parse import urlencode

from test_metrics import WorkerTree, entry
from test_scripts import DIALOG, GITHUB_PAGE as GITHUB_DIALOG, ROOT, ScriptTest

PASSWORD = "correct-horse-battery-staple"
PROJECT_TOKEN = "project-token-ABCdef0123456789"
GENERAL_TOKEN = "general-token-XYZxyz9876543210"
SECRET = "ATOAfake_secret-VALUE_9"  # the OAuthClientSecret of test_scripts.DIALOG
ROOT_COMMANDS = ("add-project", "remove-project", "install-backups", "install-metrics", "install-runner", "install-ssh",
                 "add-backup-key", "backup-import", "backup-projects", "backup-remote", "move-bitbucket-ssh", "prepare-host", "server-status", "server-unit",
                 "test-session", "tool-access", "update-setup")


# Every in-process copy of the UI gets its own temporary tree (hermetic.HERMETIC); nothing of hermetic.INSTALLED may be
# touched by any test (tests/hermetic.py, HermeticStateTest).
from hermetic import HERMETIC as HERMETIC_ROOT, touches_installed  # noqa: E402


def fixture_patch():
    """A patch of the specs (tests/fixtures/test_session_project.py), which stage refuses all the same."""
    sys.path.insert(0, str(ROOT / "tests/fixtures"))
    import test_session_project
    return test_session_project.FIX_PATCH
HERMETIC = HERMETIC_ROOT / "web-ui"
HERMETIC_PATHS = {"STATE_DIRECTORY": HERMETIC / "state", "SETUP_SERVER_ROOT": HERMETIC / "root",
                  "SETUP_SERVER_LIBRARY": HERMETIC / "lib"}


def load_web_ui():
    """bin/web-ui as a module, its paths in HERMETIC whatever this process's environment says."""
    loader = importlib.machinery.SourceFileLoader("web_ui", str(ROOT / "bin/web-ui"))
    spec = importlib.util.spec_from_loader("web_ui", loader)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, {name: str(path) for name, path in HERMETIC_PATHS.items()}):
        loader.exec_module(module)
    return module


# A cheap hash for the tests (the installer uses 600 000 iterations).
PASSWORD_HASH = load_web_ui().password_hash(PASSWORD, iterations=10000)

# sudo: records argv and stdin, then drops its own options. The status, test-session and backup-remote helpers run for real. Every other
# command answers with "stub ran: <argv>", echoes its stdin (the worst a command could do) and exits with
# the code in $STUB_DIR/exit (after $STUB_DIR/message on stderr, a refusal's words); with $STUB_DIR/sleep a run (not a
# --check) takes that long.
SUDO_STUB = r'''
echo "$*" >> "$STUB_DIR/sudo.calls"
while [ $# -gt 0 ]; do case "$1" in -u) shift 2;; -*) shift;; *) break;; esac; done
case "$1" in
  */backup-remote) shift; exec "${SERVER_STATUS%/*}/backup-remote" "$@";;
  */server-status) shift; exec "$SERVER_STATUS" "$@";;
  */test-session) shift; SETUP_SERVER_PROC="$TS_PROC" SETUP_SERVER_PATH="$TS_PATH" SETUP_SERVER_DISK_FREE_MB=100000 exec "$TEST_SESSION" "$@";;
esac
input=$(cat)
printf '%s\n----\n' "$input" >> "$STUB_DIR/sudo.stdin"
echo "stub ran: $*"
printf '%s\n' "$input"
case " $* " in *" --check "*) ;; *) [ ! -f "$STUB_DIR/sleep" ] || sleep "$(cat "$STUB_DIR/sleep")";; esac
[ ! -f "$STUB_DIR/message" ] || cat "$STUB_DIR/message" >&2
exit "$(cat "$STUB_DIR/exit" 2>/dev/null || echo 0)"
'''
# Docker: the project containers of the default context (compose label, name, state, status).
DOCKER_STUB = r'''
echo "$*" >> "$STUB_DIR/docker.calls"
case "$1 $2" in
  "network ls") cat "$STUB_DIR/networks.ls" 2>/dev/null; exit 0;;
  "network inspect") cat "$STUB_DIR/networks.inspect" 2>/dev/null; exit 0;;
esac
case "$1" in info) echo /; exit 0;; version) echo 29.0.0; exit 0;; rm|image|compose|network) exit 0;; esac
case "$1 $2" in "ps -aq") exit 0;; esac
case " $* " in *" logs "*) for last; do :; done; echo "2026-10-12T00:00:01Z first line of $last"
  echo "2026-10-12T00:00:02Z second line of $last" >&2; exit 0;; esac
printf 'alpha-prod\talpha-prod-secrets\trunning\tUp 3 hours\n'
printf 'alpha-prod\talpha-prod-php-fpm\trunning\tUp 3 hours (healthy)\n'
printf 'alpha-prod\talpha-prod-cron\texited\tExited (1) 2 minutes ago\n'
printf 'other-prod\tother-prod-web\trunning\tUp 1 day\n'
'''
SYSTEMCTL_STUB = r'''
echo "$*" >> "$STUB_DIR/systemctl.calls"
for unit; do
  case "$unit" in
    setup-server-runner.service) printf 'Id=%s\nLoadState=loaded\nActiveState=active\nSubState=running\nActiveEnterTimestamp=Sun 2026-10-11 10:00:00 UTC\n\n' "$unit";;
    setup-server-backup.timer) printf 'Id=%s\nLoadState=loaded\nActiveState=active\nLastTriggerUSec=Mon 2026-10-12 00:30:00 UTC\nNextElapseUSecRealtime=Tue 2026-10-13 00:30:00 UTC\n\n' "$unit";;
    setup-server-backup.service) printf 'Id=%s\nLoadState=loaded\nActiveState=inactive\nResult=exit-code\n\n' "$unit";;
    setup-server-github-runner@*) printf 'Id=%s\nLoadState=loaded\nActiveState=failed\nUnitFileState=enabled\nControlGroup=/system.slice/%s\n\n' "$unit" "$unit";;
    -*|show) ;;
    *) printf 'Id=%s\nLoadState=not-found\nActiveState=inactive\n\n' "$unit";;
  esac
done
'''
# The installed setup-server-metrics: --once prints an exposition.
METRICS_STUB = ('[ "$*" = --once ] || exit 64\n'
                'printf "# HELP setup_metrics_group_up Whether every part\\nsetup_metrics_group_up{group=\\"backups\\"} 1\\n'
                'setup_metrics_group_up{group=\\"runner\\"} 0\\nsetup_worker_backup_size_bytes{project=\\"alpha\\"} 4096\\n"\n')
JOURNALCTL_STUB = 'echo "$*" >> "$STUB_DIR/journalctl.calls"\nfor unit; do :; done\necho "2026-10-12T00:30:00+0000 host journal of ${unit#--unit=}"\n'


def files_archive(directory, environment, age, members):
    """A files backup as setup's make files-backup writes it: a tar.gz of code-tree paths, members without ./;
    members maps a path to bytes (a file), None (a directory) or a str (a symlink to it)."""
    import io
    import tarfile
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(time.time() - age))
    path = directory / f".generated/backups/files-{environment}-{stamp}Z.tar.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    moment = time.time() - age
    with tarfile.open(path, "w:gz") as archive:
        for name, content in sorted(members.items()):
            info = tarfile.TarInfo(name)
            info.mtime = int(moment)
            if content is None:
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            elif isinstance(content, str):
                info.type, info.linkname = tarfile.SYMTYPE, content
                archive.addfile(info)
            else:
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
    os.utime(path, (moment, moment))
    return path.name


class Worker(ScriptTest):
    """A worker tree with three build roots and the stubbed system commands."""

    def setUp(self):
        super().setUp()
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        os.environ["STUB_DIR"] = str(self.stubs)
        self.addCleanup(os.environ.pop, "STUB_DIR")
        self.stub("docker", DOCKER_STUB)
        self.stub("systemctl", SYSTEMCTL_STUB)
        self.stub("journalctl", JOURNALCTL_STUB)
        self.tree = WorkerTree(self.root / "srv")
        self.library = self.root / "lib"
        hour = 3600
        alpha = self.tree.project("alpha_shop", "prod")
        self.origin(alpha.parent / "app", "git@bitbucket.org:example-team/alpha_shop.git")
        (alpha / "env/common.env").write_text("PROJECT_NAME=alpha\n")
        (alpha / "env/prod.env").write_text("DOMAIN=alpha.example\nDATABASE_ROOT_PASSWORD=never-shown-password\n")
        (self.tree.projects / "alpha_shop/target.env").write_text(
            f"DEPLOY_CONTEXT=default\nDEPLOY_SSH=\nDEPLOY_PATH={self.tree.projects}/alpha_shop\nAPP_UID=1001\nAPP_GID=1001\n")
        for age, size in ((2 * hour, 4096), (26 * hour, 3000), (50 * hour, 2000)):
            stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(time.time() - age))
            self.tree.backup(alpha, f"worker-prod-{stamp}Z.sql.gz", age, size)
        self.tree.deployments(alpha, "prod", [entry("v1.1.0", "b" * 40, "2026-10-05T10:00:00+00:00"),
                                              entry("v1.0.0", "a" * 40, "2026-10-06T08:30:00+00:00", rollback=True)])
        beta = self.tree.project("beta_docker", "stage")
        self.origin(beta.parent / "app", "git@github.com:BigSant/beta_docker.git")
        (self.tree.projects / "beta_docker/target.stage.env").write_text(
            "DEPLOY_CONTEXT=setup-beta_docker-stage\nDEPLOY_SSH=deploy@shop.example\nDEPLOY_PATH=/home/deploy/shop\n")
        shop = self.tree.project("shop-two", "prod")
        self.origin(shop.parent / "app", "git@bitbucket.org:example-team/moved_repo.git")
        # A registered GitHub runner as GitHub writes it (.runner: JSON with a byte order mark), running a job now.
        runner = self.tree.root / "github-runner/bigsant"
        (runner / "bin.2.338.2").mkdir(parents=True)
        (runner / "bin").symlink_to(runner / "bin.2.338.2")
        (runner / ".runner").write_text('\ufeff{"agentId": 7, "agentName": "worker1", "gitHubUrl": "https://github.com/BigSant", '
                                        '"poolName": "Default"}\n', encoding="utf-8")
        cgroup = self.root / "cgroup/system.slice/setup-server-github-runner@bigsant.service"
        cgroup.mkdir(parents=True)
        (cgroup / "cgroup.procs").write_text("4241\n4242\n")
        for pid, comm in (("4241", "Runner.Listener"), ("4242", "Runner.Worker")):
            (self.root / "proc" / pid).mkdir(parents=True)
            (self.root / "proc" / pid / "comm").write_text(comm + "\n")
        os.environ["SETUP_SERVER_CGROUP"] = str(self.root / "cgroup")
        self.addCleanup(os.environ.pop, "SETUP_SERVER_CGROUP")

    @staticmethod
    def origin(checkout, url):
        (checkout / ".git/refs/remotes/origin").mkdir(parents=True, exist_ok=True)
        (checkout / ".git/config").write_text(f'[core]\n\tbare = false\n[remote "origin"]\n\turl = {url}\n'
                                              '\tfetch = +refs/heads/*:refs/remotes/origin/*\n')
        (checkout / ".git/refs/remotes/origin/HEAD").write_text("ref: refs/remotes/origin/main\n")

    def calls(self, name):
        path = self.stubs / f"{name}.calls"
        return path.read_text().splitlines() if path.exists() else []


class ServerStatusTest(Worker):
    def status(self, *arguments):
        result = subprocess.run([str(ROOT / "bin/server-status"), *arguments], capture_output=True, text=True, timeout=60,
                                env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                                     "SETUP_SERVER_ROOT": str(self.tree.root), "SETUP_SERVER_LIBRARY": str(self.library)})
        return result

    def networks(self, subnets, sessions=0):
        """The stub daemon's networks: one per subnet, the first `sessions` of them a test session's."""
        (self.stubs / "networks.ls").write_text("".join(f"{index:012x}\n" for index in range(len(subnets))))
        (self.stubs / "networks.inspect").write_text("".join(
            f"net{index}\tbridge\t{'ts-0123456789ab' if index < sessions else '<no value>'}\t{subnet} \n"
            for index, subnet in enumerate(subnets)))

    def test_docker_networks_are_counted_against_the_address_pools(self):
        self.networks(["172.17.0.0/16", "172.18.0.0/16", "192.168.16.0/20", "10.9.0.0/24"], sessions=2)
        result = self.status()
        self.assertEqual(result.returncode, 0, result.stderr)
        found = json.loads(result.stdout)["docker_networks"]
        self.assertEqual({key: found[key] for key in ("networks", "sessions", "capacity", "used", "free", "configured")},
                         {"networks": 4, "sessions": 2, "capacity": 31, "used": 3, "free": 28, "configured": False},
                         "Docker's own pools without default-address-pools; a network outside them takes none")
        daemon = self.root / "daemon.json"
        daemon.write_text(json.dumps({"default-address-pools": [{"base": "10.200.0.0/16", "size": 24}]}))
        self.networks(["10.200.0.0/24", "10.200.1.0/24", "172.17.0.0/16"], sessions=2)
        result = subprocess.run([str(ROOT / "bin/server-status")], capture_output=True, text=True, timeout=60,
                                env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "SETUP_SERVER_ROOT": str(self.tree.root),
                                     "SETUP_SERVER_LIBRARY": str(self.library), "SETUP_SERVER_DOCKER_CONFIG": str(daemon)})
        found = json.loads(result.stdout)["docker_networks"]
        self.assertEqual((found["capacity"], found["used"], found["free"], found["configured"], found["pools"]),
                         (256, 2, 254, True, ["10.200.0.0/16 in /24"]))

    def test_each_environment_has_its_backup_policy(self):
        config = self.root / "host" / self.HOST_PATHS["SETUP_SERVER_CONFIG"]  # SETUP_SERVER_CONFIG (ScriptTest)
        config.mkdir(parents=True, exist_ok=True)
        (config / "backup-policy.conf").write_text("# test\nalpha_shop prod db-short=off db-full=daily  # DB full only\n"
                                                   "beta_docker stage files=never\n")
        result = self.status()
        self.assertEqual(result.returncode, 0, result.stderr)
        projects = {item["name"]: item for item in json.loads(result.stdout)["projects"]}
        self.assertEqual(projects["alpha_shop"]["environments"]["prod"]["backup_policy"],
                         {"db-short": "off", "db-full": "daily", "files": "daily"})
        self.assertEqual(projects["beta_docker"]["environments"]["stage"]["backup_policy"],
                         {"db-short": "daily", "db-full": "weekly", "files": "daily"}, "an invalid item keeps the default")
        (config / "backup-policy.conf").unlink()
        projects = json.loads(self.status().stdout)["projects"]
        self.assertTrue(all(state["backup_policy"] == {"db-short": "daily", "db-full": "weekly", "files": "daily"}
                            for item in projects for state in item["environments"].values()), "always present")

    def test_each_github_runner_shows_its_registration_version_and_job(self):
        data = json.loads(self.status().stdout)
        self.assertEqual(data["github_runner_details"]["bigsant"],
                         {"name": "worker1", "url": "https://github.com/BigSant", "agent_id": 7, "version": "2.338.2", "busy": True})
        self.assertEqual(data["units"]["setup-server-github-runner@bigsant.service"]["UnitFileState"], "enabled")
        self.assertNotIn("ControlGroup", json.dumps(data["units"]), "used for the job, not shown")
        (self.root / "proc/4242/comm").write_text("bash\n")
        self.assertFalse(json.loads(self.status().stdout)["github_runner_details"]["bigsant"]["busy"])
        # A .runner planted as a symlink is not read through.
        runner = self.tree.root / "github-runner/bigsant/.runner"
        runner.unlink()
        (self.root / "secret.json").write_text('{"agentName": "root-secret"}')
        runner.symlink_to(self.root / "secret.json")
        data = json.loads(self.status().stdout)
        self.assertIsNone(data["github_runner_details"]["bigsant"]["name"])
        self.assertIn("a symlink; not read", " ".join(data["errors"]))

    def test_registered_monorepo_is_visible_as_local_without_server_access(self):
        checkout = self.tree.root / "development-checkout"
        app = checkout / "app"
        (app / "env").mkdir(parents=True)
        (app / "Makefile").write_text("include $(SETUP_DIRECTORY)/docker/project.mk\n")
        (app / "env/common.env").write_text("PROJECT_NAME=example-app-dev\n")
        (app / "env/local.env").write_text("DOMAIN=localhost\nPASSWORD=never-export-this\n")
        (checkout / ".git").mkdir()
        (checkout / ".git/config").write_text('[remote "origin"]\n url = git@github.com:BigSant/example-app.git\n')
        build = self.tree.projects / "example-app"
        build.mkdir()
        (build / "app").symlink_to(app, target_is_directory=True)
        (build / "development.json").write_text(json.dumps({"version": 1, "checkout": str(checkout)}))
        result = self.status()
        self.assertNotIn("never-export-this", result.stdout)
        project = next(p for p in json.loads(result.stdout)["projects"] if p["name"] == "example-app")
        self.assertEqual(project["repository"], "git@github.com:BigSant/example-app.git")
        self.assertEqual(list(project["environments"]), ["local"])
        self.assertTrue(project["environments"]["local"]["development"])
        self.assertEqual(project["environments"]["local"]["compose_project"], "example-app-dev-local")
        view = load_web_ui()
        self.assertEqual(view.Page.target(project, 'local'), 'this server · development environment')
        self.assertEqual(view.github_actions_link(project), 'https://github.com/BigSant/example-app/actions')
        self.assertIsNone(view.github_actions_link({'repository': 'https://example.invalid/steal'}))
        self.assertNotIn(('example-app', 'local'), view.access_columns({'projects': [project]}))
        # An invalid descriptor must not turn an unrelated checkout into a local project.
        (build / "development.json").write_text(json.dumps({"version": 1, "checkout": str(checkout.parent)}))
        project = next(p for p in json.loads(self.status().stdout)["projects"] if p["name"] == "example-app")
        self.assertNotIn("local", project["environments"])

    def test_a_monorepo_build_root_names_its_own_repository(self):
        # bin/add-project --monorepo: the build root is the clone, app/ its environment, app/public/ no clone of its own.
        app = self.tree.project("gamma", "stage", "prod")
        self.origin(app.parent, "git@github.com-bigsant.gamma.example:BigSant/gamma.example.git")
        (app / "public").mkdir()
        for environment in ("stage", "prod"):
            (app.parent / f"target.{environment}.env").write_text(
                f"DEPLOY_CONTEXT=default\nDEPLOY_SSH=\nDEPLOY_PATH=/home/user/Projects/runtime/gamma/{environment}\n")
        result = self.status()
        self.assertEqual(result.returncode, 0, result.stderr)
        project = next(p for p in json.loads(result.stdout)["projects"] if p["name"] == "gamma")
        self.assertEqual((project["repository"], project["branch"], project["code_repository"], project["layout"]),
                         ("git@github.com-bigsant.gamma.example:BigSant/gamma.example.git", "main", None, "app"))
        self.assertEqual(project["targets"]["prod"]["DEPLOY_PATH"], "/home/user/Projects/runtime/gamma/prod")
        self.assertEqual(project["targets"]["stage"]["DEPLOY_PATH"], "/home/user/Projects/runtime/gamma/stage")
        self.assertNotIn("all", project["targets"])
        self.assertTrue(project["monorepo"], "a rerun of bin/add-project needs --monorepo")
        self.assertEqual(project["target_files"], ["prod", "stage"])
        alpha = next(p for p in json.loads(result.stdout)["projects"] if p["name"] == "alpha_shop")
        self.assertEqual((alpha["monorepo"], alpha["target_files"]), (False, []), "target.env alone: no file of its own")

    def test_the_overview_comes_from_the_build_roots_docker_and_systemd(self):
        self.library.mkdir()
        (self.tree.projects / "alpha_shop/target.test.env").write_text("DEPLOY_SSH=user@vm.example\n")
        (self.library / "install.env").write_text(f"VERSION=v0.4.0\nCHECKOUT={ROOT}\nADMIN={getpass.getuser()}\n")
        result = self.status()
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        projects = {item["name"]: item for item in data["projects"]}
        self.assertEqual(sorted(projects), ["alpha_shop", "beta_docker", "shop-two"])
        alpha = projects["alpha_shop"]
        self.assertEqual((alpha["repository"], alpha["branch"], alpha["project_name"]),
                         ("git@bitbucket.org:example-team/alpha_shop.git", "main", "alpha"))
        self.assertEqual(alpha["targets"]["all"]["DEPLOY_CONTEXT"], "default")
        self.assertNotIn("test_target", alpha)
        self.assertNotIn("test", alpha["targets"])
        self.assertNotIn("test", alpha["target_files"])
        prod = alpha["environments"]["prod"]
        self.assertEqual(prod["deploys"]["last"], {"ref": "v1.0.0", "commit": "a" * 12, "at": 1791275400,
                                                   "rollback": True, "failed": None, "branch": None})
        self.assertEqual(prod["deploys"]["count"], 2)
        self.assertEqual((prod["backups"]["count"], prod["backups"]["newest"]["size"]), (3, 4096))
        self.assertEqual(prod["secrets"], "running")
        self.assertEqual([item["name"] for item in prod["containers"]],
                         ["alpha-prod-secrets", "alpha-prod-php-fpm", "alpha-prod-cron"])
        self.assertEqual(prod["containers"][1]["health"], "healthy")
        stage = projects["beta_docker"]["environments"]["stage"]
        self.assertEqual((stage["context"], stage["secrets"], stage["containers"]), ("setup-beta_docker-stage", "missing", []))
        self.assertIn("--context setup-beta_docker-stage ps", " ".join(self.calls("docker")))
        self.assertEqual(data["units"]["setup-server-runner.service"]["ActiveState"], "active")
        self.assertEqual(data["units"]["setup-server-backup.service"]["Result"], "exit-code")
        self.assertEqual(data["units"]["setup-server-github-runner@bigsant.service"]["ActiveState"], "failed")
        self.assertEqual(data["github_runners"], ["bigsant"])
        self.assertEqual(data["versions"]["installed"], "v0.4.0")
        self.assertTrue(data["versions"]["checkout"], "git describe of the admin clone")
        self.assertEqual(data["disk"]["path"], str(self.tree.root))
        self.assertTrue(all(call.startswith("show ") for call in self.calls("systemctl")), "systemd is only read")

    def test_developer_keys_are_listed_with_their_grants_fingerprint_and_last_use(self):
        ssh = self.tree.root / ".ssh"
        ssh.mkdir()
        blob = "AAAAC3NzaC1lZDI1NTE5AAAAIGq0dB1i0xJm6yJYGQq3o2Wl3wq8l6q1u2f7m8c9d0e1"
        (ssh / "authorized_keys").write_text(
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOther admin@laptop\n"
            f'from="10.8.0.0/24",command="/usr/local/sbin/setup-server-backup-pull --key ona",restrict ssh-ed25519 {blob} ona\n'
            f'from="10.8.0.0/24,10.9.0.5/32",command="/usr/local/sbin/setup-server-access --key tomas --pull-all none '
            f'--pull alpha_shop:prod=fresh --grant alpha_shop:prod=phpfpm --grant shop-two:stage=full",restrict,pty '
            f'ssh-ed25519 {blob} tomas\n')
        (self.tree.root / "backup-pulls.log").write_text("2026-10-20T08:00:00Z key=tomas from=10.8.0.20 info x prod -> ok\n")
        (self.tree.root / "access.log").write_text("2026-10-21T09:30:00Z key=tomas from=10.8.0.21 'shell alpha_shop prod' -> exit 0\n"
                                                   "garbage line\n")
        result = self.status("--projects")
        self.assertEqual(result.returncode, 0, result.stderr)
        keys = {item["name"]: item for item in json.loads(result.stdout)["keys"]}
        self.assertEqual(sorted(keys), ["ona", "tomas"], "an administrator's own key is not listed")
        self.assertEqual(keys["ona"], {"name": "ona", "sources": ["10.8.0.0/24"], "type": "ssh-ed25519",
                                       "fingerprint": keys["tomas"]["fingerprint"], "command": "backup-pull", "grants": [],
                                       "pulls": [], "pull_all": "db", "legacy": True, "last": None},
                         "written before the backup grants: every project, as before")
        self.assertTrue(keys["tomas"]["fingerprint"].startswith("SHA256:"))
        self.assertEqual(keys["tomas"]["grants"], [{"project": "alpha_shop", "environment": "prod", "level": "phpfpm"},
                                                   {"project": "shop-two", "environment": "stage", "level": "full"}])
        self.assertEqual(keys["tomas"]["last"], {"at": 1792575000, "from": "10.8.0.21", "log": "access"})
        self.assertEqual((keys["tomas"]["pull_all"], keys["tomas"]["legacy"], keys["tomas"]["pulls"]),
                         ("none", False, [{"project": "alpha_shop", "environment": "prod", "level": "fresh"}]))

    def test_the_versions_tell_a_release_tag_from_a_branch_and_count_what_master_has_beyond(self):
        git = lambda *arguments: subprocess.run(["git", *arguments], env={**os.environ, "GIT_AUTHOR_NAME": "t",
                                                "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"},
                                                check=True, capture_output=True, text=True)
        setup = self.tree.root / "setup"
        git("init", "-q", "-b", "master", str(setup))
        for version in ("2.14.0", "2.14.1"):
            (setup / "VERSION").write_text(version)
            git("-C", str(setup), "add", "-A")
            git("-C", str(setup), "commit", "-q", "-m", version)
        git("-C", str(setup), "tag", "v2.14.1")
        (setup / "VERSION").write_text("2.15.0")
        git("-C", str(setup), "commit", "-q", "-am", "next")
        git("-C", str(setup), "update-ref", "refs/remotes/origin/master", "HEAD")
        git("-C", str(setup), "checkout", "-q", "--detach", "v2.14.1")
        os.environ["SETUP_SERVER_USER"] = getpass.getuser()
        self.addCleanup(os.environ.pop, "SETUP_SERVER_USER")
        data = json.loads(self.status().stdout)["versions"]["setup_git"]
        self.assertEqual((data["tag"], data["behind"], len(data["commit"])), ("v2.14.1", 1, 12))
        git("-C", str(setup), "checkout", "-q", "--detach", "refs/remotes/origin/master")
        data = json.loads(self.status().stdout)["versions"]["setup_git"]
        self.assertEqual((data["tag"], data["behind"]), (None, 0))

    def test_each_deploy_names_the_branch_its_commit_comes_from_in_the_code_clone(self):
        git = lambda *arguments: subprocess.run(["git", *arguments], env={**os.environ, "GIT_AUTHOR_NAME": "t",
                                                "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"},
                                                check=True, capture_output=True, text=True).stdout.strip()
        # An environment repository with its code in a clone of its own (app/public/), detached as setup leaves it.
        app = self.tree.project("kappa", "stage", "prod")
        self.origin(app, "git@github.com:BigSant/kappa_docker.git")
        code = app / "public"
        git("init", "-q", "-b", "master", str(code))
        commits = []
        for message in ("one", "two", "three", "four", "five"):
            (code / "file").write_text(message)
            git("-C", str(code), "add", "-A")
            git("-C", str(code), "commit", "-q", "-m", message)
            commits.append(git("-C", str(code), "rev-parse", "HEAD"))
        first, second, third, fourth, fifth = commits
        for name, commit in (("master", second), ("hotfix", second), ("feature/a", fourth), ("feature/b", fifth)):
            git("-C", str(code), "update-ref", f"refs/remotes/origin/{name}", commit)
        git("-C", str(code), "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master")
        git("-C", str(code), "checkout", "-q", "--detach", first)
        git("-C", str(code), "branch", "-q", "-D", "master")  # only the remote branches count
        self.tree.deployments(app, "prod", [entry("v1.0.0", first, "2026-10-05T10:00:00+00:00"),
                                            entry(second, second, "2026-10-06T10:00:00+00:00", failed="health")])
        self.tree.deployments(app, "stage", [entry(third, third, "2026-10-07T10:00:00+00:00")])
        environments = lambda: next(p for p in json.loads(self.status().stdout)["projects"]
                                    if p["name"] == "kappa")["environments"]
        found = environments()
        # The tip of master and of hotfix: exact, the default branch named.
        self.assertEqual(found["prod"]["deploys"]["last"]["branch"], {"name": "master", "behind": 0, "exact": True})
        # Contained in master (and both features): master, one commit behind.
        self.assertEqual(found["prod"]["deploys"]["last_success"]["branch"], {"name": "master", "behind": 1, "exact": False})
        # Only on feature branches: the closest one.
        self.assertEqual(found["stage"]["deploys"]["last"]["branch"], {"name": "feature/a", "behind": 1, "exact": False})
        # A commit the clone never fetched: unknown.
        self.tree.deployments(app, "stage", [entry("f" * 40, "f" * 40, "2026-10-07T10:00:00+00:00")])
        self.assertIsNone(environments()["stage"]["deploys"]["last"]["branch"])
        # A .git planted as a symlink is not read through.
        (code / ".git").rename(self.root / "elsewhere.git")
        (code / ".git").symlink_to(self.root / "elsewhere.git", target_is_directory=True)
        found = environments()
        self.assertIsNone(found["prod"]["deploys"]["last"]["branch"])
        self.assertIsNone(found["prod"]["deploys"]["last_success"]["branch"])

    def test_activity_joins_a_shells_start_and_exit_and_a_session_reads_as_typed_lines(self):
        (self.tree.root / "backup-pulls.log").write_text(
            "2026-10-20T08:00:00Z key=ona from=10.8.0.33 get alpha_shop prod worker-prod-1.sql.gz -> sent 5 bytes\n")
        (self.tree.root / "access.log").write_text(
            "2026-10-21T09:30:00Z key=tomas from=10.8.0.21 'shell alpha_shop prod' -> started (phpfpm): docker exec -it x sh "
            "session=20261021T093000Z-77.log\n"
            "2026-10-21T09:31:00Z key=ona from=10.8.0.33 'docker alpha_shop prod ps' -> refused: needs docker\n"
            "2026-10-21T09:32:00Z key=tomas from=10.8.0.21 \"exec alpha_shop prod -- echo 'a -> b'\" -> started (phpfpm): docker exec\n"
            "2026-10-21T09:32:01Z key=tomas from=10.8.0.21 \"exec alpha_shop prod -- echo 'a -> b'\" -> exit 3\n"
            "2026-10-21T09:40:00Z key=tomas from=10.8.0.21 'shell alpha_shop prod' -> exit 0\n")
        result = self.status("--activity", "tomas")
        self.assertEqual(result.returncode, 0, result.stderr)
        events = json.loads(result.stdout)["events"]
        self.assertEqual([(item["request"], item["state"], item.get("exit")) for item in events],
                         [("exec alpha_shop prod -- echo 'a -> b'", "failed", 3), ("shell alpha_shop prod", "ok", 0)])
        self.assertEqual((events[1]["session"], events[1]["level"], events[1]["ended"] - events[1]["at"]),
                         ("20261021T093000Z-77.log", "phpfpm", 600))
        everyone = json.loads(self.status("--activity").stdout)["events"]
        self.assertEqual([item["verb"] for item in everyone], ["exec", "docker", "shell", "get"])
        self.assertEqual(everyone[1]["state"], "refused")
        sessions = self.tree.root / "access-sessions/tomas"
        sessions.mkdir(parents=True)
        (sessions / "20261021T093000Z-77.log").write_bytes(b"lss\x7f\r\x1b[Acat var/log\tx\rpasswd\x15exit\r\x04")
        lines = json.loads(self.status("--session", "tomas", "20261021T093000Z-77.log").stdout)["lines"]
        self.assertEqual(lines, ["ls", "cat var/log\tx", "exit", "^D"])
        self.assertEqual(self.status("--session", "tomas", "../../etc/passwd").returncode, 64)

    def test_a_stage_class_environment_is_one_more_environment_of_the_project(self):
        alpha = self.tree.projects / "alpha_shop/app"
        (alpha / "env/common.env").write_text('PROJECT_NAME=alpha\nSTAGE_ENVIRONMENTS="demo"\n')
        (alpha / "env/demo.env").write_text("DOMAIN=demo.alpha.example\n")
        (self.tree.projects / "alpha_shop/target.demo.env").write_text("DEPLOY_CONTEXT=setup-alpha-demo\nDEPLOY_SSH=d@demo\n")
        result = self.status("--projects")
        self.assertEqual(result.returncode, 0, result.stderr)
        alpha_entry = next(item for item in json.loads(result.stdout)["projects"] if item["name"] == "alpha_shop")
        demo = alpha_entry["environments"]["demo"]
        self.assertEqual((demo["declared"], demo["compose_project"], demo["context"]), (True, "alpha-demo", "setup-alpha-demo"))
        self.assertEqual(alpha_entry["targets"]["demo"]["DEPLOY_SSH"], "d@demo")

    def test_only_listed_values_leave_and_a_planted_symlink_is_not_followed(self):
        alpha = self.tree.projects / "alpha_shop"
        (self.root / "root-only.env").write_text("DEPLOY_SSH=from-a-root-file\nBITBUCKET_ACCESS_TOKEN=leaked\n")
        (alpha / "target.prod.env").symlink_to(self.root / "root-only.env")
        result = self.status()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("never-shown-password", result.stdout)
        self.assertNotIn("from-a-root-file", result.stdout)
        self.assertNotIn("leaked", result.stdout)
        self.assertIn("target.prod.env: a symlink; not read", result.stdout)
        data = json.loads(result.stdout)
        self.assertEqual(len(data["projects"]), 3, "the other files of the project are still read")

    def test_the_latest_full_copy_is_selected_by_dump_time_even_after_an_older_file_was_copied(self):
        alpha = self.tree.projects / "alpha_shop/app"
        for date, age, size in (("20260101", 1, 150), ("20260102", 120, 200), ("20260103", 15, 0), ("20260230", 5, 400)):
            self.tree.backup(alpha, f"fresh-full-prod-{date}T010000Z.sql.gz", age, size)
        data = json.loads(self.status().stdout)
        prod = next(item for item in data["projects"] if item["name"] == "alpha_shop")["environments"]["prod"]
        newest = prod["fresh_full_backups"]["newest"]
        self.assertEqual((newest["name"], newest["size"]), ("fresh-full-prod-20260102T010000Z.sql.gz", 200))

    def test_the_project_lists_every_backup_of_an_environment_newest_first(self):
        alpha = self.tree.projects / "alpha_shop/app"
        stamp = lambda age: time.strftime("%Y%m%dT%H%M%S", time.gmtime(time.time() - age))
        self.tree.backup(alpha, f"full-prod-{stamp(3600)}Z.sql.gz", 3600, 9000)
        self.tree.backup(alpha, f"alpha-prod-{stamp(7200)}123.sql.gz", 30 * 60, 500)
        self.tree.backup(alpha, f"worker-stage-{stamp(60)}Z.sql.gz", 60, 10)  # another environment
        self.tree.backup(alpha, ".lock-prod", 10, 0)
        self.tree.backup(alpha, "notes.txt", 10, 5)
        data = json.loads(self.status().stdout)
        prod = next(item for item in data["projects"] if item["name"] == "alpha_shop")["environments"]["prod"]
        self.assertEqual([(item["kind"], item["size"]) for item in prod["backup_files"]],
                         [("predeploy", 500), ("full", 9000), ("worker", 4096), ("worker", 3000), ("worker", 2000)])

    def test_files_backups_are_listed_and_read_one_file_at_a_time(self):
        alpha = self.tree.projects / "alpha_shop/app"
        (alpha / "env/common.env").write_text('PROJECT_NAME=alpha\nBACKUP_FILE_PATHS="modules/*/translations/ $(bad) config/local.php"\n')
        older = files_archive(alpha, "prod", 26 * 3600, {"modules/a/translations/lt.php": b"<?php $a = 1;\n"})
        newest = files_archive(alpha, "prod", 3600, {"modules": None, "modules/a/translations/lt.php": b"<?php $a = 2;\n",
                                                    "modules/b/translations/en.php": b"\0binary", "config/local.php": "../x"})
        data = json.loads(self.status().stdout)
        prod = next(item for item in data["projects"] if item["name"] == "alpha_shop")["environments"]["prod"]
        self.assertEqual(prod["file_paths"], ["modules/*/translations/", "config/local.php"], "only plain code-tree paths leave")
        (alpha / "env/prod.env").write_text("PROFILE=prestashop\n")
        data = json.loads(self.status().stdout)
        prod = next(item for item in data["projects"] if item["name"] == "alpha_shop")["environments"]["prod"]
        self.assertEqual(prod["file_paths"], ["modules/*/translations/", "themes/*/modules/*/translations/", "mails/*/lang.php",
                                              "themes/*/mails/*/lang.php", "translations/*-*/", "config/local.php"],
                         "the PrestaShop profile's first, each path once")
        self.assertEqual(prod["files_backups"]["count"], 2)
        self.assertEqual(prod["files_backups"]["newest"]["name"], newest)
        self.assertEqual([item["name"] for item in prod["backup_files"] if item["kind"] == "files"], [newest, older])
        listing = json.loads(self.status("--files", "alpha_shop", "prod", newest).stdout)
        self.assertEqual({item["path"]: (item["type"], item["size"], item["link"]) for item in listing["entries"]},
                         {"modules": ("dir", 0, None), "modules/a/translations/lt.php": ("file", 14, None),
                          "modules/b/translations/en.php": ("file", 7, None), "config/local.php": ("link", 0, "../x")})
        one = json.loads(self.status("--file", "alpha_shop", "prod", newest, "modules/a/translations/lt.php").stdout)
        self.assertEqual(base64.b64decode(one["content"]), b"<?php $a = 2;\n")
        self.assertFalse(one["truncated"])
        for arguments, error in (([newest, "config/local.php"], "not a regular file"), ([newest, "missing.php"], "has no missing.php"),
                                 ([older.replace("files-", "worker-").replace(".tar.gz", ".sql.gz"), "x"], "not a files backup"),
                                 ([older.replace("prod", "stage"), "x"], "not a files backup of prod")):
            with self.subTest(arguments=arguments):
                answer = json.loads(self.status("--file", "alpha_shop", "prod", *arguments).stdout)
                self.assertIn(error, answer["error"])
        planted = alpha / ".generated/backups/files-prod-20200101T000000Z.tar.gz"
        planted.symlink_to("/etc/passwd")
        self.assertIn("has no", json.loads(self.status("--files", "alpha_shop", "prod", planted.name).stdout)["error"])
        for arguments in (["--files", "alpha_shop", "prod", "../../x.tar.gz"], ["--files", "Bad", "prod", newest],
                          ["--file", "alpha_shop", "prod", newest, "a\x01b"], ["--files", "alpha_shop", "prod"]):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.status(*arguments).returncode, 64)

    def test_container_logs_only_of_a_container_of_that_project_environment(self):
        result = self.status("--container-logs", "alpha_shop", "prod", "alpha-prod-cron", "20")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["lines"], ["2026-10-12T00:00:01Z first line of alpha-prod-cron",
                                         "2026-10-12T00:00:02Z second line of alpha-prod-cron"])
        self.assertIn("logs --timestamps --tail 20 alpha-prod-cron", self.calls("docker"))
        foreign = json.loads(self.status("--container-logs", "alpha_shop", "prod", "other-prod-web").stdout)
        self.assertIn("is not a container of alpha-prod", foreign["error"])
        missing = json.loads(self.status("--container-logs", "beta_docker", "prod", "x").stdout)
        self.assertIn("has no prod environment", missing["error"])
        self.assertEqual([call for call in self.calls("docker") if " logs " in f" {call} "],
                         ["logs --timestamps --tail 20 alpha-prod-cron"], "nothing else was asked for its logs")
        unlisted = json.loads(self.status("--container-logs", "alpha_shop", "dev", "c").stdout)
        self.assertIn("has no dev environment", unlisted["error"], "an environment name the project does not list")
        for arguments in (["--container-logs", "alpha_shop", "Dev", "c"], ["--container-logs", "../x", "prod", "c"],
                          ["--container-logs", "alpha_shop", "prod", "-f"], ["--container-logs", "alpha_shop", "prod", "c", "9999"],
                          ["--container-logs", "alpha_shop", "prod"]):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.status(*arguments).returncode, 64)

    def test_a_files_target_has_no_containers_or_secret_store_and_its_own_file_decides(self):
        # bin/add-project --target prod=files:ssh://…: no Docker there; its own file replaces the shared one, never mixed.
        (self.tree.projects / "alpha_shop/target.prod.env").write_text(
            "DEPLOY_MODE=files\nDEPLOY_SSH=deploy@client.example\nDEPLOY_PATH=/var/www/alpha\n")
        result = self.status()
        self.assertEqual(result.returncode, 0, result.stderr)
        projects = {item["name"]: item for item in json.loads(result.stdout)["projects"]}
        alpha = projects["alpha_shop"]
        self.assertEqual(alpha["targets"]["prod"], {"DEPLOY_MODE": "files", "DEPLOY_SSH": "deploy@client.example",
                                                    "DEPLOY_PATH": "/var/www/alpha"})
        prod = alpha["environments"]["prod"]
        self.assertEqual((prod["mode"], prod["context"], prod["containers"], prod["secrets"]), ("files", None, [], None),
                         "the docker stub lists alpha-prod containers: a files target looks at none")
        self.assertEqual((prod["backups"]["count"], prod["deploys"]["count"]), (3, 2), "its files here are read as before")
        self.assertEqual(prod["database"], {"stored": False}, "no DB settings stored (bin/backup-projects --store-database)")
        self.assertIsNone(projects["beta_docker"]["environments"]["stage"]["database"], "a Docker target's are in its stack")
        # Stored DB settings: what its backups dump on the target, never the password.
        store = self.tree.projects / "alpha_shop/app/.generated/setup-server"
        store.mkdir(parents=True)
        (store / "database-prod.json").write_text(json.dumps({
            "DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "3306", "DATABASE_NAME": "alpha_live", "DATABASE_USER": "alpha",
            "DATABASE_PASSWORD": "never-shown-0x5e", "stored_at": "2026-12-01T10:00:00Z"}))
        result = self.status()
        self.assertNotIn("never-shown-0x5e", result.stdout)
        prod = {item["name"]: item for item in json.loads(result.stdout)["projects"]}["alpha_shop"]["environments"]["prod"]
        self.assertEqual(prod["database"], {"stored": True, "host": "127.0.0.1", "port": "3306", "name": "alpha_live",
                                            "user": "alpha", "stored_at": "2026-12-01T10:00:00Z"})
        self.assertEqual(projects["beta_docker"]["environments"]["stage"]["mode"], "docker")
        self.assertEqual(projects["beta_docker"]["environments"]["stage"]["context"], "setup-beta_docker-stage")
        logs = json.loads(self.status("--container-logs", "alpha_shop", "prod", "alpha-prod-cron").stdout)
        self.assertIn("is a files deploy target: no containers", logs["error"])
        self.assertFalse([call for call in self.calls("docker") if " logs " in f" {call} "])
        # Only files targets (every environment of every project): Docker is not asked at all.
        (self.tree.projects / "beta_docker/target.stage.env").write_text("DEPLOY_MODE=files\nDEPLOY_PATH=/srv/www/beta\n")
        (self.tree.projects / "shop-two/target.env").write_text("DEPLOY_MODE=files\nDEPLOY_PATH=/srv/www/shop\n")
        (self.tree.projects / "alpha_shop/target.env").write_text("DEPLOY_MODE=files\nDEPLOY_PATH=/srv/www/alpha\n")
        (self.tree.projects / "beta_docker/target.env").write_text("DEPLOY_MODE=files\nDEPLOY_PATH=/srv/www/beta-all\n")
        (self.stubs / "docker.calls").unlink()
        self.assertEqual(self.status().returncode, 0)
        self.assertEqual(self.calls("docker"), [])

    def test_the_overview_names_only_the_setup_accounts_public_key(self):
        self.assertIsNone(json.loads(self.status().stdout)["deploy_key"])
        ssh = self.tree.root / ".ssh"
        ssh.mkdir()
        (ssh / "id_ed25519").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nnever-shown\n")
        (ssh / "id_ed25519.pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKey setup@worker1\n")
        result = self.status()
        self.assertEqual(json.loads(result.stdout)["deploy_key"], "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKey setup@worker1")
        self.assertNotIn("never-shown", result.stdout)
        (ssh / "id_ed25519.pub").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        self.assertIsNone(json.loads(self.status().stdout)["deploy_key"], "only a public key line leaves")

    def test_metrics_are_the_installed_commands_exposition(self):
        sbin = self.root / "sbin"
        missing = json.loads(self.status("--metrics").stdout)
        self.assertIn("is not installed", missing["error"])
        sbin.mkdir()
        (sbin / "setup-server-metrics").write_text("#!/bin/sh\n" + METRICS_STUB)
        (sbin / "setup-server-metrics").chmod(0o755)
        result = subprocess.run([str(ROOT / "bin/server-status"), "--metrics"], capture_output=True, text=True, timeout=60,
                                env={**os.environ, "SETUP_SERVER_ROOT": str(self.tree.root), "SETUP_SERVER_SBIN": str(sbin)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('setup_metrics_group_up{group="runner"} 0', json.loads(result.stdout)["text"])

    def test_logs_are_bounded_and_only_of_the_setup_server_units(self):
        (self.tree.root / "backup-pulls.log").write_text("".join(f"line {n}\n" for n in range(100)))
        (self.tree.root / "access.log").write_text("".join(f"access {n}\n" for n in range(10)))
        result = self.status("--logs", "5")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["backup_pulls"], [f"line {n}" for n in range(95, 100)])
        self.assertEqual(data["access"], [f"access {n}" for n in range(5, 10)])
        self.assertEqual(sorted(data["journal"]), sorted(["setup-server-runner.service", "setup-server-runner@*.service",
                                                          "setup-server-github-runner@*.service",
                                                          "setup-server-backup.service", "setup-server-backup-full.service",
                                                          "setup-server-backup-files.service", "setup-server-backup-remote.service",
                                                          "setup-server-metrics.service",
                                                          "setup-server-ui.service"]))
        self.assertTrue(all("--lines=5" in call for call in self.calls("journalctl")))
        for arguments in (["--logs", "9999"], ["--logs", "0"], ["--logs", "5;ls"], ["--unit", "ssh"], ["--logs", "5", "x"]):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.status(*arguments).returncode, 64)


# systemctl for bin/server-unit: every unit is loaded but the metrics one; records every call.
UNIT_SYSTEMCTL_STUB = r'''
echo "$*" >> "$STUB_DIR/systemctl.calls"
case "$1" in show) for unit; do :; done
  case "$*" in *--property=LoadState\ *|*--property=LoadState) [ "$unit" = setup-server-metrics.service ] && echo not-found || echo loaded;;
    *) printf 'loaded\nactive\nrunning\n\n\n';; esac;; esac
'''


class ServerUnitTest(Worker):
    def setUp(self):
        super().setUp()
        self.stub("systemctl", UNIT_SYSTEMCTL_STUB)
        self.stub("pgrep", 'echo ${FAKE_MAKE:-}\n')

    def unit(self, *arguments, root=False, **env):
        path = f"{self.fake_root()}:{self.bin}" if root else str(self.bin)
        return subprocess.run([str(ROOT / "bin/server-unit"), *arguments], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PATH": f"{path}:{os.environ['PATH']}", "SETUP_SERVER_ROOT": str(self.tree.root),
                                   "SETUP_SERVER_USER": getpass.getuser(), **env})

    def changes(self):
        return [call for call in self.calls("systemctl") if not call.startswith("show ")]

    def test_check_shows_the_unit_and_changes_nothing(self):
        result = self.unit("--check", "restart", "runner", FAKE_MAKE="777")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("==> setup-server-runner.service: loaded active running", result.stdout)
        self.assertIn("a pipeline step of", result.stdout)
        self.assertIn("would: systemctl restart setup-server-runner.service", result.stdout)
        self.assertEqual(self.changes(), [])

    def test_a_test_sessions_make_is_no_pipeline_step_a_runner_stop_would_stop(self):
        processes = self.root / "unit-proc"
        for pid, cgroup in (("777", "0::/system.slice/setup-server-runner.service"),
                            ("779", "0::/setup_server_tests.slice/run-r0123456789abcdef.scope")):
            (processes / pid).mkdir(parents=True)
            (processes / pid / "cgroup").write_text(cgroup + "\n")
        tests = self.unit("--check", "stop", "runner", FAKE_MAKE="779", SETUP_SERVER_PROC=str(processes))
        self.assertEqual(tests.returncode, 0, tests.stderr)
        self.assertNotIn("pipeline step", tests.stdout)
        pipeline = self.unit("--check", "stop", "runner", FAKE_MAKE="777 779", SETUP_SERVER_PROC=str(processes))
        self.assertIn("a pipeline step of", pipeline.stdout)
        self.assertIn("(make, PID 777)", pipeline.stdout)

    def test_only_the_listed_units_and_what_may_be_done_to_each(self):
        for arguments in (["start", "ui"], ["stop", "ui"], ["restart", "backup"], ["stop", "backup-full"], ["stop", "backup-files"],
                          ["restart", "ssh"],
                          ["restart", "setup-server-runner.service"], ["restart", "github-runner@other"],
                          ["restart", "github-runner@../bigsant"], ["kill", "runner"], ["restart", "metrics"]):
            with self.subTest(arguments=arguments):
                result = self.unit("--check", *arguments)
                self.assertEqual(result.returncode, 65, result.stdout + result.stderr)
        self.assertIn("is not installed", self.unit("--check", "restart", "metrics").stderr)
        for arguments in ([], ["restart"], ["restart", "runner", "now"], ["--now", "restart", "runner"]):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.unit(*arguments).returncode, 64)
        self.assertEqual(self.unit("restart", "runner").returncode, 77, "without --check it needs root")
        self.assertEqual(self.changes(), [])

    def test_a_run_does_exactly_that_to_that_unit(self):
        result = self.unit("stop", "github-runner@bigsant", root=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.changes(), ["stop setup-server-github-runner@bigsant.service"])
        self.assertTrue(any("--unit setup-server-github-runner@bigsant.service" in call for call in self.calls("journalctl")))
        self.unit("start", "backup-full", root=True)
        self.unit("restart", "ui", root=True)
        self.assertEqual(self.changes()[1:], ["start setup-server-backup-full.service", "restart setup-server-ui.service"])


class InstallUiTest(ScriptTest):
    def setUp(self):
        super().setUp()
        self.paths = {"SETUP_SERVER_SYSTEMD": self.root / "systemd", "SETUP_SERVER_SBIN": self.root / "sbin",
                      "SETUP_SERVER_CONFIG": self.root / "etc", "SETUP_SERVER_SUDOERS": self.root / "sudoers.d",
                      "SETUP_SERVER_LIBRARY": self.root / "lib"}
        self.account = "setup-ui-test-missing"

    def install(self, *arguments, **env):
        return self.run_script("install-ui", *arguments, SETUP_SERVER_UI_USER=self.account,
                               **{key: str(value) for key, value in self.paths.items()}, **env)

    def test_check_shows_the_account_unit_sudo_rule_and_settings_and_changes_nothing(self):
        result = self.install("--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        out = result.stdout
        self.assertIn(f"would create the system account {self.account} (no login shell, no home, not in the docker group)", out)
        self.assertIn(f"would add {self.account} to the group setup-test-account-missing", out)
        self.assertIn(f"would write {self.root}/systemd/setup-server-ui.service", out)
        for line in (f"User={self.account}", f"EnvironmentFile={self.root}/etc/ui.env", "KillMode=process",
                     "NoNewPrivileges=false", f"ExecStart={self.root}/sbin/setup-server-ui",
                     f"Environment=SETUP_SERVER_LIBRARY={self.root}/lib", "StateDirectory=setup-server-ui"):
            self.assertIn(f"    {line}\n", out)
        # systemd sets NoNewPrivileges for any of these (systemd.exec), and then sudo cannot run as root.
        unit = out.split(f"would write {self.root}/systemd/setup-server-ui.service", 1)[1].split("==>", 1)[0]
        for option in ("SystemCallFilter", "SystemCallArchitectures", "RestrictAddressFamilies", "RestrictNamespaces",
                       "PrivateDevices", "ProtectKernelTunables", "ProtectKernelModules", "ProtectKernelLogs",
                       "ProtectClock", "MemoryDenyWriteExecute", "RestrictRealtime", "RestrictSUIDSGID",
                       "DynamicUser", "LockPersonality", "CapabilityBoundingSet"):
            self.assertNotRegex(unit, rf"(?m)^\s*{option}=", f"{option} would turn NoNewPrivileges on")
        self.assertIn("UI_PASSWORD_HASH=<new, hidden>", out)
        self.assertIn("UI_PORT=9102", out)
        self.assertNotRegex(out, r"pbkdf2_sha256:\d+:", "the hash is not shown")
        self.assertIn(f"would write {self.root}/lib/bin (root-owned copies of bin/): ", out)
        self.assertIn("would listen on http://127.0.0.1:9102/ for admin; Bitbucket tokens: none", out)
        for name in ("systemd", "sbin", "etc", "sudoers.d", "lib", "srv"):
            self.assertFalse((self.root / name).exists(), "--check changes nothing")

    def sudoers(self, output):
        text = output.split(f"would write {self.root}/sudoers.d/setup-server-ui\n", 1)[1].split("==>", 1)[0]
        return "\n".join(line[4:] for line in text.splitlines()) + "\n"

    def test_the_sudo_rule_names_only_the_root_owned_copies_and_the_clones_update(self):
        rule = self.sudoers(self.install("--check").stdout)
        commands = {}
        for statement in re.sub(r"\\\n\s*", " ", rule).splitlines():
            if statement.startswith("#") or not statement.strip():
                continue
            match = re.fullmatch(r"(\S+) ALL=\((\S+)\) NOPASSWD: (.+)", statement)
            self.assertIsNotNone(match, statement)
            self.assertEqual(match[1], self.account)
            commands[match[2]] = [command.strip() for command in match[3].split(",")]
        self.assertEqual(commands, {"root": [f"{self.root}/lib/bin/{name}" for name in ROOT_COMMANDS],
                                    getpass.getuser(): [f"{ROOT.resolve()}/bin/update"]})
        if shutil.which("visudo"):
            (self.root / "rule").write_text(rule)
            check = subprocess.run(["visudo", "-cqf", str(self.root / "rule")], capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_only_the_loopback_address_and_unprivileged_ports_are_accepted(self):
        for arguments in (["--address", "10.8.0.14"], ["--address", "0.0.0.0"], ["--address", "::1"]):
            with self.subTest(arguments=arguments):
                refused = self.install("--check", *arguments)
                self.assertEqual(refused.returncode, 64, refused.stdout + refused.stderr)
                self.assertIn("listens on 127.0.0.1 only", refused.stderr)
        for port in ("80", "http", "70000", "9102;id"):
            with self.subTest(port=port):
                self.assertEqual(self.install("--check", "--port", port).returncode, 64)
        accepted = self.install("--check", "--address", "127.0.0.1", "--port", "9200")
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        self.assertIn("would listen on http://127.0.0.1:9200/", accepted.stdout)

    def test_a_rerun_keeps_the_login_and_the_tokens_and_never_shows_them(self):
        (self.root / "etc").mkdir()
        (self.root / "etc/ui.env").write_text(f"UI_USER=ops\nUI_PASSWORD_HASH={PASSWORD_HASH}\nUI_PORT=9105\n"
                                              f"BITBUCKET_ACCESS_TOKEN_ALPHA_SHOP={PROJECT_TOKEN}\nBITBUCKET_ACCESS_TOKEN=\n")
        kept = self.install("--check")
        self.assertEqual(kept.returncode, 0, kept.stdout + kept.stderr)
        self.assertIn("UI_USER=ops\n", kept.stdout)
        self.assertIn("UI_PASSWORD_HASH=<kept, hidden>", kept.stdout)
        self.assertIn("BITBUCKET_ACCESS_TOKEN_ALPHA_SHOP=<hidden>", kept.stdout)
        self.assertIn("BITBUCKET_ACCESS_TOKEN=\n", kept.stdout)
        self.assertIn("for ops; Bitbucket tokens: BITBUCKET_ACCESS_TOKEN_ALPHA_SHOP", kept.stdout)
        self.assertNotIn(PROJECT_TOKEN, kept.stdout + kept.stderr)
        self.assertNotIn(PASSWORD_HASH, kept.stdout + kept.stderr)
        renewed = self.install("--check", "--new-password")
        self.assertIn("UI_PASSWORD_HASH=<new, hidden>", renewed.stdout)

    def test_the_public_names_are_set_kept_removed_and_checked(self):
        (self.root / "etc").mkdir()
        (self.root / "etc/ui.env").write_text(f"UI_USER=ops\nUI_PASSWORD_HASH={PASSWORD_HASH}\nUI_PORT=9105\n")
        given = self.install("--check", "--allowed-hosts", "tests.example.lt")
        self.assertEqual(given.returncode, 0, given.stdout + given.stderr)
        self.assertIn('UI_ALLOWED_HOSTS="tests.example.lt"', given.stdout)
        (self.root / "etc/ui.env").write_text((self.root / "etc/ui.env").read_text() + 'UI_ALLOWED_HOSTS="ops.local"\n')
        kept = self.install("--check")
        self.assertIn('UI_ALLOWED_HOSTS="ops.local"', kept.stdout, "kept when not given")
        removed = self.install("--check", "--allowed-hosts", "")
        self.assertNotIn("UI_ALLOWED_HOSTS=", removed.stdout)
        bad = self.install("--check", "--allowed-hosts", "*.example.lt")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("UI_ALLOWED_HOSTS", bad.stderr)

    def test_refresh_rewrites_only_installed_copies_with_this_hosts_paths(self):
        nothing = self.install("--check", "--refresh")
        self.assertEqual(nothing.returncode, 0, nothing.stdout + nothing.stderr)
        self.assertIn("is not installed; nothing to refresh", nothing.stdout)
        root_bin = self.fake_root()
        self.stub("systemctl", f'echo "$*" >> {self.root}/systemctl.calls\n')
        (self.root / "sbin").mkdir()
        (self.root / "sbin/setup-server-ui").write_text("previous copy\n")
        (self.root / "lib/bin").mkdir(parents=True)
        (self.root / "lib/bin/retired-command").write_text("gone in this version\n")
        result = self.install("--refresh", PATH=f"{root_bin}:{self.bin}:{os.environ['PATH']}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"os.environ.get('SETUP_SERVER_ROOT', '{self.root}/srv')", (self.root / "sbin/setup-server-ui").read_text())
        self.assertIn(f"ROOT=${{SETUP_SERVER_ROOT:-{self.root}/srv}}", (self.root / "lib/bin/add-project").read_text())
        self.assertIn(f"SBIN=${{SETUP_SERVER_SBIN:-{self.root}/sbin}}", (self.root / "lib/bin/install-backups").read_text())
        self.assertEqual(sorted(path.name for path in (self.root / "lib/bin").iterdir()),
                         sorted(path.name for path in (ROOT / "bin").iterdir() if path.is_file()))
        self.assertIn(f"CHECKOUT={ROOT.resolve()}\n", (self.root / "lib/install.env").read_text())
        self.assertIn("try-restart setup-server-ui.service", (self.root / "systemctl.calls").read_text())
        self.assertIn("differs from this version; apply it with: sudo bin/install-ui", result.stdout)
        self.assertFalse((self.root / "etc/ui.env").exists(), "--refresh touches no settings")
        again = self.install("--refresh", PATH=f"{root_bin}:{self.bin}:{os.environ['PATH']}")
        self.assertIn(f"{self.root}/lib/bin: unchanged", again.stdout)

    def test_installing_needs_root(self):
        if os.getuid() == 0:
            self.skipTest("runs as root")
        self.assertEqual(self.install().returncode, 77)


class FakeBitbucket(ThreadingHTTPServer):
    """The pipelines API of one workspace: records every request; moved_repo answers with a redirect."""
    daemon_threads = True

    def __init__(self):
        self.requests = []

        class Handler(BaseHTTPRequestHandler):
            def answer(handler, status, body=None, headers=()):
                data = json.dumps(body).encode() if body is not None else b""
                handler.send_response(status)
                for header in headers:
                    handler.send_header(*header)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(data)))
                handler.end_headers()
                handler.wfile.write(data)

            def do_GET(handler):
                self.requests.append(("GET", handler.path, dict(handler.headers), None))
                if "/moved_repo/" in handler.path or handler.path.startswith("/elsewhere"):
                    return handler.answer(302, headers=[("Location", f"http://127.0.0.1:{self.server_port}/elsewhere")])
                if "/pullrequests" in handler.path:
                    return handler.answer(200, {"values": [
                        {"id": 12, "title": "Faster checkout", "state": "MERGED", "author": {"display_name": "Ona"},
                         "source": {"branch": {"name": "feature/checkout"}, "commit": {"hash": "c0ffee12"}},
                         "destination": {"branch": {"name": "main"}}, "merge_commit": {"hash": "abc123def456"},
                         "created_on": "2026-10-09T08:00:00.000000+00:00", "updated_on": "2026-10-10T12:00:00.000000+00:00",
                         "links": {"html": {"href": "https://bitbucket.org/example-team/alpha_shop/pull-requests/12"}}},
                        {"id": 11, "title": "Old idea", "state": "DECLINED", "author": {"display_name": "Tomas"},
                         "source": {"branch": {"name": "feature/old"}}, "destination": {"branch": {"name": "main"}},
                         "created_on": "2026-09-01T08:00:00.000000+00:00", "updated_on": "2026-09-02T08:00:00.000000+00:00"}]})
                if "/environments?" in handler.path:
                    return handler.answer(200, {"values": [{"uuid": "{env-stage}", "name": "Staging", "slug": "staging"}]})
                if "/variables?" in handler.path:
                    return handler.answer(200, {"values": [{"uuid": "{var-domain}", "key": "DOMAIN", "secured": False,
                                                            "value": "stage.example"},
                                                           {"uuid": "{var-password}", "key": "DATABASE_PASSWORD", "secured": True}]})
                handler.answer(200, {"values": [{"build_number": 41, "state": {"name": "COMPLETED", "result": {"name": "SUCCESSFUL"}},
                                                 "target": {"ref_name": "main", "selector": {"type": "custom", "pattern": "deploy-production"}},
                                                 "created_on": "2026-10-11T09:00:00.000000+00:00",
                                                 "creator": {"display_name": "Tomas"}}]})

            def do_POST(handler):
                body = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
                self.requests.append(("POST", handler.path, dict(handler.headers), body))
                if "/moved_repo/" in handler.path:
                    return handler.answer(302, headers=[("Location", f"http://127.0.0.1:{self.server_port}/elsewhere")])
                handler.answer(201, {"build_number": 42, "uuid": "{run}"})

            def do_PUT(handler):
                body = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
                self.requests.append(("PUT", handler.path, dict(handler.headers), body))
                handler.answer(200, {"uuid": "{var}"})

            def log_message(handler, *arguments):
                pass

        super().__init__(("127.0.0.1", 0), Handler)


# Web parity of the test-environment API (README: Test environments in the web UI): every route of TESTENV_ROUTES has its
# place in the web UI (WEB_COUNTERPARTS, checked against the rendered pages) and every field of a request body (the
# request schemas of TESTENV_REQUESTS and ADMIN_BODIES) a field in that action's form - or it is listed below with the
# reason the web UI does not need it. A new route or field fails test_every_testenv_route_and_request_field_has_a_web_counterpart
# until one of the two is done.
API_ONLY_ROUTES = {
    ('POST', '/projects/{project}/backups/refresh'): 'Agents use one local-only request across four kinds. The web has '
                                                      'separate backup and media forms with different retention policies.',
    ('POST', '/projects/{project}/backups/import'): 'an upload of a dump of many GB is an agent\'s; on the host it is '
                                                     'sudo bin/backup-import FILE',
    ('GET', '/projects/{project}/variables'): 'Bitbucket\'s own Deployments and Repository variables pages show them',
    ('POST', '/projects/{project}/variables'): 'Bitbucket\'s own Deployments and Repository variables pages set them',
    ('POST', '/runs/cancel'): 'cancels by an agent\'s client_run_id, also before its run exists (a tombstone); a person '
                              'cancels the run itself: Cancel on its page (POST /runs/{run}/cancel)',
}
API_ONLY_REQUEST_FIELDS = {
    ('/backup-remotes', 'arguments'): 'The destination, defaults, assignment and transfer forms build the arguments.',
    ('/backup-remotes', 'check'): 'Every web action goes through Preview before Run.',
    ('/test-sessions', 'client_run_id'): 'an agent\'s idempotency key for retries; a web action is previewed and runs once',
    ('/runs', 'client_run_id'): 'an agent\'s idempotency key for retries; a web action is previewed and runs once',
    ('/runs', 'storage_states'): 'Vault\'s handoff files that root reads for an agent\'s run (operation uuids); no person '
                                 'has them to type',
    ('/test-sessions/{session}/snapshot', 'role'): 'only "guest" exists, the default the form takes',
    ('/snapshots', 'role'): 'only "guest" exists, the default the form takes',
    ('/runs', 'target'): None, ('/runs', 'project'): None, ('/runs', 'session'): None,  # replaced below: hidden fields
    ('/setup/update', 'check'): 'the web previews every action with its --check before Run',
    ('/server/update', 'check'): 'the web previews every action with its --check before Run',
    ('/projects/{project}/branch', 'check'): 'the web previews every action with its --check before Run',
    ('/projects', 'check'): 'the web previews every action with its --check before Run',
    ('/projects/{project}/targets', 'check'): 'the web previews every action with its --check before Run',
    ('/projects/{project}/backup-policy', 'check'): 'the web previews every action with its --check before Run',
    ('/runners', 'check'): 'the web previews every action with its --check before Run',
    ('/projects/{project}/pipelines', 'check'): 'the web previews the request before Run',
}
for _key in [key for key, why in API_ONLY_REQUEST_FIELDS.items() if why is None]:
    del API_ONLY_REQUEST_FIELDS[_key]  # target, project and session are fields of the run form: not API-only
# (method, route) -> where the web UI has it: ('page', path) answers 200; ('link', path, href) - the page links it;
# ('action', path, action) - the page has the action's form (previewed, then run); ('job', path) - the job page of an
# action run from the web. {session}, {run}, {project} and {job} are the fixture's.
WEB_COUNTERPARTS = {
    ('GET', '/projects/{project}/backups/refresh/{job}'): ('job', '/job/{job}'),
    ('POST', '/backup-remotes'): ('action', '/projects/backups/remotes', 'backup-remote'),
    ('GET', '/backup-remotes/{job}'): ('job', '/job/{job}'),
    ('GET', '/test-sessions'): ('page', '/testenv'),
    ('POST', '/test-sessions'): ('action', '/testenv/project/{project}', 'testenv-create'),
    ('GET', '/test-sessions/{session}'): ('page', '/testenv/sessions/{session}'),
    ('GET', '/test-sessions/{session}/report'): ('page', '/testenv/sessions/{session}/report'),
    ('GET', '/test-sessions/{session}/report.zip'): ('link', '/testenv/sessions/{session}', '/testenv/sessions/{session}/report.zip'),
    ('GET', '/test-sessions/{session}/log'): ('page', '/testenv/sessions/{session}/log'),
    ('GET', '/test-sessions/{session}/diagnostics'): ('page', '/testenv/sessions/{session}/diagnostics'),
    ('GET', '/test-sessions/{session}/shop-logs'): ('link', '/testenv/sessions/{session}', '/testenv/sessions/{session}/shop-logs'),
    ('POST', '/test-sessions/{session}/extend'): ('action', '/testenv/project/{project}', 'testenv-extend'),
    ('POST', '/test-sessions/{session}/reset-db'): ('action', '/testenv/project/{project}', 'testenv-reset-db'),
    ('POST', '/test-sessions/{session}/resume'): ('action', '/testenv/sessions/{session}', 'testenv-resume'),
    ('DELETE', '/test-sessions/{session}'): ('action', '/testenv/project/{project}', 'testenv-destroy'),
    ('POST', '/test-sessions/{session}/snapshot'): ('action', '/testenv/project/{project}', 'testenv-snapshot'),
    ('POST', '/snapshots'): ('action', '/testenv/project/{project}', 'testenv-snapshot'),
    ('GET', '/media-sets'): ('link', '/testenv/project/{project}', 'testenv-media'),
    ('POST', '/media-sets/refresh'): ('action', '/testenv/project/{project}', 'testenv-media'),
    ('GET', '/runs'): ('link', '/testenv/project/{project}', '/testenv/runs/{run}'),
    ('POST', '/runs'): ('action', '/testenv/project/{project}', 'testenv-run'),
    ('GET', '/runs/{run}'): ('page', '/testenv/runs/{run}'),
    ('GET', '/runs/{run}/log'): ('page', '/testenv/runs/{run}/log'),
    ('POST', '/runs/{run}/cancel'): ('action', '/testenv/runs/{running}', 'testenv-cancel'),
    ('GET', '/runs/{run}/artifacts/{name}'): ('link', '/testenv/runs/{run}', '/testenv/runs/{run}/artifacts/001-trace.zip'),
    ('POST', '/setup/update'): ('action', '/update', 'update-setup'),
    ('GET', '/setup/update/{job}'): ('job', '/job/{job}'),
    ('POST', '/server/update'): ('action', '/update', 'update'),
    ('GET', '/server/update/{job}'): ('job', '/job/{job}'),
    ('GET', '/projects/{project}/targets'): ('link', '/project/{project}', 'Target file'),
    ('GET', '/projects/{project}/targets/{job}'): ('job', '/job/{job}'),
    ('POST', '/projects/{project}/branch'): ('action', '/project/{project}', 'project-branch'),
    ('GET', '/projects/{project}/branch/{job}'): ('job', '/job/{job}'),
    ('POST', '/projects'): ('action', '/projects/new', 'add-project'),
    ('POST', '/projects/{project}/targets'): ('action', '/project/{project}', 'project-target'),
    ('DELETE', '/projects/{project}/targets/{environment}'): ('action', '/project/{project}', 'project-target'),
    ('GET', '/jobs/{job}'): ('job', '/job/{job}'),
    ('POST', '/projects/{project}/backup-policy'): ('action', '/project/{project}', 'backup-policy'),
    ('DELETE', '/projects/{project}'): ('action', '/project/{project}', 'remove-project'),
    ('GET', '/runners'): ('page', '/runners'),
    ('POST', '/runners'): ('action', '/runners/new', 'install-runner'),
    ('DELETE', '/runners/{runner}'): ('action', '/runners/github/bigsant', 'remove-runner'),
    ('GET', '/test-hosts/check'): ('link', '/testenv/settings', '/testenv/settings/check'),
    ('POST', '/projects/{project}/pipelines'): ('action', '/project/{project}', 'pipeline'),
}
# A request field whose form field has another name, or is in another action's form of the page: (route, field) -> the
# form's name, or (action, name).
WEB_FIELD_NAMES = {('/test-sessions', 'ttl_minutes'): 'ttl', ('/setup/update', 'tag'): 'setup_tag',
                   ('/setup/update', 'ref'): ('update', 'setup_ref'), ('/server/update', 'ref'): 'server_ref',
                   ('/snapshots', 'environment'): 'target', ('/runners', 'name'): 'runner_name'}


class WebUiTest(Worker):
    def setUp(self):
        super().setUp()
        self.stub("sudo", SUDO_STUB)
        self.library.mkdir()
        (self.library / "install.env").write_text("VERSION=v0.4.0\nCHECKOUT=/home/admin/setup-server\nADMIN=admin\n")
        self.api = FakeBitbucket()
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        self.state = self.root / "state"
        self.log = self.tree.root / "ui-actions.log"
        self.sbin = self.root / "sbin"
        self.sbin.mkdir()
        (self.sbin / "setup-server-metrics").write_text("#!/bin/sh\n" + METRICS_STUB)
        (self.sbin / "setup-server-metrics").chmod(0o755)
        self.port = self.start()

    def environment(self, **settings):
        environment = {key: value for key, value in os.environ.items() if "proxy" not in key.lower()}
        return {**environment, "PATH": f"{self.bin}:{os.environ['PATH']}", "SETUP_SERVER_ROOT": str(self.tree.root),
                "SETUP_SERVER_LIBRARY": str(self.library), "STATE_DIRECTORY": str(self.state),
                "SERVER_STATUS": str(ROOT / "bin/server-status"), "TEST_SESSION": str(ROOT / "bin/test-session"),
                "SETUP_SERVER_HANDOFF": str(self.root / "handoff"), "UI_USER": "admin", "UI_PASSWORD_HASH": PASSWORD_HASH,
                "UI_PORT": "0", "BITBUCKET_API": f"http://127.0.0.1:{self.api.server_port}/2.0",
                "BITBUCKET_ACCESS_TOKEN_ALPHA_SHOP": PROJECT_TOKEN, "BITBUCKET_ACCESS_TOKEN": GENERAL_TOKEN,
                "SETUP_SERVER_SBIN": str(self.sbin), "SETUP_SERVER_CONFIG": str(self.root / "config"),
                # bin/test-session only (the sudo stub): its /proc (MemAvailable) and its PATH, whose git hangs in a clone.
                "TS_PROC": str(self.root / "tsproc"), "TS_PATH": f"{self.root / 'tsbin'}:{self.bin}:{os.environ['PATH']}", **settings}

    def start(self, **settings):
        self.stderr = self.root / "ui.stderr"
        output = open(self.stderr, "w")
        self.addCleanup(output.close)
        process = subprocess.Popen([str(ROOT / "bin/web-ui")], env=self.environment(**settings), stderr=output, text=True)
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.terminate)
        for _ in range(100):
            match = re.search(r"listening on 127\.0\.0\.1:(\d+)", self.stderr.read_text())
            if match or process.poll() is not None:
                break
            time.sleep(0.05)
        self.assertIsNotNone(match, self.stderr.read_text())
        return int(match[1])

    def request(self, method, path, form=None, login=("admin", PASSWORD), headers=None, raw=False):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        sent = {"Host": f"127.0.0.1:{self.port}", **(headers or {})}
        if login:
            sent["Authorization"] = "Basic " + base64.b64encode(f"{login[0]}:{login[1]}".encode()).decode()
        body = urlencode(form) if form is not None else None
        if body is not None:
            sent["Content-Type"] = "application/x-www-form-urlencoded"
        connection.request(method, path, body=body, headers=sent)
        response = connection.getresponse()
        data = response.read()
        result = response.status, dict(response.getheaders()), data.decode(errors="replace" if raw else "strict")
        if raw:
            result = (*result[:2], data)
        connection.close()
        return result

    def csrf(self):
        status, _, body = self.request("GET", "/actions")
        self.assertEqual(status, 200, body)
        return re.search(r'name="csrf" value="([0-9a-f]+)"', body)[1]

    def preview(self, action, **fields):
        return self.request("POST", "/preview", {"csrf": self.csrf(), "action": action, **fields})

    def confirm(self, body):
        """POST the preview's "Run" form; the job's page when it is done (or the reply)."""
        pending = re.search(r'name="pending" value="([^"]+)"', body)
        self.assertIsNotNone(pending, body)
        status, headers, reply = self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending[1]})
        if status != 303:
            return status, reply
        for _ in range(200):
            status, _, page = self.request("GET", headers["Location"])
            if 'class="chip run"' not in page:  # the running job's state chip, not a word other text may contain
                return status, page
            time.sleep(0.05)
        self.fail("the job did not finish")

    def sudo_calls(self, pattern=None):
        return [call for call in self.calls("sudo") if pattern is None or pattern in call]

    def everything_written(self):
        """Every file the UI wrote and everything it printed: where a secret must never be."""
        texts = [self.stderr.read_text(), self.log.read_text() if self.log.exists() else ""]
        for path in self.state.rglob("*") if self.state.exists() else []:
            if path.is_file():
                texts.append(path.read_text(errors="replace"))
        return "\n".join(texts)

    # --- Access ----------------------------------------------------------------------------------
    def test_every_request_needs_the_login(self):
        # A browser without a session goes to the login page; no WWW-Authenticate, so no browser login dialog.
        status, headers, body = self.request("GET", "/access?q=x", login=None)
        self.assertEqual((status, headers.get("Location")), (303, "/login?next=/access%3Fq%3Dx"))
        self.assertNotIn("WWW-Authenticate", headers)
        for login in (("admin", "wrong-password"), ("root", PASSWORD), ("admin", "")):
            with self.subTest(login=login):
                status, headers, body = self.request("GET", "/", login=login)
                self.assertEqual(status, 401)
                self.assertNotIn("WWW-Authenticate", headers)
                self.assertNotIn("alpha_shop", body)
        self.assertEqual(self.request("GET", "/ui.css", login=None)[0], 200)  # the login page's look; nothing secret
        self.assertEqual(self.request("POST", "/preview", {"action": "add-project"}, login=None)[0], 401)
        self.assertEqual(self.request("GET", "/")[0], 200)
        # A name rebound to 127.0.0.1 is not this UI's: refused before the login is even looked at.
        self.assertEqual(self.request("GET", "/", headers={"Host": "attacker.example"})[0], 400)
        self.assertEqual(self.request("GET", "/", headers={"Host": f"localhost:{self.port}"})[0], 200)
        self.assertNotIn(PASSWORD, self.everything_written())
        self.assertIn("wrong login (401)", self.stderr.read_text())

    # --- Users, groups and sessions --------------------------------------------------------------
    def login(self, user, password, target="/"):
        """The session cookie of a login on the login page (the reply's headers too)."""
        status, headers, body = self.request("POST", "/login", {"user": user, "password": password, "next": target}, login=None)
        self.assertEqual(status, 303, body)
        return re.match(r"ops_session=([^;]+);", headers["Set-Cookie"])[1], headers

    def as_session(self, method, path, cookie, form=None):
        return self.request(method, path, form, login=None, headers={"Cookie": f"ops_session={cookie}"})

    def token_of(self, cookie):
        return re.search(r'name="csrf" value="([0-9a-f]+)"', self.as_session("GET", "/account", cookie)[2])[1]

    def add_user(self, name, password, groups, **fields):
        form = {"csrf": self.csrf(), "new": "1", "name": name, "password": password, "repeat": password,
                **{f"group:{group}": "1" for group in groups}, **fields}
        return self.request("POST", "/users/save", form)

    def test_the_login_page_opens_a_session_and_logout_ends_it(self):
        status, _, page = self.request("GET", "/login?next=/files", login=None)
        self.assertEqual(status, 200)
        self.assertIn('action="/login"', page)
        self.assertIn('name="next" value="/files"', page)
        status, _, page = self.request("POST", "/login", {"user": "admin", "password": "wrong-password"}, login=None)
        self.assertEqual(status, 401)
        self.assertIn("Wrong name or password", page)
        cookie, headers = self.login("admin", PASSWORD, "/files")
        self.assertEqual(headers["Location"], "/files")
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Lax", headers["Set-Cookie"])
        self.assertNotIn("Secure", headers["Set-Cookie"])  # plain http on 127.0.0.1 (an SSH tunnel)
        self.assertIn("Secure", self.request("POST", "/login", {"user": "admin", "password": PASSWORD}, login=None,
                                             headers={"X-Forwarded-Proto": "https"})[1]["Set-Cookie"])
        status, _, page = self.as_session("GET", "/", cookie)
        self.assertEqual(status, 200)
        self.assertIn('href="/account">admin</a>', page)
        self.assertIn('action="/logout"', page)
        # Only the cookie's sha256 is kept; the password never.
        self.assertNotIn(cookie, self.everything_written())
        self.assertNotIn(PASSWORD, self.everything_written())
        self.assertEqual(self.as_session("GET", "/login", cookie)[1].get("Location"), "/")
        # A login leads only to a page of this UI.
        for target in ("//attacker.example/", "https://attacker.example/", "/login", "/\\attacker.example"):
            with self.subTest(target=target):
                self.assertEqual(self.login("admin", PASSWORD, target)[1]["Location"], "/")
        status, headers, _ = self.as_session("POST", "/logout", cookie, {"csrf": self.token_of(cookie)})
        self.assertEqual((status, headers["Location"]), (303, "/login"))
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual(self.as_session("GET", "/", cookie)[0], 303)
        self.assertIn("user=admin client=127.0.0.1 users login", self.log.read_text())
        self.assertIn("users logout", self.log.read_text())

    def test_wrong_logins_from_one_client_must_wait(self):
        for _ in range(10):
            self.assertEqual(self.request("POST", "/login", {"user": "admin", "password": "wrong-password"}, login=None)[0], 401)
        status, headers, _ = self.request("POST", "/login", {"user": "admin", "password": PASSWORD}, login=None)
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)
        self.assertEqual(self.request("GET", "/", login=("admin", "wrong-password"))[0], 429)
        self.assertIn("too many wrong logins (429)", self.stderr.read_text())
        # Behind the LAN proxy each device counts for itself: another one still logs in.
        lan = lambda address, password: self.request("POST", "/login", {"user": "admin", "password": password}, login=None,
                                                     headers={"X-Real-IP": address})[0]
        for _ in range(10):
            self.assertEqual(lan("192.168.10.50", "wrong-password"), 401)
        self.assertEqual(lan("192.168.10.50", PASSWORD), 429)
        self.assertEqual(lan("192.168.10.51", PASSWORD), 303)

    def test_the_first_start_makes_the_groups_and_the_ui_env_login_an_administrator(self):
        status, _, page = self.request("GET", "/users")
        self.assertEqual(status, 200)
        for title in ("Administrators", "Operators", "Viewers"):
            self.assertIn(title, page)
        self.assertIn('href="/users/admin"', page)
        stored = json.loads((self.state / "accounts.json").read_text())
        self.assertEqual(stored["users"]["admin"]["groups"], ["administrators"])
        self.assertEqual(stored["users"]["admin"]["password"], PASSWORD_HASH)
        self.assertEqual(oct((self.state / "accounts.json").stat().st_mode & 0o777), "0o600")

    def test_groups_decide_what_a_user_sees_and_runs(self):
        form = {"csrf": self.csrf(), "group": "", "title": "Žiūrovai", "level:overview": "view", "level:logs": "view"}
        status, headers, body = self.request("POST", "/groups/save", form)
        self.assertEqual((status, headers.get("Location")), (303, "/groups/ziurovai?saved=1"), body)
        self.assertEqual(self.add_user("jonas", "jono-slaptazodis-1", ["ziurovai"], full_name="Jonas Jonaitis")[0], 303)
        jonas = ("jonas", "jono-slaptazodis-1")
        status, _, page = self.request("GET", "/", login=jonas)
        self.assertEqual(status, 200)
        self.assertIn('href="/logs"', page)
        self.assertNotIn('href="/access"', page)
        self.assertNotIn('action="/preview"', page)  # view only: no action forms
        self.assertIn("View only", page)
        for path in ("/access", "/files", "/update", "/actions", "/users", "/users/admin", "/worker-metrics"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path, login=jonas)[0], 403)
        token = re.search(r'name="csrf" value="([0-9a-f]+)"', page)[1]
        status, _, body = self.request("POST", "/preview", {"csrf": token, "action": "unit", "unit": "runner",
                                                            "operation": "restart"}, login=jonas)
        self.assertEqual(status, 403, body)
        self.assertEqual(self.request("POST", "/users/save", {"csrf": token, "new": "1", "name": "x"}, login=jonas)[0], 403)
        self.assertEqual(self.sudo_calls("server-unit"), [])
        # "manage" on the overview: its actions run; a group the user gains counts at once.
        form = {"csrf": self.csrf(), "group": "ziurovai", "title": "Žiūrovai", "level:overview": "manage", "level:logs": "view"}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        status, _, body = self.request("POST", "/preview", {"csrf": token, "action": "unit", "unit": "runner",
                                                            "operation": "restart"}, login=jonas)
        self.assertEqual(status, 200, body)
        self.assertIn("user=admin client=127.0.0.1 users group ziurovai: created overview=view logs=view", self.log.read_text())
        self.assertNotIn("jono-slaptazodis-1", self.everything_written())

    def test_an_administrator_always_remains(self):
        self.assertEqual(self.request("POST", "/users/save", {"csrf": self.csrf(), "name": "admin", "disabled": "1",
                                                              "group:administrators": "1"})[0], 400)
        status, _, body = self.request("POST", "/users/save", {"csrf": self.csrf(), "name": "admin", "group:operators": "1"})
        self.assertEqual(status, 400)
        self.assertIn("At least one enabled user", body)
        self.assertEqual(self.request("POST", "/users/delete", {"csrf": self.csrf(), "name": "admin"})[0], 400)
        self.assertEqual(self.request("POST", "/groups/delete", {"csrf": self.csrf(), "group": "administrators"})[0], 400)
        self.assertEqual(self.request("POST", "/groups/save", {"csrf": self.csrf(), "group": "administrators",
                                                               "title": "Everyone"})[0], 400)
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertIn("users user admin: refused (", self.log.read_text())
        # With a second administrator the first may go; a disabled user's sessions end at once.
        self.assertEqual(self.add_user("ona", "onos-slaptazodis-1", ["administrators"])[0], 303)
        cookie, _ = self.login("ona", "onos-slaptazodis-1")
        self.assertEqual(self.request("POST", "/users/save", {"csrf": self.csrf(), "name": "ona", "disabled": "1",
                                                              "group:administrators": "1"})[0], 303)
        self.assertEqual(self.as_session("GET", "/", cookie)[0], 303)
        self.assertEqual(self.request("GET", "/", login=("ona", "onos-slaptazodis-1"))[0], 401)

    # --- The API for agents ----------------------------------------------------------------------
    def api_call(self, path, token=None, method="GET", login=None, headers=None):
        """(status, headers, JSON) of an API request with a Bearer token (or a Basic login)."""
        sent = {**({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})}
        status, replied, body = self.request(method, path, login=login, headers=sent)
        try:
            return status, replied, json.loads(body)
        except ValueError:
            self.fail(f"{method} {path}: not JSON ({status}): {body[:300]}")

    def new_token(self, name, groups):
        form = {"csrf": self.csrf(), "new": "1", "name": name, **{f"group:{group}": "1" for group in groups}}
        status, _, page = self.request("POST", "/tokens/save", form)
        self.assertEqual(status, 200, page)
        return re.search(r"ops_[A-Za-z0-9_-]{43}", page)[0], page

    def agents_group(self, **levels):
        form = {"csrf": self.csrf(), "group": "", "title": "Agents", **{f"level:{key}": level for key, level in levels.items()}}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        return "agents"

    def test_api_tokens_are_made_on_the_users_page_and_shown_once(self):
        group = self.agents_group(overview="view", projects="view")
        token, page = self.new_token("agent-1", [group])
        self.assertIn("shown only this once", page)
        self.assertIn(f"Authorization: Bearer $OPS_TOKEN", page)
        self.assertEqual(page.count(token), 2, "the token and the export line: nowhere else")
        # Only its sha256 is kept; the token is in no file, log or output of the UI.
        accounts = json.loads((self.state / "accounts.json").read_text())
        self.assertEqual(accounts["tokens"]["agent-1"]["groups"], ["agents"])
        self.assertEqual(accounts["tokens"]["agent-1"]["digest"], hashlib.sha256(token.encode()).hexdigest())
        self.assertNotIn(token, self.everything_written())
        self.assertIn("users token agent-1: created groups=agents disabled=no", self.log.read_text())
        # The Users page lists it (never the token); its own page shows it without the token.
        users = self.request("GET", "/users")[2]
        self.assertIn('<h2 id="tokens">API tokens</h2>', users)
        self.assertIn('href="/tokens/agent-1"', users)
        self.assertIn("Overview, Projects", users)
        self.assertNotIn(token, users)
        status, _, settings = self.request("GET", "/tokens/agent-1")
        self.assertEqual(status, 200)
        self.assertNotIn(token, settings)
        self.assertIn('action="/tokens/regenerate"', settings)
        self.assertEqual(self.api_call("/api/v1", token)[2]["caller"], {"kind": "token", "name": "agent-1"})
        self.assertIsNotNone(json.loads((self.state / "accounts.json").read_text())["tokens"]["agent-1"].get("last_used"))
        # Regenerated: a new one, the old one refused at once.
        status, _, page = self.request("POST", "/tokens/regenerate", {"csrf": self.csrf(), "name": "agent-1"})
        self.assertEqual(status, 200, page)
        newer = re.search(r"ops_[A-Za-z0-9_-]{43}", page)[0]
        self.assertNotEqual(newer, token)
        self.assertEqual(self.api_call("/api/v1", token)[0], 401)
        self.assertEqual(self.api_call("/api/v1", newer)[0], 200)
        # Disabled: refused; enabled again: works; deleted: refused and gone.
        form = {"csrf": self.csrf(), "name": "agent-1", "group:agents": "1", "disabled": "1"}
        self.assertEqual(self.request("POST", "/tokens/save", form)[1].get("Location"), "/tokens/agent-1?saved=1")
        self.assertEqual(self.api_call("/api/v1", newer)[0], 401)
        form.pop("disabled")
        self.request("POST", "/tokens/save", form)
        self.assertEqual(self.api_call("/api/v1", newer)[0], 200)
        self.assertEqual(self.request("POST", "/tokens/save", {"csrf": self.csrf(), "new": "1", "name": "agent-1"})[0], 400)
        self.assertEqual(self.request("POST", "/tokens/save", {"csrf": self.csrf(), "new": "1", "name": "new"})[0], 400)
        self.assertEqual(self.request("POST", "/tokens/save", {"csrf": self.csrf(), "new": "1", "name": "x", "group:nope": "1"})[0], 400)
        self.assertEqual(self.request("POST", "/tokens/delete", {"csrf": self.csrf(), "name": "agent-1"})[1].get("Location"),
                         "/users?saved=1#tokens")
        self.assertEqual(self.api_call("/api/v1", newer)[0], 401)
        self.assertEqual(self.request("GET", "/tokens/agent-1")[0], 404)
        # A deleted group leaves the tokens too; only "Users: manage" makes tokens.
        token, _ = self.new_token("agent-2", [group])
        self.assertEqual(self.request("POST", "/groups/delete", {"csrf": self.csrf(), "group": group})[0], 303)
        self.assertEqual(json.loads((self.state / "accounts.json").read_text())["tokens"]["agent-2"]["groups"], [])
        self.assertEqual(self.api_call("/api/v1/projects", token)[0], 403)
        self.assertEqual(self.add_user("jonas", "jono-slaptazodis-1", ["viewers"])[0], 303)
        jonas = ("jonas", "jono-slaptazodis-1")
        self.assertEqual(self.request("GET", "/tokens/new", login=jonas)[0], 403)
        csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', self.request("GET", "/", login=jonas)[2])[1]
        self.assertEqual(self.request("POST", "/tokens/save", {"csrf": csrf, "new": "1", "name": "mine"}, login=jonas)[0], 403)
        self.assertNotIn(newer, self.everything_written())

    def test_the_api_needs_a_token_and_reads_only_what_its_groups_give(self):
        token, _ = self.new_token("watcher", [self.agents_group(overview="view")])
        status, headers, body = self.api_call("/api/v1/projects")
        self.assertEqual((status, body["status"]), (401, 401))
        self.assertEqual(headers["WWW-Authenticate"], 'Bearer realm="Server OPS"')
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.api_call("/api/v1/projects", "ops_" + "x" * 43)[0], 401)
        self.assertEqual(self.api_call("/api/v1/projects", "not-a-token")[0], 401)
        self.assertIn("wrong login (401)", self.stderr.read_text())
        # A browser session is no API login (no cookie counts there).
        cookie, _ = self.login("admin", PASSWORD)
        self.assertEqual(self.api_call("/api/v1", headers={"Cookie": f"ops_session={cookie}"})[0], 401)
        # The token's groups: the overview, not the projects.
        status, _, index = self.api_call("/api/v1", token)
        self.assertEqual(status, 200)
        self.assertEqual(index["permissions"], {"overview": "view"})
        allowed = {item["path"]: item["allowed"] for item in index["endpoints"]}
        self.assertTrue(allowed["/api/v1/overview"])
        self.assertFalse(allowed["/api/v1/projects"])
        self.assertEqual(self.api_call("/api/v1/overview", token)[0], 200)
        status, _, body = self.api_call("/api/v1/projects", token)
        self.assertEqual(status, 403)
        self.assertIn('"Projects" needs the permission "view"', body["error"])
        self.assertEqual(self.api_call("/api/v1/projects/alpha_shop/pipelines", token)[0], 403)
        # Basic auth of a user works as on the pages; unknown paths and projects are 404.
        self.assertEqual(self.api_call("/api/v1/projects/", login=("admin", PASSWORD))[0], 200)
        self.assertEqual(self.api_call("/api/v1/nothing", token)[0], 404)
        self.assertEqual(self.api_call("/api/v2", token)[0], 404)
        self.assertEqual(self.api_call("/api/v1/projects/no-such", login=("admin", PASSWORD))[0], 404)
        # A read route takes GET only (/projects also POST, an action): 405; a rebound Host is refused.
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            with self.subTest(method=method):
                status, headers, body = self.api_call("/api/v1/overview", token, method=method)
                self.assertEqual((status, headers.get("Allow")), (405, "GET, HEAD"))
        self.assertEqual(self.api_call("/api/v1/projects", token, method="PUT")[1].get("Allow"), "GET, HEAD, POST")
        self.assertEqual(self.api_call("/api/v1", token, headers={"Host": "attacker.example"})[0], 400)
        # Every request is logged, the token never.
        lines = (self.state / "api-access.log").read_text().splitlines()
        self.assertTrue(any(line.endswith("GET /api/v1/overview 200") and "token=watcher client=127.0.0.1" in line for line in lines), lines)
        self.assertTrue(any(line.endswith("GET /api/v1/projects 403") for line in lines))
        self.assertTrue(any("caller=-" in line and line.endswith("GET /api/v1/projects 401") for line in lines))
        self.assertTrue(any(line.endswith("DELETE /api/v1/overview 405") for line in lines))
        self.assertNotIn(token, self.everything_written())

    def test_the_api_shows_deploys_backups_and_what_needs_a_look(self):
        (self.tree.projects / "alpha_shop/app/env/common.env").write_text("PROJECT_NAME=alpha\nTEST_DB_DEFAULT=backup:prod\n")
        token, _ = self.new_token("agent", [self.agents_group(overview="view", projects="view")])
        status, _, body = self.api_call("/api/v1/projects?fresh=1", token)
        self.assertEqual(status, 200, body)
        projects = {item["name"]: item for item in body["projects"]}
        self.assertEqual(set(projects), {"alpha_shop", "beta_docker", "shop-two"})
        alpha = projects["alpha_shop"]
        self.assertEqual(alpha["repository"], "git@bitbucket.org:example-team/alpha_shop.git")
        prod = alpha["environments"][0]
        self.assertEqual((prod["name"], prod["mode"], prod["state"], prod["problems"]), ("prod", "docker", "ok", []))
        last = prod["last_deploy"]
        self.assertEqual((last["ref"], last["at"], last["succeeded"], last["rollback"]), ("v1.0.0", "2026-10-06T08:30:00Z", True, True))
        self.assertEqual(prod["last_successful_deploy"]["ref"], "v1.0.0")
        self.assertEqual(prod["deploy_count"], 2)
        self.assertEqual(alpha["last_deploy_at"], "2026-10-06T08:30:00Z")
        self.assertEqual(alpha["test_db_default"], "backup:prod")
        self.assertIsNone(projects["beta_docker"]["test_db_default"])
        self.assertEqual(prod["backup_policy"], {"db-short": "daily", "db-full": "weekly", "files": "daily"})
        short = prod["backups"]["db-short"]
        self.assertEqual((short["count"], short["size_bytes"]), (3, 4096))
        self.assertAlmostEqual(short["age_seconds"], 7200, delta=120)
        self.assertRegex(short["newest_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIsNone(prod["backups"]["db-full"])
        self.assertEqual(prod["ui"], "/project/alpha_shop")
        self.assertNotIn("target", prod, "the list stays short; one project's detail has the target")
        # One project: the target and the containers too.
        status, _, alpha = self.api_call("/api/v1/projects/alpha_shop", token)
        self.assertEqual(status, 200)
        self.assertEqual(alpha["test_db_default"], "backup:prod")
        prod = alpha["environments"][0]
        self.assertEqual(alpha["test_db_kinds"], ["db", "db-short"])
        self.assertIn("fresh-full", prod["backups"])
        self.assertEqual(prod["target"]["mode"], "docker")
        self.assertFalse(prod["target"]["remote"])
        self.assertIn({"name": "alpha-prod-php-fpm", "state": "running", "status": "Up 3 hours (healthy)", "health": "healthy"},
                      prod["containers"])
        beta = self.api_call("/api/v1/projects/beta_docker", token)[2]["environments"][0]
        self.assertEqual((beta["target"]["ssh"], beta["target"]["path"], beta["target"]["docker_context"]),
                         ("deploy@shop.example", "/home/deploy/shop", "setup-beta_docker-stage"))
        # What needs a look: the Overview's list as plain text, each with where to act.
        status, _, overview = self.api_call("/api/v1/overview", token)
        self.assertEqual(status, 200)
        self.assertIn({"level": "bad", "kind": "server", "text": "setup-server-backup.service: the last run failed (exit-code)",
                       "ui": "/logs"}, overview["attention"])
        units = {unit["name"]: unit for unit in overview["units"]}
        self.assertEqual(units["setup-server-runner.service"]["active"], "active")
        self.assertFalse(units["setup-server-metrics.service"]["loaded"])
        self.assertEqual(overview["projects"], {"count": 3, "environments": 3})
        self.assertIsNotNone(overview["disk"]["available_bytes"])
        # The Backups page as a list: the late or missing first.
        status, _, backups = self.api_call("/api/v1/backups", token)
        self.assertEqual(status, 200)
        rows = {(row["project"], row["environment"]): row for row in backups["environments"]}
        self.assertEqual(rows[("alpha_shop", "prod")]["policy_text"], "DB short daily · DB full weekly")
        self.assertEqual(rows[("alpha_shop", "prod")]["newest"]["db-short"]["count"], 3)
        self.assertEqual(rows[("alpha_shop", "prod")]["state"], "ok")
        self.assertEqual(rows[("alpha_shop", "prod")]["ui"], "/project/alpha_shop#backup-prod")
        self.assertEqual(backups["late_or_missing"], sum(1 for row in backups["environments"] if row["state"] == "bad"))
        # Late backups: problems in the project's words; a stale DB short series makes the environment bad.
        for path in (self.tree.projects / "alpha_shop/app/.generated/backups").glob("worker-*"):
            os.utime(path, (time.time() - 40 * 3600, time.time() - 40 * 3600))
        prod = self.api_call("/api/v1/projects?fresh=1", token)[2]["projects"]
        prod = next(item for item in prod if item["name"] == "alpha_shop")["environments"][0]
        self.assertEqual((prod["state"], prod["problems"]), ("bad", ["old DB short backup"]))
        rows = self.api_call("/api/v1/backups", token)[2]["environments"]
        self.assertEqual((rows[0]["project"], rows[0]["state"], rows[0]["problems"]), ("alpha_shop", "bad", ["old DB short backup"]))
        # No secret in any answer: env values, Bitbucket tokens, passwords.
        answers = "".join(self.request("GET", path, headers={"Authorization": f"Bearer {token}"})[2] for path in (
            "/api/v1", "/api/v1/overview", "/api/v1/projects", "/api/v1/projects/alpha_shop", "/api/v1/backups",
            "/api/v1/projects/alpha_shop/pipelines", "/api/v1/projects/alpha_shop/pull-requests"))
        for secret in ("never-shown-password", PROJECT_TOKEN, GENERAL_TOKEN, PASSWORD, PASSWORD_HASH, token):
            self.assertNotIn(secret, answers)

    def test_the_api_lists_deploys_and_then_only_what_changed(self):
        token, _ = self.new_token("poller", [self.agents_group(projects="view")])
        self.assertEqual(self.api_call("/api/v1/deploys")[0], 401)
        status, headers, body = self.api_call("/api/v1/deploys", token)
        self.assertEqual(status, 200, body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual([(item["project"], item["environment"], item["ref"]) for item in body["deploys"]],
                         [("alpha_shop", "prod", "v1.1.0"), ("alpha_shop", "prod", "v1.0.0")], "oldest first")
        first = body["deploys"][1]
        self.assertEqual({key: first[key] for key in ("mode", "commit", "at", "succeeded", "outcome", "rollback", "attempt")},
                         {"mode": "docker", "commit": "a" * 40, "at": "2026-10-06T08:30:00Z", "succeeded": True,
                          "outcome": "succeeded", "rollback": True, "attempt": None})
        self.assertRegex(first["id"], r"^d[0-9a-f]{20}$")
        cursor = body["cursor"]
        self.assertRegex(cursor, r"^[0-9a-f]{12}\.2$")
        self.assertEqual((body["more"], body["reset"], body["gap"]), (False, False, False))
        # Nothing new: nothing; the same cursor back.
        body = self.api_call(f"/api/v1/deploys?since={cursor}", token)[2]
        self.assertEqual((body["deploys"], body["cursor"]), ([], cursor))
        # A deploy starts (recorded as incomplete), then completes: each comes once, the second under the same id.
        directory = self.tree.projects / "alpha_shop/app"
        running = entry("v1.2.0", "c" * 40, "2026-10-07T09:00:00+00:00", attempt="manual-9", failed="incomplete")
        history = [entry("v1.1.0", "b" * 40, "2026-10-05T10:00:00+00:00"),
                   entry("v1.0.0", "a" * 40, "2026-10-06T08:30:00+00:00", rollback=True)]
        self.tree.deployments(directory, "prod", history + [running])
        body = self.api_call(f"/api/v1/deploys?since={cursor}&fresh=1", token)[2]
        self.assertEqual([(item["ref"], item["outcome"], item["succeeded"], item["attempt"]) for item in body["deploys"]],
                         [("v1.2.0", "incomplete", False, "manual-9")])
        started, cursor = body["deploys"][0]["id"], body["cursor"]
        self.tree.deployments(directory, "prod", history + [{**running, "failed": None, "health": "ok"}])
        body = self.api_call(f"/api/v1/deploys?since={cursor}&fresh=1", token)[2]
        self.assertEqual([(item["id"], item["outcome"], item["health"]) for item in body["deploys"]], [(started, "succeeded", "ok")])
        # limit pages through; more tells there is more.
        everything = self.api_call(f"/api/v1/deploys?since={cursor.split('.')[0]}.0", token)[2]
        self.assertEqual(len(everything["deploys"]), 4)
        page = self.api_call(f"/api/v1/deploys?since={cursor.split('.')[0]}.0&limit=3", token)[2]
        self.assertEqual((len(page["deploys"]), page["more"]), (3, True))
        rest = self.api_call(f"/api/v1/deploys?since={page['cursor']}&limit=3", token)[2]
        self.assertEqual(([item["id"] for item in rest["deploys"]], rest["more"]), ([started], False))
        # Kept across restarts (a file); a cursor of another journal gets everything kept, with reset.
        self.assertTrue((self.state / "deploy-journal.json").is_file())
        body = self.api_call("/api/v1/deploys?since=000000000000.5", token)[2]
        self.assertEqual((len(body["deploys"]), body["reset"]), (4, True))
        for wrong in ("since=x", "since=abc.1", "limit=0", "limit=1001", "limit=x"):
            self.assertEqual(self.api_call(f"/api/v1/deploys?{wrong}", token)[0], 400, wrong)
        self.assertEqual(self.api_call("/api/v1/deploys", token, method="POST")[0], 405)
        self.assertIn("token=poller", (self.state / "api-access.log").read_text())

    def test_the_api_reads_pipelines_and_pull_requests_from_bitbucket(self):
        token, _ = self.new_token("agent", [self.agents_group(projects="view")])
        status, _, body = self.api_call("/api/v1/projects/alpha_shop/pipelines", token)
        self.assertEqual(status, 200, body)
        self.assertEqual((body["provider"], body["repository"], body["error"]), ("bitbucket", "example-team/alpha_shop", None))
        run = body["runs"][0]
        self.assertEqual((run["build_number"], run["state"], run["result"], run["pipeline"], run["ref"]),
                         (41, "COMPLETED", "SUCCESSFUL", "deploy-production", "main"))
        self.assertEqual(run["url"], "https://bitbucket.org/example-team/alpha_shop/pipelines/results/41")
        status, _, body = self.api_call("/api/v1/projects/alpha_shop/pull-requests", token)
        self.assertEqual(status, 200, body)
        latest = body["latest"]
        self.assertEqual((latest["id"], latest["title"], latest["state"], latest["author"], latest["source_branch"],
                          latest["destination_branch"], latest["merge_commit"]),
                         (12, "Faster checkout", "MERGED", "Ona", "feature/checkout", "main", "abc123def456"))
        self.assertEqual(body["repositories"][0]["role"], "environment")
        self.assertEqual(len(body["repositories"][0]["pull_requests"]), 2)
        asked = [request for request in self.api.requests if "/pullrequests" in request[1]]
        self.assertEqual(asked[0][1], "/2.0/repositories/example-team/alpha_shop/pullrequests?state=OPEN&state=MERGED&state=DECLINED"
                                      "&state=SUPERSEDED&sort=-updated_on&pagelen=10")
        self.assertEqual(asked[0][2]["Authorization"], f"Bearer {PROJECT_TOKEN}")
        # Cached for a minute; ?fresh=1 asks again.
        self.api_call("/api/v1/projects/alpha_shop/pull-requests", token)
        self.assertEqual(len([request for request in self.api.requests if "/pullrequests" in request[1]]), 1)
        self.api_call("/api/v1/projects/alpha_shop/pull-requests?fresh=1", token)
        self.assertEqual(len([request for request in self.api.requests if "/pullrequests" in request[1]]), 2)
        # A GitHub project: a link to its Actions, nothing read; a redirect is an error, not followed.
        status, _, body = self.api_call("/api/v1/projects/beta_docker/pipelines", token)
        self.assertEqual((status, body["provider"], body["runs"]), (200, "github", None))
        self.assertEqual(body["link"], "https://github.com/BigSant/beta_docker/actions")
        self.assertIsNone(self.api_call("/api/v1/projects/beta_docker/pull-requests", token)[2]["repositories"][0]["pull_requests"])
        body = self.api_call("/api/v1/projects/shop-two/pipelines", token)[2]
        self.assertIsNone(body["runs"])
        self.assertIn("redirect not followed", body["error"])
        self.assertFalse(any(request[1].startswith("/elsewhere") for request in self.api.requests))

    def test_the_api_index_and_openapi_list_every_route(self):
        web_ui = load_web_ui()
        routes = [route for route, *_ in web_ui.API_ROUTES]
        writes = [(method, route) for method, route, *_ in web_ui.TESTENV_ROUTES]
        token, _ = self.new_token("agent", [self.agents_group(projects="view")])
        index = self.api_call("/api/v1/", token)[2]
        self.assertEqual([(item["method"], item["path"]) for item in index["endpoints"]],
                         [("GET", "/api/v1" + route) for route in routes] + [(method, "/api/v1" + route) for method, route in writes])
        self.assertTrue(all(item["description"] for item in index["endpoints"]))
        self.assertFalse(any(item["allowed"] for item in index["endpoints"] if (item["needs"] or "").startswith("testenv")))
        status, _, document = self.api_call("/api/v1/openapi.json", token)
        self.assertEqual(status, 200)
        self.assertEqual(document["openapi"], "3.1.0")
        self.assertEqual(sorted(document["paths"]), sorted({"/api/v1" + route for route in routes} | {"/api/v1" + route for _, route in writes}))
        self.assertEqual(sorted(document["paths"]["/api/v1/test-sessions/{session}"]), ["delete", "get"])
        schemas = document["components"]["schemas"]
        self.assertEqual(list(document["paths"]["/api/v1/projects/{project}/targets"]), ["get", "post"])
        self.assertEqual(sorted(document["paths"]["/api/v1/projects"]), ["get", "post"], "a read and an action share a path")
        self.assertNotIn("test", schemas["Targets"]["properties"])
        self.assertNotIn("test", schemas["Targets"]["required"])
        self.assertNotIn("host", schemas["SessionRequest"]["properties"])
        self.assertIn("host", schemas["Session"]["properties"])
        self.assertIn("no_test_host", schemas["Error"]["properties"]["reason"]["enum"])
        self.assertTrue({"cancelled", "deploy_locked", "client_run_id_conflict", "tombstones_full"} <=
                        set(schemas["Error"]["properties"]["reason"]["enum"]))
        self.assertIn("cancelling", schemas["Run"]["properties"]["status"]["enum"])
        for path, item in document["paths"].items():
            for method, operation in item.items():
                if "test-sessions" in path or "/runs" in path or "snapshots" in path:
                    self.assertIn("403", operation["responses"], f"{method} {path}")
        self.assertEqual(schemas["Error"]["properties"]["capacity"]["type"], "boolean")
        self.assertEqual(schemas["Error"]["properties"]["waiting_sessions"]["minimum"], 1)
        self.assertEqual(schemas["Run"]["properties"]["executed"]["type"], "boolean")
        self.assertIn("status", schemas["Run"]["required"])
        cancel = document["paths"]["/api/v1/runs/{run}/cancel"]["post"]
        self.assertNotIn("requestBody", cancel, "a cancel takes no body")
        self.assertEqual(sorted(cancel["responses"]), ["200", "400", "401", "403", "404", "503"])
        self.assertIn("409", document["paths"]["/api/v1/runs"]["post"]["responses"])
        self.assertNotIn("409", document["paths"]["/api/v1/runs/{run}"]["get"]["responses"])
        self.assertEqual(document["paths"]["/api/v1/runs/cancel"]["post"]["responses"]["200"]["content"]["application/json"]
                         ["schema"]["required"], ["cancelled", "run"])
        operations = [operation["operationId"] for path in document["paths"].values() for operation in path.values()]
        self.assertEqual(len(operations), len(set(operations)))
        self.assertEqual(document["paths"]["/api/v1/projects/{project}"]["get"]["parameters"][0]["name"], "project")

    def test_the_test_environments_api_needs_its_own_permission_and_logs_every_change(self):
        self.prepare_testenv()
        (self.root / "config/test-sessions.env").unlink()  # no acceptance of local sessions on this host
        reader, _ = self.new_token("reader", [self.agents_group(projects="view")])
        self.assertEqual(self.api_call("/api/v1/test-sessions", reader)[0], 403)
        self.assertEqual(self.api_call("/api/v1/runs", reader, method="POST")[0], 403)
        for method in ("POST", "DELETE", "PUT"):  # no credentials: 401 first, whatever the path or method
            self.assertEqual(self.request(method, "/api/v1/no-such-path", login=None)[0], 401, method)
        form = {"csrf": self.csrf(), "group": "", "title": "Testers", "level:testenv": "view"}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        watcher, _ = self.new_token("watcher", ["testers"])
        form = {"csrf": self.csrf(), "group": "", "title": "Testmakers", "level:testenv": "manage"}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        viewer, _ = self.new_token("viewer", ["testmakers"])
        status, _, body = self.api_call("/api/v1/test-sessions", watcher)
        self.assertEqual((status, body), (200, {"sessions": []}))
        self.assertEqual(self.api_call("/api/v1/test-sessions", watcher, method="POST")[0], 403)
        post = lambda path, body, method="POST": self.json_call(method, path, viewer, body)
        for field in ("host", "target", "test_host"):
            status, _, answer = post("/api/v1/test-sessions", {"project": "alpha_shop", field: "local"})
            self.assertEqual(status, 400, answer)
            self.assertIn("automatically", answer["error"])
        for bad in (True, "1024", 63, 2049):
            self.assertEqual(post("/api/v1/test-sessions", {"project": "alpha", "mock_memory_mb": bad})[0], 400)
        for bad in (True, "5000", 3967, 32769):
            self.assertEqual(post("/api/v1/test-sessions", {"project": "alpha", "memory_mb": bad})[0], 400)
        self.assertEqual(post("/api/v1/test-sessions?host=local", {"project": "alpha_shop"})[0], 400)
        self.assertEqual(self.sudo_calls("test-session create"), [])
        for bad in (None, "files", "full", "--manage", 42):
            self.assertEqual(post("/api/v1/test-sessions", {"project": "alpha_shop", "db_kind": bad})[0], 400)
        status, _, answer = post("/api/v1/test-sessions", {"project": "alpha_shop", "db": "backup:prod", "db_kind": "db"})
        self.assertEqual((status, answer.get("reason")), (409, "no_backup"))
        self.assertEqual(self.sudo_calls("backup-projects"), [])
        status, _, answer = post("/api/v1/test-sessions", {"project": "alpha_shop", "db": "backup:demo"})
        self.assertEqual((status, answer.get("reason")), (409, "no_backup"), "a backup session needs a backup here")
        status, _, answer = post("/api/v1/test-sessions", {"project": "alpha_shop", "db": "backup:prod"})
        self.assertEqual((status, answer.get("reason")), (503, "host_unconfigured"),
                         "the fixture's prod backup is found: the create goes on to the host's gates")
        self.assertEqual(post("/api/v1/test-sessions", {"project": "alpha_shop", "db": "backup:../x"})[0], 400)
        self.assertEqual(post("/api/v1/test-sessions", {"project": "nope", "db": "dataset:dev"})[0], 404)
        self.assertEqual(post("/api/v1/test-sessions", {"project": "alpha_shop", "db": "dataset:dev", "ttl_minutes": "x"})[0], 400)
        for body in ({"project": "--help", "db": "dataset:dev"}, {"project": "alpha_shop", "db": "dataset:dev", "env_ref": "--manage"}):
            status, _, answer = post("/api/v1/test-sessions", body)
            self.assertEqual(status, 400, answer)  # a value is a value, never an option (was 503)
        self.assertEqual(self.json_call("POST", "/api/v1/runs", viewer, None, raw=b"{not json")[0], 400)
        self.assertEqual(self.json_call("POST", "/api/v1/runs", viewer, None, raw=b"[" * 200000 + b"]" * 200000)[0], 400)
        self.assertEqual(self.json_call("POST", "/api/v1/runs", viewer, None, raw=b"{}", length=3 * 1024 * 1024)[0], 413)
        self.assertEqual(post("/api/v1/test-sessions/ts-0123456789ab", {}, "DELETE")[0], 404)
        self.assertEqual(self.api_call("/api/v1/test-sessions", viewer, method="PUT")[0], 405)
        for body in ({"project": "alpha_shop", "environment": "prod", "path": "/?token=sekret"},  # stage or live only
                     {"project": "alpha_shop", "environment": "stage", "path": "//169.254.169.254/latest/meta-data"},
                     {"project": "alpha_shop", "environment": "live", "path": "/", "patch": fixture_patch()}):
            status, _, answer = post("/api/v1/snapshots", body)
            self.assertEqual(status, 400, answer)
        self.assertEqual(post("/api/v1/test-sessions/ts-0123456789ab/snapshot", {"path": "/"})[0], 404)
        status, _, body = post("/api/v1/runs", {"target": "stage", "project": "alpha_shop", "client_run_id": "ci-7", "grep": "@cart",
                                                "patch": fixture_patch()})
        self.assertEqual((status, body.get("error", "")[:30]), (400, "patch goes with target test on"), body)
        status, _, body = post("/api/v1/runs", {"target": "stage", "project": "alpha_shop", "client_run_id": "ci-7", "grep": "@cart"})
        self.assertEqual(status, 202, body)
        run = body["run"]
        self.assertEqual((run["url"], run["grep"], run["grep_invert"], run["status"]),
                         ("https://stage.alpha.example", "^(?=.*(?:(?<!\\S)@stage(?!\\S)|(?<!\\S)@live(?!\\S)))(?=.*(?:@cart))",
                          "(?:(?<!\\S)@stage\\-write(?!\\S))", "queued"))
        status, _, again = post("/api/v1/runs", {"target": "stage", "project": "alpha_shop", "client_run_id": "ci-7"})
        self.assertEqual((status, again["run"]["id"], again["created"]), (200, run["id"], False))
        # The worker hangs in its git clone (tsbin/git): the cancel stops a run that is still going, every time.
        for _ in range(2):  # stopping is idempotent: the second answer is the same cancelled run
            status, _, stopped = self.json_call("POST", f"/api/v1/runs/{run['id']}/cancel", viewer, None, raw=b"")
            self.assertEqual((status, stopped["run"]["status"], stopped["run"]["executed"]), (200, "cancelled", False), stopped)
        self.assertEqual(post("/api/v1/runs/run-000000000000/cancel", {})[0], 404)
        time.sleep(0.5)
        status, _, shown = self.api_call(f"/api/v1/runs/{run['id']}", viewer)
        self.assertEqual((status, shown["run"]["id"], shown["run"]["status"]), (200, run["id"], "cancelled"))
        # A cancel by client_run_id that comes before its run: the run is never started.
        status, _, tomb = post("/api/v1/runs/cancel", {"project": "alpha_shop", "client_run_id": "registry-9"})
        self.assertEqual((status, tomb), (200, {"cancelled": True, "run": None}))
        status, _, late = post("/api/v1/runs", {"target": "stage", "project": "alpha_shop", "client_run_id": "registry-9"})
        self.assertEqual((status, late["reason"], "capacity" in late), (409, "cancelled", False), late)
        self.assertEqual(post("/api/v1/runs/cancel", {"project": "alpha_shop", "client_run_id": "registry-9"})[2], tomb)
        # An artifact streams with its size and type, once the helper has opened it; a run with roles needs "manage".
        artifacts = self.tree.root / "test-runs" / run["id"] / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        (artifacts / "001-test-failed-1.png").write_bytes(b"PNG fake!")
        record = json.loads((artifacts.parent / "run.json").read_text())
        record["artifacts"] = [{"name": "001-test-failed-1.png", "size": 9, "content_type": "image/png"},
                               {"name": "002-gone.zip", "size": 3, "content_type": "application/zip"}]
        (artifacts.parent / "run.json").write_text(json.dumps(record))
        status, headers, data = self.request("GET", f"/api/v1/runs/{run['id']}/artifacts/001-test-failed-1.png", login=None,
                                             headers={"Authorization": f"Bearer {watcher}"})
        self.assertEqual((status, headers["Content-Type"], headers["Content-Length"], data), (200, "image/png", "9", "PNG fake!"))
        self.assertEqual(self.api_call(f"/api/v1/runs/{run['id']}/artifacts/other.zip", viewer)[0], 404)
        status, _, missing = self.api_call(f"/api/v1/runs/{run['id']}/artifacts/002-gone.zip", viewer)
        self.assertEqual(status, 404, "listed but not there: a 404, not a 200 without a body")
        record["roles"] = ["customer"]
        record["tests"] = [{"title": "Cookie: sid=1"}]
        (artifacts.parent / "run.json").write_text(json.dumps(record))
        status, _, viewed = self.api_call(f"/api/v1/runs/{run['id']}", watcher)
        self.assertEqual(status, 200)
        self.assertNotIn("tests", viewed["run"], "view sees only the numbers of a run with storage states")
        self.assertIn("tests", self.api_call(f"/api/v1/runs/{run['id']}", viewer)[2]["run"])
        self.assertEqual(self.api_call(f"/api/v1/runs/{run['id']}/artifacts/001-test-failed-1.png", watcher)[0], 403)
        self.assertEqual(self.request("GET", f"/api/v1/runs/{run['id']}/artifacts/001-test-failed-1.png", login=None,
                                      headers={"Authorization": f"Bearer {viewer}"})[0], 200)
        actions = self.log.read_text().splitlines()
        asked = next(index for index, line in enumerate(actions) if "testenv POST /runs " in line and "client_run_id=ci-7" in line)
        done = next(index for index, line in enumerate(actions) if f"testenv run project=alpha_shop target=stage id={run['id']}" in line)
        self.assertLess(asked, done, "what is asked is logged before it is done")
        self.assertIn("user=token:viewer client=127.0.0.1", actions[done])
        self.assertTrue(any("testenv create project=nope db=dataset:dev id=- status=404" in line for line in actions))
        self.assertTrue(any("testenv cancel-key project=alpha_shop client_run_id=registry-9" in line for line in actions))
        self.assertNotIn("diff --git", "\n".join(actions) + self.everything_written(), "a patch is never logged")
        self.assertNotIn("sekret", "\n".join(actions), "a snapshot path is logged without its query string")
        self.assertTrue(any("path=/ " in line or line.endswith("path=/ (asked)") for line in actions))

    def json_call(self, method, path, token, body, raw=None, length=None):
        """(status, headers, JSON) of an API request with a JSON body (or raw bytes; length: a Content-Length to claim)."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        data = raw if raw is not None else json.dumps(body).encode()
        connection.request(method, path, body=data, headers={"Host": f"127.0.0.1:{self.port}", "Authorization": f"Bearer {token}",
                                                             "Content-Type": "application/json",
                                                             "Content-Length": str(length or len(data))})
        response = connection.getresponse()
        text = response.read().decode()
        connection.close()
        return response.status, dict(response.getheaders()), json.loads(text)

    def test_a_stop_answers_the_requests_already_accepted_and_503_says_when_to_retry(self):
        """Item 6: bin/update restarts the UI while an agent's POST /runs may be in flight. SIGTERM closes the listening
        socket at once and answers what was accepted before the process ends; a 503 carries Retry-After."""
        token, _ = self.new_token("agent", [self.agents_group(testenv="manage")])  # read by a UI when it starts
        stderr = self.root / "stopping.stderr"
        output = open(stderr, "w")
        self.addCleanup(output.close)
        process = subprocess.Popen([str(ROOT / "bin/web-ui")], env=self.environment(TEST_SESSION="/nonexistent/test-session"),
                                   stderr=output, text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        for _ in range(100):
            match = re.search(r"listening on 127\.0\.0\.1:(\d+)", stderr.read_text())
            if match:
                break
            time.sleep(0.05)
        port = int(match[1])
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        connection.request("GET", "/api/v1/test-sessions", headers={"Host": f"127.0.0.1:{port}",
                                                                     "Authorization": f"Bearer {token}"})
        response = connection.getresponse()
        response.read()
        self.assertEqual((response.status, response.getheader("Retry-After")), (503, "5"),
                         "test-session did not answer: come back in a moment")
        connection.close()
        slow = socket.create_connection(("127.0.0.1", port), timeout=30)
        slow.sendall(f"GET /api/v1/test-sessions HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n".encode())  # not finished yet
        time.sleep(0.3)
        process.terminate()
        time.sleep(0.5)
        self.assertIsNone(process.poll(), "a request being answered keeps the process until it is done")
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", port), timeout=5).close()
        slow.sendall(f"Authorization: Bearer {token}\r\n\r\n".encode())
        answer = b""
        while chunk := slow.recv(65536):
            answer += chunk
        slow.close()
        self.assertTrue(answer.startswith(b"HTTP/1.0 503"), answer[:200])
        self.assertEqual(process.wait(10), 0)
        self.assertIn("stopped; every request was answered", stderr.read_text())

    def test_a_user_changes_their_own_password(self):
        self.assertEqual(self.add_user("petras", "petro-slaptazodis-1", ["viewers"])[0], 303)
        cookie, _ = self.login("petras", "petro-slaptazodis-1")
        other, _ = self.login("petras", "petro-slaptazodis-1")
        form = {"csrf": self.token_of(cookie), "current": "wrong-password", "password": "naujas-slaptazodis", "repeat": "naujas-slaptazodis"}
        self.assertEqual(self.as_session("POST", "/account/password", cookie, form)[0], 400)
        form["current"] = "petro-slaptazodis-1"
        self.assertEqual(self.as_session("POST", "/account/password", cookie, form)[1].get("Location"), "/account?saved=1")
        self.assertEqual(self.as_session("GET", "/account", cookie)[0], 200)
        self.assertEqual(self.as_session("GET", "/", other)[0], 303)  # the other session ended
        self.assertEqual(self.request("GET", "/", login=("petras", "naujas-slaptazodis"))[0], 200)
        self.assertEqual(self.request("GET", "/", login=("petras", "petro-slaptazodis-1"))[0], 401)

    def test_a_user_links_to_an_access_person(self):
        self.write_keys()
        self.assertEqual(self.add_user("rimas", "rimo-slaptazodis-1", ["viewers"], person="no-such-key")[0], 400)
        status, _, page = self.request("GET", "/users/new")
        self.assertEqual(status, 200)
        self.assertEqual(re.findall(r'<option value="([^"]+)"', page), ["tomas"])
        self.assertEqual(self.add_user("rimas", "rimo-slaptazodis-1", ["viewers"], person="tomas")[0], 303)
        self.assertIn('href="/access/tomas"', self.request("GET", "/users")[2])

    # --- Runners --------------------------------------------------------------------------------
    def test_the_runners_page_lists_each_runner_with_its_state_and_controls(self):
        status, _, page = self.request("GET", "/runners")
        self.assertEqual(status, 200, page)
        for text in ('href="/runners/github/bigsant"', "worker1", "BigSant", "running a job", "2.338.2",
                     'href="https://github.com/organizations/BigSant/settings/actions/runners"', 'href="/runners/bitbucket"',
                     'name="unit" value="github-runner@bigsant"', 'name="unit" value="runner"', 'href="/runners/new"'):
            self.assertIn(text, page)
        self.assertEqual(page.count('<div class="scroll"><table class="list runners">'), 2, "GitHub and Bitbucket: both scroll")
        self.assertEqual(page.count('class="list runners"'), 2)
        status, _, runner = self.request("GET", "/runners/github/bigsant")
        self.assertEqual(status, 200, runner)
        self.assertIn('href="https://github.com/organizations/BigSant/settings/actions/runners/7"', runner)
        self.assertIn('name="runner_name" value="worker1-2"', runner)
        self.assertEqual(re.findall(r'<select name="instance">(.*?)</select>', runner)[0].count("<option"), 8)
        self.assertIn("./config.sh --url https://github.com/BigSant --token </textarea>", runner)
        self.assertIn('name="action" value="remove-runner"', runner)
        self.assertEqual(self.request("GET", "/runners/github/nope")[0], 404)
        self.assertEqual(self.request("GET", "/runners/github/..%2Fetc")[0], 404)
        self.assertEqual(self.request("GET", "/runners/bitbucket")[0], 200)
        self.assertIn('name="provider" value="github"', self.request("GET", "/runners/new")[2])
        self.assertIn('href="/runners"', self.request("GET", "/actions")[2], "the Actions page points here")

    def test_a_runner_is_removed_through_its_preview_and_the_token_is_never_kept(self):
        token = "AREMOVALTOKEN0123456789"
        status, _, body = self.preview("remove-runner", provider="github", scope="bigsant",
                                       dialog=f"./config.sh remove --token {token}")
        self.assertEqual(status, 200, body)
        self.assertIn(f"{self.library}/bin/install-runner --check --provider github --remove --scope bigsant",
                      " ".join(self.sudo_calls()))
        result = self.confirm(body)
        self.assertEqual(result[0], 200, result[1])
        self.assertIn(f"{self.library}/bin/install-runner --provider github --remove --scope bigsant", self.sudo_calls()[-1])
        self.assertNotIn(token, self.everything_written())
        self.assertEqual(self.preview("remove-runner", provider="github", scope="other")[0], 400)
        self.assertEqual(self.preview("remove-runner", provider="github", scope="../x")[0], 400)
        self.assertEqual(self.preview("remove-runner", provider="gitlab")[0], 400)

    def test_a_further_instance_needs_its_own_name(self):
        status, _, body = self.preview("install-runner", provider="github", instance="3", dialog=GITHUB_DIALOG)
        self.assertEqual(status, 400)
        self.assertIn("its own name", body)
        self.assertEqual(self.preview("install-runner", provider="github", instance="1", runner_name="w", dialog=GITHUB_DIALOG)[0], 400)
        status, _, body = self.preview("install-runner", provider="github", instance="3", runner_name="worker1-3", dialog=GITHUB_DIALOG)
        self.assertEqual(status, 200, body)
        self.assertIn("--provider github --name worker1-3 --instance 3", " ".join(self.sudo_calls()))

    def test_managing_runners_is_its_own_right(self):
        form = {"csrf": self.csrf(), "group": "", "title": "CI", "level:runners": "manage"}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        self.assertEqual(self.add_user("ci", "ci-slaptazodis-12", ["ci"])[0], 303)
        ci = ("ci", "ci-slaptazodis-12")
        status, headers, _ = self.request("GET", "/", login=ci)
        self.assertEqual((status, headers.get("Location")), (303, "/runners"), "no overview: the first page it may see")
        page = self.request("GET", "/runners", login=ci)[2]
        self.assertIn('name="unit" value="github-runner@bigsant"', page)
        token = re.search(r'name="csrf" value="([0-9a-f]+)"', page)[1]
        restart = {"csrf": token, "action": "unit", "operation": "restart"}
        self.assertEqual(self.request("POST", "/preview", {**restart, "unit": "github-runner@bigsant"}, login=ci)[0], 200)
        self.assertEqual(self.request("POST", "/preview", {**restart, "unit": "runner"}, login=ci)[0], 200)
        self.assertEqual(self.request("POST", "/preview", {**restart, "unit": "metrics"}, login=ci)[0], 403)
        self.assertEqual(self.request("POST", "/preview", {"csrf": token, "action": "unit", "unit": "backup",
                                                           "operation": "start"}, login=ci)[0], 403)
        # A viewer sees the runners, without a single button.
        self.assertEqual(self.add_user("ziuri", "ziuri-slaptazodis", ["viewers"])[0], 303)
        page = self.request("GET", "/runners", login=("ziuri", "ziuri-slaptazodis"))[2]
        self.assertIn("worker1", page)
        self.assertNotIn('action="/preview"', page)
        self.assertEqual(self.request("GET", "/runners/new", login=("ziuri", "ziuri-slaptazodis"))[0], 403)

    def test_existing_groups_get_runners_at_their_actions_level(self):
        web_ui = load_web_ui()
        state = self.root / "old-accounts"
        state.mkdir()
        (state / "accounts.json").write_text(json.dumps({
            "env_hash": PASSWORD_HASH,
            "groups": {"administrators": {"title": "Administrators", "sections": {}},
                       "operators": {"title": "Operators", "sections": {"actions": "manage", "overview": "manage"}},
                       "watchers": {"title": "Watchers", "sections": {"actions": "view"}},
                       "others": {"title": "Others", "sections": {"logs": "view"}}},
            "users": {"admin": {"password": PASSWORD_HASH, "groups": ["administrators"]}}}))
        accounts = web_ui.Accounts(state, "admin", PASSWORD_HASH)
        groups = accounts.snapshot()["groups"]
        self.assertEqual(groups["operators"]["sections"]["runners"], "manage")
        self.assertEqual(groups["watchers"]["sections"]["runners"], "view")
        self.assertNotIn("runners", groups["others"]["sections"])
        self.assertEqual(groups["administrators"]["sections"]["runners"], "manage")
        # Once known, a group's choice stays: taking the right away is not undone on the next start.
        accounts.save_group("watchers", "Watchers", {"actions": "view", "runners": ""})
        self.assertNotIn("runners", web_ui.Accounts(state, "admin", PASSWORD_HASH).snapshot()["groups"]["watchers"]["sections"])

    def test_the_lithuanian_default_groups_move_to_their_english_ids(self):
        # accounts.json of a server from before the UI was English: the default groups under their old ids and titles.
        web_ui = load_web_ui()
        state = self.root / "lithuanian-accounts"
        state.mkdir()
        (state / "accounts.json").write_text(json.dumps({
            "env_hash": PASSWORD_HASH,
            "sections": [key for key, _, _ in web_ui.SECTIONS],
            "groups": {"administratoriai": {"title": "Administratoriai", "sections": {}},
                       "operatoriai": {"title": "Operatoriai", "sections": {"overview": "manage", "logs": "view"}},
                       "stebetojai": {"title": "Mūsų stebėtojai", "sections": {"logs": "view"}},
                       "viewers": {"title": "Viewers", "sections": {"files": "view"}}},
            "users": {"admin": {"password": PASSWORD_HASH, "groups": ["administratoriai"]},
                      "ona": {"password": PASSWORD_HASH, "groups": ["operatoriai", "stebetojai"]},
                      "rimas": {"password": PASSWORD_HASH, "groups": ["stebetojai", "viewers"]}}}))
        accounts = web_ui.Accounts(state, "admin", PASSWORD_HASH)
        snapshot = accounts.snapshot()
        groups, users = snapshot["groups"], snapshot["users"]
        self.assertEqual(sorted(groups), ["administrators", "operators", "viewers"])
        self.assertEqual(groups["administrators"]["title"], "Administrators")
        self.assertEqual(groups["operators"], {"title": "Operators", "sections": {"overview": "manage", "logs": "view"}},
                         "the group's own sections move with it")
        self.assertEqual(groups["viewers"]["title"], "Viewers", "both ids existed: the new one stays")
        self.assertEqual(users["admin"]["groups"], ["administrators"])
        self.assertEqual(users["ona"]["groups"], ["operators", "viewers"])
        self.assertEqual(users["rimas"]["groups"], ["viewers"], "memberships of both ids merge into one")
        self.assertEqual(accounts.permissions("ona")["overview"], "manage")
        self.assertEqual(accounts.permissions("admin")["users"], "manage", "the administrator still manages everything")
        self.assertFalse(accounts.recovered, "the same ui.env: the migration is not a recovery")
        stored = json.loads((state / "accounts.json").read_text())
        self.assertNotIn("operatoriai", json.dumps(stored), "written back with the new ids")
        # A title someone changed is kept; the migration runs once (a second start changes nothing).
        groups = {key: group for key, group in stored["groups"].items() if key != "viewers"}
        groups["stebetojai"] = {"title": "Mūsų stebėtojai", "sections": {"logs": "view"}}
        (state / "accounts.json").write_text(json.dumps({**stored, "groups": groups}))
        groups = web_ui.Accounts(state, "admin", PASSWORD_HASH).snapshot()["groups"]
        self.assertEqual(groups["viewers"]["title"], "Mūsų stebėtojai", "a title someone changed stays")
        before = (state / "accounts.json").read_text()
        web_ui.Accounts(state, "admin", PASSWORD_HASH)
        self.assertEqual((state / "accounts.json").read_text(), before)

    def test_every_action_belongs_to_a_section(self):
        web_ui = load_web_ui()
        self.assertEqual(set(web_ui.ACTION_SECTIONS), set(web_ui.ACTIONS))
        for sections in web_ui.ACTION_SECTIONS.values():
            self.assertTrue(set(sections) <= set(web_ui.MANAGED_SECTIONS))

    def test_existing_groups_get_projects_at_their_actions_level_and_keep_seeing_the_project_pages(self):
        web_ui = load_web_ui()
        state = self.root / "accounts-before-projects"
        state.mkdir()
        known = [key for key, _, _ in web_ui.SECTIONS if key != "projects"]
        (state / "accounts.json").write_text(json.dumps({
            "env_hash": PASSWORD_HASH, "sections": known,
            "groups": {"administrators": {"title": "Administrators", "sections": {}},
                       "operators": {"title": "Operators", "sections": {"actions": "manage", "overview": "manage"}},
                       "deployers": {"title": "Deployers", "sections": {"actions": "view", "overview": "manage"}},
                       "watchers": {"title": "Watchers", "sections": {"overview": "view"}},
                       "others": {"title": "Others", "sections": {"logs": "view"}}},
            "users": {"admin": {"password": PASSWORD_HASH, "groups": ["administrators"]}}}))
        groups = web_ui.Accounts(state, "admin", PASSWORD_HASH).snapshot()["groups"]
        self.assertEqual(groups["operators"]["sections"]["projects"], "manage")
        self.assertEqual(groups["deployers"]["sections"]["projects"], "view", "adding a project needed Actions")
        self.assertEqual(groups["watchers"]["sections"]["projects"], "view", "the project pages were the overview's")
        self.assertNotIn("projects", groups["others"]["sections"])
        self.assertEqual(groups["administrators"]["sections"]["projects"], "manage")
        self.assertEqual(web_ui.DEFAULT_GROUPS["operators"]["sections"]["projects"], "manage")
        self.assertEqual(web_ui.DEFAULT_GROUPS["viewers"]["sections"]["projects"], "view")
        # Once known, a group's choice stays.
        web_ui.Accounts(state, "admin", PASSWORD_HASH).save_group("watchers", "Watchers", {"overview": "view", "projects": ""})
        self.assertNotIn("projects", web_ui.Accounts(state, "admin", PASSWORD_HASH).snapshot()["groups"]["watchers"]["sections"])
        for path, section in (("/projects", "projects"), ("/projects/new", "projects"), ("/project/shop", "projects"),
                              ("/project/shop/logs", "projects"), ("/", None), ("/projectsx", None), ("/actions", "actions")):
            with self.subTest(path=path):
                self.assertEqual(web_ui.path_section(path), section)

    def test_the_projects_tab_lists_adds_and_is_view_only_for_viewers(self):
        status, _, page = self.request("GET", "/projects")
        self.assertEqual(status, 200, page)
        self.assertIn('<a class="btn on" href="/projects">Projects</a>', page)
        self.assert_board_cells_labelled(page)
        for text in ('<a href="/project/alpha_shop">alpha_shop</a>', '<a href="/project/beta_docker">beta_docker</a>',
                     '<a href="/project/shop-two">shop-two</a>', "deploy@shop.example:/home/deploy/shop",
                     '<b>3</b><span>projects</span>', '<a class="btn go" href="/projects/new">+ Add a project</a>',
                     '<span class="note shown">3 of 3</span>'):
            with self.subTest(text=text):
                self.assertIn(text, page)
        status, _, new = self.request("GET", "/projects/new")
        self.assertEqual(status, 200, new)
        for name in ("env_repo", "code_repo", "name", "monorepo", "shared_key", "target_all", "target_prod", "target_stage", "targets"):
            with self.subTest(field=name):
                self.assertIn(f'name="{name}"', new)
        self.assertIn('name="action" value="add-project"', new)
        actions = self.request("GET", "/actions")[2]
        self.assertNotIn('value="add-project"', actions, "the form moved to Projects")
        self.assertIn('<a class="btn" href="/projects">Projects →</a>', actions)
        self.assertIn('No projects yet. <a href="/projects/new">', load_web_ui().Page("admin", "t", {}).projects_summary({"projects": []}))
        # A monorepo: --monorepo, no code repo.
        self.preview("add-project", env_repo="git@github.com:BigSant/gamma.example.git", name="gamma", monorepo="yes",
                     target_prod="local:/srv/runtime/gamma/prod", target_stage="local:/srv/runtime/gamma/stage",
                     targets="demo=ssh://deploy@demo.example/home/deploy/demo")
        self.assertEqual(self.sudo_calls("add-project"), [
            f"-n {self.library}/bin/add-project --check --access --monorepo --target prod=local:/srv/runtime/gamma/prod "
            "--target stage=local:/srv/runtime/gamma/stage --target demo=ssh://deploy@demo.example/home/deploy/demo "
            "gamma git@github.com:BigSant/gamma.example.git"])
        # A viewer sees the list and a project's settings, without a single form; the add page is not theirs.
        self.assertEqual(self.add_user("ziuri", "ziuri-slaptazodis", ["viewers"])[0], 303)
        viewer = ("ziuri", "ziuri-slaptazodis")
        status, _, page = self.request("GET", "/projects", login=viewer)
        self.assertEqual(status, 200)
        self.assertIn("alpha_shop", page)
        self.assertIn("View only", page)
        self.assertNotIn("/projects/new", page)
        self.assertEqual(self.request("GET", "/projects/new", login=viewer)[0], 403)
        project = self.request("GET", "/project/alpha_shop", login=viewer)[2]
        self.assertIn('<h2 id="settings">Settings</h2>', project)
        self.assertNotIn('action="/preview"', project)
        token = re.search(r'name="csrf" value="([0-9a-f]+)"', page)[1]
        status, _, body = self.request("POST", "/preview", {"csrf": token, "action": "project-target", "project": "alpha_shop",
                                                            "environment": "prod", "target": "local"}, login=viewer)
        self.assertEqual(status, 403, body)
        # An operator manages them.
        self.assertEqual(self.add_user("ops", "ops-slaptazodis-1", ["operators"])[0], 303)
        page = self.request("GET", "/projects", login=("ops", "ops-slaptazodis-1"))[2]
        self.assertIn('href="/projects/new"', page)
        self.assertIn('value="project-target"', self.request("GET", "/project/alpha_shop", login=("ops", "ops-slaptazodis-1"))[2])

    def test_a_projects_settings_change_add_and_remove_an_environments_target(self):
        projects = self.tree.projects
        (projects / "alpha_shop/target.prod.env").write_text(
            "DEPLOY_CONTEXT=setup-alpha_shop-prod\nDEPLOY_SSH=deploy@alpha.example\nDEPLOY_PATH=/home/deploy/alpha\n")
        (projects / "alpha_shop/app/public/.git").mkdir(parents=True)
        self.origin(projects / "alpha_shop/app/public", "git@bitbucket.org:example-team/alpha_code.git")
        mono = self.tree.project("gamma", "stage", "prod")
        self.origin(mono.parent, "git@github.com:BigSant/gamma.example.git")
        (mono.parent / "target.prod.env").write_text("DEPLOY_CONTEXT=default\nDEPLOY_SSH=\nDEPLOY_PATH=/srv/runtime/gamma/prod\n")
        page = self.request("GET", "/project/alpha_shop")[2]
        self.assertIn('<a class="btn on" href="/projects">Projects</a>', page)
        self.assertIn('<a href="/projects">← Projects</a>', page)
        settings = page.split('<h2 id="settings">')[1].split('<h2 id="access">')[0]
        self.assert_board_cells_labelled(settings)
        for text in ("<code>target.env</code>", "<code>target.prod.env</code>", "deploy@alpha.example:/home/deploy/alpha",
                     "Change the target", "Add an environment", "Remove an environment&#x27;s own target",
                     '<option value="prod">prod – target.prod.env</option>'):
            with self.subTest(text=text):
                self.assertIn(text, settings)
        self.assertLess(page.index('<h2 id="settings">'), page.index('<h2 id="access">'))
        self.assertLess(page.index('<h2 id="pipelines">'), page.index('<h2 id="remove">'))
        add = f"-n {self.library}/bin/add-project"
        urls = "git@bitbucket.org:example-team/alpha_shop.git git@bitbucket.org:example-team/alpha_code.git"
        status, _, body = self.preview("project-target", project="alpha_shop", operation="set", environment="prod",
                                       target="ssh://deploy@new.example/home/deploy/alpha")
        self.assertEqual(status, 200, body)
        self.assertIn("Change the target of alpha_shop prod", body)
        self.assertIn('href="/project/alpha_shop#settings">Cancel</a>', body)
        self.preview("project-target", project="alpha_shop", operation="set", environment="demo", target="local:/srv/demo")
        self.preview("project-target", project="alpha_shop", operation="remove", environment="prod")
        self.preview("project-target", project="gamma", operation="set", environment="stage", target="local:/srv/runtime/gamma/stage")
        self.assertEqual(self.sudo_calls("add-project"), [
            f"{add} --check --target prod=ssh://deploy@new.example/home/deploy/alpha alpha_shop {urls}",
            f"{add} --check --target demo=local:/srv/demo alpha_shop {urls}",
            f"{add} --check --remove-target prod --name alpha_shop",
            f"{add} --check --monorepo --target stage=local:/srv/runtime/gamma/stage gamma git@github.com:BigSant/gamma.example.git"])
        status, page = self.confirm(self.preview("project-target", project="alpha_shop", operation="remove", environment="prod")[2])
        self.assertIn("finished, code 0", page)
        self.assertIn(f"stub ran: {self.library}/bin/add-project --remove-target prod --name alpha_shop", page)
        self.assertRegex(self.log.read_text(), r"run job=\S+ project-target: sudo .*add-project --remove-target prod --name alpha_shop")
        # Only one target file and no target.env: nothing to remove it for.
        beta = self.request("GET", "/project/beta_docker")[2]
        self.assertIn("<code>target.stage.env</code>", beta)
        self.assertNotIn("Remove an environment", beta)

    def test_a_files_only_environment_shows_its_mode_no_docker_and_its_database_settings(self):
        projects = self.tree.projects
        (projects / "alpha_shop/target.prod.env").write_text(
            "DEPLOY_MODE=files\nDEPLOY_SSH=deploy@client.example\nDEPLOY_PATH=/var/www/alpha\n")
        (projects / "alpha_shop/app/env/common.env").write_text("PROJECT_NAME=alpha\nBACKUP_FILE_PATHS=modules/*/translations/\n")
        for path in (projects / "alpha_shop/app/.generated/backups").glob("worker-*"):
            path.unlink()  # no DB backup at all: its database is backed up over SSH, so that is an alarm
        board = self.request("GET", "/projects")[2]
        self.assert_board_cells_labelled(board)
        row = board.split('<a href="/project/alpha_shop">')[1].split("</tr>")[0]
        self.assertIn('<span class="chip muted">files only</span>', row)
        self.assertIn("ssh deploy@client.example", row)
        self.assertIn('<span class="chip bad">no DB settings</span>', row)
        self.assertIn("no DB short backup", row)
        self.assertNotIn("secrets", row)
        page = self.request("GET", "/project/alpha_shop")[2]
        prod = page.split('<h2 id="env-prod">')[1].split('<h2 id="settings">')[0]
        for text in ("deploy@client.example:/var/www/alpha", '<span class="chip muted">files only</span>',
                     "<tr><th>Containers</th><td><span class=\"muted\">not used (files only)</span></td></tr>",
                     "<tr><th>Secret store</th><td><span class=\"muted\">not used (files only)</span></td></tr>",
                     "Files backup (BACKUP_FILE_PATHS)", '<select name="files">', '<select name="db-short">',
                     "DB short backup", "DB full backup", "Backup now on the server",
                     '<tr><th>DB settings</th><td><span class="chip bad">not stored</span>', "--store-database"):
            with self.subTest(text=text):
                self.assertIn(text, prod)
        for text in ("Docker context", "alpha-prod-secrets", "Container</th>"):
            with self.subTest(absent=text):
                self.assertNotIn(text, prod)
        settings = page.split('<h2 id="settings">')[1].split('<h2 id="access">')[0]
        self.assertIn('deploy@client.example:/var/www/alpha <span class="chip muted">files only</span>', settings)
        self.assertIn('<select name="mode" aria-label="Target: type"><option value="docker" selected>Docker stack</option>'
                      '<option value="files">Files only</option></select>', settings)
        backups = self.request("GET", "/projects/backups")[2]
        self.assert_board_cells_labelled(backups)
        row = backups.split('<a href="/project/alpha_shop#backup-prod">')[1].split("</tr>")[0]
        self.assertIn('<tr class="is-bad">', backups.split('<a href="/project/alpha_shop#backup-prod">')[0][-200:])
        self.assertIn('<span class="chip bad">no DB settings</span>', row)
        self.assertIn('<span class="nobreak">DB short daily</span>', row)
        token, _ = self.new_token("agent", [self.agents_group(overview="view", projects="view")])
        rows = {(row["project"], row["environment"]): row for row in self.api_call("/api/v1/backups", token)[2]["environments"]}
        prod_row = rows[("alpha_shop", "prod")]
        self.assertEqual((prod_row["mode"], prod_row["state"], prod_row["database_settings"]), ("files", "bad", {"stored": False}))
        self.assertEqual(prod_row["policy_text"], "DB short daily · DB full weekly · files daily")
        self.assertIsNone(rows[("beta_docker", "stage")]["database_settings"], "a Docker target's are in its stack")
        environment = self.api_call("/api/v1/projects/alpha_shop", token)[2]["environments"][0]
        self.assertIn("no DB settings", environment["problems"])
        # Stored settings (a deployment step ran bin/backup-projects --store-database): shown without the password.
        store = projects / "alpha_shop/app/.generated/setup-server"
        store.mkdir(parents=True)
        (store / "database-prod.json").write_text(json.dumps({
            "DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "3306", "DATABASE_NAME": "alpha_live", "DATABASE_USER": "alpha",
            "DATABASE_PASSWORD": "never-shown-0x5e", "stored_at": "2026-12-01T10:00:00Z"}))
        page = self.request("GET", "/project/alpha_shop?fresh=1")[2]
        prod = page.split('<h2 id="env-prod">')[1].split('<h2 id="settings">')[0]
        self.assertIn("<tr><th>DB settings</th><td>alpha_live as alpha@127.0.0.1:3306", prod)
        self.assertNotIn("never-shown-0x5e", page)
        self.assertNotIn("no DB settings", self.request("GET", "/projects?fresh=1")[2].split('<a href="/project/alpha_shop">')[1].split("</tr>")[0])
        environment = self.api_call("/api/v1/projects/alpha_shop?fresh=1", token)[2]["environments"][0]
        self.assertEqual(environment["database_settings"], {"stored": True, "name": "alpha_live", "user": "alpha",
                                                            "host": "127.0.0.1", "port": "3306",
                                                            "stored_at": "2026-12-01T10:00:00Z"})
        self.assertNotIn("no DB settings", environment["problems"])
        # The forms: a type per target; Files only puts files: in front, and the textarea takes files: as typed.
        new = self.request("GET", "/projects/new")[2]
        for name in ("mode_all", "mode_prod", "mode_stage"):
            with self.subTest(field=name):
                self.assertIn(f'<select name="{name}"', new)
        self.assertIn("Files only", new)
        add = f"-n {self.library}/bin/add-project --check"
        self.preview("add-project", env_repo="git@bitbucket.org:ws/shop.git", target_stage="local:/srv/runtime/shop/stage",
                     mode_prod="files", target_prod="ssh://deploy@client.example/var/www/shop",
                     targets="demo=files:local:/srv/www/demo")
        self.preview("project-target", project="alpha_shop", operation="set", environment="stage", mode="files",
                     target="local:/srv/www/alpha-stage")
        self.preview("project-target", project="alpha_shop", operation="set", environment="prod", mode="docker",
                     target="ssh://deploy@client.example/home/deploy/alpha")
        self.assertEqual(self.sudo_calls("add-project"), [
            f"{add} --access --target prod=files:ssh://deploy@client.example/var/www/shop --target stage=local:/srv/runtime/shop/stage "
            "--target demo=files:local:/srv/www/demo git@bitbucket.org:ws/shop.git",
            f"{add} --target stage=files:local:/srv/www/alpha-stage alpha_shop git@bitbucket.org:example-team/alpha_shop.git",
            f"{add} --target prod=ssh://deploy@client.example/home/deploy/alpha alpha_shop git@bitbucket.org:example-team/alpha_shop.git"])
        for fields, message in (({"mode_all": "files", "target_all": "local"}, "A files-only target needs its own directory"),
                                ({"mode_all": "rsync", "target_all": "local:/srv/x"}, "Docker stack or Files only"),
                                ({"targets": "demo=files:local"}, "Invalid target")):
            with self.subTest(fields=fields):
                status, _, body = self.preview("add-project", env_repo="git@bitbucket.org:ws/shop.git", **fields)
                self.assertIn(message, body)
        self.assertEqual(len(self.sudo_calls("add-project")), 3, "nothing runs for a refused form")

    def test_a_new_ui_env_password_gives_the_first_administrator_back(self):
        web_ui = load_web_ui()
        state = self.root / "accounts-state"
        accounts = web_ui.Accounts(state, "admin", PASSWORD_HASH)
        accounts.save_user("ona", True, "", ["administrators"], "", False, PASSWORD_HASH)
        accounts.save_user("admin", False, "", [], "", True, None)
        self.assertEqual(accounts.permissions("admin"), {})
        self.assertFalse(web_ui.Accounts(state, "admin", PASSWORD_HASH).recovered)  # the same ui.env: nothing changes
        renewed = web_ui.password_hash("a-new-ui-env-password", iterations=10000)
        accounts = web_ui.Accounts(state, "admin", renewed)
        self.assertTrue(accounts.recovered)
        self.assertTrue(accounts.authenticate("admin", "a-new-ui-env-password"))
        self.assertEqual(accounts.permissions("admin")["users"], "manage")
        broken = self.root / "broken-state"
        broken.mkdir()
        (broken / "accounts.json").write_text("{not json")
        with self.assertRaises(web_ui.Refused):
            web_ui.Accounts(broken, "admin", PASSWORD_HASH)

    def test_every_post_needs_the_csrf_token_of_its_form(self):
        form = {"action": "add-project", "env_repo": "git@bitbucket.org:ws/shop.git"}
        for token in (None, "", "0" * 64, self.csrf()[:-1] + "x"):
            with self.subTest(token=token):
                fields = form if token is None else {**form, "csrf": token}
                status, _, body = self.request("POST", "/preview", fields)
                self.assertEqual(status, 403, body)
        foreign = self.request("POST", "/preview", {**form, "csrf": self.csrf()}, headers={"Origin": "https://attacker.example"})
        self.assertEqual(foreign[0], 403)
        self.assertEqual(self.request("POST", "/run", {"csrf": "x", "pending": "x"})[0], 403)
        self.assertEqual(self.sudo_calls("add-project"), [], "nothing ran")
        allowed = self.request("POST", "/preview", {**form, "csrf": self.csrf()}, headers={"Origin": f"http://localhost:{self.port}"})
        self.assertEqual(allowed[0], 200, allowed[2])
        # A browser sends the Origin of its form only when the page's Referrer-Policy allows it to the same
        # origin; with no-referrer every form posts Origin: null and is refused.
        status, headers, _ = self.request("GET", "/actions")
        self.assertEqual((status, headers["Referrer-Policy"]), (200, "same-origin"))
        self.assertEqual(self.request("POST", "/preview", {**form, "csrf": self.csrf()}, headers={"Origin": "null"})[0], 403)
        tunnel = self.request("POST", "/preview", {**form, "csrf": self.csrf()}, headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(tunnel[0], 200, tunnel[2])

    def test_a_reverse_proxys_public_name_is_served_exactly_and_nothing_else(self):
        self.assertEqual(self.request("GET", "/", headers={"Host": "tests.example.lt"})[0], 400, "not allowed yet")
        self.port = self.start(UI_ALLOWED_HOSTS="tests.example.lt, ops.local:8443")
        form = {"action": "add-project", "env_repo": "git@bitbucket.org:ws/shop.git"}
        for host, status in (("tests.example.lt", 200), ("TESTS.example.lt", 200), ("ops.local:8443", 200),
                             ("tests.example.lt:8080", 400), ("ops.local", 400), ("evil.tests.example.lt", 400),
                             ("tests.example.lt.evil.example", 400), ("attacker.example", 400), (f"127.0.0.1:{self.port}", 200)):
            with self.subTest(host=host):
                self.assertEqual(self.request("GET", "/", headers={"Host": host})[0], status)
        for origin, status in (("https://tests.example.lt", 200), ("http://tests.example.lt", 200),
                               ("https://ops.local:8443", 200), ("https://tests.example.lt:444", 403),
                               ("https://tests.example.lt.evil.example", 403), ("ftp://tests.example.lt", 403),
                               ("https://tests.example.lt/", 403), ("null", 403), ("https://attacker.example", 403)):
            with self.subTest(origin=origin):
                answer = self.request("POST", "/preview", {**form, "csrf": self.csrf()},
                                      headers={"Host": "tests.example.lt", "Origin": origin})
                self.assertEqual(answer[0], status, answer[2])
        self.assertEqual(self.request("POST", "/preview", form, headers={"Host": "tests.example.lt",
                                                                          "Origin": "https://tests.example.lt"})[0], 403,
                         "the CSRF token is still needed")
        for settings, message in (({"UI_ALLOWED_HOSTS": "Tests.Example"}, "UI_ALLOWED_HOSTS"),
                                  ({"UI_ALLOWED_HOSTS": "*.example.lt"}, "UI_ALLOWED_HOSTS"),
                                  ({"UI_ALLOWED_HOSTS": "https://tests.example.lt"}, "UI_ALLOWED_HOSTS"),
                                  ({"UI_ALLOWED_HOSTS": "localhost"}, "UI_ALLOWED_HOSTS")):
            with self.subTest(settings=settings):
                result = subprocess.run([str(ROOT / "bin/web-ui"), "--check"], env=self.environment(**settings),
                                        capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
        result = subprocess.run([str(ROOT / "bin/web-ui"), "--check"], env=self.environment(UI_ALLOWED_HOSTS="10.8.0.20 tests.local"),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("served also as: 10.8.0.20, tests.local", result.stdout)

    # --- Test environments in the web UI ---
    def prepare_testenv(self):
        """A trusted build root (git, origin/HEAD) and test-session's /proc, git and setup capabilities."""
        build = self.tree.projects / "alpha_shop"
        (build / "app/env/stage.env.example").write_text("DOMAIN=stage.alpha.example\n")
        for arguments in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "x"],
                          ["update-ref", "refs/remotes/origin/master", "HEAD"],
                          ["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master"],
                          ["remote", "add", "origin", str(build)]):  # a build root's origin (a session's create fetches it)
            subprocess.run(["git", "-C", str(build), *arguments], check=True, capture_output=True)
        (self.root / "tsproc").mkdir(exist_ok=True)
        (self.root / "tsproc/meminfo").write_text("MemAvailable: 9000000 kB\n")
        (self.root / "tsbin").mkdir(exist_ok=True)
        (self.root / "tsbin/git").write_text('#!/bin/sh\ncase " $* " in *" clone "*) sleep 60;; esac\nexec /usr/bin/git "$@"\n')
        (self.root / "tsbin/git").chmod(0o755)
        (self.root / "config").mkdir(exist_ok=True)
        (self.root / "config/test-sessions.env").write_text("TEST_SESSIONS_SHARE_PRODUCTION_HOST=accept-risk\n")
        # setup's capabilities, as bin/test-session asks them (make -f setup/docker/project.mk setup-capabilities).
        (self.tree.root / "setup/docker").mkdir(parents=True, exist_ok=True)
        (self.tree.root / "setup/docker/project.mk").write_text(
            "setup-capabilities:\n\t@echo test-session-v7 media-set-v1 e2e-shop-source-v1 test-from-backup-v1\n")

    def user_with(self, name, **levels):
        """A user in a group of its own with these section levels: (login, its CSRF token)."""
        form = {"csrf": self.csrf(), "group": "", "title": f"Group {name}", **{f"level:{key}": level for key, level in levels.items()}}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        status, _, page = self.add_user(name, "a-long-enough-password", [f"group-{name}"])
        self.assertIn(status, (200, 303), page)
        login = (name, "a-long-enough-password")
        token = re.search(r'name="csrf" value="([0-9a-f]+)"', self.request("GET", "/account", login=login)[2])[1]
        return login, token

    def write_run(self, identifier, **fields):
        directory = self.tree.root / "test-runs" / identifier
        directory.mkdir(parents=True)
        data = {"id": identifier, "kind": "run", "status": "failed", "target": "test", "project": "alpha_shop",
                "session": "ts-0123456789ab", "created_at": 1700000000, "finished_at": 1700000100, "created_by": "user:admin",
                "summary": {"passed": 15, "failed": 1, "flaky": 0, "skipped": 1, "duration_s": 140}, **fields}
        (directory / "run.json").write_text(json.dumps(data))
        return directory

    def test_the_test_environments_pages_follow_the_section_permission(self):
        self.prepare_testenv()
        nobody, _ = self.user_with("nobody", overview="view")
        status, _, body = self.request("GET", "/testenv", login=nobody)
        self.assertEqual(status, 403)
        self.assertNotIn('href="/testenv"', self.request("GET", "/", login=nobody)[2], "no link without the section")
        watcher, token = self.user_with("watcher", testenv="view")
        status, _, body = self.request("GET", "/testenv", login=watcher)
        self.assertEqual(status, 200, body)
        self.assertIn("alpha_shop", body)
        self.assertIn('href="/testenv"', body)
        status, _, body = self.request("GET", "/testenv/project/alpha_shop", login=watcher)
        self.assertEqual(status, 200, body)
        self.assertNotIn('name="action" value="testenv-create"', body, "view: no action forms")
        refused = self.request("POST", "/preview", {"csrf": token, "action": "testenv-create", "project": "alpha_shop"},
                               login=watcher)
        self.assertEqual(refused[0], 403)
        self.assertEqual(self.request("GET", "/testenv/settings", login=watcher)[0], 403, "settings: administrators only")
        maker, maker_token = self.user_with("maker", testenv="manage")
        status, _, body = self.request("GET", "/testenv/project/alpha_shop", login=maker)
        for action in ("testenv-create", "testenv-run"):
            self.assertIn(f'name="action" value="{action}"', body)
        self.assertEqual(self.request("GET", "/testenv/settings", login=maker)[0], 403, "manage is not administrator")
        self.assertEqual(self.request("POST", "/preview", {"csrf": maker_token, "action": "testenv-settings",
                                                           "setting:TEST_BUILD_CACHE_GB": "20",
                                                           "original:TEST_BUILD_CACHE_GB": ""}, login=maker)[0], 403)

    def test_a_session_is_created_from_the_page_through_the_apis_own_request(self):
        self.prepare_testenv()
        # A session already occupies the remote host. The server should allocate the local host.
        self.write_session(host="vm.example", remote={"host": "vm.example", "ssh": "user@vm.example", "path": "/srv/tests"})
        self.stub("ssh", 'exit 1\n')
        (self.root / "config/test-sessions.env").write_text("TEST_SESSIONS_SHARE_PRODUCTION_HOST=accept-risk\n"
                                                           "TEST_HOSTS=ssh://user@vm.example/srv/tests local\n")
        form = {"action": "testenv-create", "project": "alpha_shop", "dataset": "dev", "ttl": "30",
                "mock_memory_mb": "1536", "memory_mb": "5300"}
        web_ui = load_web_ui()
        self.assertEqual(web_ui.plan_testenv_create({"project": "alpha_shop", "db": "backup:stage"}, None).body["db"], "backup:stage")
        self.assertNotIn("db", web_ui.plan_testenv_create({"project": "alpha_shop"}, None).body)
        self.assertEqual(self.request("POST", "/preview", form)[0], 403, "no CSRF token")
        self.assertEqual(self.request("POST", "/preview", {**form, "csrf": self.csrf()},
                                      headers={"Origin": "https://attacker.example"})[0], 403)
        for bad, message in (({"project": "--help"}, "Project"), ({"dataset": "../x"}, "Data set"),
                             ({"host": "local"}, "automatically"),
                             ({"mock_memory_mb": "2049"}, "Minimum mock memory"),
                             ({"memory_mb": "3967"}, "Session memory"),
                             ({"env_ref": "a..b"}, "Environment ref"), ({"ttl": "x"}, "TTL")):
            with self.subTest(bad=bad):
                status, _, body = self.request("POST", "/preview", {**form, **bad, "csrf": self.csrf()})
                self.assertEqual(status, 400)
                self.assertIn(message, body)
        status, _, body = self.request("POST", "/preview", {**form, "csrf": self.csrf()})
        self.assertEqual(status, 200, body)
        self.assertIn("POST /api/v1/test-sessions", body)
        self.assertIn("&quot;db&quot;: &quot;dataset:dev&quot;", body)
        self.assertIn("&quot;mock_memory_mb&quot;: 1536", body)
        self.assertIn("&quot;memory_mb&quot;: 5300", body)
        self.assertEqual(self.sudo_calls("test-session create"), [], "nothing is asked before Run")
        pending = re.search(r'name="pending" value="([^"]+)"', body)[1]
        status, headers, body = self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending})
        self.assertEqual(status, 303, body)
        self.assertRegex(headers["Location"], r"^/testenv/project/alpha_shop\?session=ts-[a-f0-9]{12}$")
        self.assertTrue(self.sudo_calls("test-session create"))
        self.assertIn("--memory-mb=5300", str(self.sudo_calls("test-session create")))
        self.assertIn("5300 MB requested", self.request("GET", headers["Location"])[2])
        audit = self.log.read_text()
        self.assertIn("user=user:admin client=127.0.0.1 testenv POST /test-sessions project=alpha_shop db=dataset:dev (asked)", audit)
        self.assertIn("create project=alpha_shop db=dataset:dev id=ts-", audit)
        status, _, body = self.request("GET", headers["Location"])
        self.assertIn("creating", body)
        sid = headers["Location"].split("session=")[1]
        self.assertIn(f'name="session" value="{sid}"', body)
        self.assertIn("vm.example", body)
        self.assertIn('data-label="Host">local</td>', body)
        self.assertIn('name="action" value="testenv-destroy"', body, "a live session: destroy and extend")
        self.assertEqual(self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending})[0], 400, "single use")

    def test_shop_comparison_only_accepts_two_pinned_commits_at_session_creation(self):
        ui = load_web_ui()

        def create(body):
            return ui.testenv_request("POST", "/test-sessions", {}, {}, {"project": "alpha", **body}, "token:agent")

        base, fix = "a" * 40, "b" * 40
        form = {"project": "alpha", "shop_ref": base, "shop_revert": fix}
        self.assertEqual(ui.plan_testenv_create(form, {}).body, form)
        with self.assertRaises(ui.Invalid):
            ui.plan_testenv_create(dict(form, shop_ref="master"), {})
        self.assertNotIn("shop_revert", ui.plan_testenv_create(dict(form, shop_revert=""), {}).body)
        with patch.object(ui, "test_session_helper", return_value=(200, {"session": {"id": "ts-0123456789ab"}})) as helper:
            for body in ({"shop_revert": fix}, {"shop_ref": "master", "shop_revert": fix},
                         {"shop_ref": base, "shop_revert": None}, {"shop_ref": base, "shop_revert": [fix]},
                         {"shop_ref": base, "shop_revert": "--help"}):
                self.assertEqual(create(body)[0], 400)
            helper.assert_not_called()
            self.assertEqual(create({"shop_ref": base, "shop_revert": fix})[0], 202)
            arguments = helper.call_args.args[0]
            self.assertIn(("--shop-ref", base), arguments)
            self.assertIn(("--shop-revert", fix), arguments)
        shown = ui.Page.shop_revision({"shop_ref": base, "shop_revert": fix, "shop_tree": "c" * 40})
        for value in (base, fix, "c" * 40):
            self.assertIn(value[:12], shown)

    def test_a_database_reset_has_its_form_its_route_and_the_errors_of_the_helper(self):
        self.prepare_testenv()
        self.write_session(status="creating")
        status, _, body = self.request("GET", "/testenv/project/alpha_shop")
        self.assertNotIn('value="testenv-reset-db"', body, "the form is not offered before the session is ready")
        self.write_session()
        status, _, body = self.request("GET", "/testenv/project/alpha_shop")
        self.assertIn('name="action" value="testenv-reset-db"', body)
        self.assertIn("POST /api/v1/test-sessions/{session}/reset-db", body)
        self.write_session(step="reset-db", db_reset_step="test-prepare")
        self.assertRegex(self.request("GET", "/testenv/project/alpha_shop")[2], r"Database reset</th><td><span class=\"warn\">running</span> "
                                                                                 r"<span class=\"muted\">test-prepare")
        self.write_session(db_resets=2, db_reset_at=1700000500)
        self.assertIn("2× · last 2023-11-14", self.request("GET", "/testenv/project/alpha_shop")[2])
        self.write_session()
        form = {"action": "testenv-reset-db", "project": "alpha_shop", "session": "ts-0123456789ab", "csrf": self.csrf()}
        self.assertEqual(self.request("POST", "/preview", {**form, "session": "../x"})[0], 400)
        status, _, body = self.request("POST", "/preview", form)
        self.assertEqual(status, 200, body)
        self.assertIn("POST /api/v1/test-sessions/ts-0123456789ab/reset-db", body)
        self.assertEqual(self.sudo_calls("test-session reset-db"), [], "nothing is asked before Run")
        # The session has no clone here, so the helper refuses it: its 409 reaches the web page, not a worker.
        pending = re.search(r'name="pending" value="([^"]+)"', body)[1]
        status, _, body = self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending})
        self.assertIn(status, (200, 303, 409), body)
        self.assertTrue(self.sudo_calls("test-session reset-db"))
        # The API route: 404 for an unknown session, 409 while the session is not ready, and 202 where the helper accepts.
        viewer, _ = self.user_with("viewer", testenv="view")
        self.assertEqual(self.request("POST", "/preview", {**form, "csrf": self.csrf()}, login=viewer)[0], 403)
        web_ui = load_web_ui()
        accepted = {"session": {"id": "ts-0123456789ab", "step": "reset-db"}}
        with patch.object(web_ui, "test_session_helper", lambda arguments, *more, **keywords: (200, accepted)) as _:
            status, data, audit = web_ui.testenv_request("POST", "/test-sessions/{session}/reset-db",
                                                         {"{session}": "ts-0123456789ab"}, {}, None, "token:agent")
        self.assertEqual((status, data), (202, accepted))
        self.assertIn("reset-db id=ts-0123456789ab", audit)
        for code in (404, 409):
            with patch.object(web_ui, "test_session_helper", lambda arguments, *more, **keywords: (code, {"error": "x", "status": code})):
                self.assertEqual(web_ui.testenv_request("POST", "/test-sessions/{session}/reset-db",
                                                        {"{session}": "ts-0123456789ab"}, {}, None, "t")[0], code)

    def test_a_report_and_a_log_are_rendered_safely(self):
        self.prepare_testenv()
        hostile = '<script>alert(1)</script><img src=x onerror=alert(2)>'
        directory = self.write_run("run-0123456789ab", error=hostile, grep=hostile, created_by=hostile,
                                   errors=[hostile], artifacts=[{"name": "001-trace.zip", "size": 3, "content_type": "application/zip"}],
                                   tests=[{"test_id": "t1", "file": hostile, "title": hostile, "status": "failed",
                                           "attempts": 2, "error": hostile + "\nline 2", "artifacts": ["001-trace.zip", "../x"]}])
        (directory / "log").write_text("start\n" + hostile + "\nhttps://u:secret@example.com/?token=abc\n")
        (directory / "artifacts").mkdir()
        (directory / "artifacts/001-trace.zip").write_bytes(b"zip")
        status, _, body = self.request("GET", "/testenv/runs/run-0123456789ab")
        self.assertEqual(status, 200, body)
        self.assertNotIn("<script>alert", body)
        self.assertNotIn("<img src=x", body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertIn("15 passed", body)
        self.assertIn("1 failed", body)
        self.assertIn('href="/testenv/runs/run-0123456789ab/artifacts/001-trace.zip"', body)
        self.assertNotIn("artifacts/../x", body)
        self.assertIn("***@example.com", body, "credentials in the log are redacted")
        self.assertNotIn("secret@", body)
        status, headers, data = self.request("GET", "/testenv/runs/run-0123456789ab/artifacts/001-trace.zip")
        self.assertEqual((status, data), (200, "zip"))
        self.assertEqual(headers["Content-Security-Policy"], "default-src 'none'; sandbox")
        # An artifact past the record's first RECORD_ARTIFACTS (artifacts.json keeps every one) is served too.
        (directory / "artifacts/250-error-context.md").write_text("# context")
        status, _, data = self.request("GET", "/testenv/runs/run-0123456789ab/artifacts/250-error-context.md")
        self.assertEqual((status, data), (200, "# context"), "not only the artifacts run.json lists")
        self.assertEqual(self.request("GET", "/testenv/runs/run-0123456789ab/artifacts/251-gone.md")[0], 404)
        watcher, _ = self.user_with("watcher", testenv="view")
        status, _, body = self.request("GET", "/testenv/runs/run-0123456789ab", login=watcher)
        self.assertEqual(status, 200)
        self.assertIn('The log needs the permission "manage"', body)
        self.assertNotIn("start", body.split("Log")[-1] if "<h2>Log</h2>" in body else "", "view: no log")
        status, _, body = self.request("GET", "/testenv")
        self.assertNotIn("<script>alert", body)
        for path in ("/testenv", "/testenv/project/alpha_shop", "/testenv/runs/run-0123456789ab", "/testenv/settings"):
            self.assert_board_cells_labelled(self.request("GET", path)[2])

    def test_runs_page_by_page_and_a_cancel_is_previewed(self):
        self.prepare_testenv()
        for number in range(25):
            directory = self.write_run(f"run-{number:012x}", status="running" if number == 24 else "passed")
            os.utime(directory / "run.json", (1700000000 + number, 1700000000 + number))
        status, _, body = self.request("GET", "/testenv/project/alpha_shop")
        self.assertEqual(status, 200, body)
        self.assertIn("run-000000000018", body, "the newest first")
        self.assertNotIn("run-000000000000", body)
        self.assertIn('href="?page=1"', body)
        status, _, body = self.request("GET", "/testenv/project/alpha_shop?page=1")
        self.assertIn("run-000000000000", body)
        self.assertNotIn("run-000000000018", body)
        status, _, body = self.request("GET", "/testenv/runs/run-000000000018")
        self.assertIn('name="action" value="testenv-cancel"', body)
        status, _, body = self.preview("testenv-cancel", run="run-000000000018", project="alpha_shop")
        self.assertEqual(status, 200, body)
        self.assertIn("POST /api/v1/runs/run-000000000018/cancel", body)
        self.assertEqual(self.preview("testenv-cancel", run="../x")[0], 400)
        for fields in ({"target": "test", "project": "alpha_shop"}, {"target": "prod", "project": "alpha_shop"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.preview("testenv-run", **fields)[0], 400)
        status, _, body = self.preview("testenv-run", target="live", project="alpha_shop", grep="@smoke", files="a.spec.ts\nb.spec.ts:3")
        self.assertEqual(status, 200, body)
        self.assertIn("LIVE", body)
        self.assertIn("&quot;files&quot;: [", body)

    def test_the_test_settings_are_an_administrators_and_checked_by_test_session(self):
        self.prepare_testenv()
        status, _, body = self.request("GET", "/testenv/settings")
        self.assertEqual(status, 200, body)
        for text in ('name="setting:TEST_HOSTS"', "TEST_HOST_ROLE", "TEST_BUILD_CACHE_GB", "TEST_RUN_MEMORY_MB", "TEST_URL_ALPHA_SHOP_STAGE",
                     "TEST_TRUSTED_REFS_ALPHA_SHOP", "UI_ALLOWED_HOSTS", "sudo SETUP_SERVER_TESTS_MEMORY=12G bin/install-ui"):
            self.assertIn(text, body)
        self.assertIn('name="original:TEST_SESSIONS_SHARE_PRODUCTION_HOST" value="accept-risk"', body)
        hosts = "local ssh://user@vm.example/srv/tests"
        status, _, preview = self.preview("testenv-settings", **{"setting:TEST_HOSTS": hosts.replace(" ", "\r\n"), "original:TEST_HOSTS": ""})
        self.assertEqual(status, 200, preview)
        self.assertIn(f"TEST_HOSTS={hosts}", preview)
        self.assertEqual(self.preview("testenv-settings", **{"setting:TEST_HOSTS": hosts.replace(" ", "\r\n"),
                                                             "original:TEST_HOSTS": hosts})[0], 400, "whitespace alone is unchanged")
        pool = "\n".join(f"ssh://user@vm-{n}.example/srv/tests" for n in range(32))
        self.assertEqual(self.preview("testenv-settings", **{"setting:TEST_HOSTS": pool})[0], 200)
        self.assertEqual(self.preview("testenv-settings", **{"setting:TEST_BUILD_CACHE_GB": "", "original:TEST_BUILD_CACHE_GB": ""})[0],
                         400, "nothing changed")
        status, _, body = self.preview("testenv-settings", **{"setting:TEST_BUILD_CACHE_GB": "20", "original:TEST_BUILD_CACHE_GB": ""})
        self.assertEqual(status, 200, body)
        self.assertIn("TEST_BUILD_CACHE_GB=20", body)
        pending = re.search(r'name="pending" value="([^"]+)"', body)[1]
        status, _, body = self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending})
        # The tests run test-session as this account, not root: it refuses to write, and the page says so.
        self.assertEqual(status, 403, body)
        self.assertIn("written by root only", body)
        self.assertIn("settings-set TEST_BUILD_CACHE_GB=20 (asked)", self.log.read_text())

    def write_session(self, **fields):
        directory = self.tree.root / "test-sessions/alpha_shop"
        directory.mkdir(parents=True, exist_ok=True)
        data = {"id": "ts-0123456789ab", "project": "alpha_shop", "status": "ready", "db": "dataset:dev",
                "created_at": 1700000000, "expires_at": 4102444800, **fields}
        (directory / "session.json").write_text(json.dumps(data))
        return directory

    def test_a_sessions_page_and_its_unified_report_by_category(self):
        self.prepare_testenv()
        directory = self.write_session()
        results = directory / "repo/app/.generated/test/data/playwright"
        (results / "report").mkdir(parents=True)
        (directory / "repo/app/Makefile").write_text("")
        hostile = "<script>alert(1)</script>"
        cases = {"e2e:CART-7": {"id": "e2e:CART-7", "kind": "e2e", "title": "[CODE] CART-7 pays " + hostile, "outcome": "failed",
                                "file": "cart.spec.ts", "line": 12, "error": {"message": "expected 10"},
                                "annotations": [{"type": "defect", "description": "the voucher is ignored"}]},
                 "e2e:GT-6": {"id": "e2e:GT-6", "kind": "e2e", "title": "[CODE] GT-6 tracks", "outcome": "failed",
                              "annotations": [{"type": "environment", "description": "no API key on this copy"}]},
                 "e2e:Q-1": {"id": "e2e:Q-1", "kind": "e2e", "title": "[CODE] Q-1 asks", "outcome": "blocked",
                             "annotations": [{"type": "question"}]},
                 "e2e:U-1": {"id": "e2e:U-1", "kind": "e2e", "title": "[CODE] U-1 plain", "outcome": "failed"},
                 "e2e:HOME-1": {"id": "e2e:HOME-1", "kind": "e2e", "title": "[CODE] HOME-1 opens", "outcome": "passed"}}
        (results / "report/report.json").write_text(json.dumps({"cases": cases, "gate": {"verdict": "fail", "reasons": ["4 failed"]},
                                                               "kinds": {"e2e": {"status": "failed", "counts": {"failed": 3}}}}))
        (results / "report/index.html").write_text("<html></html>")
        self.write_run("run-0123456789ab")
        history = self.tree.root / "test-sessions/.history"
        history.mkdir(parents=True)
        (history / "ts-00000000000a.json").write_text(json.dumps({
            "id": "ts-00000000000a", "project": "alpha_shop", "status": "failed", "step": "test-prepare", "db": "dataset:dev",
            "created_at": 1600000000, "ended_at": int(time.time())}))
        status, _, body = self.request("GET", "/testenv/project/alpha_shop")
        self.assertIn('href="/testenv/sessions/ts-0123456789ab"', body, "the session's id links to its page")
        self.assertIn('href="/testenv/sessions/ts-00000000000a"', body, "and the ended sessions still readable")
        self.assertIn("at test-prepare", body)
        self.assertLess(body.index("ts-0123456789ab"), body.index("ts-00000000000a"), "newest first")
        self.assertIn("ts-00000000000a", self.request("GET", "/testenv/sessions/ts-00000000000a")[2])
        status, _, body = self.request("GET", "/testenv/sessions/ts-0123456789ab")
        self.assertEqual(status, 200, body)
        self.assertIn('href="/testenv/sessions/ts-0123456789ab/report"', body)
        self.assertIn('href="/testenv/sessions/ts-0123456789ab/report.zip"', body)
        self.assertIn("run-0123456789ab", body, "its runs")
        self.assert_board_cells_labelled(body)
        status, _, body = self.request("GET", "/testenv/sessions/ts-0123456789ab/report")
        self.assertEqual(status, 200, body)
        self.assertNotIn("<script>alert", body)
        self.assertIn("[CODE] CART-7 pays &lt;script&gt;", body)
        self.assertIn("cart.spec.ts:12", body)
        self.assertIn("the voucher is ignored", body)
        for count, category in ((1, "defect"), (1, "question"), (1, "environment"), (1, "unannotated")):
            self.assertIn(f'<b><a href="?category={category}">{count}</a></b><span>{category}</span>', body)
        self.assertIn("4 failed or blocked", body)
        self.assertNotIn("HOME-1", body, "by default the cases that did not pass")
        self.assertIn('<span class="chip bad">fail</span>', body, "the gate")
        self.assert_board_cells_labelled(body)
        body = self.request("GET", "/testenv/sessions/ts-0123456789ab/report?category=environment")[2]
        self.assertIn("GT-6", body)
        self.assertNotIn("CART-7", body)
        self.assertIn("HOME-1", self.request("GET", "/testenv/sessions/ts-0123456789ab/report?outcome=all")[2])
        status, headers, data = self.request("GET", "/testenv/sessions/ts-0123456789ab/report.zip", raw=True)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="ts-0123456789ab-report.zip"')
        self.assertEqual(sorted(zipfile.ZipFile(io.BytesIO(data)).namelist()), ["index.html", "report.json"])
        watcher, _ = self.user_with("watcher", testenv="view")
        self.assertEqual(self.request("GET", "/testenv/sessions/ts-0123456789ab/report", login=watcher)[0], 200)
        self.assertEqual(self.request("GET", "/testenv/sessions/ts-00000000000f")[0], 404)
        status, _, body = self.request("GET", "/testenv/sessions/ts-00000000000f/report")
        self.assertEqual(status, 404)
        self.assertIn("there is no session ts-00000000000f", body)

    def test_security_tab_shows_reported_risk_and_test_evidence_separately(self):
        self.prepare_testenv()
        directory = self.write_session()
        results = directory / "repo/app/.generated/test/data/playwright/report"
        results.mkdir(parents=True)
        (directory / "repo/app/Makefile").write_text("")
        path = "/testenv/sessions/ts-0123456789ab/report"
        report_file = results / "report.json"
        report = {"cases": {"demo": {"title": "Session test", "outcome": "failed", "gates": False}},
                  "kinds": {"deps-audit": {"findings": [
                      {"rule": "deps-audit.prestashop", "message": "CVE-2000-0001 <script>alert(1)</script>"},
                      {"rule": "deps-audit.composer", "message": "allowed: reviewed & recorded"}]}}}
        report_file.write_text(json.dumps(report))
        self.assertIn("Security summary unavailable", self.request("GET", path + "?view=security")[2])
        view = report["security"] = {
            "status": "failed", "new": 1, "severity": {"critical": 1, "high": 0, "medium": 0, "low": 0, "unrated": 0},
            "catalog": "2026-12-10T12:15:00+00:00",
            "sources": [{"label": "Core and modules", "section": "PrestaShop", "state": "blocked",
                         "new": 1, "accepted": 0, "detail": "unknown <version>"}],
            "findings": [{"kind": "deps-audit", "index": 0, "source": "Core and modules", "risk": "critical",
                          "accepted": False, "cwes": ["CWE-79"]},
                         {"kind": "deps-audit", "index": 1, "source": "Composer", "risk": "low", "accepted": True}],
            "e2e": [{"id": "demo", "state": "failed", "cwes": ["CWE-204"]}],
            "cwes": [{"id": "CWE-79", "state": "not tested", "tested": 0, "total": 0, "new": 1, "accepted": 0}]}
        report_file.write_text(json.dumps(report))
        overview = self.request("GET", path)[2]
        for marker in ('href="?view=security"', '1 new finding', view["catalog"]):
            self.assertIn(marker, overview)
        watcher, _ = self.user_with("reviewer", testenv="view")
        status, _, page = self.request("GET", path + "?view=security", login=watcher)
        self.assertEqual(status, 200, page)
        for marker in ('aria-current="page">Security', 'href="?view=overview"', 'CVE-2000-0001 &lt;script&gt;',
                       'unknown &lt;version&gt;', 'Critical', 'Blocked', 'Not tested', 'CWE coverage', 'CWE-79',
                       'Exceptions', 'reviewed &amp; recorded', 'Session test', 'data-label="Gates release">No',
                       'href="#cwes"', 'id="cwes"', 'CWE-204', '2026-12-10 12:15:00 UTC',
                       'report.zip', 'Security E2E'):
            self.assertIn(marker, page)
        self.assertNotIn("<script>alert", page)
        self.assert_board_cells_labelled(page)
        view["findings"][0]["index"] = -1
        view["cwes"] *= 201
        view["cwes"][-1] = {"id": "CWE-9999", "state": "not tested"}
        report_file.write_text(json.dumps(report))
        page = self.request("GET", path + "?view=security")[2]
        self.assertIn("Finding unavailable", page)
        self.assertIn("view=security&amp;cwes=200#cwes", page)
        self.assertNotIn("CWE-9999", page)
        self.assertIn("CWE-9999", self.request("GET", path + "?view=security&cwes=200")[2])

    def test_a_failed_creates_diagnostics_are_shown_with_its_session(self):
        self.prepare_testenv()
        directory = self.write_session(status="failed", step="test-prepare", error="make test-prepare failed",
                                       ended_at=int(time.time()), diagnostics={
                                           "step": "test-prepare", "error": "make test-prepare failed",
                                           "collected_at": "2026-12-08T10:00:00Z", "bytes": 80,
                                           "containers": [{"name": "alpha-x-test-php-fpm", "status": "running", "restarts": "0",
                                                           "oom": False, "exit": "0"},
                                                          {"name": "alpha-x-test-database", "status": "exited", "restarts": "2",
                                                           "oom": True, "exit": "137"}],
                                           "shop_logs": ["var/logs/prod.log"]})
        (directory / "diagnostics").write_text("the session failed at test-prepare\n== shop log var/logs/prod.log\n"
                                               "  app.CRITICAL: <b>boom</b>\n")
        for path in ("/testenv/project/alpha_shop", "/testenv/sessions/ts-0123456789ab"):
            with self.subTest(path=path):
                body = self.request("GET", path)[2]
                self.assertIn("failed at <code>test-prepare</code>", body)
                self.assertIn('<code>alpha-x-test-database</code> <span class="chip bad">exited</span>', body)
                self.assertIn("<code>var/logs/prod.log</code>", body)
                self.assertIn('href="/testenv/sessions/ts-0123456789ab/diagnostics"', body)
        directory = self.write_session(status="destroying", cleanup="the remote test host vm.example cannot be reached")
        self.assertIn("the remote test host vm.example cannot be reached</span> <span class=\"muted\">· tried again",
                      self.request("GET", "/testenv/sessions/ts-0123456789ab")[2], "an incomplete teardown says why")
        self.write_session(status="failed", step="test-prepare", ended_at=int(time.time()), diagnostics={
            "step": "test-prepare", "collected_at": "2026-12-08T10:00:00Z", "containers": [], "shop_logs": []})
        status, _, body = self.request("GET", "/testenv/sessions/ts-0123456789ab/diagnostics")
        self.assertEqual(status, 200, body)
        self.assertIn("app.CRITICAL: &lt;b&gt;boom&lt;/b&gt;", body)
        watcher, _ = self.user_with("watcher", testenv="view")
        self.assertEqual(self.request("GET", "/testenv/sessions/ts-0123456789ab/diagnostics", login=watcher)[0], 403)
        self.assertNotIn("/diagnostics", self.request("GET", "/testenv/sessions/ts-0123456789ab", login=watcher)[2],
                         "view: the summary, not the logs")
        token, _ = self.new_token("agent", [self.agents_group(testenv="manage")])
        status, _, answer = self.api_call("/api/v1/test-sessions/ts-0123456789ab/diagnostics", token)
        self.assertEqual(status, 200, answer)
        self.assertIn("app.CRITICAL", answer["log"])
        status, _, answer = self.api_call("/api/v1/test-sessions/ts-0123456789ab", token)
        self.assertEqual(answer["session"]["diagnostics"]["step"], "test-prepare")

    def test_a_ready_sessions_shop_logs_have_a_page_and_an_api_route_for_manage(self):
        self.prepare_testenv()
        (self.root / "tsbin/docker").write_text(
            "#!/bin/sh\ncase \"$1\" in ps) echo c1;; inspect) printf '/alpha-x-test-php-fpm\\trunning\\t0\\tfalse\\t0\\t2026-12-09T09:00:00Z\\n';;\n"
            "logs) echo '2026-12-09T10:05:00.000000000Z PHP Fatal error:  Uncaught <i>x</i>';; esac\n")
        (self.root / "tsbin/docker").chmod(0o755)
        directory = self.write_session(compose_project="alpha-x-test")
        (directory / "repo/app/Makefile").parent.mkdir(parents=True)
        (directory / "repo/app/Makefile").write_text("")
        logs = directory / "repo/app/.generated/test/app/var/logs"
        logs.mkdir(parents=True)
        (logs / "prod-20261209.log").write_text(
            "[2026-12-09 09:00:00] app.ERROR: old [] []\n[2026-12-09 10:01:00] app.CRITICAL: <b>boom</b> password=hunter2 [] []\n"
            "Stack trace:\n#0 {main}\n[2026-12-09 10:02:00] app.INFO: fine [] []\n")
        # Last written at its last entry (as a real log): the shop clock is UTC whenever the test runs.
        stamp = 1796810521  # 2026-12-09T10:02:01Z
        os.utime(logs / "prod-20261209.log", (stamp, stamp))
        page = self.request("GET", "/testenv/sessions/ts-0123456789ab")[2]
        self.assertIn('href="/testenv/sessions/ts-0123456789ab/shop-logs"', page)
        status, _, body = self.request("GET", "/testenv/sessions/ts-0123456789ab/shop-logs?since=2026-12-09T10:00:00Z")
        self.assertEqual(status, 200, body)
        self.assertIn("app.CRITICAL: &lt;b&gt;boom&lt;/b&gt; password=***", body)
        self.assertIn("<li>#0 {main}</li>", body)
        self.assertIn("PHP Fatal error:  Uncaught &lt;i&gt;x&lt;/i&gt;", body)
        for left_out in ("old [] []", "app.INFO", "hunter2"):
            self.assertNotIn(left_out, body)
        self.assertIn('name="since" value="2026-12-09T10:00:00Z"', body)
        self.assertIn("app.INFO: fine", self.request("GET", "/testenv/sessions/ts-0123456789ab/shop-logs?level=all")[2])
        self.assertEqual(self.request("GET", "/testenv/sessions/ts-0123456789ab/shop-logs?level=warn")[0], 400)
        self.assertEqual(self.request("GET", "/testenv/sessions/ts-0123456789ab/shop-logs?lines=0")[0], 400)
        watcher, _ = self.user_with("watcher", testenv="view")
        self.assertEqual(self.request("GET", "/testenv/sessions/ts-0123456789ab/shop-logs", login=watcher)[0], 403)
        self.assertNotIn("/shop-logs", self.request("GET", "/testenv/sessions/ts-0123456789ab", login=watcher)[2])
        viewer, _ = self.new_token("viewer", ["group-watcher"])
        self.assertEqual(self.api_call("/api/v1/test-sessions/ts-0123456789ab/shop-logs", viewer)[0], 403)
        token, _ = self.new_token("agent", [self.agents_group(testenv="manage")])
        status, _, answer = self.api_call("/api/v1/test-sessions/ts-0123456789ab/shop-logs?since=2026-12-09T10:00:00Z&lines=2", token)
        self.assertEqual(status, 200, answer)
        self.assertEqual(sorted(answer), ["files", "session", "since"] if "note" not in answer else ["files", "note", "session", "since"])
        files = {item["name"]: item for item in answer["files"]}
        self.assertEqual(files["var/logs/prod-20261209.log"]["lines"][-1], "#0 {main}")
        self.assertEqual(len(files["var/logs/prod-20261209.log"]["lines"]), 2)
        self.assertTrue(files["var/logs/prod-20261209.log"]["truncated"])
        self.assertEqual(self.api_call("/api/v1/test-sessions/ts-0123456789ab/shop-logs?level=x", token)[0], 400)
        self.assertEqual(self.api_call("/api/v1/test-sessions/ts-0123456789ab/shop-logs?since=yesterday", token)[0], 400)
        self.assertEqual(self.api_call("/api/v1/test-sessions/ts-0123456789ab/shop-logs?lines=2001", token)[0], 400)
        self.assertEqual(self.api_call("/api/v1/test-sessions/ts-00000000000f/shop-logs", token)[0], 404)
        # A run's own shop-logs.txt artifact is the shop's log lines too: "manage", like the route.
        run = self.write_run("run-0123456789ab", artifacts=[{"name": "shop-logs.txt", "size": 9}, {"name": "001-trace.zip", "size": 3}])
        (run / "artifacts").mkdir()
        (run / "artifacts/shop-logs.txt").write_text("app.CRITICAL\n")
        (run / "artifacts/001-trace.zip").write_text("zip")
        self.assertEqual(self.api_call("/api/v1/runs/run-0123456789ab/artifacts/shop-logs.txt", viewer)[0], 403)
        self.assertEqual(self.request("GET", "/testenv/runs/run-0123456789ab/artifacts/shop-logs.txt", login=watcher)[0], 403)
        self.assertEqual(self.request("GET", "/testenv/runs/run-0123456789ab/artifacts/001-trace.zip", login=watcher)[0], 200)
        # What the shop served while the run went on (observed-*: access lines, mock journal) is "manage" too.
        (run / "artifacts/observed-access.log").write_text("GET /\n")
        self.assertEqual(self.api_call("/api/v1/runs/run-0123456789ab/artifacts/observed-access.log", viewer)[0], 403)
        self.assertEqual(self.request("GET", "/api/v1/runs/run-0123456789ab/artifacts/observed-access.log",
                                      headers={"Authorization": f"Bearer {token}"})[2], "GET /\n")
        self.assertEqual(self.request("GET", "/api/v1/runs/run-0123456789ab/artifacts/shop-logs.txt",
                                      headers={"Authorization": f"Bearer {token}"})[2], "app.CRITICAL\n")
        self.write_session(status="failed", diagnostics={"step": "build", "containers": []})
        status, _, answer = self.api_call("/api/v1/test-sessions/ts-0123456789ab/shop-logs", token)
        self.assertEqual(status, 409, answer)
        self.assertIn("diagnostics of its failed create were kept", answer["error"])
        self.assertNotIn("/shop-logs", self.request("GET", "/testenv/sessions/ts-0123456789ab")[2], "no link for an ended session")
        spec = self.api_call("/api/v1/openapi.json", token)[2]
        shown = spec["paths"]["/api/v1/test-sessions/{session}/shop-logs"]["get"]
        self.assertEqual(sorted(item["name"] for item in shown["parameters"]), ["level", "lines", "session", "since"])

    def test_the_run_form_has_the_shared_frameworks_fields_and_the_run_page_its_answers(self):
        self.prepare_testenv()
        self.write_session(framework=True, autotest_prepared_at=1700000300, setup={"commit": "a" * 40, "tag": "v10.4.0"},
                           setup_rebuilt=True, ready_at=1700000400, shop_dropped={"symlink": 2},
                           media={"set": "dev", "present": True, "created_at": "2026-12-01T10:00:00Z", "files": 42},
                           client_run_id="ci-9")
        body = self.request("GET", "/testenv/project/alpha_shop")[2]
        for name in ("kind", "workers", "projects", "report", "tests_ref", "area", "module", "asana", "changed", "suite", "case",
                     "rerun_failed", "rerun_not_run", "env_ref", "patch"):
            self.assertRegex(body, rf'name="{name}"', name)
        for text in ("<code>v10.4.0</code>", "its images built first", "shared test framework, prepared 2023-11-14",
                     "set <code>dev</code>", "symlink 2", "client_run_id <code>ci-9</code>", "ready 2023-11-14"):
            self.assertIn(text, body)
        session = {"project": "alpha_shop", "target": "test", "session": "ts-0123456789ab"}
        status, _, body = self.preview("testenv-run", kind="phpstan", module="cart", **session)
        self.assertEqual(status, 200, body)
        self.assertIn("&quot;kind&quot;: &quot;phpstan&quot;", body)
        self.assertIn("&quot;module&quot;: &quot;cart&quot;", body)
        status, _, body = self.preview("testenv-run", kind="e2e", workers="auto", projects="candidate project", report="new",
                                       tests_ref="falsify", patch="diff --git a/x b/x\r\n+1\r\n", **session)
        self.assertEqual(status, 200, body)
        for text in ("&quot;workers&quot;: &quot;auto&quot;", "&quot;candidate&quot;,", "&quot;report&quot;: &quot;new&quot;",
                     "&quot;tests_ref&quot;: &quot;falsify&quot;", "(22 bytes, below)", '<li class="add">+1</li>'):
            self.assertIn(text, body)
        self.assertNotIn("&quot;kind&quot;", body, "e2e, the default, is not sent")
        for fields in ({"module": "cart"}, {"kind": "Bad Kind"}, {"env_ref": "release"}, {"projects": "a b a"},
                       {"report": "old"}, {"workers": "9"}, {"kind": "phpstan", "target": "stage"},
                       {"target": "live", "patch": "x"}, {"target": "stage", "projects": "candidate"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.preview("testenv-run", **{**session, **fields})[0], 400)
        status, _, body = self.preview("testenv-run", project="alpha_shop", target="stage", env_ref="release")
        self.assertIn("&quot;env_ref&quot;: &quot;release&quot;", body)
        self.write_run("run-0123456789ab", status="queued", queued=True, waiting=True, test_kind="phpstan",
                       selection={"module": "cart"}, report="add", queue_note="not enough memory now: 900 MB free",
                       workers=3, workers_auto={"base": 3, "less": ["MemAvailable 5000 MB is under 5632 MB"],
                                                "available_mb": 5000, "gate": "the memory gate allows 3"},
                       tests=[{"test_id": "t", "id": "CART-7", "file": "cart.spec.ts", "line": 12, "title": "[CODE] CART-7 pays",
                               "status": "failed", "attempts": 1, "error": "expected 10", "step": "cart.spec.ts:20",
                               "annotations": [{"type": "defect", "description": "the voucher is ignored"},
                                               {"type": "question", "description": None}]}])
        body = self.request("GET", "/testenv/runs/run-0123456789ab")[2]
        for text in ("not enough memory now: 900 MB free", "kind: <code>phpstan</code>", "module: <code>cart</code>",
                     "report: <code>add</code>", "one less: MemAvailable 5000 MB is under 5632 MB", "5000 MB available",
                     "<code>CART-7</code> · cart.spec.ts:12", "step cart.spec.ts:20",
                     '<span class="chip bad">defect</span> the voucher is ignored', '<span class="chip warn">question</span>'):
            self.assertIn(text, body)
        self.assert_board_cells_labelled(body)

    @staticmethod
    def forms_of(body):
        """{action: the names of its fields} of a page's forms (every form of one action together)."""
        found = {}
        for form in re.findall(r'<form\b.*?</form>', body, re.S):
            action = re.search(r'name="action" value="([^"]+)"', form)
            if action:
                found.setdefault(action[1], set()).update(re.findall(r'\bname="([^"]+)"', form))
        return found

    def test_every_testenv_route_and_request_field_has_a_web_counterpart(self):
        web_ui = load_web_ui()
        self.prepare_testenv()
        places = {"{project}": "alpha_shop", "{session}": "ts-0123456789ab", "{run}": "run-0123456789ab",
                  "{running}": "run-0123456789ac"}
        pages = {}
        directory = self.write_session(diagnostics={"step": "build", "containers": []}, poisoned=True,
                                       poisoned_at=1765274400, poisoned_by="run-0123456789ab",
                                       poisoned_reason="ISOLATED RUN STOPPED: sentinel changed")
        (directory / "diagnostics").write_text("the session failed at build\n")
        (directory / "repo/app/.generated/test/data/playwright/report").mkdir(parents=True)
        (directory / "repo/app/Makefile").write_text("")
        (directory / "repo/app/.generated/test/data/playwright/report/report.json").write_text('{"cases": {}}')
        run = self.write_run("run-0123456789ab", artifacts=[{"name": "001-trace.zip", "size": 3}],
                             tests=[{"test_id": "t", "title": "t", "status": "failed", "artifacts": ["001-trace.zip"]}])
        (run / "log").write_text("start\n")
        self.write_run("run-0123456789ac", status="running")
        pending = re.search(r'name="pending" value="([^"]+)"', self.preview("update-setup")[2])[1]
        status, headers, _ = self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending})
        self.assertEqual(status, 303)
        places["{job}"] = headers["Location"].rsplit("/", 1)[1]  # a job run from the web: its page is /job/<id>
        def body(path):
            for place, given in places.items():
                path = path.replace(place, given)
            if path not in pages:
                status, _, pages[path] = self.request("GET", path)
                self.assertEqual(status, 200, f"{path}: {pages[path][:300]}")
            return pages[path]
        routes = {(method, route) for method, route, *_ in web_ui.TESTENV_ROUTES}
        self.assertFalse(set(API_ONLY_ROUTES) - routes, "an API_ONLY_ROUTES entry names no route")
        self.assertFalse(set(WEB_COUNTERPARTS) - routes, "a WEB_COUNTERPARTS entry names no route")
        for key in sorted(routes):
            with self.subTest(route=key):
                if key in API_ONLY_ROUTES:
                    self.assertTrue(API_ONLY_ROUTES[key], "an API-only route says why")
                    continue
                self.assertIn(key, WEB_COUNTERPARTS, f"{key[0]} {key[1]} has no place in the web UI: add one (and to "
                                                     "WEB_COUNTERPARTS), or list it in API_ONLY_ROUTES with the reason")
                kind, path, *detail = WEB_COUNTERPARTS[key]
                page = body(path)
                if kind == "link":
                    target = detail[0]
                    for place, given in places.items():
                        target = target.replace(place, given)
                    self.assertIn(target, page, f"{path} does not lead to {target}")
                elif kind == "action":
                    self.assertIn(detail[0], self.forms_of(page), f"{path} has no form of {detail[0]}")
        # Every field of a request body has its form field (or the reason it has none).
        requests = {route: web_ui.TESTENV_SCHEMAS[name] for route, name in web_ui.TESTENV_REQUESTS.items()}
        requests.update(web_ui.ADMIN_BODIES)
        posted = {route for method, route in routes if method == "POST" and route not in ("/runs/{run}/cancel",
                                                                                        web_ui.BACKUP_IMPORT)}  # a gzip body
        self.assertEqual(posted - set(requests), set(), "a POST route without a request schema (TESTENV_REQUESTS)")
        self.assertFalse({route for route, _ in API_ONLY_REQUEST_FIELDS} - set(requests), "a stale API_ONLY_REQUEST_FIELDS entry")
        for route, schema in sorted(requests.items()):
            if ("POST", route) in API_ONLY_ROUTES:
                continue
            _, path, action = WEB_COUNTERPARTS[("POST", route)]
            forms = self.forms_of(body(path))
            for field in sorted(schema["properties"]):
                with self.subTest(route=route, field=field):
                    if (route, field) in API_ONLY_REQUEST_FIELDS:
                        self.assertTrue(API_ONLY_REQUEST_FIELDS[(route, field)])
                        continue
                    named = WEB_FIELD_NAMES.get((route, field), field)
                    where, named = named if isinstance(named, tuple) else (action, named)
                    self.assertIn(named, forms.get(where, set()),
                                  f"{route}'s {field} has no field in the form {where} of {path}: add one, or list it in "
                                  "API_ONLY_REQUEST_FIELDS with the reason")
        for (route, field), why in API_ONLY_REQUEST_FIELDS.items():
            self.assertIn(field, requests[route]["properties"], f"API_ONLY_REQUEST_FIELDS: {route} has no field {field}")

    def test_poisoned_session_banner_and_resume_endpoint(self):
        self.prepare_testenv()
        self.write_session(poisoned=True, poisoned_at=1765274400, poisoned_by="run-0123456789ab",
                           poisoned_reason="ISOLATED RUN STOPPED: sentinel mismatch")
        for path in ("/testenv/project/alpha_shop", "/testenv/sessions/ts-0123456789ab"):
            status, _, body = self.request("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn("Reset DB &amp; resume queue", body)
            self.assertIn("Resume queue", body)
            self.assertIn("ISOLATED RUN STOPPED: sentinel mismatch", body)
            self.assertNotIn("<script>", body.lower())
            self.assertNotIn(" style=", body.lower())
        status, _, preview = self.preview("testenv-resume", project="alpha_shop", session="ts-0123456789ab")
        self.assertEqual(status, 200, preview)
        self.assertIn("POST /api/v1/test-sessions/ts-0123456789ab/resume", preview)
        token, _ = self.new_token("ops-bot", [self.agents_group(testenv="manage")])
        code, _, data = self.api_call("/api/v1/test-sessions/ts-0123456789ab/resume", token, method="POST")
        self.assertEqual(code, 200, data)
        self.assertFalse(data["session"]["poisoned"])

    def test_project_scoped_tokens_actor_audit_and_pending_memory_ui(self):
        self.prepare_testenv()
        self.write_session(status="pending_memory", step="waiting for memory",
                           pending_memory_reason="not enough memory: 2000 MB available, 6496 MB needed")
        for path in ("/testenv/project/alpha_shop", "/testenv/sessions/ts-0123456789ab"):
            status, _, body = self.request("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn("waiting for memory", body)
            self.assertIn("not enough memory: 2000 MB available", body)
        # Create a ready session for beta_docker as well.
        beta_dir = self.tree.root / "test-sessions/beta_docker"
        beta_dir.mkdir(parents=True, exist_ok=True)
        (beta_dir / "session.json").write_text(json.dumps({
            "id": "ts-bbbbbbbbbbbb", "project": "beta_docker", "status": "ready", "db": "dataset:dev",
            "created_at": 1765274400, "expires_at": 1765281600, "format": 4,
        }))
        # Stored API token scoped to alpha_shop via UI form /tokens/save.
        group = self.agents_group(testenv="manage")
        status, _, page = self.request("POST", "/tokens/save", {
            "csrf": self.csrf(), "new": "1", "name": "alpha-agent", f"group:{group}": "1", "projects": "alpha_shop",
        })
        self.assertEqual(status, 200, page)
        self.assertIn("alpha_shop", page)
        scoped_token = re.search(r"ops_[A-Za-z0-9_-]{20,}", page)[0]
        # Scoped token can mutate alpha_shop's session...
        code, _, answer = self.api_call("/api/v1/test-sessions/ts-0123456789ab", scoped_token, method="DELETE")
        self.assertEqual(code, 202, answer)
        self.assertIn("destroy id=ts-0123456789ab status=200 actor=token:alpha-agent", self.log.read_text())
        # ...but gets 403 project_scope when mutating beta_docker's session!
        code, _, refused = self.api_call("/api/v1/test-sessions/ts-bbbbbbbbbbbb", scoped_token, method="DELETE")
        self.assertEqual(code, 403, refused)
        self.assertEqual(refused.get("reason"), "project_scope")
        self.assertIn("beta_docker", refused["error"])
        # Also test env-configured API_PROJECT_TOKENS scoped to alpha_shop.
        env_secret = "envtok_alpha_secret_123456"
        self.port = self.start(API_PROJECT_TOKENS=f"{env_secret}:ci-alpha:alpha_shop")
        code, _, refused = self.api_call("/api/v1/test-sessions/ts-bbbbbbbbbbbb/reset-db", env_secret, method="POST")
        self.assertEqual(code, 403, refused)
        self.assertEqual(refused.get("reason"), "project_scope")
        code, _, ok = self.api_call("/api/v1/test-sessions", env_secret, method="GET")
        self.assertEqual(code, 200, ok)

    def test_shard_form_preview_and_run_page_display(self):
        self.prepare_testenv()
        self.write_session()
        status, _, body = self.preview("testenv-run", project="alpha_shop", target="test", session="ts-0123456789ab",
                                       shard="2/4")
        self.assertEqual(status, 200, body)
        self.assertIn("&quot;shard&quot;: &quot;2/4&quot;", body)
        bad_status, _, _ = self.preview("testenv-run", project="alpha_shop", target="test", session="ts-0123456789ab",
                                        shard="5/4")
        self.assertEqual(bad_status, 400)
        for shard, expected in (("64/64", 200), ("1/65", 400)):
            status, _, _ = self.preview("testenv-run", project="alpha_shop", target="test", session="ts-0123456789ab",
                                         shard=shard)
            self.assertEqual(status, expected)
        self.write_run("run-0123456789ab", shard="2/4", workers=2, cpus=3, memory_mb=1536,
                       note="projects omits project-alone: serial tests in project-alone will not run")
        page = self.request("GET", "/testenv/runs/run-0123456789ab")[2]
        self.assertIn("shard: <code>2/4</code>", page)
        self.assertIn("3 CPUs", page)
        self.assertIn("projects omits project-alone", page)

    def test_the_overview_says_how_many_docker_networks_are_free_and_warns_when_few_are(self):
        (self.stubs / "networks.ls").write_text("".join(f"{index:012x}\n" for index in range(29)))
        (self.stubs / "networks.inspect").write_text("".join(
            f"net{index}\tbridge\t{'ts-0123456789ab' if index < 20 else '<no value>'}\t172.{17 + index}.0.0/16 \n"
            for index in range(15)) + "".join(f"more{index}\tbridge\t<no value>\t192.168.{16 * index}.0/20 \n" for index in range(14)))
        body = self.request("GET", "/")[2]
        self.assertIn("<b>2 / 31</b><span>docker networks free</span>", body)
        self.assertIn("Only 2 of 31 Docker networks are free (15 of test sessions)", body)
        token, _ = self.new_token("watcher", [self.agents_group(overview="view")])
        answer = self.api_call("/api/v1/overview", token)[2]
        self.assertEqual((answer["docker_networks"]["free"], answer["docker_networks"]["sessions"]), (2, 15))
        self.assertTrue(any("Docker networks are free" in item["text"] and item["level"] == "bad" for item in answer["attention"]))

    def test_a_snapshot_a_runs_whole_log_and_the_deploy_branch_from_the_pages(self):
        self.prepare_testenv()
        self.write_session()
        status, _, body = self.preview("testenv-snapshot", project="alpha_shop", target="test", session="ts-0123456789ab",
                                       path="/cart?step=2")
        self.assertEqual(status, 200, body)
        self.assertIn("POST /api/v1/test-sessions/ts-0123456789ab/snapshot", body)
        self.assertIn("&quot;path&quot;: &quot;/cart?step=2&quot;", body)
        status, _, body = self.preview("testenv-snapshot", project="alpha_shop", target="live", path="/")
        self.assertIn("POST /api/v1/snapshots", body)
        self.assertIn("&quot;environment&quot;: &quot;live&quot;", body)
        self.assertIn('class="tape"', body, "LIVE: said above Run")
        for fields in ({"target": "test", "path": "/"}, {"target": "prod", "path": "/"}, {"target": "live", "path": "//evil"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.preview("testenv-snapshot", project="alpha_shop", **fields)[0], 400)
        directory = self.write_run("run-0123456789ab")
        (directory / "log").write_text("".join(f"line {number} https://u:pw@x.example\n" for number in range(20000)))
        body = self.request("GET", "/testenv/runs/run-0123456789ab")[2]
        self.assertIn('href="/testenv/runs/run-0123456789ab/log?offset=0">The whole log, page by page', body)
        status, _, body = self.request("GET", "/testenv/runs/run-0123456789ab/log?offset=0")
        self.assertEqual(status, 200, body)
        self.assertIn("line 0 https://***@x.example", body)
        self.assertIn('href="/testenv/runs/run-0123456789ab/log?offset=', body)
        self.assertNotIn("pw@", body)
        body = self.request("GET", "/testenv/runs/run-0123456789ab/log")[2]
        self.assertIn("line 19999", body, "without an offset: its last page")
        watcher, _ = self.user_with("watcher", testenv="view")
        self.assertEqual(self.request("GET", "/testenv/runs/run-0123456789ab/log?offset=0", login=watcher)[0], 403)
        body = self.request("GET", "/project/alpha_shop")[2]
        self.assertIn('name="action" value="project-branch"', body)
        status, _, body = self.preview("project-branch", project="alpha_shop", branch="release")
        self.assertEqual(status, 200, body)
        self.assertTrue(self.sudo_calls("add-project --check --deploy-branch release --name alpha_shop"))

    def test_a_busy_sessions_extensions_limit_and_queue_are_shown(self):
        self.prepare_testenv()
        moment = int(time.time())
        (self.root / "config/test-sessions.env").write_text("TEST_SESSIONS_SHARE_PRODUCTION_HOST=accept-risk\n"
                                                             "TEST_SESSION_BUSY_MAX_MINUTES=480\n")
        self.write_session(created_at=moment - 400 * 60, expires_at=moment + 7200, ttl_minutes=120, auto_extensions=7,
                           auto_extended_at=moment - 60)
        self.write_run("run-0123456789ab", status="running", started_at=moment - 600, summary=None, finished_at=None)
        for number in range(3):
            self.write_run(f"run-0123456789b{number}", status="queued", waiting=True, queued_at=moment + number,
                           summary=None, finished_at=None)
        body = self.request("GET", "/testenv/sessions/ts-0123456789ab")[2]
        for text in ("extended automatically while busy (7×", "absolute limit", "TEST_SESSION_BUSY_MAX_MINUTES)",
                     "a run running, 3 waiting · about", "does not fit", "its idle time 120 min from its last run"):
            self.assertIn(text, body)
        token, _ = self.new_token("agent", [self.agents_group(testenv="view")])
        shown = self.api_call("/api/v1/test-sessions/ts-0123456789ab", token)[2]["session"]
        self.assertEqual((shown["auto_extensions"], shown["queue"]["queued"], shown["queue"]["fits"]), (7, 3, False))
        self.assertIsNotNone(shown["busy_max_expires_at"])
        self.write_run("run-0123456789c0", status="cancelled", executed=False, end_reason="session_ending",
                       error="session_ending: it would not finish before its session's limit")
        body = self.request("GET", "/testenv/runs/run-0123456789c0")[2]
        self.assertIn('<span class="chip warn">session ending</span> its session\'s end (not executed)', body)
        self.assertIn("TEST_SESSION_BUSY_MAX_MINUTES", self.request("GET", "/testenv/settings")[2])

    def test_a_runs_timing_and_a_tests_history_are_pages(self):
        self.prepare_testenv()
        tests = [{"test_id": f"home.spec.ts › [CODE] HOME-{number} opens", "id": f"HOME-{number}", "file": "home.spec.ts",
                  "title": f"[CODE] HOME-{number} opens <b>", "status": "passed", "duration_ms": 1000 * (number + 1),
                  "timing": {"totalMs": 1000 * (number + 1), "lockWaitMs": 100 * number, "source": "framework",
                             "locks": {"customer:shopper": 100 * number}}} for number in range(25)]
        for identifier, moment in (("run-0123456789aa", 1700000000), ("run-0123456789ab", 1700001000)):
            directory = self.write_run(identifier, status="passed", created_at=moment, tests=tests[:3])
            (directory / "tests.json").write_text(json.dumps(tests))
        status, _, body = self.request("GET", "/testenv/runs/run-0123456789ab")
        self.assertEqual(status, 200, body)
        self.assertIn("Timing", body)
        self.assertIn("1–20 of 25 tests, by total", body)
        self.assertLess(body.index("HOME-24 opens"), body.index("HOME-23 opens"), "the slowest first")
        self.assertNotIn("HOME-0 opens", body.split('id="timing"')[1], "20 at a time")
        self.assertIn("customer:shopper", body)
        self.assertIn('href="?sort=wait"', body)
        self.assertIn('href="?sort=total&amp;toffset=20"', body)
        self.assertIn("&lt;b&gt;", body)
        body = self.request("GET", "/testenv/runs/run-0123456789ab?sort=own&toffset=20")[2]
        self.assertIn("21–25 of 25 tests, by own", body)
        self.assert_board_cells_labelled(body)
        link = re.search(r'href="(/testenv/project/alpha_shop/test\?id=[^"]+)"', body)[1]
        status, _, body = self.request("GET", html.unescape(link))
        self.assertEqual(status, 200, body)
        self.assertLess(body.index("run-0123456789ab"), body.index("run-0123456789aa"), "newest first")
        self.assertIn("median", body)
        self.assert_board_cells_labelled(body)
        token, _ = self.new_token("agent", [self.agents_group(testenv="view")])
        shown = self.api_call("/api/v1/runs/run-0123456789ab?timing_sort=wait", token)[2]["run"]
        self.assertEqual((shown["timing"]["sort"], shown["timing"]["tests"][0]["id"]), ("wait", "HOME-24"))

    def test_a_session_is_refused_when_the_only_host_already_has_this_project(self):
        self.prepare_testenv()
        self.write_session()
        status, _, body = self.preview("testenv-create", project="alpha_shop", dataset="dev")
        self.assertEqual(status, 200, body)
        pending = re.search(r'name="pending" value="([^"]+)"', body)[1]
        moment = time.monotonic()
        status, _, body = self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending})
        self.assertLess(time.monotonic() - moment, 20, "at once, not after the build root's fetch")
        self.assertEqual(status, 409, body)
        self.assertIn("session_exists", body)
        self.assertIn('<a href="/testenv/sessions/ts-0123456789ab">ts-0123456789ab</a>', body)
        self.assertNotIn("one live session per project", body)
        token, _ = self.new_token("agent", [self.agents_group(testenv="manage")])
        status, _, answer = self.json_call("POST", "/api/v1/test-sessions", token, {"project": "alpha_shop", "db": "dataset:dev"})
        self.assertEqual((status, answer["reason"], answer["session"]), (409, "session_exists", "ts-0123456789ab"))
        # Every refusal that names its run or session as a string is answered, never a crashed handler (a proxy's 502).
        web_ui = load_web_ui()
        for route, refusal in (("/runs", {"error": "x", "status": 409, "reason": "client_run_id_conflict", "run": "run-0123456789ab"}),
                               ("/test-sessions", {"error": "x", "status": 503, "reason": "cleanup_pending", "session": "ts-0123456789ab"})):
            with self.subTest(route=route), patch.object(web_ui, "test_session_helper", lambda *a, **k: (refusal["status"], refusal)):
                self.assertEqual(web_ui.testenv_request("POST", route, {}, {}, {"project": "alpha_shop"},
                                                        "user:admin")[0], refusal["status"])
            with patch.object(web_ui, "test_session_helper", lambda *a, **k: (404, {"error": "x", "status": 404, "run": "run-1"})):
                self.assertEqual(web_ui.testenv_request("POST", "/runs/{run}/cancel", {"{run}": "run-0123456789ab"}, {}, {},
                                                        "user:admin")[0], 404)
                self.assertEqual(web_ui.testenv_request("POST", "/runs/cancel", {}, {}, {"project": "a", "client_run_id": "b"},
                                                        "user:admin")[0], 404)

    def test_a_running_runs_failures_so_far_are_on_its_page(self):
        self.prepare_testenv()
        directory = self.write_session()
        (directory / "repo/app").mkdir(parents=True)
        (directory / "repo/app/Makefile").write_text("")
        inbox = directory / "repo/app/.generated/test/data/playwright/report/inbox/e2e"
        inbox.mkdir(parents=True)
        (inbox / "1.json").write_text(json.dumps({
            "title": "[CODE] CART-7 pays <b>x</b>", "file": "specs/FO/cart.spec.ts", "line": 12, "project": "candidate",
            "expectedStatus": "passed", "annotations": [{"type": "environment", "description": "no key on this copy"}],
            "results": [{"status": "failed", "errors": [{"message": "expected 10"}], "attachments": [{"name": "screenshot"}]}]}))
        self.write_run("run-0123456789ab", status="running", started_at=int(time.time()) - 60, summary=None)
        status, _, body = self.request("GET", "/testenv/runs/run-0123456789ab")
        self.assertEqual(status, 200, body)
        self.assertIn("Failed so far", body)
        self.assertIn("1 of 1 finished", body)
        self.assertIn("[CODE] CART-7 pays &lt;b&gt;x&lt;/b&gt;", body)
        self.assertIn("<code>CART-7</code> · specs/FO/cart.spec.ts:12 · candidate", body)
        self.assertIn('<span class="chip muted">environment</span> no key on this copy', body)
        self.assertIn("expected 10", body)
        self.assertIn('href="/testenv/runs/run-0123456789ab">Refresh</a>', body)
        self.assertIn('http-equiv="refresh" content="5"', body, "and it reloads itself while it runs")
        self.assert_board_cells_labelled(body)

    def test_a_stopped_run_is_continued_and_its_failures_rerun_from_its_page(self):
        self.prepare_testenv()
        self.write_run("run-0123456789ab", status="timed_out", not_run=3,
                       tests_counts={"failed": 1, "timedOut": 1, "interrupted": 0, "flaky": 0, "skipped": 4, "passed": 0})
        status, _, body = self.request("GET", "/testenv/runs/run-0123456789ab")
        self.assertEqual(status, 200, body)
        self.assertIn("3 tests – the run stopped before them", body)
        self.assertIn(">Run the 3 tests that did not run</button>", body)
        self.assertIn(">Rerun the 2 failed</button>", body)
        self.assertIn('name="rerun_not_run" value="run-0123456789ab"', body)
        status, _, body = self.preview("testenv-run", project="alpha_shop", target="test", session="ts-0123456789ab",
                                       rerun_not_run="run-0123456789ab")
        self.assertEqual(status, 200, body)
        self.assertIn("Run the tests that did not run of run-0123456789ab", body)
        self.assertIn("&quot;rerun_not_run&quot;: &quot;run-0123456789ab&quot;", body)
        for fields in ({"rerun_not_run": "run-../x"}, {"rerun_failed": "snap-0123456789ab"},
                       {"rerun_failed": "run-0123456789ab", "target": "stage"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.preview("testenv-run", **{"project": "alpha_shop", "target": "test",
                                                                "session": "ts-0123456789ab", **fields})[0], 400)
        self.write_run("run-0123456789ac", status="passed", tests_counts={"failed": 0, "passed": 5})
        body = self.request("GET", "/testenv/runs/run-0123456789ac")[2]
        self.assertNotIn("did not run</button>", body)
        self.assertNotIn("failed</button>", body)
        self.write_run("run-0123456789ad", status="failed", rerun_not_run="run-0123456789ab",
                       tests_counts={"failed": 1})
        body = self.request("GET", "/testenv/runs/run-0123456789ad")[2]
        self.assertIn('Runs the tests that did not run of <a href="/testenv/runs/run-0123456789ab">', body)
        self.assertNotIn("did not run</button>", body, "a failed run: no not-run tests to continue")
        self.assertIn(">Rerun the 1 failed</button>", body)
        watcher, _ = self.user_with("watcher", testenv="view")
        self.assertNotIn('name="rerun_not_run"', self.request("GET", "/testenv/runs/run-0123456789ab", login=watcher)[2],
                         "view: no action")

    def test_the_tests_pages_show_the_assigned_host_and_only_admins_can_probe_the_pool(self):
        self.prepare_testenv()
        directory = self.tree.root / "test-sessions/alpha_shop"
        directory.mkdir(parents=True)
        (directory / "session.json").write_text(json.dumps({
            "id": "ts-0123456789ab", "project": "alpha_shop", "status": "ready", "db": "dataset:dev", "created_at": 1700000000,
            "expires_at": 4102444800, "host": "vm.example", "remote": {"ssh": "tests@vm.example", "path": "/srv/tests", "host": "vm.example"},
            "host_problem": "the remote test host vm.example cannot be reached <b>x</b>"}))
        status, _, body = self.request("GET", "/testenv/project/alpha_shop")
        self.assertEqual(status, 200, body)
        self.assertIn("vm.example", body)
        self.assertIn("cannot be reached &lt;b&gt;x&lt;/b&gt;", body)
        self.assertNotIn("/check", body)
        self.assertEqual(self.request("GET", "/testenv/project/alpha_shop/check")[0], 404)
        self.assertIn('href="/testenv/settings/check"', self.request("GET", "/testenv/settings")[2])
        manager, _ = self.user_with("manager", testenv="manage")
        self.assertEqual(self.request("GET", "/testenv/settings/check", login=manager)[0], 403)
        self.assertEqual(self.sudo_calls("test-session check-host"), [])
        status, _, body = self.request("GET", "/testenv/settings/check")
        self.assertEqual(status, 200, body)
        self.assertIn("<h2>local</h2>", body)
        self.assertEqual(self.sudo_calls("test-session check-host"), [f"-n {self.library}/bin/test-session check-host"])
        self.assert_board_cells_labelled(body)
        page = load_web_ui().Page("admin", "t", {})
        body = page.testenv_check({"hosts": [
            {"host": "local", "checks": [{"name": "memory", "ok": True, "detail": "8000 MB available"}]},
            {"host": "vm.example", "checks": [{"name": "ssh", "ok": False, "detail": "<b>failed</b>"}]}]}, None)
        self.assertIn("<h2>vm.example</h2>", body)
        self.assertIn("8000 MB available", body)
        self.assertIn("&lt;b&gt;failed&lt;/b&gt;", body)
        self.assertIn("No test hosts enabled", page.testenv_check({"hosts": []}, None))
        self.assertIn("invalid pool", page.testenv_check(None, "invalid pool"))
        self.assert_board_cells_labelled(body)

    def test_parallel_sessions_are_visible_and_actions_follow_the_selected_session(self):
        self.prepare_testenv()
        local, remote = "ts-0123456789ab", "ts-bbbbbbbbbbbb"
        directory = self.write_session(host="local")
        sibling = directory.parent / f"alpha_shop.{remote}"
        sibling.mkdir()
        data = json.loads((directory / "session.json").read_text())
        data.update(id=remote, host="vm.example", created_at=1700000010,
                    remote={"host": "vm.example", "ssh": "user@vm.example", "path": "/srv/tests"})
        (sibling / "session.json").write_text(json.dumps(data))
        history = directory.parent / ".history"
        history.mkdir()
        (history / "ts-aaaaaaaaaaaa.json").write_text(json.dumps(
            {**data, "id": "ts-aaaaaaaaaaaa", "status": "destroyed", "created_at": 1700000020, "ended_at": int(time.time())}))
        project = "/testenv/project/alpha_shop"
        overview = self.request("GET", "/testenv")[2]
        self.assertIn("2 live sessions", overview)
        self.assertIn(f'href="{project}?session={remote}#session"', overview)
        self.assert_board_cells_labelled(overview)
        status, _, body = self.request("GET", project)
        self.assertEqual(status, 200, body)
        self.assertIn("vm.example", body)
        self.assertIn('data-label="Host">local</td>', body)
        self.assertIn(f'href="{project}?session={local}#session"', body)
        self.assertIn(f'name="session" value="{remote}"', body, "the newest live session is selected by default")
        self.assertIn('value="testenv-create"', body)
        self.assertNotIn('name="host"', body)
        self.assert_board_cells_labelled(body)
        self.write_run("run-111111111111", session=local)
        self.write_run("run-222222222222", session=remote, host="vm.example")
        chosen = f"{project}?session={local}"
        status, _, body = self.request("GET", chosen)
        self.assertIn("run-111111111111", body)
        self.assertNotIn("run-222222222222", body)
        self.assertIn("run-222222222222", self.request("GET", project)[2])
        self.assertEqual(status, 200, body)
        self.assertIn('value="testenv-run"', body)
        self.assertIn('value="testenv-destroy"', body)
        self.assertEqual(set(re.findall(r'name="session" value="([^"]+)"', body)), {local})
        self.assertIn(f'href="{chosen}"', self.request("GET", f"/testenv/sessions/{local}")[2])
        status, _, preview = self.preview("testenv-reset-db", project="alpha_shop", session=local)
        self.assertIn(f'/test-sessions/{local}/reset-db', preview)
        self.assertIn(f'href="{chosen}"', preview)
        self.assertEqual(self.request("GET", f"{project}?session=ts-eeeeeeeeeeee")[0], 404)
        self.assertEqual(self.request("GET", f"/testenv/project/beta_docker?session={local}")[0], 404)

    def test_workers_and_the_outbound_list_are_shown_and_the_list_is_read_only(self):
        self.prepare_testenv()
        build = self.tree.projects / "alpha_shop"
        (build / "app/config/autotest").mkdir(parents=True)
        (build / "app/config/autotest/egress-allow.txt").write_text("# fonts\nfonts.googleapis.com:443\n*.gstatic.com:443\n")
        for arguments in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "egress"],
                          ["update-ref", "refs/remotes/origin/master", "HEAD"]):
            subprocess.run(["git", "-C", str(build), *arguments], check=True, capture_output=True)
        commit = subprocess.run(["git", "-C", str(build), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        for path in ("/testenv/project/alpha_shop", "/project/alpha_shop"):
            with self.subTest(path=path):
                status, _, body = self.request("GET", path)
                self.assertEqual(status, 200, body)
                self.assertIn("<code>fonts.googleapis.com:443</code>, <code>*.gstatic.com:443</code>", body)
                self.assertIn(f"<code>{commit[:12]}</code>", body)
                self.assertNotIn('name="setting:TEST_EGRESS_ALLOW', body, "no editing: it lives in the repository")
        (build / "app/config/autotest/egress-allow.txt").write_text("fonts.googleapis.com:443 # fonts\n")
        for arguments in (["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-am", "bad"],
                          ["update-ref", "refs/remotes/origin/master", "HEAD"]):
            subprocess.run(["git", "-C", str(build), *arguments], check=True, capture_output=True)
        self.assertIn("line 1: ", self.request("GET", "/testenv/project/alpha_shop")[2], "an invalid file names its line")
        self.write_run("run-0123456789ab", workers=3, memory_mb=2048,
                       egress={"allowed": 12, "refused": 2, "refused_hosts": ["<b>evil.example.com</b>:443"]})
        status, _, body = self.request("GET", "/testenv/runs/run-0123456789ab")
        self.assertIn("3 workers · 2048 MB", body)
        self.assertIn("12 allowed, 2 refused", body)
        self.assertIn("&lt;b&gt;evil.example.com&lt;/b&gt;:443", body)
        self.assertIn("3 workers", self.request("GET", "/testenv/project/alpha_shop")[2])
        session = {"session": "ts-0123456789ab", "project": "alpha_shop", "target": "test"}
        for workers in ("0", "9", "x", "-1"):
            with self.subTest(workers=workers):
                self.assertEqual(self.preview("testenv-run", workers=workers, **session)[0], 400)
        status, _, body = self.preview("testenv-run", workers="4", **session)
        self.assertEqual(status, 200, body)
        self.assertIn("&quot;workers&quot;: 4", body)
        status, _, body = self.preview("testenv-run", **session)
        self.assertNotIn("workers", body.split("<pre")[1].split("</pre>")[0], "empty: the project's default")
        status, _, body = self.request("GET", "/testenv/settings")
        for key in ("TEST_RUN_WORKER_MEMORY_MB", "TEST_EGRESS", "TEST_EGRESS_DENY"):
            self.assertIn(key, body)

    def test_a_projects_media_set_is_shown_and_refreshed_from_the_page(self):
        self.prepare_testenv()
        body = self.request("GET", "/testenv/project/alpha_shop")[2]
        self.assertIn("Media set dev", body)
        self.assertIn("none yet", body)
        media = self.tree.root / "media-sets/alpha_shop"
        media.mkdir(parents=True)
        (media / "dev.tar.gz").write_bytes(b"x" * 2048)
        (media / "dev.tar.gz.json").write_text(json.dumps({"from": "prod", "files": 42, "bytes": 3 * 1048576, "images": 30,
                                                           "categories": 5, "manufacturers": 2, "languages": ["lt-LT"]}))
        body = self.request("GET", "/testenv/project/alpha_shop")[2]
        self.assertIn("3.0 MB in 42 files", body)
        self.assertIn("30 product images, 5 categories, 2 manufacturers, lt-LT", body)
        self.assertIn("made 0 min ago", body)
        self.assertIn('value="testenv-media"', body)
        token, _ = self.new_token("viewer", [self.agents_group(testenv="view")])
        status, _, listed = self.api_call("/api/v1/media-sets?project=alpha_shop", token)
        self.assertEqual(status, 200, listed)
        found = listed["media_sets"]
        self.assertEqual([(item["set"], item["kind"], item["status"], item.get("files")) for item in found],
                         [("dev", "data_set", "ready", 42), ("prod", "environment", "missing", None)],
                         "and the set of each environment with a DB backup here (a backup session's)")
        status, _, body = self.preview("testenv-media", project="alpha_shop", set="dev")
        self.assertEqual(status, 200, body)
        self.assertIn("/api/v1/media-sets/refresh", body)
        pending = re.search(r'name="pending" value="([^"]+)"', body)[1]
        status, headers, body = self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending})
        self.assertEqual((status, headers.get("Location")), (303, "/testenv/project/alpha_shop"), body)
        self.assertTrue(self.sudo_calls("test-session media-refresh --project=alpha_shop --name=dev --by=user:admin --manage"))
        self.assertIn("media-refresh project=alpha_shop set=dev started=True status=200", self.log.read_text())
        watcher, token = self.user_with("watcher", testenv="view")
        self.assertNotIn('value="testenv-media"', self.request("GET", "/testenv/project/alpha_shop", login=watcher)[2])

    def test_an_environments_media_set_is_listed_and_refreshed_from_that_environment(self):
        """delta: TEST_DB_DEFAULT=backup:stage and no data set: the Tests page has the stage set's row with Refresh
        from STAGE (no dev row), a paths-only set shows its paths, and its refresh needs setup's media-set-v2."""
        self.prepare_testenv()
        common = self.tree.projects / "alpha_shop/app/env/common.env"
        common.write_text(common.read_text() + "TEST_DB_DEFAULT=backup:stage\n")
        body = self.request("GET", "/testenv/project/alpha_shop")[2]
        self.assertIn("Media set stage", body)
        self.assertNotIn("Media set dev", body)
        self.assertIn("a session from a STAGE backup has no images or uploads", body)
        self.assertIn("Refresh from STAGE", body)
        media = self.tree.root / "media-sets/alpha_shop"
        media.mkdir(parents=True)
        (media / "stage.tar.gz").write_bytes(b"x" * 2048)
        (media / "stage.tar.gz.json").write_text(json.dumps({"from": "stage", "files": 41000, "bytes": 2 * 1048576,
                                                              "data_set": False, "paths": ["/img/p/", "/img/c/"]}))
        body = self.request("GET", "/testenv/project/alpha_shop")[2]
        self.assertIn("2.0 MB in 41000 files", body)
        self.assertIn("paths /img/p/ /img/c/", body)
        token, _ = self.new_token("viewer", [self.agents_group(testenv="view")])
        status, _, listed = self.api_call("/api/v1/media-sets?project=alpha_shop", token)
        self.assertEqual(status, 200, listed)
        self.assertEqual([(item["set"], item["kind"], item["from"], item["status"], item.get("data_set"))
                          for item in listed["media_sets"]], [("prod", "environment", "prod", "missing", None),
                                                              ("stage", "environment", "stage", "ready", False)])
        status, _, body = self.preview("testenv-media", project="alpha_shop", set="stage")
        self.assertEqual(status, 200, body)
        pending = re.search(r'name="pending" value="([^"]+)"', body)[1]
        self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending})
        self.assertIn("media-refresh project=alpha_shop set=stage started=- status=503", self.log.read_text(),
                      "setup without media-set-v2 cannot make an environment's set")

    def test_a_sessions_log_reads_through_the_api_and_its_page_with_manage_only(self):
        self.prepare_testenv()
        directory = self.tree.root / "test-sessions/alpha_shop"
        directory.mkdir(parents=True)
        (directory / "session.json").write_text(json.dumps({
            "id": "ts-0123456789ab", "project": "alpha_shop", "status": "failed", "db": "dataset:dev",
            "created_at": int(time.time()), "expires_at": int(time.time()) + 3600, "env_branch": "master",
            "env_commit": "0" * 40, "step": "test-prepare", "error": "make test-prepare failed (see the session log)"}))
        (directory / "log").write_text("$ make test-prepare set=dev\nSearch index: 42 products\n"
                                       "fetch https://u:pw@x.example/?token=abc\n"
                                       "after-load script config/after-load/test/20-sitemap.php failed (exit 3)\n")
        reader, _ = self.new_token("reader", [self.agents_group(testenv="view")])
        form = {"csrf": self.csrf(), "group": "", "title": "Runners", "level:testenv": "manage"}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        runner, _ = self.new_token("runner", ["runners"])
        self.assertEqual(self.api_call("/api/v1/test-sessions/ts-0123456789ab/log", reader)[0], 403, "the log needs manage")
        status, _, body = self.api_call("/api/v1/test-sessions/ts-0123456789ab/log?offset=0&limit=30", runner)
        self.assertEqual((status, body["log"], body["eof"]), (200, "$ make test-prepare set=dev\n", False))
        status, _, body = self.api_call(f"/api/v1/test-sessions/ts-0123456789ab/log?offset={body['next_offset']}", runner)
        self.assertIn("https://***@x.example/?token=***", body["log"])
        self.assertIn("20-sitemap.php failed (exit 3)", body["log"])
        self.assertTrue(body["eof"])
        self.assertEqual(self.api_call("/api/v1/test-sessions/ts-0123456789ab/log?limit=x", runner)[0], 400)
        self.assertEqual(self.api_call("/api/v1/test-sessions/ts-000000000000/log", runner)[0], 404)
        self.assertIn("/api/v1/test-sessions/{session}/log", self.api_call("/api/v1/openapi.json", reader)[2]["paths"])
        project = self.request("GET", "/testenv/project/alpha_shop")[2]
        self.assertIn('href="/testenv/sessions/ts-0123456789ab/log"', project)
        status, _, page = self.request("GET", "/testenv/sessions/ts-0123456789ab/log")
        self.assertEqual(status, 200, page)
        self.assertIn("20-sitemap.php failed (exit 3)", page)
        self.assertIn("https://***@x.example/", page)
        self.assertNotIn("u:pw", page)
        watcher, _ = self.user_with("watcher", testenv="view")
        self.assertNotIn("/testenv/sessions/ts-0123456789ab/log", self.request("GET", "/testenv/project/alpha_shop",
                                                                                login=watcher)[2])
        self.assertEqual(self.request("GET", "/testenv/sessions/ts-0123456789ab/log", login=watcher)[0], 403)

    def test_the_build_roots_origin_tip_is_shown_fetched_and_a_newer_one_said(self):
        self.prepare_testenv()
        build = self.tree.projects / "alpha_shop"
        tip = subprocess.run(["git", "-C", str(build), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        for path in ("/testenv/project/alpha_shop", "/project/alpha_shop"):
            with self.subTest(path=path):
                body = self.request("GET", path)[2]
                self.assertIn(f"origin/master <code>{tip[:12]}</code>", body)
                self.assertIn('value="testenv-fetch"', body)
        status, _, body = self.preview("testenv-fetch", project="alpha_shop", back="/project/alpha_shop")
        self.assertEqual(status, 200, body)
        pending = re.search(r'name="pending" value="([^"]+)"', body)[1]
        status, headers, body = self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending})
        self.assertEqual((status, headers.get("Location")), (303, "/project/alpha_shop"), body)
        self.assertTrue(self.sudo_calls("test-session fetch --project=alpha_shop"))
        self.assertIn(f"fetch project=alpha_shop commit={tip} status=200", self.log.read_text())
        self.assertNotIn("fetched never", self.request("GET", "/testenv/project/alpha_shop")[2], "FETCH_HEAD now says when")
        watcher, token = self.user_with("watcher", testenv="view")
        self.assertNotIn('value="testenv-fetch"', self.request("GET", "/testenv/project/alpha_shop", login=watcher)[2])
        self.assertEqual(self.request("POST", "/preview", {"csrf": token, "action": "testenv-fetch", "project": "alpha_shop"},
                                      login=watcher)[0], 403)
        directory = self.tree.root / "test-sessions/alpha_shop"
        directory.mkdir(parents=True)
        (directory / "session.json").write_text(json.dumps({
            "id": "ts-0123456789ab", "project": "alpha_shop", "status": "ready", "db": "dataset:dev", "created_at": 1700000000,
            "expires_at": 4102444800, "env_branch": "master", "env_commit": "0" * 40}))
        body = self.request("GET", "/testenv/project/alpha_shop")[2]
        self.assertIn(f"newer commit on origin/master: <code>{tip[:12]}</code>", body)

    def test_a_running_runs_progress_is_on_its_page_and_each_failure_leads_to_its_log(self):
        self.prepare_testenv()
        status, _, body = self.request("GET", "/testenv/runs/run-0123456789ab")
        directory = self.write_run("run-0123456789ab", status="running", summary=None)
        (directory / "log").write_text("$ make e2e-install\n")
        body = self.request("GET", "/testenv/runs/run-0123456789ab")[2]
        self.assertNotIn("<h2>Progress</h2>", body, "no reporter lines yet: the step only")
        hostile = "<img src=x onerror=alert(1)>"
        log = ("Running 3 tests using 2 workers\n  ✓  1 [chromium] › a.spec.ts:1:1 › home (2s)\n"
               f"  ✘  2 [chromium] › b.spec.ts:4:2 › {hostile} (3s)\n")
        (directory / "log").write_text("$ make e2e-install\n" + log)
        status, _, body = self.request("GET", "/testenv/runs/run-0123456789ab")
        self.assertEqual(status, 200, body)
        self.assertIn('<svg class="segbar" viewBox="0 0 1000 10" preserveAspectRatio="none" role="img" '
                      'aria-label="1 passed, 1 failed of 3"><rect class="seg-rest" x="0" y="0" width="1000" height="10"></rect>'
                      '<rect class="seg-pass" x="0.0" y="0" width="333.3" height="10"><title>1 passed</title></rect>'
                      '<rect class="seg-fail" x="333.3" y="0" width="333.3" height="10"><title>1 failed</title></rect></svg>', body,
                      "segments: passed green, failed red, the rest dark (SVG attributes, no inline style)")
        self.assertNotIn("style=", body)
        self.assertIn('<b>2 / 3</b> tests done <span class="chip ok">1 passed</span> <span class="chip bad">1 failed</span> '
                      '<span class="chip muted">0 skipped</span>', body)
        self.assertIn("<h3>Failed so far (1)</h3>", body)
        self.assertIn('<main data-refresh="5">', body, "the progress is inside what refreshes in place")
        self.assertNotIn("<img src=x", body)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", body)
        link = re.search(r'href="(/testenv/runs/run-0123456789ab/log\?at=(\d+))"', body)
        self.assertTrue(link, "each failure leads to its place in the log")
        self.assert_board_cells_labelled(body)
        status, _, window = self.request("GET", link[1])
        self.assertEqual(status, 200, window)
        self.assertRegex(window, r'<li class=hit>  ✘  2 \[chromium\] › b\.spec\.ts:4:2 › &lt;img')
        self.assertEqual(self.request("GET", "/testenv/runs/run-0123456789ab/log?at=x")[0], 400)
        watcher, _ = self.user_with("watcher", testenv="view")
        self.assertEqual(self.request("GET", link[1], login=watcher)[0], 403, "the log needs manage")
        self.assertNotIn("/log?at=", self.request("GET", "/testenv/runs/run-0123456789ab", login=watcher)[2])
        directory.joinpath("run.json").write_text(directory.joinpath("run.json").read_text().replace('"running"', '"failed"'))
        body = self.request("GET", "/testenv/runs/run-0123456789ab")[2]
        self.assertIn("<b>2 / 3</b> tests finished", body, "kept beside the report once it ended")
        self.assertIn('<td data-label="State">incomplete</td>', body, "no summary in the log: never running once ended")
        self.assertIn("<h3>Failed (1)</h3>", body, "a finished run: not \"so far\"")
        style = self.request("GET", "/ui.css", login=None)[2]
        for segment, chip in (("pass", "ok"), ("fail", "bad"), ("skip", "muted"), ("flaky", "warn")):
            with self.subTest(segment=segment):
                fill = re.search(rf"\.segbar \.seg-{segment}\{{fill:(var\(--[a-z-]+\))\}}", style)[1]
                colour = re.search(rf"\.chip\.{chip}\{{color:(var\(--[a-z-]+\))", style)[1]
                self.assertEqual(fill, colour, "a bar's segment and its label share their colour")
        self.assertNotIn("data-refresh", body)

    def test_a_runs_tests_artifacts_log_and_resources_read_through_the_api_and_the_page(self):
        self.prepare_testenv()
        tests = ([{"test_id": f"f.spec.ts › fail {number}", "title": f"<i>fail</i> {number}", "status": "failed",
                   "artifacts": [f"{number:03d}-trace.zip"]} for number in range(85)] +
                 [{"test_id": f"s.spec.ts › skip {number}", "title": f"skip {number}", "status": "skipped", "artifacts": []}
                  for number in range(600)])
        artifacts = [{"name": f"{number:03d}-trace.zip", "size": 3, "content_type": "application/zip",
                      "test_id": f"f.spec.ts › fail {number}"} for number in range(85)]
        directory = self.write_run("run-0123456789ab", tests=tests[:100], artifacts=artifacts[:10],
                                   tests_counts={"failed": 85, "timedOut": 0, "interrupted": 0, "flaky": 0, "skipped": 600},
                                   artifacts_total=85, resources={"samples": 12, "every_s": 10,
                                   "run": {"memory_mb": None, "peak_memory_mb": 1843.5, "cpu_percent": None, "peak_cpu_percent": 210.0},
                                   "session": {"alpha-x-test-php-fpm": {"memory_mb": None, "peak_memory_mb": 300.0,
                                                                        "cpu_percent": None, "peak_cpu_percent": 40.0}}})
        (directory / "tests.json").write_text(json.dumps(tests))
        (directory / "artifacts.json").write_text(json.dumps(artifacts))
        (directory / "log").write_text("start\nhttps://u:pw@x.example/?token=abc\nend\n")
        form = {"csrf": self.csrf(), "group": "", "title": "Readers", "level:testenv": "view"}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        reader, _ = self.new_token("reader", ["readers"])
        form = {"csrf": self.csrf(), "group": "", "title": "Runners", "level:testenv": "manage"}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        runner, _ = self.new_token("runner", ["runners"])
        status, _, body = self.api_call("/api/v1/runs/run-0123456789ab", reader)
        self.assertEqual((status, body["run"]["tests_total"], len(body["run"]["tests"])), (200, 85, 85), "every failure")
        status, _, body = self.api_call("/api/v1/runs/run-0123456789ab?status=skipped&offset=590&limit=50", reader)
        self.assertEqual((body["run"]["tests_total"], len(body["run"]["tests"])), (600, 10))
        status, _, body = self.api_call("/api/v1/runs/run-0123456789ab?artifacts_offset=80", reader)
        self.assertEqual((body["run"]["artifacts_total"], len(body["run"]["artifacts"])), (85, 5))
        status, _, body = self.api_call("/api/v1/runs/run-0123456789ab?status=passed", reader)
        self.assertEqual((status, body["run"]["tests_status"]), (200, ["passed"]), "the passed ones are data too")
        self.assertEqual(self.api_call("/api/v1/runs/run-0123456789ab?status=bogus", reader)[0], 400)
        self.assertEqual(self.api_call("/api/v1/runs/run-0123456789ab?wait=601", reader)[0], 400)
        moment = time.monotonic()
        status, _, body = self.api_call("/api/v1/runs/run-0123456789ab?wait=30", reader)
        self.assertEqual(status, 200)
        self.assertLess(time.monotonic() - moment, 10, "a final run answers a long poll at once")
        self.assertEqual(self.api_call("/api/v1/runs/run-0123456789ab/log", reader)[0], 403, "the log needs manage")
        status, _, body = self.api_call("/api/v1/runs/run-0123456789ab/log?offset=0&limit=8", runner)
        self.assertEqual((status, body["log"], body["next_offset"], body["eof"]), (200, "start\n", 6, False))
        status, _, body = self.api_call(f"/api/v1/runs/run-0123456789ab/log?offset={body['next_offset']}", runner)
        self.assertIn("https://***@x.example/?token=***", body["log"])
        self.assertTrue(body["eof"])
        self.assertEqual(self.api_call("/api/v1/runs/run-0123456789ab/log?offset=x", runner)[0], 400)
        spec = self.api_call("/api/v1/openapi.json", reader)[2]
        self.assertIn("/api/v1/runs/{run}/log", spec["paths"])
        self.assertIn("status", [item["name"] for item in spec["paths"]["/api/v1/runs/{run}"]["get"]["parameters"]])
        status, _, page = self.request("GET", "/testenv/runs/run-0123456789ab")
        self.assertIn("1–85 of 85", page)
        self.assertIn('href="?status=skipped">skipped 600</a>', page)
        self.assertNotIn("<i>fail</i>", page)
        self.assertIn("peak 1843.5 MB · 210 % CPU", page)
        self.assertIn("alpha-x-test-php-fpm", page)
        status, _, page = self.request("GET", "/testenv/runs/run-0123456789ab?status=skipped&offset=100")
        self.assertIn("101–200 of 600", page)
        self.assertIn('href="?status=skipped&offset=200">Next →</a>', html.unescape(page))
        self.assert_board_cells_labelled(page)

    def test_a_project_can_be_registered_without_deploy_targets_but_cannot_select_a_test_host(self):
        status, _, body = self.request("GET", "/projects/new")
        self.assertIn('name="tests_only"', body)
        self.assertNotIn('name="target_test"', body)
        repo = "git@bitbucket.org:example-team/gamma.git"
        for fields in ({"target_test": "local"}, {"target_test": "ssh://user@vm.example/srv/tests"},
                       {"target_all": "local", "tests_only": "yes"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.preview("add-project", env_repo=repo, **fields)[0], 400)
        status, _, body = self.preview("add-project", env_repo=repo, tests_only="yes")
        self.assertEqual(status, 200, body)
        self.assertIn(f"--tests-only {repo}", html.unescape(body))
        (self.tree.projects / "alpha_shop/target.test.env").write_text("DEPLOY_CONTEXT=setup-alpha_shop-test\n"
                                                                     "DEPLOY_SSH=user@vm.example\nDEPLOY_PATH=/srv/tests\n")
        status, _, body = self.request("GET", "/project/alpha_shop?fresh=1")
        self.assertIn('href="/testenv/project/alpha_shop"', body)
        for text in ("vm.example", "test target", "TEST_TARGET_DEFAULT", "target.test.env", "Deploy to test"):
            self.assertNotIn(text, body)
        for operation in ("set", "remove"):
            self.assertEqual(self.preview("project-target", project="alpha_shop", environment="test", operation=operation,
                                          target="local")[0], 400)
        self.assertEqual(self.sudo_calls("add-project"), [f"-n {self.library}/bin/add-project --check --access --tests-only {repo}"])

    def test_a_refreshing_page_keeps_the_readers_place_with_one_static_script(self):
        self.prepare_testenv()
        self.write_run("run-0123456789ab", status="running")
        status, headers, body = self.request("GET", "/testenv/runs/run-0123456789ab")
        self.assertEqual(status, 200, body)
        policy = headers["Content-Security-Policy"]
        for part in ("default-src 'none'", "script-src 'self'", "connect-src 'self'", "style-src 'self'"):
            self.assertIn(part, policy)
        self.assertNotIn("unsafe", policy)
        self.assertIn('<main data-refresh="5">', body)
        self.assertIn('<noscript><meta http-equiv="refresh" content="5"></noscript>', body, "the no-JS fallback")
        self.assertEqual(len(re.findall(r'http-equiv="refresh"', body)), 1, "no meta refresh outside <noscript>")
        self.assertIn('<script src="/ui.js" defer></script>', body)
        status, headers, script = self.request("GET", "/ui.js", login=None)
        self.assertEqual(status, 200, "served before the login, like /ui.css")
        self.assertEqual(headers["Content-Type"], "text/javascript; charset=utf-8")
        self.assertEqual((headers["Cache-Control"], headers["X-Content-Type-Options"]), ("no-store", "nosniff"))
        for needle in ("main[data-refresh]", "busy()", "document.activeElement", ".term", "response.redirected",
                       "response.ok", "removeAttribute('data-refresh')"):
            self.assertIn(needle, script)
        self.assertNotRegex(script, r"https?://", "nothing external")
        if shutil.which("node"):
            path = self.root / "ui.js"
            path.write_text(script)
            check = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, check.stderr)
        self.write_run("run-0123456789ac", status="passed")
        status, _, body = self.request("GET", "/testenv/runs/run-0123456789ac")
        self.assertNotIn("data-refresh", body, "an ended run is not refreshed: no endless loop")
        self.assertNotIn('http-equiv="refresh"', body)
        for path in ("/", "/projects", "/projects/new", "/testenv", "/testenv/project/alpha_shop", "/testenv/runs/run-0123456789ab",
                     "/testenv/settings", "/logs", "/actions", "/users", "/access", "/runners", "/files", "/update", "/account"):
            with self.subTest(path=path):
                status, _, body = self.request("GET", path)
                self.assertNotRegex(body, r"<script(?![^>]*\bsrc=\"/ui\.js\")", "no inline script")
                self.assertNotRegex(body, r"\son[a-z]+\s*=", "no inline event handler")
                self.assertEqual(body.count('<script src="/ui.js" defer></script>'), 1)
        self.assertNotRegex(self.request("GET", "/login", login=None)[2], r"<script(?![^>]*\bsrc=\"/ui\.js\")")

    def test_only_the_loopback_address_and_complete_settings_are_accepted(self):
        def run(*arguments, **settings):
            return subprocess.run([str(ROOT / "bin/web-ui"), *arguments], env=self.environment(**settings),
                                  capture_output=True, text=True, timeout=30)
        for settings, message in (({"UI_ADDRESS": "0.0.0.0"}, "UI_ADDRESS must be 127.0.0.1"),
                                  ({"UI_ADDRESS": "10.8.0.14"}, "UI_ADDRESS must be 127.0.0.1"),
                                  ({"UI_ADDRESS": "::1"}, "UI_ADDRESS must be 127.0.0.1"),
                                  ({"UI_PORT": "80"}, "UI_PORT"), ({"UI_PASSWORD_HASH": ""}, "UI_PASSWORD_HASH"),
                                  ({"UI_PASSWORD_HASH": PASSWORD}, "UI_PASSWORD_HASH"), ({"UI_USER": "a b"}, "UI_USER"),
                                  ({"BITBUCKET_API": "http://api.example/2.0"}, "BITBUCKET_API")):
            with self.subTest(settings=settings):
                result = run(**settings)
                self.assertEqual(result.returncode, 78, result.stderr)
                self.assertIn(message, result.stderr)
        check = run("--check", UI_PORT="9102")
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertIn("would listen on http://127.0.0.1:9102/ for admin "
                      "(Bitbucket tokens: BITBUCKET_ACCESS_TOKEN, BITBUCKET_ACCESS_TOKEN_ALPHA_SHOP)", check.stdout)
        self.assertNotIn(PROJECT_TOKEN, check.stdout + check.stderr)

    # --- Status ----------------------------------------------------------------------------------
    def test_the_pages_show_the_status_helpers_view_of_the_worker(self):
        status, _, body = self.request("GET", "/")
        self.assertEqual(status, 200, body)
        for text in ("v0.4.0", "failed (exit-code)", "Tue 2026-10-13 00:30:00 UTC", "Runners", "1 of 2 running", 'href="/runners"',
                     "beta_docker", "3 projects, 3 environments: 1 needs a look", 'href="/projects">All projects →'):
            self.assertIn(text, body)
        self.assertNotIn("alpha_shop", body.split("<h2>Projects</h2>")[1], "only the projects that need a look")
        self.assertNotIn("never-shown-password", body)
        self.assertIn(f"-n {self.library}/bin/server-status", self.sudo_calls())
        projects = self.request("GET", "/projects")[2]
        for text in ("alpha_shop", "git@bitbucket.org:example-team/alpha_shop.git", "v1.0.0", "this server",
                     "ssh deploy@shop.example", 'title="deploy@shop.example:/home/deploy/shop"'):
            self.assertIn(text, projects)
        self.assertNotIn("never-shown-password", projects)
        status, _, project = self.request("GET", "/project/alpha_shop")
        self.assertEqual(status, 200)
        for text in ("alpha-prod-php-fpm", "healthy", "alpha-prod-cron", "alpha-prod-secrets", "Deploy to prod", "Backup now",
                     "rollback", "3 kept", "2/3 running", "#41"):
            self.assertIn(text, project)
        self.assertIn("https://github.com/BigSant/beta_docker/actions", self.request("GET", "/project/beta_docker")[2])
        self.assertEqual(self.request("GET", "/project/missing")[0], 404)
        self.assertEqual(self.request("GET", "/project/..%2Fetc")[0], 404)
        logs = self.request("GET", "/logs")[2]
        self.assertIn("journal of setup-server-runner.service", logs)
        self.assertIn(f"-n {self.library}/bin/server-status --logs 50", self.sudo_calls())

    # --- Actions ---------------------------------------------------------------------------------
    def test_an_action_runs_its_check_first_and_then_exactly_that_command(self):
        command = f"-n {self.library}/bin/add-project"
        status, _, body = self.preview("add-project", env_repo="git@bitbucket.org:example-team/beta_docker.git",
                                       code_repo="git@bitbucket.org:example-team/beta.git", target_all="local",
                                       target_prod="ssh://deploy@shop.example/home/deploy/shop")
        self.assertEqual(status, 200, body)
        arguments = ("--access --target local --target prod=ssh://deploy@shop.example/home/deploy/shop "
                     "git@bitbucket.org:example-team/beta_docker.git git@bitbucket.org:example-team/beta.git")
        self.assertEqual(self.sudo_calls("add-project"), [f"{command} --check {arguments}"])
        self.assertIn(">Run</button>", body)
        status, page = self.confirm(body)
        self.assertEqual(status, 200, page)
        self.assertIn("finished, code 0", page)
        self.assertIn(f"stub ran: {self.library}/bin/add-project {arguments}", page)
        self.assertEqual(self.sudo_calls("add-project"), [f"{command} --check {arguments}", f"{command} {arguments}"])
        log = self.log.read_text()
        self.assertRegex(log, rf"user=admin client=127\.0\.0\.1 check add-project: sudo {re.escape(command)} --check .* -> exit 0\n")
        self.assertRegex(log, rf"user=admin client=127\.0\.0\.1 run job=\S+ add-project: sudo {re.escape(command)} --access --target")
        self.assertRegex(log, r"finished job=\S+ add-project -> exit 0\n")
        # The preview is used once.
        pending = re.search(r'name="pending" value="([^"]+)"', body)[1]
        self.assertEqual(self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending})[0], 400)
        self.assertEqual(len(self.sudo_calls("add-project")), 2)

    def test_setup_updates_to_a_release_tag_without_a_password(self):
        command = f"-n {self.library}/bin/update-setup"
        status, _, body = self.preview("update-setup", setup_tag="v2.7.0")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("update-setup"), [f"{command} --check v2.7.0"])
        newest = self.preview("update-setup", setup_tag="")
        self.assertEqual(newest[0], 200, newest[2])
        self.assertEqual(self.sudo_calls("update-setup")[-1], f"{command} --check", "empty: the newest release")
        for tag in ("master", "v2.7", "v2.7.0; rm -rf /"):
            with self.subTest(tag=tag):
                self.assertEqual(self.preview("update-setup", setup_tag=tag)[0], 400)
        # Going back is refused by bin/update-setup's own check: no Run; the box is the explicit confirmation.
        (self.stubs / "exit").write_text("65\n")
        (self.stubs / "message").write_text("Refused: setup to v2.6.0 is a downgrade (above); --allow-downgrade does it anyway\n")
        status, _, body = self.preview("update-setup", setup_tag="v2.6.0")
        self.assertIn("is a downgrade", body)
        self.assertNotIn('name="pending"', body, "a refused check has no Run")
        (self.stubs / "exit").unlink()
        (self.stubs / "message").unlink()
        status, _, body = self.preview("update-setup", setup_tag="v2.6.0", allow_downgrade="yes")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("update-setup")[-1], f"{command} --check --allow-downgrade v2.6.0")
        self.assertIn('class="tape"', body, "said above Run")
        self.assertIn('name="pending"', body)
        page = self.request("GET", "/update")[2]
        self.assertIn('name="allow_downgrade"', page)

    def test_an_agent_moves_setup_to_a_release_through_the_api_with_update_manage(self):
        command = f"-n {self.library}/bin/update-setup"
        reader, _ = self.new_token("reader", [self.agents_group(testenv="manage", update="view")])
        index = self.api_call("/api/v1/", reader)[2]
        entry = next(item for item in index["endpoints"] if item["path"] == "/api/v1/setup/update" and item["method"] == "POST")
        self.assertEqual((entry["needs"], entry["allowed"]), ("update: manage", False))
        status, _, answer = self.json_call("POST", "/api/v1/setup/update", reader, {"tag": "v10.4.0"})
        self.assertEqual((status, answer["error"][:28]), (403, 'the section "Update" needs t'), answer)
        form = {"csrf": self.csrf(), "group": "", "title": "Updaters", "level:update": "manage"}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        updater, _ = self.new_token("updater", ["updaters"])
        for tag in ("master", "v10.4", 7):
            with self.subTest(tag=tag):
                self.assertEqual(self.json_call("POST", "/api/v1/setup/update", updater, {"tag": tag})[0], 400)
        for body in ({"tag": "v10.4.0", "allow_downgrade": "yes"}, {"tag": "v10.4.0", "force": "yes"}):
            with self.subTest(body=body):
                self.assertEqual(self.json_call("POST", "/api/v1/setup/update", updater, body)[0], 400)
        status, _, answer = self.json_call("POST", "/api/v1/setup/update", updater, {"tag": "v10.3.0", "allow_downgrade": True,
                                                                                    "force": True, "check": True})
        self.assertEqual(status, 200, answer)
        self.assertIn(f"{command} --check --allow-downgrade --force v10.3.0", self.sudo_calls("update-setup"))
        status, _, answer = self.json_call("POST", "/api/v1/setup/update", updater, {"ref": "origin/master", "allow_downgrade": True,
                                                                                    "force": True, "check": True})
        self.assertEqual(status, 200, answer)
        self.assertTrue(any("--check --allow-downgrade --force --setup-ref origin/master" in call
                            for call in self.sudo_calls("bin/update")))
        (self.stubs / "sleep").write_text("2\n")
        status, _, answer = self.json_call("POST", "/api/v1/setup/update", updater, {"tag": "v10.4.0"})
        self.assertEqual(status, 202, answer)
        job = answer["job"]["id"]
        status, _, busy = self.json_call("POST", "/api/v1/setup/update", updater, {})
        self.assertEqual((status, busy["reason"], busy["job"]), (409, "job_running", job), "one action at a time")
        for _ in range(100):
            shown = self.api_call(f"/api/v1/setup/update/{job}", updater)[2]
            if not shown["job"]["running"]:
                break
            time.sleep(0.1)
        self.assertEqual((shown["job"]["running"], shown["job"]["exit"]), (False, 0), shown)
        self.assertIn(f"{command} v10.4.0", self.sudo_calls("update-setup"), "bin/update-setup <tag>, as the Update page runs it")
        self.assertEqual(self.api_call("/api/v1/setup/update/20260101T000000Z-abcdef", updater)[0], 404)
        log = self.log.read_text()
        self.assertIn("setup POST /setup/update tag=v10.4.0 (asked)", log)
        self.assertRegex(log, rf"setup setup-update tag=v10.4.0 job={job} status=202")

    def admin_token(self, name, **levels):
        """A token of a group of its own with these section levels."""
        form = {"csrf": self.csrf(), "group": "", "title": name.title(), **{f"level:{key}": level for key, level in levels.items()}}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        return self.new_token(name, [name])[0]

    def wait_job(self, path, token):
        for _ in range(200):
            status, headers, shown = self.api_call(path, token)
            self.assertEqual(status, 200, shown)
            if not shown["job"]["running"]:
                return shown
            self.assertEqual(headers.get("Retry-After"), str(shown["job"]["retry_after"]))
            time.sleep(0.05)
        self.fail(f"{path} did not finish")

    def test_an_agent_moves_setup_off_a_tag_and_updates_server_ops_through_the_api(self):
        update = "-n -H -u admin /home/admin/setup-server/bin/update"
        viewer = self.admin_token("watchers", update="view")
        updater = self.admin_token("updaters", update="manage")
        index = self.api_call("/api/v1", viewer)[2]
        for method, path in (("POST", "/api/v1/server/update"), ("GET", "/api/v1/server/update/{job}"),
                             ("POST", "/api/v1/setup/update")):
            entry = next(item for item in index["endpoints"] if item["path"] == path and item["method"] == method)
            self.assertEqual((entry["needs"], entry["allowed"]), ("update: manage", False) if method == "POST" else
                             ("update: view", True))
        openapi = self.api_call("/api/v1/openapi.json", viewer)[2]
        self.assertIn("ref", openapi["paths"]["/api/v1/setup/update"]["post"]["requestBody"]["content"]["application/json"]
                      ["schema"]["properties"])
        self.assertIn("get", openapi["paths"]["/api/v1/server/update/{job}"])
        self.assertEqual(self.json_call("POST", "/api/v1/server/update", viewer, {})[0], 403)
        for body in ({"tag": "v10.4.0", "ref": "origin/master"}, {"ref": "a;b"}, {"ref": ""}, {"ref": 7},
                     {"ref": "origin/master", "check": "yes"}):
            with self.subTest(body=body):
                self.assertEqual(self.json_call("POST", "/api/v1/setup/update", updater, body)[0], 400)
        self.assertEqual(self.json_call("POST", "/api/v1/server/update", updater, {"ref": "--help"})[0], 400)
        self.assertEqual(self.sudo_calls("bin/update"), [], "nothing runs for a refused request")
        # setup off a tag: bin/update --setup-ref, its --check first (as the Update page previews it).
        status, _, checked = self.json_call("POST", "/api/v1/setup/update", updater, {"ref": "origin/master", "check": True})
        self.assertEqual((status, checked["changed"], checked["check"]["exit"]), (200, False, 0), checked)
        self.assertEqual(self.sudo_calls("bin/update"), [f"{update} --check --setup-ref origin/master"])
        status, _, answer = self.json_call("POST", "/api/v1/setup/update", updater, {"ref": "0123abc"})
        self.assertEqual(status, 202, answer)
        shown = self.wait_job(answer["job"]["poll"], updater)
        self.assertEqual((shown["job"]["action"], shown["job"]["exit"]), ("update", 0), shown)
        self.assertIn(f"stub ran: /home/admin/setup-server/bin/update --setup-ref 0123abc", shown["job"]["output"])
        self.assertEqual(self.sudo_calls("bin/update")[-2:], [f"{update} --check --setup-ref 0123abc", f"{update} --setup-ref 0123abc"])
        # Server OPS itself: origin/master by default; it says when to ask again, and the job outlives the UI.
        (self.stubs / "sleep").write_text("1\n")
        status, headers, answer = self.json_call("POST", "/api/v1/server/update", updater, {})
        self.assertEqual(status, 202, answer)
        job = answer["job"]["id"]
        self.assertEqual((headers.get("Retry-After"), answer["job"]["retry_after"], answer["job"]["poll"]),
                         ("15", 15, f"/api/v1/server/update/{job}"))
        self.assertIn("restarts this UI", answer["note"])
        busy = self.json_call("POST", "/api/v1/setup/update", updater, {"ref": "origin/master"})
        self.assertEqual((busy[0], busy[2]["reason"], busy[2]["job"]), (409, "job_running", job), "one action at a time")
        self.port = self.start()  # another copy of the UI (as after bin/update's restart) reads the same job
        shown = self.wait_job(f"/api/v1/server/update/{job}", updater)
        self.assertEqual(shown["job"]["exit"], 0, shown)
        self.assertIn("server_ops", shown)
        self.assertIn(f"{update} --server-ref origin/master", self.sudo_calls("bin/update"))
        self.assertEqual(self.api_call(f"/api/v1/setup/update/{job}", updater)[0], 200, "setup's own route reads bin/update too")
        self.assertEqual(self.api_call("/api/v1/server/update/20260101T000000Z-abcdef", updater)[0], 404)
        (self.stubs / "sleep").unlink()
        # A refused check: its words, nothing run.
        (self.stubs / "exit").write_text("1\n")
        (self.stubs / "message").write_text("The setup checkout has local changes: nothing was changed\n")
        runs = len(self.sudo_calls("bin/update"))
        status, _, refused = self.json_call("POST", "/api/v1/server/update", updater, {"ref": "v0.5.0"})
        self.assertEqual((status, refused["reason"]), (409, "refused"), refused)
        self.assertIn("The setup checkout has local changes", refused["error"])
        self.assertEqual(len(self.sudo_calls("bin/update")), runs + 1, "only the check ran")
        log = self.log.read_text()
        self.assertIn("server POST /server/update (asked)", log)
        self.assertIn("setup POST /setup/update ref=0123abc (asked)", log)
        self.assertRegex(log, rf"check update: sudo {re.escape(update)} --check --server-ref origin/master -> exit 0\n")
        self.assertRegex(log, rf"server server-update ref=origin/master job={job} status=202\n")
        self.assertRegex(log, r"server server-update ref=v0.5.0 status=409\n")

    def test_the_targets_api_only_lists_deployment_targets(self):
        viewer = self.admin_token("readers", projects="view")
        manager = self.admin_token("managers", projects="manage")
        (self.tree.projects / "alpha_shop/target.test.env").write_text(
            "DEPLOY_CONTEXT=setup-alpha_shop-test\nDEPLOY_SSH=user@vm.example\nDEPLOY_PATH=/srv/tests\n")
        status, _, shown = self.api_call("/api/v1/projects/alpha_shop/targets?fresh=1", viewer)
        self.assertEqual(status, 200, shown)
        self.assertNotIn("test", shown)
        self.assertEqual(shown["branch"], "main")
        self.assertEqual(shown["targets"], [{"environment": "all", "file": "target.env", "mode": "docker", "remote": False,
                                             "ssh": None, "path": f"{self.tree.projects}/alpha_shop", "docker_context": "default"}])
        self.assertEqual(self.api_call("/api/v1/projects/nosuch/targets", viewer)[0], 404)
        target = {"environment": "test", "target": "ssh://user@vm.example/srv/tests"}
        status, _, refused = self.json_call("POST", "/api/v1/projects/alpha_shop/targets", manager, target)
        self.assertEqual(status, 400, "test hosts are Test settings', not a project's target")
        self.assertIn("Environment", refused["error"])
        self.assertEqual(self.sudo_calls("add-project"), [])
        preview = self.preview("project-target", project="alpha_shop", environment="stage", target="local")[2]
        status, page = self.confirm(preview)
        self.assertIn("finished, code 0", page)
        job = re.search(r"run job=(\S+) project-target:", self.log.read_text())[1]
        answer = self.api_call(f"/api/v1/projects/alpha_shop/targets/{job}", viewer)[2]
        self.assertEqual(answer["job"]["exit"], 0)
        self.assertNotIn("test", answer)
        self.assertEqual(self.api_call(f"/api/v1/projects/beta_docker/targets/{job}", viewer)[0], 404, "another project's job")
        self.assertEqual(self.api_call(f"/api/v1/projects/alpha_shop/branch/{job}", viewer)[0], 404, "not a branch change")

    def test_an_agent_moves_a_projects_deploy_branch_through_the_api(self):
        add = f"-n {self.library}/bin/add-project"
        manager = self.admin_token("managers", projects="manage")
        for branch in ("origin/master", "a..b", "", 7):
            with self.subTest(branch=branch):
                self.assertEqual(self.json_call("POST", "/api/v1/projects/alpha_shop/branch", manager, {"branch": branch})[0], 400)
        self.assertEqual(self.api_call("/api/v1/projects/alpha_shop/branch", manager)[0], 405, "POST only")
        status, _, checked = self.json_call("POST", "/api/v1/projects/alpha_shop/branch", manager, {"branch": "master", "check": True})
        self.assertEqual((status, checked["changed"]), (200, False), checked)
        self.assertIn("instead of main", checked["danger"])
        self.assertEqual(self.sudo_calls("add-project"), [f"{add} --check --deploy-branch master --name alpha_shop"])
        (self.stubs / "exit").write_text("75\n")
        (self.stubs / "message").write_text("A deploy of alpha_shop is running (its deploy.lock is held): try again\n")
        status, headers, busy = self.json_call("POST", "/api/v1/projects/alpha_shop/branch", manager, {"branch": "master"})
        self.assertEqual((status, busy["reason"], busy["capacity"], headers.get("Retry-After")), (409, "deploy_locked", True, "60"))
        self.assertIn("A deploy of alpha_shop is running", busy["error"])
        (self.stubs / "exit").write_text("65\n")
        (self.stubs / "message").write_text("origin of alpha_shop has no branch nosuch (its branches: main master)\n")
        status, _, refused = self.json_call("POST", "/api/v1/projects/alpha_shop/branch", manager, {"branch": "nosuch"})
        self.assertEqual(status, 400, refused)
        self.assertIn("has no branch nosuch", refused["error"])
        self.assertEqual(len(self.sudo_calls("add-project")), 3, "only checks ran")
        (self.stubs / "exit").unlink()
        (self.stubs / "message").unlink()
        status, _, answer = self.json_call("POST", "/api/v1/projects/alpha_shop/branch", manager, {"branch": "master"})
        self.assertEqual((status, answer["job"]["exit"], answer["project"]), (200, 0, "alpha_shop"), answer)
        self.assertIn("branch", answer)
        self.assertEqual(self.sudo_calls("add-project")[-1], f"{add} --deploy-branch master --name alpha_shop")
        shown = self.api_call(f"/api/v1/projects/alpha_shop/branch/{answer['job']['id']}", manager)[2]
        self.assertEqual((shown["job"]["action"], shown["job"]["exit"]), ("project-branch", 0))
        self.assertRegex(self.log.read_text(), rf"project project-branch project=alpha_shop branch=master "
                                               rf"job={answer['job']['id']} status=200\n")

    def test_an_agent_registers_a_project_and_sets_its_targets_through_the_api(self):
        add = f"-n {self.library}/bin/add-project"
        viewer = self.admin_token("readers", projects="view")
        manager = self.admin_token("managers", projects="manage")
        (self.tree.projects / "alpha_shop/target.stage.env").write_text("DEPLOY_CONTEXT=default\n")
        # The key Bitbucket and the targets let in first: only its public line.
        self.assertEqual(self.api_call("/api/v1/server/ssh-key?fresh=1", viewer)[0], 503, "no key yet")
        public = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKey setup@worker1"
        (self.tree.root / ".ssh").mkdir()
        (self.tree.root / ".ssh/id_ed25519.pub").write_text(public + "\n")
        status, _, key = self.api_call("/api/v1/server/ssh-key?fresh=1", viewer)
        digest = base64.b64encode(hashlib.sha256(base64.b64decode(public.split()[1])).digest()).decode().rstrip("=")
        self.assertEqual((status, key), (200, {"public_key": public, "fingerprint": f"SHA256:{digest}"}))
        # A project: the Add a project form's rules, then bin/add-project's --check, then its job.
        url = "git@bitbucket.org:example-team/gamma-docker.git"
        for wrong in ({}, {"env_repo": "--help"}, {"env_repo": url, "tests_only": "yes"}, {"env_repo": url, "nosuch": 1},
                      {"env_repo": url, "tests_only": True, "targets": {"prod": "local"}},
                      {"env_repo": url, "targets": {"test": "local"}}, {"env_repo": url, "targets": {"prod": "x\nstage=local"}},
                      {"env_repo": url, "monorepo": True, "code_repo": url}, {"env_repo": url, "name": "Gamma.shop"}):
            with self.subTest(body=wrong):
                self.assertEqual(self.json_call("POST", "/api/v1/projects", manager, wrong)[0], 400)
        self.assertEqual(self.json_call("POST", "/api/v1/projects", viewer, {"env_repo": url})[0], 403)
        self.assertEqual(self.sudo_calls("add-project"), [], "nothing runs for a refused request")
        body = {"env_repo": url, "name": "gamma", "targets": {"all": "local", "stage": "ssh://deploy@stage.example/srv/gamma"}}
        arguments = f"--access --target local --target stage=ssh://deploy@stage.example/srv/gamma gamma {url}"
        status, _, checked = self.json_call("POST", "/api/v1/projects", manager, {**body, "check": True})
        self.assertEqual((status, checked["changed"]), (200, False), checked)
        self.assertEqual(self.sudo_calls("add-project"), [f"{add} --check {arguments}"])
        (self.stubs / "exit").write_text("1\n")
        (self.stubs / "message").write_text("==> Needs attention: the deploy key cannot read github.com/example/gamma yet\n")
        status, _, refused = self.json_call("POST", "/api/v1/projects", manager, body)
        self.assertEqual((status, refused["reason"]), (409, "refused"), refused)
        self.assertIn("Needs attention", refused["error"])
        (self.stubs / "exit").unlink()
        (self.stubs / "message").unlink()
        status, _, answer = self.json_call("POST", "/api/v1/projects", manager, body)
        self.assertEqual((status, answer["job"]["exit"]), (200, 0), answer)
        job = answer["job"]["id"]
        self.assertEqual(answer["job"]["poll"], f"/api/v1/jobs/{job}")
        self.assertEqual(self.sudo_calls("add-project")[-1], f"{add} {arguments}")
        # Any job under one route, for whoever may see its action's page.
        shown = self.api_call(f"/api/v1/jobs/{job}", viewer)[2]
        self.assertEqual((shown["job"]["action"], shown["job"]["exit"], shown["project"]), ("add-project", 0, "gamma"))
        self.assertEqual(self.api_call("/api/v1/jobs/20260101T000000Z-abcdef", viewer)[0], 404)
        self.assertEqual(self.api_call(f"/api/v1/jobs/{job}", self.admin_token("outsiders", overview="view"))[0], 403)
        # A deploy target of one environment: set, then removed.
        for wrong in ({"environment": "stage"}, {"environment": "stage", "target": "local", "mode": "files"},
                      {"environment": "stage", "target": 7}):
            with self.subTest(body=wrong):
                self.assertEqual(self.json_call("POST", "/api/v1/projects/alpha_shop/targets", manager, wrong)[0], 400)
        target = {"environment": "stage", "target": "ssh://deploy@stage.example/srv/alpha"}
        self.assertEqual(self.json_call("POST", "/api/v1/projects/nosuch/targets", manager, target)[0], 404)
        status, _, answer = self.json_call("POST", "/api/v1/projects/alpha_shop/targets", manager, target)
        self.assertEqual((status, answer["job"]["exit"], answer["project"]), (200, 0, "alpha_shop"), answer)
        self.assertIn("targets", answer)
        self.assertEqual(answer["job"]["poll"], f"/api/v1/projects/alpha_shop/targets/{answer['job']['id']}")
        self.assertEqual(self.sudo_calls("add-project")[-1],
                         f"{add} --target stage=ssh://deploy@stage.example/srv/alpha alpha_shop "
                         "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(self.json_call("DELETE", "/api/v1/projects/alpha_shop/targets/prod", manager, {})[0], 400,
                         "prod has no target of its own")
        status, _, checked = self.json_call("DELETE", "/api/v1/projects/alpha_shop/targets/stage", manager, {"check": True})
        self.assertEqual((status, checked["changed"]), (200, False), checked)
        status, _, answer = self.json_call("DELETE", "/api/v1/projects/alpha_shop/targets/stage", manager, {})
        self.assertEqual((status, answer["job"]["exit"]), (200, 0), answer)
        self.assertEqual(self.sudo_calls("add-project")[-2:], [f"{add} --check --remove-target stage --name alpha_shop",
                                                               f"{add} --remove-target stage --name alpha_shop"])
        # A project token changes its own projects only, and names the one it registers.
        group = self.agents_group(projects="manage")
        page = self.request("POST", "/tokens/save", {"csrf": self.csrf(), "new": "1", "name": "alpha-agent",
                                                     f"group:{group}": "1", "projects": "alpha_shop"})[2]
        scoped = re.search(r"ops_[A-Za-z0-9_-]{43}", page)[0]
        for path, given in (("/api/v1/projects", {"env_repo": url}), ("/api/v1/projects", body),
                            ("/api/v1/projects/beta_docker/targets", target)):
            with self.subTest(path=path, body=given):
                status, _, refused = self.json_call("POST", path, scoped, given)
                self.assertEqual((status, refused.get("reason")), (403, "project_scope"), refused)
        self.assertEqual(self.api_call(f"/api/v1/jobs/{job}", scoped)[0], 403, "another project's job")
        self.assertEqual(self.api_call(f"/api/v1/jobs/{answer['job']['id']}", scoped)[0], 200, "its own project's job")
        log = self.log.read_text()
        self.assertIn(f"project POST /projects name=gamma env_repo={url} (asked)", log)
        self.assertRegex(log, rf"project add-project project=gamma job={job} status=200\n")
        self.assertRegex(log, r"project project-target project=alpha_shop environment=stage remove job=\S+ status=200\n")

    def test_an_agent_uploads_a_dump_for_test_sessions_through_the_api(self):
        backup_import = f"-n {self.library}/bin/backup-import"
        manager = self.admin_token("managers", projects="manage")
        path = "/api/v1/projects/alpha_shop/backups/import"
        dump = gzip.compress(b"-- MySQL dump 10.13\nCREATE TABLE `ps_shop` (`id` int);\n")
        for query, raw, code in (("", dump, 400), ("?environment=test", dump, 400), ("?environment=stage&time=today", dump, 400),
                                 ("?environment=stage", b"CREATE TABLE x (a int);", 415), ("?environment=stage", b"", 400)):
            with self.subTest(query=query, code=code):
                self.assertEqual(self.json_call("POST", path + query, manager, None, raw=raw)[0], code)
        self.assertEqual(self.json_call("POST", path + "?environment=stage", manager, None, raw=dump, length=21 * 2 ** 30)[0],
                         413, "refused before the body is read")
        self.assertEqual(self.json_call("POST", "/api/v1/projects/nosuch/backups/import?environment=stage", manager, None,
                                        raw=dump)[0], 404)
        self.assertEqual(self.sudo_calls("backup-import"), [], "nothing runs for a refused upload")
        status, _, checked = self.json_call("POST", path + "?environment=stage&check=1", manager, None, raw=dump)
        self.assertEqual((status, checked["changed"]), (200, False), checked)
        uploaded = self.sudo_calls("backup-import")[-1].rsplit(" ", 1)[1]
        self.assertTrue(uploaded.startswith(f"{self.state}/uploads/import-"), uploaded)
        self.assertEqual(self.sudo_calls("backup-import"), [f"{backup_import} --check --project alpha_shop --env stage {uploaded}"])
        self.assertFalse(Path(uploaded).exists(), "a check keeps nothing")
        status, _, answer = self.json_call("POST", path + "?environment=stage&time=20261220T030000", manager, None, raw=dump)
        self.assertEqual((status, answer["job"]["exit"], answer["backup"]),
                         (200, 0, {"environment": "stage", "size_bytes": len(dump)}), answer)
        self.assertEqual(answer["job"]["poll"], f"/api/v1/jobs/{answer['job']['id']}")
        uploaded = self.sudo_calls("backup-import")[-1].rsplit(" ", 1)[1]
        self.assertEqual(self.sudo_calls("backup-import")[-2:],
                         [f"{backup_import} --check --project alpha_shop --env stage --time 20261220T030000 {uploaded}",
                          f"{backup_import} --project alpha_shop --env stage --time 20261220T030000 {uploaded}"])
        self.assertFalse(Path(uploaded).exists(), "the job removes the upload once it ends")
        group = self.agents_group(projects="manage")
        page = self.request("POST", "/tokens/save", {"csrf": self.csrf(), "new": "1", "name": "beta-agent",
                                                     f"group:{group}": "1", "projects": "beta_docker"})[2]
        status, _, refused = self.json_call("POST", path + "?environment=stage", re.search(r"ops_[A-Za-z0-9_-]{43}", page)[0],
                                            None, raw=dump)
        self.assertEqual((status, refused.get("reason")), (403, "project_scope"))
        log = self.log.read_text()
        self.assertIn(f"project POST /projects/{{project}}/backups/import project=alpha_shop environment=stage "
                      f"time=20261220T030000 size_bytes={len(dump)} (asked)", log)
        self.assertRegex(log, r"project backup-import project=alpha_shop environment=stage job=\S+ status=200\n")

    def test_an_agent_manages_backup_policy_runners_and_removal_through_the_api(self):
        library = f"-n {self.library}/bin"
        manager = self.admin_token("managers", projects="manage", runners="manage")
        # Backup policy: all three series, as the project page's form.
        policy = {"environment": "prod", "db-short": "daily", "db-full": "weekly", "files": "off"}
        for wrong in ({**policy, "db-full": "hourly"}, {"environment": "prod"}, {**policy, "nosuch": "x"}):
            with self.subTest(body=wrong):
                self.assertEqual(self.json_call("POST", "/api/v1/projects/alpha_shop/backup-policy", manager, wrong)[0], 400)
        status, _, answer = self.json_call("POST", "/api/v1/projects/alpha_shop/backup-policy", manager, policy)
        self.assertEqual((status, answer["job"]["exit"]), (200, 0), answer)
        self.assertEqual(self.sudo_calls("backup-projects")[-2:], [
            f"{library}/backup-projects --set alpha_shop prod db-short=daily db-full=weekly files=off --check",
            f"{library}/backup-projects --set alpha_shop prod db-short=daily db-full=weekly files=off"])
        # Runners: listed without secrets; the dialog goes on stdin only.
        status, _, runners = self.api_call("/api/v1/runners", manager)
        self.assertEqual(status, 200, runners)
        self.assertEqual([runner["scope"] for runner in runners["github"]], ["bigsant"])
        dialog = DIALOG
        status, _, answer = self.json_call("POST", "/api/v1/runners", manager, {"dialog": dialog, "name": "second"})
        self.assertIn(status, (200, 202), answer)
        self.wait_job(answer["job"]["poll"], manager)
        self.assertEqual(self.sudo_calls("install-runner")[-1], f"{library}/install-runner --provider bitbucket --name second")
        self.assertNotIn(SECRET, self.everything_written(), "the dialog is never written")
        self.assertNotIn(SECRET, json.dumps(answer))
        status, _, answer = self.json_call("DELETE", "/api/v1/runners/bigsant", manager, {"check": True})
        self.assertEqual((status, answer["changed"]), (200, False), answer)
        self.assertEqual(self.sudo_calls("install-runner")[-1],
                         f"{library}/install-runner --check --provider github --remove --scope bigsant")
        # A project: removed only when the request names it.
        for wrong in ({}, {"confirm": "beta_docker"}):
            with self.subTest(body=wrong):
                self.assertEqual(self.json_call("DELETE", "/api/v1/projects/alpha_shop", manager, wrong)[0], 400)
        self.assertEqual(self.sudo_calls("remove-project"), [], "nothing runs without the name")
        status, _, answer = self.json_call("DELETE", "/api/v1/projects/alpha_shop", manager,
                                           {"confirm": "alpha_shop", "with_backups": True})
        self.assertEqual((status, answer["job"]["exit"]), (200, 0), answer)
        self.assertEqual(self.sudo_calls("remove-project")[-2:], [f"{library}/remove-project --check --with-backups alpha_shop",
                                                                  f"{library}/remove-project --with-backups alpha_shop"])
        self.assertEqual(self.api_call("/api/v1/projects/alpha_shop", manager)[0], 200,
                         "GET /projects/NAME stays the read (the stub removed nothing)")
        # Host-wide actions are not a project token's; the test hosts are an administrator's.
        group = self.agents_group(projects="manage", runners="manage", testenv="manage")
        page = self.request("POST", "/tokens/save", {"csrf": self.csrf(), "new": "1", "name": "alpha-agent",
                                                     f"group:{group}": "1", "projects": "alpha_shop"})[2]
        scoped = re.search(r"ops_[A-Za-z0-9_-]{43}", page)[0]
        status, _, refused = self.json_call("POST", "/api/v1/runners", scoped, {"dialog": dialog})
        self.assertEqual((status, refused.get("reason")), (403, "project_scope"))
        self.assertEqual(self.api_call("/api/v1/test-hosts/check", scoped)[0], 403)
        self.assertEqual(self.api_call("/api/v1/test-hosts/check", manager)[0], 403, "testenv: manage is not enough")
        log = self.log.read_text()
        self.assertIn("project DELETE /projects/{project} project=alpha_shop (asked)", log)
        self.assertRegex(log, r"runners install-runner provider=bitbucket name=second job=\S+ status=20[02]\n")

    def test_an_agent_sets_bitbucket_variables_and_starts_a_pipeline_through_the_api(self):
        viewer = self.admin_token("readers", projects="view")
        manager = self.admin_token("managers", projects="manage")
        # Variable names only, never a value; the deployment environment is setup's Staging for stage.
        status, _, listed = self.api_call("/api/v1/projects/alpha_shop/variables?environment=stage", viewer)
        self.assertEqual((status, listed["variables"]), (200, [{"key": "DATABASE_PASSWORD", "secured": True},
                                                                {"key": "DOMAIN", "secured": False}]), listed)
        self.assertNotIn("stage.example", json.dumps(listed))
        self.assertIn("/deployments_config/environments/%7Benv-stage%7D/variables", self.api.requests[-1][1])
        self.assertEqual(self.api_call("/api/v1/projects/alpha_shop/variables?environment=test", viewer)[0], 400)
        secret = "new-db-password-value-123"
        body = {"environment": "stage", "variables": {"DATABASE_PASSWORD": {"value": secret},
                                                      "PHP_MEMORY": {"value": "512M", "secured": False}}}
        for wrong in ({"environment": "stage"}, {"variables": {"BAD-NAME": {"value": "x"}}},
                      {"variables": {"X": {"value": 7}}}, {"variables": {"X": {"value": "x", "extra": 1}}}):
            with self.subTest(body=wrong):
                self.assertEqual(self.json_call("POST", "/api/v1/projects/alpha_shop/variables", manager, wrong)[0], 400)
        self.assertEqual(self.json_call("POST", "/api/v1/projects/alpha_shop/variables", viewer, body)[0], 403)
        sent = len(self.api.requests)
        status, _, checked = self.json_call("POST", "/api/v1/projects/alpha_shop/variables", manager, {**body, "check": True})
        self.assertEqual((status, checked["check"]), (200, {"create": ["PHP_MEMORY"], "update": ["DATABASE_PASSWORD"]}))
        self.assertFalse([r for r in self.api.requests[sent:] if r[0] != "GET"], "a check changes nothing")
        status, _, done = self.json_call("POST", "/api/v1/projects/alpha_shop/variables", manager, body)
        self.assertEqual((status, done), (200, {"created": ["PHP_MEMORY"], "updated": ["DATABASE_PASSWORD"]}), done)
        changes = [(r[0], r[1].split("/variables")[-1], r[3]) for r in self.api.requests[sent:] if r[0] != "GET"]
        self.assertEqual(changes, [("PUT", "/%7Bvar-password%7D", {"key": "DATABASE_PASSWORD", "value": secret, "secured": True}),
                                   ("POST", "", {"key": "PHP_MEMORY", "value": "512M", "secured": False})])
        self.assertEqual(self.api.requests[-1][2]["Authorization"], f"Bearer {PROJECT_TOKEN}")
        self.assertNotIn(secret, self.everything_written(), "a value is never logged")
        # A pipeline, as the project page's form starts it.
        status, _, checked = self.json_call("POST", "/api/v1/projects/alpha_shop/pipelines", manager,
                                            {"pipeline": "backup-now", "full": True, "check": True})
        self.assertEqual((status, checked["check"]["request"]["body"]["variables"]), (200, [{"key": "FULL", "value": "yes"}]))
        self.assertEqual(self.json_call("POST", "/api/v1/projects/alpha_shop/pipelines", manager, {"pipeline": "nosuch"})[0], 400)
        status, _, started = self.json_call("POST", "/api/v1/projects/alpha_shop/pipelines", manager, {"pipeline": "backup-now"})
        self.assertEqual((status, started["pipeline"]["number"]), (200, 42), started)
        self.assertTrue(started["pipeline"]["url"].endswith("/example-team/alpha_shop/pipelines/results/42"))
        self.assertEqual(self.api.requests[-1][3]["target"]["selector"]["pattern"], "backup-now")
        self.assertEqual(self.api_call("/api/v1/projects/alpha_shop/pipelines", viewer)[0], 200, "GET stays the read")
        self.assertRegex(self.log.read_text(), r"project pipeline backup-now branch=\S+ +\(token \S+\) -> #42\n")

    def test_setup_server_updates_to_the_newest_master_with_one_button(self):
        self.library.mkdir(exist_ok=True)
        (self.library / "install.env").write_text(f"VERSION=v0.4.0\nCHECKOUT={ROOT}\nADMIN={getpass.getuser()}\n")
        page = self.request("GET", "/update")[2]
        self.assertIn('name="latest" value="yes"', page)
        self.assertNotIn('value="master"', page, "setup updates to release tags only")
        self.preview("update", latest="yes")
        self.assertEqual(self.sudo_calls("update")[-1],
                         f"-n -H -u {getpass.getuser()} {ROOT}/bin/update --check --server-ref origin/master")

    def test_a_status_read_before_an_action_ended_is_read_again_after_it(self):
        module = load_web_ui()
        cache, calls = module.Cache(), []
        compute = lambda: calls.append(1) or len(calls)
        self.assertEqual(cache.get("status", 60, compute), 1)
        self.assertEqual(cache.get("status", 60, compute, since=time.time() - 3600), 1, "an action that ended before")
        self.assertEqual(cache.get("status", 60, compute, since=time.time() + 1), 2, "an action that ended after it")
        self.assertEqual(cache.peek("status"), 2)

    def test_a_project_is_one_row_with_its_environments_side_by_side_and_an_unregistered_one_stays_quiet(self):
        module = load_web_ui()
        page = module.Page("admin", "token", {})
        entry = {"name": "shop one", "repository": "git@x:ws/shop.git", "targets": {"prod": {"DEPLOY_CONTEXT": "default"}},
                 "environments": {"prod": {"declared": True}, "stage": {"declared": True}, "demo": {"declared": True}}}
        rows = page.project_rows([entry])
        self.assertEqual(len(rows), 1)
        _, kind, problems, row = rows[0]
        table = page.projects_board(rows)
        self.assert_board_cells_labelled(table)
        self.assertEqual(kind, "bad", "registered without a backup: still red")
        self.assertEqual(problems, ["no DB short backup"])
        prod, stage, others = re.findall(r'<td class="envcell[^"]*" data-label="[^"]*">(.*?)</td>', row)
        self.assertIn('<span class="chip bad">no DB short backup</span>', prod)
        self.assertIn("this server · no DB short backup", prod)
        self.assertEqual(stage, '<div class="env-list"><div class="env-item"><span class="envline"><span class="lamp muted"></span>'
                                '<span class="muted">— no target</span></span></div></div>', "a quiet dash, no chips")
        self.assertIn('<span class="sign demo">demo</span>', others, "the others are named")
        failed = {**entry, "environments": {"stage": {"declared": True, "deploys": {"last": {
            "ref": "main", "commit": "abc", "at": time.time(), "failed": "exit 2"}}}}}
        _, kind, problems, row = page.project_rows([failed])[0]
        self.assertEqual((kind, problems), ("bad", ["deploy failed"]), "a failed deploy is still a failure")
        self.assertIn('<td class="envcell none" data-label="Prod"></td>', row, "no prod: an empty cell, hidden on a phone")

    def test_an_environment_names_the_branch_its_deploy_comes_from_and_how_far_behind(self):
        module = load_web_ui()
        page = module.Page("admin", "token", {})
        now = time.time()
        sha = "0123456789abcdef0123456789abcdef01234567"
        deploy = lambda ref, commit, branch: {"ref": ref, "commit": commit, "at": now - 7200, "branch": branch}
        state = lambda last, success=None: {"declared": True, "deploys": {"last": last, "last_success": success or last, "count": 2},
                                            "backups": {"newest": {"time": now - 3600, "size": 1000}, "count": 1}, "containers": []}
        entry = {"name": "shop", "targets": {"all": {"DEPLOY_CONTEXT": "default"}}, "environments": {
            "prod": state(deploy("v1.2.0", sha[:12], {"name": "master", "behind": 3, "exact": False})),
            "stage": state(deploy(sha, sha[:12], {"name": "feature/Blog", "behind": 0, "exact": True})),
            "demo": state(deploy("master", sha[:12], None))}}
        _, _, _, row = page.project_rows([entry])[0]
        self.assert_board_cells_labelled(page.projects_board(page.project_rows([entry])))
        prod, stage, others = re.findall(r'<td class="envcell[^"]*" data-label="[^"]*">(.*?)</td>', row)
        self.assertIn('master · <b>v1.2.0</b> <span class="muted">2 h ago · 3 behind</span>', prod)
        self.assertIn('title="branch master: 3 commits behind origin/master"', prod)
        # A commit ref is shown once, short; at the tip nothing is behind; the branch keeps its case.
        self.assertIn(f'feature/Blog · <b>{sha[:12]}</b> <span class="muted">2 h ago</span>', stage)
        self.assertNotIn(sha, stage)
        self.assertIn('<b>master</b> <span class="muted">2 h ago</span>', others, "unknown branch: the ref alone")
        cell = page.deploy_cell(entry["environments"]["prod"])
        self.assertIn('branch master <span class="muted">(3 commits behind origin/master)</span> · v1.2.0 '
                      f'<span class="muted">{sha[:12]}</span> 2 h ago', cell)
        cell = page.deploy_cell(entry["environments"]["stage"])
        self.assertIn(f'branch feature/Blog <span class="muted">(the tip of origin/feature/Blog)</span> · {sha[:12]} 2 h ago', cell)
        self.assertEqual(cell.count(sha[:12]), 1)
        self.assertTrue(page.deploy_cell(entry["environments"]["demo"]).startswith('master <span class="muted">'))

    def test_fifty_projects_are_fifty_rows_those_that_need_a_look_first_and_a_filter_counts(self):
        module = load_web_ui()
        page = module.Page("admin", "token", {"projects": "manage"})
        now = time.time()
        fine = lambda: {"declared": True, "deploys": {"last": {"ref": "v1.2.0", "commit": "abc", "at": now - 7200}},
                        "backups": {"newest": {"time": now - 3600, "size": 1000}, "count": 3}, "containers": []}
        projects = []
        for number in range(50):
            name = f"shop{number:02d}"
            environments = {"prod": fine(), "stage": fine()}
            if number in (7, 31):
                environments["prod"]["deploys"]["last"]["failed"] = "exit 2"
            projects.append({"name": name, "repository": f"git@ssh.bitbucket.org:ws/{name}_docker.git",
                             "targets": {"all": {"DEPLOY_CONTEXT": "default", "DEPLOY_PATH": f"/srv/setup-server/projects/{name}"}},
                             "environments": environments})
        data = {"projects": projects, "generated": now}
        body = page.projects(data, None, {})
        self.assert_board_cells_labelled(body)
        rows = re.findall(r'<tr class="is-([a-z]+)"><td class="project" data-label="Project"><a href="/project/([^"]+)">', body)
        self.assertEqual(len(rows), 50, "one row per project, not one per environment")
        self.assertEqual(rows[:2], [("bad", "shop07"), ("bad", "shop31")], "the ones that need a look first")
        self.assertEqual([name for _, name in rows[2:]], sorted(name for _, name in rows[2:]), "then by name")
        self.assertIn('<span class="note shown">50 of 50</span>', body)
        for number, label in (("50", "projects"), ("100", "environments"), ("2", "failing")):
            self.assertIn(f"<b>{number}</b><span>{label}</span>", body)
        by_name = page.projects(data, None, {"sort": ["name"]})
        self.assertEqual(re.findall(r'<a href="/project/([^"]+)">', by_name)[:8], [f"shop{number:02d}" for number in range(8)])
        problems = page.projects(data, None, {"problems": ["1"]})
        self.assertIn('<span class="note shown">2 of 50</span>', problems)
        self.assertIn('name="problems" value="1" checked', problems, "the filter stays in the form")
        searched = page.projects(data, None, {"q": ["SHOP1"]})
        self.assertIn('<span class="note shown">10 of 50</span>', searched, "the name or the repo, any case")
        self.assertIn('value="SHOP1"', searched)
        self.assertIn("No project matches", page.projects(data, None, {"q": ["nothing"]}))
        overview = page.projects_summary(data)
        self.assertEqual(len(re.findall(r"<tr ", overview)), 2, "the overview lists only the two that need a look")
        self.assertIn('href="/projects">All projects →', overview)

    def test_the_empty_choice_of_a_level_is_marked_quiet_unless_it_stands_for_an_inherited_level(self):
        seg = load_web_ui().Page.seg
        self.assertIn('<label class="lv-none lv-off"><input type="radio" name="x" value="" checked><span>—</span>', seg("x", ""))
        self.assertIn('<label class="lv-full">', seg("x", ""))
        inherited = seg("x", "", none="all: db")
        self.assertIn('<label class="lv-none"><input', inherited)
        self.assertNotIn("lv-off", inherited)

    def test_needs_attention_folds_a_kind_repeated_across_environments_into_one_counted_group(self):
        page = load_web_ui().Page
        target = {"all": {"DEPLOY_CONTEXT": "default"}}
        projects = [{"name": f"shop{number}", "environments": {"prod": {"declared": True}}, "targets": target} for number in range(5)]
        projects.append({"name": "blog", "environments": {"stage": {"declared": True, "backups": {"newest": {"time": time.time()}},
                                                                     "deploys": {"last": {"failed": "exit 2"}}}}})
        data = {"units": {"setup-server-backup.service": {"ActiveState": "failed"}},
                "versions": {"setup_git": {"branch": "master"}}, "projects": projects}
        box = page.attention(data)
        self.assertIn("Needs attention · 8", box)
        top, _, folded = box.partition("<details")
        for text in ("setup-server-backup.service: failed", "setup is not on a release tag", 'href="/update"',
                     'href="/project/blog"', "blog stage: the deploy failed (exit 2)"):
            self.assertIn(text, top, "a distinct alert stays a line of its own, before the groups")
        self.assertIn("<span>5 environments have no DB backup</span></summary>", folded)
        for number in range(5):
            self.assertIn(f'href="/project/shop{number}#backup-prod"', folded, "the alarm leads to the backup forms")
            self.assertIn(f"shop{number} prod: newest DB short backup none", folded)
        self.assertNotIn("shop0", top)
        few = page.attention({"projects": projects[:3]})
        self.assertNotIn("<details", few, "three of a kind are still listed one by one")
        self.assertIn("Needs attention · 3", few)
        idle = page.attention({"projects": [{"name": "draft", "environments": {"prod": {"declared": True}}}]})
        self.assertNotIn("draft", idle, "an environment with no target deploys nowhere: no backup alarm")

    # --- Backup policy ---------------------------------------------------------------------------
    def test_remote_backups_share_assignments_and_defaults_with_ops_cli(self):
        token, _ = self.new_token("backup-admin", ["administrators"])
        endpoint = "/projects/backups/remotes"
        def cli(*args):
            result = self.run_script("ops-cli", "backups", *args, OPS_TOKEN=token,
                                     OPS_URL=f"http://127.0.0.1:{self.port}", OPS_CONFIG=str(self.root / "no-config"))
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            return json.loads(result.stdout)

        def revision(tab):
            code, _, page = self.request("GET", endpoint + "?tab=" + tab)
            self.assertEqual(code, 200, page)
            return re.search(r'name="revision" value="([a-f0-9]{64})"', page)[1]

        self.assertIn("New project defaults", self.request("GET", "/projects/backups")[2])
        initial = revision("destinations")
        code, _, page = self.preview("backup-remote", operation="add", destination="vault",
                                     uri="ssh://user@vault.example/srv/backups", revision=initial)
        self.assertEqual(code, 200)
        self.assertEqual(cli("destination", "list"), {})
        self.assertEqual(self.confirm(page)[0], 200)
        self.assertIn("vault", cli("destination", "list"))
        cli("defaults", "set", "prod", "vault", "--series", "db-full")
        self.assertIn("prod → vault (db-full)", self.request("GET", "/projects/new")[2])
        defaults = self.request("GET", endpoint + "?tab=defaults")[2]
        self.assertIn('name="db-full" value="yes" checked', defaults)
        self.assertEqual(cli("route", "list"), {})
        payload = {"operation": "bulk", "scope": "selected", "mode": "set", "pair:alpha_shop:prod": "yes",
                   "destination": "vault", "revision": revision("routes"), "db-short": "yes", "files": "yes"}
        code, _, page = self.preview("backup-remote", **payload)
        self.assertIn("alpha_shop:prod", page)
        self.assertEqual(self.confirm(page)[0], 200)
        self.assertEqual(cli("route", "list"), {"alpha_shop:prod": {"vault": ["db-short", "files"]}})
        self.assertIn("Preview again", self.preview("backup-remote", **payload)[2])
        code, _, page = self.request("GET", endpoint + "?tab=routes&pair=alpha_shop:prod")
        self.assertEqual(code, 200)
        self.assertIn('name="files" value="yes" checked', page)
        self.assertIn("Backup now", page)
        for tab in ("settings", "transfers", "destinations"):
            self.assertEqual(self.request("GET", endpoint + "?tab=" + tab)[0], 200)
        rows = self.api_call("/api/v1/backups", token)[2]["environments"]
        prod = next(r for r in rows if r["project"] == "alpha_shop" and r["environment"] == "prod")
        self.assertEqual(prod["remote_backups"]["vault"]["series"], ["db-short", "files"])
        self.assertIn("vault", json.dumps(cli("overview")["environments"]))
        archive = cli("archives", "alpha_shop")["archives"][0]
        code, _, page = self.preview("backup-remote", operation="send", project="alpha_shop",
                                     destination="vault", archive=archive, revision=revision("routes"))
        self.assertEqual(code, 200)
        self.assertEqual(self.confirm(page)[0], 200)
        job, = cli("queue")
        self.assertEqual(job["archive"], archive)
        transfers = self.request("GET", endpoint + "?tab=transfers")[2]
        self.assertIn("Cancel delivery", transfers)
        self.assertIn(archive, transfers)
        cli("cancel", job["id"])
        self.assertIn("cancelled", self.request("GET", endpoint + "?tab=transfers")[2])

    def test_backup_refresh_is_separate_from_session_creation(self):
        token = self.admin_token("maker", projects="manage")
        path = "/api/v1/projects/alpha_shop/backups/refresh"
        def post(**fields):
            return self.json_call("POST", path, token, fields)
        for args in ({}, {"kind": "db"}, {"kind": "file", "environment": "prod"},
                     {"kind": "db", "environment": "--all"}, {"kind": "files", "environment": "prod", "extra": 1}):
            self.assertEqual(post(**args)[0], 400)
        self.assertEqual(post(kind="db-short", environment="demo")[0], 404)
        self.assertEqual(post(kind="media", environment="prod")[0], 403)
        self.assertEqual(self.sudo_calls("backup-projects"), [])
        for kind, flag in (("db", "--full "), ("db-short", ""), ("files", "--files ")):
            status, _, data = post(kind=kind, environment="prod")
            self.assertEqual(status, 202, data)
            poll = data["job"]["poll"]
            done = self.wait_job(poll, token)["job"]
            self.assertEqual(done["exit"], 0, done)
            self.assertNotIn("output", done)
            self.assertEqual(self.api_call(poll.replace("alpha_shop", "beta_docker"), token)[0], 404)
            self.assertIn(f"--fresh --no-reuse {flag}alpha_shop prod", self.sudo_calls("backup-projects")[-1])
        self.assertEqual(self.sudo_calls("test-session create"), [])

    def test_backup_refresh_media_uses_the_environment_and_respects_project_scope(self):
        self.prepare_testenv()
        capabilities = self.tree.root / "setup/docker/project.mk"
        capabilities.write_text(capabilities.read_text().replace("media-set-v1", "media-set-v1 media-set-v2"))
        code, _, page = self.request("POST", "/tokens/save", {
            "csrf": self.csrf(), "new": "1", "name": "localmaker", "group:administrators": "1", "projects": "alpha_shop",
        })
        self.assertEqual(code, 200)
        token = re.search(r"ops_[A-Za-z0-9_-]{20,}", page)[0]
        path = "/api/v1/projects/alpha_shop/backups/refresh"
        other = path.replace("alpha_shop", "beta_docker")
        payload = {"kind": "media", "environment": "prod"}
        self.assertEqual(self.json_call("POST", other, token, payload)[0], 403)
        self.assertEqual(self.api_call(other + "/20260101T000000Z-abcdef", token)[0], 403)
        status, _, answer = self.json_call("POST", path, token, payload)
        self.assertEqual(status, 202, answer)
        self.assertEqual(answer["media_set"]["set"], "prod")
        self.assertTrue(self.sudo_calls("test-session media-refresh --project=alpha_shop --name=prod"))
        self.assertEqual(self.sudo_calls("test-session create"), [])

    def test_remote_backups_require_an_unscoped_administrator(self):
        token, _ = self.new_token("operator", ["operators"])
        self.assertEqual(self.json_call("POST", "/api/v1/backup-remotes", token, {"arguments": ["status"]})[0], 403)
        self.assertEqual(self.add_user("operator", "example-passphrase", ["operators"])[0], 303)
        self.assertEqual(self.request("GET", "/projects/backups/remotes", login=("operator", "example-passphrase"))[0], 403)
        token, _ = self.new_token("admin-test", ["administrators"])
        self.assertEqual(self.json_call("POST", "/api/v1/backup-remotes", token, {"arguments": ["drain"]})[0], 400)
        self.assertEqual(self.json_call("POST", "/api/v1/backup-remotes", token, {"arguments": ["register", "alpha_shop"]})[0], 400)
        code, _, page = self.request("POST", "/tokens/save", {
            "csrf": self.csrf(), "new": "1", "name": "limited", "group:administrators": "1", "projects": "alpha_shop",
        })
        self.assertEqual(code, 200)
        scoped = re.search(r"ops_[A-Za-z0-9_-]{20,}", page)[0]
        self.assertEqual(self.json_call("POST", "/api/v1/backup-remotes", scoped, {"arguments": ["status"]})[0], 403)

    def test_a_backup_policy_is_checked_against_the_project_and_set_through_its_preview(self):
        backup = f"-n {self.library}/bin/backup-projects"
        status, _, body = self.preview("backup-policy", project="alpha_shop", environment="prod", **{"db-short": "off", "db-full": "daily"}, files="daily")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("backup-projects"),
                         [f"{backup} --set alpha_shop prod db-short=off db-full=daily files=daily --check"])
        for text in ("Backup policy of alpha_shop prod", '<li class="is-bad">db-short: daily → off</li>',
                     '<li class="is-warn">db-full: weekly → daily</li>', 'href="/project/alpha_shop#backup-prod">Cancel</a>',
                     '<a class="btn on" href="/projects">Projects</a>'):
            with self.subTest(text=text):
                self.assertIn(text, body)
        self.assertNotIn("files:", body.split('class="changes"')[1].split("</ul>")[0], "files stays daily")
        self.assertNotIn('class="tape"', body, "a DB full backup still runs: nothing to warn about")
        status, page = self.confirm(body)
        self.assertIn("finished, code 0", page)
        self.assertIn(f"stub ran: {self.library}/bin/backup-projects --set alpha_shop prod db-short=off db-full=daily files=daily", page)
        self.assertRegex(self.log.read_text(), r"run job=\S+ backup-policy: sudo .*backup-projects --set alpha_shop prod db-short=off")
        unchanged = self.preview("backup-policy", project="alpha_shop", environment="prod", **{"db-short": "daily", "db-full": "weekly"}, files="daily")[2]
        self.assertIn('<li class="is-muted">nothing changes</li>', unchanged)
        off = self.preview("backup-policy", project="alpha_shop", environment="prod", **{"db-short": "off", "db-full": "off"}, files="off")[2]
        self.assertIn('<div class="tape"><span>alpha_shop prod gets no DB backups any more', off)
        calls = len(self.sudo_calls("backup-projects"))
        for fields, message in (({"project": "nope"}, "There is no project nope"),
                                ({"environment": "stage"}, "alpha_shop has no environment stage"),
                                ({"environment": "Prod"}, "Environment"), ({"environment": ""}, "Environment"),
                                ({"db-short": "monthly"}, "DB short backup (db-short): daily, weekly, off"),
                                ({"db-full": "hourly"}, "DB full backup (db-full): daily, weekly, monthly, off"),
                                ({"db-short": ""}, "DB short backup (db-short)"),
                                ({"files": ""}, "Files backup (files)"), ({"db-short": "off; rm -rf /"}, "DB short backup (db-short)")):
            with self.subTest(fields=fields):
                form = {"project": "alpha_shop", "environment": "prod", "db-short": "daily", "db-full": "weekly", "files": "daily", **fields}
                status, _, body = self.preview("backup-policy", **form)
                self.assertEqual(status, 400, body)
                self.assertIn(message, body)
        self.assertEqual(len(self.sudo_calls("backup-projects")), calls, "nothing ran for a refused form")
        web_ui = load_web_ui()
        development = {"projects": [{"name": "app", "environments": {"devel": {"development": True}}}]}
        with self.assertRaisesRegex(web_ui.Invalid, "development checkout"):
            web_ui.plan_backup_policy({"project": "app", "environment": "devel", "db-short": "off", "db-full": "off", "files": "off"},
                                      development)
        self.assertEqual(web_ui.ACTION_SECTIONS["backup-policy"], ("projects",))
        # A viewer sees the policy but has no form and cannot post one; an operator manages it.
        self.assertEqual(self.add_user("ziuri", "ziuri-slaptazodis", ["viewers"])[0], 303)
        viewer = ("ziuri", "ziuri-slaptazodis")
        project = self.request("GET", "/project/alpha_shop", login=viewer)[2]
        self.assertIn('<th>Backup policy</th><td><span class="nobreak">DB short daily</span> · <span class="nobreak">DB full weekly</span>', project)
        self.assertNotIn('value="backup-policy"', project)
        token = re.search(r'name="csrf" value="([0-9a-f]+)"', project)[1]
        status, _, body = self.request("POST", "/preview", {"csrf": token, "action": "backup-policy", "project": "alpha_shop",
                                                            "environment": "prod", "db-short": "off", "db-full": "off", "files": "off"},
                                       login=viewer)
        self.assertEqual(status, 403, body)
        self.assertEqual(len(self.sudo_calls("backup-projects")), calls)
        self.assertEqual(self.add_user("ops", "ops-slaptazodis-1", ["operators"])[0], 303)
        self.assertIn('value="backup-policy"', self.request("GET", "/project/alpha_shop", login=("ops", "ops-slaptazodis-1"))[2])

    def test_web_uis_policy_choices_are_those_of_backup_projects(self):
        import ast
        web_ui = load_web_ui()
        found = {}
        for node in ast.parse((ROOT / "bin/backup-projects").read_text()).body:
            if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) in ("BACKUP_POLICY", "BACKUP_DEFAULT"):
                found[node.targets[0].id] = ast.literal_eval(node.value)
        if not found:
            self.skipTest("bin/backup-projects has no backup policy yet")
        self.assertEqual(found, {"BACKUP_POLICY": web_ui.BACKUP_POLICY, "BACKUP_DEFAULT": web_ui.BACKUP_DEFAULT})

    def policy_page_data(self):
        """A project with every kind of policy on its environments, as server-status gives them."""
        now = time.time()
        newest = lambda hours: {"newest": {"time": now - hours * 3600, "size": 1000, "name": "x.sql.gz"}, "count": 2}
        state = lambda policy=None, **values: {"declared": True, "context": "default", "compose_project": "shop-prod",
                                               "containers": [], **({"backup_policy": policy} if policy else {}), **values}
        environments = {"prod": state({"db-short": "off", "db-full": "daily", "files": "daily"}, full_backups=newest(3),
                                      file_paths=["modules/*/translations/"], files_backups=newest(5)),
                        "stage": state({"db-short": "off", "db-full": "off", "files": "off"}),
                        "demo": state({"db-short": "weekly", "db-full": "monthly", "files": "daily"}, backups=newest(5 * 24))}
        return {"projects": [{"name": "shop", "repository": "git@github.com:example/shop.git", "layout": "app",
                              "targets": {"all": {"DEPLOY_CONTEXT": "default"}}, "environments": environments}],
                "generated": now}

    def test_the_project_page_shows_each_environments_policy_and_its_form(self):
        page = self.request("GET", "/project/alpha_shop")[2]
        self.assert_board_cells_labelled(page)
        self.assertIn('<th>Backup policy</th><td><a href="#backup-prod"><span class="nobreak">DB short daily</span> · <span class="nobreak">DB full weekly</span></a> '
                      '<span class="muted">(default)</span>', page, "an older server-status: the defaults")
        form = page.split('<div class="deck" id="backup-prod">')[1].split("</form>")[0]
        for text in ('name="action" value="backup-policy"', '<input type="hidden" name="project" value="alpha_shop">',
                     '<input type="hidden" name="environment" value="prod">', '<option value="daily" selected>daily (default)</option>',
                     '<option value="weekly" selected>weekly (default)</option>', '<option value="monthly">monthly – every 4 weeks</option>',
                     '<input type="hidden" name="files" value="daily">', "bin/backup-projects --set alpha_shop prod"):
            with self.subTest(text=text):
                self.assertIn(text, form)
        self.assertNotIn('<select name="files">', form, "no BACKUP_FILE_PATHS: the files series keeps its value unseen")
        web_ui = load_web_ui()
        page = web_ui.Page("admin", "token", {"projects": "manage"}).project(self.policy_page_data(), "shop")
        prod = page.split('<h2 id="env-prod">')[1].split("<h2 ")[0]
        self.assertIn('<a href="#backup-prod"><span class="nobreak">DB full only, daily</span> · <span class="nobreak">files daily</span></a></td>', prod)
        self.assertIn('<span class="chip muted">off</span>', prod, "the DB short series is off")
        self.assertIn('<select name="files">', prod, "BACKUP_FILE_PATHS: the files series has its select")
        self.assertRegex(prod, r'<select name="db-short"><option value="daily">daily \(default\)</option>'
                               r'<option value="weekly">weekly</option><option value="off" selected>off – none</option>')
        self.assertIn('<option value="daily" selected>daily</option><option value="weekly">weekly (default)</option>', prod)
        stage = page.split('<h2 id="env-stage">')[1].split("<h2 ")[0]
        self.assertIn('<a href="#backup-stage"><span class="nobreak">off</span></a></td>', stage)
        demo = page.split('<h2 id="env-demo">')[1].split("<h2 ")[0]
        self.assertIn('><span class="nobreak">DB short weekly</span> · <span class="nobreak">DB full monthly</span></a>', demo)
        self.assertIn('<span class="chip ok">5 d ago</span>', demo, "weekly: 5 days is fine")
        self.assertIn('id="backup-demo"', demo)
        viewer = web_ui.Page("ziuri", "token", {"projects": "view"}).project(self.policy_page_data(), "shop")
        self.assertIn('<th>Backup policy</th><td><span class="nobreak">DB full only, daily</span> · <span class="nobreak">files daily</span></td>', viewer, "no link to a form that is not there")

    def test_alarms_and_the_board_follow_each_environments_backup_policy(self):
        page = load_web_ui().Page("admin", "token", {"projects": "manage"})
        now = time.time()
        newest = lambda hours: {"newest": {"time": now - hours * 3600, "size": 1000}, "count": 2}
        target = {"all": {"DEPLOY_CONTEXT": "default"}}
        project = lambda name, policy=None, **state: {"name": name, "targets": target, "environments": {"prod": {
            "declared": True, **({"backup_policy": policy} if policy is not None else {}), **state}}}
        full_only = {"db-short": "off", "db-full": "daily", "files": "daily"}
        projects = [project("plain", backups=newest(2)), project("stale", backups=newest(30)),
                    project("weekly", {"db-short": "weekly", "db-full": "weekly", "files": "daily"}, backups=newest(5 * 24)),
                    project("weekly-late", {"db-short": "weekly", "db-full": "weekly", "files": "daily"}, backups=newest(9 * 24)),
                    project("fullonly", full_only, full_backups=newest(3)),
                    project("fullonly-late", full_only, full_backups=newest(30), backups=newest(1)),
                    project("monthly", {"db-short": "off", "db-full": "monthly", "files": "off"}, full_backups=newest(20 * 24)),
                    project("nothing", {"db-short": "off", "db-full": "off", "files": "off"}),
                    project("older", {}), project("junk", {"db-short": "hourly", "db-full": None})]
        expected = {"plain": [], "stale": ["old DB short backup"], "weekly": [], "weekly-late": ["old DB short backup"], "fullonly": [],
                    "fullonly-late": ["old DB full backup"], "monthly": [], "nothing": [], "older": ["no DB short backup"],
                    "junk": ["no DB short backup"]}
        for entry in projects:
            with self.subTest(project=entry["name"]):
                self.assertEqual(page.project_environment(entry, "prod")[1], expected[entry["name"]])
        rows = {entry["name"]: (kind, row) for entry, kind, _, row in page.project_rows(projects)}
        for name, text in (("plain", "this server · DB short 2 h ago"), ("fullonly", "this server · DB full 3 h ago"),
                           ("fullonly-late", "this server · DB full 30 h ago"), ("nothing", "this server · backups off"),
                           ("older", "this server · no DB short backup"), ("monthly", "this server · DB full 20 d ago")):
            with self.subTest(board=name):
                self.assertIn(text, rows[name][1])
        self.assertEqual(rows["nothing"][0], "ok", "all off: quiet, not an alarm")
        self.assertNotIn("chip bad", rows["nothing"][1])
        self.assertIn('<span class="chip bad">old DB full backup</span>', rows["fullonly-late"][1])
        box = page.attention({"projects": projects})
        for text in ("stale prod: newest DB short backup 30 h ago", "weekly-late prod: newest DB short backup 9 d ago",
                     "fullonly-late prod: newest DB full backup 30 h ago", "older prod: newest DB short backup none",
                     'href="/project/fullonly-late#backup-prod"'):
            with self.subTest(alarm=text):
                self.assertIn(text, box)
        for name in ("plain", "weekly", "fullonly", "monthly", "nothing"):
            with self.subTest(quiet=name):
                self.assertNotIn(f"{name} prod:", box)
        listing = page.projects({"projects": projects, "generated": now}, None, {})
        self.assertIn("<b>5</b><span>without a recent backup</span>", listing)
        self.assertIn("<b>0</b><span>failing</span>", listing)
        self.assertIn('<a class="btn" href="/projects/backups">Backups →</a>', listing)
        # The files backup: its own frequency, only while the files timer runs, never when off.
        timer = {"setup-server-backup-files.timer": {"LoadState": "loaded", "ActiveState": "active"}}
        paths = {"file_paths": ["modules/*/translations/"], "backups": newest(1)}
        files = [project("files-weekly", {"db-short": "daily", "db-full": "weekly", "files": "weekly"}, files_backups=newest(5 * 24), **paths),
                 project("files-off", {"db-short": "daily", "db-full": "weekly", "files": "off"}, **paths),
                 project("files-late", None, files_backups=newest(30), **paths)]
        box = page.attention({"projects": files, "units": timer})
        self.assertIn("files-late prod: newest files backup 30 h ago", box)
        self.assertIn('href="/files/files-late/prod"', box)
        self.assertNotIn("files-weekly prod", box)
        self.assertNotIn("files-off prod", box)
        self.assertNotIn("files-late", page.attention({"projects": files}), "no files timer: no files alarm")
        cells = page.files_cell(files[1]["environments"]["prod"]), page.files_cell(files[0]["environments"]["prod"])
        self.assertEqual(cells[0], '<span class="chip muted">off</span>')
        self.assertTrue(cells[1].startswith('<span class="chip ok">5 d ago</span>'))

    def test_the_backups_page_lists_every_environment_late_ones_first_and_filters(self):
        page = load_web_ui().Page("admin", "token", {"projects": "manage"})
        now = time.time()
        newest = lambda hours: {"newest": {"time": now - hours * 3600, "size": 1000}, "count": 2}
        target = {"all": {"DEPLOY_CONTEXT": "default"}}
        projects = []
        for number in range(50):
            name = f"shop{number:02d}"
            environments = {environment: {"declared": True, "backups": newest(2), "full_backups": newest(48)}
                            for environment in ("prod", "stage")}
            projects.append({"name": name, "repository": f"git@ssh.bitbucket.org:ws/{name}_docker.git", "targets": target,
                             "environments": environments})
        projects[3]["environments"]["prod"].update(backup_policy={"db-short": "off", "db-full": "daily", "files": "daily"},
                                                   full_backups=newest(3))
        projects[5]["environments"]["stage"].update(backup_policy={"db-short": "off", "db-full": "off", "files": "off"})
        projects[10]["environments"]["prod"].update(backups=newest(30))
        projects[20]["environments"]["stage"].update(backup_policy={"db-short": "off", "db-full": "daily", "files": "daily"},
                                                     full_backups=newest(30))
        projects.append({"name": "devapp", "environments": {"local": {"development": True}}})
        data = {"projects": projects, "generated": now}
        body = page.backups_page(data, None, {})
        self.assert_board_cells_labelled(body)
        self.assertIn('<a class="btn on" href="/projects">Projects</a>', body)
        rows = re.findall(r'<tr class="is-([a-z]+)"><td class="project" data-label="Project">'
                          r'<a href="/project/([^"#]+)#backup-([a-z]+)">', body)
        self.assertEqual(len(rows), 100, "every environment but a development one")
        self.assertEqual(rows[:2], [("bad", "shop10", "prod"), ("bad", "shop20", "stage")], "late ones first")
        self.assertEqual(rows[2:6], [("ok", "shop00", "prod"), ("ok", "shop00", "stage"), ("ok", "shop01", "prod"),
                                     ("ok", "shop01", "stage")], "then by name, prod before stage")
        self.assertIn(("idle", "shop05", "stage"), rows, "all off: quiet")
        for number, label in (("100", "environments"), ("2", "late or missing"), ("3", "not the default"), ("2", "DB full only"),
                              ("1", "DB off")):
            with self.subTest(stat=label):
                self.assertIn(f"<b>{number}</b><span>{label}</span>", body)
        shop10 = body.split('href="/project/shop10#backup-prod"')[1].split("</tr>")[0]
        self.assertIn('<td data-label="DB short"><span>30 h ago <span class="chip bad">late</span></span></td>', shop10)
        shop20 = body.split('href="/project/shop20#backup-stage"')[1].split("</tr>")[0]
        self.assertIn('<td data-label="Policy"><span><span class="nobreak">DB full only, daily</span></span></td>', shop20)
        self.assertIn('<td data-label="DB full"><span>30 h ago <span class="chip bad">late</span></span></td>', shop20)
        self.assertIn('<td data-label="DB short"><span><span class="muted">off · newest 2 h ago</span></span></td>', shop20)
        shop05 = body.split('href="/project/shop05#backup-stage"')[1].split("</tr>")[0]
        self.assertIn('<td data-label="Policy"><span><span class="nobreak">off</span></span></td>', shop05)
        self.assertIn('<td data-label="Policy"><span><span class="nobreak">DB short daily</span> · <span class="nobreak">DB full weekly</span> <span class="muted">· default</span></span></td>', body)
        self.assertIn('<td data-label="Files"><span><span class="muted" title="no BACKUP_FILE_PATHS">—</span></span></td>', body)
        self.assertIn('<span class="note shown">100 of 100</span>', body)
        self.assertIn('<span class="note shown">2 of 100</span>', page.backups_page(data, None, {"problems": ["1"]}))
        self.assertIn('<span class="note shown">2 of 100</span>', page.backups_page(data, None, {"policy": ["db-full-only"]}))
        off = page.backups_page(data, None, {"policy": ["db-off"]})
        self.assertIn('<span class="note shown">1 of 100</span>', off)
        self.assertIn('<option value="db-off" selected>DB off</option>', off, "the filter stays in the form")
        self.assertIn('<span class="note shown">3 of 100</span>', page.backups_page(data, None, {"policy": ["custom"]}))
        self.assertIn('<span class="note shown">100 of 100</span>', page.backups_page(data, None, {"policy": ["<x>"]}))
        searched = page.backups_page(data, None, {"q": ["SHOP0"]})
        self.assertIn('<span class="note shown">20 of 100</span>', searched, "the name or the repo, any case")
        by_name = page.backups_page(data, None, {"sort": ["name"]})
        self.assertEqual(re.findall(r'<a href="/project/([^"]+)">', by_name)[:3],
                         ["shop00#backup-prod", "shop00#backup-stage", "shop01#backup-prod"])
        self.assertIn("No environment matches", page.backups_page(data, None, {"q": ["nothing"]}))
        self.assertIn("Could not get the status: boom", page.backups_page(None, "boom"))
        self.assertIn("No project environment is backed up here yet", page.backups_page({"projects": []}, None))

    def test_the_backups_page_is_part_of_projects_and_linked_from_projects_and_actions(self):
        status, _, body = self.request("GET", "/projects/backups")
        self.assertEqual(status, 200, body)
        self.assert_board_cells_labelled(body)
        for text in ('<a class="btn on" href="/projects">Projects</a>', 'href="/project/alpha_shop#backup-prod"',
                     'href="/project/beta_docker#backup-stage"', '<span class="note shown">3 of 3</span>'):
            with self.subTest(text=text):
                self.assertIn(text, body)
        self.assertIn('href="/projects/backups"', self.request("GET", "/projects")[2])
        actions = self.request("GET", "/actions")[2]
        self.assertIn('<a class="btn" href="/projects/backups">Backups →</a>', actions)
        self.assertIn("is its backup policy: on its project page or on", actions.split('id="form-install-backups"')[1])
        self.assertEqual(load_web_ui().path_section("/projects/backups"), "projects")
        # A group that sees the projects sees it, without forms; one that does not, does not.
        self.assertEqual(self.add_user("ziuri", "ziuri-slaptazodis", ["viewers"])[0], 303)
        status, _, body = self.request("GET", "/projects/backups", login=("ziuri", "ziuri-slaptazodis"))
        self.assertEqual(status, 200, body)
        self.assertIn("View only", body)
        self.assertNotIn('action="/preview"', body)
        form = {"csrf": self.csrf(), "group": "", "title": "Loggers", "level:logs": "view"}
        self.assertEqual(self.request("POST", "/groups/save", form)[0], 303)
        self.assertEqual(self.add_user("jonas", "jono-slaptazodis-1", ["loggers"])[0], 303)
        self.assertEqual(self.request("GET", "/projects/backups", login=("jonas", "jono-slaptazodis-1"))[0], 403)

    def assert_board_cells_labelled(self, page):
        """Every cell of a .board table names its column (data-label, from the header) for the stacked phone layout."""
        tables = re.findall(r'<table class="board[^"]*">(.*?)</table>', page, re.S)
        self.assertTrue(tables, "a board table on the page")
        for table in tables:
            head, _, body = table.partition("</thead>")
            self.assertNotIn("<th>", head, "every column header has scope=\"col\"")
            headers = re.findall(r'<th scope="col">(.*?)</th>', head)
            for cell in re.findall(r"<td[^>]*>", body):
                label = re.search(r'data-label="([^"]*)"', cell)
                if label:
                    self.assertIn(label.group(1), headers, cell)
                else:
                    self.assertIn("", headers, f"only a column without a name goes unlabelled: {cell}")

    def write_keys(self):
        ssh = self.tree.root / ".ssh"
        ssh.mkdir(exist_ok=True)
        blob = "AAAAC3NzaC1lZDI1NTE5AAAAIGq0dB1i0xJm6yJYGQq3o2Wl3wq8l6q1u2f7m8c9d0e1"
        (ssh / "authorized_keys").write_text(
            f'from="10.8.0.0/24",command="/usr/local/sbin/setup-server-access --key tomas --pull-all none '
            f'--pull alpha_shop:prod=db --grant alpha_shop:prod=full --grant beta_docker:stage=docker",restrict,pty '
            f'ssh-ed25519 {blob} tomas\n')
        (self.tree.root / "access.log").write_text(
            "2026-10-21T09:30:00Z key=tomas from=10.8.0.21 'shell alpha_shop prod' -> started (full): x session=20261021T093000Z-7.log\n"
            "2026-10-21T09:40:00Z key=tomas from=10.8.0.21 'shell alpha_shop prod' -> exit 0\n")
        sessions = self.tree.root / "access-sessions/tomas"
        sessions.mkdir(parents=True)
        (sessions / "20261021T093000Z-7.log").write_bytes(b"ls\rcat .env\r")

    def test_the_access_pages_list_the_keys_their_reach_activity_and_sessions(self):
        self.write_keys()
        status, _, page = self.request("GET", "/access?fresh=1")
        self.assertEqual(status, 200, page)
        for text in ("tomas", "lv-full", "lv-docker", "/access/new", "shell"):
            self.assertIn(text, page)
        self.assert_board_cells_labelled(page)
        self.assertIn('<td data-label="Last used">', page)
        self.assertIn('<td data-label="What">', page.replace(' class="what"', ''), "the activity table too")
        # The search and the first key before the level legends, so a phone shows them on its first screen.
        order = [page.index(mark) for mark in ('<div class="stats">', '<form class="search"', '<table class="board keys">',
                                               "<h3>Access levels</h3>", '<ol class="ramp">', '<ol class="ramp backups">')]
        self.assertEqual(order, sorted(order))
        self.assertIn("No key matches", self.request("GET", "/access?q=nothing")[2])
        status, _, key = self.request("GET", "/access/tomas")
        self.assertEqual(status, 200, key)
        self.assertIn('<label class="lv-none lv-off"><input type="radio"', key, "no permission is the quiet choice")
        # Each environment slot says which it is, so prod and stage keep their own columns.
        slots = re.findall(r'<div class="env(?: ([^"]*))?">', key)
        self.assertIn("env-prod", slots)
        self.assertIn("env-stage", slots)
        self.assertLessEqual(set(slots), {"env-prod", "env-stage", "env-other"})
        self.assertIn('<div class="env env-prod"><span class="sign prod">prod</span>', key)
        self.assertRegex(key, r'name="grant:alpha_shop:prod" value="full" checked')
        self.assertIn('name="action" value="key-bulk"', key)
        self.assertIn("/access/tomas/session/20261021T093000Z-7.log", key)
        self.assertNotIn("grant:beta_docker:stage", self.request("GET", "/access/tomas?q=alpha")[2], "filtered out")
        session = self.request("GET", "/access/tomas/session/20261021T093000Z-7.log")[2]
        self.assertIn("<li>cat .env</li>", session)
        self.assertEqual(self.request("GET", "/access/nobody")[0], 404)
        self.assertIn('/access/tomas?q=alpha_shop#projects', self.request("GET", "/project/alpha_shop")[2])
        self.assertIn("Developer activity", self.request("GET", "/logs")[2])

    def test_a_key_page_changes_only_what_it_shows_and_bulk_sets_a_level_everywhere(self):
        self.write_keys()
        self.request("GET", "/access?fresh=1")
        library = f"-n {self.library}/bin/add-backup-key --check"
        # A filtered page sends alpha_shop only: beta_docker's grant stays.
        status, _, body = self.preview("add-backup-key", key_name="tomas", merge="yes", **{"grant:alpha_shop:prod": "phpfpm"})
        self.assertEqual(status, 200, body)
        kept = "--pull-all none --pull alpha_shop:prod=db"
        self.assertEqual(self.sudo_calls("add-backup-key")[-1],
                         f"{library} --name tomas {kept} --grant alpha_shop:prod=phpfpm --grant beta_docker:stage=docker")
        self.assertIn("~ alpha_shop prod: full → phpfpm", body)
        status, _, body = self.preview("key-bulk", key_name="tomas", scope="prod", level="phpfpm-readonly", only="all")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("add-backup-key")[-1],
                         f"{library} --name tomas {kept} --grant alpha_shop:prod=phpfpm-readonly "
                         "--grant beta_docker:stage=docker --grant shop-two:prod=phpfpm-readonly")
        self.assertIn("+ shop-two prod: readonly", body)
        self.preview("key-bulk", key_name="tomas", scope="all", level="", only="existing")
        self.assertEqual(self.sudo_calls("add-backup-key")[-1], f"{library} --name tomas {kept} --no-grants")
        # Backups: the same bulk and cells, and every project's level.
        status, _, body = self.preview("key-bulk", key_name="tomas", kind="backups", scope="stage", level="fresh", only="all")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("add-backup-key")[-1],
                         f"{library} --name tomas --pull-all none --pull alpha_shop:prod=db --pull beta_docker:stage=fresh "
                         "--grant alpha_shop:prod=full --grant beta_docker:stage=docker")
        self.assertIn("+ backups: beta_docker stage: download + fresh", body)
        status, _, body = self.preview("add-backup-key", key_name="tomas", merge="yes", pull_all="db",
                                       **{"pull:alpha_shop:prod": "", "pull:shop-two:prod": "fresh"})
        self.assertEqual(self.sudo_calls("add-backup-key")[-1],
                         f"{library} --name tomas --pull-all db --pull shop-two:prod=fresh "
                         "--grant alpha_shop:prod=full --grant beta_docker:stage=docker")
        self.assertIn("backups, every project (new ones too): none → download", body)
        self.assertIn("− backups: alpha_shop prod: download removed", body)
        for action, fields, message in (("key-bulk", {"key_name": "nobody", "scope": "prod", "level": "full"}, "no key named"),
                                        ("key-bulk", {"key_name": "tomas", "scope": "dev", "level": "full"}, "Choose"),
                                        ("add-backup-key", {"key_name": "tomas", "merge": "yes", "grant:x:local": "full"}, "invalid"),
                                        ("add-backup-key", {"key_name": "tomas", "grant:alpha_shop:prod": "root"}, "unknown"),
                                        ("add-backup-key", {"key_name": "tomas", "pull:alpha_shop:prod": "full"}, "unknown"),
                                        ("add-backup-key", {"key_name": "tomas", "pull_all": "all"}, "unknown"),
                                        ("key-bulk", {"key_name": "tomas", "kind": "backups", "scope": "prod", "level": "docker"}, "Choose"),
                                        ("add-backup-key", {"key_name": "ona", "sources": "10.8.0.0/24"}, "Paste")):
            with self.subTest(action=action, fields=fields):
                status, _, body = self.preview(action, **fields)
                self.assertEqual(status, 400, body)
                self.assertIn(message, body)

    def test_the_tools_tab_grants_project_environments_and_sets_a_password_never_shown(self):
        self.write_keys()
        config = self.root / "config"
        config.mkdir()
        (config / "tool-access.json").write_text(json.dumps({
            "allowed_ips": ["198.51.100.7"], "managed": ["alpha_shop:prod", "beta_docker:stage"],
            "applied": {"beta_docker:stage": {"at": 1, "ok": False, "note": "ssh: connection refused"}},
            "users": {"tomas": {"hash": "$6$salt$never-shown-hash", "password_set": "2026-10-26T10:00:00Z",
                                "projects": ["alpha_shop:prod", "beta_docker:stage"]}}}))
        status, _, page = self.request("GET", "/access?fresh=1")
        self.assertEqual(status, 200, page)
        self.assertIn('id="tools"', page)
        self.assertIn("198.51.100.7", page)
        self.assertIn("beta_docker stage", page, "a failed sending is named")
        self.assertNotIn("never-shown-hash", page)
        status, _, key = self.request("GET", "/access/tomas?tab=tools")
        self.assertEqual(status, 200, key)
        self.assertRegex(key, r'name="tool:alpha_shop:prod" value="tools" checked')
        self.assertIn("not applied", key)
        self.assertIn('type="password" name="tool_password"', key)
        self.assertNotIn("never-shown-hash", key)
        library = f"-n {self.library}/bin/tool-access --check"
        # The cells shown change; the others stay.
        status, _, body = self.preview("tool-access", key_name="tomas", **{"tool:alpha_shop:prod": "",
                                                                          "tool:shop-two:prod": "tools"})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("tool-access")[-1],
                         f"{library} --name tomas --tools beta_docker:stage --tools shop-two:prod")
        self.assertIn("− alpha_shop prod: the tools no longer let in", body)
        self.assertIn("+ shop-two prod: the tools let in", body)
        # Every prod (or stage, the others, all) at once, as the other tabs; local and test never.
        self.assertIn('name="action" value="tool-bulk"', key)
        status, _, body = self.preview("tool-bulk", key_name="tomas", scope="prod", level="tools")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("tool-access")[-1],
                         f"{library} --name tomas --tools alpha_shop:prod --tools beta_docker:stage "
                         "--tools shop-two:prod")
        self.assertIn("+ shop-two prod: the tools let in", body)
        self.preview("tool-bulk", key_name="tomas", scope="stage", level="")
        self.assertEqual(self.sudo_calls("tool-access")[-1], f"{library} --name tomas --tools alpha_shop:prod")
        self.preview("tool-bulk", key_name="tomas", scope="all", level="")
        self.assertEqual(self.sudo_calls("tool-access")[-1], f"{library} --name tomas --no-tools")
        # The password: on stdin only, never in a page, a log or the job's files.
        password = "Typed-By-Admin-2026"
        status, _, body = self.preview("tool-password", key_name="tomas", tool_password=password)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("tool-access")[-1], f"{library} --name tomas --password -")
        self.assertNotIn(password, body, "the stub echoes its stdin: even then the page hides it")
        self.assertIn("&lt;hidden&gt;", body)
        self.assertIn("passed on stdin", body)
        self.assertEqual(self.stubs.joinpath("sudo.stdin").read_text().split("\n----\n")[-2], password)
        status, page = self.confirm(body)
        self.assertEqual(status, 200, page)
        self.assertNotIn(password, page)
        self.assertNotIn(password, self.everything_written())
        self.assertNotIn(password, "".join(self.sudo_calls()))
        status, _, body = self.preview("tool-ips", allowed_ips="198.51.100.7, 203.0.113.0/24")
        self.assertEqual(self.sudo_calls("tool-access")[-1], f"{library} --allowed-ips 198.51.100.7,203.0.113.0/24")
        self.assertEqual(self.sudo_calls("tool-access --check --no")[-1:], [])
        self.preview("tool-ips", allowed_ips="")
        self.assertEqual(self.sudo_calls("tool-access")[-1], f"{library} --no-allowed-ips")
        for action, fields, message in (("tool-password", {"key_name": "tomas", "tool_password": "short"}, "Password:"),
                                        ("tool-password", {"key_name": "nobody", "tool_password": password}, "no key named"),
                                        ("tool-access", {"key_name": "tomas", "tool:x:local": "tools"}, "invalid"),
                                        ("tool-access", {"key_name": "tomas", "tool:alpha_shop:prod": "full"}, "invalid"),
                                        ("tool-bulk", {"key_name": "tomas", "scope": "dev", "level": "tools"}, "Choose"),
                                        ("tool-bulk", {"key_name": "tomas", "scope": "prod", "level": "full"}, "Choose"),
                                        ("tool-bulk", {"key_name": "nobody", "scope": "prod", "level": "tools"}, "no key named"),
                                        ("tool-ips", {"allowed_ips": "0.0.0.0/0"}, "a specific network")):
            with self.subTest(action=action, fields=fields):
                status, _, body = self.preview(action, **fields)
                self.assertEqual(status, 400, body)
                self.assertIn(message, body)

    def test_a_keys_person_has_a_full_name_on_the_pages_and_a_login_of_their_own(self):
        self.write_keys()
        with (self.tree.root / ".ssh/authorized_keys").open("a") as keys:
            keys.write('from="10.8.0.0/24",command="/usr/local/sbin/setup-server-backup-pull --key ona --pull-all none",restrict '
                       'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq0dB1i0xJm6yJYGQq3o2Wl3wq8l6q1u2f7m8c9d0e2 ona\n')
        config = self.root / "config"
        config.mkdir()
        (config / "tool-access.json").write_text(json.dumps({"users": {
            "tomas": {"full_name": "Jane Doe", "login": "tomas@example.lt", "projects": ["alpha_shop:prod"]},
            "ona": {"login": "ona.k", "projects": []}}}))
        status, _, page = self.request("GET", "/access?fresh=1")
        self.assertEqual(status, 200, page)
        self.assertIn('<a href="/access/tomas">Jane Doe</a><small>tomas · ', page)
        self.assertIn('<a href="/access/ona">ona</a>', page, "a key without a full name shows its own")
        for query in ("doe", "example.lt"):
            with self.subTest(query=query):
                found = self.request("GET", f"/access?q={quote(query)}")[2]
                self.assertIn('href="/access/tomas"', found)
                self.assertNotIn('href="/access/ona"', found)
        status, _, key = self.request("GET", "/access/tomas?tab=tools")
        self.assertIn('<p class="keytitle">Jane Doe</p>', key)
        self.assertIn("the login <code>tomas@example.lt</code>", key, "the tools ask for the login")
        self.assertIn('name="full_name" value="Jane Doe"', key)
        self.assertIn('name="login" value="tomas@example.lt"', key)
        library = f"-n {self.library}/bin/tool-access --check"
        status, _, body = self.preview("tool-person", key_name="tomas", full_name="  Jane   Doe ", login="Jane.D")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("tool-access")[-1],
                         f"{library} --name tomas --full-name Jane Doe --login Jane.D")
        self.assertIn("the tools ask for Jane.D instead of tomas@example.lt", body)
        self.assertNotIn("name: Jane", body, "the full name stays")
        # Empty: no full name, the key's name again.
        status, _, body = self.preview("tool-person", key_name="ona", full_name="Ona K", login="")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("tool-access")[-1], f"{library} --name ona --full-name Ona K --login ")
        self.assertIn("the tools ask for ona instead of ona.k", body)
        for fields, message in (({"key_name": "ona", "login": "Tomas@Example.lt"}, "already taken (key tomas)"),
                                ({"key_name": "ona", "login": "TOMAS"}, "already taken (key tomas)"),
                                ({"key_name": "ona", "login": "ona k"}, "&quot;Login&quot;"),
                                ({"key_name": "ona", "login": "ona:k"}, "&quot;Login&quot;"),
                                ({"key_name": "ona", "full_name": "x" * 101}, "up to 100"),
                                ({"key_name": "nobody", "full_name": "X"}, "no key named")):
            with self.subTest(fields=fields):
                status, _, body = self.preview("tool-person", **fields)
                self.assertEqual(status, 400, body)
                self.assertIn(message, body)

    def test_a_failed_check_offers_no_run_and_prepare_host_may_need_attention(self):
        (self.stubs / "exit").write_text("65\n")
        status, _, body = self.preview("remove-project", name="alpha_shop")
        self.assertEqual(status, 200)
        self.assertIn(f"stub ran: {self.library}/bin/remove-project --check alpha_shop", body)
        self.assertNotIn('name="pending"', body)
        (self.stubs / "exit").write_text("1\n")
        self.assertIn('name="pending"', self.preview("prepare-host", setup_ref="v2.6.0")[2], '"Needs attention" may run')
        self.assertIn("-> exit 65", self.log.read_text())

    def test_bad_values_are_refused_before_anything_runs(self):
        cases = (("add-project", {"env_repo": "--upload-pack=touch /tmp/x"}, "Environment repo"),
                 ("add-project", {"env_repo": "git@bitbucket.org:ws/shop.git; rm -rf /"}, "Environment repo"),
                 ("add-project", {"env_repo": "file:///etc"}, "Environment repo"),
                 ("add-project", {"env_repo": "git@bitbucket.org:ws/shop.git", "name": "Bad Name"}, "&quot;Name&quot;"),
                 ("add-project", {"env_repo": "git@bitbucket.org:ws/shop.git", "name": "-rf"}, "&quot;Name&quot;"),
                 ("add-project", {"env_repo": "git@bitbucket.org:ws/shop.git", "targets": "ftp://x/y"}, "Invalid target"),
                 ("add-project", {"env_repo": "git@bitbucket.org:ws/shop.git", "targets": "ssh://u@h/p -oProxyCommand=x"}, "Invalid target"),
                 ("add-project", {"env_repo": "git@bitbucket.org:ws/shop.git", "targets": "test=local"}, "Invalid target"),
                 ("add-project", {"env_repo": "git@bitbucket.org:ws/shop.git", "targets": "Dev=local"}, "Invalid target"),
                 ("add-project", {"env_repo": "git@bitbucket.org:ws/shop.git", "target_prod": "prod=local"}, "Invalid target"),
                 ("add-project", {"env_repo": "git@bitbucket.org:ws/shop.git", "target_all": "local; id"}, "Invalid target"),
                 ("add-project", {"env_repo": "git@bitbucket.org:ws/shop.git", "target_stage": "local",
                                  "targets": "stage=local:/srv/x"}, "Two targets for stage"),
                 ("add-project", {"env_repo": "git@bitbucket.org:ws/shop.git", "code_repo": "git@bitbucket.org:ws/code.git",
                                  "monorepo": "yes"}, "leave &quot;Code repo URL&quot; empty"),
                 ("project-target", {"project": "missing", "environment": "prod", "target": "local"}, "There is no project"),
                 ("project-target", {"project": "alpha_shop", "environment": "test", "target": "local"}, "&quot;Environment&quot;"),
                 ("project-target", {"project": "alpha_shop", "environment": "local", "target": "local"}, "&quot;Environment&quot;"),
                 ("project-target", {"project": "alpha_shop", "environment": "Dev", "target": "local"}, "&quot;Environment&quot;"),
                 ("project-target", {"project": "alpha_shop", "environment": "prod", "target": "ftp://h/p"}, "Invalid target"),
                 ("project-target", {"project": "alpha_shop", "environment": "prod", "target": "prod=local"}, "Invalid target"),
                 ("project-target", {"project": "alpha_shop", "environment": "prod"}, "&quot;Target&quot;"),
                 ("project-target", {"project": "alpha_shop", "environment": "prod", "operation": "remove"}, "no target of its own"),
                 ("project-target", {"project": "beta_docker", "environment": "stage", "operation": "remove"}, "no shared target.env"),
                 ("project-target", {"project": "alpha_shop", "environment": "prod", "operation": "drop"}, "Unknown operation"),
                 ("remove-project", {"name": "../etc"}, "&quot;Project&quot;"),
                 ("install-backups", {"at": "25:00"}, "&quot;Time&quot;"),
                 ("install-backups", {"full_at": "Sunday 04:30"}, "DB full backup day"),
                 ("install-metrics", {"address": "vpn.example"}, "&quot;Address&quot;"),
                 ("install-metrics", {"allow": "0.0.0.0/0"}, "not all addresses"),
                 ("add-backup-key", {"public_key": "-----BEGIN OPENSSH PRIVATE KEY-----", "key_name": "tomas",
                                     "sources": "10.8.0.0/24"}, "one public key"),
                 ("add-backup-key", {"public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq0dB1i0xJm6yJYGQq3o2Wl3wq8l6q1u2f7m8c9d0e1",
                                     "key_name": "tomas", "sources": "10.8.0.0/24", "grants": "shop:prod=root"}, "&quot;Access&quot;"),
                 ("add-backup-key", {"public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq0dB1i0xJm6yJYGQq3o2Wl3wq8l6q1u2f7m8c9d0e1",
                                     "key_name": "tomas", "sources": "10.8.0.0/24", "grants": "shop=full --remove=x"}, "&quot;Access&quot;"),
                 ("update", {"server_ref": "--upload-pack=x"}, "Server OPS ref"),
                 ("update", {"setup_ref": "v1..v2"}, "setup ref"),
                 ("update", {}, "at least one ref"),
                 ("install-runner", {"provider": "gitlab", "dialog": "x"}, "bitbucket or github"),
                 ("pipeline", {"project": "alpha_shop", "pipeline": "deploy-production", "ref": "$(id)"}, "REF"),
                 ("pipeline", {"project": "alpha_shop", "pipeline": "custom-anything"}, "Unknown pipeline"),
                 ("backup-local", {"environment": "prod"}, "only together with a project"),
                 ("backup-local", {"project": "alpha_shop", "environment": "test"}, "STAGE_ENVIRONMENTS"),
                 ("backup-local", {"project": "--full"}, "&quot;Project&quot;"),
                 ("unit", {"unit": "ssh", "operation": "restart"}, "Unknown service"),
                 ("unit", {"unit": "github-runner@../x", "operation": "stop"}, "Unknown service"),
                 ("unit", {"unit": "ui", "operation": "stop"}, "allows only"),
                 ("unit", {"unit": "backup", "operation": "restart"}, "allows only"),
                 ("install-ssh", {"sources": "0.0.0.0/0"}, "not all addresses"),
                 ("install-ssh", {"sources": "10.8.0.0/24 -oX"}, "is not an IP address"),
                 ("install-runner", {"provider": "bitbucket", "tarball": "https://dl.example/r.tar.gz", "sha256": "a" * 64,
                                     "dialog": "x"}, "for a GitHub runner only"),
                 ("install-runner", {"provider": "github", "sha256": "a" * 64, "dialog": "x"}, "only together with an archive"),
                 ("install-runner", {"provider": "github", "tarball": "ftp://dl.example/r.tar.gz", "dialog": "x"}, "Archive"),
                 ("install-runner", {"provider": "github", "tarball": "/tmp/../etc/shadow", "dialog": "x"}, "Archive"),
                 ("install-runner", {"provider": "github", "tarball": "/r.tgz", "sha256": "XYZ", "dialog": "x"}, "SHA-256"),
                 ("no-such-action", {}, "Unknown action"))
        for action, fields, message in cases:
            with self.subTest(action=action, fields=fields):
                status, _, body = self.preview(action, **fields)
                self.assertEqual(status, 400, body)
                self.assertIn(message, body)
        self.assertEqual([call for call in self.sudo_calls() if "server-status" not in call], [])
        self.assertEqual(self.api.requests, [])

    def test_the_runner_dialog_goes_to_stdin_and_is_never_shown_or_logged(self):
        status, _, body = self.preview("install-runner", provider="bitbucket", dialog=DIALOG)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("install-runner"), [f"-n {self.library}/bin/install-runner --check --provider bitbucket"])
        self.assertNotIn(SECRET, body, "the stub echoes its stdin: the UI masks it")
        self.assertIn("--OAuthClientSecret &lt;hidden&gt;", body)
        status, page = self.confirm(body)
        self.assertIn("finished, code 0", page)
        self.assertNotIn(SECRET, page)
        given = (self.stubs / "sudo.stdin").read_text().split("\n----\n")
        self.assertEqual(given[:2], [DIALOG.rstrip("\n")] * 2, "the check and the run both got the whole dialog")
        self.assertNotIn(SECRET, self.everything_written())
        self.assertNotIn(SECRET, self.request("GET", "/logs")[2])

    def test_update_runs_as_the_owner_of_the_admin_clone(self):
        status, _, body = self.preview("update", server_ref="v0.5.0", setup_ref="origin/master")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.sudo_calls("update"),
                         ["-n -H -u admin /home/admin/setup-server/bin/update --check --server-ref v0.5.0 --setup-ref origin/master"])
        (self.library / "install.env").write_text("VERSION=v0.4.0\n")
        self.assertIn("Unknown admin clone", self.preview("update", server_ref="v0.5.0")[2])

    def test_one_action_at_a_time(self):
        (self.stubs / "sleep").write_text("3\n")
        first = self.preview("install-backups", at="02:15")[2]
        second = self.preview("install-metrics", token="new")[2]
        pending = re.search(r'name="pending" value="([^"]+)"', first)[1]
        self.assertEqual(self.request("POST", "/run", {"csrf": self.csrf(), "pending": pending})[0], 303)
        status, _, body = self.request("POST", "/run", {"csrf": self.csrf(),
                                                        "pending": re.search(r'name="pending" value="([^"]+)"', second)[1]})
        self.assertEqual(status, 409, body)
        self.assertIn("Another action is still running", body)
        self.assertEqual(self.sudo_calls("install-metrics"), [f"-n {self.library}/bin/install-metrics --check --new-token"])
        for _ in range(100):  # the first one finishes on its own
            if "finished" in self.log.read_text():
                break
            time.sleep(0.1)
        self.assertIn("finished", self.log.read_text())

    def test_the_files_tab_shows_the_backups_their_files_changes_and_one_file_read_only(self):
        alpha = self.tree.projects / "alpha_shop/app"
        (alpha / "env/common.env").write_text('PROJECT_NAME=alpha\nBACKUP_FILE_PATHS="modules/*/translations/"\n')
        older = files_archive(alpha, "prod", 26 * 3600, {"modules/a/translations/lt.php": b"<?php\n$a = 1;\n$keep = 0;\n",
                                                         "modules/c/translations/gone.php": b"old\n"})
        newest = files_archive(alpha, "prod", 3600, {"modules/a/translations/lt.php": b"<?php\n$a = 2;\n$keep = 0;\n",
                                                     "modules/b/translations/en.php": b"\0\1binary"})
        status, _, body = self.request("GET", "/files?fresh=1")
        self.assertEqual(status, 200, body)
        self.assertIn('href="/files">Files', body)
        self.assertIn("<code>modules/*/translations/</code>", body)
        self.assertIn('href="/files/alpha_shop/prod"', body)
        self.assertNotIn("/files/shop-two/", body, "a project without BACKUP_FILE_PATHS is not listed")
        status, _, body = self.request("GET", "/files/alpha_shop/prod")
        self.assertEqual(status, 200, body)
        self.assertLess(body.index(newest), body.index(older), "newest first")
        self.assertIn('name="files" value="yes"', body)
        self.assertIn("setup-server-backup --files alpha_shop prod", body)
        status, _, body = self.request("GET", f"/files/alpha_shop/prod/{newest}")
        self.assertEqual(status, 200, body)
        self.assertRegex(body, r'lt\.php</a></td>.*?changed')
        self.assertRegex(body, r'en\.php</a></td>.*?new')
        self.assertIn("Gone since the previous backup (1)", body)
        self.assertIn(f"/files/alpha_shop/prod/{older}/view?path=modules/c/translations/gone.php", body)
        filtered = self.request("GET", f"/files/alpha_shop/prod/{newest}?q=EN.php")[2]
        self.assertIn("en.php", filtered)
        self.assertNotIn("lt.php</a>", filtered)
        status, _, body = self.request("GET", f"/files/alpha_shop/prod/{newest}/view?path=modules/a/translations/lt.php")
        self.assertEqual(status, 200, body)
        self.assertIn('<li class="del">-$a = 1;</li>', body)
        self.assertIn('<li class="add">+$a = 2;</li>', body)
        self.assertIn("<li>$keep = 0;</li>", body)
        self.assertIn("/download?path=modules/a/translations/lt.php", body)
        binary = self.request("GET", f"/files/alpha_shop/prod/{newest}/view?path=modules/b/translations/en.php")[2]
        self.assertIn("A binary file", binary)
        self.assertIn("does not have this file", binary)
        status, headers, content = self.request("GET", f"/files/alpha_shop/prod/{newest}/download?path=modules/a/translations/lt.php")
        self.assertEqual((status, content), (200, "<?php\n$a = 2;\n$keep = 0;\n"))
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertIn('attachment; filename="lt.php"', headers["Content-Disposition"])
        for path in (f"/files/alpha_shop/prod/{newest}/view?path=", f"/files/alpha_shop/prod/{newest}/view?path=a%01b"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 400)
        self.assertEqual(self.request("GET", "/files/alpha_shop/demo")[0], 404)
        self.assertEqual(self.request("GET", "/files/alpha_shop/prod/worker-prod-20261009T013000Z.sql.gz")[0], 404)
        self.preview("backup-local", project="alpha_shop", environment="prod", files="yes")
        self.assertEqual(self.sudo_calls("backup-projects")[-1],
                         f"-n {self.library}/bin/backup-projects --check --files alpha_shop prod")
        status, _, body = self.preview("backup-local", project="alpha_shop", full="yes", files="yes")
        self.assertIn("is not a DB backup", body)
        self.preview("install-backups", files_at="02:40")
        self.assertEqual(self.sudo_calls("install-backups")[-1], f"-n {self.library}/bin/install-backups --check --files-at 02:40")

    def test_a_backup_of_an_environment_never_deployed_from_here_is_not_offered_and_refused_in_the_preview(self):
        """alpha_shop's stage is a files target never deployed from here (no env/stage.env, and the environment
        repository has no env/stage.env.example) whose DB settings are stored: its database is backed up (dumped on the
        target), but its files are not offered and their preview is refused with why, before anything runs. A stage
        without stored DB settings is refused for a DB backup too."""
        app = self.tree.projects / "alpha_shop/app"
        (app / "env/common.env").write_text('PROJECT_NAME=alpha\nPROFILE=prestashop\n')
        (self.tree.projects / "alpha_shop/target.stage.env").write_text(
            "DEPLOY_MODE=files\nDEPLOY_SSH=deploy@client.example\nDEPLOY_PATH=/var/www/alpha\n")
        stored = app / ".generated/setup-server/database-stage.json"
        stored.parent.mkdir(parents=True)
        stored.write_text(json.dumps({"DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "3306", "DATABASE_NAME": "alpha",
                                      "DATABASE_USER": "alpha", "DATABASE_PASSWORD": "never-shown"}))
        why = ("alpha_shop has no env/stage.env: it is not deployed to stage from here; its environment repository has no "
               "env/stage.env.example either: the project must add it before its first deploy.")
        body = self.request("GET", "/project/alpha_shop?fresh=1")[2]
        self.assertIn("setup-server-backup [--full] alpha_shop stage", body, "its database is backed up (stored settings)")
        status, _, body = self.request("GET", "/files/alpha_shop/stage")
        self.assertEqual(status, 200, body)
        self.assertIn(f"No files backup: {why}", body)
        self.assertNotIn("setup-server-backup --files alpha_shop stage", body)
        status, _, page = self.preview("backup-local", project="alpha_shop", environment="stage", files="yes")
        self.assertIn(why, page)
        self.assertFalse(self.sudo_calls("backup-projects"), "nothing ran, not even --check")
        self.preview("backup-local", project="alpha_shop", environment="stage")
        self.assertEqual(self.sudo_calls("backup-projects")[-1], f"-n {self.library}/bin/backup-projects --check alpha_shop stage")
        stored.unlink()
        (app / "env/stage.env.example").write_text("DOMAIN=stage.alpha.example\n")
        self.request("GET", "/project/alpha_shop?fresh=1")  # the status is read again (cached for a few seconds)
        status, _, page = self.preview("backup-local", project="alpha_shop", environment="stage", full="yes")
        self.assertIn("alpha_shop has no env/stage.env: it is not deployed to stage from here.", page)
        self.assertNotIn("env.example either", page, "the example exists: only the first deploy is missing")
        # With the example a files backup runs before the first deploy (env/stage.env written for it and removed).
        stored.write_text(json.dumps({"DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "3306", "DATABASE_NAME": "alpha",
                                      "DATABASE_USER": "alpha", "DATABASE_PASSWORD": "never-shown"}))
        status, _, body = self.request("GET", "/files/alpha_shop/stage?fresh=1")
        self.assertIn("setup-server-backup --files alpha_shop stage", body)
        self.assertIn("Not deployed from here yet: env/stage.env is written from its example for the backup", body)
        self.preview("backup-local", project="alpha_shop", environment="stage", files="yes")
        self.assertEqual(self.sudo_calls("backup-projects")[-1],
                         f"-n {self.library}/bin/backup-projects --check --files alpha_shop stage")
        self.preview("backup-local", project="alpha_shop", environment="prod", files="yes")
        self.assertEqual(self.sudo_calls("backup-projects")[-1],
                         f"-n {self.library}/bin/backup-projects --check --files alpha_shop prod")

    def test_backup_forms_pass_the_weekly_time_the_fresh_permission_and_full(self):
        self.preview("install-backups", at="02:15", full_at="Sat 05:00")
        self.assertEqual(self.sudo_calls("install-backups"),
                         [f"-n {self.library}/bin/install-backups --check --at 02:15 --full-at Sat 05:00"])
        key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq0dB1i0xJm6yJYGQq3o2Wl3wq8l6q1u2f7m8c9d0e1 tomas@laptop"
        self.preview("add-backup-key", public_key=key, key_name="tomas", sources="10.8.0.0/24", pull_all="fresh")
        self.assertEqual(self.sudo_calls("add-backup-key")[-1],
                         f"-n {self.library}/bin/add-backup-key --check - --name tomas --from 10.8.0.0/24 --pull-all fresh "
                         "--no-pulls --no-grants")
        self.preview("add-backup-key", public_key=key, key_name="tomas", sources="10.8.0.0/24",
                     grants="shop:prod=phpfpm-readonly, shop:stage=docker", pulls="shop=db", **{"start:pull:prod": "fresh"})
        self.assertEqual(self.sudo_calls("add-backup-key")[-1],
                         f"-n {self.library}/bin/add-backup-key --check - --name tomas --from 10.8.0.0/24 --pull-all none "
                         "--pull alpha_shop:prod=fresh --pull shop:prod=db --pull shop:stage=db --pull shop-two:prod=fresh "
                         "--grant shop:prod=phpfpm-readonly --grant shop:stage=docker")
        status, _, body = self.preview("pipeline", project="shop-two", pipeline="backup-now", branch="master", full="yes")
        self.assertEqual(status, 200, body)
        self.assertIn("&quot;key&quot;: &quot;FULL&quot;,\n      &quot;value&quot;: &quot;yes&quot;", body)
        # Not asked for: no variable, so a project whose backup-now has no FULL keeps working.
        self.assertIn("&quot;variables&quot;: []", self.preview("pipeline", project="shop-two", pipeline="backup-now",
                                                                branch="master")[2])

    def test_nothing_runs_without_the_action_log(self):
        self.log.mkdir()  # a directory where the log should be: it cannot be appended to
        body = self.preview("install-backups")[2]
        self.assertIn("cannot run", body)
        self.assertNotIn('name="pending"', body)

    def test_every_command_line_action_has_its_form(self):
        library = f"-n {self.library}/bin"
        self.preview("backup-local", project="alpha_shop", environment="prod", full="yes")
        self.preview("backup-local")
        self.assertEqual(self.sudo_calls("backup-projects"), [f"{library}/backup-projects --check --full alpha_shop prod",
                                                               f"{library}/backup-projects --check"])
        status, _, body = self.preview("unit", unit="runner", operation="restart")
        self.assertEqual(status, 200, body)
        self.assertIn("A running pipeline step would be cut off", body, "what can go wrong is shown above Run")
        self.preview("unit", unit="github-runner@bigsant", operation="stop")
        self.preview("unit", unit="backup", operation="start")
        self.preview("unit", unit="backup-files", operation="start")
        self.assertEqual(self.sudo_calls("server-unit"), [f"{library}/server-unit --check restart runner",
                                                          f"{library}/server-unit --check stop github-runner@bigsant",
                                                          f"{library}/server-unit --check start backup",
                                                          f"{library}/server-unit --check start backup-files"])
        self.preview("install-ssh", sources="10.8.0.0/24, 10.9.0.0/24")
        self.preview("install-ssh")
        self.assertEqual(self.sudo_calls("install-ssh"), [f"{library}/install-ssh --check --from 10.8.0.0/24,10.9.0.0/24",
                                                          f"{library}/install-ssh --check"])
        sha = "0123456789abcdef" * 4
        self.preview("install-runner", provider="github", runner_name="worker1", tarball="https://dl.example/actions-runner.tar.gz",
                     sha256=sha, dialog="./config.sh --url https://github.com/BigSant --token ABCDEFGH")
        self.assertEqual(self.sudo_calls("install-runner"),
                         [f"{library}/install-runner --check --provider github --name worker1 "
                          f"--tarball https://dl.example/actions-runner.tar.gz --sha256 {sha}"])
        self.preview("move-bitbucket-ssh")
        self.assertEqual(self.sudo_calls("move-bitbucket-ssh"), [f"{library}/move-bitbucket-ssh --check"])
        status, page = self.confirm(self.preview("unit", unit="ui", operation="restart")[2])
        self.assertIn("finished, code 0", page)
        self.assertIn(f"stub ran: {self.library}/bin/server-unit restart ui", page)

    def test_the_overview_and_the_project_offer_the_controls_and_read_only_views(self):
        overview, runners = self.request("GET", "/")[2], self.request("GET", "/runners")[2]
        for unit, operation, page in (("runner", "restart", runners), ("github-runner@bigsant", "stop", runners),
                                      ("backup", "start", overview)):
            with self.subTest(unit=unit):
                self.assertRegex(page, rf'name="unit" value="{re.escape(unit)}"><input type="hidden" name="operation" '
                                       rf'value="{operation}">')
        self.assertNotIn('name="unit" value="github-runner@bigsant"', overview, "the runners have their own page")
        self.assertNotIn('name="unit" value="ui"', overview, "no controls for a unit that is not installed")
        self.assertNotIn('name="unit" value="metrics"', overview)
        self.assertIn('value="github-runner@bigsant"', self.request("GET", "/actions")[2])
        self.assert_board_cells_labelled(overview)
        self.assertIn('<td class="envcell" data-label="Stage"><div class="env-list"><div class="env-item"><span class="envline"><span class="lamp bad">', overview,
                      "beta_docker's stage has no backup")
        project = self.request("GET", "/project/alpha_shop")[2]
        self.assert_board_cells_labelled(project)
        self.assertIn('<td data-label="Container">alpha-prod-cron</td>', project)
        self.assertIn("All backups (3)", project)
        self.assertIn("/project/alpha_shop/logs?env=prod&amp;container=alpha-prod-cron", project)
        self.assertIn('name="action" value="backup-local"', project)
        status, _, logs = self.request("GET", "/project/alpha_shop/logs?env=prod&container=alpha-prod-cron&lines=500")
        self.assertEqual(status, 200, logs)
        self.assertIn("second line of alpha-prod-cron", logs)
        self.assertIn(f"-n {self.library}/bin/server-status --container-logs alpha_shop prod alpha-prod-cron 500",
                      self.sudo_calls())
        self.assertIn("is not a container of", self.request("GET", "/project/alpha_shop/logs?env=prod&container=other-prod-web")[2])
        for query in ("env=Dev&container=x", "env=prod&container=-f", "env=prod&container=x&lines=10", "env=prod"):
            with self.subTest(query=query):
                self.assertEqual(self.request("GET", f"/project/alpha_shop/logs?{query}")[0], 400)
        status, _, metrics = self.request("GET", "/worker-metrics")
        self.assertEqual(status, 200, metrics)
        self.assertIn("setup_worker_backup_size_bytes{project=&quot;alpha&quot;} 4096", metrics)
        self.assertIn("missing", metrics, "the runner group is not up")

    def test_a_remote_on_the_new_bitbucket_ssh_host_keeps_its_pipelines(self):
        self.origin(self.tree.projects / "alpha_shop/app", "git@ssh.bitbucket.org:example-team/alpha_shop.git")
        page = self.request("GET", "/project/alpha_shop?fresh=1")[2]
        self.assertIn("Deploy to prod", page)
        self.assertIn("pipelines/results/41", page)
        web_ui = load_web_ui()
        for url in ("git@ssh.bitbucket.org:ws/shop.git", "ssh://git@ssh.bitbucket.org/ws/shop.git", "git@bitbucket.org:ws/shop.git"):
            self.assertEqual(web_ui.bitbucket_repository(url), ("ws", "shop"), url)

    def instructions(self, **choice):
        status, _, body = self.request("GET", "/instructions?" + urlencode(choice))
        self.assertEqual(status, 200, body)
        return body

    def test_the_instructions_follow_the_chosen_os_panel_environment_and_certificate(self):
        default = self.instructions()
        for text in ("Ubuntu 22.04 / 24.04", "apt-get install -y rsync", "download.docker.com/linux/ubuntu", "The domain in DirectAdmin",
                     "Custom HTTPD Configurations", "ProxyPass / http://127.0.0.1:8081/", "LOCALHOST_PORT_SSL=8082",
                     "PMA_ALLOWED_IPS=&quot;OFFICE_IP&quot;", "Deployments → <code>Production</code>", " steps",
                     "Which OS and architecture", ". /etc/os-release &amp;&amp; echo", "uname -m",
                     "CSF firewall (DirectAdmin)", "csf -a WORKER_IP &quot;Server OPS worker&quot;",
                     "systemctl is-active --quiet docker &amp;&amp; systemctl restart docker", "dd if=/dev/zero of=/swapfile",
                     "Access to the repos", "sudo -u setup -H git ls-remote ENV_REPO_URL HEAD",
                     "Workspace runners → Add runner", "sudo bin/install-runner --check",
                     "make deploy-variables ENV=prod names=1", "str_replace(&quot;%%&quot;, &quot;%&quot;",
                     "ENV_REPO_URL [CODE_REPO_URL]", "ServerAlias *.DOMAIN"):
            with self.subTest(text=text):
                self.assertIn(text, default)
        self.assertNotRegex(default, r"\nALLOWED_IPS=", "prod: per-tool lists, not the site-wide one")
        for text in ("certbot", "firewall-cmd", "SELinux", "Reachable over the VPN only"):
            with self.subTest(absent=text):
                self.assertNotIn(text, default)
        self.assertIn("Could not read the worker's key", default)
        centos = self.instructions(os="centos", panel="none", env="stage", ssl="letsencrypt", host="shop.example.lt",
                                   user="shop", path="/home/shop/site", domain="shop.example.lt", worker="10.8.0.14")
        for text in ("This OS is untested in setup", "dnf install -y rsync", "firewall-cmd --permanent --add-rich-rule",
                     'source address=&quot;10.8.0.14&quot;', "SELinux", "useradd -m -s /bin/bash shop",
                     "dnf install -y epel-release &amp;&amp; dnf install -y certbot",
                     "certbot certonly --standalone -d shop.example.lt",
                     "/etc/letsencrypt/live/shop.example.lt/privkey.pem /home/shop/site/data/stage/ssl/domain.key",
                     "LOCALHOST_PORT=80", "LOCALHOST_PORT_SSL=443", "\nALLOWED_IPS=&quot;OFFICE_IP&quot;", "Deployments → <code>Staging</code>",
                     "DATABASE_BUFFER_POOL=512M\nDATABASE_CPUS=…", "shop.example.lt   A  TARGET_IP",
                     "--target stage=ssh://shop@shop.example.lt/home/shop/site",
                     "/projects/new?target=stage%3Dssh%3A%2F%2Fshop%40shop.example.lt%2Fhome%2Fshop%2Fsite#form-add-project"):
            with self.subTest(text=text):
                self.assertIn(text, centos)
        self.assertNotIn("Custom HTTPD", centos)
        vpn = self.instructions(panel="none", ssl="none", vpn_address="10.8.0.14", public_address="192.0.2.1")
        for text in ("Reachable over the VPN only", "PUBLISH_ADDRESS=10.8.0.14", "HTTP_FORCE_HTTPS=off"):
            self.assertIn(text, vpn)
        self.assertNotIn("CSF firewall", vpn, "CSF is a DirectAdmin server's firewall")
        self.assertNotIn("certbot", vpn)
        self.assertNotIn("192.0.2.1", vpn.split('class="steps"')[1], "a field this choice does not ask for is ignored")
        self.assertNotIn("Open the form", vpn, "no form link without the server, user and path")

    def test_the_form_asks_only_for_what_the_choice_needs(self):
        body = self.instructions(host="shop.example.lt", domain="shop.example.lt", da_user="shopda", address="ignored", worker="10.8.0.14")
        steps = body.split('class="steps"')[1]
        self.assertIn("sudo -u shopda -H mkdir -p /home/shopda/docker/prod", steps,
                      "with DirectAdmin the directory comes from its user and the environment")
        self.assertIn("--target prod=ssh://shopda@shop.example.lt/home/shopda/docker/prod", steps)
        self.assertIn("*.shop.example.lt   A  TARGET_IP", steps, "DNS: the site and its tools by one wildcard")
        self.assertNotIn("DATABASE_BUFFER_POOL", steps, "prod keeps setup's buffer pool")
        self.assertIn("Open the form with this target", steps)
        self.assertIn("PUBLISH_ADDRESS=127.0.0.1", steps)
        css = self.request("GET", "/ui.css")[2]
        self.assertIn('.guide-form:has(select[name="panel"] option[value="none"]:checked) .field-da_user', css)
        self.assertIn('.guide-form:has(select[name="panel"] option[value="directadmin"]:checked) .field-user', css)
        self.assertIn(':has(select[name="ssl"] option[value="letsencrypt"]:checked) .field-port', css)
        self.assertIn('<details class="more">', body, "the optional overrides stay folded while empty")
        self.assertIn('<details class="more" open>', self.instructions(path="/srv/shop"))
        public = self.instructions(panel="none", ssl="letsencrypt", port="8081").split('class="steps"')[1]
        self.assertIn("LOCALHOST_PORT=80", public, "a public site without a panel takes 80/443, whatever the port field says")
        self.assertIn("Invalid value in the field &quot;Project port&quot;", self.instructions(port="70000"))
        ported = self.instructions(panel="none", ssl="letsencrypt", host="192.0.2.10", domain="shop.example",
                                   ssh_port="2022").split('class="steps"')[1]
        for text in ("to any port 2022", "--target prod=ssh://deploy@192.0.2.10:2022/home/deploy/docker/prod",
                     "ssh-keygen -lF [192.0.2.10]:2022", "target=prod%3Dssh%3A%2F%2Fdeploy%40192.0.2.10%3A2022%2F"):
            with self.subTest(text=text):
                self.assertIn(text, ported)
        self.assertIn("Invalid value in the field &quot;SSH port&quot;", self.instructions(ssh_port="70000"))
        web_ui = load_web_ui()
        self.assertTrue(web_ui.TARGET.fullmatch("stage=files:ssh://deploy@192.0.2.10:2022/home/deploy/www"))
        self.assertFalse(web_ui.TARGET.fullmatch("stage=ssh://deploy@192.0.2.10:/home/deploy/www"))

    def test_the_example_walks_through_adding_a_project(self):
        self.assertIn('href="/instructions/example"', self.instructions())
        status, _, body = self.request("GET", "/instructions/example")
        self.assertEqual(status, 200, body)
        self.assertIn('class="btn on" href="/instructions"', body, "the example belongs to the instructions section")
        for text in ("bin/update --check --server-ref origin/master --setup-ref vX.Y.Z", "df -h /home",
                     "usermod -aG docker shopuser", "sudo -u shopuser -H mkdir -p /home/shopuser/docker/stage /home/shopuser/docker/prod",
                     "Access keys", "Host key verification failed", "ssh-keyscan -t ed25519 server.example.lt",
                     "--target stage=ssh://shopuser@server.example.lt/home/shopuser/docker/stage",
                     "git@ssh.bitbucket.org:company/shop_docker.git git@ssh.bitbucket.org:company/shop.git",
                     "Alias /shop /var/www/html", "ProxyPass /shop/ http://127.0.0.1:3045/shop/",
                     "sudo bin/remove-project --check shop_docker", "Which OS and architecture",
                     "Swap and CSF", "*.server.example.lt   A  SERVER_IP", "Workspace runners → Add runner",
                     "19 steps"):
            with self.subTest(text=text):
                self.assertIn(text, body)
        self.assertIn(f"{self.tree.root}/.ssh/id_ed25519.pub", body, "the worker's own root, not a fixed path")
        self.assertNotIn("{root}", body)

    def test_the_instructions_refuse_bad_values_and_show_the_workers_key(self):
        ssh = self.tree.root / ".ssh"
        ssh.mkdir()
        (ssh / "id_ed25519.pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKey setup@worker1\n")
        body = self.instructions(os="windows", panel="none", ssl="none", host="x;rm -rf /", user="Root User",
                                 path="/home/shop/app", port="80; id")
        for text in ("Invalid choice", "field &quot;Server&quot;", "field &quot;SSH user&quot;", "cannot end in /app",
                     "field &quot;Project port&quot;"):
            with self.subTest(text=text):
                self.assertIn(text, body)
        self.assertNotIn("rm -rf", body.split("Invalid value", 1)[0] + body.split("</ol>")[0].split('class="steps"')[-1])
        self.assertIn("echo &#x27;ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKey setup@worker1&#x27; &gt;&gt; ~deploy/.ssh/authorized_keys", body)
        self.assertNotIn("Could not read the worker", body)
        prefilled = self.request("GET", "/projects/new?target=" + urlencode({"": "prod=ssh://shop@shop.example.lt/home/shop/site"})[1:])[2]
        self.assertIn('name="target_prod" value="ssh://shop@shop.example.lt/home/shop/site"', prefilled, "the prod field")
        self.assertIn(">demo=local:/srv/demo</textarea>", self.request("GET", "/projects/new?target=demo%3Dlocal%3A%2Fsrv%2Fdemo")[2])
        refused = self.request("GET", "/projects/new?target=" + urlencode({"": "prod=ssh://u@h/p -oProxyCommand=x"})[1:])[2]
        self.assertNotIn("ProxyCommand", refused)
        status, headers, _ = self.request("GET", "/actions?target=local")
        self.assertEqual((status, headers.get("Location")), (303, "/projects/new?target=local#form-add-project"),
                         "the old link of the form leads to where it is now")

    # --- Bitbucket -------------------------------------------------------------------------------
    def test_a_stage_class_environment_gets_its_deploy_its_grants_and_a_bulk_row(self):
        alpha = self.tree.projects / "alpha_shop/app"
        (alpha / "env/common.env").write_text('PROJECT_NAME=alpha\nSTAGE_ENVIRONMENTS="demo"\n')
        self.write_keys()
        project = self.request("GET", "/project/alpha_shop?fresh=1")[2]
        self.assertIn('name="pipeline" value="deploy-demo"', project, "listed: offered before its first deploy")
        self.assertIn("Deploy to demo", project)
        status, _, body = self.preview("pipeline", project="alpha_shop", pipeline="deploy-demo", ref="feature/x")
        self.assertEqual(status, 200, body)
        self.assertIn("&quot;pattern&quot;: &quot;deploy-demo&quot;", body)
        self.assertIn("&quot;key&quot;: &quot;REF&quot;,\n      &quot;value&quot;: &quot;feature/x&quot;", body)
        self.assertEqual(self.preview("pipeline", project="alpha_shop", pipeline="deploy-qa")[0], 400, "not listed")
        key = self.request("GET", "/access/tomas")[2]
        self.assertIn('name="grant:alpha_shop:demo"', key)
        self.assertIn('name="scope" value="other"', key)
        self.preview("key-bulk", key_name="tomas", scope="other", level="docker", only="all")
        self.assertEqual(self.sudo_calls("add-backup-key")[-1],
                         f"-n {self.library}/bin/add-backup-key --check --name tomas --pull-all none --pull alpha_shop:prod=db "
                         "--grant alpha_shop:demo=docker --grant alpha_shop:prod=full --grant beta_docker:stage=docker")
        self.preview("add-backup-key", key_name="tomas", merge="yes", grants="shop-two:demo=phpfpm")
        self.assertIn("--grant shop-two:demo=phpfpm", self.sudo_calls("add-backup-key")[-1])
        # Listed but never deployed from here (no env/demo.env): no backup to make yet, and the preview says why.
        status, _, body = self.preview("backup-local", project="alpha_shop", environment="demo")
        self.assertEqual(status, 400, body)
        self.assertIn("alpha_shop has no env/demo.env: it is not deployed to demo from here", body)
        (alpha / "env/demo.env").write_text("DOMAIN=demo.alpha.example\n")
        self.request("GET", "/project/alpha_shop?fresh=1")
        self.assertEqual(self.preview("backup-local", project="alpha_shop", environment="demo")[0], 200)

    def test_a_deploy_starts_the_custom_pipeline_with_its_variables_and_the_projects_token(self):
        status, _, body = self.preview("pipeline", project="alpha_shop", pipeline="deploy-production",
                                       ref="v1.2.0", images="yes", backup="yes")
        self.assertEqual(status, 200, body)
        self.assertIn("BITBUCKET_ACCESS_TOKEN_ALPHA_SHOP", body)
        posted = [request for request in self.api.requests if request[0] == "POST"]
        self.assertEqual(posted, [], "the preview sends nothing")
        status, page = self.confirm(body)
        self.assertEqual(status, 200, page)
        method, path, headers, sent = [request for request in self.api.requests if request[0] == "POST"][0]
        self.assertEqual(path, "/2.0/repositories/example-team/alpha_shop/pipelines/")
        self.assertEqual(headers["Authorization"], f"Bearer {PROJECT_TOKEN}")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(sent, {"target": {"type": "pipeline_ref_target", "ref_type": "branch", "ref_name": "main",
                                           "selector": {"type": "custom", "pattern": "deploy-production"}},
                                "variables": [{"key": "REF", "value": "v1.2.0"}, {"key": "IMAGES", "value": "yes"},
                                              {"key": "BACKUP", "value": "yes"}]})
        self.assertIn("https://bitbucket.org/example-team/alpha_shop/pipelines/results/42", page)
        self.assertRegex(self.log.read_text(), r"pipeline alpha_shop: POST /repositories/example-team/alpha_shop/pipelines/ "
                                               r"deploy-production branch=main REF=v1\.2\.0 IMAGES=yes BACKUP=yes "
                                               r"\(token BITBUCKET_ACCESS_TOKEN_ALPHA_SHOP\) -> HTTP 201 #42")
        self.assertNotIn("CACHE", json.dumps(sent), "without the box the project's cache script decides")
        self.assertNotIn("ROLLBACK", json.dumps(sent), "sent only when asked for")
        status, _, body = self.preview("pipeline", project="alpha_shop", pipeline="deploy-production",
                                       ref="v1.2.0", cache="yes")
        self.assertEqual(status, 200, body)
        self.confirm(body)
        sent = [request for request in self.api.requests if request[0] == "POST"][-1][3]
        self.assertEqual(sent["variables"][-1], {"key": "CACHE", "value": "yes"}, "the box asks for a clear")
        written = self.everything_written() + body + page
        self.assertNotIn(PROJECT_TOKEN, written)
        self.assertNotIn(GENERAL_TOKEN, written)

    def write_pipelines(self, text):
        (self.tree.projects / "alpha_shop/app/bitbucket-pipelines.yml").write_text(text)

    SETUP_6_PIPELINES = (
        "definitions:\n  steps:\n    - step: &deploy\n        name: Deploy\n        script:\n          - make pipeline-deploy\n"
        "pipelines:\n  custom:\n    deploy-stage:\n      - variables: &variables\n        - name: REF\n"
        "        - name: IMAGES\n        - name: CRON\n        - name: BACKUP\n        - name: CACHE\n"
        "        - name: MEDIA_VERSION\n      - step:\n          <<: *deploy\n    deploy-production:\n"
        "      - variables: *variables\n    rollback-stage:\n      - variables: &rollback-variables\n"
        "        - name: REF\n        - name: IMAGES\n    rollback-production:\n      - variables: *rollback-variables\n")

    def test_setup_6_pipelines_get_rollback_forms_and_project_variables(self):
        self.write_pipelines(self.SETUP_6_PIPELINES)
        project = self.request("GET", "/project/alpha_shop?fresh=1")[2]
        self.assertIn('name="pipeline" value="rollback-stage"', project)
        self.assertIn('name="pipeline" value="rollback-production"', project)
        self.assertNotIn('name="rollback"', project, "no ROLLBACK box: the rollback is a pipeline")
        self.assertIn("CACHE=yes – for the project", project)
        self.assertIn("Declared: CACHE, MEDIA_VERSION.", project)
        status, _, body = self.preview("pipeline", project="alpha_shop", pipeline="rollback-production", ref="abc1234",
                                       images="yes")
        self.assertEqual(status, 200, body)
        self.assertIn("Roll back PROD", body)
        self.confirm(body)
        sent = [request for request in self.api.requests if request[0] == "POST"][-1][3]
        self.assertEqual(sent["target"]["selector"]["pattern"], "rollback-production")
        self.assertEqual(sent["variables"], [{"key": "REF", "value": "abc1234"}, {"key": "IMAGES", "value": "yes"}])
        status, _, body = self.preview("pipeline", project="alpha_shop", pipeline="deploy-stage", cache="yes",
                                       variables="MEDIA_VERSION=yes\n")
        self.assertEqual(status, 200, body)
        self.confirm(body)
        sent = [request for request in self.api.requests if request[0] == "POST"][-1][3]
        self.assertEqual(sent["variables"][-2:], [{"key": "CACHE", "value": "yes"}, {"key": "MEDIA_VERSION", "value": "yes"}])
        for variables, why in (("OTHER=1", "not declared"), ("REF=v1", "setup's own"), ("DEPLOY_ENV=x", "reserved prefix"),
                               ("lower=1", "not a name"), ("MEDIA_VERSION=" + "x" * 1025, "too long")):
            with self.subTest(why=why):
                self.assertEqual(self.preview("pipeline", project="alpha_shop", pipeline="deploy-stage",
                                              variables=variables)[0], 400)
        status, _, body = self.preview("pipeline", project="alpha_shop", pipeline="deploy-stage", rollback="yes")
        self.assertEqual(status, 400)
        self.assertIn("use &quot;Roll back&quot;", body)

    def test_setup_5_pipelines_keep_rollback_on_the_deploy(self):
        self.write_pipelines("pipelines:\n  custom:\n    deploy-stage:\n      - variables: &variables\n        - name: REF\n"
                             "        - name: IMAGES\n        - name: ROLLBACK\n        - name: BACKUP\n"
                             "    deploy-production:\n      - variables: *variables\n")
        project = self.request("GET", "/project/alpha_shop?fresh=1")[2]
        self.assertNotIn('value="rollback-stage"', project)
        self.assertIn('name="rollback"', project)
        self.assertNotIn('name="cache"', project, "the project declares no CACHE")
        self.assertEqual(self.preview("pipeline", project="alpha_shop", pipeline="rollback-stage")[0], 400)
        status, _, body = self.preview("pipeline", project="alpha_shop", pipeline="deploy-stage", rollback="yes")
        self.assertEqual(status, 200, body)
        self.confirm(body)
        sent = [request for request in self.api.requests if request[0] == "POST"][-1][3]
        self.assertIn({"key": "ROLLBACK", "value": "yes"}, sent["variables"])

    def test_without_a_pipelines_file_both_ways_are_offered(self):
        project = self.request("GET", "/project/alpha_shop?fresh=1")[2]
        self.assertIn('value="rollback-stage"', project)
        self.assertIn('name="rollback"', project)
        self.assertIn("Only for setup 6 pipelines", project)

    def test_backup_now_uses_the_general_token_and_a_redirect_is_not_followed(self):
        status, _, body = self.preview("pipeline", project="shop-two", pipeline="backup-now", branch="master")
        self.assertEqual(status, 200, body)
        self.assertIn("token: BITBUCKET_ACCESS_TOKEN</p>", body)
        status, page = self.confirm(body)
        self.assertEqual(status, 502, page)
        self.assertIn("HTTP 302", page)
        posted = [request for request in self.api.requests if request[0] == "POST"]
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0][2]["Authorization"], f"Bearer {GENERAL_TOKEN}")
        self.assertEqual(posted[0][3]["variables"], [])
        self.assertEqual(posted[0][3]["target"]["selector"]["pattern"], "backup-now")
        self.assertFalse([request for request in self.api.requests if request[1].startswith("/elsewhere")],
                         "the token never follows a redirect")
        self.assertNotIn(GENERAL_TOKEN, self.everything_written() + page)

    def test_the_last_runs_are_read_with_the_token_and_github_projects_have_no_triggers(self):
        status, _, page = self.request("GET", "/project/alpha_shop")
        self.assertIn("pipelines/results/41", page)
        listed = [request for request in self.api.requests if request[0] == "GET"]
        self.assertIn(("/2.0/repositories/example-team/alpha_shop/pipelines/?sort=-created_on&pagelen=10",
                       f"Bearer {PROJECT_TOKEN}"), [(request[1], request[2]["Authorization"]) for request in listed])
        status, _, body = self.preview("pipeline", project="beta_docker", pipeline="deploy-stage")
        self.assertEqual(status, 400)
        self.assertIn("GitHub is not supported yet", body)


if __name__ == "__main__":
    import unittest
    unittest.main()


class HermeticStateTest(unittest.TestCase):
    """No test reads or writes the installed UI's state, library or worker tree (bin/update's health check)."""

    def test_an_in_process_ui_keeps_every_path_in_its_own_tree(self):
        with patch.dict(os.environ, {"STATE_DIRECTORY": "/var/lib/setup-server-ui", "SETUP_SERVER_ROOT": "/srv/setup-server",
                                     "SETUP_SERVER_LIBRARY": "/usr/local/lib/setup-server"}):
            web_ui = load_web_ui()
        paths = {"STATE": web_ui.STATE, "JOBS": web_ui.JOBS, "ACTIONS_LOG": web_ui.ACTIONS_LOG, "ROOT": web_ui.ROOT,
                 "LIBRARY": web_ui.LIBRARY, "DEPLOY_JOURNAL": web_ui.DEPLOY_JOURNAL.path}
        for name, path in paths.items():
            with self.subTest(name=name):
                self.assertTrue(Path(path).is_relative_to(HERMETIC), f"{name} = {path}")
                self.assertFalse(touches_installed(path))

    def test_touching_the_installed_state_fails_the_test(self):
        for path in ("/var/lib/setup-server-ui/jobs", "/srv/setup-server/ui-actions.log"):
            with self.subTest(path=path), self.assertRaisesRegex(AssertionError, "touched the installed server"):
                open(path)
        for check in (os.path.exists, os.path.isdir, lambda path: Path(path).is_dir(), os.stat, os.lstat):
            with self.subTest(check=check), self.assertRaisesRegex(AssertionError, "touched the installed server"):
                check("/var/lib/setup-server-ui/jobs")
        self.assertFalse(touches_installed("/var/lib/setup-server-ui-other"))

    def test_every_test_module_imports_the_guard_first(self):
        """The guard holds for a module run alone (cd tests; python3 -m unittest test_x) only when it imports it first."""
        for path in sorted(Path(__file__).resolve().parent.glob("test_*.py")):
            imports = [line for line in path.read_text().splitlines() if re.match(r"(import |from )\S", line)]
            with self.subTest(module=path.name):
                self.assertTrue(imports and imports[0].startswith("import hermetic"), imports[:1])

    def test_an_unreadable_jobs_directory_is_logged_not_a_crashed_page(self):
        web_ui = load_web_ui()
        locked = HERMETIC / "locked"
        (locked / "state/jobs").mkdir(parents=True, exist_ok=True)
        web_ui.JOBS = locked / "state/jobs"
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        if os.access(locked, os.R_OK):  # root reads anything: nothing to show then
            self.skipTest("this account reads every directory")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertEqual(web_ui.jobs(), [])
            self.assertIsNone(web_ui.running_job())
        self.assertIn("cannot read the jobs", errors.getvalue())
        with self.assertRaises(PermissionError, msg="no job starts beside one that cannot be seen"):
            web_ui.start_job(None, "20261127T000000Z-abcdef", "admin", "127.0.0.1")

    def test_only_administrators_see_the_test_environments_on_a_new_install(self):
        web_ui = load_web_ui()
        self.assertEqual(web_ui.DEFAULT_GROUPS["administrators"]["sections"]["testenv"], "manage")
        for group in ("operators", "viewers"):
            self.assertNotIn("testenv", web_ui.DEFAULT_GROUPS[group]["sections"], group)

