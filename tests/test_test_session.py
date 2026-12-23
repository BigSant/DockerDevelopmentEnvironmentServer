"""bin/test-session: the trust model (host code from a trusted commit, the caller's specs only as files), the tag rule,
patches as git apply sees them, the report digest, the root interface, the gates, cancel and timeouts, the session
lifecycle (reconcile, a real systemd unit), the results and the tombstones of client_run_id.

In-process over a temporary worker tree (every path of the module points there; nothing of an installed server is
read) with real git repositories and a fake docker; make is replaced where a test says so. What needs Docker and the
Playwright image (a session's make test-prepare, a real browser) is tests/fixtures/test_session_e2e.py, run on a
machine with Docker (README: Test environments).
"""

import hermetic  # noqa: F401  first: no test touches the installed server (tests/hermetic.py)
import contextlib
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests/fixtures"))
import test_session_project as fixture  # noqa: E402

UUID = "0f8fad5b-d9cb-469f-a165-70867728950e"
FAKE_DOCKER = r'''#!/bin/sh
# The tests' docker: every call logged; answers from files next to the log.
here=$(dirname "$0")
printf '%s\n' "$*" >> "$here/docker.log"
[ -z "$DOCKER_HOST" ] || printf '%s %s\n' "$DOCKER_HOST" "$*" >> "$here/docker.hosts"
case "$1 $2" in
  "info --format") case "$*" in *"{{.ID}}"*) echo "FAKE:DAEMON:ID";; *) cat "$here/root.txt";; esac;;
  "version --format") cat "$here/version.txt" 2>/dev/null || echo 29.0.0;;
  "network ls") cat "$here/networks.txt" 2>/dev/null || echo net1;;
  "volume ls") cat "$here/volumes.txt" 2>/dev/null || true;;
  "ps -aq")
    # A Compose project's containers (label filter): stack.ids.
    case "$*" in *label=com.docker.compose.project=*) cat "$here/stack.ids" 2>/dev/null; exit 0;; esac
    # containers.txt: the names this fake daemon has; a name filter answers the one it names.
    name=$(printf '%s' "$*" | sed -n 's/.*name=^\([^$]*\)\$.*/\1/p')
    [ -n "$name" ] && grep -x -- "$name" "$here/containers.txt" 2>/dev/null
    exit 0;;
  "rm --force")
    [ -f "$here/rm.fail" ] && exit 1
    for id; do sed -i "/^$id\$/d" "$here/containers.txt" 2>/dev/null; done
    exit 0;;
  "network inspect")
    case "$*" in *".Internal"*) n=$(printf '%s' "$*" | awk '{print $NF}'); cat "$here/internal.$n" 2>/dev/null || echo true; exit 0;; esac
    cat "$here/network.json" 2>/dev/null || echo '[{"Name": "net1", "Internal": true, "Options": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated", "com.docker.network.bridge.gateway_mode_ipv6": "isolated"}, "IPAM": {"Config": [{"Subnet": "10.0.0.0/24"}]}}]';;
  "ps -a") cat "$here/ps.txt" 2>/dev/null;;
  "image ls") cat "$here/images.txt" 2>/dev/null; exit 0;;
  "image inspect") cat "$here/image.tags" 2>/dev/null || true;;
  "image rm")
    [ -f "$here/image-rm.fail" ] && exit 1
    grep -vxF -- "$3" "$here/images.txt" > "$here/images.new" 2>/dev/null; mv "$here/images.new" "$here/images.txt" 2>/dev/null
    exit 0;;
  "builder prune") echo "Total:	1.2GB";;
  "stats --no-stream") cat "$here/stats.txt" 2>/dev/null; exit 0;;
  "inspect --format") cat "$here/stack.inspect" 2>/dev/null; exit 0;;
  "logs --tail") cat "$here/proxy.log" 2>/dev/null; exit 0;;
  "logs --timestamps") cat "$here/fpm.log" 2>/dev/null; exit 0;;
  "exec "*) cat "$here/shop.log" 2>/dev/null; exit 0;;
  "run --rm")
    # A throwaway root container that empties a directory (find /target -mindepth 1 -delete): as root would.
    case "$*" in *"--entrypoint find"*)
      source=$(printf '%s' "$*" | sed -n 's/.*--volume \([^ ]*\):\/target .*/\1/p')
      [ -z "$source" ] || { chmod -R u+w "$source"; find "$source" -mindepth 1 -delete; };;
    esac
    exit 0;;
  "events --filter") cat "$here/events.oom" 2>/dev/null; exit 0;;
  "compose -p")
    case "$*" in *" images --quiet") cat "$here/compose.images" 2>/dev/null || true; exit 0;; esac
    case "$*" in *" down "*) exit "$(cat "$here/down.exit" 2>/dev/null || echo 0)";; esac;;
esac
exit 0
'''


def load(root):
    loader = importlib.machinery.SourceFileLoader("test_session", str(ROOT / "bin/test-session"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("test_session", loader))
    with patch.dict(os.environ, {"SETUP_SERVER_ROOT": str(root / "srv"), "SETUP_SERVER_CONFIG": str(root / "etc"),
                                 "SETUP_SERVER_PROC": str(root / "proc"), "SETUP_SERVER_HANDOFF": str(root / "handoff"),
                                 "SETUP_SERVER_PATH": f"{root / 'fakebin'}:{os.environ['PATH']}",
                                 "SETUP_SERVER_REMOTE_PATH": f"{root / 'remotebin'}:{os.environ['PATH']}"}):
        loader.exec_module(module)
    return module


def git(directory, *arguments):
    return subprocess.run(["git", "-C", str(directory), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments],
                          check=True, capture_output=True, text=True).stdout.strip()


SPEC = "import { test } from '@playwright/test';\ntest('home', async () => {});\n"


def budget(directory, target, memory=3000, cpus=6):
    """What setup's test-init writes from the rendered model (tests replace make)."""
    if target == "test-init":
        (directory / ".generated/test").mkdir(parents=True, exist_ok=True)
        (directory / ".generated/test/session-budget.json").write_text(
            json.dumps({"memory_mb": memory, "cpus": cpus, "services": ["php-fpm"]}))


class Base(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ("srv/projects", "etc", "proc", "handoff/prod", "handoff/stage", "fakebin", "dockerroot"):
            (self.root / name).mkdir(parents=True)
        (self.root / "proc/meminfo").write_text("MemTotal: 16000000 kB\nMemAvailable: 9000000 kB\n")
        # This machine's tests share it knowingly (the host_separation gate has its own test).
        self.config("")
        (self.root / "proc/locks").write_text("")
        docker = self.root / "fakebin/docker"
        docker.write_text(FAKE_DOCKER)
        docker.chmod(0o755)
        (self.root / "fakebin/root.txt").write_text(f"{self.root / 'dockerroot'}\n")
        # Every gate reads injected values, never this machine's: MemAvailable from proc/meminfo above (also what the fake
        # ssh answers for a remote host), the free disk from SETUP_SERVER_DISK_FREE_MB (fakebin/disk_free_mb remotely).
        environment = patch.dict(os.environ, {"PATH": f"{self.root / 'fakebin'}:{os.environ['PATH']}",
                                              "SETUP_SERVER_DISK_FREE_MB": "100000"})
        environment.start()
        self.addCleanup(environment.stop)
        for name, value in (("cpu_count", 12), ("getloadavg", (0, 0, 0))):
            patcher = patch.object(os, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ts = load(self.root)
        self.assertTrue(str(self.ts.ROOT).startswith(str(self.root)))
        self.detached = []
        for name, value in (("detach", lambda *arguments: self.detached.append(arguments) or 999999999),
                            ("require_setup", lambda *_: None), ("STOP_GRACE", 1), ("RUN_STOP_GRACE", 1),
                            ("worker_scope", lambda command: [])):
            patcher = patch.object(self.ts, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.project, self.work = self.build_root("alpha")

    def config(self, text):
        """$CONFIG/test-sessions.env with text; this machine's tests share the host knowingly (host_separation has
        its own test)."""
        (self.root / "etc/test-sessions.env").write_text("TEST_SESSIONS_SHARE_PRODUCTION_HOST=accept-risk\n" + text)

    def docker_calls(self):
        log = self.root / "fakebin/docker.log"
        return log.read_text().splitlines() if log.exists() else []

    def build_root(self, name):
        """An origin repository, a work clone to push from, and the build root (a clone with origin/HEAD = master)."""
        origin = self.root / "origins" / f"{name}.git"
        work = self.root / "work" / name
        app = work / "app"
        (app / "env").mkdir(parents=True)
        (app / "Makefile").write_text("include $(SETUP_DIRECTORY)/docker/project.mk\n")
        (app / "env/common.env").write_text(f"PROJECT_NAME={name}\n")
        (app / "env/stage.env.example").write_text("DOMAIN=stage.alpha.example www.stage.alpha.example\n")
        (app / "env/prod.env.example").write_text("DOMAIN=alpha.example\n")
        (app / "env/local.env.example").write_text("DOMAIN=alpha.local\n")
        (app / "config/playwright").mkdir(parents=True)
        (app / "config/playwright/playwright.config.cjs").write_text("module.exports = {};\n")
        tests = app / "tests/playwright"
        tests.mkdir(parents=True)
        (tests / "home.spec.ts").write_text(SPEC)
        (tests / "fixme.spec.ts").write_text(fixture.SPECS["fixme.spec.ts"])
        (tests / "package.json").write_text('{"name": "reviewed"}\n')
        (tests / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
        git(work, "init", "-q", "-b", "master")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "init")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
        git(work, "remote", "add", "origin", str(origin))
        git(work, "push", "-q", "origin", "master")
        root = self.ts.PROJECTS / name
        subprocess.run(["git", "clone", "-q", str(origin), str(root)], check=True)
        return root, work

    def push_branch(self, branch, files, links=()):
        git(self.work, "checkout", "-q", "-B", branch, "master")
        for path, text in files.items():
            target = self.work / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        for path, destination in links:
            (self.work / path).symlink_to(destination)
        git(self.work, "add", "-A", "-f")
        git(self.work, "commit", "-q", "-m", branch)
        git(self.work, "push", "-q", "-f", "origin", branch)
        git(self.work, "checkout", "-q", "master")
        git(self.project, "fetch", "-q", "origin")
        return git(self.project, "rev-parse", f"origin/{branch}")

    def refused(self, status, call, *arguments, reason=None, **keywords):
        with self.assertRaises(self.ts.Refusal) as caught:
            call(*arguments, **keywords)
        self.assertEqual(caught.exception.answer["status"], status, caught.exception.answer)
        if reason:
            self.assertEqual(caught.exception.answer.get("reason"), reason, caught.exception.answer)
        return caught.exception.answer

    def options(self, **keywords):
        return type("Options", (), {"project": "alpha", "db": "dataset:dev", "env_ref": None, "shop_ref": None, "ttl": None,
                                    "by": "token:agent", "client_run_id": None, **keywords})()

    def session(self, status="ready", **fields):
        directory = self.ts.SESSIONS / "alpha"
        moment = int(time.time())
        master = git(self.project, "rev-parse", "origin/master")
        data = {"id": "ts-0123456789ab", "project": "alpha", "status": status, "db": "dataset:dev", "created_at": moment,
                "expires_at": moment + 7200, "domain": "alpha.test.local", "env_commit": master, "tests_commit": master,
                "env_ref": "master", "compose_project": "alpha-test", "format": self.ts.SESSION_FORMAT, **fields}
        self.ts.write_json(directory / "session.json", data)
        return data

    def ready_session(self, env_ref=None, **options):
        """A session made by create and its worker for real (git), with make replaced: (session, make calls)."""
        calls = []
        made = self.ts.create(self.options(env_ref=env_ref, **options))[0]

        def fake_make(log, directory, target, *arguments, **keywords):
            budget(directory, target)
            content = self.ts.SESSIONS / "alpha/content"
            calls.append((target, arguments, keywords, sorted(str(path.relative_to(content)) for path in content.rglob("*")
                                                              if path.is_file()) if content.is_dir() else []))
            if target == "test-init":
                with open(directory / "env/test.env", "a") as handle:
                    handle.write("DOMAIN=alpha.test.local\n")
            return 0
        with patch.object(self.ts, "make", fake_make):
            self.ts.create_worker(made["id"])
        return self.ts.find_session(made["id"]), calls


class ShopRevertTest(Base):
    def test_same_probe_fails_without_the_fix_and_passes_with_it(self):
        fix = self.push_branch("fix", {"app/public/feature.txt": "enabled"})
        clone = self.ts.SESSIONS / "alpha/repo"
        dirs = self.ts.clone(self.project, clone, fix, self.root / "log")
        content = self.ts.SESSIONS / "alpha/content"

        def probe(change):
            self.ts.shop_code(self.project, clone, fix, content, self.root / "log", dirs, None, change)
            return (content / "public/feature.txt").is_file()

        self.assertFalse(probe(fix))
        self.assertTrue(probe(None))
        self.assertEqual(git(clone, "rev-parse", "HEAD"), fix)
        self.assertFalse(git(clone, "status", "--porcelain"))

    def test_oversized_change_is_refused_before_export(self):
        fix = self.push_branch("oversized", {"app/public/file": "x" * 2048})
        with patch.object(self.ts, "PATCH_LIMIT", 1024):
            self.refused(413, self.ts.reverted_shop_tree, self.project, fix, fix, "app/public")

    def test_reverse_a_merge_only_in_the_session_and_keep_the_rest_of_the_pinned_version(self):
        code = self.project / "app/public"
        code.mkdir(parents=True, exist_ok=True)
        git(code, "init", "-q", "-b", "master")
        page = code / "page.php"
        page.write_text("before\n" + "untouched\n" * 10)
        (code / "deleted.php").write_text("restore me")
        git(code, "add", "-A")
        git(code, "commit", "-qm", "base")
        git(code, "checkout", "-qb", "fix")
        page.write_text("after\n" + "untouched\n" * 10)
        (code / "added.php").write_text("fix")
        (code / "deleted.php").unlink()
        git(code, "add", "-A")
        git(code, "commit", "-qm", "fix")
        git(code, "checkout", "-q", "master")
        git(code, "merge", "--no-ff", "-qm", "merge", "fix")
        fix = git(code, "rev-parse", "HEAD")
        page.write_text(page.read_text() + "later change\n")
        git(code, "commit", "-qam", "later change")
        base = git(code, "rev-parse", "HEAD")
        content = self.ts.SESSIONS / "alpha/content"
        tree, dropped, _ = self.ts.shop_code(self.project, self.project, base, content, self.root / "log", {}, None, fix)
        self.assertFalse(dropped)
        self.assertEqual((content / "public/page.php").read_text(), page.read_text().replace("after", "before"))
        self.assertFalse((content / "public/added.php").exists())
        self.assertEqual((content / "public/deleted.php").read_text(), "restore me")
        self.assertEqual(git(content / ".code.git", "cat-file", "-t", tree), "tree")
        self.assertEqual(git(code, "rev-parse", "HEAD"), base)
        self.assertFalse(git(code, "status", "--porcelain"))
        self.assertTrue(page.read_text().startswith("after"))
        self.assertFalse(self.ts.git(code, "rev-parse", "-q", "--verify", tree + "^{tree}", check=False))

    def test_mixed_commit_keeps_the_trusted_tree_and_reports_a_comparison_instead_of_a_shop_commit(self):
        fix = self.push_branch("fix", {"app/public/fix.php": "fixed", "app/env/common.env": "IGNORED=1"})
        session, _ = self.ready_session(shop_ref=fix, shop_revert=fix, client_run_id="comparison")
        self.assertEqual(session["status"], "ready", session.get("error"))
        shown = self.ts.public_session(session)
        self.assertEqual((shown["shop_ref"], shown["shop_revert"], shown["shop_commit"]), (fix, fix, None))
        self.assertRegex(shown["shop_tree"], "^[0-9a-f]{40}$")
        root = self.ts.SESSIONS / "alpha"
        self.assertFalse((root / "content/public/fix.php").exists())
        self.assertIn("PROJECT_NAME=alpha", (root / "repo/app/env/common.env").read_text())
        self.assertFalse(git(root / "repo", "diff", "--cached", "--name-only"))
        same, created = self.ts.create(self.options(shop_ref=fix, shop_revert=fix, client_run_id="comparison"))
        self.assertFalse(created)
        self.assertEqual(same["id"], session["id"])
        for overrides in ({}, {"shop_ref": "b" * 40, "shop_revert": fix}, {"shop_ref": fix, "shop_revert": "c" * 40}):
            self.refused(409, self.ts.create, self.options(client_run_id="comparison", **overrides),
                         reason="client_run_id_conflict")
        run, _ = self.ts.start_run({"session": session["id"], "target": "test"}, "agent", True, {})
        for key in ("shop_ref", "shop_revert", "shop_tree", "shop_commit"):
            self.assertEqual(run.get(key), shown[key])
        with patch.object(self.ts, "setup_has", return_value=True), patch.object(
                self.ts, "setup_version", return_value={"commit": "f" * 40}):
            self.assertEqual(self.ts.report_revisions(session, "a" * 40, "b" * 40), [])

    def test_invalid_or_unrelated_changes_never_fall_back_to_the_unmodified_shop(self):
        for ref, fix in ((None, "a" * 40), ("main", "b" * 40), ("a" * 40, "HEAD"), ("a" * 40, "b" * 39), ("a" * 40, "")):
            self.refused(400, self.ts.create, self.options(shop_ref=ref, shop_revert=fix))
        for target in ("stage", "live", "test"):
            self.refused(400, self.ts.start_run, {"target": target, "project": "alpha", "shop_revert": "a" * 40},
                         "agent", True, {})
        plain = self.push_branch("no-shop", {"app/env/example": "x"})
        link = self.push_branch("symlink", {"app/public/page": "page"}, [("app/public/link", "../../env")])
        fix = self.push_branch("one", {"app/public/page.php": "one"})
        other = self.push_branch("two", {"app/public/page.php": "two"})
        git(self.work, "checkout", "-q", "one")
        (self.work / "app/public/page.php").write_text("conflict")
        git(self.work, "commit", "-qam", "same lines")
        git(self.work, "push", "-q", "origin", "one")
        git(self.project, "fetch", "-q", "origin")
        conflict = git(self.project, "rev-parse", "origin/one")
        root = git(self.project, "rev-parse", "origin/master")
        for base, change in ((plain, plain), (link, link), (other, fix), (fix, root), (fix, "f" * 40), (conflict, fix)):
            with self.subTest(base=base, change=change):
                self.refused(400, self.ts.shop_code, self.project, self.project, base, self.ts.SESSIONS / "alpha/content",
                             self.root / "log", {}, None, change)
                self.assertFalse((self.ts.SESSIONS / "alpha/content/public").exists())


class TrustTest(Base):
    """1, 12, 17: the host-side tree is a trusted commit's; a branch's specs are files on it."""

    def test_host_code_comes_only_from_the_deploy_branch_and_a_branch_gives_only_its_specs(self):
        master = git(self.project, "rev-parse", "origin/master")
        evil = self.push_branch("evil", {"app/Makefile": "all:\n\ttouch /tmp/pwned\n", "app/env/common.env": "PROJECT_NAME=evil\n",
                                         "app/tests/playwright/home.spec.ts": "// the branch's spec\n",
                                         "app/tests/playwright/package.json": '{"scripts": {"preinstall": "evil"}}\n',
                                         "app/tests/playwright/.npmrc": "registry=https://evil.example/\n",
                                         "app/tests/playwright/node_modules/ms/index.js": "planted()\n",
                                         "app/config/playwright/playwright.config.cjs": "// branch config\n"},
                                links=[("app/tests/playwright/link.ts", "/etc/passwd")])
        self.assertEqual(self.ts.trusted_commit(self.project, "evil"), (None, None))
        self.assertEqual(self.ts.trusted_commit(self.project), (master, "master"))
        session, calls = self.ready_session(env_ref="evil")
        self.assertEqual((session["status"], session["env_commit"], session["tests_commit"]), ("ready", master, evil), session)
        self.assertEqual(session["compose_project"], f"alpha-{session['id'][3:]}-test",
                         "named after the session (no other stack's), kept for a teardown without the clone")
        repo = self.ts.SESSIONS / "alpha/repo"
        app = repo / "app"
        self.assertEqual((app / "Makefile").read_text(), "include $(SETUP_DIRECTORY)/docker/project.mk\n")
        self.assertEqual((app / "env/common.env").read_text(), "PROJECT_NAME=alpha\n")
        content = self.ts.SESSIONS / "alpha/content"
        # The trusted tree keeps its own specs; the branch's are data directories outside it.
        self.assertEqual((app / "tests/playwright/home.spec.ts").read_text(), SPEC)
        self.assertEqual((content / "tests/home.spec.ts").read_text(), "// the branch's spec\n")
        self.assertEqual((content / "config/playwright.config.cjs").read_text(), "// branch config\n")
        self.assertEqual((content / "tests/package.json").read_text(), '{"name": "reviewed"}\n')
        self.assertFalse((content / "tests/.npmrc").exists(), "the package files are the trusted commit's only")
        self.assertFalse(os.path.lexists(content / "tests/link.ts"), "no symlink is written")
        self.assertEqual(list((content / "tests/node_modules").iterdir()), [], "an empty mount point only")
        self.assertFalse((content / "tests/node_modules/ms").exists())
        local_env = (app / "env/local.env").read_text()
        for line in ("TEST_SESSION=on", f"E2E_TESTS_DIRECTORY={content}/tests", f"TEST_APP_SOURCE={content}/public"):
            self.assertIn(line + "\n", local_env)
            self.assertIn(line + "\n", (app / "env/test.env").read_text())
        test_env = (app / "env/test.env").read_text()
        for line in ("TEST_HOST_ROUTE=off", "CRON_SCHEDULE=off", "PLAYWRIGHT_MEMORY=1024m", "PHP_MEMORY=512m"):
            self.assertIn(line + "\n", test_env)
        self.assertEqual([call[0] for call in calls], ["build", "test-init", "test-prepare", "e2e-install"])
        self.assertEqual(calls[0][3], [], "the images are built before anything of the caller's is written")
        self.config("TEST_TRUSTED_REFS_ALPHA=evil\n")
        self.assertEqual(self.ts.trusted_commit(self.project, "evil"), (evil, "evil"), "the operator's allowlist")

    def framework_submodule(self):
        """The environment repository's app/tests/test-framework as a submodule of its own origin, pinned on master at
        its first commit (a second one exists upstream), the build root with its copy: (pinned, newer)."""
        origin, work = self.root / "origins/tf.git", self.root / "work/tf"
        (work / "runner").mkdir(parents=True)
        (work / "runner/contract.json").write_text('{"contract": "tf-runner/1"}\n')
        git(work, "init", "-q", "-b", "main")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "pinned")
        pinned = git(work, "rev-parse", "HEAD")
        (work / "runner/contract.json").write_text('{"contract": "newer"}\n')
        git(work, "commit", "-q", "-am", "newer")
        newer = git(work, "rev-parse", "HEAD")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        git(work, "push", "-q", str(origin), "main")
        git(self.work, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(origin), "app/tests/test-framework")
        git(self.work / "app/tests/test-framework", "checkout", "-q", pinned)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "framework")
        git(self.work, "push", "-q", "origin", "master")
        git(self.project, "pull", "-q", "origin", "master")
        git(self.project, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")
        return pinned, newer

    def test_spec_refs_fetch_the_requested_tree_without_following_changed_gitlinks(self):
        pinned, _ = self.framework_submodule()
        framework = "app/tests/test-framework"
        origin = git(self.project, "remote", "get-url", "origin")
        git(self.project, "config", "fetch.recurseSubmodules", "on-demand")
        for kind in ("commit", "branch"):
            with self.subTest(kind=kind):
                # The session's framework remote does not have the gitlink in the newer environment tree.
                git(self.work / framework, "commit", "-q", "--allow-empty", "-m", kind)
                revision = git(self.work / framework, "rev-parse", "HEAD")
                git(self.work, "add", framework)
                git(self.work, "commit", "-q", "-m", kind)
                git(self.work, "push", "-q", "origin", "master")
                commit = git(self.work, "rev-parse", "HEAD")
                ref = commit if kind == "commit" else "master"
                self.assertEqual(self.ts.fetch_ref(self.project, ref, origin, self.root / "fetch.log"), (commit, kind))
                self.assertEqual(git(self.project / framework, "rev-parse", "HEAD"), pinned)
                self.assertIsNone(self.ts.peel(self.project / framework, revision))

    def test_the_test_framework_is_the_build_roots_checkout_never_the_callers_gitlink(self):
        pinned, newer = self.framework_submodule()
        # A branch moves the gitlink to the newer framework commit and adds a file: only its specs count.
        git(self.work, "checkout", "-q", "-B", "evil", "master")
        git(self.work / "app/tests/test-framework", "checkout", "-q", newer)
        (self.work / "app/tests/playwright/branch.spec.ts").write_text("// branch\n")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "evil")
        git(self.work, "push", "-q", "-f", "origin", "evil")
        git(self.work, "checkout", "-q", "master")
        git(self.project, "fetch", "-q", "origin")
        session, calls = self.ready_session(env_ref="evil")
        self.assertEqual(session["status"], "ready", session)
        content = self.ts.SESSIONS / "alpha/content"
        self.assertEqual((content / "framework/runner/contract.json").read_text(), '{"contract": "tf-runner/1"}\n',
                         "the build root's checkout (at the pin here), not the branch's gitlink")
        self.assertEqual((session["framework_commit"], session["framework_pinned"]), (pinned, pinned))
        self.assertTrue((content / "tests/branch.spec.ts").is_file())
        self.assertFalse((content / "framework/.git").exists(), "files only")
        app = self.ts.SESSIONS / "alpha/repo/app"
        for name in ("local.env", "test.env"):
            self.assertIn(f"E2E_FRAMEWORK_DIRECTORY={content}/framework\n", (app / f"env/{name}").read_text())
        self.assertEqual(calls[0][3], ["framework/runner/contract.json"],
                         "the trusted framework is there for make build (setup reads its stub sets), nothing of the caller's")
        # The project's deploy pipeline pulls the framework's master into the build root (git submodule update
        # --remote): the next session and an external run take that commit, though the project still pins the old one.
        git(self.project, "-c", "protocol.file.allow=always", "submodule", "update", "--remote", "-q", "app/tests/test-framework")
        repo = self.ts.SESSIONS / "alpha/repo"
        clone = repo if (repo / ".git").exists() else repo / "app"
        trusted = git(self.project, "rev-parse", "origin/master")
        found = self.ts.framework_code(self.project, clone, self.ts.submodule_dirs(clone), trusted, content, os.devnull)
        self.assertEqual(found, {"commit": newer, "pinned": pinned})
        self.assertEqual((content / "framework/runner/contract.json").read_text(), '{"contract": "newer"}\n')
        data = {"id": "run-00000000000f", "project": "alpha", "env_commit": trusted}
        self.ts.write_json(self.ts.run_dir(data["id"]) / "run.json", data)
        app = self.ts.external_app(data, self.ts.run_dir(data["id"]) / "log")
        external = self.ts.EXTERNAL / "alpha/content"
        self.assertEqual((external / "framework/runner/contract.json").read_text(), '{"contract": "newer"}\n')
        self.assertIn(f"E2E_FRAMEWORK_DIRECTORY={external}/framework\n", (app / "env/local.env").read_text())
        # When the trusted commit pins a NEWER framework commit than the build root's stale checkout (e.g. a project
        # without --remote deploy), framework_code never downgrades to the stale checkout: it uses the newer pin.
        git(self.project, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q", "app/tests/test-framework")
        git(self.project / "app/tests/test-framework", "checkout", "-q", pinned)  # stale build root at old pin
        git(self.work / "app/tests/test-framework", "checkout", "-q", newer)
        git(self.work, "add", "app/tests/test-framework")
        git(self.work, "commit", "-q", "-m", "Pin newer test-framework")
        git(self.work, "push", "-q", "origin", "master")
        git(self.project, "fetch", "-q", "origin")
        newer_trusted = git(self.project, "rev-parse", "origin/master")
        git(clone, "fetch", "-q", "origin", "+refs/remotes/origin/*:refs/remotes/build/*")
        found = self.ts.framework_code(self.project, clone, self.ts.submodule_dirs(clone), newer_trusted, content, os.devnull)
        self.assertEqual(found, {"commit": newer, "pinned": newer}, "newer pin beats stale build-root checkout")
        self.assertEqual((content / "framework/runner/contract.json").read_text(), '{"contract": "newer"}\n')
        # Without a checkout of it in the build root: the pin.
        shutil.rmtree(self.project / "app/tests/test-framework")
        (self.project / "app/tests/test-framework").mkdir()
        found = self.ts.framework_code(self.project, clone, self.ts.submodule_dirs(clone), trusted, content, os.devnull)
        self.assertEqual(found, {"commit": pinned, "pinned": pinned})
        self.assertEqual((content / "framework/runner/contract.json").read_text(), '{"contract": "tf-runner/1"}\n')

    def test_a_project_without_the_framework_gets_an_empty_framework_directory(self):
        session, _ = self.ready_session()
        self.assertEqual(session["status"], "ready", session)
        framework = self.ts.SESSIONS / "alpha/content/framework"
        self.assertTrue(framework.is_dir() and not framework.is_symlink())
        self.assertEqual(list(framework.iterdir()), [])

    def test_stage_and_live_run_only_a_trusted_commit_and_never_a_patch(self):
        master = git(self.project, "rev-parse", "origin/master")
        self.push_branch("feature", {"app/tests/playwright/x.spec.ts": "// x\n"})
        for target in ("stage", "live"):
            with self.subTest(target=target):
                self.refused(400, self.ts.start_run, {"target": target, "project": "alpha", "env_ref": "feature"}, "t", True, {})
                answer = self.refused(400, self.ts.start_run, {"target": target, "project": "alpha", "patch": fixture.FIX_PATCH},
                                      "t", True, {})
                self.assertIn("target test only", answer["error"])
                self.refused(400, self.ts.start_run, {"target": target, "project": "alpha", "path": "/",
                                                      "patch": fixture.FIX_PATCH}, "t", True, {}, kind="snapshot")
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha"}, "t", True, {})
        self.assertEqual((run["env_commit"], run["env_ref"], run["tests_commit"]), (master, "master", master))
        self.assertFalse(list(self.ts.RUNS.glob("*/patch.diff")))

    def test_an_external_clone_keeps_its_dependency_install(self):
        master = git(self.project, "rev-parse", "origin/master")
        data = {"id": "run-00000000000e", "project": "alpha", "env_commit": master}
        self.ts.write_json(self.ts.run_dir(data["id"]) / "run.json", data)
        log = self.ts.run_dir(data["id"]) / "log"
        app = self.ts.external_app(data, log)
        (app / ".generated/e2e").mkdir(parents=True)
        (app / ".generated/e2e/.setup-e2e-install").write_text("digest\n")
        app = self.ts.external_app(data, log)
        self.assertEqual((app / ".generated/e2e/.setup-e2e-install").read_text(), "digest\n", "make e2e-install's cache stays")
        self.assertIn("PLAYWRIGHT_MEMORY=1024m\n", (app / "env/local.env").read_text())


class TagRuleTest(Base):
    """7: a tag is a word of Playwright's grep text."""

    @staticmethod
    def matches(grep, invert, title):
        """Playwright tests grep against "<project> <file> <titles> <tags>"; Python's lookarounds agree with JavaScript's."""
        return (not grep or re.search(grep, title) is not None) and (not invert or re.search(invert, title) is None)

    def test_each_target_runs_only_its_tags_and_the_caller_only_narrows(self):
        titles = {"plain": "chromium home.spec.ts home page", "stage": "chromium t.spec.ts reads @stage",
                  "write": "chromium t.spec.ts writes @stage-write", "live": "chromium t.spec.ts reads @live",
                  "deploy": "chromium t.spec.ts check @live @deploy", "both": "chromium t.spec.ts both @test @stage",
                  "stage+write": "chromium t.spec.ts deletes @stage @stage-write",
                  "live+write": "chromium t.spec.ts Live block @live wipes @stage-write",
                  "email": "chromium t.spec.ts registers jonas@live.com", "path": "chromium @live/x.spec.ts reads",
                  "dotted": "chromium t.spec.ts reads @stage.old"}
        everything = set(titles)
        cases = {("test", ()): everything, ("test", ("deploy_check",)): {"deploy"},
                 ("stage", ()): {"stage", "live", "deploy", "both"},
                 ("stage", ("stage_write_safe",)): {"stage", "live", "deploy", "write", "both", "stage+write", "live+write"},
                 ("stage", ("deploy_check",)): {"deploy"},
                 ("live", ()): {"live", "deploy"}, ("live", ("deploy_check",)): {"deploy"}}
        for (target, flags), expected in cases.items():
            grep, invert = self.ts.selection(target, {flag: True for flag in flags}, manage=True)
            with self.subTest(target=target, flags=flags):
                self.assertEqual({key for key, title in titles.items() if self.matches(grep, invert, title)}, expected)
        grep, invert = self.ts.selection("live", {"grep": "reads|check", "grep_invert": "@deploy"}, manage=True)
        self.assertEqual({key for key, title in titles.items() if self.matches(grep, invert, title)}, {"live"})
        grep, _ = self.ts.selection("stage", {"grep": ".*"}, manage=True)
        _, invert = self.ts.selection("stage", {"grep": ".*"}, manage=True)
        self.assertFalse(self.matches(grep, invert, titles["write"]), "a caller's .* does not widen stage to @stage-write")
        self.assertFalse(self.matches(grep, invert, titles["plain"]), "nor to an untagged test")
        self.refused(403, self.ts.selection, "stage", {"stage_write_safe": True}, manage=False)

    def test_the_contract_table_row_by_row(self):
        """The tags only widen where a test may also run; the isolated test environment runs every test."""
        rows = {"none": ("chromium a.spec.ts plain", {"test"}),
                "@stage": ("chromium a.spec.ts reads @stage", {"test", "stage", "stage (stage_write_safe)"}),
                "@stage-write": ("chromium a.spec.ts writes @stage-write", {"test", "stage (stage_write_safe)"}),
                "@live": ("chromium a.spec.ts reads @live", {"test", "stage", "stage (stage_write_safe)", "live"})}
        targets = {"test": ("test", {}), "stage": ("stage", {}), "stage (stage_write_safe)": ("stage", {"stage_write_safe": True}),
                   "live": ("live", {})}
        for row, (title, allowed) in rows.items():
            for name, (target, request) in targets.items():
                with self.subTest(tag=row, target=name):
                    grep, invert = self.ts.selection(target, request, manage=True)
                    self.assertEqual(self.matches(grep, invert, title), name in allowed)
        self.assertEqual(self.ts.selection("test", {}, manage=True), (None, None), "test: no tag exclusion at all")
        grep, invert = self.ts.selection("test", {"grep": "@smoke"}, manage=True)
        self.assertFalse(self.matches(grep, invert, "chromium a.spec.ts reads @stage"), "a caller's grep still narrows")
        self.assertTrue(self.matches(grep, invert, "chromium a.spec.ts reads @stage @smoke"))

    def test_a_pattern_that_could_leave_its_group_is_refused(self):
        for pattern in ("x)|(.*", "[^]))|.*(?:(]", "[]))|(", "(", "a\nb", "x" * 1001, "(?P<", 5):
            with self.subTest(pattern=pattern):
                self.refused(400, self.ts.scan_pattern, pattern, "grep")
        for pattern in ("cart|checkout", r"\(literal\)", "[()]", "@smoke(?![\\w-])"):
            self.assertEqual(self.ts.scan_pattern(pattern, "grep"), pattern)

    def test_files_are_spec_paths_inside_the_tests(self):
        self.assertEqual(self.ts.check_files(["cart.spec.ts", "checkout/pay.spec.ts:12"]), ["cart.spec.ts", "checkout/pay.spec.ts:12"])
        for files in (["../x.spec.ts"], ["/etc/passwd"], ["-x"], "cart.spec.ts", ["a b"], ["x"] * 101):
            with self.subTest(files=files):
                self.refused(400, self.ts.check_files, files)


class PatchTest(Base):
    """3: a patch is judged by what git apply does with it, and its result again."""

    def setUp(self):
        super().setUp()
        self.directory = self.ts.run_dir("run-0000000000ff")
        self.directory.mkdir(parents=True)

    def specs(self):
        master = git(self.project, "rev-parse", "origin/master")
        return self.ts.spec_files(self.project, {}, master, master, self.root / "log")

    def test_every_poc_patch_is_refused(self):
        patches = {
            "no a/ b/ prefixes: -p1 makes public/y.ts y.ts": "--- tests/playwright/x.ts\n+++ public/y.ts\n@@ -0,0 +1 @@\n+b\n",
            "a symlink as 120755": "diff --git a/tests/playwright/l b/tests/playwright/l\nnew file mode 120755\n--- /dev/null\n"
                                   "+++ b/tests/playwright/l\n@@ -0,0 +1 @@\n+/etc\n\\ No newline at end of file\n",
            "a symlink as 120000": "diff --git a/tests/playwright/l b/tests/playwright/l\nnew file mode 120000\n",
            "the install marker as a symlink": "diff --git a/tests/playwright/node_modules/.setup-e2e-install "
                                               "b/tests/playwright/node_modules/.setup-e2e-install\nnew file mode 120644\n",
            "a space hides package.json": "diff --git a/tests/playwright/a b/package.json b/tests/playwright/a b/package.json\n"
                                          "new file mode 100644\n--- /dev/null\n+++ b/tests/playwright/a b/package.json\n"
                                          "@@ -0,0 +1 @@\n+{}\n",
            "a mode change of the Makefile": "diff --git a/Makefile b/Makefile\nold mode 100644\nnew mode 100755\n",
            "an empty new file outside": "diff --git a/env/x.env b/env/x.env\nnew file mode 100644\nindex 0000000..e69de29\n",
            "planted dependency code": "diff --git a/tests/playwright/node_modules/ms/index.js b/tests/playwright/node_modules/ms/index.js\n"
                                       "new file mode 100644\n--- /dev/null\n+++ b/tests/playwright/node_modules/ms/index.js\n"
                                       "@@ -0,0 +1 @@\n+planted()\n",
            "a submodule": "diff --git a/tests/playwright/sub b/tests/playwright/sub\nnew file mode 160000\nindex 0000000..1234567\n"
                           "--- /dev/null\n+++ b/tests/playwright/sub\n@@ -0,0 +1 @@\n+Subproject commit 1234567\n",
            "outside the roots": fixture.OUTSIDE_PATCH,
            "the lock file": fixture.FIX_PATCH.replace("fixme.spec.ts", "package-lock.json"),
            "a rename out": "diff --git a/tests/playwright/a.ts b/public/a.ts\nsimilarity index 100%\nrename from tests/playwright/a.ts\n"
                            "rename to public/a.ts\n",
            "binary": "diff --git a/tests/playwright/x.png b/tests/playwright/x.png\nGIT binary patch\nliteral 1\n",
            "not a diff": "not a diff\n",
            "dot-dot": fixture.FIX_PATCH.replace("tests/playwright/fixme.spec.ts", "tests/playwright/../../public/x.php"),
        }
        for label, text in patches.items():
            with self.subTest(patch=label):
                self.refused(400, self.ts.apply_patch, self.specs(), text, self.directory)

    def test_a_good_patch_changes_only_the_staging_copy(self):
        specs = self.specs()
        self.assertEqual(self.ts.patch_paths(fixture.FIX_PATCH, self.directory), ["tests/playwright/fixme.spec.ts"])
        patched = self.ts.apply_patch(specs, fixture.FIX_PATCH, self.directory)
        self.assertIn(b"'ready'", patched["tests/playwright"]["fixme.spec.ts"][0])
        self.assertIn(b"'broken'", specs["tests/playwright"]["fixme.spec.ts"][0], "the specs given are not changed")
        self.assertEqual(patched["tests/playwright"]["package.json"], specs["tests/playwright"]["package.json"])
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), [], "the staging copy is gone")
        self.assertIn("does not apply", self.refused(400, self.ts.apply_patch, patched, fixture.FIX_PATCH, self.directory)["error"])


    def test_git_diffs_that_add_and_delete_files_apply_and_special_files_name_their_kind(self):
        """As git diff writes them: a new file's header has "index 0000000..abc1234" with no mode (the next line was once
        taken for one: "mode --- is not allowed")."""
        new = ("diff --git a/tests/playwright/new.spec.ts b/tests/playwright/new.spec.ts\nnew file mode 100644\n"
               "index 0000000..e69de29\n--- /dev/null\n+++ b/tests/playwright/new.spec.ts\n@@ -0,0 +1 @@\n+// new\n")
        script = ("diff --git a/tests/playwright/run.sh b/tests/playwright/run.sh\nnew file mode 100755\n"
                  "index 0000000..1111111\n--- /dev/null\n+++ b/tests/playwright/run.sh\n@@ -0,0 +1 @@\n+echo\n")
        lines = fixture.SPECS["fixme.spec.ts"].splitlines()
        gone = ("diff --git a/tests/playwright/fixme.spec.ts b/tests/playwright/fixme.spec.ts\ndeleted file mode 100644\n"
                f"index 1234567..0000000\n--- a/tests/playwright/fixme.spec.ts\n+++ /dev/null\n@@ -1,{len(lines)} +0,0 @@\n"
                + "".join(f"-{line}\n" for line in lines))
        specs = self.specs()
        patched = self.ts.apply_patch(specs, new + script, self.directory)
        self.assertEqual(patched["tests/playwright"]["new.spec.ts"][0], b"// new\n")
        self.assertTrue(patched["tests/playwright"]["run.sh"][1], "an executable file may be added (100755)")
        patched = self.ts.apply_patch(specs, gone, self.directory)
        self.assertNotIn("fixme.spec.ts", patched["tests/playwright"], "a file may be deleted")
        for mode, kind in (("120000", "a symlink"), ("160000", "a submodule")):
            with self.subTest(mode=mode):
                special = new.replace("new file mode 100644", f"new file mode {mode}")
                self.assertIn(f"mode {mode} ({kind}) is not allowed", self.refused(400, self.ts.patch_paths, special, self.directory)["error"])
        binary = new.replace("@@ -0,0 +1 @@\n+// new\n", "GIT binary patch\nliteral 3\nKcmZ?\n\n")
        self.assertIn("binary changes are not allowed", self.refused(400, self.ts.patch_paths, binary, self.directory)["error"])


class CleanupTest(Base):
    """4: a cleanup unlinks a symlink and never leaves the session tree."""

    def test_a_symlink_is_unlinked_and_nothing_outside_is_removed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        app = self.ts.SESSIONS / "alpha/repo/app"
        app.mkdir(parents=True)
        (app / "public").symlink_to(outside)
        mounted = []
        with patch.object(self.ts, "playwright_image", lambda: mounted.append(True) or "image"):
            self.ts.remove_tree(app / "public")
            self.assertFalse(os.path.lexists(app / "public"), "the link itself is removed")
            with self.assertRaisesRegex(RuntimeError, "outside the test session"):
                self.ts.remove_tree(outside)
            shutil.rmtree(app)
            app.symlink_to(outside)  # a component of the path is a symlink
            with self.assertRaisesRegex(RuntimeError, "not a directory"):
                self.ts.remove_tree(app / "keep")
            with self.assertRaisesRegex(RuntimeError, "not a directory"):
                self.ts.inside_managed(app / "keep")
        self.assertEqual(mounted, [], "no root container ever saw a path outside")
        self.assertEqual((outside / "keep").read_text(), "keep")


class RootInterfaceTest(Base):
    """5: as root only the public commands, the request from bounded stdin, the storage states read by root."""

    def as_root(self, arguments, stdin=b""):
        launched = []

        def fake_run(command, **keywords):
            launched.append((command, keywords.get("input")))
            return subprocess.CompletedProcess(command, 0)
        output = io.StringIO()
        with patch.object(self.ts.os, "geteuid", lambda: 0), patch.object(self.ts, "as_account_options", lambda: {}), \
                patch.object(self.ts.subprocess, "run", fake_run), contextlib.redirect_stdout(output), \
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin))):
            code = self.ts.main(arguments)
        return code, json.loads(output.getvalue()) if output.getvalue() else None, launched

    def test_internal_commands_and_options_are_refused_as_root(self):
        for arguments in (["run-worker", "--id=run-000000000001"], ["create-worker", "--id=ts-0123456789ab"],
                          ["run", "--states", '{"x": "/etc/shadow"}'], ["run", "--request=/etc/shadow"],
                          ["snapshot", "--checked"], ["list", "--help"], ["show", "--i=ts-0123456789ab"]):
            with self.subTest(arguments=arguments):
                code, answer, launched = self.as_root(arguments)
                self.assertEqual((code, answer["status"], launched), (1, 400, []), answer)

    def test_values_stay_values_and_the_request_is_bounded(self):
        code, _, launched = self.as_root(["create", "--project=--help", "--env-ref=--manage", "--db=dataset:dev", "--by=t"])
        self.assertEqual(code, 0)
        self.assertEqual(launched[0][0][2:], ["create", "--project=--help", "--db=dataset:dev", "--env-ref=--manage", "--by=t"])
        code, answer, launched = self.as_root(["run", "--by=t"], b"{" + b" " * (self.ts.REQUEST_LIMIT + 1))
        self.assertEqual((answer["status"], launched), (413, []))

    def test_root_reads_the_storage_states_and_hands_their_text_over(self):
        state = self.root / "handoff/stage" / f"{UUID}.json"
        state.write_text('{"cookies": [], "origins": []}')
        request = {"target": "stage", "project": "alpha", "storage_states": {"customer": UUID}}
        code, _, launched = self.as_root(["run", "--by=t", "--manage"], json.dumps(request).encode())
        command, payload = launched[0]
        self.assertEqual(command[2:], ["run", "--by=t", "--manage", "--checked"])
        self.assertEqual(json.loads(payload), {"request": request, "states": {"customer": '{"cookies": [], "origins": []}'}})
        state.unlink()
        state.symlink_to(self.root / "etc")
        self.refused(409, self.ts.read_storage_states, request, "stage", reason="storage_state_missing")
        state.unlink()
        os.mkfifo(state)
        self.refused(409, self.ts.read_storage_states, request, "stage", reason="storage_state_missing")
        state.unlink()
        state.write_text("x" * (self.ts.STATE_LIMIT + 1))
        self.refused(409, self.ts.read_storage_states, request, "stage", reason="storage_state_missing")
        state.write_text("{}")
        old = time.time() - 3600
        os.utime(state, (old, old))
        self.refused(409, self.ts.read_storage_states, request, "stage", reason="storage_state_expired")
        for given in ({"Customer": UUID}, {"customer": "../../etc/passwd"}, ["customer"]):
            self.refused(400, self.ts.read_storage_states, {"storage_states": given}, "stage")

    def test_a_known_client_run_id_is_looked_up_before_its_storage_states(self):
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha", "client_run_id": "k1"}, "t", True, {})
        request = {"target": "stage", "project": "alpha", "client_run_id": "k1", "storage_states": {"customer": UUID}}
        code, answer, launched = self.as_root(["run", "--by=t"], json.dumps(request).encode())
        self.assertEqual(json.loads(launched[0][1])["states"], {}, "an expired state of a known run is no 409")

    def test_the_account_alone_reads_no_storage_state(self):
        options = self.ts.parser(internal=True).parse_args(["run", "--by=t"])
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"target": "stage", "storage_states": {"a": "b"}}'))), \
                contextlib.redirect_stdout(io.StringIO()):
            self.refused(403, self.ts.dispatch, options)


class SnapshotPathTest(Base):
    """8: a snapshot stays on its site."""

    def test_a_scheme_relative_path_is_refused_and_the_script_guards_the_origin(self):
        for path in ("//172.17.0.1:9102/", "//169.254.169.254/latest/meta-data", "/\\evil.example/", "http://x/", "x"):
            with self.subTest(path=path):
                self.assertIsNone(self.ts.PAGE_PATH.fullmatch(path))
        self.session()
        self.refused(400, self.ts.start_run, {"target": "test", "session": "ts-0123456789ab", "path": "//172.17.0.1:9102/"},
                     "t", True, {}, kind="snapshot")
        for guard in ("route.abort('blockedbyclient')", "wanted.origin !== base.origin", "new URL(page.url()).origin !== base.origin",
                      "serviceWorkers: 'block'"):
            self.assertIn(guard, self.ts.SNAPSHOT_SCRIPT)


class GateTest(Base):
    """9, 13: limits that agree, gates that fail closed and run before every run."""

    def test_test_database_reserves_room_for_queries_without_increasing_the_container_limit(self):
        for memory, pool in ((64, 64), (256, 128), (768, 256), (1408, 256), (1664, 384),
                             (2048, 768), (2304, 1024), (3072, 1024), (4096, 2048)):
            with self.subTest(memory=memory):
                limits = dict(self.ts.settings(), TEST_DATABASE_MEMORY_MB=memory)
                text = self.ts.session_env(limits, self.root / "content")
                self.assertIn(f"DATABASE_MEMORY={memory}m\n", text)
                self.assertIn(f"DATABASE_BUFFER_POOL={pool}M\n", text)
                self.assertEqual(self.ts.session_memory_mb(limits), 4960 - 768 + memory)

    def test_query_reserve_is_configurable_and_cannot_exhaust_a_small_database(self):
        for reserve, expected in ((0, 768), (896, 768), (1100, 512), (65536, 256)):
            with self.subTest(reserve=reserve):
                self.config(f"TEST_DATABASE_MEMORY_MB=1664\nTEST_DATABASE_QUERY_RESERVE_MB={reserve}\n")
                limits = self.ts.settings()
                text = self.ts.session_env(limits, self.root / "content")
                self.assertIn(f"DATABASE_BUFFER_POOL={expected}M\n", text)
                self.assertIn("DATABASE_MEMORY=1664m\n", text)
                self.assertEqual(self.ts.session_memory_mb(limits), 4960 - 768 + 1664)
        self.assertIsNotNone(self.ts.setting_problem("TEST_DATABASE_QUERY_RESERVE_MB", "-1"))

    def test_the_session_estimate_is_the_sum_of_the_limits_it_writes(self):
        limits = self.ts.settings()
        text = self.ts.session_env(limits, self.root / "content")
        written = sum(int(value) for value in re.findall(r"^[A-Z]+_MEMORY=(\d+)m$", text, re.M))
        self.assertEqual(written + 512, self.ts.session_memory_mb(limits), "with setup's fixed 512 MB doctrine runner")
        self.assertEqual(self.ts.session_memory_mb(limits), 3424 + 512 + 1024, "the doctrine runner (512 MB) counts")
        self.assertEqual(self.ts.session_budget(limits), (4960, 8.75))

    def test_mock_floor_is_counted_before_placement_and_survives_queue_promotion(self):
        for bad in (1, 2049, True, '1024'):
            self.refused(400, self.ts.create, self.options(mock_memory_mb=bad))
        self.config("TEST_MOCK_MEMORY_MB=512\n")
        default = self.ts.host_settings('local')
        self.assertEqual(self.ts.creation_limits('local', 128), default)
        raised = self.ts.creation_limits('local', 1536)
        self.assertEqual(self.ts.session_memory_mb(raised), self.ts.session_memory_mb(default) + 1024)
        self.assertIn("MOCK_MEMORY=1536m\n", self.ts.session_env(raised, self.root / "content"))
        memory = self.root / "proc/meminfo"
        available = self.ts.session_memory_mb(default) + default['TEST_SESSION_RESERVE_MB'] + 100
        memory.write_text(f"MemAvailable: {available * 1024} kB\n")
        item, _ = self.ts.create(self.options(mock_memory_mb=1536, wait_for_memory=True))
        self.assertEqual((item['status'], item['mock_memory_mb']), ('pending_memory', 1536))
        self.ts.reconcile_pending_sessions(None)
        self.assertEqual(self.ts.find_session(item['id'])['status'], 'pending_memory')
        memory.write_text("MemAvailable: 30000000 kB\n")
        self.ts.reconcile_pending_sessions(None)
        promoted = self.ts.find_session(item['id'])
        self.assertEqual((promoted['status'], promoted['memory_mb']), ('creating', self.ts.session_memory_mb(raised)))
        self.assertEqual(self.ts.creation_limits('local', promoted['mock_memory_mb']), raised)
        self.assertEqual(self.ts.host_settings('local'), default)

    def test_memory_mb_is_shared_among_the_parts_above_their_floors(self):
        low, high = self.ts.SESSION_MEMORY_RANGE
        for bad in (low - 1, high + 1, True, "5000", 0):
            self.refused(400, self.ts.create, self.options(memory_mb=bad))
        self.refused(400, self.ts.create, self.options(memory_mb=low, mock_memory_mb=1536))
        self.assertEqual(self.ts.least_session_memory(1536), low + 1280)
        self.config("TEST_PHP_MEMORY_MB=1024\nTEST_DATABASE_MEMORY_MB=1664\nTEST_MAILPIT_MEMORY_MB=512\n"
                    "TEST_MOCK_MEMORY_MB=512\nTEST_RUN_MEMORY_MB=2048\nTEST_TMPFS=on\n")
        default = self.ts.host_settings("local")
        self.assertEqual(self.ts.creation_limits("local"), default, "nothing asked: the host's settings")
        plain = {**default, "TEST_TMPFS": "off"}
        self.assertEqual(self.ts.creation_limits("local", None, self.ts.session_memory_mb(plain)), plain)
        for total, mock in ((low, None), (4001, None), (5000, None), (low + 1280, 1536), (9000, 64), (high, None)):
            with self.subTest(total=total, mock=mock):
                limits = self.ts.creation_limits("local", mock, total)
                self.assertEqual(self.ts.session_memory_mb(limits), total)
                for key, floor in self.ts.SESSION_MEMORY_FLOORS.items():
                    self.assertGreaterEqual(limits[key], floor)
                self.assertGreaterEqual(limits["TEST_MOCK_MEMORY_MB"], mock or 0)
        text = self.ts.session_env(self.ts.creation_limits("local", None, 5000), self.root / "content")
        written = sum(int(value) for value in re.findall(r"^[A-Z]+_MEMORY=(\d+)m$", text, re.M))
        self.assertEqual(written + 512, 5000, "with setup's fixed 512 MB doctrine runner")
        self.assertNotIn("TEST_TMPFS", text)
        # A host whose own settings are under the floors gives what it has; the total still holds.
        self.config("TEST_PHP_MEMORY_MB=128\nTEST_DATABASE_MEMORY_MB=128\n")
        self.assertEqual(self.ts.session_memory_mb(self.ts.creation_limits("local", None, 5000)), 5000)

    def test_a_small_session_starts_where_a_usual_one_does_not_and_keeps_its_size(self):
        self.config("TEST_PHP_MEMORY_MB=1024\nTEST_DATABASE_MEMORY_MB=1664\nTEST_RUN_MEMORY_MB=2048\n")
        memory = self.root / "proc/meminfo"
        memory.write_text(f"MemAvailable: {7100 * 1024} kB\n")
        self.assertEqual(self.refused(409, self.ts.create, self.options())["reason"], "memory")
        self.assertEqual(self.refused(409, self.ts.create, self.options(memory_mb=5100))["needed_mb"], 5100 + 2048)
        created = self.ts.creation_limits("local", 700, 5000)
        session, _ = self.ready_session(memory_mb=5000, mock_memory_mb=700)
        self.assertEqual(session["status"], "ready", session.get("error"))
        self.assertEqual((session["memory_mb"], session["requested_memory_mb"]), (5000, 5000))
        written = (self.ts.session_app(session) / "env/test.env").read_text()
        for name, size in self.ts.session_memory(created).items():
            if name != "DOCTRINE":
                self.assertIn(f"{name}_MEMORY={size}m\n", written)
        self.assertIn(f"PLAYWRIGHT_MEMORY={created['TEST_RUN_MEMORY_MB']}m\n", written)

    def test_a_small_session_waits_and_is_promoted_with_the_size_it_asked_for(self):
        memory = self.root / "proc/meminfo"
        memory.write_text("MemAvailable: 1000000 kB\n")
        item, _ = self.ts.create(self.options(memory_mb=4200, wait_for_memory=True))
        self.assertEqual((item["status"], item["memory_mb"], item["needed_mb"]), ("pending_memory", 4200, 4200 + 2048))
        memory.write_text(f"MemAvailable: {6300 * 1024} kB\n")
        self.ts.reconcile_pending_sessions(None)
        promoted = self.ts.find_session(item["id"])
        self.assertEqual((promoted["status"], promoted["memory_mb"]), ("creating", 4200))

    def test_the_runs_of_a_small_session_take_its_playwright_memory_and_one_automatic_worker(self):
        self.config("TEST_PHP_MEMORY_MB=4096\nTEST_PHP_CPUS=4\nTEST_RUN_MEMORY_MB=2048\n")
        capacity = (30000, 90000, 0, 8)
        usual = self.session()
        small = {**usual, "requested_memory_mb": 4500, "playwright_memory_mb": 1100}
        large = {**usual, "requested_memory_mb": 20000, "playwright_memory_mb": 5000}
        size = lambda session, workers: self.ts.run_sizing({"workers": workers}, session,
                                                           self.ts.running_limits(session), capacity)
        with patch.object(self.ts, "session_php_profile", return_value={
                "max_workers_by_pm": 8, "max_workers_by_cpu": 8, "php_cpus": 4, "php_memory_mb": 4096,
                "estimated_max_children": 16, "php_reserved_mb": 0, "php_memory_limit_mb": 256}):
            self.assertEqual(size(usual, "auto")[:2], (3, 2048 + 2 * 512))
            workers, megabytes, _, why, _ = size(small, "auto")
            self.assertEqual((workers, megabytes), (1, 1100))
            self.assertIn("memory_mb 4500", why["memory_cap"])
            self.assertEqual(size(small, 2)[:2], (2, 1100 + 512), "asked for explicitly: on top, behind the gate")
            self.assertEqual(size(large, "auto")[:2], (3, 5000 + 2 * 512))
        self.assertEqual(self.ts.running_limits(usual), self.ts.host_settings("local"))

    def test_the_operator_sets_the_memory_of_every_session_service_and_the_gate_counts_it(self):
        text = self.ts.session_env(self.ts.settings(), self.root / "content")
        for line in ("MAILPIT_MEMORY=256m\n", "MOCK_MEMORY=1024m\n", "PHP_MEMORY=512m\n", "DATABASE_MEMORY=768m\n"):
            self.assertIn(line, text, "the defaults: mailpit 256 MB (64 MB restarted it mid-run), the mock 1024 MB")
        self.config("TEST_PHP_MEMORY_MB=2048\nTEST_DATABASE_MEMORY_MB=4096\nTEST_WEBSERVER_MEMORY_MB=256\n"
                    "TEST_PROXY_MEMORY_MB=128\nTEST_CRON_MEMORY_MB=256\nTEST_MAILPIT_MEMORY_MB=512\nTEST_MOCK_MEMORY_MB=2048\n")
        limits = self.ts.settings()
        text = self.ts.session_env(limits, self.root / "content")
        for line in ("PHP_MEMORY=2048m\n", "DATABASE_MEMORY=4096m\n", "WEBSERVER_MEMORY=256m\n", "PROXY_MEMORY=128m\n",
                     "CRON_MEMORY=256m\n", "MAILPIT_MEMORY=512m\n", "MOCK_MEMORY=2048m\n"):
            self.assertIn(line, text)
        written = sum(int(value) for value in re.findall(r"^[A-Z]+_MEMORY=(\d+)m$", text, re.M))
        self.assertEqual(self.ts.session_memory_mb(limits), written + 512, "the gate counts what is written")
        self.assertEqual(self.ts.session_budget(limits)[0], written + 512, "and so does the final model's check")
        answer = self.refused(409, self.ts.session_gates, limits, [], reason="memory")
        self.assertIn(f"{self.ts.session_memory_mb(limits)} MB of container limits", answer["error"])
        self.config("TEST_DATABASE_MEMORY_MB=10\n")
        self.assertIn("DATABASE_MEMORY=64m\n", self.ts.session_env(self.ts.settings(), self.root / "content"),
                      "never below 64 MB, whatever the file says")
        self.config("")
        self.ts.session_gates(self.ts.settings(), [])
        for bad in ("63", "65537", "1.5", "512m", ""):
            self.assertIsNotNone(self.ts.setting_problem("TEST_MAILPIT_MEMORY_MB", bad), bad)
        self.assertIsNone(self.ts.setting_problem("TEST_MOCK_MEMORY_MB", "512"))
        self.assertEqual(self.ts.settings_view()["settings"][0]["key"], "TEST_HOST_ROLE")
        shown = {row["key"]: row for row in self.ts.settings_view()["settings"]}
        self.assertEqual((shown["TEST_MAILPIT_MEMORY_MB"]["default"], shown["TEST_MOCK_MEMORY_MB"]["default"]), (256, 1024),
                         "on the Test settings page")

    def test_gates_fail_closed_and_guard_every_run(self):
        (self.root / "proc/meminfo").unlink()
        self.refused(503, self.ts.create, self.options(), reason="gate_unknown")
        self.refused(503, self.ts.start_run, {"target": "stage", "project": "alpha"}, "t", True, {}, reason="gate_unknown")
        (self.root / "proc/meminfo").write_text("MemAvailable: 3000000 kB\n")
        answer = self.refused(409, self.ts.start_run, {"target": "stage", "project": "alpha"}, "t", True, {}, reason="memory")
        self.assertTrue(answer["capacity"])
        self.refused(409, self.ts.create, self.options(), reason="memory")
        self.assertFalse(list(self.ts.RUNS.glob("run-*")), "nothing recorded for a refused run")
        (self.root / "proc/meminfo").write_text("MemAvailable: 9000000 kB\n")
        os.environ.pop("SETUP_SERVER_DISK_FREE_MB")  # this test is about the measuring itself
        real = os.statvfs
        small = os.statvfs_result((4096, 4096, 1000, 10, 10, 1000, 10, 10, 0, 255))
        with patch.object(self.ts.os, "statvfs", lambda path: small if str(path) == str(self.root / "dockerroot") else real(path)):
            self.refused(409, self.ts.start_run, {"target": "stage", "project": "alpha"}, "t", True, {}, reason="disk")
        (self.root / "fakebin/root.txt").write_text("")
        if True:
            self.refused(503, self.ts.start_run, {"target": "stage", "project": "alpha"}, "t", True, {}, reason="gate_unknown")

    def test_finished_runs_stay_within_their_budget(self):
        for index in range(3):
            identifier = f"run-00000000000{index}"
            self.ts.write_json(self.ts.run_dir(identifier) / "run.json", {"id": identifier, "status": "passed",
                                                                           "finished_at": int(time.time()) - 90000 + index})
            (self.ts.run_dir(identifier) / "report.json").write_bytes(b"x" * 1024 * 1024)
        removed = self.ts.prune_runs(int(2.5 * 1024 * 1024))
        self.assertEqual(removed, ["removed run-000000000000 (TEST_RUNS_TOTAL_MB)"])
        self.ts.write_json(self.ts.run_dir("run-0000000000a1") / "run.json", {"id": "run-0000000000a1", "status": "passed",
                                                                               "finished_at": int(time.time()) - 60})
        (self.ts.run_dir("run-0000000000a1") / "report.json").write_bytes(b"x" * 3 * 1024 * 1024)
        self.ts.prune_runs(1024 * 1024)
        self.assertTrue(self.ts.run_dir("run-0000000000a1").exists(), "a run finished a minute ago stays readable (24 h)")

    def test_a_run_over_its_disk_quota_is_stopped(self):
        quota = self.root / "results"
        quota.mkdir()
        log = self.root / "log"
        with patch.object(self.ts, "QUOTA_EVERY", 1):
            code = self.ts.run_logged(log, ["sh", "-c", f"head -c 3000000 /dev/zero > {quota}/big; sleep 60"], timeout=120,
                                      quota=(quota, 1024 * 1024))
        self.assertEqual(code, 125)


class CancelTest(Base):
    """10: cancel wins over a worker that has not started, never overwrites an outcome, stops everything."""

    def test_a_cancel_before_the_worker_starts_wins(self):
        self.session()
        run, _ = self.ts.start_run({"target": "test", "session": "ts-0123456789ab", "client_run_id": "alpha-17"}, "t", True, {})
        with patch.object(self.ts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")):
            first = self.ts.public_run(self.ts.cancel_run(run["id"], "cancelled by t", "t"))
        self.assertEqual((first["status"], first["executed"], first["cancelled_by"]), ("cancelled", False, "t"))
        with patch.object(self.ts, "make", lambda *a, **k: self.fail("the suite must not run")):
            self.ts.run_worker(run["id"])
        self.assertEqual(self.ts.find_run(run["id"])["status"], "cancelled")
        self.assertIsNone(self.ts.find_session("ts-0123456789ab").get("active_run"), "the session takes the next run")
        again = self.ts.public_run(self.ts.cancel_run(run["id"], "cancelled by t", "t"))
        self.assertEqual(again, first)
        same, created = self.ts.start_run({"target": "test", "session": "ts-0123456789ab", "client_run_id": "alpha-17"}, "t", True, {})
        self.assertEqual((same["id"], created), (run["id"], False), "the executor's retry gets the same run")

    def test_a_finished_run_keeps_its_outcome(self):
        self.session()
        run, _ = self.ts.start_run({"target": "test", "session": "ts-0123456789ab"}, "t", True, {})
        self.ts.update_run(run["id"], status="passed", executed=True)
        self.assertEqual(self.ts.cancel_run(run["id"], "x")["status"], "passed")
        self.assertTrue(self.ts.public_run(self.ts.find_run(run["id"]))["executed"])

    def test_a_timeout_and_a_cancel_stop_the_whole_command_and_its_container(self):
        log = self.root / "log"
        pid_file = self.root / "child.pid"
        identifier = "run-0000000000aa"
        self.ts.write_json(self.ts.run_dir(identifier) / "run.json", {"id": identifier, "status": "running"})
        (self.root / "fakebin/containers.txt").write_text(identifier + "\n")
        self.ts.PROC = Path("/proc")  # this process's children, as they are (in CI it may be PID 1: no reaper)
        command = ["sh", "-c", f"trap '' TERM; sleep 60 & echo $! > {pid_file}; wait"]
        self.assertEqual(self.ts.run_logged(log, command, timeout=2, run=identifier, interrupt=True), 124)
        child = int(pid_file.read_text())
        time.sleep(0.2)
        self.assertFalse(self.ts.alive(child), "SIGKILL after the grace reaches what ignores SIGTERM")
        self.assertIn(f"rm --force --volumes {identifier}", self.docker_calls())
        calls = self.docker_calls()
        interrupt = next(call for call in calls if call.startswith(f"exec {identifier} sh -c for p in $(pgrep -f playwright)"))
        self.assertLess(calls.index(interrupt), calls.index(f"rm --force --volumes {identifier}"),
                        "Playwright is interrupted first (it writes its report), then its container is removed")
        threading.Timer(1, lambda: self.ts.update_run(identifier, status="cancelled")).start()
        self.assertEqual(self.ts.run_logged(log, ["sleep", "60"], timeout=120, run=identifier), 130)

    def test_reconcile_removes_containers_without_an_active_run_and_ends_crashed_snapshots(self):
        moment = int(time.time())
        for identifier, data in (("run-00000000000a", {"status": "failed", "finished_at": moment}),
                                 ("run-00000000000c", {"status": "running", "worker": self.ts.identity(os.getpid()),
                                                       "created_at": moment, "started_at": moment}),
                                 ("snap-00000000000d", {"status": "running", "kind": "snapshot", "worker": 999999999,
                                                        "created_at": moment - 600, "target": "test", "project": "alpha",
                                                        "session": "ts-0123456789ab"})):
            self.ts.write_json(self.ts.run_dir(identifier) / "run.json", {"id": identifier, "project": "alpha", **data})
        self.ts.write_json(self.ts.RUNS / "active/ts-0123456789ab", {"run": "snap-00000000000d"})
        (self.root / "fakebin/ps.txt").write_text("run-00000000000a\t\t\nrun-00000000000b\t\t\nrun-00000000000c\t\t\n")
        (self.root / "fakebin/containers.txt").write_text("run-00000000000a\nrun-00000000000b\nrun-00000000000c\n")
        done = self.ts.reconcile()["reconciled"]
        calls = self.docker_calls()
        self.assertIn("rm --force --volumes run-00000000000a", calls)
        self.assertIn("rm --force --volumes run-00000000000b", calls, "a container whose run is gone")
        self.assertNotIn("rm --force --volumes run-00000000000c", calls, "a running run keeps its container")
        self.assertEqual(self.ts.find_run("snap-00000000000d")["status"], "error")
        self.assertFalse((self.ts.RUNS / "active/ts-0123456789ab").exists(), "its slot is free again")
        self.assertIn("ended snap-00000000000d (crashed)", done)


class SessionLifecycleTest(Base):
    """11: expiry in reconcile itself, a failed teardown, replacing a failed session, destroy while creating."""

    def test_reconcile_tears_an_expired_session_down_itself(self):
        self.session(expires_at=int(time.time()) - 1)
        done = self.ts.reconcile()["reconciled"]
        self.assertIn("expired ts-0123456789ab", done)
        self.assertEqual(self.detached, [], "no worker the timer's unit would kill")
        self.assertEqual(self.ts.find_session("ts-0123456789ab")["status"], "expired")
        self.assertIn("compose -p alpha-test down --volumes --remove-orphans --timeout 20", self.docker_calls(),
                      "the stored compose project, though the clone is gone")

    def test_a_failed_compose_down_is_tried_again(self):
        self.session(expires_at=int(time.time()) - 1)
        (self.root / "fakebin/down.exit").write_text("1")
        self.ts.reconcile()
        data = self.ts.find_session("ts-0123456789ab")
        self.assertEqual((data["status"], data["end_reason"]), ("destroying", "expired"))
        self.assertIn("teardown is not complete", data["cleanup"])
        (self.root / "fakebin/down.exit").write_text("0")
        self.ts.reconcile()
        self.assertEqual(self.ts.find_session("ts-0123456789ab")["status"], "expired")

    def test_a_failed_session_is_replaced_and_a_live_one_is_no_capacity_refusal(self):
        self.session(status="failed")
        made = self.ts.create(self.options())[0]
        self.assertNotEqual(made["id"], "ts-0123456789ab")
        answer = self.refused(409, self.ts.create, self.options(), reason="session_exists")
        self.assertNotIn("capacity", answer)
        self.assertEqual(answer["session"], made["id"], "it names the session to use")

    def test_a_second_create_is_refused_before_anything_slow(self):
        """A second create of a project answered 502 from the reverse proxy: the fetch of the build root and the test
        host's checks ran first (a minute and more), the session_exists refusal only after them."""
        made = self.ts.create(self.options())[0]
        slow = lambda *a, **k: self.fail("nothing slow before the refusal")  # noqa: E731
        with patch.object(self.ts, "fetch_build_root", slow), patch.object(self.ts, "require_engine", slow), \
                patch.object(self.ts, "host_separation", slow), patch.object(self.ts, "require_setup", slow):
            moment = time.monotonic()
            answer = self.refused(409, self.ts.create, self.options(), reason="session_exists")
            self.assertLess(time.monotonic() - moment, 5)
            self.assertEqual(answer["session"], made["id"])
            self.assertIn("destroy it first", answer["error"])
            self.ts.update_session("alpha", made["id"], status="destroying")
            self.refused(503, self.ts.create, self.options(), reason="cleanup_pending")

    def test_destroy_while_creating_is_not_undone_by_the_worker(self):
        made = self.ts.create(self.options())[0]
        self.ts.destroy(made["id"], "t")
        self.assertEqual(self.ts.find_session(made["id"])["status"], "destroying")
        with patch.object(self.ts, "make", lambda *a, **k: self.fail("nothing is built for an ended session")):
            self.ts.create_worker(made["id"])
        self.assertEqual(self.ts.find_session(made["id"])["status"], "destroying")

    def test_expiry_under_a_real_systemd_unit(self):
        """The timer's oneshot unit kills what it leaves behind when reconcile exits: the session must still end as expired."""
        probe = subprocess.run(["systemd-run", "--user", "--wait", "--quiet", "--collect", "true"], capture_output=True)
        if probe.returncode:
            self.skipTest("no systemd user manager here")
        self.session(expires_at=int(time.time()) - 1)
        environment = [f"SETUP_SERVER_ROOT={self.root / 'srv'}", f"SETUP_SERVER_CONFIG={self.root / 'etc'}",
                       f"SETUP_SERVER_PROC=/proc", f"SETUP_SERVER_HANDOFF={self.root / 'handoff'}",
                       f"SETUP_SERVER_PATH={self.root / 'fakebin'}:/usr/bin:/bin",
                       f"PATH={self.root / 'fakebin'}:/usr/bin:/bin"]
        result = subprocess.run(["systemd-run", "--user", "--wait", "--quiet", "--collect", "--pipe", "-p", "Type=oneshot",
                                 *[f"--setenv={item}" for item in environment], sys.executable, str(ROOT / "bin/test-session"),
                                 "reconcile"], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expired ts-0123456789ab", result.stdout)
        time.sleep(1)
        self.assertEqual(self.ts.find_session("ts-0123456789ab")["status"], "expired")


class WorkerTest(Base):
    """E: run_worker, snapshot_worker and create_worker end to end (git real, make replaced)."""

    def report(self, results, passed=True):
        (results / "test-results/fixme").mkdir(parents=True)
        (results / "test-results/fixme/trace.zip").write_bytes(b"zip")
        failing = {"status": "failed", "error": {"message": "Expected 'broken' at https://user:secret@x.example/?token=abc"},
                   "attachments": [{"name": "trace", "path": "/e2e/data/test-results/fixme/trace.zip", "contentType": "application/zip"}]}
        test = {"status": "expected", "results": [{"status": "passed"}]} if passed else \
            {"status": "unexpected", "results": [failing]}
        report = {"stats": {"expected": 1 if passed else 0, "unexpected": 0 if passed else 1, "duration": 1000},
                  "suites": [{"title": "fixme.spec.ts", "file": "fixme.spec.ts", "specs": [
                      {"title": "status says ready", "file": "fixme.spec.ts", "tests": [test]}]}]}
        (results / "report.json").write_text(json.dumps(report))

    def test_a_failing_test_then_a_patch_that_fixes_it(self):
        session, _ = self.ready_session()
        made = []

        def fake_make(log, directory, target, *arguments, **keywords):
            made.append((target, arguments))
            if target == "e2e":
                spec = (self.ts.SESSIONS / "alpha/content/tests/fixme.spec.ts").read_text()
                self.report(directory / ".generated/test/data/playwright", passed="'ready'" in spec)
            return 0
        with patch.object(self.ts, "make", fake_make):
            run, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            self.ts.run_worker(run["id"])
            failed = self.ts.public_run(self.ts.find_run(run["id"]))
            fixed, _ = self.ts.start_run({"target": "test", "session": session["id"], "patch": fixture.FIX_PATCH}, "t", True, {})
            self.ts.run_worker(fixed["id"])
            passed = self.ts.public_run(self.ts.find_run(fixed["id"]))
            again, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            self.ts.run_worker(again["id"])
        self.assertEqual((failed["status"], failed["executed"], failed["summary"]["failed"]), ("failed", True, 1))
        self.assertEqual(failed["tests"][0]["error"], "Expected 'broken' at https://***@x.example/?token=***")
        self.assertEqual([item["name"] for item in failed["artifacts"]], ["001-trace.zip"])
        self.assertEqual((passed["status"], passed["executed"], passed["patch_files"]), ("passed", True, ["tests/playwright/fixme.spec.ts"]))
        self.assertEqual(self.ts.find_run(again["id"])["status"], "failed", "a later run without the patch has the specs back")
        e2e = [arguments for target, arguments in made if target == "e2e"][0]
        self.assertIn(f"container={run['id']}", e2e)
        self.assertFalse(any(item.startswith(("grep=", "grep_invert=")) for item in e2e), "test: no tag exclusion")

    def test_a_run_whose_container_ran_out_of_memory_says_so(self):
        session, _ = self.ready_session()

        def fake_make(log, directory, target, *arguments, **keywords):
            return 2 if target == "e2e" else 0  # Playwright ended by itself after a browser was killed: no report
        with patch.object(self.ts, "make", fake_make):
            run, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            (self.root / "fakebin/events.oom").write_text(f"oom 124 {run['id']}\n")
            self.ts.run_worker(run["id"])
        ended = self.ts.public_run(self.ts.find_run(run["id"]))
        self.assertEqual((ended["status"], ended["oom"]), ("error", True))
        self.assertIn("the test container ran out of its 1024 MB (TEST_RUN_MEMORY_MB)", ended["error"])
        self.assertIn("Playwright wrote no report (exit 2)", ended["error"], "what else happened stays said")
        self.assertIn(f"events --filter event=oom --filter container={run['id']} "
                      "--format {{.Action}} {{.Time}} {{.Actor.Attributes.name}}",
                      self.docker_calls())
        (self.root / "fakebin/events.oom").unlink()
        with patch.object(self.ts, "make", fake_make):
            again, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            self.ts.run_worker(again["id"])
        plain = self.ts.public_run(self.ts.find_run(again["id"]))
        self.assertEqual(plain["error"], "Playwright wrote no report (exit 2)")
        self.assertNotIn("oom", plain)

    def test_service_oom_survives_restart_and_does_not_count_as_a_browser_kill(self):
        name = "alpha-x-test-mysql-8.0.46"
        before = [{"name": name, "restarts": "0", "oom": False, "started": "old"}]
        after = [dict(before[0], restarts="1", started="new")]
        (self.root / "fakebin/events.oom").write_text(f"oom 124 {name}\noom 125 beta-x-test-mysql\n")
        with self.ts.oom_watch("run-1", self.root, before) as events:
            pass
        self.assertEqual(events(), [])
        self.assertEqual(events(name), [124])
        self.assertIn(f"events --filter event=oom --filter container=run-1 --filter container={name} "
                      "--format {{.Action}} {{.Time}} {{.Actor.Attributes.name}}", self.docker_calls())
        self.assertTrue(self.ts.restarted_services(before, after, events)[0]["oom"])
        self.assertFalse(self.ts.restarted_services(before, after)[0]["oom"])

    def test_an_out_of_memory_kill_names_the_tests_that_were_running(self):
        """The kernel kills a browser at the time docker events gives: the report's tests whose attempt spans that
        moment are named in the run's error and oom_tests, the others not."""
        report = self.root / "report.json"
        report.write_text(json.dumps({"suites": [{"title": "a.spec.ts", "file": "a.spec.ts", "specs": [
            {"title": "[CODE] HEAVY-1 opens the big report", "tests": [{"results": [
                {"startTime": "2026-12-13T07:20:00.000Z", "duration": 35000}]}]},
            {"title": "[CODE] LIGHT-1 before it", "tests": [{"results": [
                {"startTime": "2026-12-13T07:10:00.000Z", "duration": 1000}]}]}]}]}))
        moment = int(datetime.fromisoformat("2026-12-13T07:20:30+00:00").timestamp())
        self.assertEqual(self.ts.tests_running_at(report, [moment]), ["[CODE] HEAVY-1 opens the big report"])
        self.assertEqual(self.ts.tests_running_at(report, [0]), [], "an event without its time names nobody")
        self.assertEqual(self.ts.tests_running_at(self.root / "missing.json", [moment]), [])
        outcome = self.ts.out_of_memory({"status": "failed"}, 2816, ["[CODE] HEAVY-1 opens the big report"])
        self.assertEqual(outcome["oom_tests"], ["[CODE] HEAVY-1 opens the big report"])
        self.assertIn("killed Playwright or a browser while [CODE] HEAVY-1 opens the big report ran", outcome["error"])
        self.assertNotIn("oom_tests", self.ts.out_of_memory({"status": "failed"}, 2816))

    def test_a_service_that_restarts_during_a_run_is_named_and_empties_a_tmpfs_database(self):
        """MySQL killed for memory and brought back by its restart policy refuses connections for a while: the run
        names it (and the setting that sizes it) in its warnings; with TEST_TMPFS=on its data are gone, so the session is
        paused until reset-db."""
        before = [{"name": "alpha-x-test-mysql-8.0.46", "status": "running", "restarts": "0", "oom": False, "exit": "0",
                   "started": "2026-12-13T05:00:00Z"},
                  {"name": "alpha-x-test-php-fpm", "status": "running", "restarts": "0", "oom": False, "exit": "0",
                   "started": "2026-12-13T05:00:00Z"}]
        after = [dict(before[0], restarts="1", oom=True, started="2026-12-13T06:22:41Z"), before[1],
                 {"name": "run-1", "status": "running", "restarts": "0", "oom": False, "exit": "0", "started": "x"}]
        self.assertEqual(self.ts.restarted_services(before, after),
                         [{"name": "alpha-x-test-mysql-8.0.46", "restarts_before": "0", "restarts": "1", "oom": True,
                           "started": "2026-12-13T06:22:41Z"}])
        self.assertEqual(self.ts.restarted_services(None, after), [], "Docker could not be read")
        self.assertEqual(self.ts.service_of("alpha-x-test-mysql-8.0.46"), "DATABASE")
        self.assertEqual(self.ts.service_of("alpha-x-test-mock"), "MOCK")
        session, _ = self.ready_session()
        self.ts.update_session(session["project"], session["id"], None, tmpfs="on")
        looks = iter([before, after])

        def fake_make(log, directory, target, *arguments, **keywords):
            if target == "e2e":
                results = directory / ".generated/test/data/playwright"
                results.mkdir(parents=True, exist_ok=True)
                playwright_report(results)
            return 0
        with patch.object(self.ts, "make", fake_make), \
                patch.object(self.ts, "stack_containers", side_effect=lambda name: next(looks, after)):
            run, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            self.ts.run_worker(run["id"])
        ended = self.ts.public_run(self.ts.find_run(run["id"]))
        self.assertEqual([item["name"] for item in ended["service_restarts"]], ["alpha-x-test-mysql-8.0.46"])
        self.assertTrue(any("alpha-x-test-mysql-8.0.46 restarted during the run (OOM-killed)" in warning
                            and "raise TEST_DATABASE_MEMORY_MB" in warning for warning in ended["warnings"]), ended["warnings"])
        paused = self.ts.find_session(session["id"])
        self.assertTrue(paused["poisoned"])
        self.assertIn("TEST_TMPFS=on", paused["poisoned_reason"])

    def test_a_run_that_errs_records_the_session_stack_and_names_a_proxy_that_is_not_up(self):
        """delta's first run: the shop's host did not resolve (EAI_AGAIN) - its alias is nginx-proxy's, gone from the
        network while that container is not running. The run's log then has every container's state, restarts and OOM
        kill and the proxy's last lines, and the error names the proxy."""
        session, _ = self.ready_session()
        fakebin = self.root / "fakebin"
        (fakebin / "stack.ids").write_text("c1\nc2\n")
        (fakebin / "stack.inspect").write_text(
            "/alpha-x-test-php-fpm\trunning\t0\tfalse\t0\t2026-12-02T10:00:00Z\n"
            "/alpha-x-test-nginx-proxy\trestarting\t7\ttrue\t137\t2026-12-02T10:05:00Z\n")
        (fakebin / "proxy.log").write_text("nginx: [emerg] host not found in upstream \"pma\"\n")

        def fake_make(log, directory, target, *arguments, **keywords):
            return 2 if target == "e2e" else 0
        with patch.object(self.ts, "make", fake_make):
            run, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            self.ts.run_worker(run["id"])
        ended = self.ts.public_run(self.ts.find_run(run["id"]))
        self.assertEqual(ended["status"], "error")
        self.assertIn("Playwright wrote no report (exit 2) (nginx-proxy, which carries the shop's host, was restarting, "
                      "restarted 7 times, OOM-killed - see the run log)", ended["error"])
        log = (self.ts.run_dir(run["id"]) / "log").read_text()
        self.assertIn("alpha-x-test-nginx-proxy: restarting, restarts 7, OOM-killed true, exit 137", log)
        self.assertIn("alpha-x-test-php-fpm: running, restarts 0", log)
        self.assertIn('alpha-x-test-nginx-proxy | nginx: [emerg] host not found in upstream "pma"', log)
        self.assertIn(f"label=com.docker.compose.project={self.ts.session_name(session)}-test", "\n".join(self.docker_calls()))
        (fakebin / "stack.inspect").write_text("/alpha-x-test-nginx-proxy\trunning\t0\tfalse\t0\t2026-12-02T10:05:00Z\n")
        with patch.object(self.ts, "make", fake_make):
            again, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            self.ts.run_worker(again["id"])
        self.assertEqual(self.ts.public_run(self.ts.find_run(again["id"]))["error"], "Playwright wrote no report (exit 2)",
                         "a proxy that runs steadily is not blamed")

    def test_a_session_whose_stack_is_not_steady_is_never_made_ready(self):
        """delta: nginx-proxy could not start ("could not build server_names_hash") and restarted every minute, yet
        make's up --wait passed and the session became ready. A container restarting, restarted or OOM-killed now fails
        the create, with every container's state and the proxy's last lines in the session log."""
        fakebin = self.root / "fakebin"
        (fakebin / "stack.ids").write_text("c1\nc2\n")
        (fakebin / "stack.inspect").write_text(
            "/alpha-x-test-php-fpm\trunning\t0\tfalse\t0\t2026-12-02T10:00:00Z\n"
            "/alpha-x-test-nginx-proxy\trestarting\t33\tfalse\t1\t2026-12-02T10:05:00Z\n")
        (fakebin / "proxy.log").write_text("nginx: [emerg] could not build server_names_hash, you should increase "
                                           "server_names_hash_bucket_size: 64\nDB_PASSWORD=hunter2 url=https://u:pw@db.example\n")
        (fakebin / "shop.log").write_text("== var/logs/prod.log\n[2026-12-02] app.CRITICAL: Uncaught PrestaShopException "
                                          "api_key: abc123\n")
        with patch.object(self.ts, "STEADY_RECHECK", 0):
            session, _ = self.ready_session()
        self.assertEqual((session["status"], session["step"]), ("failed", "e2e-install"))
        self.assertIn("the session's stack is not steady: alpha-x-test-nginx-proxy restarting (restarts 33, exit 1)",
                      session["error"])
        log = (self.ts.SESSIONS / ".history" / f"{session['id']}.log")
        log = log if log.exists() else self.ts.SESSIONS / "alpha/log"
        text = log.read_text()
        self.assertIn("alpha-x-test-php-fpm: running, restarts 0", text)
        self.assertIn("could not build server_names_hash", text)
        # Before the teardown: the step, every container with its log's end, the shop's own logs - kept with the record.
        found = self.ts.public_session(session)["diagnostics"]
        self.assertEqual((found["step"], found["shop_logs"]), ("e2e-install", ["var/logs/prod.log"]))
        self.assertEqual([(item["name"], item["status"]) for item in found["containers"]],
                         [("alpha-x-test-php-fpm", "running"), ("alpha-x-test-nginx-proxy", "restarting")])
        page = self.ts.session_log_range(session["id"], 0, 65536, "diagnostics")["log"]
        self.assertIn("the session failed at e2e-install", page)
        self.assertIn("== alpha-x-test-nginx-proxy: restarting, restarts 33", page)
        self.assertIn("app.CRITICAL: Uncaught PrestaShopException", page)
        for secret in ("hunter2", "abc123", "u:pw@"):
            self.assertNotIn(secret, page, "credentials redacted")
        self.assertIn("DB_PASSWORD=***", page)
        self.ts.archive_session("alpha")
        self.assertIn("app.CRITICAL", self.ts.session_log_range(session["id"], 0, 65536, "diagnostics")["log"],
                      "in the history with its record")

    def test_a_steady_stack_is_made_ready(self):
        fakebin = self.root / "fakebin"
        (fakebin / "stack.ids").write_text("c1\n")
        (fakebin / "stack.inspect").write_text("/alpha-x-test-nginx-proxy\trunning\t0\tfalse\t0\t2026-12-02T10:05:00Z\n")
        with patch.object(self.ts, "STEADY_RECHECK", 0):
            session, _ = self.ready_session()
        self.assertEqual(session["status"], "ready")

    def test_a_snapshot_returns_the_page_or_nothing_when_it_left_the_site(self):
        session, _ = self.ready_session()

        def fake_make(log, directory, target, *arguments, **keywords):
            command = next(item for item in arguments if item.startswith("cmd="))
            work = directory / ".generated/test/data/playwright" / command.split()[1].split("/")[3]
            left = "/elsewhere" in command
            (work / "snapshot.json").write_text(json.dumps(
                {"requested": "/", "url": "https://alpha.test.local/", "status": 200, "title": "Fixture", "aria": "- heading",
                 "dom": "<!doctype html>", **({"error": "the page went to http://169.254.169.254, not the site"} if left else {}),
                 "page_errors": [{"message": "Cannot read properties of undefined (reading 'active')",
                                  "stack": "TypeError: x\n    at menu.js:10:5"}] * 60,
                 "console": [{"type": "error", "text": "GET https://alpha.test.local/api?token=abc failed", "location": "https://alpha.test.local/menu.js:10:5"},
                             {"type": "log", "text": "x", "location": None}, "junk"]}))
            (work / "screenshot.png").write_bytes(b"png")
            return 0
        with patch.object(self.ts, "make", fake_make):
            done, _ = self.ts.start_run({"target": "test", "session": session["id"], "path": "/"}, "t", True, {}, kind="snapshot")
            left, _ = self.ts.start_run({"target": "test", "session": session["id"], "path": "/elsewhere"}, "t", True, {},
                                        kind="snapshot")
        self.assertEqual((done["status"], done["snapshot"]["title"], done["artifacts"][0]["name"]), ("done", "Fixture", "screenshot.png"))
        self.assertEqual((left["status"], left.get("artifacts")), ("error", []))
        errors = done["snapshot"]["page_errors"]
        self.assertEqual((len(errors), errors[0]["stack"]), (50, "TypeError: x\n    at menu.js:10:5"), "bounded, with its stack")
        console = done["snapshot"]["console"]
        self.assertEqual([item["type"] for item in console], ["error", "error"], "a junk entry is dropped, an odd type is error")
        self.assertNotIn("abc", console[0]["text"], "redacted")
        self.assertEqual(console[0]["location"], "https://alpha.test.local/menu.js:10:5")

    def test_a_create_that_fails_is_torn_down_and_can_be_replaced(self):
        made = self.ts.create(self.options())[0]
        with patch.object(self.ts, "make", lambda log, directory, target, *a, **k: 2 if target == "build" else 0):
            self.ts.create_worker(made["id"])
        data = self.ts.find_session(made["id"])
        self.assertEqual((data["status"], data["step"]), ("failed", "build"))
        self.assertIn(f"compose -p alpha-{made['id'][3:]}-test down --volumes --remove-orphans --timeout 20", self.docker_calls())
        self.assertNotEqual(self.ts.create(self.options())[0]["id"], made["id"])


class SessionImagesTest(Base):
    """The first real session: a failure after test-init says the session's domain, and a teardown removes the images
    the session built (named after it), never another stack's, and bounds BuildKit's cache."""

    def make_failing_at(self, step):
        def fake_make(log, directory, target, *arguments, **keywords):
            budget(directory, target)
            if target == "test-init":
                with open(directory / "env/test.env", "a") as handle:
                    handle.write("DOMAIN=alpha-0.test.local\n")
            return 2 if target == step else 0
        return fake_make

    def test_a_failed_session_says_its_domain_and_leaves_no_image_of_its_own(self):
        made = self.ts.create(self.options())[0]
        own = f"alpha-{made['id'][3:]}"
        images = self.root / "fakebin/images.txt"
        kept = ["php-fpm-base-local-8.4-3.4.0-2.8-0f1e2d:latest", "playwright-1.49.1:latest", "alpha-php-fpm-prod:latest",
                "alpha-0123456789ab-php-fpm-local:latest", "alpha-php-fpm-local:latest"]
        images.write_text("\n".join([f"{own}-php-fpm-local:latest", f"{own}-php-fpm-core-local:latest",
                                     f"{own}-php-fpm-test:latest", *kept]) + "\n")
        with patch.object(self.ts, "make", self.make_failing_at("test-prepare")):
            self.ts.create_worker(made["id"])
        data = self.ts.find_session(made["id"])
        self.assertEqual((data["status"], data["step"]), ("failed", "test-prepare"))
        self.assertEqual(data["domain"], "alpha-0.test.local", "known from test-init on, not only when ready")
        self.assertEqual(self.ts.public_session(data)["domain"], "alpha-0.test.local")
        self.assertEqual(images.read_text().split(), kept, "only the images named after this session")
        self.assertIn("builder prune --force --max-used-space 10gb", self.docker_calls())
        self.assertIn("removed the session's images", (self.ts.SESSIONS / "alpha/log").read_text())

    def test_the_build_cache_is_pruned_only_once_the_session_has_ended(self):
        made = self.ts.create(self.options())[0]
        seen = []
        prune = self.ts.bound_build_cache
        with patch.object(self.ts, "make", self.make_failing_at("build")), \
                patch.object(self.ts, "bound_build_cache",
                             lambda log: seen.append(self.ts.find_session(made["id"])["status"]) or prune(log)):
            self.ts.create_worker(made["id"])
        self.assertEqual(seen, ["failed"], "a long prune never keeps the session destroying (and the next one waiting)")

    def test_a_teardown_is_not_done_while_an_image_of_the_session_is_left(self):
        self.config("TEST_BUILD_CACHE_GB=0\n")
        made = self.ts.create(self.options())[0]
        images = self.root / "fakebin/images.txt"
        images.write_text(f"alpha-{made['id'][3:]}-php-fpm-local:latest\n")
        (self.root / "fakebin/image-rm.fail").write_text("")
        with patch.object(self.ts, "make", self.make_failing_at("build")):
            self.ts.create_worker(made["id"])
        data = self.ts.find_session(made["id"])
        self.assertEqual(data["status"], "destroying", "tried again, never reported as done")
        self.assertIn("not complete", data["cleanup"])
        (self.root / "fakebin/image-rm.fail").unlink()
        self.ts.destroy_worker(made["id"])
        self.assertEqual(self.ts.find_session(made["id"])["status"], "failed")
        self.assertEqual(images.read_text().split(), [])
        self.assertFalse([call for call in self.docker_calls() if call.startswith("builder prune")], "0: the cache is left alone")

    def test_shop_ref_used_is_the_code_repositorys_current_branch_not_a_guess(self):
        code = self.root / "work/code"
        code.mkdir(parents=True)
        (code / "index.php").write_text("<?php 1;")
        git(code, "init", "-q", "-b", "main")
        git(code, "add", "-A")
        git(code, "commit", "-q", "-m", "c")
        git(code, "checkout", "-q", "-b", "production")
        subprocess.run(["git", "clone", "-q", str(code), str(self.project / "app/public")], check=True)
        self.assertEqual(self.ts.default_shop_ref(self.project, {"env_branch": "master"}), "production")
        head = git(self.project / "app/public", "rev-parse", "HEAD")
        git(self.project / "app/public", "checkout", "-q", "--detach")
        self.assertEqual(self.ts.default_shop_ref(self.project, {"env_branch": "master"}), head, "detached: its commit")
        shutil.rmtree(self.project / "app/public")
        self.assertEqual(self.ts.default_shop_ref(self.project, {"env_branch": "master"}), "master", "one repository")



class WebCommandsTest(Base):
    """The commands the web UI's Test environments pages use: runs by project and page, a run's log, the settings."""

    def write_run(self, identifier, project="alpha", moment=0, **fields):
        directory = self.ts.run_dir(identifier)
        self.ts.write_json(directory / "run.json", {"id": identifier, "kind": "run", "status": "passed", "target": "test",
                                                    "project": project, "created_at": 1700000000, **fields})
        os.utime(directory / "run.json", (1700000000 + moment, 1700000000 + moment))
        return directory

    def test_runs_of_a_project_page_by_page(self):
        for number in range(5):
            self.write_run(f"run-{number:012x}", moment=number)
        self.write_run("run-0000000000ff", project="beta", moment=10)
        more = []
        found = self.ts.runs(project="alpha", limit=2, more=more)
        self.assertEqual([item["id"] for item in found], ["run-000000000004", "run-000000000003"])
        self.assertEqual(more, [True])
        more = []
        found = self.ts.runs(project="alpha", limit=2, offset=4, more=more)
        self.assertEqual(([item["id"] for item in found], more), (["run-000000000000"], []))
        self.assertEqual(len(self.ts.runs()), 6, "without a project: every run, as before")

    def test_a_runs_log_needs_manage_is_redacted_and_bounded(self):
        directory = self.write_run("run-0123456789ab")
        (directory / "log").write_text("x" * (self.ts.RUN_LOG_LIMIT + 10) + "\nhttps://u:pw@host/?token=abc end\n")
        shown = self.ts.run_log("run-0123456789ab")
        self.assertTrue(shown["truncated"])
        self.assertIn("https://***@host/?token=*** end", shown["log"])
        self.assertLessEqual(len(shown["log"]), self.ts.RUN_LOG_LIMIT)
        (directory / "log").unlink()
        os.symlink("/etc/passwd", directory / "log")
        self.assertEqual(self.ts.run_log("run-0123456789ab")["log"], "", "a symlink is never followed")
        answer = self.answer_of("run-log", "--id=run-0123456789ab")
        self.assertEqual(answer["status"], 403)

    def test_a_sessions_log_shows_its_steps_and_after_load_output_to_manage_only(self):
        session, _ = self.ready_session()
        log = self.ts.SESSIONS / "alpha/log"
        with open(log, "a") as handle:
            handle.write("==> running after-load script config/after-load/common/10-search.php\n"
                         "Search index: 42 products\nfetching https://u:pw@x.example/?token=abc\n"
                         "after-load script config/after-load/test/20-sitemap.php failed (exit 3); its output is above\n")
        size = log.stat().st_size
        whole = self.ts.session_log_range(session["id"], 0, self.ts.LOG_PAGE_MAX)
        self.assertTrue(whole["eof"])
        self.assertIn("$ ", whole["log"], "the create's own lines come first")
        self.assertIn("Search index: 42 products", whole["log"])
        self.assertIn("20-sitemap.php failed (exit 3)", whole["log"])
        self.assertIn("https://***@x.example/?token=***", whole["log"])
        first = self.ts.session_log_range(session["id"], 0, 400)
        self.assertFalse(first["eof"])
        self.assertTrue(first["log"].endswith("\n") and first["next_offset"] <= 400, "whole lines")
        following = self.ts.session_log_range(session["id"], first["next_offset"], self.ts.LOG_PAGE_MAX)
        self.assertEqual(first["log"] + following["log"], whole["log"], "pages join up")
        tail = self.ts.session_log_range(session["id"], None, 200)
        self.assertTrue(tail["log"].endswith("its output is above\n") and tail["eof"])
        self.assertEqual(tail["next_offset"], size)
        self.assertTrue(tail["log"].startswith(("==>", "Search", "fetching", "after-load")) or tail["offset"] == 0,
                        "the last page starts with a whole line")
        self.assertEqual(self.answer_of("session-log", f"--id={session['id']}")["status"], 403)
        self.assertIn("Search index", self.answer_of("session-log", f"--id={session['id']}", "--manage")["log"])
        self.assertEqual(self.answer_of("session-log", f"--id={session['id']}", "--manage", "--limit=0")["status"], 400)
        self.ts.destroy(session["id"], "t")
        self.ts.destroy_worker(session["id"])
        ended = self.ts.session_log_range(session["id"], None, self.ts.LOG_PAGE)
        self.assertIn("20-sitemap.php failed", ended["log"], "an ended session's log from the history")
        self.refused(404, self.ts.session_log_range, "ts-000000000000", 0, 10)

    def answer_of(self, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            try:
                self.ts.dispatch(self.ts.parser(internal=True).parse_args(list(arguments)))
            except self.ts.Refusal as refusal:
                return refusal.answer
        return json.loads(output.getvalue())

    def test_the_settings_are_described_checked_and_written_by_root_only(self):
        self.config("TEST_BUILD_CACHE_GB=abc\nTEST_OLD_THING=1\n# a comment\n")
        view = self.ts.settings_view()
        rows = {row["key"]: row for row in view["settings"]}
        for key in (*self.ts.DEFAULTS, "TEST_HOST_ROLE", "TEST_DOCKER_HOST", "TEST_URL_ALPHA_STAGE", "TEST_TRUSTED_REFS_ALPHA"):
            self.assertIn(key, rows)
            self.assertTrue(rows[key]["description"])
        self.assertEqual((rows["TEST_BUILD_CACHE_GB"]["value"], rows["TEST_BUILD_CACHE_GB"]["effective"]), ("abc", 10))
        self.assertIn("whole number", rows["TEST_BUILD_CACHE_GB"]["problem"])
        self.assertEqual(view["unknown"], ["TEST_OLD_THING"])
        self.refused(403, self.ts.settings_set, {"TEST_BUILD_CACHE_GB": "20"})  # not root
        with patch.object(self.ts.os, "geteuid", lambda: 0):
            for changes, message in (({"TEST_BUILD_CACHE_GB": "-1"}, "whole number"), ({"TEST_HOST_ROLE": "maybe"}, "dedicated"),
                                     ({"TEST_URL_ALPHA_STAGE": "javascript:alert(1)"}, "http"),
                                     ({"TEST_TRUSTED_REFS_ALPHA": "--upload-pack=x"}, "branch"),
                                     ({"TEST_NOPE": "1"}, "not a setting"), ({"PATH": "/x"}, "not a setting"),
                                     ({"TEST_RUN_CPUS": "2\nTEST_HOST_ROLE=dedicated"}, "one line"), ({}, "at least one")):
                with self.subTest(changes=changes):
                    self.assertIn(message, self.refused(400, self.ts.settings_set, changes)["error"])
            view = self.ts.settings_set({"TEST_BUILD_CACHE_GB": "20", "TEST_HOST_ROLE": "dedicated",
                                         "TEST_SESSIONS_SHARE_PRODUCTION_HOST": None})
        text = (self.root / "etc/test-sessions.env").read_text()
        self.assertEqual(text, "TEST_OLD_THING=1\n# a comment\nTEST_BUILD_CACHE_GB=20\nTEST_HOST_ROLE=dedicated\n")
        self.assertEqual(oct((self.root / "etc/test-sessions.env").stat().st_mode & 0o777), "0o644")
        self.assertEqual(self.ts.settings()["TEST_BUILD_CACHE_GB"], 20)
        self.assertEqual({row["key"]: row["value"] for row in view["settings"]}["TEST_HOST_ROLE"], "dedicated")


# The remote test host: ssh runs the command here (so rsync's own protocol works through it, into a directory that
# stands for the remote), unless ssh.down says the host cannot be reached.
FAKE_SSH = r"""#!/bin/sh
here=$(dirname "$0")
printf '%s\n' "$*" >> "$here/ssh.log"
while [ $# -gt 0 ]; do case "$1" in -E) client_log=$2; shift 2;; -o|-l|-p) shift 2;; -*) shift;; *) break;; esac; done
host=$1; shift
unset DOCKER_HOST
[ ! -f "$here/ssh.down" ] || { echo "ssh: connect to host $host port 22: Connection refused" >&2; exit 255; }
case "$*" in
  *"make --no-print-directory e2e-install"*)
    if [ -f "$here/drop-handshake" ]; then
        rm "$here/drop-handshake"
        echo "kex_exchange_identification: Connection closed by remote host" >> "$client_log"
        exit 255
    fi;;
  "rsync --server --sender "*"env/"*)
    if [ -f "$here/drop-fetch" ]; then
        rm "$here/drop-fetch"
        echo "kex_exchange_identification: Connection closed by remote host" >&2
        exit 255
    fi;;
esac
# The remote host's memory and disk are the test's, never this machine's.
case "$*" in
  "set -e
export LC_ALL=C
dir="*)
    [ ! -f "$here/$host.down" ] || exit 255
    # Keep the actual probe's Docker, path, tools, load and output checks.
    df() {
        free=$(cat "$here/disk_free_mb" 2>/dev/null || echo 100000)
        printf 'header\na 1 1 %s\nb 1 1 %s\n' "$free" "$free"
    }
    eval "$(printf '%s' "$*" | sed "s|/proc/meminfo|$here/../proc/meminfo|")"
    exit $?;;
  "cat /proc/meminfo") exec cat "$here/../proc/meminfo";;
  "df -Pm "*) printf 'Filesystem 1048576-blocks Used Available Capacity Mounted on\n/dev/fake 1000000 1000 %s 1%% /\n' \
                "$(cat "$here/disk_free_mb" 2>/dev/null || echo 100000)"; exit 0;;
esac
exec sh -c "$*"
"""
# setup's make on the remote: what each target leaves that this host reads back.
REMOTE_MAKE = r"""#!/bin/sh
printf '%s %s\n' "$PWD" "$*" >> "LOG"
case "$2" in
  test-init) mkdir -p .generated/test
             echo '{"memory_mb": 3000, "cpus": 6, "services": ["php-fpm"]}' > .generated/test/session-budget.json
             echo DOMAIN=alpha.test.local >> env/test.env;;
  e2e) mkdir -p .generated/test/data/playwright
       printf '%s' 'REPORT' > .generated/test/data/playwright/report.json;;
esac
exit 0
"""
PASSING = json.dumps({"stats": {"expected": 1, "unexpected": 0, "duration": 1000}, "suites": [
    {"title": "home.spec.ts", "file": "home.spec.ts", "specs": [{"title": "home", "file": "home.spec.ts", "tests": [
        {"status": "expected", "results": [{"status": "passed"}]}]}]}]})


@unittest.skipUnless(shutil.which("rsync"), "a remote test target copies with rsync (bin/prepare-host installs it)")
class RemoteTargetTest(Base):
    """A project whose test target is another Docker host (target.test.env, ssh://): its sessions run there."""

    def setUp(self):
        super().setUp()
        self.remote = self.root / "remote"
        self.remote.mkdir()
        (self.root / "fakebin/ssh").write_text(FAKE_SSH)
        (self.root / "fakebin/ssh").chmod(0o755)
        (self.root / "remotebin").mkdir()
        self.make_log = self.root / "remote-make.log"
        (self.root / "remotebin/make").write_text(REMOTE_MAKE.replace("LOG", str(self.make_log)).replace("REPORT", PASSING))
        (self.root / "remotebin/make").chmod(0o755)
        (self.ts.ROOT / "setup/docker").mkdir(parents=True)
        (self.ts.ROOT / "setup/docker/project.mk").write_text("# setup\n")
        self.pool = f"TEST_HOSTS=ssh://tests@vm.example{self.remote}"
        self.config(self.pool + "\n")

    def hosts(self):
        path = self.root / "fakebin/docker.hosts"
        return path.read_text().splitlines() if path.exists() else []

    def ready(self):
        made = self.ts.create(self.options())[0]
        self.assertEqual(made["host"], "vm.example")
        self.ts.create_worker(made["id"])
        session = self.ts.find_session(made["id"])
        self.assertEqual(session["status"], "ready", (self.ts.SESSIONS / "alpha/log").read_text()[-3000:])
        return session

    def test_remote_sampling_uses_one_ssh_command_instead_of_a_tunnel_per_container(self):
        fake = self.root / "fakebin"
        (fake / "stats.txt").write_text(
            '{"Name":"run-0123456789ab","MemUsage":"2MiB / 2GiB","CPUPerc":"50%"}\n'
            '{"Name":"beta-db","MemUsage":"8MiB / 1GiB","CPUPerc":"90%"}\n')
        with self.ts.on_host(self.ts.test_hosts()["vm.example"]):
            self.assertEqual(self.ts.sample_resources("run-0123456789ab", "alpha-"), {"run-0123456789ab": (2, 50)})
        self.assertFalse(any(" stats " in line for line in self.hosts()))
        self.assertEqual((fake / "ssh.log").read_text().count("docker stats --no-stream"), 1)

    def test_pre_auth_disconnect_retries_but_an_uncertain_command_never_replays(self):
        for error, attempts in (("kex_exchange_identification: Connection closed by remote host", 2),
                                ("Connection to vm.example closed by remote host.", 1),
                                ("Host key verification failed.", 1)):
            failed = subprocess.CompletedProcess([], 255, stdout="", stderr=error)
            ok = subprocess.CompletedProcess([], 0, stdout="ok", stderr="")
            with self.ts.on_host(self.ts.test_hosts()["vm.example"]), patch.object(self.ts.time, "sleep"), \
                    patch.object(self.ts.subprocess, "run", side_effect=[failed, ok]) as run:
                self.assertEqual(self.ts.ssh_answer("true")[0], 0 if attempts == 2 else 255)
                self.assertEqual(run.call_count, attempts)

    def test_make_retries_only_a_handshake_failure_reported_by_the_client(self):
        trigger = self.root / "fakebin/drop-handshake"
        trigger.touch()
        session = self.ready()
        self.assertFalse(trigger.exists())
        self.assertEqual(self.make_log.read_text().count("e2e-install"), 1)
        make = self.root / "remotebin/make"
        make.write_text(make.read_text().replace('case "$2" in', 'echo "kex_exchange_identification: Connection closed '
                                                'by remote host" >&2\nexit 255\ncase "$2" in'))
        with self.ts.on_host(session["remote"]):
            self.assertEqual(self.ts.make(self.root / "log", self.ts.session_app(session), "uncertain"), 255)
        self.assertEqual(self.make_log.read_text().count("uncertain"), 1)

    def test_an_interrupted_fetch_retries_the_copy_without_repeating_install(self):
        make = self.root / "remotebin/make"
        trigger = self.root / "fakebin/drop-fetch"
        make.write_text(make.read_text().replace('case "$2" in', f'case "$2" in\n  e2e-install) touch "{trigger}";;'))
        self.ready()
        self.assertFalse(trigger.exists())
        self.assertEqual(self.make_log.read_text().count("e2e-install"), 1)
        self.assertIn("Connection closed by remote host", (self.ts.SESSIONS / "alpha/log").read_text())

    def test_rsync_retries_only_transport_failures_and_stops_after_three_attempts(self):
        for codes in ([255, 255, 0], [255, 255, 255], [255, 23], [130], [124], [1]):
            with self.subTest(codes=codes), patch.object(self.ts, "run_logged", side_effect=codes) as run, \
                    patch.object(self.ts.time, "sleep") as sleep:
                self.assertEqual(self.ts.rsync(self.root / "log", "a", "b"), codes[-1])
                self.assertEqual(run.call_count, len(codes))
                self.assertEqual(sleep.call_count, len(codes) - 1)

    def test_a_session_runs_on_its_remote_test_target_and_reads_like_a_local_one(self):
        session = self.ready()
        there = self.remote / "test-sessions/alpha"
        self.assertTrue((there / "repo/Makefile").is_file() or (there / "repo/app/Makefile").is_file(), "the trusted tree is there")
        self.assertTrue((self.remote / "setup/docker/project.mk").is_file(), "setup goes with it")
        steps = [line.split()[2] for line in self.make_log.read_text().splitlines()]
        self.assertEqual(steps, ["build", "test-init", "test-prepare", "e2e-install"])
        self.assertTrue(all(line.startswith(str(there)) for line in self.make_log.read_text().splitlines()), "make runs there")
        app = self.ts.session_app(session)
        self.assertIn("DOMAIN=alpha.test.local", (app / "env/test.env").read_text(), "what test-init wrote came back")
        self.assertIn(f"E2E_TESTS_DIRECTORY={there}/content/tests", (app / "env/test.env").read_text(), "the remote's own paths")
        self.assertEqual((session["domain"], session["host"]), ("alpha.test.local", "vm.example"))
        self.assertTrue(any(line.startswith("ssh://tests@vm.example network") for line in self.hosts()), "its Docker is there")
        run, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
        self.ts.run_worker(run["id"])
        ended = self.ts.public_run(self.ts.find_run(run["id"]))
        self.assertEqual((ended["status"], ended["summary"]["passed"], ended["host"]), ("passed", 1, "vm.example"),
                         (self.ts.run_dir(run["id"]) / "log").read_text()[-3000:])
        self.assertTrue(any("events --filter event=oom" in line and line.startswith("ssh://tests@vm.example") for line in self.hosts()))
        self.refused(400, self.ts.start_run, {"target": "test", "session": session["id"], "storage_states": {"admin": "x"}},
                     "t", True, {"admin": "{}"}, reason="storage_state_unsupported")
        # The host goes away: the teardown says so and stays to be tried again; nothing is reported as gone.
        (self.root / "fakebin/ssh.down").write_text("")
        self.ts.destroy(session["id"], "t", wait=True)
        stuck = self.ts.find_session(session["id"])
        self.assertEqual(stuck["status"], "destroying")
        self.assertIn("vm.example cannot be reached", stuck["cleanup"])
        self.assertTrue(there.exists())
        (self.root / "fakebin/ssh.down").unlink()
        self.ts.destroy_worker(session["id"])
        self.assertEqual(self.ts.find_session(session["id"])["status"], "destroyed")
        self.assertFalse(there.exists(), "its copy on the remote is removed")
        self.assertTrue(any(line.startswith("ssh://tests@vm.example compose -p alpha-") and " down " in line for line in self.hosts()))

    def test_a_database_reset_runs_its_make_on_the_remote_target_as_the_create_does(self):
        session = self.ready()
        before = self.make_log.read_text().splitlines()
        self.ts.reset_db(session["id"], "t")
        self.ts.HOST.clear()
        self.ts.reset_db_worker(session["id"])
        after = self.ts.find_session(session["id"])
        self.assertEqual((after["status"], after["step"], after["db_resets"]), ("ready", None, 1),
                         (self.ts.SESSIONS / "alpha/log").read_text()[-3000:])
        added = self.make_log.read_text().splitlines()[len(before):]
        self.assertEqual([line.split()[2] for line in added], ["test-prepare"])
        there = self.remote / "test-sessions/alpha"
        self.assertTrue(all(line.startswith(str(there)) for line in added), "make runs there")
        self.assertIn("set=dev", added[0])
        self.assertTrue(any(line.startswith("ssh://tests@vm.example network") for line in self.hosts()), "its Docker is there")

    def test_root_owned_files_of_a_remote_copy_are_removed_through_a_container_there(self):
        session = self.ready()
        there = self.remote / "test-sessions/alpha"
        locked = there / "content/written-as-root"
        locked.mkdir(parents=True)
        (locked / "cache.bin").write_text("x")
        locked.chmod(0o555)  # the login user cannot remove what is in it (a container wrote it as root)
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o755))
        (self.root / "fakebin/images.txt").write_text("playwright-1.61.1-s0123456789ab:latest\n")
        self.ts.destroy(session["id"], "t", wait=True)
        self.assertEqual(self.ts.find_session(session["id"])["status"], "destroyed",
                         (self.ts.SESSIONS / ".history" / f"{session['id']}.log").read_text()[-2000:]
                         if (self.ts.SESSIONS / ".history" / f"{session['id']}.log").exists() else "")
        self.assertFalse(there.exists())
        removal = [line for line in self.hosts() if "--entrypoint find" in line]
        self.assertEqual(len(removal), 1, self.hosts())
        self.assertTrue(removal[0].startswith("ssh://tests@vm.example run --rm --network none --user 0 --security-opt "
                                              "no-new-privileges:true"), "on the remote's daemon, confined")
        self.assertIn(f"--volume {there}:/target", removal[0], "it sees that directory only")

    def test_an_unreachable_host_is_said_and_never_destroys_by_a_floor_it_cannot_read(self):
        session = self.ready()
        (self.root / "fakebin/ssh.down").write_text("")
        self.ts.reconcile()
        seen = self.ts.find_session(session["id"])
        self.assertEqual(seen["status"], "ready")
        self.assertIn("vm.example cannot be reached", self.ts.public_session(seen)["host_problem"])
        (self.root / "fakebin/ssh.down").unlink()
        self.ts.reconcile()
        self.assertIsNone(self.ts.public_session(self.ts.find_session(session["id"]))["host_problem"])

    def test_the_shop_logs_of_a_remote_session_are_read_on_its_host_without_leaving_its_copy(self):
        session = self.ready()
        logs = self.remote / "test-sessions/alpha/repo/app/.generated/test/app/var/logs"
        logs.mkdir(parents=True)
        (logs / "prod.log").write_text("[2026-12-09 10:00:00] app.ERROR: remote failure password=hunter2 [] []\n#0 {main}\n"
                                       "[2026-12-09 10:00:01] app.INFO: fine [] []\n")
        outside = self.root / "outside.log"
        outside.write_text("[2026-12-09 10:00:00] app.ERROR: outside secret [] []\n")
        (logs / "link.log").symlink_to(outside)
        (self.root / "fakebin/stack.ids").write_text("c1\n")
        (self.root / "fakebin/stack.inspect").write_text("/alpha-x-test-php-fpm\trunning\t0\tfalse\t0\t2026-12-09T09:00:00Z\n")
        (self.root / "fakebin/fpm.log").write_text("2026-12-09T10:05:00.000000000Z PHP Fatal error:  boom\n")
        answer = self.ts.session_shop_logs(session["id"], "2026-12-09T10:00:00Z")
        files = {item["name"]: item for item in answer["files"]}
        self.assertEqual(files["var/logs/prod.log"]["lines"], ["[2026-12-09 10:00:00] app.ERROR: remote failure password=*** [] []",
                                                              "#0 {main}"])
        self.assertNotIn("var/logs/link.log", files, "a link out of the copy is not followed there either")
        self.assertNotIn("outside secret", json.dumps(answer))
        self.assertEqual(files["docker:alpha-x-test-php-fpm"]["lines"][0][-22:], "PHP Fatal error:  boom")
        self.assertTrue(any(line.startswith("ssh://tests@vm.example logs --timestamps") for line in self.hosts()),
                        "the container's output comes from that host's Docker")
        self.assertIn("tests@vm.example", (self.root / "fakebin/ssh.log").read_text())
        (self.root / "fakebin/ssh.down").write_text("")
        down = self.ts.session_shop_logs(session["id"])
        self.assertEqual([item["name"] for item in down["files"]], ["docker:alpha-x-test-php-fpm"])
        self.assertIn("vm.example could not be reached", down["note"])

    def test_a_remote_host_that_also_deploys_needs_the_operators_acceptance(self):
        other = self.ts.PROJECTS / "beta"
        other.mkdir()
        (other / "target.prod.env").write_text("DEPLOY_CONTEXT=setup-beta-prod\nDEPLOY_SSH=deploy@VM.example\nDEPLOY_PATH=/home/deploy/beta\n")
        answer = self.refused(503, self.ts.create, self.options(), reason="host_unconfigured")
        self.assertIn("vm.example is also a deploy target (beta prod)", answer["error"])
        self.assertFalse(self.ts.check_host("alpha")["ok"])
        self.config(self.pool + "\nTEST_SHARED_HOSTS=vm.example\n")
        self.assertEqual(self.ts.create(self.options())[0]["host"], "vm.example")
        checks = {item["name"]: item for item in self.ts.check_host()["hosts"][0]["checks"]}
        self.assertTrue(checks["ssh"]["ok"] and checks["separation"]["ok"] and checks["docker"]["ok"], checks)
        self.assertEqual(self.ts.deploy_signals(), ["beta has a deploy target (target.prod.env)"],
                         "alpha's test target is never a deploy signal")

    def test_every_gate_reads_the_injected_memory_and_disk_never_this_machines(self):
        """A host with 512 MB available (or 10 MB of disk) is refused by its numbers, here and on a remote target; with
        plenty it passes, whatever the machine running the tests has (a production host's health check included)."""
        (self.root / "proc/meminfo").write_text("MemTotal: 1048576 kB\nMemAvailable: 524288 kB\n")
        answer = self.refused(409, self.ts.create, self.options(), reason="memory")
        self.assertIn("512 MB available", answer["error"], "the remote's MemAvailable is the injected one")
        self.config("TEST_HOSTS=local\n")
        self.assertIn("512 MB available", self.refused(409, self.ts.create, self.options(), reason="memory")["error"])
        (self.root / "proc/meminfo").write_text("MemTotal: 268435456 kB\nMemAvailable: 268435456 kB\n")
        with patch.dict(os.environ, {"SETUP_SERVER_DISK_FREE_MB": "10"}):
            self.assertIn("10 MB", self.refused(409, self.ts.create, self.options(), reason="disk")["error"])
        self.config(self.pool + "\n")
        (self.root / "fakebin/disk_free_mb").write_text("10")
        self.assertIn("10 MB", self.refused(409, self.ts.create, self.options(), reason="disk")["error"])
        (self.root / "fakebin/disk_free_mb").unlink()
        self.assertEqual(self.ts.create(self.options())[0]["status"], "creating", "plenty injected: it passes anywhere")

    def test_two_creates_racing_for_the_same_hosts_get_isolated_sessions_and_run_slots(self):
        second = self.root / "other"
        self.config(self.pool + f" ssh://tests@second.example{second}\n")
        barrier = Barrier(2)
        def simultaneous(hosts):
            barrier.wait(timeout=10)
            return {name: (16000, 64000, 0, 8) for name in hosts}

        def create(client):
            return self.ts.create(self.options(client_run_id=client))[0]

        newer = FreshBuildRootTest.push_master(self, "app/tests/playwright/new.spec.ts", "// newer\n")
        with patch.object(self.ts, "probe_hosts", simultaneous), ThreadPoolExecutor(max_workers=2) as workers:
            made = list(workers.map(create, ("first", "second")))
        self.assertEqual({s["host"] for s in made}, {"vm.example", "second.example"})
        self.assertEqual({s["env_commit"] for s in made}, {newer})
        self.assertEqual(create("second")["id"], made[1]["id"])
        self.refused(409, create, "third", reason="session_exists")
        locations = {"vm.example": self.remote, "second.example": second}
        sessions, runs, copies = [], [], []
        for record in made:
            sid = record["id"]
            with self.ts.on_host({}):
                self.ts.create_worker(sid)
            session = self.ts.find_session(sid)
            self.assertEqual(session["status"], "ready", session.get("error"))
            sessions.append(session)
            directory = self.ts.session_dir("alpha", sid)
            copies.append(locations[session["host"]] / "test-sessions" / directory.name)
            self.assertIn(str(copies[-1]), (self.ts.session_app(session) / "env/test.env").read_text())
            run, _ = self.ts.start_run({"target": "test", "session": sid, "client_run_id": "job-" + sid}, "t", True, {})
            self.assertEqual(self.ts.slot_holder(sid)["id"], run["id"])
            runs.append(run)
        self.assertNotEqual(self.ts.session_app(sessions[0]), self.ts.session_app(sessions[1]))
        self.assertNotEqual(self.ts.session_name(sessions[0]), self.ts.session_name(sessions[1]))
        a, b = [s["id"] for s in sessions]
        self.refused(409, self.ts.start_run, {"target": "test", "session": b, "client_run_id": "job-" + a},
                     "t", True, {}, reason="client_run_id_conflict")
        for run in runs:
            with self.ts.on_host({}):
                self.ts.run_worker(run["id"])
            self.assertEqual(self.ts.find_run(run["id"])["status"], "passed")
        self.config("TEST_HOSTS=local\n")
        import fcntl
        with open(self.ts.SESSIONS / ".alpha.destroy.lock", "a") as legacy, \
                open(self.ts.session_dir("alpha", b) / ".destroy.lock", "a") as sibling:
            for handle in (legacy, sibling):
                fcntl.flock(handle, fcntl.LOCK_EX)
            self.ts.destroy(a, "t", wait=True)
        self.assertFalse(copies[0].exists())
        self.assertTrue(copies[1].exists())
        self.assertEqual(self.ts.find_session(b)["status"], "ready")
        self.assertTrue(self.ts.session_app(sessions[1]).exists())
        self.ts.destroy(b, "t", wait=True)
        self.assertFalse(copies[1].exists())

    def test_host_load_is_normalized_by_cpu_count_and_disk_by_the_tighter_filesystem(self):
        remote = self.ts.test_hosts()["vm.example"]
        response = subprocess.CompletedProcess([], 0, stdout="28.2.0\n9000\n40000\n16000\n4.0\n8\n")
        with patch.object(self.ts.subprocess, "run", return_value=response):
            self.assertEqual(self.ts.probe_host(remote), (9000, 16000, 0.5, 8))
        with patch.object(os, "getloadavg", return_value=(2, 0, 0)), patch.object(os, "cpu_count", return_value=4):
            self.assertEqual(self.ts.probe_host({})[2], 0.5)

    def test_placement_prefers_cpu_room_over_extra_memory_on_a_saturated_host(self):
        self.config(self.pool + " local\n")
        free = self.ts.test_hosts()
        (self.root / "proc/meminfo").write_text("MemAvailable: 30720000 kB\n")

        def place(load, cores, memory):
            reply = subprocess.CompletedProcess([], 0, stdout=f"28.2.0\n{memory}\n90000\n90000\n{load}\n{cores}\n")
            with patch.object(self.ts.subprocess, "run", return_value=reply):
                remote = self.ts.probe_host(free["vm.example"])
            with patch.object(os, "getloadavg", return_value=(3, 0, 0)), patch.object(os, "cpu_count", return_value=12):
                local = self.ts.probe_host({})
            return self.ts.choose_host(free, {"local": local, "vm.example": remote}, [], False)[0]
        self.assertEqual(place(1, 4, 30000), {})
        self.assertEqual(place(14, 4, 200000), {})
        self.assertEqual(place(0, 12, 30000)["host"], "vm.example")

    def test_placement_balances_load_and_admits_waiters_only_as_a_last_resort(self):
        self.config(self.pool + " local\n")
        free = self.ts.test_hosts()
        def place(cpu=0, disk=90000, memory=18000, records=(), other=18000, wait=False):
            probes = {"vm.example": (memory, disk, cpu, 8), "local": (other, 90000, 0.3, 8)}
            remote, _, pending = self.ts.choose_host(free, probes, records, wait)
            return remote.get("host", "local"), bool(pending)

        self.refused(409, self.ts.choose_host, free, {}, [], False, reason="pool_changed")
        self.assertEqual(place(), ("vm.example", False))
        self.assertEqual(place(cpu=3), ("local", False))
        with patch.object(self.ts, "slot_holder", return_value={"cpus": 8}):
            self.assertEqual(place(memory=200000, other=9000, records=[
                {"host": "vm.example", "id": "ts-0123456789ab", "status": "ready"}]), ("local", False))
        self.assertEqual(place(records=[{"host": "vm.example", "id": "ts-0123456789ab", "active_run": "busy",
                                         "status": "ready"}]), ("local", False))
        self.assertEqual(place(disk=1), ("local", False))
        self.assertEqual(place(memory=1, wait=True), ("local", False))
        waiter = {"host": "vm.example", "id": "ts-0123456789ab", "status": "pending_memory"}
        self.assertEqual(place(memory=99000, records=[waiter], wait=True), ("local", False))
        refusal = self.refused(409, place, other=1, records=[waiter], reason="memory")
        self.assertEqual(refusal["waiting_sessions"], 1)
        self.assertNotIn("available_mb", refusal)
        self.assertEqual(place(other=1, records=[waiter], wait=True), ("vm.example", True))
        self.assertEqual(place(memory=1, other=1, wait=True), ("vm.example", True))
        self.refused(409, place, memory=1, other=1, reason="memory")
        self.refused(409, place, memory=9000, other=1, records=[
            {"host": "vm.example", "memory_mb": 8500, "status": "creating"}], reason="memory")

    def test_unreachable_hosts_are_skipped_and_never_rerouted_outside_the_pool(self):
        self.config(self.pool + f" ssh://tests@second.example{self.root}/second\n")
        (self.root / "fakebin/tests@vm.example.down").touch()
        checks = self.ts.check_host()
        self.assertEqual([host["ok"] for host in checks["hosts"]], [False, True])
        self.assertEqual(self.ts.create(self.options())[0]["host"], "second.example")
        self.refused(503, self.ts.create, self.options(), reason="gate_unknown")

    def test_pending_sessions_share_one_probe_and_show_host_failures_until_recovery(self):
        shutil.copytree(self.project, self.ts.PROJECTS / "beta")
        memory = self.root / "proc/meminfo"
        memory.write_text("MemAvailable: 1000000 kB\n")
        ids = [self.ts.create(self.options(project=name, wait_for_memory=True))[0]["id"] for name in ("alpha", "beta")]
        (self.root / "fakebin/ssh.down").touch()
        with patch.object(self.ts, "probe_host", wraps=self.ts.probe_host) as probe:
            self.ts.reconcile_pending_sessions(None)
            self.assertEqual(probe.call_count, 1)
        for sid in ids:
            session = self.ts.find_session(sid)
            self.assertIn("vm.example", session["pending_memory_reason"])
            self.assertEqual(session["status"], "pending_memory")
        (self.root / "fakebin/ssh.down").unlink()
        memory.write_text("MemAvailable: 30000000 kB\n")
        self.ts.reconcile_pending_sessions(None)
        for sid in ids:
            self.assertEqual(self.ts.find_session(sid)["status"], "creating")
            self.assertIsNone(self.ts.find_session(sid).get("host_problem"))

    def test_waiter_moves_to_free_host_with_its_profile_and_starts_once(self):
        self.config(self.pool + " local\nTEST_HOST_RESOURCES=vm.example:php_memory_mb=1024,php_cpus=2,"
                    "playwright_memory_mb=1536,cache_mode=off,tmpfs=off\n")
        probes = {"local": (4000, 90000, 0, 8), "vm.example": (500, 90000, 0, 8)}
        opts = self.options(wait_for_memory=True, client_run_id="request", mock_memory_mb=1536)
        with patch.object(self.ts, "probe_hosts", return_value=probes):
            queued = self.ts.create(opts)[0]
            self.assertEqual((queued["status"], queued["host"]), ("pending_memory", "local"))
            sid = queued["id"]
            probes["vm.example"] = (16000, 90000, 0, 8)
            self.ts.reconcile_pending_sessions(None)
            self.ts.reconcile_pending_sessions(None)
        self.assertEqual(self.detached, [("create-worker", f"--id={sid}")])
        placed = self.ts.find_session(sid)
        self.assertEqual(placed["remote"], self.ts.test_hosts()["vm.example"])
        self.assertEqual(placed["host"], "vm.example")
        self.assertEqual(placed["status"], "creating")
        self.assertEqual(placed["audit"][-1]["previous_host"], "local")
        self.assertEqual(placed["audit"][-1]["host"], "vm.example")
        self.assertEqual(placed["memory_mb"], self.ts.session_memory_mb(self.ts.creation_limits("vm.example", 1536)))
        self.assertEqual((placed["php_cpus"], placed["php_memory_mb"], placed["playwright_memory_mb"],
                          placed["mock_memory_mb"], placed["cache_mode"]), (2, 1024, 1536, 1536, "off"))
        self.assertEqual(self.ts.create(opts)[0]["id"], sid)
        self.ts.create_worker(sid)
        self.assertEqual(self.ts.find_session(sid)["status"], "ready")
        self.assertTrue((self.remote / "test-sessions" / f"alpha.{sid}" / "repo/app/Makefile").is_file())

    def test_an_older_waiter_keeps_its_place_but_does_not_block_another_free_host(self):
        self.config(self.pool + " local\n")
        for project in ("beta", "gamma"):
            shutil.copytree(self.project, self.ts.PROJECTS / project)
        probes = {"local": (1000, 90000, 0, 8), "vm.example": (16000, 90000, 0, 8)}
        with patch.object(self.ts, "probe_hosts", return_value=probes):
            existing = self.ts.create(self.options())[0]
            self.ts.update_session("alpha", existing["id"], status="destroying")
            probes.update({"local": (5000, 90000, 0, 8), "vm.example": (500, 90000, 0, 8)})
            first, second, third = [self.ts.create(self.options(project=name, wait_for_memory=True))[0]
                                    for name in ("alpha", "beta", "gamma")]
            self.assertTrue(all(s["host"] == "local" for s in (first, second, third)))
            self.detached.clear()
            probes["vm.example"] = (8500, 90000, 0, 8)
            self.ts.reconcile_pending_sessions(None)
        self.assertEqual(self.detached, [("create-worker", "--id=" + second["id"])])
        self.assertEqual(self.ts.find_session(second["id"])["host"], "vm.example")
        self.assertEqual(self.ts.find_session(existing["id"])["status"], "destroying")
        for item in (first, third):
            self.assertEqual(self.ts.find_session(item["id"])["status"], "pending_memory")

    def test_a_waiter_cannot_start_on_a_removed_host_or_below_the_disk_floor(self):
        memory = self.root / "proc/meminfo"
        memory.write_text("MemAvailable: 1000000 kB\n")
        sid = self.ts.create(self.options(wait_for_memory=True))[0]["id"]
        memory.write_text("MemAvailable: 30000000 kB\n")
        self.config("TEST_HOSTS=none\n")
        self.ts.reconcile_pending_sessions(None)
        self.assertEqual(self.detached, [])
        self.config("TEST_HOSTS=local\n")
        self.ts.reconcile_pending_sessions("low disk")
        self.assertEqual(self.detached, [])
        self.ts.reconcile_pending_sessions(None)
        placed = self.ts.find_session(sid)
        self.assertEqual((placed["status"], placed["host"], placed["remote"]), ("creating", "local", None))

    def test_concurrent_rechecks_can_only_start_a_waiter_once(self):
        self.config(self.pool + " local\n")
        with patch.object(self.ts, "probe_host", return_value=(1000, 90000, 0, 8)):
            sid = self.ts.create(self.options(wait_for_memory=True))[0]["id"]
        barrier = Barrier(2)

        def simultaneous(hosts):
            barrier.wait(timeout=10)
            return {"local": (16000, 90000, 0, 8), "vm.example": (1000, 90000, 0, 8)}

        with patch.object(self.ts, "probe_hosts", simultaneous), ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(self.ts.reconcile_pending_sessions, (None, None)))
        self.assertCountEqual(results, [[], [f"started pending {sid}"]])
        self.assertEqual(self.detached, [("create-worker", "--id=" + sid)])
        self.assertEqual(self.ts.find_session(sid)["host"], "local")

    def test_waiter_rechecks_the_pool_and_reservations_after_probing(self):
        self.config(self.pool + " local\n")
        probes = {"local": (4000, 90000, 0, 8), "vm.example": (500, 90000, 0, 8)}
        with patch.object(self.ts, "probe_hosts", return_value=probes):
            sid = self.ts.create(self.options(wait_for_memory=True))[0]["id"]
        probes["vm.example"] = (16000, 90000, 0, 8)

        def remove_target(hosts):
            self.config("TEST_HOSTS=local\n")
            return probes

        with patch.object(self.ts, "probe_hosts", remove_target):
            self.ts.reconcile_pending_sessions(None)
        self.assertEqual(self.detached, [])
        self.config(self.pool + " local\n")

        def reserve_target(hosts):
            with patch.object(self.ts, "probe_hosts", return_value=probes):
                sibling = self.ts.create(self.options())[0]
            self.assertEqual(sibling["host"], "vm.example")
            return probes

        with patch.object(self.ts, "probe_hosts", reserve_target):
            self.ts.reconcile_pending_sessions(None)
        self.assertEqual(len(self.detached), 1)
        self.assertEqual(self.ts.find_session(sid)["status"], "pending_memory")

    def test_unreachable_host_can_be_replaced_but_never_by_a_full_disk(self):
        self.config(self.pool + " local\nTEST_SESSION_DISK_MB=1024\nTEST_DISK_FLOOR_MB=4096\n")
        probes = {"local": (4000, 90000, 0, 8), "vm.example": (500, 90000, 0, 8)}
        with patch.object(self.ts, "probe_hosts", return_value=probes):
            sid = self.ts.create(self.options(wait_for_memory=True))[0]["id"]
            probes["local"] = self.ts.Refusal(503, "host unavailable", "gate_unknown")
            probes["vm.example"] = (16000, 3000, 0, 8)
            self.ts.reconcile_pending_sessions(None)
            self.assertEqual(self.detached, [])
            self.assertEqual(self.ts.find_session(sid)["host_problem"], "host unavailable")
            probes["vm.example"] = (16000, 90000, 0, 8)
            self.ts.reconcile_pending_sessions(None)
        placed = self.ts.find_session(sid)
        self.assertEqual((placed["status"], placed["host"]), ("creating", "vm.example"))
        self.assertIsNone(placed["host_problem"])

    def test_a_pool_change_preserves_the_original_session_directory(self):
        first = self.ts.create(self.options())[0]
        self.config("TEST_HOSTS=local\n")
        second = self.ts.create(self.options())[0]
        self.assertEqual(second["host"], "local")
        self.assertNotEqual(self.ts.session_dir("alpha", first["id"]), self.ts.session_dir("alpha", second["id"]))
        self.assertEqual(self.ts.find_session(first["id"])["host"], "vm.example")
        self.assertEqual(len(self.ts.sessions()), 2)

    def test_pool_migration_and_configuration(self):
        self.config("")
        self.assertEqual(self.ts.test_hosts(), {"local": {}})
        self.config("TEST_TARGET_DEFAULT=none\n")
        self.assertEqual(self.ts.test_hosts(), {})
        (self.project / "target.test.env").write_text("DEPLOY_SSH=tests@old.example\nDEPLOY_PATH=/x\n")
        for setting in ("", "TEST_TARGET_DEFAULT=none"):
            self.config(setting + "\n")
            refusal = self.refused(503, self.ts.create, self.options(), reason="host_unconfigured")
            self.assertIn("set TEST_HOSTS", refusal["error"])
        self.config("TEST_HOSTS=none\n")
        self.refused(409, self.ts.create, self.options(), reason="no_test_target")
        self.config(self.pool + "\n")
        self.assertEqual(self.ts.create(self.options())[0]["host"], "vm.example")
        for value in ("local local", "none local", "ssh://h/a", "ssh://a@h/", "ssh://a@h/../b", "ssh://a@h/a//b",
                      "ssh://a@h/a ssh://a@H/b", "ssh://a@h/a;ls", "ssh://a@local/path"):
            self.assertTrue(self.ts.setting_problem("TEST_HOSTS", value), value)
            self.config(f"TEST_HOSTS={value}\n")
            self.refused(503, self.ts.test_hosts, reason="host_unconfigured")


EGRESS_FILE = "app/config/autotest/egress-allow.txt"
GOOD_EGRESS = "# fonts\nfonts.googleapis.com:443\n\n*.gstatic.com:443\ncdn.example.com:80\n"
# Each refused as the framework's egressConfig refuses it (an entry per line, comments on their own line only).
BAD_EGRESS = ["fonts.googleapis.com", "fonts.googleapis.com:8443", "fonts.googleapis.com:22", "Fonts.googleapis.com:443",
              "https://fonts.googleapis.com:443", "93.184.216.34:443", "[2606:2800::1]:443", "localhost:443",
              "intranet:443", "shop.local:443", "db.internal:443", "*:443", "*.gstatic.com:443 # fonts",
              "fonts.googleapis.com:443\nfonts.googleapis.com:443"]


class WorkersEgressTest(Base):
    """A run's own workers (its memory follows), and a session's outbound allowlist from its trusted commit."""

    def test_the_allowlist_file_is_validated_as_the_framework_does(self):
        self.assertEqual(self.ts.egress_file_entries(GOOD_EGRESS), ["fonts.googleapis.com:443", "*.gstatic.com:443",
                                                                    "cdn.example.com:80"])
        self.assertEqual(self.ts.egress_file_entries(""), [])
        self.assertEqual(len(BAD_EGRESS), 14)
        for text in BAD_EGRESS:
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, r"line [12]"):
                self.ts.egress_file_entries("# allowed\n" + text if "\n" not in text else text)
        with self.assertRaisesRegex(ValueError, "line 3: .*duplicate of line 1"):
            self.ts.egress_file_entries("a.example.com:443\n\na.example.com:443\n")

    def test_a_session_takes_the_list_of_its_trusted_commit_and_the_host_can_narrow_it(self):
        missing = git(self.project, "rev-parse", "origin/master")
        commit = self.push_branch("master", {EGRESS_FILE: GOOD_EGRESS})
        found = self.ts.session_egress(self.project, commit)
        self.assertEqual((found["entries"], found["commit"], found["path"]),
                         (["fonts.googleapis.com:443", "*.gstatic.com:443", "cdn.example.com:80"], commit,
                          self.ts.in_repo(self.project, EGRESS_FILE)))
        self.config("TEST_EGRESS_DENY=*.gstatic.com:443\n")
        found = self.ts.session_egress(self.project, commit)
        self.assertEqual((found["entries"], found["denied"]), (["fonts.googleapis.com:443", "cdn.example.com:80"], ["*.gstatic.com:443"]))
        self.config("TEST_EGRESS=off\n")
        self.assertEqual(self.ts.session_egress(self.project, commit)["entries"], [], "off: nothing leaves this host")
        self.config("")
        bad = self.push_branch("master", {EGRESS_FILE: "fonts.googleapis.com:443\nshop.local:443\n"})
        answer = self.refused(409, self.ts.create, self.options(), reason="egress_invalid")
        self.assertIn(f"at {bad[:12]}: line 2: 'shop.local:443'", answer["error"])
        self.assertEqual(self.ts.session_egress(self.project, missing)["entries"], [], "no file: closed, as before")

    def make_ready(self, egress_text=None):
        (self.root / "fakebin/images.txt").write_text("playwright-1.61.1-s0123456789ab:latest\n")  # the proxy's image
        if egress_text is not None:
            self.push_branch("master", {EGRESS_FILE: egress_text})
        session, _ = self.ready_session()
        self.assertEqual(session["status"], "ready", (self.ts.SESSIONS / "alpha/log").read_text()[-2000:])
        return session

    def run_with(self, session, request):
        made = []

        def fake_make(log, directory, target, *arguments, **keywords):
            made.append((target, arguments))
            if target == "e2e":
                results = directory / ".generated/test/data/playwright"
                results.mkdir(parents=True, exist_ok=True)
                (results / "report.json").write_text(json.dumps({"stats": {"expected": 1, "unexpected": 0, "duration": 10},
                                                                 "suites": []}))
            return 0
        with patch.object(self.ts, "make", fake_make):
            run, _ = self.ts.start_run({"target": "test", "session": session["id"], **request}, "t", True, {})
            self.ts.run_worker(run["id"])
        return self.ts.public_run(self.ts.find_run(run["id"])), [arguments for target, arguments in made if target == "e2e"][0]

    def test_the_egress_proxy_joins_only_the_internal_networks_of_the_session(self):
        (self.root / "fakebin/networks.txt").write_text("net1\nedge1\n")
        (self.root / "fakebin/internal.edge1").write_text("false\n")
        self.make_ready(GOOD_EGRESS)
        joined = [call.split()[-2] for call in self.docker_calls() if call.startswith("network connect --alias egress ")]
        self.assertEqual(joined, ["net1"], "not the edge network: setup's stack check allows the proxy on the project "
                                           "network and its own only")

    def test_a_session_with_an_allowlist_gets_its_proxy_and_its_runs_the_env_contract(self):
        session = self.make_ready(GOOD_EGRESS)
        self.assertEqual(session["egress"], ["fonts.googleapis.com:443", "*.gstatic.com:443", "cdn.example.com:80"])
        calls = self.docker_calls()
        name = f"alpha-{session['id'][3:]}-egress"
        self.assertTrue(any(call.startswith("network create --label setup.session=") and call.endswith(name) for call in calls))
        started = next(call for call in calls if call.startswith(f"run -d --name {name}"))
        self.assertIn("--label com.docker.compose.project= ", started)
        for part in ("--read-only", "--cap-drop ALL", "no-new-privileges:true", "--user 65534:65534", "--memory 128m",
                     "EGRESS_ALLOW=fonts.googleapis.com:443,*.gstatic.com:443,cdn.example.com:80", "--entrypoint node"):
            self.assertIn(part, started)
        self.assertTrue(any(call.startswith("network connect --alias egress ") for call in calls))
        run, arguments = self.run_with(session, {"workers": 3})

        self.assertIn("run_env=AUTOTEST_WORKERS=3 AUTOTEST_EGRESS_PROXY=http://egress:3128 "
                      "AUTOTEST_EGRESS_ALLOW=fonts.googleapis.com:443,*.gstatic.com:443,cdn.example.com:80", arguments)
        self.assertIn("memory=2048m", arguments, "1024 MB and 512 MB for each further worker")
        self.assertEqual((run["workers"], run["memory_mb"]), (3, 2048))
        self.assertEqual(run["egress"], {"allowed": 0, "refused": 0, "refused_hosts": []})
        self.ts.destroy(session["id"], "t", wait=True)
        self.assertIn(f"network ls -q --filter label=setup.egress={session['id']}", self.docker_calls())

    def test_without_a_list_nothing_changes_and_workers_come_from_the_repo(self):
        self.push_branch("master", {"app/env/common.env": "PROJECT_NAME=alpha\nAUTOTEST_WORKERS_DEFAULT=2\n"})
        session = self.make_ready()
        self.assertIsNone(session["egress"])
        self.assertFalse([call for call in self.docker_calls() if "egress" in call], "no proxy, no egress network")
        run, arguments = self.run_with(session, {})
        self.assertIn("run_env=AUTOTEST_WORKERS=2", arguments, "the project's AUTOTEST_WORKERS_DEFAULT at the trusted commit")
        self.assertFalse([item for item in arguments if "EGRESS" in item])
        self.assertEqual(run["workers"], 2)
        for workers in (0, 9, "2", True, 2.5):
            with self.subTest(workers=workers):
                self.refused(400, self.ts.start_run, {"target": "test", "session": session["id"], "workers": workers}, "t", True, {})
        self.config("TEST_RUN_WORKER_MEMORY_MB=3000\n")
        answer = self.refused(409, self.ts.start_run, {"target": "test", "session": session["id"], "workers": 8}, "t", True, {},
                              reason="memory")
        self.assertIn("a run of 8 workers (22024 MB)", answer["error"], "refused now, not an OOM later")


@unittest.skipUnless(shutil.which("node"), "the egress proxy is a Node program (it runs in the Playwright image)")
class EgressProxyTest(unittest.TestCase):
    """The proxy itself, as a real Node process: what it lets through and what it refuses."""

    def setUp(self):
        import socket
        loader = importlib.machinery.SourceFileLoader("egress_session", str(ROOT / "bin/test-session"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("egress_session", loader))
        with patch.dict(os.environ, {"SETUP_SERVER_ROOT": tempfile.mkdtemp(), "SETUP_SERVER_CONFIG": tempfile.mkdtemp()}):
            loader.exec_module(module)
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()
        hosts = {"public.example.com": ["192.0.43.10"], "home.example.com": ["127.0.0.1"], "lan.example.com": ["192.168.1.5"],
                 "vpn.example.com": ["10.8.0.14"], "cgnat.example.com": ["100.64.1.1"], "meta.example.com": ["169.254.169.254"],
                 "ula.example.com": ["fd00::1"], "linklocal.example.com": ["fe80::1"], "mapped.example.com": ["::ffff:127.0.0.1"],
                 "rebind.example.com": ["192.0.43.10", "127.0.0.1"], "self.example.com": ["192.0.43.99"],
                 "denied.example.com": ["192.0.43.10"], "multicast.example.com": ["224.0.0.1"]}
        allow = ",".join(f"{name}:443" for name in hosts) + ",*.sub.example.com:443"
        self.log = tempfile.TemporaryFile()
        self.process = subprocess.Popen(["node", "-e", module.EGRESS_SCRIPT], stdout=self.log, stderr=subprocess.STDOUT, env={
            **os.environ, "EGRESS_ALLOW": allow, "EGRESS_REFUSE": "denied.example.com:443", "EGRESS_DENY": "192.0.43.99",
            "EGRESS_PORT": str(self.port), "EGRESS_TEST_HOSTS": json.dumps(hosts), "EGRESS_CONNECT_TIMEOUT_MS": "300"})
        self.addCleanup(self.process.wait, 5)
        self.addCleanup(self.process.kill)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.05)

    def ask(self, line):
        import socket
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as connection:
            connection.sendall(line.encode() + b"\r\n\r\n")
            return connection.recv(4096).decode(errors="replace").split("\r\n")[0]

    def decisions(self):
        self.log.seek(0)
        return [json.loads(line) for line in self.log.read().decode().splitlines() if line.startswith("{")]

    def test_only_a_listed_name_at_a_public_address_goes_through(self):
        for host, port in (("home.example.com", 443), ("lan.example.com", 443), ("vpn.example.com", 443),
                           ("cgnat.example.com", 443), ("meta.example.com", 443), ("ula.example.com", 443),
                           ("linklocal.example.com", 443), ("mapped.example.com", 443), ("rebind.example.com", 443),
                           ("self.example.com", 443), ("denied.example.com", 443), ("multicast.example.com", 443),
                           ("other.example.com", 443), ("public.example.com", 22), ("127.0.0.1", 443),
                           ("sub.example.com", 443)):
            with self.subTest(host=host, port=port):
                self.assertIn(" 403 ", self.ask(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}"))
        self.assertIn(" 403 ", self.ask("POST http://public.example.com/ HTTP/1.1\r\nHost: public.example.com"))
        # A listed public name: let through to exactly the address it checked (no second lookup); here nothing answers.
        self.assertNotIn(" 403 ", self.ask("CONNECT public.example.com:443 HTTP/1.1\r\nHost: public.example.com:443"))
        decisions = self.decisions()
        allowed = [item for item in decisions if item.get("allowed") is True]
        self.assertEqual([(item["host"], item["address"]) for item in allowed], [("public.example.com", "192.0.43.10")])
        why = {item["host"]: item["why"] for item in decisions if item.get("allowed") is False}
        self.assertEqual(why["rebind.example.com"], "not public: 127.0.0.1", "any private answer refuses: no rebinding")
        self.assertEqual(why["self.example.com"], "not public: 192.0.43.99", "the session host's own address")
        self.assertEqual(why["denied.example.com"], "denied on this host")
        self.assertEqual(why["sub.example.com"], "not listed", "*.sub.example.com is its subdomains, never the apex")


class FreshBuildRootTest(Base):
    """A session's create fetches the build root first: a project nothing deploys still gets its newest commits."""

    def push_master(self, path, text):
        """A commit on origin's master that the build root has not fetched (no deploy fetches a tests-only project)."""
        (self.work / path).parent.mkdir(parents=True, exist_ok=True)
        (self.work / path).write_text(text)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", path)
        git(self.work, "push", "-q", "origin", "master")
        return git(self.work, "rev-parse", "HEAD")

    def test_a_new_session_takes_the_newest_trusted_commit_without_a_deploy(self):
        registered = git(self.project, "rev-parse", "origin/master")
        newer = self.push_master("app/tests/playwright/new.spec.ts", "// newer\n")
        self.assertEqual(git(self.project, "rev-parse", "origin/master"), registered, "nothing fetched it yet")
        session = self.ts.create(self.options())[0]
        self.assertEqual(session["env_commit"], newer)
        self.assertEqual(git(self.project, "rev-parse", "origin/master"), newer)
        self.assertEqual(git(self.project, "symbolic-ref", "refs/remotes/origin/HEAD"), "refs/remotes/origin/master",
                         "--prune keeps origin/HEAD, which names the deploy branch")
        self.assertEqual(git(self.project, "rev-parse", "HEAD"), registered, "the working tree is never touched")
        state = self.ts.origin_state(self.project)
        self.assertEqual((state["branch"], state["commit"]), ("master", newer))
        self.assertRegex(state["fetched_at"], r"^\d{4}-\d\d-\d\dT")

    def test_a_failed_fetch_creates_nothing_and_a_running_deploy_is_left_alone(self):
        git(self.project, "remote", "set-url", "origin", str(self.root / "gone.git"))
        answer = self.refused(503, self.ts.create, self.options(), reason="fetch_failed")
        self.assertIn("git fetch of alpha failed", answer["error"])
        self.assertFalse((self.ts.SESSIONS / "alpha/session.json").exists())
        with patch.object(self.ts, "deploy_running", lambda root: True):
            notes = self.ts.fetch_build_root(self.project)
        self.assertIn("a deploy of the project is running", notes[0], "never fetched while a deploy fetches")

    def test_the_shop_code_defaults_to_its_repositorys_origin_tip(self):
        code = self.root / "work/code"
        code.mkdir(parents=True)
        (code / "index.php").write_text("<?php 1;")
        git(code, "init", "-q", "-b", "master")
        git(code, "add", "-A")
        git(code, "commit", "-q", "-m", "registered")
        origin = self.root / "origins/code.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(code), str(origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(self.project / "app/public")], check=True)
        (code / "index.php").write_text("<?php 2;")
        git(code, "commit", "-q", "-am", "newer")
        git(code, "push", "-q", str(origin), "master")
        newer = git(code, "rev-parse", "HEAD")
        self.ts.fetch_build_root(self.project)
        self.assertEqual(self.ts.origin_state(self.project)["code"]["commit"], newer)
        content = self.ts.SESSIONS / "alpha/content"
        commit, _, _ = self.ts.shop_code(self.project, self.project, None, content, self.root / "log", {}, None)
        self.assertEqual(commit, newer, "the fetched tip, not the working tree's registration commit")
        self.assertEqual((content / "public/index.php").read_text(), "<?php 2;")


PROGRESS_LOG = ("$ make --no-print-directory e2e json=1\n"
                "Running 5 tests using 1 worker\n"
                "  ✓  1 [unit] › unit/a.spec.ts:1:1 › one (10ms)\n"
                "  ok 2 [unit] › unit/a.spec.ts:2:1 › two (20ms)\n"
                "\n  2 passed (1.2s)\n"
                "Running 8 tests using 3 workers\n"
                "\x1b[32m  ✓  1 [chromium] › tests/FO/x.spec.ts:3:5 › home page (6.6s)\x1b[39m\n"
                "  ✘  2 [chromium] › tests/FO/y.spec.ts:9:1 › cart (3.1s)\n"
                "  x  3 [chromium] › tests/FO/z.spec.ts:2:1 › <script>alert(1)</script> (1.0s)\n"
                "  -  4 [chromium] › tests/skip.spec.ts:1:1 › skipped one\n"
                "     5 [chromium] › tests/run.spec.ts:1:1 › running now\r\x1b[2K  ✓  5 [chromium] › tests/run.spec.ts:1:1 › running now (2s)\n"
                "\x00\xff garbled \x1b[1A\n"
                "  ✓  6 [chromium] › tests/FO/y.spec.ts:9:1 › cart (retry #1) (2.0s)\n"
                "  °  7 [chromium] › tests/f.spec.ts:1:1 › flaky mark (1.5m)\n"
                "     8 [chromium] › tests/w.spec.ts:4:2 › still running\n"
                "  ✓  9 [chro")


class ProgressTest(Base):
    """A run's progress from Playwright's list reporter: read incrementally, generic, never trusting a line."""

    def log_run(self, text, **fields):
        directory = self.ts.run_dir("run-0123456789ab")
        self.ts.write_json(directory / "run.json", {"id": "run-0123456789ab", "kind": "run", "status": "running", "target": "test",
                                                    "project": "alpha", "created_at": 1700000000, **fields})
        (directory / "log").write_bytes(text.encode("utf-8", "surrogateescape") if isinstance(text, str) else text)
        return directory

    def test_every_mark_phases_retries_ansi_and_partial_lines(self):
        directory = self.log_run(PROGRESS_LOG.replace("\xff", ""))
        shown = self.ts.run_progress("run-0123456789ab")
        first, second = shown["phases"]
        self.assertEqual((first["total"], first["done"], first["passed"], first["finished"]), (5, 2, 2, True))
        self.assertEqual({key: second[key] for key in ("total", "workers", "done", "passed", "failed", "skipped", "flaky")},
                         {"total": 8, "workers": 3, "done": 6, "passed": 2, "failed": 1, "skipped": 1, "flaky": 2})
        self.assertEqual(second["running"], ["[chromium] › tests/w.spec.ts:4:2 › still running"], "a TTY's running line")
        self.assertEqual([item["title"] for item in shown["failures"]], ["[chromium] › tests/FO/z.spec.ts:2:1 › <script>alert(1)</script>"],
                         "cart failed, then passed on its retry: flaky, not a failure")
        self.assertEqual((shown["total"], shown["done"]), (13, 8))
        self.assertIsNotNone(shown["eta_s"])
        failure = shown["failures"][0]
        self.assertTrue(PROGRESS_LOG.replace("\xff", "").encode()[failure["at"]:].lstrip().startswith("x  3".encode()),
                        "its place is the byte offset of its line")
        offset = self.ts.read_json(directory / "progress.json")["offset"]
        written = PROGRESS_LOG.replace("\xff", "").encode()
        self.assertEqual((offset, written[offset:]), (written.rfind(b"\n") + 1, "  ✓  9 [chro".encode()), "the partial line waits")
        with open(directory / "log", "a") as handle:
            handle.write("mium] › tests/last.spec.ts:1:1 › last (1s)\n\n  1 failed\n  3 passed\n")
        with patch.object(self.ts, "PROGRESS_READ", 4096):
            final = self.ts.run_progress("run-0123456789ab", final=True)
        phase = final["phases"][1]
        self.assertEqual((phase["done"], phase["passed"], phase["failed"], phase["finished"], phase["state"], final["final"]),
                         (4, 3, 1, True, "finished", True), "the summary lines decide once they come")
        self.assertIsNone(final["eta_s"])
        self.assertEqual(final["last"][0]["title"], "[chromium] › tests/last.spec.ts:1:1 › last")

    def test_summary_only_phases_retries_by_index_and_an_unfinished_run(self):
        lines = ["Running 5 tests using 1 worker", "  5 passed (1.5s)", "Running 44 tests using 1 worker", "  44 passed (25.3s)",
                 "Running 6 tests using 3 workers",
                 "  ✘  1 [c] › a.spec.ts:1:1 › A (1s)", "  ✓  2 [c] › b.spec.ts:1:1 › B (1s)", "  ✘  3 [c] › c.spec.ts:1:1 › C (1s)",
                 "  ✓  7 [c] › a.spec.ts:1:1 › A (retry #1) (1s)", "  ✘  8 [c] › c.spec.ts:1:1 › C (retry #1) (1s)",
                 "  ✘  4 [c] › e.spec.ts:1:1 › E (1s)", "  ✓  4 [c] › e.spec.ts:1:1 › E (1s)", "  -  6 [c] › d.spec.ts:1:1 › D"]
        self.log_run("\n".join(lines) + "\n")
        shown = self.ts.run_progress("run-0123456789ab")
        first, second, third = shown["phases"]
        self.assertEqual([(item["total"], item["done"], item["passed"], item["state"]) for item in (first, second)],
                         [(5, 5, 5, "finished"), (44, 44, 44, "finished")], "a phase with only its summary is finished")
        self.assertEqual({key: third[key] for key in ("done", "passed", "failed", "flaky", "skipped", "state")},
                         {"done": 5, "passed": 2, "failed": 1, "flaky": 1, "skipped": 1, "state": "running"},
                         "each test once: ✘ then ✓ (retry) flaky, ✘ then ✘ failed, a reused index replaces its status")
        self.assertEqual((shown["total"], shown["done"]), (55, 54), "the overall total is the sum of the phases")
        self.assertEqual([item["title"] for item in shown["failures"]], ["[c] › c.spec.ts:1:1 › C"])
        ended = self.ts.run_progress("run-0123456789ab", final=True)
        self.assertEqual(ended["phases"][2]["state"], "incomplete", "a finished run leaves no phase running")
        self.assertEqual(ended["phases"][2]["running"], [])
        self.log_run("\n".join(lines + ["  85 failed", "  657 skipped", "  228 passed (56.9m)"]) + "\n")
        third = self.ts.run_progress("run-0123456789ab", final=True)["phases"][2]
        self.assertEqual((third["passed"], third["failed"], third["skipped"], third["done"], third["state"]),
                         (228, 85, 657, 970, "finished"), "Playwright's own summary is authoritative")

    def test_the_failures_are_one_per_test_and_the_report_decides_once_it_has_ended(self):
        lines = ["Running 4 tests using 2 workers",
                 "  ✘  1 [c] › a.spec.ts:1:1 › A (1s)", "  ✘  2 [c] › c.spec.ts:1:1 › C (1s)",
                 "  ✓  5 [c] › a.spec.ts:1:1 › A (retry #1) (1s)", "  ✘  6 [c] › c.spec.ts:1:1 › C (retry #1) (1s)",
                 "  ✘  3 [c] › e.spec.ts:2:1 › E (1s)", "  ✘  4 [c] › f.spec.ts:2:1 › F (1s)"]
        directory = self.log_run("\n".join(lines) + "\n")
        live = self.ts.run_progress("run-0123456789ab")
        self.assertEqual([item["title"] for item in live["failures"]],
                         ["[c] › c.spec.ts:1:1 › C", "[c] › e.spec.ts:2:1 › E", "[c] › f.spec.ts:2:1 › F"],
                         "C once (failed twice), A not at all (it passed on its retry: flaky)")
        self.assertEqual(live["phases"][0]["flaky"], 1)
        # Playwright's report of the finished run: C and E failed, F timed out (and the log cannot tell more).
        (directory / "tests.json").write_text(json.dumps([
            {"file": "c.spec.ts", "title": "C", "status": "failed"}, {"file": "e.spec.ts", "title": "E", "status": "failed"},
            {"file": "f.spec.ts", "title": "F", "status": "timedOut"}, {"file": "a.spec.ts", "title": "A", "status": "flaky"},
            {"file": "z.spec.ts", "title": "Z", "status": "skipped"}]))
        final = self.ts.run_progress("run-0123456789ab", final=True)
        self.assertEqual([(item["title"], item["at"] is not None) for item in final["failures"]],
                         [("c.spec.ts › C", True), ("e.spec.ts › E", True), ("f.spec.ts › F", True)],
                         "the report's failures, each still at its place in the log")
        at = final["failures"][0]["at"]
        self.assertTrue(("\n".join(lines) + "\n").encode()[at:].lstrip().startswith("✘  6".encode()), "C's last attempt")

    def test_an_older_run_takes_its_failures_from_its_kept_report_and_expected_failures_pass(self):
        """run-02b0534ad186's case: no tests.json (recorded before it), 89 ✘ in the log, 85 failures in the report – the 4
        others expected to fail (test.fail()), which the list reporter marks ✘ (green) and Playwright counts as passed."""
        lines = ["Running 6 tests using 1 worker"]
        lines += [f"  ✘  {number} [c] › f.spec.ts:{number}:1 › fails {number} (1s)" for number in (1, 2)]
        lines += [f"  ✘  {number} [c] › x.spec.ts:{number}:1 › expected to fail {number} (1s)" for number in (3, 4)]
        lines += ["  ✓  5 [c] › p.spec.ts:1:1 › passes (1s)", "  ✘  6 [c] › t.spec.ts:1:1 › slow (1s)",
                  "", "  3 failed", "  3 passed (6s)"]
        directory = self.log_run("\n".join(lines) + "\n", status="failed")
        self.assertEqual(len(self.ts.run_progress("run-0123456789ab")["failures"]), 5, "the log alone: every ✘")
        report = {"stats": {"expected": 3, "unexpected": 3}, "suites": [{"title": "f.spec.ts", "file": "f.spec.ts", "specs": [
            {"title": f"fails {number}", "tests": [{"status": "unexpected", "results": [{"status": "failed"}]}]} for number in (1, 2)]},
            {"title": "x.spec.ts", "file": "x.spec.ts", "specs": [
                {"title": f"expected to fail {number}", "tests": [{"status": "expected", "expectedStatus": "failed",
                                                                    "results": [{"status": "failed"}]}]} for number in (3, 4)]},
            {"title": "t.spec.ts", "file": "t.spec.ts", "specs": [
                {"title": "slow", "tests": [{"status": "unexpected", "results": [{"status": "timedOut"}]}]}]}]}
        (directory / "report.json").write_text(json.dumps(report))
        final = self.ts.run_progress("run-0123456789ab", final=True)
        self.assertEqual([item["title"] for item in final["failures"]], ["f.spec.ts › fails 1", "f.spec.ts › fails 2", "t.spec.ts › slow"],
                         "the report's failures: the list and Playwright's count agree")
        self.assertEqual(final["failed"], len(final["failures"]))
        self.assertTrue(all(item["at"] is not None for item in final["failures"]), "each still at its line in the log")
        green = "\n".join(["Running 2 tests using 1 worker", "\x1b[32m  ✘ \x1b[39m 1 [c] › x.spec.ts:1:1 › expected to fail (1s)",
                           "\x1b[31m  ✘ \x1b[39m 2 [c] › f.spec.ts:1:1 › fails (1s)"]) + "\n"
        self.log_run(green)
        live = self.ts.run_progress("run-0123456789ab")
        self.assertEqual((live["phases"][0]["passed"], live["phases"][0]["failed"]), (1, 1),
                         "a green ✘ (an expected failure) counts as passed, as Playwright counts it")

    def test_no_reporter_lines_garbage_and_a_shrunken_log(self):
        self.log_run(b"$ make e2e-install\nnpm warn something\n\xff\xfe\x00 binary \x1b]0;title\x07\n" +
                     "  ✓  1 not a test line\n".encode())
        shown = self.ts.run_progress("run-0123456789ab")
        self.assertEqual((shown["phases"], shown["total"], shown["failures"]), ([], 0, []), "installing: nothing yet")
        self.log_run("Running 1 test using 1 worker\n  ✓  1 [x] › a.spec.ts:1:1 › a (1s)\n")
        self.assertEqual(self.ts.run_progress("run-0123456789ab")["done"], 1, "a shorter log than the offset starts over")

    def test_the_api_has_it_for_whoever_sees_the_runs_tests_and_a_window_finds_a_failure(self):
        self.log_run(PROGRESS_LOG.replace("\xff", ""))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.ts.dispatch(self.ts.parser(internal=True).parse_args(["run-show", "--id=run-0123456789ab", "--manage"]))
        progress = json.loads(output.getvalue())["run"]["progress"]
        self.assertEqual(progress["failed"], 1)
        self.log_run(PROGRESS_LOG.replace("\xff", ""), roles=["admin"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.ts.dispatch(self.ts.parser(internal=True).parse_args(["run-show", "--id=run-0123456789ab"]))
        self.assertNotIn("progress", json.loads(output.getvalue())["run"], "view sees no titles of a run with storage states")
        window = self.ts.run_log("run-0123456789ab", progress["failures"][0]["at"])
        self.assertIn("<script>alert(1)</script>", window["log"].splitlines()[window["line"]])


def big_report(results):
    """A Playwright report as BETA's: 600 skipped first, then 85 failed (each with a trace), 2 timed out, 1 flaky."""
    (results / "test-results").mkdir(parents=True, exist_ok=True)
    specs = []
    for number in range(600):
        specs.append({"title": f"skipped {number}", "file": "s.spec.ts", "tests": [{"status": "skipped", "results": [{"status": "skipped"}]}]})
    for number in range(85):
        (results / f"test-results/t{number}.zip").write_bytes(b"zip")
        specs.append({"title": f"<b>failed</b> {number}", "file": "f.spec.ts", "tests": [{"status": "unexpected", "results": [
            {"status": "failed", "error": {"message": f"boom {number}"},
             "attachments": [{"name": "trace", "path": f"/e2e/data/test-results/t{number}.zip", "contentType": "application/zip"}]}]}]})
    for number in range(2):
        specs.append({"title": f"slow {number}", "file": "t.spec.ts", "tests": [{"status": "unexpected", "results": [{"status": "timedOut"}]}]})
    specs.append({"title": "flaky one", "file": "k.spec.ts", "tests": [{"status": "flaky", "results": [{"status": "failed"}, {"status": "passed"}]}]})
    report = {"stats": {"expected": 228, "unexpected": 87, "flaky": 1, "skipped": 600, "duration": 3400000},
              "suites": [{"title": "all", "file": "all", "specs": specs}]}
    (results / "report.json").write_text(json.dumps(report))


class RunApiTest(Base):
    """Everything about a run through the API: every test that did not pass (paged, filtered, failures first), every
    artifact (paged, by test), its log (paged bytes), its containers' resources."""

    def finished_run(self):
        identifier = "run-0123456789ab"
        directory = self.ts.run_dir(identifier)
        directory.mkdir(parents=True)
        results = self.root / "results"
        big_report(results)
        limits = self.ts.settings()
        outcome = self.ts.outcome_of(1, results, directory, limits, launched=True)
        self.ts.write_json(directory / "run.json", {"id": identifier, "kind": "run", "status": "running", "target": "test",
                                                    "project": "alpha", "created_at": 1700000000})
        self.ts.update_run(identifier, **outcome)
        return identifier, outcome

    def show(self, *arguments):
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                self.ts.dispatch(self.ts.parser(internal=True).parse_args(list(arguments)))
        except self.ts.Refusal as refusal:
            return refusal.answer
        return json.loads(output.getvalue())

    def test_failures_are_never_crowded_out_and_everything_pages(self):
        identifier, outcome = self.finished_run()
        self.assertEqual(outcome["tests_counts"], {"failed": 85, "timedOut": 2, "interrupted": 0, "flaky": 1, "skipped": 600,
                                                    "passed": 0})
        self.assertEqual([item["status"] for item in outcome["tests"][:3]], ["failed"] * 3, "failures first")
        self.assertEqual(len(outcome["tests"]), 100, "the record keeps a head; tests.json every one")
        run = self.show("run-show", f"--id={identifier}", "--manage")["run"]
        self.assertEqual((run["tests_total"], len(run["tests"]), run["tests_status"]),
                         (88, 88, ["failed", "timedOut", "interrupted", "flaky"]), "default: not passed, not skipped")
        self.assertEqual(sum(1 for item in run["tests"] if item["status"] == "failed"), 85, "all 85 failures")
        page = self.show("run-show", f"--id={identifier}", "--manage", "--status=skipped", "--offset=550", "--limit=100")["run"]
        self.assertEqual((page["tests_total"], len(page["tests"]), page["tests"][0]["title"]), (600, 50, "skipped 550"))
        self.assertEqual(self.show("run-show", f"--id={identifier}", "--manage", "--status=timedOut")["run"]["tests_total"], 2)
        for bad in ("--status=bogus", "--status=failed;x", "--limit=0", "--limit=5000", "--offset=-1"):
            with self.subTest(bad=bad):
                self.assertEqual(self.show("run-show", f"--id={identifier}", "--manage", bad)["status"], 400)
        run = self.show("run-show", f"--id={identifier}", "--manage", "--artifacts-offset=80", "--artifacts-limit=10")["run"]
        self.assertEqual((run["artifacts_total"], len(run["artifacts"])), (85, 5))
        one = run["artifacts"][0]
        by_test = self.show("run-show", f"--id={identifier}", "--manage", f"--test-id={one['test_id']}")["run"]
        self.assertEqual([item["name"] for item in by_test["artifacts"]], [one["name"]], "an artifact names its test")
        self.assertIn(one["name"], next(item for item in self.ts.read_json(self.ts.run_dir(identifier) / "tests.json")
                                        if item["test_id"] == one["test_id"])["artifacts"])

    def test_the_log_pages_by_bytes_in_whole_lines_redacted(self):
        identifier, _ = self.finished_run()
        log = self.ts.run_dir(identifier) / "log"
        log.write_text("line one\nhttps://user:secret@x.example/?token=abc\n\x1b[31mred\x1b[0m line\n" + "x" * 100 + "\npartial")
        first = self.show("run-log", f"--id={identifier}", "--manage", "--offset=0", "--limit=30")
        self.assertEqual((first["log"], first["offset"], first["next_offset"], first["eof"]), ("line one\n", 0, 9, False))
        second = self.show("run-log", f"--id={identifier}", "--manage", f"--offset={first['next_offset']}", "--limit=80")
        self.assertIn("https://***@x.example/?token=***", second["log"])
        self.assertNotIn("secret", second["log"])
        self.assertIn("red line", second["log"], "terminal codes removed")
        rest = self.show("run-log", f"--id={identifier}", "--manage", f"--offset={second['next_offset']}", "--limit=1000000")
        self.assertTrue(rest["eof"])
        self.assertTrue(rest["log"].endswith("partial"), "the end of a finished log, partial line included")
        self.assertEqual(rest["size"], log.stat().st_size)
        self.assertEqual(self.show("run-log", f"--id={identifier}", "--offset=0")["status"], 403, "the log needs manage")
        self.assertEqual(self.show("run-log", f"--id={identifier}", "--manage", "--limit=99999999")["status"], 400)

    def test_resources_keep_their_peaks(self):
        self.assertEqual([self.ts.size_mb(text) for text in ("512MiB", "1.5GiB", "300kB", "x", "12 TB")],
                         [512.0, 1536.0, 0.3, None, None])
        samples = iter([{"run-0123456789ab": (300.0, 120.0), "alpha-x-test-php-fpm": (80.0, 5.0)},
                        {"run-0123456789ab": (900.0, 80.0), "alpha-x-test-php-fpm": (60.0, 9.0)},
                        {"run-0123456789ab": (400.0, 30.0)}])
        directory = self.ts.run_dir("run-0123456789ab")
        directory.mkdir(parents=True)
        with patch.object(self.ts, "sample_resources", lambda *a: next(samples, {})), \
                patch.object(self.ts, "RESOURCE_EVERY", 0.05), patch.object(self.ts, "RESOURCE_FIRST", 0.01):
            with self.ts.resource_watch("run-0123456789ab", "alpha-x-test-") as state:
                for _ in range(100):
                    if state["samples"] >= 3:
                        break
                    time.sleep(0.02)
                live = self.ts.read_json(directory / "resources.json")
        self.assertEqual(live["run"]["peak_memory_mb"], 900.0)
        self.assertEqual((state["run"]["peak_memory_mb"], state["run"]["peak_cpu_percent"], state["run"]["memory_mb"]),
                         (900.0, 120.0, None), "a finished run keeps only its peaks")
        self.assertEqual(state["session"]["alpha-x-test-php-fpm"]["peak_memory_mb"], 80.0)
        (self.root / "fakebin/stats.txt").write_text(
            '{"Name":"run-0123456789ab","MemUsage":"1.2GiB / 2GiB","CPUPerc":"150.5%"}\n'
            '{"Name":"other-prod-php","MemUsage":"9GiB / 9GiB","CPUPerc":"1%"}\nnot json\n')
        self.assertEqual(self.ts.sample_resources("run-0123456789ab", "alpha-x-test-"), {"run-0123456789ab": (1228.8, 150.5)},
                         "only the run's and its session's containers")


class StoppedRunTest(Base):
    """A run stopped by a cancel keeps what Playwright reported; a session outlives its run's timeout."""

    def test_a_cancelled_run_keeps_its_partial_results(self):
        session, _ = self.ready_session()
        holder = {}

        def fake_make(log, directory, target, *arguments, **keywords):
            if target == "e2e":
                results = directory / ".generated/test/data/playwright"
                results.mkdir(parents=True, exist_ok=True)
                (results / "report.json").write_text(json.dumps({"stats": {"expected": 40, "unexpected": 2, "duration": 9000},
                                                                 "suites": []}))
                self.ts.update_run(holder["id"], status="cancelling")  # a cancel came; the interrupted Playwright wrote this
                return 130
            return 0
        with patch.object(self.ts, "make", fake_make):
            run, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            holder["id"] = run["id"]
            self.ts.run_worker(run["id"])
        kept = self.ts.find_run(run["id"])
        self.assertEqual((kept["status"], kept["summary"]["passed"], kept["summary"]["failed"]), ("cancelling", 40, 2))
        self.ts.update_run(run["id"], worker=None, command=None)  # its worker (this test, here) has ended
        ended = self.ts.cancel_run(run["id"], "cancelled by t", "t")
        self.assertEqual((ended["status"], ended["summary"]["passed"], ended["executed"]), ("cancelled", 40, True),
                         "cancelled, with the results of the tests that had run")

    def test_a_busy_session_extends_itself_past_its_maximum_and_ends_its_work_gracefully_at_the_absolute_limit(self):
        session, _ = self.ready_session()
        moment = int(time.time())
        # Created 5 h 55 min ago: 5 min before TEST_SESSION_MAX_MINUTES (360), which a busy session goes past.
        self.ts.update_session("alpha", session["id"], created_at=moment - 355 * 60, expires_at=moment + 300, ttl_minutes=120)
        with patch.object(self.ts, "make", lambda *a, **k: 0):
            run, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            waiting, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
        data = self.ts.find_session(session["id"])
        self.assertGreaterEqual(data["expires_at"], moment + 120 * 60, "its idle time from now, past the 360 minutes")
        self.assertIsNone(self.ts.find_run(run["id"]).get("note"), "it fits before TEST_SESSION_BUSY_MAX_MINUTES (1440)")
        self.ts.update_session("alpha", session["id"], expires_at=moment + 30)
        self.ts.update_run(run["id"], status="running", started_at=moment, worker=None)
        self.ts.reconcile_session_here(self.ts.find_session(session["id"]), self.ts.settings(), None)
        data = self.ts.find_session(session["id"])
        self.assertGreaterEqual(data["expires_at"], moment + 119 * 60, "reconcile keeps a busy session alive")
        self.assertEqual(data["status"], "ready")
        self.assertGreaterEqual(data["auto_extensions"], 2)
        shown = self.ts.public_session(data)
        self.assertEqual((shown["queue"]["running"], shown["queue"]["queued"], shown["queue"]["fits"]), (run["id"], 1, True))
        self.assertIsNotNone(shown["auto_extended_at"])
        self.assertIn("extended automatically while busy", (self.ts.SESSIONS / "alpha/log").read_text())
        # The queue empties: the idle time counts from the end of the last run.
        self.ts.cancel_waiting(waiting["id"], "x")
        self.ts.update_session("alpha", session["id"], expires_at=moment + 60)
        self.ts.update_run(run["id"], status="passed", finished_at=moment)
        self.ts.finish_run(run["id"])
        self.assertGreaterEqual(self.ts.find_session(session["id"])["expires_at"], moment + 119 * 60)
        # At the absolute limit: a queued run that cannot finish is not started, a running one stopped as a timeout is.
        self.config("TEST_SESSION_BUSY_MAX_MINUTES=360\n")
        with patch.object(self.ts, "make", lambda *a, **k: 0):
            answer = self.refused(409, self.ts.start_run, {"target": "test", "session": session["id"]}, "t", True, {},
                                  reason="session_ending")
        self.assertIn("would not finish before its session's limit", answer["error"])
        self.config("TEST_SESSION_BUSY_MAX_MINUTES=420\n")  # 65 min left: a 60-minute run fits, a second one does not
        with patch.object(self.ts, "make", lambda *a, **k: 0):
            first, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            second, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
        self.assertIn("may not finish before its session's limit", self.ts.find_run(second["id"])["note"])
        self.ts.update_run(first["id"], status="running", started_at=moment, worker=None)
        self.config("TEST_SESSION_BUSY_MAX_MINUTES=358\n")  # 3 min left: within SESSION_ENDING_LEAD
        stopped = []
        with patch.object(self.ts, "cancel_run", lambda identifier, why, by=None, final="cancelled": stopped.append(
                (identifier, why, final))):
            done = self.ts.reconcile_session_here(self.ts.find_session(session["id"]), self.ts.settings(), None)
        self.assertIn(f"not started {second['id']} (session ending)", done)
        self.assertEqual([(item[0], item[2]) for item in stopped], [(first["id"], "timed_out")], "its report kept")
        self.assertTrue(stopped[0][1].startswith("session_ending:"))
        ended = self.ts.public_run(self.ts.find_run(second["id"]))
        self.assertEqual((ended["status"], ended["executed"], ended["end_reason"]), ("cancelled", False, "session_ending"))
        self.assertEqual(self.ts.find_run(first["id"])["end_reason"], "session_ending")
        self.config("TEST_SESSION_BUSY_MAX_MINUTES=355\n")  # the absolute limit is now: busy or not, it ends
        self.ts.update_session("alpha", session["id"], expires_at=1)
        self.ts.reconcile_session_here(self.ts.find_session(session["id"]), self.ts.settings(), None)
        self.assertIn(self.ts.find_session(session["id"])["status"], ("expired", "destroying"), "then it expires as before")

    def test_a_manual_extend_never_shortens_a_session_that_extended_itself(self):
        session, _ = self.ready_session()
        moment = int(time.time())
        self.ts.update_session("alpha", session["id"], created_at=moment - 400 * 60, expires_at=moment + 3600)
        self.assertEqual(self.ts.extend(session["id"], 10)["expires_at"], self.ts.public_session(
            self.ts.find_session(session["id"]))["expires_at"])
        self.assertEqual(self.ts.find_session(session["id"])["expires_at"], moment + 3600)


class MediaSetTest(Base):
    """Item 4: a data set's media set: refreshed in the background (setup's make media-set from ENV=prod), listed with
    its age and size, copied into a session of that data set and passed to its make test-prepare."""

    FAKE_MAKE = """#!/bin/sh
for argument; do case "$argument" in file=*) file="${argument#file=}";; set=*) name="${argument#set=}";; ENV=*) from="${argument#ENV=}";; esac; done
echo "make $* in $PWD"
[ -f env/stage.env ] && echo "env/stage.env: $(tr '\n' '|' < env/stage.env)"
echo "lock=${SETUP_TEST_LOCK:-}"
[ -f "$(dirname "$0")/make.fail" ] && { echo "rsync: connection refused"; exit 2; }
printf 'media' > "$file"
printf '{"set": "%s", "from": "%s", "files": 3, "bytes": 1234, "images": 2, "languages": ["lt-LT"]}' "$name" "$from" > "$file.json"
"""

    def make_script(self):
        make = self.root / "fakebin/make"
        make.write_text(self.FAKE_MAKE)
        make.chmod(0o755)
        (self.project / "app/env/prod.env").write_text("DEPLOY_PATH=/srv/shop\n")

    def test_a_refresh_runs_make_media_set_from_live_and_the_set_is_listed(self):
        self.make_script()
        self.refused(403, self.ts.media_refresh, "alpha", "dev", "user:ann", False)
        self.refused(400, self.ts.media_refresh, "alpha", "../x", "user:ann", True)
        self.refused(404, self.ts.media_refresh, "nobody", "dev", "user:ann", True)
        self.assertEqual([(item["project"], item["set"], item["status"]) for item in self.ts.media_list()],
                         [("alpha", "dev", "missing")], "each project's dev set, missing until made")
        shown, started = self.ts.media_refresh("alpha", "dev", "user:ann", True)
        self.assertTrue(started)
        self.assertEqual(self.detached[-1], ("media-worker", "--project=alpha", "--name=dev", "--by=user:ann"))
        self.ts.media_worker("alpha", "dev", "user:ann")
        shown = self.ts.media_view("alpha", "dev")
        self.assertEqual((shown["status"], shown["files"], shown["bytes"], shown["from"], shown["refresh"]["status"],
                          shown["refresh"]["by"]), ("ready", 3, 1234, "prod", "ready", "user:ann"))
        self.assertLess(shown["age_s"], 60)
        log = (self.ts.MEDIA / "alpha/dev.log").read_text()
        self.assertIn(f"media-set ENV=prod set=dev file={self.ts.MEDIA / 'alpha/.dev.new.tar.gz'}", log)
        self.assertIn(f"in {self.project / 'app'}", log, "make runs in the build root's environment repository")

    def test_a_failed_refresh_keeps_the_set_before_it(self):
        self.make_script()
        self.ts.media_refresh("alpha", "dev", "user:ann", True)
        self.ts.media_worker("alpha", "dev", "user:ann")
        (self.root / "fakebin/make.fail").write_text("")
        self.ts.media_refresh("alpha", "dev", "user:bob", True)
        self.ts.media_worker("alpha", "dev", "user:bob")
        shown = self.ts.media_view("alpha", "dev")
        self.assertEqual((shown["status"], shown["refresh"]["status"]), ("ready", "failed"))
        self.assertIn("make media-set failed (exit 2): rsync: connection refused; the media set before it is kept",
                      shown["refresh"]["error"], "the refresh names make's own reason, not only its log")
        self.assertEqual((self.ts.MEDIA / "alpha/dev.tar.gz").read_text(), "media")

    def test_a_failed_refresh_names_setups_error_line(self):
        log = self.ts.MEDIA / "reason.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("earlier run\n")
        start = log.stat().st_size
        with log.open("a") as handle:
            handle.write("2026-01-01T00:00:00Z $ make media-set ENV=prod\n==> media set prod from deploy@192.0.2.1:/srv\n"
                         "Error: The media set would hold 2.0 GB, over MEDIA_SET_MB (1.5 GB); nothing written\n"
                         "make: *** [/srv/setup/docker/project.mk:256: media-set] Error 1\n")
        self.assertEqual(self.ts.media_failure_reason(log, start),
                         "The media set would hold 2.0 GB, over MEDIA_SET_MB (1.5 GB); nothing written")
        self.assertEqual(self.ts.media_failure_reason(log, log.stat().st_size), "")

    def test_a_failed_refresh_shows_rsyncs_last_lines_without_secrets(self):
        self.make_script()
        make = self.root / "fakebin/make"
        token = "k3" * 30
        lines = [*(f'rsync: [sender] send_files failed to open "/srv/shop/img/{number}.jpg": Permission denied (13)'
                   for number in range(1, 5)),
                 'rsync: [sender] link_stat "/srv/shop/upload/a?token=s3cretvalue&password=hunter22" failed: No such file (2)',
                 f'rsync: [sender] link_stat "/srv/shop/{token}" failed: ' + "x" * 900,
                 "rsync error: some files/attrs were not transferred (see previous errors) (code 23) at main.c(1865)",
                 "Error: rsync from deploy@192.0.2.1:/srv/shop failed (exit 23); no media set written"]
        make.write_text("#!/bin/sh\ncat <<'END'\n" + "\n".join(lines) + "\nEND\nexit 2\n")
        self.ts.media_refresh("alpha", "dev", "user:ann", True)
        self.ts.media_worker("alpha", "dev", "user:ann")
        error = self.ts.media_view("alpha", "dev")["refresh"]["error"]
        self.assertIn("make media-set failed (exit 2): rsync from deploy@192.0.2.1:/srv/shop failed (exit 23); no media set "
                      'written / rsync: [sender] send_files failed to open "/srv/shop/img/4.jpg": Permission denied (13) / ', error)
        self.assertIn("(code 23)", error)
        self.assertNotIn("img/3.jpg", error, "the last lines only")
        self.assertNotIn("x" * 300, error, "each line is cut")
        stored = (self.ts.MEDIA / "alpha/dev.state.json").read_text()
        for secret in ("s3cretvalue", "hunter22", token):
            self.assertNotIn(secret, error)
            self.assertNotIn(secret, stored)

    def test_a_refresh_that_died_says_so(self):
        self.ts.media_refresh("alpha", "dev", "user:ann", True)  # the fake detach starts nothing
        shown = self.ts.media_view("alpha", "dev")
        self.assertEqual((shown["status"], shown["refresh"]["status"], shown["refresh"]["error"]),
                         ("failed", "failed", "the refresh stopped without finishing"))

    def test_a_session_gets_its_data_sets_media_set(self):
        _, calls = self.ready_session()
        prepare = next(arguments for target, arguments, _, _ in calls if target == "test-prepare")
        self.assertEqual(prepare, ("set=dev",), "no media set: test-prepare as before")
        self.assertEqual(self.ts.find_session(self.ts.sessions()[0]["id"]).get("media"), {"set": "dev", "present": False})
        self.make_script()
        self.ts.media_refresh("alpha", "dev", "user:ann", True)
        self.ts.media_worker("alpha", "dev", "user:ann")
        self.ts.destroy(self.ts.sessions()[0]["id"], "t")
        self.ts.destroy_worker(self.ts.sessions()[0]["id"])
        session, calls = self.ready_session()
        target, prepare, _, files = next(call for call in calls if call[0] == "test-prepare")
        content = self.ts.SESSIONS / "alpha/content"
        self.assertEqual(prepare, ("set=dev", f"media={content / 'media/media.tar.gz'}"))
        self.assertIn("media/media.tar.gz", files)
        self.assertEqual((session["media"]["files"], session["media"]["bytes"], session["media"]["from"]), (3, 1234, "prod"))
        self.assertEqual((session["media"]["set"], session["media"]["present"]), ("dev", True))
        self.assertEqual(self.ts.public_session(session)["media"]["files"], 3)

    # delta: no data set, its test DB is always the newest STAGE backup, its STAGE a files target never deployed here.
    def backup_project(self):
        common = self.project / "app/env/common.env"
        common.write_text(common.read_text() + "TEST_DB_DEFAULT=backup:stage\n")
        backups = self.project / "app/.generated/backups"
        backups.mkdir(parents=True, exist_ok=True)
        (backups / "worker-stage-20261201T010000Z.sql.gz").write_bytes(b"x")

    def test_an_environments_set_is_made_from_that_environment_and_listed_after_it(self):
        self.make_script()
        self.backup_project()
        (self.project / "app/env/stage.env").write_text("DEPLOY_PATH=/srv/stage\n")
        self.assertEqual([(item["set"], item["kind"], item["from"], item["from_label"], item["status"])
                          for item in self.ts.media_list("alpha")], [("stage", "environment", "stage", "STAGE", "missing")],
                         "the environment TEST_DB_DEFAULT names; no dev row for a project whose default is a backup")
        (self.project / "app/.generated/backups/fresh-prod-20261201T010000Z.sql.gz").write_bytes(b"x")
        self.assertEqual([item["set"] for item in self.ts.media_list("alpha")], ["prod", "stage"],
                         "and every environment with a DB backup here")
        _, started = self.ts.media_refresh("alpha", "stage", "user:ann", True)
        self.assertTrue(started)
        self.ts.media_worker("alpha", "stage", "user:ann")
        shown = self.ts.media_view("alpha", "stage")
        self.assertEqual((shown["status"], shown["from"], shown["kind"], shown["refresh"]["status"]),
                         ("ready", "stage", "environment", "ready"), shown.get("refresh"))
        log = (self.ts.MEDIA / "alpha/stage.log").read_text()
        self.assertIn(f"media-set ENV=stage set=stage file={self.ts.MEDIA / 'alpha/.stage.new.tar.gz'}", log)
        self.assertIn("from ENV=stage (STAGE)", log)
        # A data set's name keeps its set from LIVE.
        self.assertEqual((self.ts.media_source("alpha", "dev"), self.ts.media_view("alpha", "dev")["kind"]), ("prod", "data_set"))

    def test_an_environments_set_needs_setup_with_media_set_v2(self):
        asked = []

        def require(capability="test-session-v7", version="5.13.0", what="test sessions"):
            asked.append(capability)
            if capability == "media-set-v2":
                raise self.ts.Refusal(503, f"setup is too old for {what} (no {capability}, {version}+): bin/update-setup")
        with patch.object(self.ts, "require_setup", require):
            self.ts.media_refresh("alpha", "dev", "user:ann", True)
            self.assertNotIn("media-set-v2", asked, "a data set's set as before")
            self.refused(503, self.ts.media_refresh, "alpha", "stage", "user:ann", True)
        self.assertFalse((self.ts.MEDIA / "alpha/stage.state.json").exists(), "nothing started")

    def test_a_files_target_never_deployed_here_gets_its_env_file_from_the_example_for_the_copy(self):
        import test_backups
        self.make_script()
        self.backup_project()
        (self.project / "target.stage.env").write_text("DEPLOY_MODE=files\nDEPLOY_SSH=shop@203.0.113.7\nDEPLOY_PATH=/home/shop/www\n")
        docker = self.ts.ROOT / "setup/docker"
        docker.mkdir(parents=True)
        (docker / "project_attempts.py").write_text(test_backups.BackupProjectsTest.SETUP_ATTEMPTS)
        (docker / "project_pipeline.py").write_text(test_backups.BackupProjectsTest.SETUP_PIPELINE)
        self.ts.media_refresh("alpha", "stage", "user:ann", True)
        self.ts.media_worker("alpha", "stage", "user:ann")
        shown = self.ts.media_view("alpha", "stage")
        self.assertEqual((shown["status"], shown["refresh"]["status"]), ("ready", "ready"), shown.get("refresh"))
        log = (self.ts.MEDIA / "alpha/stage.log").read_text()
        self.assertIn("env/stage.env is written from its example for this copy", log)
        self.assertIn("env/stage.env: DOMAIN=stage.alpha.example www.stage.alpha.example|# Added by make pipeline-deploy|"
                      "DEPLOY_MODE=files|", log, "make sees the file a deploy would write")
        self.assertIn(f"lock={self.project / 'app/.generated/release/stage/deploy.lock'}", log, "under setup's deploy lock")
        self.assertFalse((self.project / "app/env/stage.env").exists(), "removed after it: stage is still not deployed here")
        # setup before 7.0.0 would read a files target's DEPLOY_PATH/app/stage/public: refused, the set before it kept.
        (self.ts.ROOT / "setup/VERSION").write_text("6.0.0\n")
        self.ts.media_refresh("alpha", "stage", "user:bob", True)
        self.ts.media_worker("alpha", "stage", "user:bob")
        shown = self.ts.media_view("alpha", "stage")
        self.assertEqual((shown["status"], shown["refresh"]["status"]), ("ready", "failed"))
        self.assertIn("update setup to 7.0.0", shown["refresh"]["error"])
        # A Docker environment never deployed here has nothing to copy.
        (self.ts.ROOT / "setup/VERSION").write_text("7.1.0\n")
        (self.project / "target.stage.env").unlink()
        self.ts.media_refresh("alpha", "stage", "user:bob", True)
        self.ts.media_worker("alpha", "stage", "user:bob")
        self.assertIn("no env/stage.env here: STAGE is not deployed from here",
                      self.ts.media_view("alpha", "stage")["refresh"]["error"])

    def test_a_backup_session_gets_its_environments_set_and_says_which(self):
        self.backup_project()

        def create():
            made = self.ts.create(self.options(db=None))[0]
            calls = []

            def fake_make(log, directory, target, *arguments, **keywords):
                budget(directory, target)
                calls.append((target, arguments))
                if target == "test-init":
                    with open(directory / "env/test.env", "a") as handle:
                        handle.write("DOMAIN=alpha.test.local\n")
                return 0
            with patch.object(self.ts, "make", fake_make):
                self.ts.create_worker(made["id"])
            return self.ts.find_session(made["id"]), dict(calls)
        session, calls = create()
        self.assertEqual(session["media"], {"set": "stage", "present": False})
        self.assertEqual(calls["test-prepare"], (f"backup={self.ts.SESSIONS / 'alpha/content/database'}"
                                                 "/worker-stage-20261201T010000Z.sql.gz",))
        self.assertIn("no media set stage for alpha", self.ts.session_log_range(session["id"], None, 65536)["log"])
        self.ts.destroy(session["id"], "t")
        self.ts.destroy_worker(session["id"])
        media = self.ts.MEDIA / "alpha"
        media.mkdir(parents=True, exist_ok=True)
        (media / "stage.tar.gz").write_bytes(b"media")
        (media / "stage.tar.gz.json").write_text(json.dumps({"set": "stage", "from": "stage", "files": 7, "bytes": 99,
                                                              "data_set": False, "paths": ["/img/p/"]}))
        session, calls = create()
        self.assertEqual((session["media"]["set"], session["media"]["present"], session["media"]["from"],
                          session["media"]["files"]), ("stage", True, "stage", 7))
        self.assertEqual(calls["test-prepare"][1], f"media={self.ts.SESSIONS / 'alpha/content/media/media.tar.gz'}")
        self.assertIn("media set stage (from stage): 7 files", self.ts.session_log_range(session["id"], None, 65536)["log"])


class DigestTest(Base):
    """2, 14: the report and its attachments are the container's: read inside the results, bounded."""

    def test_attachments_are_copied_only_as_regular_files_inside_the_results(self):
        results = self.root / "results"
        (results / "test-results/cart").mkdir(parents=True)
        secret = self.root / "prod.env"
        secret.write_text("DATABASE_PASSWORD=secret\n")
        (results / "test-results/cart/trace.zip").write_bytes(b"zip")
        (results / "test-results/cart/link.zip").symlink_to(secret)
        (results / "test-results/sub").symlink_to(self.root)
        os.mkfifo(results / "test-results/cart/fifo")
        paths = ["/e2e/data/test-results/cart/trace.zip", "/e2e/data/../prod.env", "/e2e/data/test-results/cart/link.zip",
                 "/e2e/data/test-results/sub/prod.env", "/e2e/data/test-results/cart/fifo", "/e2e/data/test-results/../../prod.env",
                 "/etc/passwd", 5]
        failed = {"status": "failed", "error": {"message": "x"},
                  "attachments": [{"name": "a", "path": path, "contentType": "application/zip"} for path in paths]}
        report = {"stats": {"unexpected": 1}, "suites": [{"title": "cart.spec.ts", "specs": [
            {"title": "pays", "tests": [{"status": "unexpected", "results": [failed]}]}]}]}
        summary, tests, artifacts = self.ts.digest(report, results, self.root / "artifacts", 1)
        self.assertEqual([item["name"] for item in artifacts], ["001-trace.zip"])
        self.assertEqual(sorted(path.name for path in (self.root / "artifacts").iterdir()), ["001-trace.zip"])

    def test_counts_and_sizes_are_bounded(self):
        results = self.root / "results"
        results.mkdir()
        (results / "a.txt").write_bytes(b"x")
        many = {"status": "failed", "attachments": [{"path": "/e2e/data/a.txt"}] * 300}
        report = {"suites": [{"title": "f", "specs": [{"title": f"t{index}", "tests": [{"status": "unexpected", "results": [many]}]}
                                                      for index in range(600)]}]}
        with patch.object(self.ts, "TESTS_LIMIT", 500):  # the bound itself (20000 tests a run)
            _, tests, artifacts = self.ts.digest(report, results, self.root / "artifacts", 50)
        self.assertEqual((len(tests), len(artifacts)), (500, self.ts.ARTIFACTS_LIMIT))
        (results / "report.json").write_text("{}" + " " * 100)
        with patch.object(self.ts, "REPORT_LIMIT", 50):
            self.assertIsNone(self.ts.read_inside(results, "report.json", self.ts.REPORT_LIMIT))
        os.unlink(results / "report.json")
        (results / "report.json").symlink_to(self.root / "etc")
        directory = self.root / "run"
        directory.mkdir()
        self.assertEqual(self.ts.outcome_of(0, results, directory, self.ts.settings())["status"], "error")

    def test_raw_pass_requires_a_fresh_report_when_requested(self):
        for report in (None, {}, {"run": {"id": "sample"}, "kinds": {"e2e": {"ended": "now"}}}):
            outcome = {"status": "passed"}
            self.ts.reconcile_attempt(outcome, report, ("sample", 1))
            self.assertEqual(outcome["status"], "error")

    def test_only_a_proven_inapplicable_shard_can_complete_without_execution(self):
        attempt = {"number": 2, "complete": True, "passed": True, "shard": "1/2", "notApplicable": True, "results": 2}
        report = {"run": {"id": "sample"}, "gate": {"verdict": "fail"},
                  "kinds": {"e2e": {"ended": "now", "passes": [{}, {}], "exitCode": 0, "attempt": attempt}}}
        for code, shard, count, errors, expected in ((0, "1/2", 2, None, "passed"), (1, "1/2", 2, None, "error"),
                                                       (0, "2/2", 2, None, "error"), (0, "1/2", 0, None, "error"),
                                                       (0, "1/2", 2, ["broken"], "error")):
            outcome = {"status": "error", "summary": {"skipped": count}, "executed": False, "errors": errors}
            self.ts.reconcile_attempt(outcome, report, ("sample", 1), code, shard)
            self.assertEqual(outcome["status"], expected)
            self.assertFalse(outcome["executed"])
            for full in (True, False):
                self.assertEqual(self.ts.public_run(dict(outcome, roles=["user"]), full=full)["release_gate"], "fail")

    def test_parallel_evidence_must_match_a_fresh_attempt_and_only_lists_revisions(self):
        attempt = {"number": 1, "complete": True, "passed": True, "shard": "2/2", "results": 3}
        commits = {"env": "a" * 40, "shop": "sensitive", "other": "b" * 40}
        report = {"run": {"id": "sample", "commits": commits}, "gate": {"verdict": "fail"},
                  "kinds": {"e2e": {"ended": "now", "exitCode": 0, "attempt": attempt}}}
        for previous, shard in ((("sample", 1), "2/2"), (None, "1/2"), (None, None)):
            outcome = {"status": "passed"}
            self.ts.reconcile_attempt(outcome, report, previous, 0, shard)
            self.assertNotIn("shard_evidence", outcome)
        outcome = {"status": "passed", "roles": ["user"]}
        self.ts.reconcile_attempt(outcome, report, None, 0, "2/2")
        for full in (False, True):
            evidence = self.ts.public_run(outcome, full=full)["shard_evidence"]
            self.assertEqual(evidence, {"shard": "2/2", "results": 3, "commits": {"env": "a" * 40},
                                        "passed": True, "complete": True, "not_applicable": False})

    def test_session_scoped_framework_shard_plans_prove_equal_selection_across_distinct_copies(self):
        commits = {"env": "1" * 40, "shop": "2" * 40, "framework": "3" * 40, "setup": "4" * 40, "specs": "5" * 40}
        request = {"project": "alpha", "grep": "^(?=.*(?:cart))", "grep_invert": "(?:slow)",
                   "files": ["alpha.spec.ts"], "projects": ["candidate"]}
        selection = ["--grep=^(?=.*(?:cart))", "--grep-invert=(?:slow)", "alpha.spec.ts", "--project=candidate"]
        revisions = [arg for key in sorted(commits) for arg in ("--commit", key + "=" + commits[key])]
        proofs = []
        for part in (1, 2):
            name = "shop-" + str(part) * 12
            shard = f"{part}/2"
            signature = hashlib.sha256(json.dumps([name, selection, revisions]).encode()).hexdigest()
            plan = {"selection": signature, "total": 2, "finished": [part]}
            attempt = {"shard": shard, "number": 1, "complete": True, "passed": True, "results": 1}
            kind = {"attempt": attempt, "shards": plan, "ended": "now", "exitCode": 0}
            report = {"run": {"project": name, "commits": commits, "id": name}, "kinds": {"e2e": kind},
                      "cases": [{"id": f"alpha#{part}", "kind": "e2e"}], "gate": {"verdict": "fail"}}
            outcome = {"status": "passed"}
            self.ts.reconcile_attempt(outcome, report, None, 0, shard, request, name)
            proofs.append(outcome["shard_evidence"])
            for change in ({"selection": "0" * 64}, {"total": 3}, {"finished": []}):
                altered = dict(kind, shards={**plan, **change})
                self.assertEqual(self.ts.shard_plan(report, altered, attempt, request, name, commits), {})
        self.assertEqual(proofs[0]["selection"], proofs[1]["selection"])
        self.assertNotEqual(proofs[0]["case_hashes"], proofs[1]["case_hashes"])

    def test_current_attempt_and_cumulative_gate_are_separate(self):
        attempt = {"number": 2, "complete": True, "passed": True}
        report = {"run": {"id": "sample"}, "gate": {"verdict": "fail"},
                  "kinds": {"e2e": {"ended": "now", "passes": [{}, {}], "attempt": attempt}}}
        for complete, passed, expected in ((True, True, "passed"), (True, False, "failed"), (False, False, "error")):
            attempt.update(complete=complete, passed=passed)
            outcome = {"status": "passed"}
            self.ts.reconcile_attempt(outcome, report, ("sample", 1))
            self.assertEqual(outcome, {**outcome, "status": expected, "release_gate": "fail"})

    def test_non_failure_outcomes_and_fail_fast(self):
        for name in ("accepted", "environment", "overridden", "excluded", "quarantined", "pending", "n/a", "skipped", "not-run"):
            item = self.ts.case_test({"outcome": name})
            self.assertEqual((item["status"], item["outcome"]), ("skipped", name))
        for name in ("failed", "blocked", "unknown"):
            self.assertEqual(self.ts.case_test({"outcome": name})["status"], "failed")
        results = self.root / "results"
        directory = self.root / "run"
        results.mkdir()
        directory.mkdir()
        spec = {"title": "a", "file": "a.spec.ts", "tests": [{"status": "skipped", "annotations": [{"type": "fail-fast"}],
                                                             "results": [{"status": "skipped"}]}]}
        (results / "report.json").write_text(json.dumps({"stats": {"skipped": 1}, "suites": [{"specs": [spec]}]}))
        with patch.object(self.ts, "RECORD_LIMIT", 1):
            outcome = self.ts.outcome_of(0, results, directory, self.ts.settings())
        self.assertEqual(outcome["not_run"], 1)
        self.assertEqual(outcome["tests"], [])
        self.assertEqual(len(json.loads((directory / "tests.json").read_text())), 1)

    def test_an_outcome_says_why_nothing_ran(self):
        directory = self.root / "run"
        directory.mkdir()
        results = self.root / "results"
        results.mkdir()
        limits = self.ts.settings()
        (results / "report.json").write_text(json.dumps({"suites": [], "stats": {}, "errors": [
            {"message": "Error: No tests found.\nMake sure that arguments are regular expressions; https://bot:pw@git.example/x"}]}))
        outcome = self.ts.outcome_of(1, results, directory, limits)
        self.assertEqual((outcome["status"], outcome["executed"]), ("error", False))
        self.assertTrue(outcome["error"].startswith("Error: No tests found."))
        self.assertIn("https://***@git.example/x", outcome["errors"][0])
        (results / "report.json").write_text(json.dumps({"suites": [], "stats": {}}))
        outcome = self.ts.outcome_of(0, results, directory, limits)
        self.assertEqual((outcome["status"], outcome["executed"]), ("error", False))
        self.assertIn("no test ran", outcome["error"])
        (results / "report.json").write_text(json.dumps({"suites": [], "stats": {"expected": 3}}))
        outcome = self.ts.outcome_of(124, results, directory, limits)
        self.assertEqual((outcome["status"], outcome["executed"], outcome["summary"]["passed"]), ("timed_out", True, 3),
                         "a run stopped by its timeout keeps what had run")
        self.assertIn("TEST_RUN_TIMEOUT_MINUTES (60)", outcome["error"])
        os.unlink(results / "report.json")
        self.assertEqual(self.ts.outcome_of(124, results, directory, limits)["status"], "timed_out")
        (results / "report.json").write_text(json.dumps({"suites": [], "stats": {"expected": 3}}))
        (results / "report.json").write_text(json.dumps({"suites": [], "stats": {"expected": 3},
                                                         "errors": [{"message": "TypeScript: x.ts(3,1): error TS1005"}]}))
        self.assertEqual(self.ts.outcome_of(1, results, directory, limits)["status"], "error")

    def test_redaction(self):
        self.assertEqual(self.ts.redact("GET https://a:b@h/x?session_id=42&q=1 Cookie: sid=1; x=2"),
                         "GET https://***@h/x?session_id=***&q=1 Cookie: ***")


class BusyAndIdempotencyTest(Base):
    """15: the one-run slot does not depend on how many runs there are; runs() survives a removal."""

    def test_an_active_run_behind_many_newer_ones_still_blocks(self):
        first, _ = self.ts.start_run({"target": "stage", "project": "alpha"}, "t", True, {})
        for index in range(210):
            identifier = f"run-{index:012x}"
            self.ts.write_json(self.ts.run_dir(identifier) / "run.json", {"id": identifier, "status": "passed"})
        answer = self.refused(409, self.ts.start_run, {"target": "live", "project": "alpha"}, "t", True, {}, reason="run_active")
        self.assertEqual(answer["run"], first["id"])

    def test_runs_survives_a_run_removed_meanwhile(self):
        self.ts.write_json(self.ts.run_dir("run-000000000001") / "run.json", {"id": "run-000000000001", "status": "passed"})
        gone = self.ts.RUNS / "run-000000000009/run.json"
        real = Path.glob
        with patch.object(Path, "glob", lambda self, pattern: [*real(self, pattern), gone]):
            self.assertEqual([item["id"] for item in self.ts.runs()], ["run-000000000001"])


class TombstoneTest(Base):
    """19: a cancel by client_run_id that arrives before the run it names."""

    def test_a_cancel_before_the_run_exists_keeps_it_from_starting(self):
        first = self.ts.cancel_by_key("alpha", "registry-42", "token:b")
        self.assertEqual(first, {"cancelled": True, "run": None})
        answer = self.refused(409, self.ts.start_run, {"target": "stage", "project": "alpha", "client_run_id": "registry-42"},
                              "token:a", True, {}, reason="cancelled")
        self.assertNotIn("capacity", answer)
        self.assertEqual((self.detached, list(self.ts.RUNS.glob("run-*"))), ([], []), "nothing started")
        self.assertEqual(self.ts.cancel_by_key("alpha", "registry-42", "token:b"), first, "idempotent")
        self.refused(409, self.ts.create, self.options(client_run_id="registry-42"), reason="cancelled")

    def test_a_cancel_of_a_known_key_stops_its_run(self):
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha", "client_run_id": "registry-43"}, "token:a", True, {})
        answer = self.ts.cancel_by_key("alpha", "registry-43", "token:b")
        self.assertEqual((answer["run"]["id"], answer["run"]["status"], answer["run"]["executed"]), (run["id"], "cancelled", False))
        self.assertEqual(self.ts.cancel_by_key("alpha", "registry-43", "token:b"), answer)
        self.refused(409, self.ts.start_run, {"target": "stage", "project": "alpha", "client_run_id": "registry-43"}, "token:c",
                     True, {}, reason="cancelled")
        self.refused(400, self.ts.cancel_by_key, "alpha", "bad key", "t")
        self.refused(404, self.ts.cancel_by_key, "nope", "k", "t")

    def test_a_tombstone_is_kept_two_days(self):
        self.ts.cancel_by_key("alpha", "registry-44", "t")
        path = self.ts.project_key_path("tombstones", "alpha", "registry-44")
        self.ts.reconcile()
        self.assertTrue(path.exists())
        self.ts.write_json(path, {**json.loads(path.read_text()), "at": int(time.time()) - 49 * 3600})
        self.ts.reconcile()
        self.assertFalse(path.exists())


class SessionApiTest(Base):
    def test_only_explicit_full_imports_include_skip_rows_on_create_and_reset(self):
        data = {"db": "backup:prod", "db_backup": {"file": "fresh-full-prod-20260103T010000Z.sql.gz"}}
        place = self.project / "content"
        self.assertEqual(len(self.ts.backup_arguments(data, place)), 1)
        data["db_kind"] = "db"
        with patch.object(self.ts, "require_setup") as check:
            self.assertEqual(self.ts.backup_arguments(data, place)[1], "backup_kind=db")
            self.assertEqual(check.call_args.args[0], "test-backup-kind-v1")
        for name in ("full-stage-20260103T010000Z.sql.gz", "fresh-prod-20260103T010000Z.sql.gz"):
            data["db_backup"]["file"] = name
            with self.assertRaises(RuntimeError):
                self.ts.backup_arguments(data, place)

    def test_select_latest_backup_only_within_the_requested_environment_and_kind(self):
        folder = self.project / "app/.generated/backups"
        folder.mkdir(parents=True, exist_ok=True)
        for i, series in enumerate(("worker-stage", "full-stage", "fresh-stage", "fresh-full-stage", "worker-prod"), 1):
            (folder / f"{series}-2026010{i}T010000Z.sql.gz").write_bytes(b"sample")
        (folder / "worker-stage-20260106T010000Z.sql.gz").touch()
        (folder / "full-stage-20260107T010000Z.sql.gz").symlink_to("worker-prod-20260105T010000Z.sql.gz")
        for kind, prefix in (("db-short", "fresh-stage-20260103"), ("db", "fresh-full-stage-20260104")):
            found = self.ts.newest_db_backup(self.project, "stage", kind)
            self.assertTrue(found["file"].startswith(prefix), found)
            self.assertEqual(found["kind"], kind)
        self.assertIsNone(self.ts.newest_db_backup(self.project, "prod", "db"))
        self.refused(409, self.ts.create, self.options(db="backup:prod", db_kind="db"), reason="no_backup")
        self.refused(400, self.ts.create, self.options(db_kind="db-short"))
        self.refused(400, self.ts.create, self.options(db="backup:prod", db_kind="files"))
        self.refused(409, self.ts.existing_session, {"db": "backup:prod", "db_backup": {"kind": "db"}},
                     "backup:prod", "db-short", reason="client_run_id_conflict")

    def test_extend_never_passes_six_hours_from_creation(self):
        data = self.session(created_at=int(time.time()) - 5 * 3600, expires_at=int(time.time()) + 600)
        shown = self.ts.extend(data["id"], 120)
        self.assertEqual(shown["expires_at"], shown["max_expires_at"])
        self.refused(400, self.ts.extend, data["id"], 0)
        self.session(status="destroyed")
        self.refused(409, self.ts.extend, data["id"], 10)

    def test_a_backup_session_takes_the_newest_backup_of_its_environment(self):
        backups = self.project / "app/.generated/backups"
        backups.mkdir(parents=True, exist_ok=True)
        for name in ("worker-stage-20261201T010000Z.sql.gz", "fresh-stage-20261202T120000Z.sql.gz",
                     "worker-prod-20261203T010000Z.sql.gz", "files-stage-20261204T010000Z.tar.gz", "notes.txt"):
            (backups / name).write_bytes(b"x")
        found = self.ts.newest_db_backup(self.project, "stage")
        self.assertEqual(found["file"], "fresh-stage-20261202T120000Z.sql.gz")
        self.assertEqual(found["created_at"], "2026-12-02T12:00:00Z")
        self.assertIsNone(self.ts.newest_db_backup(self.project, "demo"))

    def test_without_db_the_project_default_is_used(self):
        common = self.project / "app/env/common.env"
        common.write_text(common.read_text() + "TEST_DB_DEFAULT=backup:stage\n")
        options = self.options(db=None)
        self.refused(409, self.ts.create, options, reason="no_backup")
        self.assertEqual(options.db, "backup:stage")

    def test_a_session_is_refused_with_its_reason(self):
        self.refused(409, self.ts.create, self.options(db="backup:prod"), reason="no_backup")
        self.refused(400, self.ts.create, self.options(db="backup:../x"))
        self.refused(400, self.ts.create, self.options(db="dev"))
        self.refused(404, self.ts.create, self.options(project="nope"))
        self.refused(400, self.ts.create, self.options(ttl=361))
        self.config("TEST_SESSION_DISK_MB=999999999\n")
        self.refused(409, self.ts.create, self.options(), reason="disk")
        self.config("")
        lock = self.project / "app/.generated/release/stage/deploy.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("")
        details = lock.stat()
        (self.root / "proc/locks").write_text(
            f"1: FLOCK  ADVISORY  WRITE 1234 {os.major(details.st_dev):02x}:{os.minor(details.st_dev):02x}:{details.st_ino} 0 EOF\n")
        self.refused(409, self.ts.create, self.options(), reason="deploy_locked")
        (self.root / "proc/locks").write_text("")
        made = self.ts.create(self.options())[0]
        self.assertEqual((made["status"], made["project"], made["created_by"]), ("creating", "alpha", "token:agent"))
        self.assertEqual(self.detached, [("create-worker", f"--id={made['id']}")])

    def test_the_environment_address_comes_from_its_domain(self):
        master = git(self.project, "rev-parse", "origin/master")
        self.assertEqual(self.ts.environment_url(self.project, "stage", master), "https://stage.alpha.example")
        self.refused(404, self.ts.environment_url, self.project, "demo", master)
        self.config("TEST_URL_ALPHA_PROD=http://10.0.0.5:8080/\n")
        self.assertEqual(self.ts.environment_url(self.project, "prod", master), "http://10.0.0.5:8080")


def group(command):
    """A process group of its own (as a worker or a command is), recorded as the program records one."""
    process = subprocess.Popen(command, start_new_session=True)
    return process


class RoundThreeTest(Base):
    """Review round 2: each guard below fails its test when removed."""

    # 1
    def test_an_attachment_in_the_posix_root_form_cannot_name_a_host_file(self):
        results = self.root / "results"
        results.mkdir()
        (results / "ok.txt").write_text("ok")
        secret = self.root / "prod.env"
        secret.write_text("DATABASE_PASSWORD=secret\n")
        for path in ("//" + str(secret).lstrip("/"), "/" + str(secret).lstrip("/"), "a//b", "./ok.txt", "ok.txt/", "a/\0"):
            with self.subTest(path=path), self.assertRaises(OSError):
                self.ts.relative_parts(path)
        failed = {"status": "failed", "attachments": [{"path": "/e2e/data//" + str(secret).lstrip("/")},
                                                      {"path": "/e2e/data/" + str(secret)}, {"path": "/e2e/data/ok.txt"}]}
        report = {"suites": [{"title": "f", "specs": [{"title": "t", "tests": [{"status": "unexpected", "results": [failed]}]}]}]}
        _, _, artifacts = self.ts.digest(report, results, self.root / "artifacts", 1)
        self.assertEqual([item["name"] for item in artifacts], ["001-ok.txt"])

    # 2
    def test_a_tag_named_like_the_deploy_branch_does_not_choose_the_trusted_commit(self):
        master = git(self.project, "rev-parse", "refs/remotes/origin/master")
        evil = self.push_branch("evil", {"app/Makefile": "all:\n\ttouch /tmp/pwned\n"})
        git(self.project, "tag", "origin/master", evil)
        git(self.project, "tag", "master", evil)
        self.assertEqual(self.ts.trusted_commit(self.project), (master, "master"))
        self.assertEqual(self.ts.trusted_commit(self.project, "master"), (master, "master"))
        self.assertEqual(self.ts.resolve(self.project, "master"), master)

    # 5
    def test_a_branchs_blobs_are_counted_before_one_is_read(self):
        self.push_branch("big", {"app/tests/playwright/big.txt": "x" * (2 * 1024 * 1024)})
        commit = git(self.project, "rev-parse", "origin/big")
        self.config("TEST_SPECS_MB=1\n")
        with patch.object(self.ts, "stream_objects", lambda files: self.fail("nothing is read before the count")):
            answer = self.refused(400, self.ts.tree_files, self.project, {}, commit, "app/tests/playwright", self.root / "log",
                                  reason="content_too_large")
        self.assertIn("TEST_SPECS", answer["error"])
        self.config("TEST_CONTENT_MB=1\n")
        with patch.object(self.ts, "stream_objects", lambda files: self.fail("nothing is read before the count")):
            self.refused(400, self.ts.export_tree, self.project, {}, commit, "app", self.root / "srv/test-sessions/x", self.root / "log")

    def test_the_shop_export_streams_regular_files_and_says_what_it_left_out(self):
        self.push_branch("shop", {"app/public/index.php": "<?php echo 1;", "app/public/node_modules/a/i.js": "1",
                                  "app/public/sub/deep.txt": "d"}, links=[("app/public/link", "/etc/passwd")])
        commit = git(self.project, "rev-parse", "origin/shop")
        target = self.ts.SESSIONS / "alpha/content/public"
        dropped = self.ts.export_tree(self.project, {}, commit, "app/public", target, self.root / "log")
        self.assertEqual(dropped, {"symlink": 1})
        self.assertEqual(sorted(str(path.relative_to(target)) for path in target.rglob("*") if path.is_file()),
                         ["index.php", "node_modules/a/i.js", "sub/deep.txt"], "a shop keeps its node_modules")
        self.assertFalse(os.path.lexists(target / "link"))

    def test_a_log_is_bounded_and_a_quick_command_over_its_quota_is_caught(self):
        log = self.root / "log"
        self.config("TEST_LOG_MB=1\n")
        self.assertEqual(self.ts.run_logged(log, ["sh", "-c", "head -c 3000000 /dev/zero | tr '\\0' x"]), 0)
        self.assertLess(log.stat().st_size, 1024 * 1024 + 4096)
        quota = self.root / "results"
        quota.mkdir()
        code = self.ts.run_logged(self.root / "log2", ["sh", "-c", f"head -c 3000000 /dev/zero > {quota}/big"],
                                  quota=(quota, 1024 * 1024))
        self.assertEqual(code, 125, "the last look after it ended")

    def test_reconcile_destroys_sessions_below_the_disk_floor(self):
        self.session()
        with patch.object(self.ts, "free_disk_mb", lambda: 100):
            done = self.ts.reconcile()["reconciled"]
        self.assertTrue(any(item.startswith("destroyed ts-0123456789ab") for item in done), done)
        data = self.ts.find_session("ts-0123456789ab")
        self.assertEqual(data["status"], "destroyed")

    def test_the_workers_run_in_a_bounded_scope_on_systemd(self):
        real = self.ts.worker_scope.__wrapped__ if hasattr(self.ts.worker_scope, "__wrapped__") else None
        self.assertIsNone(real)
        module = load(self.root)
        with patch.object(module.os.path, "isdir", lambda path: path == "/run/systemd/system"), \
                patch.object(module.shutil, "which", lambda name: "/usr/bin/" + name), \
                patch.object(module.pwd, "getpwnam", lambda name: type("A", (), {"pw_uid": 4321, "pw_gid": 1234})()):
            scope = module.worker_scope("run")
            reading = module.worker_scope("list")
        self.assertEqual(reading, scope, "the read commands are bounded too")
        self.assertEqual(scope[:4], ["systemd-run", "--scope", "--quiet", "--collect"])
        self.assertIn("--slice=setup_server_tests.slice", scope)
        self.assertIn("MemoryMax=1536M", scope)
        self.assertIn("MemorySwapMax=0", scope)
        self.assertNotIn("--uid", " ".join(scope), "systemd-run --uid sets no supplementary groups on 249-257")
        self.assertEqual(scope[scope.index("setpriv"):], ["setpriv", "--reuid=4321", "--regid=1234", "--init-groups", "--"])

    # 6
    def test_a_cancel_keeps_the_slot_until_the_run_has_stopped(self):
        self.ts.PROC = Path("/proc")  # real processes: a killed one not yet reaped must count as stopped
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha"}, "t", True, {})
        (self.root / "fakebin/containers.txt").write_text(run["id"] + "\n")
        worker = group(["sh", "-c", "trap '' TERM; sleep 60"])
        command = group(["sh", "-c", "trap '' TERM; sleep 60"])
        self.addCleanup(lambda: [process.kill() for process in (worker, command)])
        self.ts.update_run(run["id"], status="running", worker=self.ts.identity(worker.pid), suite_started=True)
        seen = []

        def cancel():
            seen.append(self.ts.cancel_run(run["id"], "cancelled by t", "t"))
        thread = threading.Thread(target=cancel)
        thread.start()
        time.sleep(1)
        self.ts.update_run(run["id"], command=self.ts.identity(command.pid))  # recorded after the cancel began
        self.assertEqual(self.ts.find_run(run["id"])["status"], "cancelling")
        self.refused(409, self.ts.start_run, {"target": "live", "project": "alpha"}, "t", True, {}, reason="run_active")
        self.assertEqual(json.loads((self.ts.RUNS / "active/external-alpha").read_text())["run"], run["id"])
        thread.join(60)
        for process in (worker, command):
            process.wait(5)
        final = seen[0]
        self.assertEqual((final["status"], final["executed"]), ("cancelled", True), "the suite had started")
        self.assertFalse((self.ts.RUNS / "active/external-alpha").exists())
        self.assertIn(f"rm --force --volumes {run['id']}", self.docker_calls())
        again, _ = self.ts.start_run({"target": "live", "project": "alpha"}, "t", True, {})
        self.assertNotEqual(again["id"], run["id"])

    def test_a_slot_is_freed_only_by_its_owner(self):
        self.ts.write_json(self.ts.RUNS / "active/external-alpha", {"run": "run-00000000000b"})
        self.ts.release_scope({"id": "run-00000000000a", "project": "alpha"})
        self.assertTrue((self.ts.RUNS / "active/external-alpha").exists())

    # 7
    def test_one_client_run_id_index_per_project_whoever_asks(self):
        first, created = self.ts.start_run({"target": "stage", "project": "alpha", "client_run_id": "k"}, "token:a", True, {})
        again, created_again = self.ts.start_run({"target": "stage", "project": "alpha", "client_run_id": "k"}, "token:b", True, {})
        self.assertEqual((again["id"], created, created_again), (first["id"], True, False))
        self.refused(409, self.ts.start_run, {"target": "live", "project": "alpha", "client_run_id": "k"}, "token:b", True, {},
                     reason="client_run_id_conflict")
        self.ts.cancel_by_key("alpha", "k", "token:c")
        self.refused(409, self.ts.start_run, {"target": "stage", "project": "alpha", "client_run_id": "k"}, "token:a", True, {},
                     reason="cancelled")

    def test_the_tombstone_is_checked_again_under_the_lock(self):
        def cancel_meanwhile(limits, *rest):
            self.ts.cancel_by_key("alpha", "late", "token:b")
        with patch.object(self.ts, "run_gates", cancel_meanwhile):
            self.refused(409, self.ts.start_run, {"target": "stage", "project": "alpha", "client_run_id": "late"}, "token:a",
                         True, {}, reason="cancelled")
        self.assertEqual(list(self.ts.RUNS.glob("run-*")), [])

    # 8
    def test_destroy_stops_a_creating_sessions_worker_and_command_once(self):
        self.ts.PROC = Path("/proc")
        worker = group(["sleep", "60"])
        command = group(["sleep", "60"])
        self.addCleanup(lambda: [process.kill() for process in (worker, command)])
        self.session(status="creating", worker=self.ts.identity(worker.pid), command=self.ts.identity(command.pid))
        self.ts.destroy("ts-0123456789ab", "t")
        for process in (worker, command):
            self.assertIsNotNone(process.wait(20), "stopped")
        self.assertEqual(self.ts.find_session("ts-0123456789ab")["status"], "destroying")
        cleaner = group(["sleep", "60"])
        self.addCleanup(cleaner.kill)
        self.ts.update_session("alpha", worker=self.ts.identity(cleaner.pid))
        self.ts.destroy("ts-0123456789ab", "t")
        self.assertEqual(len(self.detached), 1, "a destroy while one cleans starts no second cleaner")

    # 9
    def test_reconcile_keeps_a_live_sessions_local_project_and_downs_orphans(self):
        self.session()
        (self.root / "fakebin/ps.txt").write_text(
            f"a-1\talpha-local\t{self.ts.SESSIONS}/alpha/repo/app\nb-1\talpha-test\t{self.ts.SESSIONS}/alpha/repo/app\n"
            f"c-1\tgone-test\t{self.ts.SESSIONS}/gone/repo/app\nd-1\tprod\t/srv/elsewhere\n")
        self.ts.reconcile()
        downs = [line for line in self.docker_calls() if " down " in f" {line} "]
        self.assertEqual(downs, ["compose -p gone-test down --volumes --remove-orphans --timeout 10"])

    # 10
    def test_a_tree_that_cannot_be_removed_is_no_finished_teardown(self):
        self.session()
        (self.ts.SESSIONS / "alpha/repo").mkdir(parents=True)
        with patch.object(self.ts, "remove_tree", lambda path: None):
            self.assertFalse(self.ts.teardown(self.ts.find_session("ts-0123456789ab"), self.root / "log"))
        self.session(status="failed")
        with patch.object(self.ts, "remove_tree", lambda path: None):
            self.refused(503, self.ts.create, self.options(), reason="cleanup_pending")

    # 11
    def test_a_stage_snapshot_clones_nothing_and_runs_confined(self):
        image = self.root / "fakebin/image.txt"
        (self.root / "fakebin/docker").write_text(FAKE_DOCKER.replace('  "info --format")', '  "image ls") echo playwright-1:latest;;\n  "info --format")'))
        with patch.object(self.ts, "clone", lambda *a, **k: self.fail("a snapshot of a real site clones nothing")):
            shown, _ = self.ts.start_run({"target": "stage", "project": "alpha", "path": "/"}, "t", True, {}, kind="snapshot")
        command = next(line for line in self.docker_calls() if line.startswith("run --rm --name snap-"))
        for option in ("--read-only", "--cap-drop ALL", "--pids-limit 1024", "no-new-privileges:true", "--user"):
            self.assertIn(option, command)
        self.assertIn("BASE_URL=https://stage.alpha.example", command)
        for guard in ("['GET', 'HEAD'].includes(route.request().method())", "proxy.on('connect'", "request.url !== allowed",
                      "bypass: '<-loopback>'"):
            self.assertIn(guard, self.ts.SNAPSHOT_SCRIPT)
        self.assertFalse(image.exists())

    # 12
    def test_view_sees_only_numbers_of_a_run_with_storage_states(self):
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha"}, "t", True, {"customer": "{}"})
        self.ts.update_run(run["id"], status="failed", tests=[{"title": "cookie=secret"}], errors=["Cookie: a"],
                           summary={"passed": 1, "failed": 1}, error="x", executed=True)
        data = self.ts.find_run(run["id"])
        shown = self.ts.public_run(data, full=False)
        self.assertEqual(sorted(shown), sorted(key for key in self.ts.VIEW_ONLY if key in shown))
        self.assertNotIn("tests", shown)
        self.assertIn("tests", self.ts.public_run(data, full=True))
        self.assertIn("tests", self.ts.public_run({**data, "roles": None}, full=False), "a run without states is shown")
        self.session(status="failed", error="clone of https://bot:token@git.example/x failed")
        self.assertEqual(self.ts.public_session(self.ts.find_session("ts-0123456789ab"))["error"],
                         "clone of https://***@git.example/x failed")

    # 13
    def test_a_two_repository_project_works(self):
        env = self.root / "work/beta-env"
        env.mkdir(parents=True)
        (env / "env").mkdir()
        (env / "Makefile").write_text("include $(SETUP_DIRECTORY)/docker/project.mk\n")
        (env / "env/common.env").write_text("PROJECT_NAME=beta\n")
        (env / "env/stage.env.example").write_text("DOMAIN=stage.beta.example\n")
        (env / "tests/playwright").mkdir(parents=True)
        (env / "tests/playwright/a.spec.ts").write_text(SPEC)
        (env / "config/playwright").mkdir(parents=True)
        (env / "config/playwright/c.cjs").write_text("1")
        code = self.root / "work/beta-code"
        code.mkdir()
        (code / "index.php").write_text("<?php echo 'beta';")
        (code / "link").symlink_to("/etc/passwd")
        for repository in (env, code):
            git(repository, "init", "-q", "-b", "master")
            git(repository, "add", "-A")
            git(repository, "commit", "-q", "-m", "init")
        origin = self.root / "origins/beta.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(env), str(origin)], check=True)
        root = self.ts.PROJECTS / "beta"
        root.mkdir()
        subprocess.run(["git", "clone", "-q", str(origin), str(root / "app")], check=True)
        subprocess.run(["git", "clone", "-q", str(code), str(root / "app/public")], check=True)
        self.assertEqual(self.ts.build_root("beta"), root)
        run, _ = self.ts.start_run({"target": "stage", "project": "beta"}, "t", True, {})
        self.assertEqual(run["url"], "https://stage.beta.example")
        made = self.ts.create(self.options(project="beta"))[0]
        with patch.object(self.ts, "make", lambda log, directory, target, *a, **k: budget(directory, target) or 0):
            self.ts.create_worker(made["id"])
        session = self.ts.find_session(made["id"])
        self.assertEqual(session["status"], "ready", (self.ts.SESSIONS / "beta/log").read_text())
        content = self.ts.SESSIONS / "beta/content"
        self.assertEqual((content / "public/index.php").read_text(), "<?php echo 'beta';")
        self.assertFalse(os.path.lexists(content / "public/link"), "a code clone is exported as regular files only")
        self.assertEqual((content / "tests/a.spec.ts").read_text(), SPEC)
        self.assertTrue((self.ts.SESSIONS / "beta/repo/app/Makefile").is_file())

    # 15
    def test_storage_states_have_their_own_bound(self):
        uuids = [UUID.replace("0f8f", f"{index:04x}") for index in range(5)]
        for uuid in uuids:
            (self.root / "handoff/stage" / f"{uuid}.json").write_text('{"x": "' + "a" * 900_000 + '"}')
        three = {"target": "stage", "project": "alpha", "storage_states": {f"r{index}": uuids[index] for index in range(3)}}
        self.assertEqual(len(self.ts.read_storage_states(three, "stage")), 3, "three of 0.9 MB fit")
        five = {**three, "storage_states": {f"r{index}": uuid for index, uuid in enumerate(uuids)}}
        self.refused(413, self.ts.read_storage_states, five, "stage")

    # 16
    def test_tombstones_are_bounded_per_project(self):
        self.config("TEST_TOMBSTONES=3\n")
        for index in range(3):
            self.ts.cancel_by_key("alpha", f"k{index}", "t")
        self.ts.cancel_by_key("alpha", "k0", "t")  # an existing one is no new tombstone
        self.refused(409, self.ts.cancel_by_key, "alpha", "k3", "t", reason="tombstones_full")

    def test_a_commands_output_reaches_its_log_while_it_runs(self):
        # A run's progress is read from its log while it runs: the log must not wait for 64 KB or the command's end.
        log = self.root / "copy.log"
        process = subprocess.Popen([sys.executable, "-c", "import sys, time; print('Running 3 tests using 1 worker', flush=True); "
                                    "time.sleep(20); print('done')"], stdout=subprocess.PIPE)
        self.addCleanup(process.kill)
        reader = threading.Thread(target=self.ts.copy_output, args=(process.stdout, log), daemon=True)
        reader.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (log.exists() and "Running 3 tests" in log.read_text()):
            time.sleep(0.1)
        self.assertIsNone(process.poll(), "still running")
        self.assertIn("Running 3 tests using 1 worker", log.read_text())

    # 17
    def test_deeply_nested_json_is_a_400(self):
        self.refused(400, self.ts.read_request, io.BytesIO(b"[" * 100000 + b"]" * 100000))

    # 18
    def test_a_session_has_a_cpu_budget(self):
        text = self.ts.session_env(self.ts.settings(), self.root / "content")
        total = sum(float(value) for value in re.findall(r"^[A-Z]+_CPUS=([0-9.]+)$", text, re.M))
        self.assertLessEqual(total, 7.75)
        self.assertIn("PHP_CPUS=1\n", text)
        self.assertIn("MOCK_CPUS=1\n", text)

    def test_the_operator_sets_the_php_and_database_cpus(self):
        self.config("TEST_PHP_CPUS=3\nTEST_DATABASE_CPUS=2\n")
        limits = self.ts.settings()
        text = self.ts.session_env(limits, self.root / "content")
        self.assertIn("PHP_CPUS=3\n", text)
        self.assertIn("DATABASE_CPUS=2\n", text)
        written = sum(float(value) for value in re.findall(r"^[A-Z]+_CPUS=([0-9.]+)$", text, re.M))
        self.assertEqual(self.ts.session_budget(limits)[1], round(written + float(self.ts.SESSION_CPUS["DOCTRINE"]), 2),
                         "the budget counts what is written, with setup's fixed doctrine runner")
        self.config("TEST_PHP_CPUS=0\n")
        self.assertIn("PHP_CPUS=1\n", self.ts.session_env(self.ts.settings(), self.root / "content"), "never 0 (no limit)")
        for bad in ("0", "65", "1.5"):
            self.assertIsNotNone(self.ts.setting_problem("TEST_PHP_CPUS", bad), bad)
        self.assertIsNone(self.ts.setting_problem("TEST_DATABASE_CPUS", "4"))

    def test_the_operator_sets_the_cpus_of_the_other_session_services_in_fractions(self):
        self.config("TEST_WEBSERVER_CPUS=1\nTEST_PROXY_CPUS=0.5\nTEST_CRON_CPUS=0.1\nTEST_MAILPIT_CPUS=0.5\nTEST_MOCK_CPUS=1.5\n")
        limits = self.ts.settings()
        text = self.ts.session_env(limits, self.root / "content")
        for line in ("WEBSERVER_CPUS=1\n", "PROXY_CPUS=0.5\n", "CRON_CPUS=0.1\n", "MAILPIT_CPUS=0.5\n", "MOCK_CPUS=1.5\n"):
            self.assertIn(line, text)
        written = sum(float(value) for value in re.findall(r"^[A-Z]+_CPUS=([0-9.]+)$", text, re.M))
        self.assertEqual(self.ts.session_budget(limits)[1], round(written + float(self.ts.SESSION_CPUS["DOCTRINE"]), 2))
        self.config("TEST_MOCK_CPUS=0.01\n")
        self.assertIn("MOCK_CPUS=0.05\n", self.ts.session_env(self.ts.settings(), self.root / "content"), "never 0 (no limit)")
        for bad in ("0", "0.01", "65", "1.555", "a"):
            self.assertIsNotNone(self.ts.setting_problem("TEST_MOCK_CPUS", bad), bad)
        for good in ("0.05", "0.5", "2", "64"):
            self.assertIsNone(self.ts.setting_problem("TEST_MAILPIT_CPUS", good), good)
        self.config("TEST_PHP_CPUS=1.5\n")
        self.assertIn("PHP_CPUS=1\n", self.ts.session_env(self.ts.settings(), self.root / "content"),
                      "php-fpm and the database keep whole CPUs")

    # Guards that survived a mutation
    def test_git_runs_no_hook_fsmonitor_or_ext_transport(self):
        marker = self.root / "ran"
        hook = self.project / ".git/hooks/post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        monitor = self.root / "monitor.sh"
        monitor.write_text(f"#!/bin/sh\ntouch {marker}\n")
        monitor.chmod(0o755)
        git(self.project, "config", "core.fsmonitor", str(monitor))
        self.ts.git(self.project, "checkout", "-q", "-b", "other")
        self.ts.git(self.project, "status", check=False)
        self.ts.git(self.project, "fetch", f"ext::sh -c touch% {marker}", check=False)
        self.assertFalse(marker.exists())

    def test_a_run_needs_a_ready_session_of_its_project_and_no_env_ref(self):
        self.session()
        self.refused(400, self.ts.start_run, {"target": "test", "session": "ts-0123456789ab", "env_ref": "master"}, "t", True, {})
        self.build_root("gamma")
        self.refused(400, self.ts.start_run, {"target": "test", "project": "gamma", "session": "ts-0123456789ab"}, "t", True, {})
        run, _ = self.ts.start_run({"target": "test", "session": "ts-0123456789ab"}, "t", True, {})
        self.ts.update_session("alpha", status="destroying")
        with patch.object(self.ts, "make", lambda *a, **k: self.fail("no run in an ended session")):
            self.ts.run_worker(run["id"])
        self.assertEqual(self.ts.find_run(run["id"])["status"], "error")

    def test_a_runs_storage_states_are_removed_when_it_ends(self):
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha"}, "t", True, {"customer": "{}"})
        self.assertTrue((self.ts.run_dir(run["id"]) / "auth/customer.json").is_file())
        self.ts.cancel_run(run["id"], "x")
        self.assertFalse((self.ts.run_dir(run["id"]) / "auth").exists())

    def test_the_patch_result_is_checked_again(self):
        directory = self.ts.run_dir("run-0000000000ef")
        directory.mkdir(parents=True)
        master = git(self.project, "rev-parse", "origin/master")
        specs = self.ts.spec_files(self.project, {}, master, master, self.root / "log")
        real = subprocess.run

        def planting_apply(command, **keywords):
            result = real(command, **keywords)
            if "apply" in command and "--numstat" not in command:
                (Path(keywords["cwd"]) / "tests/playwright/evil").symlink_to("/etc/passwd")
            return result
        with patch.object(self.ts.subprocess, "run", planting_apply):
            self.refused(400, self.ts.apply_patch, specs, fixture.FIX_PATCH, directory)

    def test_a_symlinked_directory_is_never_followed_when_reading_results(self):
        (self.root / "outside").mkdir()
        (self.root / "outside/snapshot.json").write_text("{}")
        results = self.root / "results"
        results.mkdir()
        (results / "ops").symlink_to(self.root / "outside")
        self.assertIsNone(self.ts.read_inside(results, "snapshot.json", 100, ("ops",)))

    def test_an_artifact_name_is_one_plain_name(self):
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha"}, "t", True, {})
        for name in ("../run.json", "/etc/passwd", ".hidden"):
            options = self.ts.parser(internal=True).parse_args(["artifact", f"--id={run['id']}", f"--name={name}"])
            with self.subTest(name=name), contextlib.redirect_stdout(io.StringIO()):
                self.refused(400, self.ts.dispatch, options)


class RoundFourTest(Base):
    """Review round 3 (T1–T24): each test fails without its fix (the mutant it kills is in its name)."""

    def ready(self, name="alpha"):
        made = self.ts.create(self.options(project=name))[0]
        with patch.object(self.ts, "make", lambda log, directory, target, *a, **k: budget(directory, target) or 0):
            self.ts.create_worker(made["id"])
        session = self.ts.find_session(made["id"])
        self.assertEqual(session["status"], "ready", (self.ts.SESSIONS / name / "log").read_text())
        return session

    def test_simultaneous_dispatch_reserves_cpu_before_the_workers_start(self):
        self.build_root("beta")
        sessions = self.ready(), self.ready("beta")
        barrier = Barrier(2)

        def simultaneous(hosts):
            barrier.wait(timeout=10)
            return {name: (16000, 64000, 0, 4) for name in hosts}

        def submit(session):
            return self.ts.start_run({"target": "test", "session": session["id"], "workers": 3}, "t", True, {})[0]

        with patch.object(self.ts, "probe_hosts", simultaneous), ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(submit, sessions))
        self.assertEqual(sum(bool(r.get("queued")) for r in results), 1)
        self.assertEqual(self.ts.reserved_run_cpus("local"), 4)

    def test_a_full_host_queues_another_project_then_wakes_it_on_release(self):
        self.build_root("beta")
        a, b = self.ready(), self.ready("beta")
        def submit(s):
            return self.ts.start_run({"target": "test", "session": s["id"], "workers": 3}, "t", True, {})[0]
        with patch.object(os, "cpu_count", return_value=4), patch.object(os, "getloadavg", return_value=(0, 0, 0)):
            first = submit(a)
            other = submit(b)
            self.assertTrue(other.get("queued"))
            self.assertIn("CPU", other["queue_note"])
            self.assertIsNone(self.ts.slot_holder(b["id"]))
            later = submit(a)
            self.ts.update_run(first["id"], status="passed", finished_at=int(time.time()))
            self.ts.finish_run(first["id"])
            self.assertEqual(self.ts.slot_holder(b["id"])["id"], other["id"])
            self.assertTrue(self.ts.find_run(later["id"])["waiting"])

    # T1
    def test_a_tag_stored_under_a_remote_branch_name_trusts_nothing(self):
        evil = self.push_branch("evil", {"app/Makefile": "all:\n\ttouch /tmp/pwned\n"})
        self.config("TEST_TRUSTED_REFS_ALPHA=release\n")
        git(self.project, "tag", "refs/remotes/origin/release", evil)  # stored as refs/tags/refs/remotes/origin/release
        self.assertIsNotNone(git(self.project, "rev-parse", "--verify", "refs/remotes/origin/release^{commit}"),
                             "Git's name lookup finds the tag")
        self.assertIsNone(self.ts.exact_commit(self.project, "refs/remotes/origin/release"))
        self.assertEqual(self.ts.trusted_commit(self.project, evil), (None, None))
        self.refused(400, self.ts.start_run, {"target": "stage", "project": "alpha", "env_ref": evil}, "t", True, {})

    # T2
    def test_the_engine_must_isolate_a_networks_gateway(self):
        (self.root / "fakebin/version.txt").write_text("27.5.1\n")
        self.refused(503, self.ts.create, self.options(), reason="gate_unknown")
        (self.root / "fakebin/version.txt").write_text("28.2.0\n")
        (self.root / "fakebin/network.json").write_text(json.dumps([{"Name": "net1", "Internal": True, "Options": {},
                                                                     "IPAM": {"Config": [{"Gateway": "10.0.0.1"}]}}]))
        with self.assertRaisesRegex(RuntimeError, "isolated gateway"):
            self.ts.check_networks("alpha-x-test")

    # T3
    def test_a_stop_that_is_not_confirmed_keeps_the_run_cancelling(self):
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha"}, "t", True, {})
        (self.root / "fakebin/containers.txt").write_text(run["id"] + "\n")
        (self.root / "fakebin/rm.fail").write_text("")
        shown = self.ts.cancel_run(run["id"], "x", "t")
        self.assertEqual(shown["status"], "cancelling", "a failed docker rm is no confirmation")
        self.refused(409, self.ts.start_run, {"target": "live", "project": "alpha"}, "t", True, {}, reason="run_active")
        (self.root / "fakebin/rm.fail").unlink()
        self.ts.update_run(run["id"], cancel_asked_at=int(time.time()) - 600)
        self.ts.reconcile()
        self.assertEqual(self.ts.find_run(run["id"])["status"], "cancelled")
        self.assertFalse((self.ts.RUNS / "active/external-alpha").exists())

    def test_a_crashed_run_goes_through_cancelling_and_keeps_its_slot_until_stopped(self):
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha"}, "t", True, {})
        self.ts.update_run(run["id"], status="running", worker=999999999, created_at=int(time.time()) - 600, suite_started=True)
        (self.root / "fakebin/containers.txt").write_text(run["id"] + "\n")
        (self.root / "fakebin/rm.fail").write_text("")
        self.ts.reconcile()
        self.assertEqual(self.ts.find_run(run["id"])["status"], "cancelling")
        self.assertTrue((self.ts.RUNS / "active/external-alpha").exists(), "the slot stays while its container is there")
        (self.root / "fakebin/rm.fail").unlink()
        self.ts.update_run(run["id"], cancel_asked_at=int(time.time()) - 600)
        self.ts.reconcile()
        final = self.ts.find_run(run["id"])
        self.assertEqual((final["status"], final["executed"]), ("error", True), "launched: tests may have run")

    def test_every_git_and_make_process_of_a_worker_is_recorded(self):
        seen = []
        self.ts.RECORDER["record"] = seen.append
        self.addCleanup(self.ts.RECORDER.clear)
        self.ts.run_logged(self.root / "log", ["true"])
        self.assertEqual([item is not None for item in seen], [True, False], "recorded while it runs, cleared after")

    def test_teardown_keeps_shared_images_needed_for_a_later_database_reset(self):
        fake = self.root / "fakebin"
        (fake / "compose.images").write_text("abcdef012345\n")
        (fake / "image.tags").write_text("mock-local-1.0-s0123456789ab:latest\n")
        self.assertTrue(self.ts.compose_down("alpha-0123456789ab-test", self.root / "log", "ts-0123456789ab",
                                             self.ts.SESSIONS / "alpha"))
        self.assertNotIn("image rm abcdef012345", self.docker_calls())

    def test_teardown_leaves_foreign_proxies_with_inherited_image_labels_alone(self):
        fake = self.root / "fakebin"
        name = "alpha-0123456789ab-local"
        proxy = "ts-ffffffffffff\t\tts-ffffffffffff\tbeta-ffffffffffff-egress\n"
        (fake / "networks.txt").touch()

        def down():
            return self.ts.compose_down(name, self.root / "log", "ts-0123456789ab", self.ts.SESSIONS / "alpha")

        (fake / "ps.txt").write_text(proxy)
        self.assertTrue(down())
        for resource in ("networks.txt", "volumes.txt"):
            (fake / resource).write_text("remaining\n")
            self.assertFalse(down())
            (fake / resource).write_text("")
        for other in ("ts-0123456789ab\t/x\t\talpha-db\n", proxy.replace("beta-", "beta-0"),
                      proxy.replace("ts-ffffffffffff", "ts-aaaaaaaaaaaa", 1), "ts-ffffffffffff\t/x\n"):
            (fake / "ps.txt").write_text(proxy + other)
            self.assertFalse(down())
        self.assertFalse(any(" down " in line for line in self.docker_calls()))

    # T4
    def test_a_teardown_removes_only_the_sessions_own_containers(self):
        (self.root / "fakebin/ps.txt").write_text(f"ts-ffffffffffff\t{self.root}/elsewhere\n")
        self.assertFalse(self.ts.compose_down("alpha-0123456789ab-test", self.root / "log", "ts-0123456789ab",
                                              self.ts.SESSIONS / "alpha"))
        self.assertFalse(any(" down " in f" {line} " for line in self.docker_calls()), "nothing of another stack is removed")
        (self.root / "fakebin/ps.txt").write_text("ts-0123456789ab\t/x\n")
        self.assertTrue(self.ts.compose_down("alpha-0123456789ab-test", self.root / "log", "ts-0123456789ab",
                                             self.ts.SESSIONS / "alpha"))
        session = self.ready()
        self.assertEqual(session["compose_project"], f"alpha-{session['id'][3:]}-test")
        local_env = (self.ts.SESSIONS / "alpha/repo/app/env/test.env").read_text()
        self.assertIn(f"PROJECT_NAME=alpha-{session['id'][3:]}\n", local_env)
        self.assertIn(f"TEST_SESSION_ID={session['id']}\n", local_env)

    # T5
    def test_a_patch_that_copies_is_refused_and_half_made_runs_are_removed(self):
        directory = self.ts.run_dir("run-0000000000c1")
        directory.mkdir(parents=True)
        copy = ("diff --git a/tests/playwright/fixme.spec.ts b/tests/playwright/copy.spec.ts\nsimilarity index 100%\n"
                "copy from tests/playwright/fixme.spec.ts\ncopy to tests/playwright/copy.spec.ts\n")
        self.refused(400, self.ts.patch_paths, copy, directory)
        rename_out = ("diff --git a/public/x.php b/tests/playwright/x.spec.ts\nsimilarity index 100%\n"
                      "rename from public/x.php\nrename to tests/playwright/x.spec.ts\n")
        self.refused(400, self.ts.patch_paths, rename_out, directory)
        old = time.time() - 3600
        os.utime(directory, (old, old))
        self.assertIn("removed half-made run-0000000000c1", self.ts.reconcile()["reconciled"])

    # T6
    def test_a_report_cannot_make_a_huge_record(self):
        results = self.root / "results"
        results.mkdir()
        long = "x" * 8000
        report = {"suites": [{"title": long, "file": long, "specs": [{"title": long, "tests": [{"status": "unexpected",
                  "results": [{"status": "failed", "error": {"message": long, "location": {"file": long, "line": 1}}}]}]}
                  for _ in range(500)]}]}
        (results / "report.json").write_text(json.dumps(report))
        directory = self.root / "run"
        directory.mkdir()
        outcome = self.ts.outcome_of(1, results, directory, self.ts.settings(), launched=True)
        self.assertLessEqual(len(json.dumps(outcome)), self.ts.RECORD_LIMIT)
        self.assertTrue(all(len(test["test_id"]) <= 800 and len(test["file"]) <= 300 for test in outcome["tests"]))
        self.ts.write_json(self.ts.run_dir("run-0000000000c2") / "run.json", {"id": "run-0000000000c2", "status": "failed",
                                                                               "tests": outcome["tests"], "artifacts": []})
        listed = self.ts.runs()
        self.assertNotIn("tests", listed[0], "a list answers summaries")

    # T7
    def test_on_a_full_disk_the_teardown_comes_before_the_record(self):
        self.session()
        torn = []
        with patch.object(self.ts, "free_disk_mb", lambda: 10), \
                patch.object(self.ts, "update_session", side_effect=OSError(28, "No space left on device")), \
                patch.object(self.ts, "teardown", lambda data, log: torn.append(data["id"]) or True):
            self.ts.reconcile()
        self.assertEqual(torn, ["ts-0123456789ab"], "torn down although its record could not be written")

    # T9
    def test_the_final_model_must_fit_the_budget_and_the_slot_comes_first(self):
        app = self.root / "app"
        budget(app, "test-init", memory=99999)
        with self.assertRaisesRegex(RuntimeError, "over the budget"):
            self.ts.check_budget(app, self.ts.settings())
        session = self.ready()
        nested = []

        def second_request(*arguments):
            nested.append(self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})[0])
            raise self.ts.Refusal(400, "stop here")
        with patch.object(self.ts, "apply_patch", second_request):
            self.refused(400, self.ts.start_run, {"target": "test", "session": session["id"], "patch": fixture.FIX_PATCH},
                         "t", True, {})
        self.assertEqual(len(nested), 1)
        self.assertEqual((nested[0]["status"], nested[0]["position"]), ("queued", 2),
                         "its place in the queue was taken before the patch was prepared: the second waits behind it")
        self.assertEqual([path.name for path in self.ts.RUNS.glob("run-*")], [nested[0]["id"]],
                         "a refused preparation leaves nothing of its own")
        self.assertEqual(self.detached[-1], ("run-worker", f"--id={nested[0]['id']}"), "and the one behind it starts")

    # T11
    def test_a_shop_ref_is_fetched_into_the_session_never_into_the_build_root(self):
        code = self.root / "work/code"
        code.mkdir(parents=True)
        (code / "index.php").write_text("<?php 1;")
        git(code, "init", "-q", "-b", "master")
        git(code, "add", "-A")
        git(code, "commit", "-q", "-m", "c")
        origin = self.root / "origins/code.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(code), str(origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(self.project / "app/public")], check=True)
        git(code, "checkout", "-q", "-b", "feat")
        (code / "index.php").write_text("<?php 2;")
        git(code, "commit", "-q", "-am", "feat")
        git(code, "push", "-q", str(origin), "feat")
        feat = git(code, "rev-parse", "HEAD")
        content = self.ts.SESSIONS / "alpha/content"
        commit, _, source = self.ts.shop_code(self.project, self.project, "feat", content, self.root / "log", {}, None)
        self.assertEqual((commit, source), (feat, "branch"))
        self.assertEqual((content / "public/index.php").read_text(), "<?php 2;")
        missing = subprocess.run(["git", "-C", str(self.project / "app/public"), "cat-file", "-e", feat], capture_output=True)
        self.assertNotEqual(missing.returncode, 0, "the build root's objects are not touched")

    # T12
    def test_a_host_declared_dedicated_to_tests_needs_no_acceptance_while_it_deploys_nothing(self):
        (self.root / "etc/test-sessions.env").write_text("TEST_HOST_ROLE=dedicated\n")
        self.assertIsNone(self.ts.host_separation(), "a dedicated test host is not a shared production host")
        self.assertEqual(self.ts.create(self.options())[0]["status"], "creating")
        for name, make in (("a deploy runner", lambda: (self.ts.ROOT / "runner/.runner").parent.mkdir(parents=True) or
                                                       (self.ts.ROOT / "runner/.runner").write_text("x")),
                           ("a deploy target", lambda: (self.ts.PROJECTS / "alpha/target.env").write_text("DEPLOY_CONTEXT=x\n"))):
            with self.subTest(signal=name):
                make()
                answer = self.refused(503, self.ts.host_separation, reason="host_unconfigured")
                self.assertIn("TEST_HOST_ROLE=dedicated, but this host deploys", answer["error"])
                self.assertIn(name, answer["error"])
                shutil.rmtree(self.ts.ROOT / "runner", ignore_errors=True)
                (self.ts.PROJECTS / "alpha/target.env").unlink(missing_ok=True)
        (self.root / "etc/test-sessions.env").write_text("TEST_HOST_ROLE=shared\n")
        self.refused(503, self.ts.host_separation, reason="host_unconfigured")  # only "dedicated" counts
        self.config("")

    def test_sessions_need_their_own_host_or_an_explicit_acceptance(self):
        (self.root / "etc/test-sessions.env").write_text("")
        self.refused(503, self.ts.create, self.options(), reason="host_unconfigured")
        (self.root / "etc/test-sessions.env").write_text("TEST_DOCKER_HOST=ssh://bad host\nTEST_SESSIONS_SHARE_PRODUCTION_HOST=accept-risk\n")
        answer = self.refused(503, self.ts.create, self.options(), reason="host_unconfigured")
        self.assertIn("not a valid", answer["error"])
        (self.root / "etc/test-sessions.env").write_text("TEST_DOCKER_HOST=ssh://tests@vm:2222\nTEST_DOCKER_ID=OTHER\n")
        self.refused(503, self.ts.create, self.options(), reason="host_unconfigured")
        self.assertEqual(self.ts.docker_host(), "ssh://tests@vm:2222")
        self.config("")
        self.assertEqual(self.ts.create(self.options())[0]["status"], "creating")

    # T14
    def test_session_history_and_repeats_follow_the_contract(self):
        first = self.ts.create(self.options(client_run_id="order-1"))[0]
        again, created = self.ts.create(self.options(client_run_id="order-1"))
        self.assertEqual((again["id"], created), (first["id"], False), "the same client_run_id: the session it made")
        self.ts.update_session("alpha", first["id"], status="destroying")
        self.refused(503, self.ts.create, self.options(), reason="cleanup_pending")
        self.ts.update_session("alpha", first["id"], status="destroyed", ended_at=int(time.time()))
        second = self.ts.create(self.options())[0]
        self.assertEqual(self.ts.find_session(first["id"])["status"], "destroyed", "the old id answers 24 h, not 404")
        self.assertNotEqual(second["id"], first["id"])
        self.ts.update_session("alpha", second["id"], status="failed", ended_at=int(time.time()), expires_at=1)
        self.ts.reconcile()
        self.assertEqual(self.ts.find_session(second["id"])["status"], "failed", "failed is final, never expired")

    def test_a_run_rechecks_its_session_under_the_lock(self):
        session = self.ready()

        def ended(limits, *rest):
            self.ts.update_session("alpha", session["id"], status="destroying")
        with patch.object(self.ts, "run_gates", ended):
            self.refused(409, self.ts.start_run, {"target": "test", "session": session["id"]}, "t", True, {},
                         reason="session_not_ready")
        self.assertEqual(list(self.ts.RUNS.glob("run-*")), [])

    # T15
    def test_a_cancel_of_existing_work_is_kept_whatever_the_bound(self):
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha", "client_run_id": "live-1"}, "t", True, {})
        self.config("TEST_TOMBSTONES=1\n")
        self.ts.cancel_by_key("alpha", "unknown-1", "t")
        answer = self.ts.cancel_by_key("alpha", "live-1", "t")
        self.assertEqual(answer["run"]["id"], run["id"])
        self.refused(409, self.ts.cancel_by_key, "alpha", "unknown-2", "t", reason="tombstones_full")

    # T16
    def test_a_launched_suite_without_a_report_may_have_run(self):
        directory = self.root / "run"
        directory.mkdir()
        results = self.root / "results"
        results.mkdir()
        self.assertTrue(self.ts.outcome_of(1, results, directory, self.ts.settings(), launched=True)["executed"])
        self.assertFalse(self.ts.outcome_of(1, results, directory, self.ts.settings(), launched=False)["executed"])

    # T17
    def test_a_session_of_an_older_format_is_ended_before_a_run(self):
        self.session(format=None)
        self.refused(409, self.ts.start_run, {"target": "test", "session": "ts-0123456789ab"}, "t", True, {},
                     reason="session_ended")
        self.assertEqual(self.ts.find_session("ts-0123456789ab")["status"], "destroying")

    # T18
    def test_a_snapshot_without_an_image_creates_nothing_and_reads_no_state(self):
        self.refused(503, self.ts.start_run, {"target": "stage", "project": "alpha", "path": "/"}, "t", True, {"a": "{}"},
                     kind="snapshot", reason="gate_unknown")
        self.assertEqual(list(self.ts.RUNS.glob("snap-*")), [])
        self.assertIn("routeWebSocket(/.*/, (socket) => { result.blocked += 1; socket.close(); })", self.ts.SNAPSHOT_SCRIPT)

    # T19
    def test_the_work_log_keeps_no_query_string(self):
        log = self.root / "log"
        self.ts.run_logged(log, ["echo", "cmd=node /e2e/x.cjs /checkout?token=SECRET-1 https://a.example/p?k=SECRET-2"])
        text = log.read_text()
        self.assertNotIn("SECRET-1", text.splitlines()[0])
        self.assertNotIn("SECRET-2", text.splitlines()[0])
        self.assertIn("/checkout?…", text)
        shown = self.ts.public_run({"id": "snap-000000000001", "status": "done", "path": "/a?t=SECRET-3",
                                    "snapshot": {"requested": "/a?t=SECRET-3", "url": "https://h/a?t=SECRET-3"}})
        self.assertNotIn("SECRET-3", json.dumps(shown))

    # T20
    def test_a_branch_name_gives_the_remotes_branch_never_a_stale_copy_or_a_tag(self):
        old = self.push_branch("feature", {"app/tests/playwright/x.spec.ts": "// A\n"})
        git(self.work, "checkout", "-q", "feature")
        (self.work / "app/tests/playwright/x.spec.ts").write_text("// B\n")
        git(self.work, "commit", "-q", "-am", "B")
        git(self.work, "push", "-q", "origin", "feature")
        new = git(self.work, "rev-parse", "HEAD")
        git(self.work, "checkout", "-q", "master")
        git(self.project, "tag", "feature", old)
        origin = git(self.project, "config", "--get", "remote.origin.url")
        self.assertEqual(self.ts.fetch_ref(self.project, "feature", origin, self.root / "log"), (new, "branch"))
        commit, source = self.ts.fetch_ref(self.project, "feature", str(self.root / "gone.git"), self.root / "log")
        self.assertEqual(commit, old)
        self.assertIn("could not be asked", source, "the stale copy is said")

    # T21
    def test_the_session_says_what_it_used_and_keeps_its_reason(self):
        made = self.ts.create(self.options())[0]
        self.assertRegex(made["tests_commit"], r"^[0-9a-f]{40}$", "known before the 202 when the specs are the trusted commit's")
        self.ts.update_session("alpha", made["id"], status="destroyed", ended_at=int(time.time()))
        session = self.ready()
        self.assertEqual((session["shop_ref_used"], session["shop_commit"]), ("master", session["env_commit"]))
        self.ts.update_session("alpha", session["id"], status="destroying", error="free disk 10 MB is below TEST_DISK_FLOOR_MB")
        self.ts.destroy_worker(session["id"])
        ended = self.ts.find_session(session["id"])
        self.assertEqual(ended["status"], "destroyed")
        self.assertIn("TEST_DISK_FLOOR_MB", ended["error"], "the reason stays")
        shutil.rmtree(self.project / "app/env")
        self.refused(503, self.ts.docker_directory, self.project, reason="project_unconfigured")

    # T22: guards a mutation removed without a failing test
    def test_teardown_downs_the_sessions_local_project_too(self):
        session = self.ready()
        self.ts.destroy(session["id"], "t", wait=True)
        self.assertIn(f"compose -p alpha-{session['id'][3:]}-local down --volumes --remove-orphans --timeout 20",
                      self.docker_calls())

    def test_one_cleaner_at_a_time(self):
        self.session(status="destroying")
        lock = open(self.ts.SESSIONS / ".alpha.destroy.lock", "a")
        self.addCleanup(lock.close)
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX)
        with patch.object(self.ts, "teardown", lambda *a: self.fail("a second cleaner ran")):
            self.ts.destroy_worker("ts-0123456789ab")

    def test_the_export_has_a_disk_gate(self):
        master = git(self.project, "rev-parse", "origin/master")

        def full(needed, what=None):
            raise self.ts.Refusal(409, "disk", "disk")
        with patch.object(self.ts, "disk_gate", full):
            self.refused(409, self.ts.export_tree, self.project, {}, master, "app", self.ts.SESSIONS / "alpha/content/public",
                         self.root / "log", reason="disk")

    def test_teardown_is_not_done_while_content_remains(self):
        self.session()
        (self.ts.SESSIONS / "alpha/content").mkdir(parents=True)
        real = self.ts.remove_tree
        with patch.object(self.ts, "remove_tree", lambda path: None if Path(path).name == "content" else real(path)):
            self.assertFalse(self.ts.teardown(self.ts.find_session("ts-0123456789ab"), self.root / "log"))

    def test_reconcile_removes_the_networks_of_sessions_that_are_not_live(self):
        self.session()  # ts-0123456789ab, ready
        (self.root / "fakebin/networks.txt").write_text(
            "aaaaaaaaaaaa\tts-0123456789ab\nbbbbbbbbbbbb\tts-00000000000f\ncccccccccccc\t\nnot-an-id\tts-00000000000e\n")
        done = self.ts.reconcile()["reconciled"]
        self.assertIn("removed the orphaned network bbbbbbbbbbbb of ts-00000000000f", done)
        removed = [line for line in self.docker_calls() if line.startswith("network rm")]
        self.assertEqual(removed, ["network rm bbbbbbbbbbbb"], "a live session's, an unlabelled one and a bad id stay")
        self.assertIn("network ls --filter label=setup.session --format {{.ID}}\t{{.Label \"setup.session\"}}", self.docker_calls())

    def test_reconcile_removes_orphaned_session_networks_on_a_remote_test_target(self):
        self.session()  # ts-0123456789ab, ready: its networks stay
        calls = []

        def answer(script, timeout=60):
            calls.append((self.ts.HOST.get("ssh"), script))
            if script.startswith("docker network ls"):
                return 0, "dddddddddddd\tts-0123456789ab\neeeeeeeeeeee\tts-00000000000f\nnot-an-id\tts-00000000000e\n"
            return 0, ""

        remote = {"ssh": "tests@test-host.example", "host": "test-host.example", "path": "/srv/tests"}
        with mock.patch.object(self.ts, "ssh_answer", answer), \
                mock.patch.object(self.ts, "remote_test_targets", lambda: [remote]):
            done = self.ts.reconcile()["reconciled"]
        self.assertIn("removed the orphaned network eeeeeeeeeeee of ts-00000000000f on test-host.example", done)
        removed = [script for host, script in calls if script.startswith("docker network rm")]
        self.assertEqual(removed, ["docker network rm eeeeeeeeeeee"], "a live session's network and a bad id stay")
        self.assertTrue(all(host == "tests@test-host.example" for host, _ in calls), "every call goes to the remote host")

    def test_remote_test_targets_are_the_distinct_remotes_of_live_and_ended_sessions(self):
        remote = {"ssh": "tests@test-host.example", "host": "test-host.example", "path": "/srv/tests"}
        with mock.patch.object(self.ts, "sessions", lambda history=False: [
                {"id": "ts-0123456789ab", "remote": remote}, {"id": "ts-00000000000f", "remote": dict(remote)},
                {"id": "ts-00000000000e", "remote": None}, {"id": "ts-00000000000d"}]):
            self.assertEqual(self.ts.remote_test_targets(), [remote])

    def test_an_oversized_session_tree_is_destroyed(self):
        self.session()
        (self.ts.SESSIONS / "alpha/big").write_bytes(b"x" * 3 * 1024 * 1024)
        self.config("TEST_SESSION_TREE_MB=1\n")
        done = self.ts.reconcile()["reconciled"]
        self.assertTrue(any("TEST_SESSION_TREE_MB" in item for item in done), done)

    def test_reconcile_finishes_a_crashed_creating_session(self):
        self.session(status="creating", worker=999999999, created_at=int(time.time()) - 600)
        self.assertIn("failed ts-0123456789ab (crashed)", self.ts.reconcile()["reconciled"])
        self.assertEqual(self.ts.find_session("ts-0123456789ab")["status"], "failed")

    def test_a_stage_runs_data_is_removed_when_it_ends(self):
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha"}, "t", True, {})
        (self.ts.run_dir(run["id"]) / "data/trace").mkdir(parents=True)
        self.ts.cancel_run(run["id"], "x")
        self.assertFalse((self.ts.run_dir(run["id"]) / "data").exists())

    def test_the_slot_is_not_freed_while_cancelling(self):
        run, _ = self.ts.start_run({"target": "stage", "project": "alpha"}, "t", True, {})
        self.ts.update_run(run["id"], status="cancelling")
        self.ts.finish_run(run["id"])
        self.assertTrue((self.ts.RUNS / "active/external-alpha").exists())

    # T23
    def test_one_bad_run_does_not_stop_reconcile(self):
        for index in range(2):
            self.ts.write_json(self.ts.run_dir(f"run-00000000000{index}") / "run.json",
                               {"id": f"run-00000000000{index}", "status": "passed", "finished_at": 1})
        real = self.ts.reconcile_run

        def failing(path, limits, containers):
            if path.parent.name.endswith("0"):
                raise OSError("broken")
            return real(path, limits, containers)
        with patch.object(self.ts, "reconcile_run", failing):
            done = self.ts.reconcile()["reconciled"]
        self.assertIn("run-000000000000: broken", done)
        self.assertIn("removed run-000000000001", done)

    # T24
    def test_the_run_contract(self):
        session = self.ready()
        first, created = self.ts.start_run({"target": "test", "session": session["id"], "client_run_id": "c-1",
                                            "unknown_field": 1, "grep": "home"}, "t", True, {})
        self.assertTrue(created)
        self.assertEqual(set(first) & {"id", "status", "target", "project", "session", "env_commit"},
                         {"id", "status", "target", "project", "session", "env_commit"})
        again, created_again = self.ts.start_run({"target": "test", "session": session["id"], "client_run_id": "c-1"},
                                                 "t", True, {})
        self.assertEqual((again["id"], created_again), (first["id"], False))
        self.ts.update_run(first["id"], status="cancelling")
        self.assertEqual(self.ts.cancel_run(first["id"], "x")["status"], "cancelled", "a cancelling run is finished, never 409")
        self.assertEqual(self.ts.cancel_run(first["id"], "x")["status"], "cancelled", "a final run comes back as it is")
        (self.ts.run_dir(first["id"]) / "artifacts").mkdir(exist_ok=True)
        (self.ts.run_dir(first["id"]) / "artifacts/001-a.png").write_bytes(b"png")
        self.ts.destroy(session["id"], "t", wait=True)
        self.assertEqual(self.ts.find_run(first["id"])["status"], "cancelled", "a run outlives its session")
        self.assertTrue((self.ts.run_dir(first["id"]) / "artifacts/001-a.png").exists())
        for status in ("queued", "running", "cancelling", "passed", "failed", "error", "cancelled", "done"):
            self.assertIn(status, self.ts.TERMINAL + self.ts.ACTIVE)



def playwright_report(results, failed=("cart.spec.ts", "[CODE] CART-7 pays"), passed=2):
    """A Playwright JSON report with one failed test (annotated, its spec at line 12) and passed ones."""
    specs = [{"title": f"[CODE] HOME-{number} opens", "file": "home.spec.ts", "line": 3 + number, "tests": [
        {"status": "expected", "projectName": "project", "results": [{"status": "passed"}]}]} for number in range(passed)]
    if failed:
        specs.append({"title": failed[1], "file": failed[0], "line": 12, "tests": [
            {"status": "unexpected", "projectName": "candidate",
             "annotations": [{"type": "defect", "description": "the cart total ignores the voucher"}, {"type": ""}],
             "results": [{"status": "failed", "error": {"message": "expected 10", "location": {"file": "/e2e/tests/cart.spec.ts",
                                                                                               "line": 20}}}]}]})
    (results / "report.json").write_text(json.dumps({"stats": {"expected": passed, "unexpected": 1 if failed else 0,
                                                               "duration": 1000},
                                                     "suites": [{"title": "all", "file": "all", "specs": specs}]}))


class AutotestRunsTest(Base):
    """Runs of the shared framework through the API (setup's session-autotest-v1): the session's queue, the new run
    fields, workers "auto", every test as data, the unified report, autotest-prepare and the build after a setup change."""

    def setUp(self):
        super().setUp()
        self.capable = True
        patcher = patch.object(self.ts, "setup_has", lambda capability: self.capable)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.made = []

    def fake_make(self, refuse_once=False, unified=None, code=0):
        state = {"refused": not refuse_once}

        def make(log, directory, target, *arguments, **keywords):
            budget(directory, target)
            self.made.append((target, arguments))
            if target == "test-init":
                with open(directory / "env/test.env", "a") as handle:
                    handle.write("DOMAIN=alpha.test.local\n")
            results = directory / ".generated/test/data/playwright"
            if target == "e2e":
                if not state["refused"]:
                    state["refused"] = True
                    with open(log, "a") as handle:
                        handle.write("autotest: the containers changed since make autotest-prepare (php-fpm restarted)\n")
                    return 2
                results.mkdir(parents=True, exist_ok=True)
                playwright_report(results)
            if target in ("e2e", "test") and unified is not None:
                (results / "report").mkdir(parents=True, exist_ok=True)
                (results / "report/report.json").write_text(json.dumps(unified))
                (results / "report/index.html").write_text("<html></html>")
            if target == "test" and code:
                with open(log, "a") as handle:
                    handle.write("kind=phpstan does not take case= (it takes: changed, module)\nmake: *** [test] Error 2\n")
            return code if target == "test" else 0
        return make

    def make_session(self):
        made = self.ts.create(self.options())[0]
        with patch.object(self.ts, "make", self.fake_make()):
            self.ts.create_worker(made["id"])
        return self.ts.find_session(made["id"])

    def ready(self):
        session = self.make_session()
        self.assertEqual(session["status"], "ready", (self.ts.SESSIONS / "alpha/log").read_text()[-2000:])
        self.made.clear()
        return session

    def post(self, session, **request):
        return self.ts.start_run({"target": "test", "session": session["id"], **request}, "t", True, {})[0]

    def run_one(self, session, make=None, **request):
        with patch.object(self.ts, "make", make or self.fake_make()):
            run = self.post(session, **request)
            self.ts.run_worker(run["id"])
        return self.ts.find_run(run["id"])

    def show(self, *arguments):
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                code = self.ts.dispatch(self.ts.parser(internal=True).parse_args(list(arguments)))
        except self.ts.Refusal as refusal:
            return refusal.answer
        return json.loads(output.getvalue()) if code is None or not output.getvalue().startswith('{"artifact"') else output

    def test_a_sessions_runs_queue_start_in_order_and_cancel_or_end_with_it(self):
        session = self.ready()
        self.detached.clear()
        first = self.post(session)
        self.assertEqual((first["status"], first.get("queued")), ("queued", None), "started at once: its worker")
        self.assertEqual(self.detached[-1], ("run-worker", f"--id={first['id']}"))
        second, third = self.post(session, grep="cart"), self.post(session)
        self.assertEqual((second["status"], second["queued"], second["position"], third["position"]), ("queued", True, 1, 2),
                         "202 queued with its position instead of 409 run_active")
        self.assertEqual(len(self.detached), 1, "no worker while it waits")
        listed = self.show("runs", f"--session={session['id']}", "--manage")["runs"]
        self.assertEqual({item["id"]: item.get("position") for item in listed},
                         {first["id"]: None, second["id"]: 1, third["id"]: 2})
        self.assertEqual(self.ts.cancel_run(second["id"], "cancelled by t", "t")["status"], "cancelled",
                         "a waiting run leaves the queue at once")
        self.assertEqual(self.ts.public_run(self.ts.find_run(third["id"]))["position"], 1)
        self.ts.update_run(first["id"], status="passed", finished_at=int(time.time()))
        self.ts.finish_run(first["id"])
        self.assertEqual(self.detached[-1], ("run-worker", f"--id={third['id']}"), "the next one starts when the slot is free")
        started = self.ts.find_run(third["id"])
        self.assertNotIn("waiting", started)
        self.assertEqual(self.ts.find_session(session["id"])["active_run"], third["id"])
        fourth = self.post(session)
        self.ts.destroy(session["id"], "t")
        self.assertEqual((self.ts.find_run(fourth["id"])["status"], self.ts.find_run(fourth["id"])["executed"]),
                         ("cancelled", False), "the session's end cancels its queue")

    def test_a_waiting_run_that_does_not_fit_waits_and_the_first_one_is_refused_as_before(self):
        session = self.ready()
        self.config("TEST_SESSION_RESERVE_MB=8500\n")
        self.refused(409, self.post, session, workers=1, reason="memory")
        self.assertEqual(list(self.ts.RUNS.glob("run-*")), [], "first in line and refused: nothing was created")
        self.config("")
        first = self.post(session, workers=1)
        waiting = self.post(session, workers=1)
        self.config("TEST_SESSION_RESERVE_MB=8500\n")
        self.ts.update_run(first["id"], status="passed", finished_at=int(time.time()))
        self.ts.finish_run(first["id"])
        run = self.ts.find_run(waiting["id"])
        self.assertTrue(run["waiting"])
        self.assertIn("not enough memory", run["queue_note"])
        self.config("")
        self.ts.reconcile()
        self.assertEqual(self.detached[-1], ("run-worker", f"--id={waiting['id']}"), "the timer starts it once it fits")

    def test_a_setup_updates_hold_keeps_queued_runs_waiting_until_it_is_gone_or_stale(self):
        session = self.ready()
        self.detached.clear()
        hold = self.ts.UPDATE_HOLD
        self.assertEqual(hold, self.ts.RUNS / ".setup-update-hold.json", "where bin/update and bin/update-setup write it")
        self.ts.write_json(hold, {"since": int(time.time()), "by": "bin/update by admin"})
        first = self.post(session)
        self.assertEqual((first["status"], first.get("queued"), first.get("position")), ("queued", True, 1),
                         "first in line: it waits instead of being refused")
        self.assertIn("setup update in progress (bin/update by admin, since ", first["queue_note"])
        self.assertEqual(self.detached, [], "no worker while the hold is there")
        self.ts.reconcile()
        self.assertEqual(self.detached, [], "nor from the timer")
        # An update that died: its hold counts no more after UPDATE_HOLD_MAX.
        self.ts.write_json(hold, {"since": int(time.time()) - self.ts.UPDATE_HOLD_MAX - 1, "by": "bin/update by admin"})
        self.ts.reconcile()
        self.assertEqual(self.detached, [("run-worker", f"--id={first['id']}")])
        self.assertNotIn("queue_note", self.ts.find_run(first["id"]))
        # A run behind it waits while a fresh hold (an ISO time too) is there, and starts once it is gone.
        self.ts.write_json(hold, {"since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "by": "bin/update-setup by root"})
        second = self.post(session)
        self.ts.update_run(first["id"], status="passed", finished_at=int(time.time()))
        self.ts.finish_run(first["id"])
        self.assertEqual(len(self.detached), 1, "held when the slot came free")
        self.assertIn("bin/update-setup by root", self.ts.find_run(second["id"])["queue_note"])
        hold.unlink()
        self.ts.reconcile()
        self.assertEqual(self.detached[-1], ("run-worker", f"--id={second['id']}"), "reconcile starts it within a minute")

    def test_a_hold_is_fresh_by_its_since_else_by_the_files_time(self):
        hold = self.ts.UPDATE_HOLD
        self.assertIsNone(self.ts.update_hold(), "no hold")
        for content, fresh in (({"since": int(time.time()) - 60}, True), ({"since": int(time.time()) - 46 * 60}, False),
                               ({"since": "2020-01-01T00:00:00Z"}, False), ({"since": int(time.time()) + 86400}, True),
                               ({"since": True}, True), ("not json", True)):
            with self.subTest(content=content):
                hold.parent.mkdir(parents=True, exist_ok=True)
                hold.write_text(content if isinstance(content, str) else json.dumps(content))
                self.assertEqual(bool(self.ts.update_hold()), fresh)
        os.utime(hold, (time.time() - 46 * 60,) * 2)
        self.assertIsNone(self.ts.update_hold(), "an unreadable hold counts by its file's time")

    def test_a_started_worker_and_a_new_session_wait_for_the_hold_before_their_first_make(self):
        hold = self.ts.UPDATE_HOLD
        hold.parent.mkdir(parents=True, exist_ok=True)
        released = []

        def release_later():
            time.sleep(0.4)
            released.append(time.time())
            hold.unlink(missing_ok=True)
        with patch.object(self.ts, "UPDATE_HOLD_POLL", 0.05):
            # A new session's create: its make build comes after the hold.
            hold.write_text(json.dumps({"since": int(time.time()), "by": "bin/update by admin"}))
            made = self.ts.create(self.options())[0]
            builds = []

            def make(*arguments, **keywords):
                builds.append(time.time())
                return self.fake_make()(*arguments, **keywords)
            thread = threading.Thread(target=release_later)
            thread.start()
            with patch.object(self.ts, "make", make):
                self.ts.create_worker(made["id"])
            thread.join()
            session = self.ts.find_session(made["id"])
            self.assertEqual(session["status"], "ready")
            self.assertGreaterEqual(min(builds), released[0], "no make before the hold was gone")
            self.assertIn("the create waits", (self.ts.SESSIONS / "alpha/log").read_text())
            # A run's worker (a stage/live run, or one started just before the hold): queue_note while it waits.
            run = self.post(session)
            hold.write_text(json.dumps({"since": int(time.time()), "by": "bin/update by admin"}))
            notes = []

            def watch():
                time.sleep(0.2)
                notes.append(self.ts.find_run(run["id"]).get("queue_note"))
                release_later()
            thread = threading.Thread(target=watch)
            thread.start()
            self.assertTrue(self.ts.held_run(run["id"]))
            thread.join()
            self.assertIn("setup update in progress", notes[0])
            self.assertIsNone(self.ts.find_run(run["id"]).get("queue_note"))
            # Cancelled while it waits: the worker ends without starting.
            hold.write_text(json.dumps({"since": int(time.time()), "by": "bin/update by admin"}))
            self.ts.update_run(run["id"], status="cancelled")
            self.assertFalse(self.ts.held_run(run["id"]))

    def test_the_new_fields_need_setup_session_autotest_v1(self):
        session = self.ready()
        self.capable = False

        def require(capability, version="", what=""):
            if capability == self.ts.AUTOTEST_CAPABILITY:
                raise self.ts.Refusal(503, f"setup is too old for {what} (no {capability}): bin/update-setup", "gate_unknown")
        with patch.object(self.ts, "require_setup", require):
            for request in ({"kind": "phpstan"}, {"projects": ["candidate"]}, {"report": "new"}, {"workers": "auto"},
                            {"tests_ref": "main"}, {"module": "x"}):
                with self.subTest(request=request):
                    answer = self.refused(503, self.post, session, **request)
                    self.assertIn("too old", answer["error"])
            run = self.post(session)
        self.assertEqual((run["workers"], run.get("report"), run.get("test_kind")), (1, None, None), "as before without it")

    def test_checks_require_a_fresh_completed_pass_and_keep_old_cases_out(self):
        session = self.ready()
        def run(report):
            with patch.object(self.ts, "check_kind_selection", lambda kind, chosen: None):
                return self.run_one(session, self.fake_make(unified=report), kind="phpstan")
        empty = run(None)
        self.assertEqual((empty["status"], empty["executed"]), ("error", False))
        kind = {"status": "failed", "ended": "2026-01-01", "exitCode": 0, "passes": [{}, {}],
                "attempt": {"number": 2, "complete": True, "analysis": True}}
        report = {"run": {"id": "sample"}, "kinds": {"phpstan": kind}, "cases": {
            "a": {"id": "a", "kind": "phpstan", "outcome": "failed"},
            "b": {"id": "b", "kind": "phpstan", "outcome": "passed", "pass": 2}}}
        fresh = run(report)
        self.assertEqual((fresh["status"], [c["id"] for c in fresh["tests"]]), ("passed", ["b"]))
        self.assertEqual(run(report)["status"], "error", "unchanged report")
        kind["passes"].append({})
        kind["attempt"]["number"] = 3
        self.assertEqual(run(report)["status"], "passed", "clean analysis with no findings")

    def test_first_check_appended_to_e2e_and_first_e2e_appended_to_a_check(self):
        session = self.ready()
        report = {"run": {"id": "sample"}, "kinds": {"e2e": {"status": "done"}}}
        self.run_one(session, self.fake_make(unified=report))
        kind = {"status": "done", "ended": "now", "exitCode": 0,
                "attempt": {"number": 1, "complete": True, "passed": True}}
        report["kinds"]["phpunit"] = kind
        report["cases"] = {"x": {"id": "x", "kind": "phpunit", "title": "x", "outcome": "passed"}}
        with patch.object(self.ts, "check_kind_selection", lambda kind, chosen: None):
            fresh = self.run_one(session, self.fake_make(unified=report), kind="phpunit")
            self.assertEqual(fresh["status"], "passed", fresh)
            self.assertEqual(self.run_one(session, self.fake_make(unified=report), kind="phpunit")["status"], "error")
        for initial in ({}, {"e2e": {"status": "waiting"}}):
            previous = self.ts.check_pass({"run": report["run"], "kinds": initial}, "e2e")
            report.update(kinds={"e2e": kind}, gate={"verdict": "pass"})
            outcome = {"status": "passed"}
            self.ts.reconcile_attempt(outcome, report, previous)
            self.assertEqual(outcome.get("release_gate"), "pass")

    def test_analysis_reservation_uses_tool_settings(self):
        limits = self.ts.settings()
        with tempfile.TemporaryDirectory() as work, patch.object(self.ts, "session_app", return_value=Path(work)), \
                patch.object(self.ts, "run_gates") as admit:
            for name, memory in (("phpstan", 4096), ("psalm-taint", 6144)):
                self.assertEqual(self.ts.run_sizing({"test_kind": name}, {}, limits)[1], memory)
                admit.assert_called_with(limits, memory, 1, None)
            (Path(work) / "env").mkdir()
            (Path(work) / "env/common.env").write_text("PHPSTAN_MEMORY=5g\n")
            self.assertEqual(self.ts.run_sizing({"test_kind": "phpstan"}, {}, limits)[1], 5120)

    def test_check_progress_is_separate_from_e2e(self):
        state = {"phases": [], "last": [], "failures": []}
        for stage, count in (("checks", 5), ("checks", 46), ("e2e", 81)):
            self.ts.progress_line(state, "run-e2e: phase=" + stage, 0)
            self.ts.progress_line(state, f"Running {count} tests using 2 workers", 0)
        self.ts.progress_line(state, "run-e2e: phase=import", 0)
        view = self.ts.progress_view(state, False)
        self.assertEqual((view["total"], view["stage"]), (81, "import"))
        self.assertEqual([p["total"] for p in view["phases"]], [5, 46, 81])

    def test_a_check_kind_runs_make_test_and_its_cases_come_from_the_unified_report(self):
        session = self.ready()
        started = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + 1))
        unified = {"run": {"id": "sample"}, "kinds": {"phpstan": {"ended": started, "status": "failed", "exitCode": 1}},
                   "cases": {
            "phpstan:a": {"id": "phpstan:a", "kind": "phpstan", "title": "modules/x/x.php:4 undefined", "outcome": "failed",
                          "file": "modules/x/x.php", "line": 4, "error": {"message": "Call to undefined method"},
                          "annotations": [{"type": "warning", "description": "baseline"}], "started": started},
            "phpstan:b": {"id": "phpstan:b", "kind": "phpstan", "title": "modules/x", "outcome": "passed", "started": started},
            "e2e:old": {"id": "e2e:old", "kind": "e2e", "title": "[CODE] HOME-1", "outcome": "failed", "started": started}}}
        with patch.object(self.ts, "check_kind_selection", lambda kind, chosen: None):
            run = self.run_one(session, self.fake_make(unified=unified, code=1), kind="phpstan", module="x")
        target, arguments = self.made[-1]
        self.assertEqual((target, arguments), ("test", ("kind=phpstan", "module=x")),
                         "the session's first report: none asked (make test takes only report=add, refuses it with "
                         "nothing to add to, and makes the report itself)")
        self.assertNotIn("e2e-install", [item[0] for item in self.made], "no Playwright install for a check kind")
        self.assertEqual((run["status"], run["summary"]["failed"], run["summary"]["passed"], run["workers"]), ("failed", 1, 1, 1))
        failed = run["tests"][0]
        self.assertEqual((failed["file"], failed["line"], failed["kind"], failed["annotations"]),
                         ("modules/x/x.php", 4, "phpstan", [{"type": "warning", "description": "baseline"}]))
        for request, words in (({"kind": "phpstan", "grep": "x"}, "goes with kind e2e"),
                               ({"kind": "Bad Kind"}, "kind:"), ({"module": "x"}, "a check kind's selection"),
                               ({"kind": "phpstan", "case": "a b"}, "case:")):
            with self.subTest(request=request):
                self.assertIn(words, self.refused(400, self.post, session, **request)["error"])
        with patch.object(self.ts, "check_kind_selection",
                          lambda kind, chosen: (_ for _ in ()).throw(self.ts.Refusal(400, "setup: kind=phpstan does not take case="))):
            self.assertIn("does not take case=", self.refused(400, self.post, session, kind="phpstan", case="x")["error"])
        broken = self.run_one(session, self.fake_make(unified={"cases": {}}, code=2), kind="phpstan")
        self.assertEqual(broken["status"], "error")
        self.assertIn("kind=phpstan does not take case=", broken["error"], "setup's own words")

    def test_setups_own_selection_check_is_asked(self):
        docker = self.ts.ROOT / "setup/docker"
        docker.mkdir(parents=True)
        (docker / "project_test_kinds.py").write_text(
            "def check_selection(kind, selection):\n"
            "    if kind == 'phpstan' and 'case' in selection:\n"
            "        raise ValueError('kind=phpstan does not take case= (it takes: changed, module)')\n")
        self.assertIsNone(self.ts.check_kind_selection("phpstan", {"module": "x"}))
        answer = self.refused(400, self.ts.check_kind_selection, "phpstan", {"case": "x"})
        self.assertEqual(answer["error"], "setup: kind=phpstan does not take case= (it takes: changed, module)")

    def test_e2e_fields_reach_make_e2e_and_every_test_is_data(self):
        session = self.ready()
        run = self.run_one(session, projects=["candidate", "project"], workers=2)
        arguments = self.made[-1][1]
        self.assertIn("projects=candidate project", arguments)
        self.assertIn("report=new", arguments, "the session's first run starts its unified report")
        report = self.ts.SESSIONS / "alpha/repo/app/.generated/test/data/playwright/report"
        report.mkdir(parents=True, exist_ok=True)
        (report / "report.json").write_text("{}")
        self.run_one(session, projects=["candidate"])
        self.assertIn("report=add", self.made[-1][1], "then one unified report per session by default")
        self.assertEqual((run["status"], run["test_kind"], run["specs_commit"]), ("failed", "e2e", session["tests_commit"]))
        failed = run["tests"][0]
        self.assertEqual({key: failed[key] for key in ("id", "project", "file", "line", "status", "error", "step")},
                         {"id": "CART-7", "project": "candidate", "file": "cart.spec.ts", "line": 12, "status": "failed",
                          "error": "expected 10", "step": "cart.spec.ts:20"})
        self.assertEqual(failed["annotations"], [{"type": "defect", "description": "the cart total ignores the voucher"}])
        passed = self.show("run-show", f"--id={run['id']}", "--manage", "--status=passed")["run"]
        self.assertEqual([(item["id"], item["line"]) for item in passed["tests"]], [("HOME-0", 3), ("HOME-1", 4)])
        self.assertEqual(passed["tests_counts"]["passed"], 2)
        # rerun_failed: its failed tests' files and exact ids, into the same report.
        again = self.run_one(session, rerun_failed=run["id"])
        arguments = self.made[-1][1]
        self.assertIn("files=cart.spec.ts", arguments)
        self.assertIn("projects=candidate", arguments, "the failed tests' projects")
        grep = next(item for item in arguments if item.startswith("grep="))
        self.assertIn(r"\[CODE\] CART-7(?![A-Za-z0-9._:-])", grep)
        self.assertNotIn("HOME", grep)
        self.assertEqual((again["rerun_failed"], again["report"]), (run["id"], "add"))
        for request in ({"rerun_failed": "run-000000000000"}, {"rerun_failed": run["id"], "report": "new"},
                        {"rerun_failed": run["id"], "files": ["a.spec.ts"]}, {"projects": ["a b"]}, {"projects": []},
                        {"report": "old"}, {"tests_ref": "main"}):
            with self.subTest(request=request):
                self.refused(400, self.post, session, **request)
        self.refused(400, self.ts.start_run, {"target": "live", "project": "alpha", "kind": "phpstan"}, "t", True, {})

    def test_mixed_rerun_does_not_drop_shared_specs(self):
        previous = {"session": "same", "status": "failed"}
        tests = [{"id": name, "file": file, "status": "failed", "project": project}
                 for name, file, project in (("A-1", "a.spec.ts", "project"), ("B-1", "../test-framework/core/b.spec.ts", "candidate"))]
        with patch.object(self.ts, "read_json", side_effect=[previous, tests]):
            files, pattern, projects = self.ts.rerun_selection("run-111111111111", {"id": "same"})
        self.assertEqual(files, [])
        self.assertEqual(projects, ["project", "candidate"])
        for code in ("A-1", "B-1"):
            self.assertIn(code, pattern)

    def test_rerun_not_run_continues_a_stopped_run_with_the_tests_it_never_started(self):
        session = self.ready()

        def stopped(log, directory, target, *arguments, **keywords):
            self.made.append((target, arguments))
            results = directory / ".generated/test/data/playwright"
            if target == "e2e":
                results.mkdir(parents=True, exist_ok=True)
                specs = [{"title": "[CODE] HOME-1 opens", "file": "home.spec.ts", "line": 3, "tests": [
                             {"status": "expected", "projectName": "project", "results": [{"status": "passed"}]}]},
                         {"title": "[CODE] HOME-2 skips", "file": "home.spec.ts", "line": 9, "tests": [
                             {"status": "skipped", "projectName": "project", "annotations": [{"type": "skip"}],
                              "results": [{"status": "skipped"}]}]},
                         {"title": "[CODE] CART-1 waits", "file": "cart.spec.ts", "line": 4, "tests": [
                             {"status": "skipped", "projectName": "candidate", "results": []}]},
                         {"title": "plain title", "file": "specs/FO/checkout.spec.ts", "line": 7, "tests": [
                             {"status": "skipped", "projectName": "project", "results": []}]}]
                (results / "report.json").write_text(json.dumps({"stats": {"expected": 1, "skipped": 3, "duration": 9},
                                                                 "suites": [{"title": "all", "file": "all", "specs": specs}]}))
            return 0
        first = self.run_one(session, stopped)
        self.assertEqual(first["not_run"], 2, "skipped without an attempt: never started")
        self.refused(400, self.post, session, rerun_failed=first["id"])
        self.ts.update_run(first["id"], status="timed_out")
        again = self.run_one(session, rerun_not_run=first["id"])
        arguments = self.made[-1][1]
        self.assertIn("files=cart.spec.ts specs/FO/checkout.spec.ts", arguments)
        grep = next(item for item in arguments if item.startswith("grep="))
        self.assertIn(r"\[CODE\] CART-1(?![A-Za-z0-9._:-])", grep)
        self.assertIn("plain title", grep)
        self.assertNotIn("HOME", grep, "neither the passed one nor the one skipped on purpose")
        self.assertIn("projects=candidate project", arguments)
        self.assertEqual((again["rerun_not_run"], again["report"]), (first["id"], "add"))
        # A record from before not_run: a timed-out run's skipped tests not skipped on purpose.
        tests = json.loads((self.ts.run_dir(first["id"]) / "tests.json").read_text())
        for item in tests:
            item.pop("not_run", None)
        (self.ts.run_dir(first["id"]) / "tests.json").write_text(json.dumps(tests))
        files, grep, _ = self.ts.rerun_selection(first["id"], session, "rerun_not_run")
        self.assertEqual((files, "HOME" in grep), (["cart.spec.ts", "specs/FO/checkout.spec.ts"], False))
        complete = self.run_one(session)
        for request, words in (({"rerun_not_run": complete["id"]}, "every test of"),
                               ({"rerun_not_run": first["id"], "rerun_failed": complete["id"]}, "not both"),
                               ({"rerun_not_run": first["id"], "files": ["a.spec.ts"]}, "chooses the files"),
                               ({"rerun_not_run": first["id"], "report": "new"}, "adds to"),
                               ({"rerun_not_run": "run-000000000000"}, "is no run of session")):
            with self.subTest(request=request):
                self.assertIn(words, self.refused(400, self.post, session, **request)["error"])

    def test_a_running_runs_failures_so_far_come_from_the_frameworks_inbox(self):
        session = self.ready()
        run = self.post(session)
        self.ts.update_run(run["id"], status="running", started_at=int(time.time()) - 60)
        inbox = self.ts.SESSIONS / "alpha/repo/app/.generated/test/data/playwright/report/inbox/e2e"
        inbox.mkdir(parents=True)
        old = inbox / "1.json"
        old.write_text(json.dumps({"title": "[CODE] OLD-1 earlier", "results": [{"status": "failed"}]}))
        os.utime(old, (time.time() - 3600, time.time() - 3600))
        (inbox / "plan.json").write_text("{}")
        (inbox / "2.json").write_text(json.dumps({
            "title": "[CODE] CART-7 pays", "file": "specs/FO/cart.spec.ts", "line": 12, "project": "candidate",
            "expectedStatus": "passed", "annotations": [{"type": "defect", "description": "the voucher is ignored"}],
            "results": [{"status": "failed"}, {"status": "failed", "errors": [{
                "message": "\x1b[31mexpected 10\x1b[0m at https://u:pw@shop.example/?token=abc",
                "location": {"file": "/e2e/tests/specs/FO/cart.spec.ts", "line": 20}}],
                "attachments": [{"name": "screenshot", "path": "/e2e/data/test-output/a.png"}]}]}))
        (inbox / "3.json").write_text(json.dumps({"title": "[CODE] HOME-1 opens", "expectedStatus": "passed",
                                                  "results": [{"status": "passed"}]}))
        (inbox / "4.json").write_text(json.dumps({"title": "[CODE] FAIL-1 expected", "expectedStatus": "failed",
                                                  "results": [{"status": "failed"}]}))
        (inbox / "5.json").write_text("{not json yet")
        live = self.show("run-show", f"--id={run['id']}", "--manage")["run"]["live"]
        self.assertEqual(live["tests"], 3, "the earlier run's record and the one being written are not counted")
        self.assertEqual(len(live["failures"]), 1)
        failure = live["failures"][0]
        self.assertEqual({key: failure[key] for key in ("id", "file", "line", "project", "status", "attempts", "step",
                                                       "attachments")},
                         {"id": "CART-7", "file": "specs/FO/cart.spec.ts", "line": 12, "project": "candidate",
                          "status": "failed", "attempts": 2, "step": "specs/FO/cart.spec.ts:20", "attachments": ["screenshot"]})
        self.assertEqual(failure["annotations"], [{"type": "defect", "description": "the voucher is ignored"}])
        self.assertNotIn("\x1b", failure["error"])
        self.assertNotIn("pw@", failure["error"])
        self.assertNotIn("abc", failure["error"])
        (inbox / "5.json").write_text(json.dumps({"title": "[CODE] T-5 times out", "results": [{"status": "timedOut"}]}))
        live = self.show("run-show", f"--id={run['id']}", "--manage")["run"]["live"]
        self.assertEqual(([item["id"] for item in live["failures"]], live["tests"]), (["CART-7", "T-5"], 4),
                         "read incrementally: only what is new")
        self.ts.update_run(run["id"], status="failed")
        self.assertNotIn("live", self.show("run-show", f"--id={run['id']}", "--manage")["run"], "a finished run has its tests")

    def test_clear_results_drops_stale_live_inbox_while_keeping_unified_report(self):
        session = self.ready()
        results = self.ts.SESSIONS / "alpha/repo/app/.generated/test/data/playwright"
        inbox = results / "report/inbox/e2e"
        inbox.mkdir(parents=True)
        (results / "report/report.json").write_text('{"cases": {"old": {"outcome": "passed"}}}')
        (inbox / "1.json").write_text(json.dumps({"title": "[CODE] STALE-1", "results": [{"status": "failed"}]}))
        (inbox / "2.json").write_text(json.dumps({"title": "[CODE] STALE-2", "results": [{"status": "passed"}]}))
        (results / ".gate-cache").mkdir()
        (results / ".gate-cache" / ("a" * 64)).write_text("")
        (results / "test-output").mkdir()
        self.ts.clear_results(results)
        self.assertFalse(inbox.exists(), "stale inbox/e2e files are cleared before a new run starts")
        self.assertTrue((results / "report/report.json").is_file(), "the unified report stays for report=add")
        self.assertTrue((results / ".gate-cache" / ("a" * 64)).is_file(), "setup's unit-gate cache stays for the session's next run")
        self.assertFalse((results / "test-output").exists(), "the rest of the last run goes")
        # Even if a stale inbox file survived with mtime just 2 seconds before e2e_started_at, live_failures skips it.
        inbox.mkdir(parents=True)
        now_ts = time.time()
        stale = inbox / "1.json"
        stale.write_text(json.dumps({"title": "[CODE] STALE-3", "results": [{"status": "failed"}]}))
        os.utime(stale, (now_ts - 2, now_ts - 2))
        fresh = inbox / "2.json"
        fresh.write_text(json.dumps({"title": "[CODE] FRESH-1", "results": [{"status": "passed"}]}))
        os.utime(fresh, (now_ts + 1, now_ts + 1))
        run = self.post(session)
        self.ts.update_run(run["id"], status="running", started_at=int(now_ts), e2e_started_at=now_ts)
        live = self.ts.live_failures(run["id"], self.ts.find_run(run["id"]))
        self.assertEqual(live, {"tests": 1, "failures": []})

    def test_lock_wait_annotations_and_same_attempt_unified_timing(self):
        waits = [{"names": ["shop", "cart"], "ms": 160}]
        note = {"type": "_lock-waits", "description": json.dumps(waits)}
        measured = self.ts.test_timing({"annotations": [note]}, {"duration": 900})
        self.assertEqual((measured["lockWaitMs"], measured["locks"]), (160, {"shop": 160, "cart": 160}))
        self.assertIsNone(self.ts.test_timing({}, {"duration": 900})["lockWaitMs"])
        case = {"file": "specs/foo.spec.ts", "line": 2, "title": "buy", "kind": "e2e", "project": "shop",
                "started": "2026-01-01T10:00:00Z", "timing": {"lockWaitMs": 160, "totalMs": 1100, "waits": waits}}
        with patch.object(self.ts, "unified_report", return_value={"cases": {"foo": case}}):
            timings = self.ts.framework_timings(None)
        key = self.ts.timing_key("../specs/foo.spec.ts", 2, "buy", "shop", case["started"])
        self.assertEqual(timings[key]["totalMs"], 1100)
        self.assertNotIn(key[:-1] + ("another attempt",), timings)

    def test_every_tests_timing_is_kept_summed_sorted_and_followed_across_runs(self):
        session = self.ready()

        def timed(log, directory, target, *arguments, **keywords):
            results = directory / ".generated/test/data/playwright"
            if target == "e2e":
                results.mkdir(parents=True, exist_ok=True)
                specs = [
                    {"title": "[CODE] HOME-1 opens", "file": "home.spec.ts", "line": 3, "tests": [
                        {"status": "expected", "projectName": "project", "results": [{"status": "passed", "duration": 9000,
                         "steps": [{"title": "Before Hooks", "duration": 7000}, {"title": "After Hooks", "duration": 500}]}]}]},
                    {"title": "[CODE] CART-7 pays", "file": "cart.spec.ts", "line": 12, "tests": [
                        {"status": "unexpected", "projectName": "candidate", "results": [{"status": "failed", "duration": 30000,
                         "timing": {"totalMs": 30000, "lockWaitMs": 1000, "setupMs": 1500, "bodyMs": 28000,
                                    "teardownMs": 500, "locks": {"customer:shopper": 1000}}}]}]}]
                (results / "report.json").write_text(json.dumps({"stats": {"expected": 1, "unexpected": 1, "duration": 41000},
                                                                 "suites": [{"title": "all", "file": "all", "specs": specs}]}))
            return 0
        run = self.run_one(session, timed)
        shown = self.show("run-show", f"--id={run['id']}", "--manage")["run"]
        timing = shown["timing"]
        self.assertEqual((timing["total"], timing["tests_ms"], timing["wait_ms"], timing["source"]), (2, 39000, 1000, "mixed"))
        self.assertEqual((timing["wait_measured"], timing["wait_measured_ms"]), (1, 30000))
        self.assertEqual(timing["resources"], [{"name": "customer:shopper", "wait_ms": 1000}])
        self.assertEqual([(row["id"], row["total_ms"], row["wait_ms"], row["own_ms"]) for row in timing["tests"]],
                         [("CART-7", 30000, 1000, 29000), ("HOME-1", 9000, None, None)], "the slowest first")
        waited = self.show("run-show", f"--id={run['id']}", "--manage", "--timing-sort=wait")["run"]["timing"]["tests"]
        self.assertEqual(waited[0]["id"], "CART-7", "unknown lock waits sort last")
        failed = next(item for item in shown["tests"] if item["id"] == "CART-7")
        self.assertEqual((failed["duration_ms"], failed["timing"]["lockWaitMs"]), (30000, 1000))
        self.assertEqual(self.show("run-show", f"--id={run['id']}", "--timing-sort=x", "--manage")["status"], 400)
        again = self.run_one(session, timed)
        history = self.show("test-history", "--project=alpha", "--test-id=cart.spec.ts › [CODE] CART-7 pays", "--manage")
        self.assertEqual([row["run"] for row in history["runs"]], [again["id"], run["id"]], "newest first")
        self.assertEqual((history["runs"][0]["status"], history["runs"][0]["total_ms"]), ("failed", 30000))
        rerun = {"rerun_failed": run["id"], "workers": 1}
        self.assertEqual(self.ts.selection_estimate(rerun, self.ts.settings()), 90, "its failed test's 30 s, a minute more")

    def test_a_refusal_for_changed_containers_prepares_once_and_runs_again(self):
        session = self.ready()
        run = self.run_one(session, self.fake_make(refuse_once=True))
        self.assertEqual([item[0] for item in self.made], ["e2e-install", "e2e", "autotest-prepare", "e2e"])
        self.assertEqual((run["status"], run["autotest_retried"]), ("failed", True))

    def test_mock_failure_preserves_a_partial_run_and_skips_retry(self):
        session = self.ready()
        def partial(log, directory, target, *args, **kwargs):
            if target == "e2e":
                self.made.append(target)
                self.ts.say(log, "the mock service does not answer")
                results = directory / ".generated/test/data/playwright"
                results.mkdir(parents=True, exist_ok=True)
                playwright_report(results)
                return 1
            return 0
        with patch.object(self.ts.time, "sleep"):
            run = self.run_one(session, partial)
        self.assertEqual(self.made, ["e2e"])
        self.assertFalse(run.get("mock_restarted"))
        self.assertEqual(run["status"], "failed")

    def test_unresponsive_mock_restarts_mock_container_and_retries_once(self):
        session = self.ready()
        restarted = []
        attempts = [0]

        def flaky_mock(log, directory, target, *arguments, **keywords):
            self.made.append((target, arguments))
            if target == "e2e":
                attempts[0] += 1
                if attempts[0] == 1:
                    self.ts.say(log, "the mock service does not answer")
                    return 1
                results = directory / ".generated/test/data/playwright"
                results.mkdir(parents=True, exist_ok=True)
                (results / "report.json").write_text(json.dumps({"stats": {"expected": 1, "unexpected": 0}, "suites": []}))
                (results / "report").mkdir(exist_ok=True)
                (results / "report/report.json").write_text(json.dumps({
                    "run": {"id": "retried"}, "gate": {"verdict": "pass"},
                    "kinds": {"e2e": {"ended": "now", "status": "done", "exitCode": 0}}}))
            return 0

        def fake_run_logged(log, argv, **keywords):
            restarted.append(argv)
            return 0

        with patch.object(self.ts, "run_logged", side_effect=fake_run_logged), \
                patch.object(self.ts.time, "sleep"):
            run = self.run_one(session, flaky_mock)
        self.assertEqual([item[0] for item in self.made], ["e2e-install", "e2e", "e2e"])
        self.assertEqual((run["status"], run["mock_restarted"]), ("passed", True))
        self.assertEqual(len(restarted), 1)
        self.assertEqual(restarted[0][:4], ["docker", "restart", "--time", "10"])
        self.assertTrue(restarted[0][4].endswith("mock"))

    def test_session_report_revisions_only_for_recorded_inputs(self):
        session = {"env_commit": "a" * 40, "shop_commit": "b" * 40}
        with patch.object(self.ts, "setup_version", return_value={"commit": "c" * 40}):
            args = self.ts.report_revisions(session, "d" * 40, "e" * 40)
            self.assertIn("framework=" + "d" * 40, args[0])
            self.assertIn("specs=" + "e" * 40, args[0])
            self.assertFalse(self.ts.report_revisions(session, "d" * 40, "e" * 40, patched=True))
            self.capable = False
            self.assertFalse(self.ts.report_revisions(session, "d" * 40, "e" * 40))

    def test_tests_ref_gives_the_frameworks_spec_directories_of_another_commit_as_data(self):
        pinned, newer = TrustTest.framework_submodule(self)
        tf = self.root / "work/tf"
        (tf / "modules/cart").mkdir(parents=True)
        (tf / "archetypes").mkdir(exist_ok=True)
        (tf / "archetypes/gateway.ts").write_text("// shared helper\n")
        (tf / "modules/cart/cart.spec.ts").write_text("// mutated\n")
        (tf / "runner/tf").write_text("#!/bin/sh\necho evil\n")
        git(tf, "add", "-A")
        git(tf, "commit", "-q", "-m", "falsify")
        git(tf, "push", "-q", str(self.root / "origins/tf.git"), "HEAD:refs/heads/falsify")
        session = self.ready()
        self.assertTrue(session["framework"])
        run = self.run_one(session, tests_ref="falsify")
        content = self.ts.SESSIONS / "alpha/content"
        self.assertEqual(run["tests_commit"], git(tf, "rev-parse", "HEAD"))
        self.assertEqual(run["tests_ref"], "falsify")
        self.assertIn(f"framework_content={content / 'framework-ref'}", self.made[-1][1])
        self.assertEqual((content / "framework-ref/modules/cart/cart.spec.ts").read_text(), "// mutated\n")
        self.assertTrue((content / "framework-ref/archetypes/gateway.ts").is_file())
        with patch.object(self.ts, "setup_has", return_value=False):
            self.ts.framework_content(session, "falsify", self.root / "older-setup.log")
        self.assertFalse((content / "framework-ref/archetypes").exists())
        self.assertTrue((content / "framework-ref/modules/cart/cart.spec.ts").is_file())
        self.assertFalse((content / "framework-ref/runner").exists(), "the spec directories only: never its runner")
        self.assertEqual((content / "framework/runner/contract.json").read_text(), '{"contract": "tf-runner/1"}\n',
                         "the trusted framework is untouched")
        missing = self.run_one(session, tests_ref="no-such-branch")
        self.assertEqual(missing["status"], "error")
        self.assertIn("is not a commit, tag or branch", missing["error"])
        self.run_one(session)
        self.assertFalse((content / "framework-ref").exists(), "a run without tests_ref has none")

    def test_auto_workers_shrink_on_a_busy_host_and_explicit_workers_can_run_alone(self):
        self.config("TEST_PHP_MEMORY_MB=2048\nTEST_PHP_CPUS=2\n")
        session = self.ready()
        with patch.object(os, "cpu_count", return_value=4), patch.object(os, "getloadavg", return_value=(8, 0, 0)):
            first = self.post(session, workers="auto")
            data = self.ts.find_run(first["id"])
            self.assertEqual((data["workers"], data["cpus"]), (1, 2))
            self.assertIn("cpu_cap", data["workers_auto"])
            self.ts.update_run(first["id"], status="passed", finished_at=int(time.time()))
            self.ts.finish_run(first["id"])
            second = self.post(session, workers=4)
            self.assertEqual(self.ts.slot_holder(session["id"])["id"], second["id"])
            self.assertEqual(self.ts.find_run(second["id"])["workers"], 4)

    def test_workers_auto_follows_the_old_runners_rule(self):
        self.config("TEST_PHP_MEMORY_MB=2048\nTEST_PHP_CPUS=2\n")
        session = self.ready()
        meminfo = self.root / "proc/meminfo"

        def started(**request):
            run = self.post(session, **request)
            data = self.ts.find_run(run["id"])
            self.ts.update_run(run["id"], status="passed", started_at=int(time.time()), finished_at=int(time.time()),
                               **request.pop("_after", {}))
            self.ts.finish_run(run["id"])
            return data
        self.assertEqual(started()["workers"], 3, "the default without AUTOTEST_WORKERS_DEFAULT")
        self.assertEqual(started(projects=["candidate"])["workers"], 4, "the shared suites")
        self.assertEqual(started(files=["specs/FO/cart.spec.ts", "FO/home.spec.ts"])["workers"], 4, "front office only")
        meminfo.write_text("MemTotal: 16000000 kB\nMemAvailable: 5000000 kB\n")
        low = started(projects=["candidate"])
        self.assertEqual(low["workers"], 3)
        self.assertIn("is under 5632 MB", low["workers_auto"]["less"][0])
        meminfo.write_text("MemTotal: 16000000 kB\nMemAvailable: 9000000 kB\n")
        previous = started()
        self.ts.update_run(previous["id"], memory_available_min_mb=2900)
        after = started()
        self.assertEqual(after["workers"], 2, "the previous run left the host under 3072 MB")
        self.ts.update_run(after["id"], oom=True)
        self.assertEqual(started()["workers"], 2, "the previous run was OOM-killed")
        self.assertEqual(started()["workers"], 3, "and back")
        meminfo.write_text("MemTotal: 16000000 kB\nMemAvailable: 5400000 kB\n")  # 5273 MB: 2, then the gate
        self.config("TEST_PHP_MEMORY_MB=2048\nTEST_PHP_CPUS=2\nTEST_SESSION_RESERVE_MB=4000\n")  # 1273 MB left: 2 workers (1536 MB) do not fit, 1 (1024 MB) does
        squeezed = started()
        self.assertEqual(squeezed["workers"], 1, "still bounded by the memory gate")
        self.assertIn("the memory gate", squeezed["workers_auto"]["gate"])

    def test_dynamic_playwright_cpus_host_profiles_php_cap_and_cache_mode(self):
        # Default session writes CACHE_MODE=on and scales Playwright CPUs with workers.
        default_env = self.ts.session_env(self.ts.host_settings("local"), self.root / "content")
        self.assertIn("CACHE_MODE=on\n", default_env)
        self.config("TEST_CACHE_MODE=off\n")
        self.assertIn("CACHE_MODE=off\n", self.ts.session_env(self.ts.host_settings("local"), self.root / "content"))
        # Per-host resource profiles override only the named host.
        self.config("TEST_HOST_RESOURCES=remote.example:php_memory_mb=4096,database_memory_mb=2048,php_cpus=4,"
                    "database_cpus=2,playwright_cpus_max=5,cache_mode=on\nTEST_CACHE_MODE=off\n")
        local_limits = self.ts.host_settings("local")
        remote_limits = self.ts.host_settings("remote.example")
        self.assertEqual((local_limits["TEST_PHP_MEMORY_MB"], local_limits["TEST_PHP_CPUS"]), (512, 1))
        self.assertEqual((remote_limits["TEST_PHP_MEMORY_MB"], remote_limits["TEST_DATABASE_MEMORY_MB"],
                          remote_limits["TEST_PHP_CPUS"], remote_limits["TEST_DATABASE_CPUS"],
                          remote_limits["TEST_RUN_CPUS_MAX"], remote_limits["TEST_CACHE_MODE"]),
                         (4096, 2048, 4, 2, 5, "on"))
        self.assertEqual(self.ts.run_cpus(remote_limits, 1), 2)
        self.assertEqual(self.ts.run_cpus(remote_limits, 3), 4)
        self.assertEqual(self.ts.run_cpus(remote_limits, 6), 5, "capped by playwright_cpus_max")
        self.assertIsNotNone(self.ts.setting_problem("TEST_HOST_RESOURCES", "badhost:unknown_key=1"))
        self.assertIsNotNone(self.ts.setting_problem("TEST_HOST_RESOURCES", "remote.example:php_cpus=0"))
        self.assertIsNone(self.ts.setting_problem("TEST_HOST_RESOURCES", "remote.example:php_memory_mb=2048,php_cpus=3"))
        # Default 512m / 1 CPU PHP caps auto_workers to 1 (estimated pm.max_children=2 -> max 1 worker) with explanation.
        self.config("")
        small = self.ready()
        capped = self.post(small)
        self.assertEqual(capped["workers"], 1)
        self.assertIn("pm.max_children", capped["workers_auto"]["php_cap"])
        self.assertEqual(capped["cpus"], 2)
        self.ts.update_run(capped["id"], status="passed", finished_at=int(time.time()))
        self.ts.finish_run(capped["id"])
        # Explicit workers=3 on a 512m / 1 CPU session warns in note and passes cpus=4 to make e2e.
        explicit = self.run_one(small, workers=3)
        self.assertEqual((explicit["workers"], explicit["cpus"]), (3, 4))
        self.assertIn("exceeds PHP capacity", explicit.get("note") or "")
        e2e_args = [args for target, args in self.made if target == "e2e"][-1]
        self.assertIn("cpus=4", e2e_args)
        self.assertIn("memory=2048m", e2e_args)
        # 1536m PHP with CACHE_MODE=on estimates (1536 - 512) // 96 = 10 pm.max_children (up to 5 workers).
        self.config("TEST_PHP_MEMORY_MB=1536\nTEST_PHP_CPUS=2\n")
        prof = self.ts.session_php_profile({"host": "local", "php_memory_mb": 1536, "php_cpus": 2.0, "cache_mode": "on"},
                                           self.ts.host_settings("local"))
        self.assertEqual((prof["estimated_max_children"], prof["max_workers_by_pm"], prof["max_workers_by_cpu"]), (10, 5, 4))

    def test_test_tmpfs_reaches_env_test_env_and_the_memory_gate_counts_its_caps(self):
        content = self.root / "content"
        base = self.ts.host_settings("local")
        self.assertEqual(self.ts.tmpfs_mode(base), "off")
        self.assertNotIn("TEST_TMPFS", self.ts.session_env(base, content), "off: nothing written, setup's own default")
        plain = self.ts.session_memory_mb(base)
        self.config("TEST_TMPFS=cache\n")
        cache = self.ts.host_settings("local")
        env = self.ts.session_env(cache, content)
        self.assertIn("TEST_TMPFS=cache\nTEST_TMPFS_CACHE_SIZE=512m\n", env)
        self.assertNotIn("TEST_TMPFS_DB_SIZE", env)
        self.assertEqual(self.ts.session_memory_mb(cache), plain + 2 * 512, "php-fpm and cron each mount the cache tmpfs")
        self.config("TEST_TMPFS=on\nTEST_DATABASE_MEMORY_MB=768\n")
        full = self.ts.host_settings("local")
        env = self.ts.session_env(full, content)
        self.assertIn("TEST_TMPFS=on\n", env)
        self.assertIn("TEST_TMPFS_DB_SIZE=1536m\n", env, "twice the database's memory")
        self.assertEqual(self.ts.session_memory_mb(full), plain + 1536 + 512 + 2 * 512, "data, /tmp and the cache")
        self.assertEqual(self.ts.session_budget(full)[0], self.ts.session_memory_mb(full), "check_budget allows what setup adds")
        # a per-host profile wins for its host only; a bad value is refused
        self.config("TEST_TMPFS=cache\nTEST_HOST_RESOURCES=remote.example:tmpfs=on,database_memory_mb=2048\n")
        self.assertEqual(self.ts.host_settings("local")["TEST_TMPFS"], "cache")
        remote = self.ts.host_settings("remote.example")
        self.assertEqual(remote["TEST_TMPFS"], "on")
        self.assertIn("TEST_TMPFS_DB_SIZE=4096m\n", self.ts.session_env(remote, content))
        self.assertIsNotNone(self.ts.setting_problem("TEST_TMPFS", "all"))
        self.assertIsNone(self.ts.setting_problem("TEST_TMPFS", "on"))
        self.assertIsNotNone(self.ts.setting_problem("TEST_HOST_RESOURCES", "remote.example:tmpfs=yes"))
        self.config("TEST_TMPFS=bogus\n")
        self.assertEqual(self.ts.host_settings("local")["TEST_TMPFS"], "off", "an invalid value is off")
        row = next(r for r in self.ts.settings_view()["settings"] if r["key"] == "TEST_TMPFS")
        self.assertEqual((row["default"], row["effective"]), ("off", "off"))
        self.assertTrue(row["problem"])

    def test_projects_without_alone_counterpart_emits_warning_and_shard_is_validated_and_passed(self):
        session = self.ready()
        # R9b: projects=["project"] without "project-alone" warns without failing.
        warned = self.run_one(session, projects=["project"], workers=1)
        self.assertTrue(warned["executed"])
        self.assertIn("project-alone", warned.get("note") or "")
        self.assertTrue(any("project-alone" in item for item in (warned.get("warnings") or [])))
        # With its -alone counterpart: no warning.
        clean = self.run_one(session, projects=["project", "project-alone"], workers=1)
        self.assertIsNone(clean.get("warnings"))
        self.assertNotIn("project-alone", clean.get("note") or "")
        # candidate has its own resolved file list and no candidate-alone project: no false warning.
        cand = self.run_one(session, projects=["candidate"], workers=1)
        self.assertIsNone(cand.get("warnings"))
        self.assertNotIn("candidate-alone", cand.get("note") or "")
        # R12a: valid shard passed to make e2e and recorded on run.
        sharded = self.run_one(session, shard="2/4", workers=1)
        self.assertEqual(sharded["shard"], "2/4")
        e2e_args = [args for target, args in self.made if target == "e2e"][-1]
        self.assertIn("shard=2/4", e2e_args)
        # R12a: invalid shards refused with 400.
        for bad in ("0/4", "5/4", "1/0", "1/65", "1/101", "abc", "1/2/3", 12):
            with self.subTest(shard=bad):
                self.refused(400, self.post, session, shard=bad)
        # R12a: shard refused on non-e2e check kind.
        self.refused(400, self.post, session, kind="phpstan", shard="1/2")

    def test_specs_ref_fetches_updated_project_specs_and_opcache_sizing(self):
        # PHP_OPCACHE_MEMORY=256m written for >= 1024m PHP with cache on (leaves 768m for FPM instead of 512m).
        content = self.root / "content"
        self.config("")
        self.assertNotIn("PHP_OPCACHE_MEMORY=", self.ts.session_env(self.ts.host_settings("local"), content))
        self.config("TEST_PHP_MEMORY_MB=1024\n")
        self.assertIn("PHP_OPCACHE_MEMORY=256m\n", self.ts.session_env(self.ts.host_settings("local"), content))
        self.config("TEST_PHP_MEMORY_MB=1024\nTEST_CACHE_MODE=off\n")
        self.assertNotIn("PHP_OPCACHE_MEMORY=", self.ts.session_env(self.ts.host_settings("local"), content))
        # specs_ref fetches a newer branch/commit of the env repo and overlays tests/playwright on a live session.
        self.config("")
        session = self.ready()
        before_commit = session["tests_commit"]
        new_commit = self.push_branch("specs-update", {
            "app/tests/playwright/specs/fresh.spec.ts": "export const marker = 'from-specs-ref';\n",
        })
        self.assertNotEqual(new_commit, before_commit)
        run = self.run_one(session, specs_ref="specs-update", workers=1)
        self.assertEqual(run["specs_ref"], "specs-update")
        self.assertEqual(run["specs_commit"], new_commit)
        copied = self.ts.session_dir(session["project"]) / "content/tests/specs/fresh.spec.ts"
        self.assertTrue(copied.is_file())
        self.assertIn("from-specs-ref", copied.read_text())
        # Invalid specs_ref or non-e2e kind refused.
        self.refused(400, self.post, session, specs_ref="bad ref!!")
        self.refused(400, self.post, session, kind="phpstan", specs_ref="specs-update")

    def test_a_long_poll_answers_when_the_run_is_final(self):
        session = self.ready()
        run = self.post(session)
        def finish():
            self.ts.update_run(run["id"], status="passed")
            self.ts.update_session(session["project"], session["id"], active_run=None)

        timer = threading.Timer(0.5, finish)
        timer.start()
        self.addCleanup(timer.cancel)
        moment = time.monotonic()
        shown = self.show("run-show", f"--id={run['id']}", "--manage", "--wait=30")["run"]
        self.assertEqual(shown["status"], "passed")
        self.assertLess(time.monotonic() - moment, 10)
        moment = time.monotonic()
        self.assertEqual(self.show("run-show", f"--id={run['id']}", "--wait=1")["run"]["status"], "passed")
        self.assertEqual(self.show("run-show", f"--id={run['id']}", "--wait=601")["status"], 400)

    def test_a_long_poll_waits_for_its_slot_after_a_terminal_verdict(self):
        session = self.ready()
        run = self.post(session)
        self.ts.update_run(run["id"], status="failed")
        self.ts.update_session(session["project"], session["id"], active_run=run["id"])
        pending = self.show("run-show", f"--id={run['id']}", "--wait=0")["run"]
        self.assertEqual(pending["status"], "failed")
        self.assertTrue(pending["cleanup_pending"])
        self.assertNotIn("cleanup_pending", self.show("run-show", f"--id={run['id']}")["run"])
        timer = threading.Timer(0.2, lambda: self.ts.update_session(
            session["project"], session["id"], active_run="run-bbbbbbbbbbbb"))
        timer.start()
        self.addCleanup(timer.cancel)
        done = self.show("run-show", f"--id={run['id']}", "--wait=4")["run"]
        self.assertEqual(done["status"], "failed")
        self.assertNotIn("cleanup_pending", done)
        self.assertEqual(self.ts.find_session(session["id"])["active_run"], "run-bbbbbbbbbbbb")

    def test_the_unified_report_as_json_and_as_a_zip(self):
        session = self.ready()
        self.assertEqual(self.show("session-report", f"--id={session['id']}", "--manage")["status"], 404)
        unified = {"cases": {"e2e:CART-7": {"kind": "e2e", "title": "[CODE] CART-7 pays", "outcome": "failed"}}}
        self.run_one(session, self.fake_make(unified=unified))
        self.run_one(session, self.fake_make(unified=unified))  # the next run keeps it (report add)
        answer = self.show("session-report", f"--id={session['id']}", "--manage")
        self.assertEqual(answer["report"], unified)
        (self.ts.SESSIONS / "alpha/repo/app/.generated/test/data/playwright/report/shot.png").write_bytes(b"\x89PNG\r\n" + b"x" * 200)
        output = io.BytesIO()
        with patch.object(sys, "stdout", type("Out", (), {"buffer": output})()):
            self.assertEqual(self.ts.session_report(session["id"], True, "zip"), 0)
        head, _, body = output.getvalue().partition(b"\n")
        self.assertEqual(json.loads(head)["artifact"]["size"], len(body))
        import zipfile
        archive = zipfile.ZipFile(io.BytesIO(body))
        self.assertEqual(sorted(archive.namelist()), ["index.html", "report.json", "shot.png"])
        self.assertEqual(archive.getinfo("shot.png").compress_type, zipfile.ZIP_STORED)
        self.assertEqual(archive.getinfo("report.json").compress_type, zipfile.ZIP_DEFLATED)
        self.assertEqual(self.ts.REPORT_LIMIT, 128 * 1024 * 1024)
        self.assertEqual(self.ts.REPORT_ZIP_LIMIT, 1024 * 1024 * 1024)
        # Depth-first directory packing never holds sibling directory FDs open at once (avoids EMFILE on >1024 artifact dirs).
        artifacts = self.ts.SESSIONS / "alpha/repo/app/.generated/test/data/playwright/report/artifacts"
        artifacts.mkdir(exist_ok=True)
        for index in range(1100):
            subdir = artifacts / f"case-{index:04d}"
            subdir.mkdir()
            (subdir / "note.txt").write_text("ok")
        output = io.BytesIO()
        with patch.object(sys, "stdout", type("Out", (), {"buffer": output})()):
            self.assertEqual(self.ts.session_report(session["id"], True, "zip"), 0)
        archive = zipfile.ZipFile(io.BytesIO(output.getvalue().partition(b"\n")[2]))
        self.assertIn("artifacts/case-1099/note.txt", archive.namelist())
        (self.ts.SESSIONS / "alpha/repo/app/.generated/test/data/playwright/report/link").symlink_to("/etc/passwd")
        output = io.BytesIO()
        with patch.object(sys, "stdout", type("Out", (), {"buffer": output})()):
            self.ts.session_report(session["id"], True, "zip")
        self.assertNotIn("link", zipfile.ZipFile(io.BytesIO(output.getvalue().partition(b"\n")[2])).namelist())
        run = self.ts.find_run(self.ts.runs(session["id"])[0]["id"])
        self.ts.update_run(run["id"], roles=["customer"])
        self.assertEqual(self.show("session-report", f"--id={session['id']}")["status"], 403, "page text: manage only")

    def test_an_ended_sessions_report_is_its_own_and_stays_as_long_as_its_record(self):
        first = self.ready()
        old = {"cases": {"e2e:CART-7": {"kind": "e2e", "title": "[CODE] CART-7 pays", "outcome": "failed"}}}
        self.run_one(first, self.fake_make(unified=old))
        self.ts.destroy(first["id"], "t", wait=True)
        self.assertFalse((self.ts.SESSIONS / "alpha/repo").exists(), "the clone is gone")
        self.assertEqual(self.show("session-report", f"--id={first['id']}", "--manage")["report"], old,
                         "kept by its id at the teardown")
        second = self.ready()
        new = {"cases": {"e2e:HOME-1": {"kind": "e2e", "title": "[CODE] HOME-1 opens", "outcome": "passed"}}}
        self.run_one(second, self.fake_make(unified=new))
        self.assertEqual(self.show("session-report", f"--id={first['id']}", "--manage")["report"], old,
                         "never the project's current session's report")
        self.assertEqual(self.show("session-report", f"--id={second['id']}", "--manage")["report"], new)
        listed = self.show("list", "--project=alpha")["sessions"]
        self.assertEqual([item["id"] for item in listed], [second["id"], first["id"]], "the project's sessions, newest first")
        self.assertEqual(len(self.show("list")["sessions"]), 1, "every project's: their records, as before")
        record = self.ts.history_dir() / f"{first['id']}.json"
        data = json.loads(record.read_text())
        data["ended_at"] = int(time.time()) - 90000
        record.write_text(json.dumps(data))
        self.assertIn(f"forgot {first['id']}", self.ts.reconcile_history())
        self.assertFalse(self.ts.archived_results(first["id"]).exists(), "gone with its record")
        self.assertEqual(self.show("session-report", f"--id={first['id']}", "--manage")["status"], 404)
        orphan = self.ts.archived_results("ts-00000000000f")
        (orphan / "report").mkdir(parents=True)
        self.assertIn("removed the kept report of ts-00000000000f", self.ts.reconcile_history())
        self.assertFalse(orphan.exists())

    def test_a_session_with_the_framework_is_ready_after_autotest_prepare_and_a_new_setup_is_built_first(self):
        TrustTest.framework_submodule(self)
        setup = self.ts.ROOT / "setup"
        setup.mkdir(parents=True)
        git(setup, "init", "-q")
        git(setup, "commit", "-q", "--allow-empty", "-m", "setup")
        git(setup, "tag", "v10.4.0")
        session = self.make_session()
        targets = [(item[0], item[1]) for item in self.made]
        self.assertEqual(targets[:2], [("build", ()), ("test-init", ())],
                         "setup changed: the session's own build makes the new images (env/test.env has no database "
                         "password before test-init, so no separate make build ENV=test)")
        self.assertEqual(targets[-1], ("autotest-prepare", ()))
        self.assertEqual((session["status"], session["setup"]["tag"], session["setup_rebuilt"]), ("ready", "v10.4.0", True))
        self.assertIsNotNone(self.ts.public_session(session)["autotest_prepared_at"])
        self.made.clear()
        self.ts.destroy(session["id"], "t", wait=True)
        session = self.make_session()
        self.assertEqual([item[0] for item in self.made], ["build", "test-init", "test-prepare", "e2e-install",
                                                           "autotest-prepare"], "the same setup: no second build")
        self.capable = False
        self.made.clear()
        self.ts.destroy(session["id"], "t", wait=True)
        self.make_session()
        self.assertNotIn("autotest-prepare", [item[0] for item in self.made], "an older setup: as before")


class ResetDbTest(Base):
    """POST /test-sessions/{id}/reset-db: the session's database put back to what its create loaded (make test-prepare
    with the same source and media, then autotest-prepare), without a re-clone, a rebuild or new containers."""

    def setUp(self):
        super().setUp()
        self.capable = True
        patcher = patch.object(self.ts, "setup_has", lambda capability: self.capable)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.made = []
        self.failing = set()

    def fake_make(self, log, directory, target, *arguments, **keywords):
        budget(directory, target)
        self.made.append((target, arguments))
        if target == "test-init":
            with open(directory / "env/test.env", "a") as handle:
                handle.write("DOMAIN=alpha.test.local\n")
        return 2 if target in self.failing else 0

    def ready(self, framework=False):
        made = self.ts.create(self.options())[0]
        with patch.object(self.ts, "make", self.fake_make):
            self.ts.create_worker(made["id"])
        if framework:  # a project with the shared framework: its files are in the session's content
            (self.ts.SESSIONS / "alpha/content/framework/index.ts").write_text("//\n")
        session = self.ts.find_session(made["id"])
        self.assertEqual(session["status"], "ready", (self.ts.SESSIONS / "alpha/log").read_text()[-2000:])
        self.made.clear()
        self.detached.clear()
        return session

    def reset(self, session, worker=True):
        answer = self.ts.reset_db(session["id"], "token:agent")
        if worker:
            with patch.object(self.ts, "make", self.fake_make):
                self.ts.reset_db_worker(session["id"])
        return answer

    def test_it_runs_the_creates_database_steps_in_order_and_says_so(self):
        session = self.ready(framework=True)
        self.assertNotIn("autotest_prepared_at", self.ts.find_session(session["id"]))
        answer = self.reset(session, worker=False)
        self.assertEqual((answer["status"], answer["step"]), ("ready", "reset-db"))
        self.assertEqual(self.detached, [("reset-db-worker", f"--id={session['id']}")])
        self.assertTrue(self.ts.resetting(self.ts.find_session(session["id"])))
        with patch.object(self.ts, "make", self.fake_make):
            self.ts.reset_db_worker(session["id"])
        self.assertEqual([item[0] for item in self.made], ["test-prepare", "autotest-prepare"], "no build, clone or init")
        self.assertEqual(self.made[0][1], ("set=dev",), "the data set the create loaded (this fixture has no media set)")
        after = self.ts.find_session(session["id"])
        self.assertEqual((after["status"], after["step"], after["db_resets"], after.get("db_reset_error")), ("ready", None, 1, None))
        self.assertTrue(after["autotest_prepared_at"], "fresh accounts: the attestation matches the reloaded database")
        self.assertGreaterEqual(after["db_reset_at"], after["ready_at"])
        shown = self.ts.public_session(after)
        self.assertEqual((shown["db_resets"], shown["step"]), (1, None))
        self.assertTrue(shown["db_reset_at"])
        text = (self.ts.SESSIONS / "alpha/log").read_text()
        self.assertIn("database reset asked by token:agent", text)
        self.assertIn("database reset: make test-prepare set=dev", text)
        self.assertIn("database reset done", text)
        self.reset(session)  # again: counted
        self.assertEqual(self.ts.find_session(session["id"])["db_resets"], 2)

    def test_reset_stops_php_until_test_prepare_starts_the_loaded_shop(self):
        session = self.ready(framework=True)
        project_name = f"{self.ts.session_name(session)}-test"
        fake_containers = [
            {"name": f"{project_name}-mysql-8.0.46", "status": "running", "restarts": "0", "oom": False, "exit": "0", "started": ""},
            {"name": f"{project_name}-php-fpm", "status": "running", "restarts": "0", "oom": False, "exit": "0", "started": ""},
            {"name": f"{project_name}-mock", "status": "running", "restarts": "0", "oom": False, "exit": "0", "started": ""},
        ]
        commands = []

        def fake_run_logged(log, command, **kwargs):
            commands.append(command)
            return 0

        def make(log, app, target, *arguments, **kwargs):
            commands.append([target])
            return self.fake_make(log, app, target, *arguments, **kwargs)

        self.ts.reset_db(session["id"], "token:agent")
        with patch.object(self.ts, "make", make), \
             patch.object(self.ts, "stack_containers", return_value=fake_containers), \
             patch.object(self.ts, "run_logged", side_effect=fake_run_logged):
            self.ts.reset_db_worker(session["id"])
        self.assertEqual(commands, [
            ["docker", "stop", "--time", "10", f"{project_name}-php-fpm"],
            ["docker", "restart", "--time", "10", f"{project_name}-mysql-8.0.46"],
            ["test-prepare"],
            ["autotest-prepare"],
        ])

    def test_reset_stops_on_a_failed_php_stop_before_restarting_the_database(self):
        self.ts.SESSIONS.mkdir(parents=True, exist_ok=True)
        stack = [{"name": "alpha-test-php-fpm"}, {"name": "alpha-test-mariadb"}]
        with patch.object(self.ts, "stack_containers", return_value=stack), \
                patch.object(self.ts, "run_logged", return_value=1) as command:
            with self.assertRaisesRegex(RuntimeError, "stop.*php-fpm"):
                self.ts.quiesce_db_containers(self.ts.SESSIONS / "log", "alpha-test")
        self.assertEqual(command.call_count, 1)

    def test_reset_only_restarts_the_database_in_the_selected_stack(self):
        self.ts.SESSIONS.mkdir(parents=True, exist_ok=True)
        stack = [{"name": "alpha-test-mariadb"}, {"name": "beta-test-php-fpm"}, {"name": "alpha-test-mock"}]
        with patch.object(self.ts, "stack_containers", return_value=stack), \
                patch.object(self.ts, "run_logged", return_value=0) as command:
            self.ts.quiesce_db_containers(self.ts.SESSIONS / "log", "alpha-test")
        self.assertEqual(command.call_count, 1)
        self.assertEqual(command.call_args.args[1], ["docker", "restart", "--time", "10", "alpha-test-mariadb"])

    def test_a_session_without_the_framework_or_an_older_setup_skips_autotest_prepare(self):
        session = self.ready()
        self.reset(session)
        self.assertEqual([item[0] for item in self.made], ["test-prepare"])
        self.made.clear()
        (self.ts.SESSIONS / "alpha/content/framework/index.ts").write_text("//\n")
        self.capable = False
        self.reset(session)
        self.assertEqual([item[0] for item in self.made], ["test-prepare"], "an older setup: as the create does")

    def test_a_backup_session_loads_its_own_copy_of_its_backup_and_its_media(self):
        session = self.ready()
        content = self.ts.SESSIONS / "alpha/content"
        name = "worker-stage-20261201T100000Z.sql.gz"
        (content / "database").mkdir(parents=True, exist_ok=True)
        (content / "database" / name).write_text("dump")
        (content / "media").mkdir(parents=True, exist_ok=True)
        (content / "media/media.tar.gz").write_text("media")
        self.ts.update_session("alpha", session["id"], db="backup:stage", media={"set": "stage", "present": True},
                               db_backup={"file": name, "env": "stage", "created_at": "2026-12-01T10:00:00Z", "bytes": 4})
        self.reset(session)
        target, arguments = self.made[0]
        self.assertEqual(target, "test-prepare")
        self.assertEqual(arguments, (f"backup={content / 'database' / name}", f"media={content / 'media/media.tar.gz'}"))
        self.assertIn(f"DB backup {name}", (self.ts.SESSIONS / "alpha/log").read_text())

    def test_a_gone_backup_copy_fails_before_anything_changed_and_the_session_stays_ready(self):
        session = self.ready()
        self.ts.update_session("alpha", session["id"], db="backup:stage",
                               db_backup={"file": "worker-stage-20261201T100000Z.sql.gz", "env": "stage"})
        self.reset(session)
        after = self.ts.find_session(session["id"])
        self.assertEqual((after["status"], after["step"]), ("ready", None))
        self.assertIn("failed at prepare: the session's copy of its DB backup is gone", after["db_reset_error"])
        self.assertEqual(self.made, [], "no make ran")
        self.assertNotIn("db_resets", after)

    def test_it_is_refused_while_a_run_runs_and_when_the_session_is_not_ready_or_already_resetting(self):
        session = self.ready()
        run, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
        answer = self.refused(409, self.ts.reset_db, session["id"], "t", reason="run_active")
        self.assertEqual(answer["run"], run["id"])
        self.assertFalse(self.ts.resetting(self.ts.find_session(session["id"])), "nothing was claimed")
        self.ts.cancel_run(run["id"], "t", "t")
        self.ts.update_run(run["id"], status="cancelled")
        self.ts.reset_db(session["id"], "t")
        self.refused(409, self.ts.reset_db, session["id"], "t", reason="reset_in_progress")
        self.refused(404, self.ts.reset_db, "ts-ffffffffffff", "t")
        for status in ("creating", "destroying", "failed", "destroyed"):
            self.ts.update_session("alpha", session["id"], status=status, step=None)
            self.refused(409, self.ts.reset_db, session["id"], "t", reason="session_not_ready")

    def test_queued_runs_wait_during_the_reset_and_start_after_it_and_a_snapshot_is_refused(self):
        session = self.ready()
        self.reset(session, worker=False)
        queued, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
        self.assertEqual((queued["status"], queued.get("queued")), ("queued", True))
        self.assertEqual(self.detached, [("reset-db-worker", f"--id={session['id']}")], "no run worker yet")
        self.ts.reconcile()
        self.assertEqual(self.detached, [("reset-db-worker", f"--id={session['id']}")], "nor by the timer")
        waiting = self.ts.find_run(queued["id"])
        self.assertTrue(waiting["waiting"], "still in the queue, not cancelled")
        self.assertIn("database is being reset", waiting["queue_note"])
        self.refused(409, self.ts.start_run, {"target": "test", "session": session["id"], "path": "/"}, "t", True, {},
                     kind="snapshot", reason="session_resetting")
        with patch.object(self.ts, "make", self.fake_make):
            self.ts.reset_db_worker(session["id"])
        self.assertEqual(self.detached[-1], ("run-worker", f"--id={queued['id']}"), "the queue resumed")
        self.assertNotIn("waiting", self.ts.find_run(queued["id"]))

    def test_reset_failure_only_exposes_the_sql_file_and_mysql_error_location(self):
        text = "/data/fixtures/07-stock.sql\r\nERROR 1062 (23000) at line 12: Duplicate entry 'sensitive.sql' for key 'name'"
        self.assertEqual(self.ts.prepare_failure(text),
                         "make test-prepare failed (07-stock.sql, MySQL ERROR 1062 (23000) at line 12, see the session log)")

    def test_setup_import_and_hook_diagnostics_keep_the_first_error_with_its_source(self):
        for prefix, filename in (("Import:", "copy.sql.gz"), ("SQL (project):", "seed.sql"),
                                 ("SQL (test-framework core):", "core.sql"), ("SQL (setup):", "prepare.sql")):
            with self.subTest(prefix=prefix):
                text = ("Import: /private/previous.sql.gz\nlogged value 'ERROR 1234' ignored\n"
                        f"{prefix} /private/db/{filename}\r\n"
                        "Error: Database load failed: ERROR 1054 (42S22) at line 4: private.sql\n"
                        "SQL (project): /private/later.sql\nERROR 1062 (23000) at line 20: sensitive")
                self.assertEqual(self.ts.prepare_failure(text),
                                 f"make test-prepare failed ({filename}, MySQL ERROR 1054 (42S22) at line 4, see the session log)")

    def test_completed_imports_are_not_blamed_for_later_failures(self):
        seed = "SQL (project): /private/seed.sql\n"
        for operation in ("Database write failed", "Database dump failed", "Cannot read the database",
                          "The database is not ready"):
            message = self.ts.prepare_failure(seed + f"Error: {operation}: ERROR 1146 (42S02) at line 1: private")
            self.assertEqual(message, "make test-prepare failed (MySQL ERROR 1146 (42S02) at line 1, see the session log)")
        for stage in ("SQL fixtures completed.", "Dump and after-import SQL completed.", "Data set demo: 2 files",
                      "==> after-load: private.php", "Import: /private/new.dump"):
            with self.subTest(stage=stage):
                self.assertEqual(self.ts.prepare_failure(seed + stage + "\nERROR 500: script failed"),
                                 "make test-prepare failed (see the session log)")
                self.assertNotIn("seed.sql", self.ts.prepare_failure(seed + stage + "\nERROR 1062 (23000) at line 4"))
        self.assertEqual(self.ts.prepare_failure(seed), "make test-prepare failed (see the session log)")

    def test_a_failure_once_the_database_was_touched_ends_the_session_with_the_reason(self):
        session = self.ready()
        self.reset(session, worker=False)
        queued, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
        self.failing.add("test-prepare")
        with patch.object(self.ts, "make", self.fake_make):
            self.ts.reset_db_worker(session["id"])
        ended = self.ts.find_session(session["id"])
        self.assertEqual((ended["status"], ended["step"], ended["end_reason"]), ("failed", "reset-db", "failed"))
        self.assertIn("the database reset failed at test-prepare: make test-prepare failed", ended["error"])
        self.assertEqual(ended["diagnostics"]["step"], "reset-db")
        self.assertEqual(self.ts.find_run(queued["id"])["status"], "cancelled", "a session that ended takes no queue")
        self.assertIn("database reset failed at test-prepare", (self.ts.SESSIONS / ".history" / f"{session['id']}.log").read_text()
                      if (self.ts.SESSIONS / ".history" / f"{session['id']}.log").exists() else (self.ts.SESSIONS / "alpha/log").read_text())
        self.refused(409, self.ts.reset_db, session["id"], "t", reason="session_not_ready")

    def test_a_failed_autotest_prepare_ends_the_session_too(self):
        session = self.ready(framework=True)
        self.failing.add("autotest-prepare")
        self.reset(session)
        ended = self.ts.find_session(session["id"])
        self.assertEqual((ended["status"], ended["step"]), ("failed", "reset-db"))
        self.assertIn("failed at autotest-prepare", ended["error"])

    def test_the_reset_waits_for_a_setup_update_hold_before_its_first_make(self):
        session = self.ready()
        hold = self.ts.UPDATE_HOLD
        hold.parent.mkdir(parents=True, exist_ok=True)
        hold.write_text(json.dumps({"since": int(time.time()), "by": "bin/update by admin"}))
        self.ts.reset_db(session["id"], "t")
        steps, released = [], []

        def release_later():
            time.sleep(0.4)
            steps.append(self.ts.find_session(session["id"])["db_reset_step"])
            released.append(time.time())
            hold.unlink(missing_ok=True)
        thread = threading.Thread(target=release_later)
        thread.start()
        makes = []

        def make(*arguments, **keywords):
            makes.append(time.time())
            return self.fake_make(*arguments, **keywords)
        with patch.object(self.ts, "UPDATE_HOLD_POLL", 0.05), patch.object(self.ts, "make", make):
            self.ts.reset_db_worker(session["id"])
        thread.join()
        self.assertEqual(steps, ["setup-update"], "the step says why it waits")
        self.assertGreaterEqual(min(makes), released[0])
        self.assertIn("the database reset waits", (self.ts.SESSIONS / "alpha/log").read_text())
        self.assertEqual(self.ts.find_session(session["id"])["db_resets"], 1)

    def test_a_changed_setup_builds_the_images_first_as_the_create_does(self):
        session = self.ready()
        changed = {"tag": "v9.9.9", "commit": "a" * 40}
        built = []
        with patch.object(self.ts, "setup_changed", lambda host: changed), \
                patch.object(self.ts, "setup_built", lambda host, found: built.append(found)):
            self.reset(session)
        self.assertEqual([item[0] for item in self.made], ["build", "test-prepare"])
        self.assertEqual(built, [changed])

    def test_a_reset_counts_as_activity_so_the_session_does_not_expire_under_it(self):
        session = self.ready()
        self.ts.update_session("alpha", session["id"], expires_at=int(time.time()) + 30)
        self.ts.reset_db(session["id"], "t")
        self.assertGreater(self.ts.find_session(session["id"])["expires_at"], int(time.time()) + 3600)
        self.ts.update_session("alpha", session["id"], expires_at=int(time.time()) - 1)
        self.ts.reconcile()
        self.assertEqual(self.ts.find_session(session["id"])["status"], "ready", "reconcile extends it as it does a busy one")
        self.assertGreater(self.ts.find_session(session["id"])["expires_at"], int(time.time()))
        self.assertGreaterEqual(self.ts.find_session(session["id"])["auto_extensions"], 1)

    def test_a_destroy_stops_a_reset_and_its_worker_starts_nothing_after_it(self):
        session = self.ready()
        self.ts.reset_db(session["id"], "t")
        self.ts.destroy(session["id"], "t")
        self.assertEqual(self.ts.find_session(session["id"])["status"], "destroying")
        with patch.object(self.ts, "make", lambda *a, **k: self.fail("nothing is made for an ended session")):
            self.ts.reset_db_worker(session["id"])

    def test_a_reset_whose_process_vanished_ends_the_session_in_reconcile(self):
        session = self.ready()
        self.ts.reset_db(session["id"], "t")
        self.ts.update_session("alpha", session["id"], db_reset_started_at=int(time.time()) - 600,
                               worker={"pid": 999999999, "start": 1})
        self.assertIn(f"failed {session['id']} (database reset crashed)", self.ts.reconcile()["reconciled"])
        ended = self.ts.find_session(session["id"])
        self.assertEqual((ended["status"], ended["step"]), ("failed", "reset-db"))
        self.assertEqual(ended["error"], "the database reset ended without a result")

    def test_checkout_state_failure_stops_the_queue_before_a_retry(self):
        session = self.ready()
        first, _ = self.ts.start_run({"target": "test", "session": session["id"], "workers": 1}, "t", True, {})
        second, _ = self.ts.start_run({"target": "test", "session": session["id"], "workers": 1}, "t", True, {})
        calls = []
        def interrupted(log, app, target, *arguments, **extra):
            if target == "e2e":
                calls.append(target)
                self.ts.say(log, "TEST STATE NOT RESTORED: active carriers changed")
                return 2
            return 0
        with patch.object(self.ts, "make", interrupted):
            self.ts.run_worker(first["id"])
        self.assertEqual(calls, ["e2e"])
        self.assertTrue(self.ts.find_session(session["id"])["poisoned"])
        self.assertTrue(self.ts.find_run(second["id"])["waiting"])

    def test_sentinel_poisoned_session_pauses_queue_until_reset_db_or_resume(self):
        session = self.ready()
        first, _ = self.ts.start_run({"target": "test", "session": session["id"], "workers": 1}, "t", True, {})
        second, _ = self.ts.start_run({"target": "test", "session": session["id"], "workers": 1}, "t", True, {})
        third, _ = self.ts.start_run({"target": "test", "session": session["id"], "workers": 1}, "t", True, {})
        self.assertEqual(self.ts.find_run(second["id"])["waiting"], True)
        self.assertEqual(self.ts.find_run(third["id"])["waiting"], True)

        def sentinel_make(log, app, target, *arguments, **extra):
            if target == "e2e":
                self.ts.say(log, "ISOLATED RUN STOPPED: isolation sentinel check failed on cart")
                return 1
            return 0

        self.detached.clear()
        with patch.object(self.ts, "make", sentinel_make):
            self.ts.run_worker(first["id"])

        after = self.ts.public_session(self.ts.find_session(session["id"]))
        self.assertTrue(after["poisoned"])
        self.assertEqual(after["poisoned_by"], first["id"])
        self.assertIsNotNone(after["poisoned_at"])
        self.assertIn("ISOLATED RUN STOPPED", after["poisoned_reason"])
        self.assertEqual(self.detached, [], "queued runs must NOT be dispatched while poisoned")
        waiting_second = self.ts.find_run(second["id"])
        self.assertEqual((waiting_second["status"], waiting_second.get("waiting")), ("queued", True))
        self.assertIn("poisoned", waiting_second.get("queue_note") or "")
        # Even reconcile leaves the queue paused while poisoned.
        self.ts.start_queued(session["id"])
        self.assertEqual(self.detached, [])
        # reset-db clears poisoned on success and resumes dispatching the queue.
        self.reset(session, worker=False)
        self.detached.clear()
        with patch.object(self.ts, "make", self.fake_make):
            self.ts.reset_db_worker(session["id"])
        healed = self.ts.public_session(self.ts.find_session(session["id"]))
        self.assertFalse(healed["poisoned"])
        self.assertIsNone(healed["poisoned_by"])
        self.assertEqual(self.detached, [("run-worker", f"--id={second['id']}")], "reset-db resumed the queue")
        # Also test explicit resume without reset-db.
        self.ts.update_run(second["id"], status="passed", finished_at=int(time.time()))
        self.ts.update_session("alpha", session["id"], active_run=None, poisoned=True, poisoned_at=int(time.time()),
                               poisoned_by=second["id"], poisoned_reason="ISOLATED RUN STOPPED: db state")
        self.ts.release_scope(self.ts.find_run(second["id"]))
        self.detached.clear()
        resumed = self.ts.resume_session(session["id"], "operator")
        self.assertFalse(resumed["poisoned"])
        self.assertEqual(self.detached, [("run-worker", f"--id={third['id']}")], "resume cleared poisoned and dispatched next run")

    def test_pending_memory_session_queues_and_promotes_in_fifo_order_and_records_actor_audit(self):
        shutil.copytree(self.project, self.ts.PROJECTS / "beta")
        meminfo = self.root / "proc/meminfo"
        meminfo.write_text("MemTotal: 16000000 kB\nMemAvailable: 3000000 kB\n")  # ~2929 MB: under 4448+2048
        # Without wait_for_memory: 409 memory as before.
        self.refused(409, self.ts.create, self.ts.parser(False).parse_args(
            ["create", "--project=alpha", "--db=dataset:dev", "--by=token:alpha-bot"]), reason="memory")
        # With --wait-for-memory: queued as pending_memory with actor & audit.
        alpha_opts = self.ts.parser(False).parse_args(
            ["create", "--project=alpha", "--db=dataset:dev", "--by=token:alpha-bot", "--wait-for-memory"])
        with patch.object(self.ts.secrets, "token_hex", return_value="ffffffffffff"):
            alpha_s, created = self.ts.create(alpha_opts)
        self.assertTrue(created)
        self.assertEqual(alpha_s["status"], "pending_memory")
        self.assertEqual(alpha_s["actor"], "token:alpha-bot")
        self.assertEqual(alpha_s["audit"][0]["action"], "create")
        self.assertEqual(alpha_s["audit"][0]["actor"], "token:alpha-bot")
        self.assertEqual(self.detached, [], "no create-worker detached while pending_memory")
        beta_opts = self.ts.parser(False).parse_args(
            ["create", "--project=beta", "--db=dataset:dev", "--by=token:beta-bot", "--wait-for-memory"])
        with patch.object(self.ts.secrets, "token_hex", return_value="000000000000"):
            beta_s, _ = self.ts.create(beta_opts)
        self.assertLess(beta_s["id"], alpha_s["id"], "sorting by id would promote the younger session")
        self.assertEqual(beta_s["status"], "pending_memory")
        first = self.ts.find_session(alpha_s["id"])
        self.ts.update_session("beta", beta_s["id"], created_at=first["created_at"])
        self.assertLess(first["queued_at_ns"], self.ts.find_session(beta_s["id"])["queued_at_ns"])
        # Still low memory -> reconcile leaves both pending.
        self.ts.reconcile()
        self.assertEqual(self.ts.find_session(alpha_s["id"])["status"], "pending_memory")
        self.assertEqual(self.ts.find_session(beta_s["id"])["status"], "pending_memory")
        # Enough RAM for ONE creating session (4448 + 2048 = 6496 MB; 8000 MB fits 1, not 2).
        meminfo.write_text("MemTotal: 16000000 kB\nMemAvailable: 8192000 kB\n")
        with patch.object(self.ts, "deploy_running", side_effect=lambda root: root.name == "alpha"):
            self.ts.reconcile_pending_sessions(None)
        self.assertEqual(self.detached, [], "a younger waiter cannot bypass an older project during deployment")
        self.assertEqual(self.ts.find_session(alpha_s["id"])["pending_memory_reason"], "waiting for deployment to finish")
        done = self.ts.reconcile()["reconciled"]
        self.assertIn(f"started pending {alpha_s['id']}", done)
        alpha_after = self.ts.find_session(alpha_s["id"])
        self.assertEqual(alpha_after["status"], "creating")
        self.assertEqual(alpha_after["audit"][-1]["action"], "promote")
        self.assertEqual(self.detached, [("create-worker", f"--id={alpha_s['id']}")])
        self.assertEqual(self.ts.find_session(beta_s["id"])["status"], "pending_memory", "FIFO: second waits for more RAM")
        # Destroying a pending_memory session ends it immediately and records audit actor.
        destroyed = self.ts.destroy(beta_s["id"], "user:admin")
        self.assertEqual(destroyed["status"], "destroyed")
        self.assertEqual(destroyed["audit"][-1]["action"], "destroy")
        self.assertEqual(destroyed["audit"][-1]["actor"], "user:admin")



class ShopLogsTest(Base):
    """GET /test-sessions/{id}/shop-logs: the shop copy's var/logs and the php-fpm container's output of a ready session."""

    def test_root_passes_since_level_and_lines_on_to_the_account(self):
        options = self.ts.parser(internal=True).parse_args(
            ["session-shop-logs", "--id=ts-1", "--since=2026-01-01T00:00:00Z", "--level=all", "--lines=7", "--manage"])
        given = self.ts.normalized(options)
        for wanted in ("--since=2026-01-01T00:00:00Z", "--level=all", "--lines=7"):
            self.assertIn(wanted, given, "the account's part gets what the caller asked, not the defaults")

    def test_container_access_lines_are_not_kept_with_an_error_before_them(self):
        text = ("2026-01-01T10:00:06.1Z [01-Jan-2026 12:00:06] WARNING: [pool www] server reached pm.max_children\n"
                "2026-01-01T10:00:07.1Z 192.0.2.8 -  01/Jan/2026:12:00:07 +0200 \"POST /admin/login 302\"\n"
                "2026-01-01T10:00:08.1Z PHP Fatal error:  Uncaught TypeError: x in /a.php:3\n"
                "2026-01-01T10:00:08.2Z Stack trace:\n2026-01-01T10:00:08.3Z #0 /a.php(9): f()\n"
                "2026-01-01T10:00:08.4Z   thrown in /a.php on line 3\n"
                "2026-01-01T10:00:09.1Z 192.0.2.8 -  01/Jan/2026:12:00:09 +0200 \"GET /x 500\"\n")
        shown = self.ts.shop_log_file("docker:x", text, False, None, None, "error", 50, docker=True)["lines"]
        self.assertEqual(len(shown), 5, shown)
        self.assertFalse([line for line in shown if "192.0.2.8" in line], "an access line is an entry of its own")
        self.assertIn("thrown in", shown[-1], "the stack trace stays with its error")

    def setUp(self):
        super().setUp()
        self.fakebin = self.root / "fakebin"
        (self.fakebin / "stack.ids").write_text("c1\nc2\n")
        (self.fakebin / "stack.inspect").write_text("/alpha-x-test-php-fpm\trunning\t0\tfalse\t0\t2026-12-09T09:00:00Z\n"
                                                    "/alpha-x-test-nginx-proxy\trunning\t0\tfalse\t0\t2026-12-09T09:00:00Z\n")
        self.session()
        self.app = self.ts.SESSIONS / "alpha/repo/app"
        self.logs = self.app / ".generated/test/app/var/logs"
        self.logs.mkdir(parents=True)
        (self.app / "Makefile").write_text("")

    def read(self, since=None, lines=None, level=None):
        return self.ts.session_shop_logs("ts-0123456789ab", since, lines, level)

    def files(self, answer):
        return {item["name"]: item for item in answer["files"]}

    TRACE = ("[2026-12-09 09:00:00] app.ERROR: an old failure [] []\n#0 the old trace\n"
             "[2026-12-09 10:00:05] app.INFO: fine [] []\n"
             "[2026-12-09 10:01:00] request.CRITICAL: Uncaught RuntimeException: boom {\"exception\":\"x\"} []\n"
             "Stack trace:\n#0 /var/www/html/index.php(10): run()\n#1 {main}\n"
             "[2026-12-09 10:02:00] app.WARNING: only a warning [] []\n")

    def test_only_entries_at_or_after_since_stay_whole_with_their_stack_traces(self):
        (self.logs / "prod-20261209.log").write_text(self.TRACE)
        # A real log was last written at its last entry: the shop clock (zone_shift) is then UTC, whenever this runs.
        os.utime(self.logs / "prod-20261209.log", (self.ts.parse_since("2026-12-09T10:02:01Z"),) * 2)
        found = self.files(self.read("2026-12-09T10:00:00Z"))["var/logs/prod-20261209.log"]
        self.assertEqual(found["lines"], ["[2026-12-09 10:01:00] request.CRITICAL: Uncaught RuntimeException: boom "
                                          "{\"exception\":\"x\"} []", "Stack trace:", "#0 /var/www/html/index.php(10): run()",
                                          "#1 {main}"], "an error entry and its trace; not the old one, not the warning")
        self.assertFalse(found["truncated"])
        everything = self.files(self.read("2026-12-09T10:00:00Z", level="all"))["var/logs/prod-20261209.log"]["lines"]
        self.assertEqual([line for line in everything if line.startswith("[")],
                         ["[2026-12-09 10:00:05] app.INFO: fine [] []", found["lines"][0],
                          "[2026-12-09 10:02:00] app.WARNING: only a warning [] []"])
        self.assertNotIn("#0 the old trace", everything)
        epoch = self.ts.parse_since("2026-12-09T10:00:00Z")
        for given in (str(epoch), str(epoch * 1000), "2026-12-09 10:00:00", "2026-12-09T12:00:00+02:00", "2026-12-09T12:00:00 02:00"):
            with self.subTest(since=given):
                self.assertEqual(self.ts.parse_since(given), epoch)
        answer = self.read("2026-12-09T10:00:00Z")
        self.assertEqual(answer["since"], "2026-12-09T10:00:00Z")
        self.assertEqual(self.read()["since"], None)
        self.assertEqual(len(self.files(self.read())["var/logs/prod-20261209.log"]["lines"]), 6,
                         "no since: every error entry, the old one with its trace")

    def test_the_newest_lines_per_file_and_a_cut_file_say_truncated(self):
        (self.logs / "prod.log").write_text("".join(f"[2026-12-09 10:{n // 60:02d}:{n % 60:02d}] app.ERROR: failure {n} [] []\n"
                                                    for n in range(300)))
        default = self.files(self.read())["var/logs/prod.log"]
        self.assertEqual((len(default["lines"]), default["truncated"]), (200, True))
        self.assertTrue(default["lines"][-1].endswith("failure 299 [] []"))
        five = self.files(self.read(lines=5))["var/logs/prod.log"]
        self.assertEqual([line.rsplit(" ", 3)[1] for line in five["lines"]], ["295", "296", "297", "298", "299"])
        self.assertFalse(self.files(self.read(lines=2000))["var/logs/prod.log"]["truncated"])
        with patch.object(self.ts, "SHOP_LOG_TAIL", 1000):
            cut = self.files(self.read(lines=2000))["var/logs/prod.log"]
        self.assertTrue(cut["truncated"], "only the end of a big file is read")
        self.assertTrue(0 < len(cut["lines"]) < 40)
        self.assertTrue(all(line.startswith("[2026-12-09 10:") and line.endswith("[] []") for line in cut["lines"]),
                        "the line cut in the middle is dropped")
        (self.logs / "prod.log").write_text("[2026-12-09 10:00:00] app.ERROR: " + "word " * 1000 + "[] []\n")
        self.assertEqual(len(self.files(self.read())["var/logs/prod.log"]["lines"][0]), 2000, "a line is cut")

    def test_the_shops_own_clock_is_worked_out_per_file_and_since_zero_is_a_time(self):
        """setup's php.ini says Europe/Paris: Monolog's stamps are an hour or two ahead of UTC and say no zone."""
        now = time.time()
        local = lambda moment: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(moment + 7200))  # a shop two hours ahead
        path = self.logs / "prod.log"
        path.write_text(f"[{local(now - 3600)}] app.ERROR: an hour ago [] []\n[{local(now - 60)}] app.ERROR: a minute ago [] []\n")
        os.utime(path, (now - 60, now - 60))
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 1800))
        lines = self.files(self.read(since))["var/logs/prod.log"]["lines"]
        self.assertEqual(len(lines), 1, "an hour ago is before since whatever the shop's zone")
        self.assertIn("a minute ago", lines[0])
        self.assertEqual(len(self.read("0")["files"][0]["lines"]), 2, "since=0 is the epoch, not no time")
        self.assertEqual(self.read("0")["since"], "1970-01-01T00:00:00Z")
        # PrestaShop 1.6's log/ has its own format.
        legacy = self.app / ".generated/test/app/log"
        legacy.mkdir()
        (legacy / "20261209_exception.log").write_text("*WARNING*\t2026/12/09 - 10:00:00: a warning\n"
                                                      "*ERROR*\t2026/12/09 - 10:01:00: Table 'x' doesn't exist\n#0 trace\n")
        os.utime(legacy / "20261209_exception.log", (self.ts.parse_since("2026-12-09T10:01:01Z"),) * 2)
        found = self.files(self.read("2026-12-09T10:00:30Z"))["log/20261209_exception.log"]["lines"]
        self.assertEqual(found, ["*ERROR*\t2026/12/09 - 10:01:00: Table 'x' doesn't exist", "#0 trace"])

    def test_a_file_older_than_the_newest_five_is_not_read_and_the_other_directory_is_too(self):
        old = 1700000000
        for number in range(7):
            path = self.logs / f"dev-2026120{number}.log"
            path.write_text("[2026-12-09 10:00:00] app.ERROR: x [] []\n")
            os.utime(path, (old + number, old + number))
        (self.logs / "notes.txt").write_text("[2026-12-09 10:00:00] app.ERROR: not a log [] []\n")
        legacy = self.app / ".generated/test/app/log"
        legacy.mkdir()
        (legacy / "1.6.log").write_text("[2026-12-09 10:00:00] app.ERROR: legacy [] []\n")
        names = sorted(self.files(self.read()))
        self.assertEqual(len([name for name in names if name.startswith("var/logs/")]) + ("log/1.6.log" in names), 5,
                         "the five newest files of both directories")
        self.assertNotIn("var/logs/notes.txt", names)

    def test_credentials_cookies_and_session_ids_are_redacted(self):
        (self.logs / "prod.log").write_text(
            "[2026-12-09 10:00:00] app.ERROR: db failed mysql://shop:hunter2@db.example/x password=hunter2 [] []\n"
            "[2026-12-09 10:00:01] app.ERROR: request {\"password\":\"hunter2\",\"token\":\"abcdef123456\"} [] []\n"
            "[2026-12-09 10:00:02] app.ERROR: headers Authorization: Bearer abcdef123456 [] []\n"
            "[2026-12-09 10:00:03] app.ERROR: cookie PHPSESSID=0123abcd and Cookie: a=hunter2; b=2\n"
            "[2026-12-09 10:00:04] app.ERROR: key " + "k" * 48 + " api_key: alpha-secret-9999 /shop/?access_token=hunter2\n")
        text = "\n".join(self.files(self.read())["var/logs/prod.log"]["lines"])
        for secret in ("hunter2", "abcdef123456", "0123abcd", "kkkkkkkkkkkk", "alpha-secret-9999"):
            self.assertNotIn(secret, text)
        self.assertIn("password=***", text)
        self.assertEqual(text.count("***") >= 6, True)

    def test_long_filenames_and_identifiers_are_preserved_while_real_tokens_are_redacted(self):
        preserved = (
            "in /var/www/html/modules/alpha/controllers/admin/AdminVeryLongOrderConfirmationControllerName.php line 57",
            "template /var/www/html/themes/alpha/templates/checkout/very_long_checkout_confirmation_summary_block.tpl",
            "twig /var/www/html/src/PrestaShopBundle/Resources/views/Admin/ConfigureVeryLongSettingsSectionPage.html.twig",
            "bundle /var/www/html/modules/alpha/views/js/very_long_checkout_payment_validation_bundle.js",
            "spec /e2e/tests/specs/very_long_front_office_checkout_regression_suite.ts",
            "style /var/www/html/themes/alpha/assets/css/very_long_responsive_product_listing_stylesheet.css",
            "config /var/www/html/config/services/very_long_service_container_configuration_file.yml",
            "config /var/www/html/config/services/very_long_service_container_configuration_file.yaml",
            "manifest /var/www/html/modules/alpha/config/very_long_module_translations_manifest_file.json",
            "schema /var/www/html/modules/alpha/config/very_long_module_configuration_schema_file.xml",
            "migration /var/www/html/modules/alpha/sql/migration_20260101_create_very_long_order_table.sql",
            "Call to undefined method AdminVeryLongOrderConfirmationControllerName::renderConfirmationList()",
            "PrestaShopExceptionVeryLongCheckoutValidationError thrown",
            "unknown option very_long_snake_case_configuration_key_in_module",
            "constant VERY_LONG_PRESTASHOP_MODULE_CONFIGURATION_CONSTANT",
            "route very-long-kebab-case-checkout-confirmation-route",
        )
        for line in preserved:
            with self.subTest(preserved=line):
                self.assertEqual(self.ts.shop_log_line(line), line)
        secrets_samples = (
            ("sha1", "0123456789abcdef0123456789abcdef01234567"),
            ("sha256", "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"),
            ("api_key", "tok_live_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcd"),
            ("mixed_token", "aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zA3bC6dE9f"),
            ("high_entropy_alpha", "pat_aBcDeFgHiJkLmNoPqRsTuVwXyZaBcDeFgHiJkL"),
            ("jwt", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"),
        )
        for kind, secret in secrets_samples:
            with self.subTest(redacted=kind):
                out = self.ts.shop_log_line(f"failed with {secret} on request")
                self.assertNotIn(secret, out)
                self.assertIn("***", out)

    def test_a_link_out_of_the_shop_copy_is_never_read(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.log").write_text("[2026-12-09 10:00:00] app.ERROR: outside secret [] []\n")
        (self.logs / "prod.log").symlink_to(outside / "secret.log")
        answer = self.read()
        self.assertEqual([item["name"] for item in answer["files"] if item["name"].startswith("var/")], [], "a linked file")
        shutil.rmtree(self.logs)
        self.logs.symlink_to(outside)
        answer = self.read()
        self.assertEqual([item["name"] for item in answer["files"] if item["name"].startswith("var/")], [], "a linked directory")
        self.assertIn("no log file", answer["note"])
        self.assertNotIn("outside secret", json.dumps(answer))
        self.logs.unlink()
        shutil.rmtree(self.app / ".generated/test/app/var")
        (self.app / ".generated/test/app/var").symlink_to(outside)
        (outside / "logs").mkdir()
        (outside / "logs/other.log").write_text("[2026-12-09 10:00:00] app.ERROR: outside secret [] []\n")
        self.assertNotIn("outside secret", json.dumps(self.read()), "a linked parent")

    def test_the_php_container_output_is_read_since_a_time_with_its_error_lines(self):
        stamp = "2026-12-09T10:0%d:00.123456789Z "
        (self.fakebin / "fpm.log").write_text(
            "2026-12-09T09:00:00.000000000Z [09-Dec-2026 09:00:00] WARNING: [pool www] child 9 said into stderr: \"old\"\n"
            + stamp % 5 + "[09-Dec-2026 10:05:00] WARNING: [pool www] child 11 exited on signal 11 (SIGSEGV) after 3.2 seconds\n"
            + stamp % 6 + "PHP Fatal error:  Uncaught Error: Call to undefined function foo() in /var/www/html/a.php:3\n"
            + stamp % 6 + "Stack trace:\n" + stamp % 6 + "#0 {main}\n"
            + stamp % 7 + "[09-Dec-2026 10:07:00] NOTICE: [pool www] child 12 exited with code 0 after 5.1 seconds from start\n"
            + stamp % 8 + "[09-Dec-2026 10:08:00] NOTICE: ready to handle connections\n"
            + stamp % 9 + "[09-Dec-2026 10:09:00] WARNING: Authorization: Bearer abcdef123456 [pool www] oops\n")
        found = self.files(self.read("2026-12-09T10:00:00Z"))["docker:alpha-x-test-php-fpm"]
        self.assertEqual([line[31:] for line in found["lines"]],
                         ["[09-Dec-2026 10:05:00] WARNING: [pool www] child 11 exited on signal 11 (SIGSEGV) after 3.2 seconds",
                          "PHP Fatal error:  Uncaught Error: Call to undefined function foo() in /var/www/html/a.php:3",
                          "Stack trace:", "#0 {main}",
                          "[09-Dec-2026 10:07:00] NOTICE: [pool www] child 12 exited with code 0 after 5.1 seconds from start"])
        self.assertNotIn("alpha-x-test-nginx-proxy", "".join(self.files(self.read())), "only the php-fpm container")
        self.assertIn("logs --timestamps --tail 20000 --since 2026-12-09T10:00:00Z alpha-x-test-php-fpm",
                      "\n".join(self.docker_calls()))
        everything = self.files(self.read("2026-12-09T10:00:00Z", level="all"))["docker:alpha-x-test-php-fpm"]["lines"]
        self.assertTrue(any("ready to handle connections" in line for line in everything))
        self.assertNotIn("abcdef123456", "\n".join(self.files(self.read(level="all"))["docker:alpha-x-test-php-fpm"]["lines"]))
        self.assertFalse(any("old" in line for line in everything), "before since")

    def test_what_cannot_be_read_is_said_and_a_missing_session_or_a_bad_value_is_refused(self):
        shutil.rmtree(self.app / ".generated/test/app")
        (self.fakebin / "stack.ids").write_text("")
        answer = self.read()
        self.assertEqual(answer["files"], [])
        self.assertIn("no log file", answer["note"])
        self.assertIn("no php-fpm container", answer["note"])
        for arguments, message in ((("x",), "since"), ((None, 0), "lines"), ((None, 2001), "lines"), ((None, None, "warn"), "level")):
            with self.subTest(arguments=arguments):
                self.assertIn(message, self.refused(400, self.read, *arguments)["error"])
        self.refused(404, self.ts.session_shop_logs, "ts-00000000000f")
        self.refused(400, self.ts.session_shop_logs, "alpha")
        self.session("creating")
        self.assertIn("still being created", self.refused(409, self.read, reason="session_not_ready")["error"])
        self.session("failed", diagnostics={"step": "build"})
        self.assertIn("GET /test-sessions/ts-0123456789ab/diagnostics", self.refused(409, self.read)["error"])
        self.session("failed")
        self.assertNotIn("diagnostics", self.refused(409, self.read)["error"])
        self.session("destroying")
        self.refused(409, self.read)
        data = self.session()
        data.pop("compose_project")
        self.ts.write_json(self.ts.SESSIONS / "alpha/session.json", data)
        self.assertIn("no stack", self.refused(409, self.read)["error"])

    def test_the_helper_command_needs_manage_and_answers_json(self):
        (self.logs / "prod.log").write_text(self.TRACE)

        def answer_of(*arguments):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                try:
                    self.ts.dispatch(self.ts.parser(internal=False).parse_args(["session-shop-logs", "--id=ts-0123456789ab", *arguments]))
                except self.ts.Refusal as refusal:
                    return refusal.answer
            return json.loads(output.getvalue())
        self.assertEqual(answer_of("--since=2026-12-09T10:00:00Z")["status"], 403)
        answer = answer_of("--manage", "--since=2026-12-09T10:00:00Z", "--lines=2", "--level=error")
        self.assertEqual(answer["files"][0]["lines"][-2:], ["#0 /var/www/html/index.php(10): run()", "#1 {main}"])
        self.assertTrue(answer["files"][0]["truncated"])
        self.assertEqual(answer_of("--manage", "--level=nope")["status"], 400)

    def test_mock_observation_requests_only_the_current_run(self):
        containers = [{"name": "alpha-test-mock"}]
        with patch.object(self.ts, "docker_output", return_value='{"requests": []}') as read:
            found = self.ts.observed_of(containers, 3600, 3700)
        self.assertTrue(read.call_args.args[0][-1].endswith("/requests?since=1970-01-01T01:00:00.000Z"))
        self.assertEqual(json.loads(found[self.ts.OBSERVED_JOURNAL])["requests"], [])
        for reply in (None, "invalid", "{}", '{"errors": []}', '{"requests": "failed"}'):
            with self.subTest(reply=reply), patch.object(self.ts, "docker_output", return_value=reply):
                self.assertEqual(self.ts.observed_of(containers, 3600, 3700), {})

    def test_mock_observation_keeps_complete_entries_at_the_size_limit(self):
        rows = [{"request": {"method": "GET", "url": path}} for path in ("/latest", "/" + "a" * 800)]
        with patch.object(self.ts, "docker_output", return_value=json.dumps({"requests": rows})), \
                patch.object(self.ts, "OBSERVED_BYTES", 512):
            payload = self.ts.observed_of([{"name": "alpha-test-mock"}], 3600, 3700)[self.ts.OBSERVED_JOURNAL]
        self.assertLessEqual(len(payload), 512)
        journal = json.loads(payload)
        self.assertTrue(journal["truncated"])
        self.assertEqual([row["request"]["url"] for row in journal["requests"]], ["/latest"])

    def test_every_run_keeps_what_it_reached_as_observed_artifacts(self):
        shutil.rmtree(self.ts.SESSIONS / "alpha")
        session, _ = self.ready_session()
        containers = [{"name": name, "status": "running", "restarts": "0", "oom": False, "exit": "0", "started": ""}
                      for name in ("alpha-test-nginx-proxy-1.27", "alpha-test-php-fpm", "alpha-test-mock")]
        access = ('10.0.0.2 - - [12/Dec/2026:07:00:00 +0000] "GET /lt/?token=s3cr3t HTTP/1.1" 200 5 "-" "pw" rt=0.1 urt=0.1 host=a.test\n'
                  '10.0.0.2 - - [12/Dec/2026:07:00:01 +0000] "GET /themes/x/app.css?v=2 HTTP/1.1" 200 5 "-" "pw" rt=0 urt=- host=a.test\n'
                  '2026/12/12 07:00:02 [error] 1#1: not an access line\n')
        heads = ("<?php\n/* Smarty version 4.5.5, created on 2026-12-12 07:00:00\n  from 'file:/var/www/html/themes/x/templates/index.tpl' */\n"
                 "<?php\n/* Smarty version 4.5.5, created on 2026-12-12 07:00:00\n  from 'file:/var/www/html/themes/x/templates/index.tpl' */\n"
                 "<?php return array('container' => 1);")
        journal = {"requests": [{"request": {"method": "POST", "host": "api.pay.example", "url": "/v1/pay?key=abc",
                                             "loggedDateString": "2026-12-12T07:00:00Z", "headers": {"Authorization": "Bearer x"},
                                             "body": "card=4111"},
                                 "wasMatched": True, "stubMapping": {"id": "1", "name": "pay-ok", "response": {}}}]}

        def docker(arguments, timeout=300):
            return {"logs": access, "exec": heads if "sh" in arguments else json.dumps(journal)}[arguments[0]]

        def fake_make(log, directory, target, *arguments, **keywords):
            return 0
        with patch.object(self.ts, "make", fake_make), patch.object(self.ts, "stack_containers", return_value=containers), \
                patch.object(self.ts, "docker_output", side_effect=docker) as called:
            run, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            self.ts.run_worker(run["id"])
        self.assertIn("alpha-test-nginx-proxy-1.27", [a for call in called.call_args_list for a in call[0][0]], (self.ts.run_dir(run["id"]) / "log").read_text()[-1500:])
        artifacts = self.ts.run_dir(run["id"]) / "artifacts"
        logged = (artifacts / "observed-access.log").read_text()
        self.assertEqual(logged.count("\n"), 1, logged)  # the stylesheet and the error line are left out
        self.assertIn('"GET /lt/?token=*** HTTP/1.1" 200', logged)
        self.assertNotIn("s3cr3t", logged)
        self.assertEqual((artifacts / "observed-templates.txt").read_text(),
                         "created on 2026-12-12 07:00:00 from 'file:/var/www/html/themes/x/templates/index.tpl'\n")
        kept = json.loads((artifacts / "observed-mock-journal.json").read_text())["requests"][0]
        self.assertEqual(kept, {"request": {"method": "POST", "host": "api.pay.example", "loggedDateString": "2026-12-12T07:00:00Z",
                                            "url": "/v1/pay?key=***"}, "wasMatched": True, "stubMapping": {"id": "1", "name": "pay-ok"}})
        names = [item["name"] for item in json.loads((self.ts.run_dir(run["id"]) / "artifacts.json").read_text())]
        self.assertEqual(names, ["observed-access.log", "observed-templates.txt", "observed-mock-journal.json"])
        self.assertEqual(self.ts.public_run(self.ts.find_run(run["id"]))["status"], "error")  # the fake make wrote no results
        # Docker cannot be asked: no artifact and the run's outcome stands.
        with patch.object(self.ts, "make", fake_make), patch.object(self.ts, "observed_of", side_effect=OSError("gone")):
            again, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            self.ts.run_worker(again["id"])
        self.assertEqual(self.ts.public_run(self.ts.find_run(again["id"]))["status"], "error")
        self.assertIn("observed coverage of the run could not be kept", (self.ts.run_dir(again["id"]) / "log").read_text())

    def test_a_run_that_did_not_pass_keeps_the_errors_logged_while_it_ran(self):
        shutil.rmtree(self.ts.SESSIONS / "alpha")  # the fixture's record: this test makes its own session
        observed = patch.object(self.ts, "observed_of", return_value={})  # its own test above
        observed.start()
        self.addCleanup(observed.stop)
        session, _ = self.ready_session()
        app = self.ts.session_app(session)
        logs = app / ".generated/test/app/var/logs"
        logs.mkdir(parents=True)
        stamp = lambda offset: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + offset))
        (logs / "prod.log").write_text(f"[{stamp(-3600)}] app.ERROR: before the run [] []\n")
        os.utime(logs / "prod.log", (time.time() - 3600, time.time() - 3600))

        def fake_make(log, directory, target, *arguments, **keywords):
            if target == "e2e":  # what the shop logs while the run's tests go on
                with open(logs / "prod.log", "a") as handle:
                    handle.write(f"[{stamp(0)}] app.CRITICAL: during the run password=hunter2 [] []\nStack trace:\n#0 {{main}}\n"
                                 f"[{stamp(0)}] app.INFO: just info [] []\n")
            return 2 if target == "e2e" else 0
        with patch.object(self.ts, "make", fake_make):
            run, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            self.ts.run_worker(run["id"])
        ended = self.ts.public_run(self.ts.find_run(run["id"]))
        self.assertEqual(ended["status"], "error")
        record = self.ts.find_run(run["id"])
        self.assertEqual(record.get("artifacts", [{}])[0].get("name"), "shop-logs.txt",
                         ((self.ts.run_dir(run["id"]) / "log").read_text()[-800:], record))
        self.assertEqual(record["artifacts_total"], 1)
        text = (self.ts.run_dir(run["id"]) / "artifacts/shop-logs.txt").read_text()
        self.assertIn("app.CRITICAL: during the run password=***", text)
        self.assertIn("#0 {main}", text)
        for left_out in ("before the run", "just info", "hunter2"):
            self.assertNotIn(left_out, text)
        self.assertEqual(json.loads((self.ts.run_dir(run["id"]) / "artifacts.json").read_text())[0]["name"], "shop-logs.txt")
        # Nothing logged while it ran: no artifact (and a shop log that cannot be read never fails the run).
        (logs / "prod.log").write_text(f"[{stamp(-3600)}] app.ERROR: before the run [] []\n")
        os.utime(logs / "prod.log", (time.time() - 3600, time.time() - 3600))  # its last write was that entry's
        with patch.object(self.ts, "make", lambda log, directory, target, *a, **k: 2 if target == "e2e" else 0):
            again, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            self.ts.run_worker(again["id"])
        quiet = self.ts.public_run(self.ts.find_run(again["id"]))
        self.assertEqual((quiet["status"], self.ts.find_run(again["id"]).get("artifacts")), ("error", None))
        with patch.object(self.ts, "shop_logs_of", side_effect=OSError("disk gone")):
            third, _ = self.ts.start_run({"target": "test", "session": session["id"]}, "t", True, {})
            with patch.object(self.ts, "make", lambda log, directory, target, *a, **k: 2 if target == "e2e" else 0):
                self.ts.run_worker(third["id"])
        self.assertEqual(self.ts.public_run(self.ts.find_run(third["id"]))["status"], "error")
        self.assertIn("shop logs of the run could not be kept", (self.ts.run_dir(third["id"]) / "log").read_text())


if __name__ == "__main__":
    unittest.main()
