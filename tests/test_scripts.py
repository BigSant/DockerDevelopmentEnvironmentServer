"""Host scripts in --check mode with stubbed system commands: nothing is installed or changed.

B level (opt-in): SETUP_SERVER_UBUNTU_IMAGE=ubuntu:24.04 runs prepare-host --check inside a real
Ubuntu container and confirms the Java package the runner needs is installable there, and installs the
runner (a stand-in archive) for systemd-analyze verify of its unit.
"""

import hermetic  # noqa: F401  first: no test touches the installed server (tests/hermetic.py)
import getpass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
# The shape of Bitbucket's runner installation dialog (6.0.x), with made-up identifiers and secret.
DIALOG = """# download the runner zip
curl https://product-downloads.atlassian.com/software/bitbucket/pipelines/atlassian-bitbucket-pipelines-runner-6.0.8.tar.gz --output atlassian-bitbucket-pipelines-runner.tar.gz

# extract the file
mkdir atlassian-bitbucket-pipelines-runner && tar -xzvf atlassian-bitbucket-pipelines-runner.tar.gz -C atlassian-bitbucket-pipelines-runner

# launch the runner
cd atlassian-bitbucket-pipelines-runner/bin

./start.sh --accountUuid {11111111-2222-3333-4444-555555555555} --repositoryUuid {66666666-7777-8888-9999-000000000000} --runnerUuid {aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee} --OAuthClientId FakeClientId123 --OAuthClientSecret ATOAfake_secret-VALUE_9 --runtime linux-shell --workingDirectory ../temp
"""
RUN_COMMAND = ("cd atlassian-bitbucket-pipelines-runner/bin; ./start.sh --accountUuid {aaaa-1111} "
               "--runnerUuid {bbbb-2222} --OAuthClientId client123 --OAuthClientSecret s3cr3t-VALUE "
               "--runtime linux-shell --workingDirectory ../temp\n")


class ScriptTest(unittest.TestCase):
    # Where the commands look for what bin/install-* installs. bin/update runs these tests on the worker itself as
    # its health check, where the real ones exist: every test sees empty stand-ins unless it sets its own.
    HOST_PATHS = {"SETUP_SERVER_SBIN": "sbin", "SETUP_SERVER_LIBRARY": "lib", "SETUP_SERVER_SYSTEMD": "systemd",
                  "SETUP_SERVER_CONFIG": "etc", "SETUP_SERVER_SUDOERS": "sudoers.d",
                  # The default Bitbucket runner's unit: on a worker with a runner it exists, and install-runner would
                  # then add a second runner instead of the default one.
                  "SETUP_SERVER_UNIT": "systemd/setup-server-runner.service"}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        stand_ins = patch.dict(os.environ, {name: str(self.root / "host" / folder) for name, folder in self.HOST_PATHS.items()})
        stand_ins.start()
        self.addCleanup(stand_ins.stop)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        # The processes a pgrep stub names (FAKE_MAKE): 777 a pipeline step's make, 778 a cron container job's, 779 a
        # test session's (bin/test-session's transient scope in the tests' slice).
        for pid, cgroup in (("777", "0::/system.slice/setup-server-runner.service"),
                            ("778", "0::/system.slice/docker-e86bc6cb5b9b.scope"),
                            ("779", "0::/setup_server_tests.slice/run-r0123456789abcdef.scope")):
            (self.root / "proc" / pid).mkdir(parents=True)
            (self.root / "proc" / pid / "cgroup").write_text(cgroup + "\n")
        processes = patch.dict(os.environ, {"SETUP_SERVER_PROC": str(self.root / "proc")})
        processes.start()
        self.addCleanup(processes.stop)
        self.os_release('ubuntu', '24.04')
        self.meminfo(16)

    def stub(self, name, script):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o755)

    def fake_root(self):
        """Stubs that let a script's root part run as this user: `sudo` records its call and runs the command
        with `id -u` answering 0 and `install` without -o/-g; the account seems to be in the docker group."""
        root_bin = self.root / "root-bin"
        root_bin.mkdir(exist_ok=True)
        stubs = {"id": f'case "$*" in -u) echo 0;; "-nG "*) echo "$2 docker";; *) exec {shutil.which("id")} "$@";; esac\n',
                 "install": 'for argument; do shift; case "$skip$argument" in -o|-g) skip=1;; 1*) skip=;; *) set -- "$@" "$argument";; esac; done\n'
                            f'exec {shutil.which("install")} "$@"\n'}
        for name, script in stubs.items():
            (root_bin / name).write_text("#!/bin/sh\n" + script)
            (root_bin / name).chmod(0o755)
        self.sudo_log = self.root / "sudo.calls"
        self.stub("sudo", f'echo "$*" >> {self.sudo_log}\n'
                          'while [ $# -gt 0 ]; do case "$1" in -u) shift 2;; -*) shift;; *) break;; esac; done\n'
                          f'PATH={root_bin}:$PATH exec "$@"\n')
        return root_bin

    def os_release(self, distribution, version):
        (self.root / "os-release").write_text(f'ID={distribution}\nVERSION_ID="{version}"\nVERSION_CODENAME=noble\n'
                                               f'PRETTY_NAME="{distribution} {version}"\n')

    def meminfo(self, gigabytes):
        (self.root / "meminfo").write_text(f"MemTotal:       {gigabytes * 1048576} kB\n")

    def start_script(self, name, *arguments, **overrides):
        """run_script in the background: the Popen (its output in text pipes)."""
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "SETUP_SERVER_ROOT": str(self.root / "srv"),
               "SETUP_SERVER_USER": "setup-test-account-missing", **overrides}
        process = subprocess.Popen([str(ROOT / "bin" / name), *arguments], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=env, text=True)
        self.addCleanup(lambda: process.poll() is not None or (process.kill(), process.communicate()))
        return process

    def wait_for(self, condition, what, seconds=30):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline, f"waited in vain for {what}")
            time.sleep(0.05)

    def run_script(self, name, *arguments, stdin="", **overrides):
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
               "SETUP_SERVER_OS_RELEASE": str(self.root / "os-release"),
               "SETUP_SERVER_MEMINFO": str(self.root / "meminfo"),
               "SETUP_SERVER_ROOT": str(self.root / "srv"), "SETUP_SERVER_USER": "setup-test-account-missing",
               **overrides}
        return subprocess.run([str(ROOT / "bin" / name), *arguments], input=stdin, env=env,
                              capture_output=True, text=True, timeout=60)


class PrepareHostTest(ScriptTest):
    def test_only_supported_ubuntu_releases(self):
        self.os_release('debian', '12')
        result = self.run_script("prepare-host", "--check")
        self.assertEqual((result.returncode, result.stderr.strip()), (65, "Only Ubuntu is supported (found debian)"))
        self.os_release('ubuntu', '20.04')
        self.assertIn("22.04 or newer", self.run_script("prepare-host", "--check").stderr)

    def test_changes_need_root_but_check_does_not(self):
        if os.getuid() == 0:
            self.skipTest("runs as root")
        self.assertEqual(self.run_script("prepare-host").returncode, 77)

    def test_check_reports_what_it_would_change_and_keeps_an_existing_docker(self):
        self.stub("dpkg-query", 'case "$*" in *openjdk-25*) exit 1;; *) printf "install ok installed";; esac\n')
        self.stub("docker", 'echo 2.20.1\n')
        self.meminfo(4)
        result = self.run_script("prepare-host", "--check")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("would apt-get install openjdk-25-jre-headless", result.stdout)
        self.assertIn("Docker: present (Compose 2.20.1); left as it is", result.stdout)
        self.assertIn("Docker Compose 2.20.1 is older than 2.24.4", result.stdout)
        self.assertIn("RAM 4 GB is below the 8 GB", result.stdout)
        self.assertIn("would create system account setup-test-account-missing", result.stdout)
        self.assertFalse((self.root / "srv").exists(), "--check changes nothing")

    def test_a_ready_host_passes_the_check(self):
        self.stub("dpkg-query", 'printf "install ok installed"\n')
        self.stub("docker", 'echo 2.29.1\n')
        result = self.run_script("prepare-host", "--check")
        self.assertNotIn("Needs attention", result.stdout)
        self.assertIn("Packages: 0 missing", result.stdout)
        self.assertNotIn("install Docker Engine", result.stdout)


class PrepareHostKeysTest(ScriptTest):
    """prepare-host as (fake) root on a ready host: the git hosts' SSH keys it records."""
    PUBLISHED = {  # the providers' known_hosts lines (see the fingerprints in bin/prepare-host)
        "github.com": "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl",
        "bitbucket.org": "bitbucket.org ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIIazEu89wgQZ4bqs3d63QSMzYVa0MuJ2e2gKTKqu+UUO",
        # git over SSH from 2026-11-12: the same key under the new name
        "ssh.bitbucket.org": "ssh.bitbucket.org ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIIazEu89wgQZ4bqs3d63QSMzYVa0MuJ2e2gKTKqu+UUO",
    }

    def setUp(self):
        super().setUp()
        root_bin = self.fake_root()
        self.stub("dpkg-query", 'printf "install ok installed"\n')
        self.stub("docker", 'echo 2.29.1\n')
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.root / "other")], check=True)
        other = (self.root / "other.pub").read_text().split()[1]
        # The first scan of a host answers its published key, every later one another key (or always with
        # FAKE_HOSTKEY): what is recorded must be what was checked.
        cases = "".join(f'  {host}) published="{line}";;\n' for host, line in self.PUBLISHED.items())
        self.stub("ssh-keyscan", f'for host; do :; done\ncase "$host" in\n{cases}esac\n'
                                 f'if [ -z "${{FAKE_HOSTKEY:-}}" ] && [ ! -e {self.root}/scanned-$host ]; then\n'
                                 f'  touch {self.root}/scanned-$host; echo "$published"\n'
                                 f'else echo "$host ssh-ed25519 {other}"; fi\n')
        self.known = self.root / "srv/.ssh/known_hosts"
        self.prepare = lambda **env: self.run_script(
            "prepare-host", PATH=f"{root_bin}:{self.bin}:{os.environ['PATH']}", SETUP_SERVER_USER=getpass.getuser(),
            SETUP_REPO=str(self.root / "missing.git"), **env)

    def test_the_published_host_keys_are_recorded_with_their_own_fingerprints(self):
        result = self.prepare()
        self.assertEqual(sorted(self.known.read_text().splitlines()), sorted(self.PUBLISHED.values()),
                         result.stdout + result.stderr)
        self.assertIn("github.com fingerprint: SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU (published)", result.stdout)
        self.assertIn("\n    bitbucket.org fingerprint: SHA256:ybgmFkzwOSotHTHLJgHO0QN8L0xErw6vd0VhFA9m3SM (published)",
                      result.stdout)
        self.assertIn("ssh.bitbucket.org fingerprint: SHA256:ybgmFkzwOSotHTHLJgHO0QN8L0xErw6vd0VhFA9m3SM (published)",
                      result.stdout)
        self.assertNotIn("host key", result.stdout.split("Needs attention")[-1])

    def test_a_host_key_that_is_not_the_published_one_is_refused(self):
        result = self.prepare(FAKE_HOSTKEY="1")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.known.read_text() if self.known.exists() else "", "", "nothing recorded")
        self.assertIn("github.com: the scanned host key SHA256:", result.stdout)
        self.assertIn("is not the published SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU; nothing recorded",
                      result.stdout)


class InstallRunnerTest(ScriptTest):
    def test_the_pasted_command_is_kept_and_the_secret_hidden(self):
        result = self.run_script("install-runner", "--check", "--tarball", "runner.tar.gz", stdin=RUN_COMMAND)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--accountUuid {aaaa-1111} --runnerUuid {bbbb-2222} --OAuthClientId client123 "
                      "--OAuthClientSecret <hidden> --runtime linux-shell --workingDirectory "
                      f"{self.root}/srv/runner/temp", result.stdout)
        self.assertNotIn("s3cr3t", result.stdout + result.stderr)
        self.assertNotIn("../temp", result.stdout)

    def test_the_whole_dialog_text_is_accepted_and_the_download_link_taken_from_it(self):
        result = self.run_script("install-runner", "--check", stdin=DIALOG)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("runner archive: https://product-downloads.atlassian.com/software/bitbucket/pipelines/"
                      "atlassian-bitbucket-pipelines-runner-6.0.8.tar.gz", result.stdout)
        self.assertIn("--repositoryUuid {66666666-7777-8888-9999-000000000000}", result.stdout)
        self.assertIn("--OAuthClientSecret <hidden>", result.stdout)
        self.assertNotIn("fake_secret", result.stdout + result.stderr)
        foreign = DIALOG.replace("https://product-downloads.atlassian.com", "https://example.com")
        refused = self.run_script("install-runner", "--check", stdin=foreign)
        self.assertEqual(refused.returncode, 65)
        self.assertIn("No runner download link", refused.stderr)

    def interactive(self, answers, *arguments):
        """Run install-runner --check in a real terminal and type the answers one line at a time."""
        import pty, select
        env = {**os.environ, "SETUP_SERVER_ROOT": str(self.root / "srv"), "PATH": f"{self.bin}:{os.environ['PATH']}"}
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(str(ROOT / "bin/install-runner"), [str(ROOT / "bin/install-runner"), "--check", *arguments], env)
        output, pending = b"", list(answers)
        while True:
            ready, _, _ = select.select([fd], [], [], 5)
            if not ready:
                break
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            output += chunk
            # A prompt ends with ": " (read -p "$1: "); an answer's echo arrives in pieces, and a piece may end with a
            # colon of its own ("https:"), which is no prompt: answering it would shift every answer by one.
            if pending and output.endswith(b": "):
                if b"not shown" in output.rsplit(b"\n", 1)[-1]:
                    # As a person types after the prompt: a secret only once read -s has turned the echo off (the
                    # prompt may come first; typed in between, the terminal would echo it, on a loaded host).
                    import termios
                    import time
                    deadline = time.monotonic() + 5
                    while termios.tcgetattr(fd)[3] & termios.ECHO and time.monotonic() < deadline:
                        time.sleep(0.01)
                os.write(fd, (pending.pop(0) + "\n").encode())
        os.waitpid(pid, 0)
        return output.decode(errors="replace")

    def test_a_terminal_is_asked_one_value_at_a_time_and_the_secret_is_not_shown(self):
        output = self.interactive([
            "curl https://product-downloads.atlassian.com/software/bitbucket/pipelines/atlassian-bitbucket-pipelines-runner-6.0.8.tar.gz --output x.tar.gz",
            "--accountUuid {11111111-2222-3333-4444-555555555555}", "66666666-7777-8888-9999-000000000000",
            "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "FakeClientId123", "ATOAfake_secret-VALUE_9"])
        self.assertIn("runner archive: https://product-downloads.atlassian.com/software/bitbucket/pipelines/"
                      "atlassian-bitbucket-pipelines-runner-6.0.8.tar.gz", output)
        self.assertIn("--accountUuid {11111111-2222-3333-4444-555555555555} --repositoryUuid "
                      "{66666666-7777-8888-9999-000000000000} --runnerUuid {aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee} "
                      "--OAuthClientId FakeClientId123 --OAuthClientSecret <hidden>", output)
        self.assertNotIn("fake_secret", output, "the secret is neither echoed nor printed")

    def test_a_missing_value_in_the_terminal_is_an_error(self):
        output = self.interactive(["https://product-downloads.atlassian.com/software/bitbucket/pipelines/"
                                   "atlassian-bitbucket-pipelines-runner-6.0.8.tar.gz", ""])
        self.assertIn("No value given for: accountUuid", output)
        self.assertNotIn("runner arguments", output)

    def test_unexpected_text_and_other_runtimes_are_refused(self):
        for text, message in ((RUN_COMMAND.replace("client123", "client123;rm"), "Unexpected text"),
                              (RUN_COMMAND.replace("linux-shell", "linux-docker"), "Only the Linux Shell runner"),
                              (RUN_COMMAND.replace("--runnerUuid {bbbb-2222} ", ""), "lacks --runnerUuid"),
                              ("echo hello\n", "no start.sh command")):
            with self.subTest(message=message):
                result = self.run_script("install-runner", "--check", "--tarball", "x", stdin=text)
                self.assertEqual(result.returncode, 65)
                self.assertIn(message, result.stderr)


class SeveralBitbucketRunnersTest(ScriptTest):
    """Several Bitbucket runners side by side: the first keeps setup-server-runner, a new runnerUuid adds
    setup-server-runner@<name>, the same runnerUuid replaces only its own runner."""

    def env(self):
        return dict(SETUP_SERVER_UNIT=str(self.root / "systemd/setup-server-runner.service"),
                    SETUP_SERVER_SYSTEMD=str(self.root / "systemd"))

    def installed_default(self, uuid="{bbbb-2222}"):
        (self.root / "systemd").mkdir(exist_ok=True)
        (self.root / "systemd/setup-server-runner.service").write_text("[Service]\n")
        (self.root / "srv/runner/current").mkdir(parents=True, exist_ok=True)
        config = Path(os.environ["SETUP_SERVER_CONFIG"])
        config.mkdir(parents=True, exist_ok=True)
        (config / "runner.env").write_text(f'RUNNER_ARGS="--accountUuid {{aaaa-1111}} --runnerUuid {uuid} '
                                           '--OAuthClientId c --OAuthClientSecret s --runtime linux-shell"\n')

    def check(self, text=RUN_COMMAND, *arguments):
        return self.run_script("install-runner", "--check", "--tarball", "x", *arguments, stdin=text, **self.env())

    def test_the_first_runner_is_the_default_service(self):
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("adds Bitbucket runner default", result.stdout)
        self.assertIn("service setup-server-runner.service", result.stdout)
        self.assertIn(f"{self.root}/srv/runner/temp", result.stdout)

    def test_a_new_runner_uuid_is_added_beside_the_first(self):
        self.installed_default("{9999-0000}")
        result = self.check(RUN_COMMAND.replace("{bbbb-2222}", "{1234abcd-0000}"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("adds Bitbucket runner r-1234abcd beside default", result.stdout)
        self.assertIn("service setup-server-runner@r-1234abcd.service", result.stdout)
        self.assertIn(f"{self.root}/srv/bitbucket-runner/r-1234abcd/temp", result.stdout)
        self.assertIn("runner-r-1234abcd.env", result.stdout)
        named = self.check(RUN_COMMAND.replace("{bbbb-2222}", "{1234abcd-0000}"), "--name", "slot2")
        self.assertIn("adds Bitbucket runner slot2", named.stdout)

    def test_the_same_runner_uuid_replaces_only_its_runner(self):
        self.installed_default("{bbbb-2222}")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("replaces Bitbucket runner default", result.stdout)
        refused = self.check(RUN_COMMAND, "--name", "other")
        self.assertEqual(refused.returncode, 65)
        self.assertIn("Runner default runs this runnerUuid already", refused.stderr)

    def test_names_are_checked(self):
        for name in ("Upper", "-x", "a" * 40, "a_b"):
            with self.subTest(name=name):
                self.assertEqual(self.check(RUN_COMMAND, "--name", name).returncode, 64)

    def test_list_and_remove_one_named_runner(self):
        self.installed_default()
        named = self.root / "srv/bitbucket-runner/slot2"
        (named / "current").mkdir(parents=True)
        listed = self.run_script("install-runner", "--list", **self.env())
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("default\tsetup-server-runner.service", listed.stdout)
        self.assertIn("slot2\tsetup-server-runner@slot2.service", listed.stdout)
        self.assertNotIn("OAuthClientSecret", listed.stdout)
        check = self.run_script("install-runner", "--remove", "--name", "slot2", "--check", **self.env())
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertIn("setup-server-runner@slot2.service", check.stdout)
        self.assertIn("the other Bitbucket runners keep running", check.stdout)
        missing = self.run_script("install-runner", "--remove", "--name", "nope", "--check", **self.env())
        self.assertEqual(missing.returncode, 65)


# The shape of GitHub's "New self-hosted runner" page (Linux x64), with a made-up token.
GITHUB_TOKEN = "AAGHFAKETOKEN0123456789ABCDE"
GITHUB_PAGE = f"""# Create a folder
$ mkdir actions-runner && cd actions-runner
# Download the latest runner package
$ curl -o actions-runner-linux-x64-2.338.0.tar.gz -L https://github.com/actions/runner/releases/download/v2.338.0/actions-runner-linux-x64-2.338.0.tar.gz
# Optional: Validate the hash
$ echo "af4b794c1bc41d73d40535e3fe092a39f9679cd8d965954c2aca25a05ca41d32  actions-runner-linux-x64-2.338.0.tar.gz" | shasum -a 256 -c
# Extract the installer
$ tar xzf ./actions-runner-linux-x64-2.338.0.tar.gz
# Create the runner and start the configuration experience
$ ./config.sh --url https://github.com/BigSant --token {GITHUB_TOKEN}
# Last step, run it!
$ ./run.sh
"""
GITHUB_UNIT = "setup-server-github-runner@bigsant.service"


class InstallGitHubRunnerTest(ScriptTest):
    """install-runner --provider github: the page's URL and token, the pinned archive and its SHA-256."""

    def setUp(self):
        super().setUp()
        self.stub("uname", 'echo x86_64\n')
        self.stub("hostname", 'echo worker1\n')

    def github(self, *arguments, stdin=GITHUB_PAGE, **env):
        return self.run_script("install-runner", "--provider", "github", *arguments, stdin=stdin, **env)

    def test_check_takes_the_url_and_token_from_the_page_and_hides_the_token(self):
        result = self.github("--check")
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout + result.stderr
        self.assertIn("GitHub runner of the organization BigSant (https://github.com/BigSant)", result.stdout)
        self.assertIn("runner archive: https://github.com/actions/runner/releases/download/v2.338.0/"
                      "actions-runner-linux-x64-2.338.0.tar.gz (SHA-256 "
                      "af4b794c1bc41d73d40535e3fe092a39f9679cd8d965954c2aca25a05ca41d32)", result.stdout)
        self.assertIn("runner worker1: labels self-hosted, Linux, X64 (GitHub's) and setup.build; "
                      f"directory {self.root}/srv/github-runner/bigsant", result.stdout)
        self.assertIn(f"registration token: <hidden> ({len(GITHUB_TOKEN)} characters", result.stdout)
        self.assertIn(f"service {GITHUB_UNIT}", result.stdout)
        self.assertNotIn(GITHUB_TOKEN, output)
        self.assertNotIn("Note:", result.stderr, "the page offers the pinned version")
        self.assertFalse((self.root / "srv").exists(), "--check changes nothing")

    def test_a_repository_runner_has_its_own_scope_and_a_name_can_be_given(self):
        page = f"./config.sh --url https://github.com/BigSant/Beta_Docker.git/ --token {GITHUB_TOKEN}\n"
        result = self.github("--check", "--name", "vpn-server", stdin=page)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("GitHub runner of the repository BigSant/Beta_Docker", result.stdout)
        self.assertIn(f"runner vpn-server: labels", result.stdout)
        self.assertIn(f"{self.root}/srv/github-runner/bigsant.beta_docker", result.stdout)
        self.assertIn("setup-server-github-runner@bigsant.beta_docker.service", result.stdout)

    def test_a_further_instance_has_its_own_scope_and_needs_its_own_name(self):
        page = f"./config.sh --url https://github.com/BigSant/example-app --token {GITHUB_TOKEN}\n"
        result = self.github("--check", "--instance", "2", "--name", "worker1-2", stdin=page)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("runner worker1-2: labels", result.stdout)
        self.assertIn(f"{self.root}/srv/github-runner/bigsant.example-app.2", result.stdout)
        self.assertIn("setup-server-github-runner@bigsant.example-app.2.service", result.stdout)
        for arguments, message in ((("--instance", "2"), "needs a --name of its own"),
                                   (("--instance", "1", "--name", "x"), "from 2 to 9"),
                                   (("--instance", "10", "--name", "x"), "from 2 to 9")):
            with self.subTest(arguments=arguments):
                refused = self.github("--check", *arguments, stdin=page)
                self.assertEqual(refused.returncode, 64, refused.stdout + refused.stderr)
                self.assertIn(message, refused.stderr)
        bitbucket = self.run_script("install-runner", "--check", "--instance", "2", stdin=RUN_COMMAND)
        self.assertEqual(bitbucket.returncode, 64)

    def test_a_name_registered_here_already_is_refused(self):
        first = self.root / "srv/github-runner/bigsant.example-app"
        first.mkdir(parents=True)
        (first / ".runner").write_text('﻿{\r\n  "agentId": 2,\r\n  "agentName": "worker1",\r\n  "poolId": 1\r\n}')
        page = f"./config.sh --url https://github.com/BigSant/example-app --token {GITHUB_TOKEN}\n"
        refused = self.github("--check", "--instance", "2", "--name", "worker1", stdin=page)
        self.assertEqual(refused.returncode, 65, refused.stdout + refused.stderr)
        self.assertIn("registered as worker1 already", refused.stderr)
        self.assertEqual(self.github("--check", "--instance", "2", "--name", "worker1-2", stdin=page).returncode, 0)

    def test_a_newer_version_on_the_page_is_noted_and_the_pinned_one_kept(self):
        result = self.github("--check", stdin=GITHUB_PAGE.replace("2.338.0", "2.340.1"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("GitHub offers 2.340.1; this installs the pinned 2.338.0", result.stderr)
        self.assertIn("v2.338.0/actions-runner-linux-x64-2.338.0.tar.gz", result.stdout)

    def test_bad_values_are_refused(self):
        page = GITHUB_PAGE
        for text, arguments, code, message in (
                ("$ ./run.sh\n", (), 65, "No organization or repository URL"),
                (page.replace("https://github.com/BigSant", "https://gitlab.com/BigSant"), (), 65, "Not a github.com"),
                (page.replace("https://github.com/BigSant", "https://github.com/Big;Sant"), (), 65, "Not a github.com"),
                (page.replace(f" --token {GITHUB_TOKEN}", ""), (), 65, "No registration token"),
                (page.replace(GITHUB_TOKEN, "abc$(id)"), (), 65, "Unexpected characters"),
                (page, ("--name", "bad name;"), 65, "Unexpected runner name"),
                (page, ("--sha256", "abc"), 64, "64 hex digits")):
            with self.subTest(message=message):
                result = self.github("--check", *arguments, stdin=text)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                self.assertIn(message, result.stderr)
                self.assertNotIn(GITHUB_TOKEN, result.stdout + result.stderr)
        self.stub("uname", 'echo riscv64\n')
        self.assertIn("No pinned GitHub runner for riscv64", self.github("--check").stderr)

    def test_the_provider_options_are_checked(self):
        self.assertEqual(self.run_script("install-runner", "--check", "--provider", "gitlab").returncode, 64)
        bitbucket = self.run_script("install-runner", "--check", "--sha256", "a" * 64, stdin=RUN_COMMAND)
        self.assertEqual(bitbucket.returncode, 64)
        self.assertIn("for --provider github", bitbucket.stderr)
        # The default stays Bitbucket.
        self.assertIn("--OAuthClientSecret <hidden>",
                      self.run_script("install-runner", "--check", "--tarball", "x", stdin=RUN_COMMAND).stdout)

    def test_a_terminal_is_asked_for_the_url_and_then_the_token_which_is_not_shown(self):
        output = InstallRunnerTest.interactive(self, ["https://github.com/BigSant", GITHUB_TOKEN], "--provider", "github")
        self.assertIn("GitHub runner of the organization BigSant", output)
        self.assertIn(f"registration token: <hidden> ({len(GITHUB_TOKEN)} characters", output)
        self.assertNotIn(GITHUB_TOKEN, output, "the token is neither echoed nor printed")


class InstallGitHubRunnerRootTest(ScriptTest):
    """install-runner --provider github as (fake) root: a stand-in runner archive, config.sh and systemctl."""

    def setUp(self):
        super().setUp()
        self.root_bin = self.fake_root()
        self.stub("uname", 'echo x86_64\n')
        self.stub("hostname", 'echo worker1\n')
        self.stub("ldconfig", 'echo "libicuuc.so.74 (libc6,x86-64) => /lib/x86_64-linux-gnu/libicuuc.so.74"\n')
        self.calls = self.root / "systemctl.calls"
        self.stub("systemctl", f'echo "$*" >> {self.calls}\n'
                               'case "$1" in is-active) [ -n "${FAKE_ACTIVE:-}" ] || { [ "$2" = --quiet ] || echo inactive; exit 3; }; '
                               '[ "$2" = --quiet ] || echo active;; '
                               'show) echo "/system.slice/$5";; esac\n')
        # The stand-in archive: config.sh records how it was called and registers (.runner).
        self.config_log = self.root / "config.calls"
        archive = self.root / "archive"
        (archive / "bin").mkdir(parents=True)
        (archive / "config.sh").write_text(
            "#!/bin/sh\n"
            f'echo "args: $*" >> {self.config_log}\n'
            f'echo "token: ${{ACTIONS_RUNNER_INPUT_TOKEN:-none}}" >> {self.config_log}\n'
            f'echo "cwd: $(pwd)" >> {self.config_log}\n'
            '[ -z "${FAKE_CONFIG_FAILS:-}" ] || exit 1\n'
            'echo \'{"agentName": "worker1"}\' > .runner\n')
        (archive / "bin/runsvc.sh").write_text("#!/bin/sh\nexit 0\n")
        (archive / "bin/installdependencies.sh").write_text(f"#!/bin/sh\necho installed >> {self.root}/dependencies.calls\n")
        for script in ("config.sh", "bin/runsvc.sh", "bin/installdependencies.sh"):
            (archive / script).chmod(0o755)
        self.archive = self.root / "runner.tar.gz"
        subprocess.run(["tar", "-czf", str(self.archive), "-C", str(archive), "."], check=True)
        import hashlib
        self.sha256 = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.directory = self.root / "srv/github-runner/bigsant"
        self.template = self.root / "systemd/setup-server-github-runner@.service"

    def install(self, *arguments, stdin=GITHUB_PAGE, **env):
        return self.run_script("install-runner", "--provider", "github", "--tarball", str(self.archive), *arguments,
                               stdin=stdin, PATH=f"{self.root_bin}:{self.bin}:{os.environ['PATH']}",
                               SETUP_SERVER_USER=getpass.getuser(), SETUP_SERVER_SYSTEMD=str(self.root / "systemd"),
                               SETUP_SERVER_UNIT=str(self.root / "systemd/setup-server-runner.service"), **env)

    def everything_written(self):
        texts = [self.calls.read_text() if self.calls.exists() else "", self.sudo_log.read_text()]
        for path in (self.root / "srv").rglob("*"):
            if path.is_file():
                texts.append(path.read_text(errors="replace"))
        for path in (self.root / "systemd").rglob("*"):
            texts.append(path.read_text())
        return "\n".join(texts)

    def test_it_verifies_registers_as_the_account_and_starts_its_own_service(self):
        (self.root / "systemd").mkdir()
        result = self.install("--sha256", self.sha256.upper())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SHA-256 verified", result.stdout)
        config = self.config_log.read_text()
        self.assertIn("args: --unattended --url https://github.com/BigSant --name worker1 --labels setup.build "
                      "--work _work --replace", config)
        self.assertIn(f"token: {GITHUB_TOKEN}", config, "config.sh gets the token from its environment")
        self.assertIn(f"cwd: {self.directory}", config)
        sudo = self.sudo_log.read_text()
        self.assertIn(f"-u {getpass.getuser()} -H --preserve-env=ACTIONS_RUNNER_INPUT_TOKEN ./config.sh", sudo)
        self.assertNotIn(GITHUB_TOKEN, self.everything_written() + result.stdout + result.stderr,
                         "the token is on no command line and in no file")
        self.assertTrue((self.directory / ".runner").is_file())
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o750, "not the archive's 0755")
        self.assertNotIn("previous unit", result.stdout)
        self.assertFalse((self.root / "dependencies.calls").exists(), "ICU is there: no dependencies installed")
        unit = self.template.read_text()
        self.assertIn(f"User={getpass.getuser()}", unit)
        self.assertIn(f"WorkingDirectory={self.root}/srv/github-runner/%i", unit)
        self.assertIn(f"ExecStart={self.root}/srv/github-runner/%i/bin/runsvc.sh", unit)
        self.assertIn(f"Environment=SETUP_SERVER_ROOT={self.root}/srv", unit)
        self.assertIn(f"Environment=SETUP_DIRECTORY={self.root}/srv/setup", unit)
        self.assertIn("KillMode=process", unit)
        calls = self.calls.read_text().splitlines()
        self.assertIn(f"enable --now {GITHUB_UNIT}", calls)
        self.assertNotIn("restart", self.calls.read_text())
        self.assertFalse([call for call in calls if "setup-server-runner" in call], "the Bitbucket runner is not touched")
        self.assertFalse((self.root / "systemd/setup-server-runner.service").exists())

    def remove(self, *arguments, stdin="", provider=("--provider", "github"), **env):
        return self.run_script("install-runner", *provider, "--remove", *arguments, stdin=stdin,
                               PATH=f"{self.root_bin}:{self.bin}:{os.environ['PATH']}", SETUP_SERVER_USER=getpass.getuser(),
                               SETUP_SERVER_SYSTEMD=str(self.root / "systemd"), SETUP_SERVER_CGROUP=str(self.root / "cgroup"),
                               SETUP_SERVER_UNIT=str(self.root / "systemd/setup-server-runner.service"), **env)

    def registered(self):
        (self.root / "systemd").mkdir()
        self.assertEqual(self.install("--sha256", self.sha256).returncode, 0)
        (self.directory / ".runner").write_text('\ufeff{"agentId": 7, "agentName": "worker1", "gitHubUrl": "https://github.com/BigSant"}',
                                                encoding="utf-8")
        self.config_log.unlink()
        self.calls.unlink()

    def test_remove_unregisters_with_the_pasted_token_and_deletes_the_directory(self):
        self.registered()
        removal = "./config.sh remove --token AREMOVALTOKEN0123456789\n"
        check = self.remove("--scope", "bigsant", "--check", stdin=removal)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("GitHub runner worker1 of https://github.com/BigSant", check.stdout)
        self.assertIn("would stop and disable", check.stdout)
        self.assertTrue(self.directory.is_dir())
        self.assertFalse(self.config_log.exists())
        result = self.remove("--scope", "bigsant", stdin=removal)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        config = self.config_log.read_text()
        self.assertIn("args: remove", config)
        self.assertIn("token: AREMOVALTOKEN0123456789", config, "from its environment, not its command line")
        self.assertIn(f"disable --now {GITHUB_UNIT}", self.calls.read_text())
        self.assertFalse(self.directory.exists())
        self.assertNotIn("AREMOVALTOKEN0123456789", result.stdout + result.stderr + self.sudo_log.read_text())

    def test_remove_waits_for_a_running_job_and_without_a_token_points_to_github(self):
        self.registered()
        cgroup = self.root / f"cgroup/system.slice/{GITHUB_UNIT}"
        cgroup.mkdir(parents=True)
        (cgroup / "cgroup.procs").write_text("4242\n")
        (self.root / "proc/4242").mkdir(parents=True)
        (self.root / "proc/4242/comm").write_text("Runner.Worker\n")
        busy = self.remove("--scope", "bigsant")
        self.assertEqual(busy.returncode, 75, busy.stdout + busy.stderr)
        self.assertIn("runs a job now", busy.stderr)
        self.assertTrue(self.directory.is_dir())
        self.assertNotIn("disable", self.calls.read_text())
        (self.root / "proc/4242/comm").write_text("Runner.Listener\n")
        result = self.remove("--scope", "bigsant")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("until it is removed there: https://github.com/organizations/BigSant/settings/actions/runners", result.stdout)
        self.assertFalse(self.config_log.exists(), "no token: nothing unregistered")
        self.assertFalse(self.directory.exists())

    def test_a_refused_removal_in_github_deletes_nothing(self):
        self.registered()
        result = self.remove("--scope", "bigsant", stdin="./config.sh remove --token EXPIRED0123\n", FAKE_CONFIG_FAILS="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("nothing was deleted", result.stderr)
        self.assertTrue(self.directory.is_dir())

    def test_remove_takes_only_a_runner_directory(self):
        for scope, code in (("../srv", 64), ("Big", 64), ("a/b", 64), ("a..b", 64), ("nope", 65)):
            with self.subTest(scope=scope):
                self.assertEqual(self.remove("--scope", scope, "--check").returncode, code)
        self.assertEqual(self.remove("--check").returncode, 64, "GitHub needs --scope")
        self.assertEqual(self.run_script("install-runner", "--scope", "bigsant", "--check").returncode, 64)

    def test_remove_takes_the_bitbucket_runner_its_unit_and_credentials(self):
        (self.root / "systemd").mkdir()
        unit = self.root / "systemd/setup-server-runner.service"
        unit.write_text("[Service]\n")
        environment = Path(os.environ["SETUP_SERVER_CONFIG"]) / "runner.env"
        environment.parent.mkdir(parents=True)
        environment.write_text('RUNNER_ARGS="--OAuthClientSecret x"\n')
        (self.root / "srv/runner/current").mkdir(parents=True)
        result = self.remove(provider=())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(unit.exists())
        self.assertFalse(environment.exists())
        self.assertFalse((self.root / "srv/runner").exists())
        calls = self.calls.read_text()
        self.assertIn("disable --now setup-server-runner.service", calls)
        self.assertIn("daemon-reload", calls)
        self.assertEqual(self.remove(provider=()).returncode, 65, "nothing left to remove")

    def test_a_registered_scope_needs_no_token_and_is_not_registered_again(self):
        (self.root / "systemd").mkdir()
        self.assertEqual(self.install("--sha256", self.sha256).returncode, 0)
        self.config_log.unlink()
        again = self.install(stdin="./config.sh --url https://github.com/BigSant\n", FAKE_ACTIVE="1")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("registered already", again.stdout)
        self.assertFalse(self.config_log.exists(), "no second registration")
        self.assertNotIn("still runs the previous unit", again.stdout, "the unit did not change")
        self.template.write_text("[Service]\n")
        changed = self.install(stdin="./config.sh --url https://github.com/BigSant\n", FAKE_ACTIVE="1")
        self.assertIn("restart it when no job runs", changed.stdout)
        self.assertNotRegex(self.calls.read_text(), r"(?m)^restart ", "a running runner is never restarted")

    def test_an_archive_with_another_checksum_is_not_installed(self):
        result = self.install()  # the stand-in archive is not the pinned release
        self.assertEqual(result.returncode, 65, result.stdout + result.stderr)
        self.assertIn(f"SHA-256 is {self.sha256}, not af4b794c", result.stderr)
        self.assertFalse(self.config_log.exists())
        self.assertFalse((self.directory / "config.sh").exists(), "nothing unpacked")
        self.assertFalse(self.template.exists())

    def test_missing_icu_runs_the_runners_dependency_script_and_a_failed_registration_stops(self):
        (self.root / "systemd").mkdir()
        self.stub("ldconfig", 'echo "libc.so.6 (libc6,x86-64) => /lib/x86_64-linux-gnu/libc.so.6"\n')
        result = self.install("--sha256", self.sha256, FAKE_CONFIG_FAILS="1")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual((self.root / "dependencies.calls").read_text(), "installed\n")
        self.assertIn("take a new one and run this again", result.stderr)
        self.assertFalse(self.template.exists(), "no service without a registration")

    def test_large_library_cache_does_not_misdiagnose_installed_icu(self):
        (self.root / "systemd").mkdir()
        # grep -q exits at the first match; a real ldconfig can then get SIGPIPE.
        # Under the installer's pipefail that incorrectly selects dependency installation.
        writer = shlex.join([shutil.which('python3'), '-c',
                             "import sys; sys.stdout.write('libother.so => /lib/libother.so\\n' * 100000)"])
        self.stub("ldconfig", 'echo "libicuuc.so.74 => /lib/libicuuc.so.74"\nexec ' + writer + '\n')
        result = self.install("--sha256", self.sha256)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.root / "dependencies.calls").exists(), "installed ICU must not trigger package installation")


class AddProjectTest(ScriptTest):
    def test_tests_only_plans_the_repositories_without_any_target(self):
        result = self.run_script("add-project", "--tests-only", "--check", "beta_docker",
                                 "git@bitbucket.org:example-team/beta_docker.git", "git@bitbucket.org:example-team/beta.git")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{self.root}/srv/projects/beta_docker/app/public", result.stdout)
        self.assertNotIn("target.", result.stdout)
        self.assertIn("TEST_HOSTS", result.stdout)
        url = "git@bitbucket.org:example-team/beta.git"
        self.assertEqual(self.run_script("add-project", "--check", url).returncode, 64)
        for conflict in (("--target", "local"), ("--remove-target", "test"), ("--deploy-branch", "main")):
            with self.subTest(conflict=conflict):
                refused = self.run_script("add-project", "--check", "--tests-only", *conflict, url)
                self.assertEqual(refused.returncode, 64)
                self.assertIn("--tests-only cannot be combined", refused.stderr)
        mono = self.run_script("add-project", "--check", "--monorepo", "--tests-only", url)
        self.assertEqual(mono.returncode, 0, mono.stderr)
        self.assertNotIn("target.", mono.stdout)

    def test_access_reads_every_repository_and_submodule_before_a_clone(self):
        self.stub("git", 'echo "$*" >> "$GIT_LOG"\n'
                         'case "$*" in\n'
                         '  *ls-remote*) case "$*" in *"${FAKE_GIT_DENY:-@none@}"*) exit 128;; esac;;\n'
                         '  *"clone -q --depth 1"*) for last; do :; done; mkdir -p "$last/.git";;\n'
                         '  *"config --blob"*) printf "submodule.tf.url ../test-framework.git\\n'
                         'submodule.lib.url git@bitbucket.org:other/lib.git\\n";;\n'
                         'esac\n')
        (self.root / "srv/.ssh").mkdir(parents=True, exist_ok=True)
        (self.root / "srv/.ssh/id_ed25519.pub").write_text("ssh-ed25519 AAAAsetupkey setup@worker\n")
        url, log = "git@bitbucket.org:example-team/alpha-docker.git", str(self.root / "git.calls")
        passed = self.run_script("add-project", "--check", "--access", "--tests-only", url, GIT_LOG=log)
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        for readable in ("example-team/alpha-docker.git", "example-team/test-framework.git", "other/lib.git"):
            self.assertIn(f"==> git@ssh.bitbucket.org:{readable}: readable", passed.stdout)
        denied = self.run_script("add-project", "--check", "--access", "--tests-only", url, GIT_LOG=log,
                                 FAKE_GIT_DENY="test-framework")
        self.assertEqual(denied.returncode, 1, denied.stdout + denied.stderr)
        self.assertIn("cannot read git@ssh.bitbucket.org:example-team/test-framework.git", denied.stdout)
        self.assertIn("    ssh-ed25519 AAAAsetupkey setup@worker", denied.stdout, "the key to let in")
        self.assertNotIn("would clone", denied.stdout, "refused before any clone")
        plain = self.run_script("add-project", "--check", "--tests-only", url, GIT_LOG=log, FAKE_GIT_DENY="alpha")
        self.assertEqual(plain.returncode, 0, "without --access nothing is read")

    def test_check_plans_the_build_root(self):
        result = self.run_script("add-project", "--target", "local", "--check", "alpha", "git@bitbucket.org:ws/alpha_shop.git")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("note: git@bitbucket.org:ws/alpha_shop.git is cloned as git@ssh.bitbucket.org:ws/alpha_shop.git",
                      result.stdout)
        self.assertIn(f"would clone git@ssh.bitbucket.org:ws/alpha_shop.git into {self.root}/srv/projects/alpha/app",
                      result.stdout)
        self.assertIn(f"BUILD_ROOT={self.root}/srv/projects/alpha", result.stdout)
        self.assertEqual(self.run_script("add-project", "--target", "local", "--check", "Bad Name", "x").returncode, 65)

    def test_the_build_root_defaults_to_the_repository_slug(self):
        result = self.run_script("add-project", "--target", "local", "--check", "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"into {self.root}/srv/projects/alpha_shop/app", result.stdout)
        self.assertIn("find it themselves", result.stdout)
        two = self.run_script("add-project", "--target", "local", "--check", "git@bitbucket.org:example-team/Beta_Docker.git",
                              "git@bitbucket.org:example-team/beta.git")
        self.assertIn(f"into {self.root}/srv/projects/beta_docker/app/public", two.stdout)

    def test_without_the_new_options_the_plan_is_unchanged(self):
        # The two-repository layout of before --monorepo and --name, line for line: app/ and app/public/ are clones.
        result = self.run_script("add-project", "--target", "local", "--check", "git@github.com:BigSant/Beta_Docker.git",
                                 "git@github.com:BigSant/beta.git")
        self.assertEqual(result.returncode, 0, result.stderr)
        root, ssh = self.root / "srv/projects/beta_docker", self.root / "srv/.ssh"
        uid, gid = os.getuid(), os.getgid()
        try:
            uid, gid = (int(subprocess.run(["id", flag, "setup-test-account-missing"], capture_output=True, text=True,
                                           check=True).stdout) for flag in ("-u", "-g"))
        except subprocess.CalledProcessError:
            uid = gid = 1000
        self.assertEqual(result.stdout, "\n".join((
            f"==> would create the deploy key {ssh}/github-bigsant.beta_docker (unless present) and the host alias "
            f"github.com-bigsant.beta_docker in {ssh}/config",
            f"==> would clone git@github.com-bigsant.beta_docker:BigSant/Beta_Docker.git into {root}/app",
            f"==> would create the deploy key {ssh}/github-bigsant.beta (unless present) and the host alias "
            f"github.com-bigsant.beta in {ssh}/config",
            f"==> would clone git@github.com-bigsant.beta:BigSant/beta.git into {root}/app/public",
            f"==> would write {root}/target.env:",
            "    DEPLOY_CONTEXT=default", "    DEPLOY_SSH=", f"    DEPLOY_PATH={root}", f"    APP_UID={uid}", f"    APP_GID={gid}",
            f"==> Build root: {root}",
            "    Workflows of 'beta_docker' find it themselves ($SETUP_SERVER_ROOT/projects/<repository name in lower case>).",
            "    Fill env/<stage|prod>.env.example (no secrets, no DEPLOY_*/APP_UID/APP_GID: the target is in target.env)",
            "    and add the secrets as GitHub environment secrets.", "")))
        self.assertEqual(result.stderr, "")


class AddProjectTargetTest(ScriptTest):
    """The deploy target is the server's: target.env (or target.<env>.env) in the build root, never the project's env."""

    def run_add(self, *arguments, **env):
        root_bin = self.fake_root()
        self.stub("git", 'case "$1" in\n'
                         '  clone) for last; do :; done; mkdir -p "$last/.git"; echo "$3" > "$last/.git/origin";;\n'
                         '  -C) if [ "$4" = set-url ]; then echo "$6" > "$2/.git/origin"; else cat "$2/.git/origin"; fi;;\n'
                         'esac\n')
        # As ssh does on a first contact with StrictHostKeyChecking=accept-new: the warning on stderr (FAKE_SSH_WARN_STDOUT:
        # also on stdout, as a wrapper merging the streams would), then the remote script's output from its marker on.
        self.stub("ssh", 'echo "$*" >> "$SSH_LOG"\n'
                         '[ -z "${FAKE_SSH_FAIL:-}" ] || { echo "Permission denied (publickey)." >&2; exit 255; }\n'
                         'if [ ! -e "$SSH_LOG.known" ]; then : > "$SSH_LOG.known"\n'
                         '  warning="Warning: Permanently added \'192.0.2.10\' (ED25519) to the list of known hosts."\n'
                         '  echo "$warning" >&2; [ -z "${FAKE_SSH_WARN_STDOUT:-}" ] || echo "$warning"; fi\n'
                         'case "$*" in *"echo @@setup-probe;"*) echo @@setup-probe;; esac\n'
                         'printf "${FAKE_SSH_ANSWER:-1012\\n1013\\n27.3.1\\nwritable\\n}"\n')
        self.stub("docker", 'echo "$*" >> "$DOCKER_LOG"\ncase "$1 $2" in "context inspect") [ -n "${FAKE_CONTEXT:-}" ] || exit 1;; esac\n')
        self.stub("ssh-keygen", 'echo "shop.example ssh-ed25519 AAAA"\n')
        (self.root / "srv/.ssh").mkdir(parents=True, exist_ok=True)
        (self.root / "srv/.ssh/id_ed25519.pub").write_text("ssh-ed25519 AAAAsetupkey setup@worker\n")
        self.ssh_log, self.docker_log = self.root / "ssh.calls", self.root / "docker.calls"
        return self.run_script("add-project", *arguments, PATH=f"{root_bin}:{self.bin}:{os.environ['PATH']}",
                               SETUP_SERVER_USER=getpass.getuser(), SSH_LOG=str(self.ssh_log),
                               DOCKER_LOG=str(self.docker_log), **env)

    def test_check_plans_the_local_target_and_a_remote_one(self):
        build_root = self.root / "srv/projects/alpha_shop"
        missing = self.run_script("add-project", "--check", "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(missing.returncode, 64, missing.stdout + missing.stderr)
        self.assertIn("Name the deploy target: --target local", missing.stderr)
        self.assertNotIn("would clone", missing.stdout, "nothing is planned without a target")
        local = self.run_script("add-project", "--target", "local", "--check", "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(local.returncode, 0, local.stdout + local.stderr)
        self.assertIn(f"would write {build_root}/target.env:", local.stdout)
        self.assertIn(f"DEPLOY_CONTEXT=default\n    DEPLOY_SSH=\n    DEPLOY_PATH={build_root}\n", local.stdout)
        remote = self.run_script("add-project", "--target", "local", "--check", "--target", "prod=ssh://deploy@shop.example/home/deploy/shop",
                                 "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(remote.returncode, 0, remote.stdout + remote.stderr)
        self.assertIn(f"would write {build_root}/target.prod.env:", remote.stdout)
        self.assertIn("DEPLOY_CONTEXT=setup-alpha_shop-prod\n    DEPLOY_SSH=deploy@shop.example\n"
                      "    DEPLOY_PATH=/home/deploy/shop", remote.stdout)
        demo = self.run_script("add-project", "--target", "local", "--check", "--target", "demo=ssh://deploy@demo.example/home/deploy/demo",
                              "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(demo.returncode, 0, demo.stdout + demo.stderr)
        self.assertIn(f"would write {build_root}/target.demo.env:", demo.stdout)
        self.assertIn("DEPLOY_CONTEXT=setup-alpha_shop-demo\n", demo.stdout)
        for spec in ("test=local", "test=ssh://user@vm.example/srv/tests", "test=files:local:/srv/x", "test=local:/srv/x"):
            refused = self.run_script("add-project", "--check", "--target", spec, "git@bitbucket.org:example-team/alpha_shop.git")
            self.assertEqual(refused.returncode, 64, spec)
            self.assertIn("TEST_HOSTS", refused.stderr)
        reserved = self.run_script("add-project", "--check", "--target", "local=local", "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(reserved.returncode, 64)
        self.assertIn("local is not a deploy environment", reserved.stderr)
        bad = self.run_script("add-project", "--target", "local", "--check", "--target", "ftp://x/y", "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(bad.returncode, 64)
        self.assertIn("expected local, local:/PATH or ssh://USER@HOST[:PORT]/ABSOLUTE/PATH", bad.stderr)
        self.assertFalse((self.root / "srv").exists(), "--check changes nothing")

    def test_the_local_target_is_written_once_and_kept_on_a_rerun(self):
        result = self.run_add("--target", "local", "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        target = self.root / "srv/projects/alpha_shop/target.env"
        text = target.read_text()
        self.assertIn(f"DEPLOY_PATH={self.root}/srv/projects/alpha_shop\n", text)
        self.assertIn(f"APP_UID={os.getuid()}\nAPP_GID={os.getgid()}\n", text)
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        target.write_text(text + "# edited\n")
        again = self.run_add("git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn(f"deploy target kept: {target} (change it with --target)", again.stdout)
        self.assertTrue(target.read_text().endswith("# edited\n"))

    def test_registration_for_tests_and_removal_of_an_obsolete_target(self):
        url = "git@bitbucket.org:example-team/alpha_shop.git"
        build = self.root / "srv/projects/alpha_shop"
        refused = self.run_add("--target", "prod=ssh://deploy@vm.example/srv/prod", "--target", "test=local", url)
        self.assertEqual(refused.returncode, 64)
        self.assertFalse(build.exists())
        made = self.run_add("--tests-only", url)
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.assertTrue((build / "app/.git").is_dir())
        self.assertEqual(list(build.glob("target*.env")), [])
        stale = build / "target.test.env"
        stale.write_text("DEPLOY_CONTEXT=setup-alpha_shop-test\nDEPLOY_SSH=user@vm.example\nDEPLOY_PATH=/srv/tests\n")
        self.assertEqual(self.run_add(url).returncode, 64, "the old file is no deploy target")
        self.assertEqual(self.run_add("--tests-only", url).returncode, 0)
        check = self.run_add("--check", "--remove-target", "test", "alpha_shop")
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertIn("would remove the obsolete", check.stdout)
        self.assertNotIn("deploy", check.stdout)
        self.assertTrue(stale.is_file())
        removed = self.run_add("--remove-target", "test", "alpha_shop")
        self.assertEqual(removed.returncode, 0, removed.stdout + removed.stderr)
        self.assertFalse(stale.exists(), "no shared target.env is needed")
        self.assertFalse(self.ssh_log.exists())
        self.assertFalse(self.docker_log.exists())
        self.assertEqual(self.run_add("--target", "local", url).returncode, 0)
        shared = build / "target.env"
        stale.symlink_to(shared)
        self.assertEqual(self.run_add("--remove-target", "test", "alpha_shop").returncode, 65)
        self.assertTrue(stale.is_symlink())
        self.assertTrue(shared.is_file())

    def test_the_first_contact_warning_of_ssh_is_never_read_as_the_hosts_answer(self):
        """A new host: ssh says "Permanently added … to the list of known hosts" on the first contact only. The probe reads
        the remote script's own output (from its marker), so the first run passes, not only the second."""
        url = "git@bitbucket.org:example-team/alpha_shop.git"
        for spec, answer, written in (("stage=ssh://deploy@192.0.2.10/srv/stage", "1001\n1001\n29.10.1\nwritable\n", "target.stage.env"),
                                      ("prod=files:ssh://deploy@192.0.2.11/srv/shop", "rsync\nwritable\n", "target.prod.env")):
            for stdout in ("", "1"):
                with self.subTest(spec=spec, warning_on_stdout=bool(stdout)):
                    (self.root / "ssh.calls.known").unlink(missing_ok=True)
                    (self.root / "srv/projects/alpha_shop" / written).unlink(missing_ok=True)
                    made = self.run_add("--target", spec, url, FAKE_SSH_ANSWER=answer, FAKE_SSH_WARN_STDOUT=stdout)
                    self.assertTrue((self.root / "ssh.calls.known").exists(), "it was the first contact")
                    self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
                    self.assertNotIn("Unexpected answer", made.stderr)
                    self.assertTrue((self.root / "srv/projects/alpha_shop" / written).is_file())
        self.assertIn("LogLevel=ERROR", self.ssh_log.read_text())

    def test_a_rerun_moves_an_old_bitbucket_remote_to_the_new_ssh_host(self):
        self.assertEqual(self.run_add("--target", "local", "git@bitbucket.org:example-team/alpha_shop.git").returncode, 0)
        origin = self.root / "srv/projects/alpha_shop/app/.git/origin"
        self.assertEqual(origin.read_text(), "git@ssh.bitbucket.org:example-team/alpha_shop.git\n", "cloned through the new name")
        origin.write_text("git@bitbucket.org:example-team/alpha_shop.git\n")  # a clone made before the move
        check = self.run_add("--check", "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertIn("would move", check.stdout)
        self.assertEqual(origin.read_text(), "git@bitbucket.org:example-team/alpha_shop.git\n", "--check changes nothing")
        again = self.run_add("git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(origin.read_text(), "git@ssh.bitbucket.org:example-team/alpha_shop.git\n")

    def test_a_local_directory_target_is_created_for_the_account_or_must_be_writable(self):
        place = self.root / "home/someone/projects/alpha"
        (self.root / "to-srv").symlink_to(self.root / "srv")
        check = self.run_script("add-project", "--check", "--target", f"local:{place}", "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn(f"would create {place}", check.stderr)
        self.assertIn(f"DEPLOY_CONTEXT=default\n    DEPLOY_SSH=\n    DEPLOY_PATH={place}\n", check.stdout)
        self.assertFalse(place.exists(), "--check changes nothing")
        for spec, message in ((f"local:{self.root}/srv/projects/other", "belongs to setup-server"),
                              ("local:relative/path", "expected local:/ABSOLUTE/PATH"),
                              (f"local:{place}/../x", "expected local:/ABSOLUTE/PATH"),
                              (f"local:{place}/app", f"PATH is the project root, which holds app/ and data/; give {place}"),
                              ("prod=ssh://deploy@shop.example/home/deploy/shop/app", "give /home/deploy/shop"),
                              (f"local:{self.root}/to-srv/projects/other", "belongs to setup-server (it resolves to")):
            with self.subTest(spec=spec):
                refused = self.run_script("add-project", "--check", "--target", spec, "git@bitbucket.org:example-team/alpha_shop.git")
                self.assertEqual(refused.returncode, 64, refused.stdout + refused.stderr)
                self.assertIn(message, refused.stderr)
        result = self.run_add("--target", f"prod=local:{place}", "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(place.is_dir())
        text = (self.root / "srv/projects/alpha_shop/target.prod.env").read_text()
        self.assertIn(f"DEPLOY_PATH={place}\nAPP_UID={os.getuid()}\n", text)
        if os.getuid() != 0:
            locked = self.root / "home/locked"
            locked.mkdir(parents=True)
            locked.chmod(0o555)
            self.addCleanup(locked.chmod, 0o755)
            refused = self.run_add("--target", f"local:{locked}", "git@bitbucket.org:example-team/other_shop.git")
            self.assertEqual(refused.returncode, 65, refused.stdout + refused.stderr)
            self.assertIn("--target ssh://OWNER@localhost", refused.stderr)
            self.assertIn("can reach and write", refused.stderr)
            self.assertFalse((self.root / "srv/projects/other_shop").exists(), "nothing is cloned for a refused target")

    def test_a_files_targets_path_is_the_shops_code_root_and_an_unsafe_one_is_refused(self):
        """setup 7.0.0+ copies a files target's code straight into PATH: a system or shared directory, a home directory
        itself or a PATH ending in /app is refused before anything is cloned or checked over SSH."""
        url = "git@bitbucket.org:example-team/alpha_shop.git"
        for spec, problem in (("stage=files:ssh://deploy@192.0.2.10/var/www", "is a system or shared directory"),
                              ("stage=files:ssh://deploy@192.0.2.10/home/deploy", "is a home directory itself"),
                              ("stage=files:ssh://deploy@192.0.2.10/home/deploy/shop/app", "ends in /app"),
                              ("stage=files:ssh://deploy@192.0.2.10/shop", "too close to /")):
            with self.subTest(spec=spec):
                refused = self.run_add("--target", spec, url)
                self.assertEqual(refused.returncode, 64, refused.stdout + refused.stderr)
                self.assertIn("PATH is the shop's code root", refused.stderr)
                self.assertIn(problem, refused.stderr)
                self.assertFalse((self.root / "srv/projects/alpha_shop").exists(), "nothing is cloned")
        made = self.run_add("--target", "stage=files:ssh://deploy@192.0.2.10/home/deploy/domains/stage-host.example/public_html/delta",
                            url, FAKE_SSH_ANSWER="rsync\nwritable\n")
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.assertIn("DEPLOY_PATH=/home/deploy/domains/stage-host.example/public_html/delta\n",
                      (self.root / "srv/projects/alpha_shop/target.stage.env").read_text())

    def test_stage_and_prod_get_a_directory_of_their_own_and_a_rerun_keeps_both(self):
        # One host, two project roots: a stage deploy never touches the files prod's containers mount.
        places = self.root / "runtime/alpha"
        result = self.run_add("--target", f"stage=local:{places}/stage", "--target", f"prod=local:{places}/prod",
                              "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        build_root = self.root / "srv/projects/alpha_shop"
        for environment in ("stage", "prod"):
            self.assertIn(f"DEPLOY_PATH={places}/{environment}\n", (build_root / f"target.{environment}.env").read_text())
            self.assertTrue((places / environment).is_dir())
        self.assertFalse((build_root / "target.env").exists())
        again = self.run_add("git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn(f"deploy target kept: {build_root}/target.prod.env {build_root}/target.stage.env", again.stdout)

    def test_a_remote_target_needs_the_key_then_gets_a_context_and_the_users_ids(self):
        arguments = ("--target", "prod=ssh://deploy@shop.example/home/deploy/shop", "git@bitbucket.org:example-team/beta_docker.git")
        refused = self.run_add(*arguments, FAKE_SSH_FAIL="1")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("cannot log in to deploy@shop.example without a password", refused.stderr)
        self.assertIn("ssh-ed25519 AAAAsetupkey setup@worker", refused.stderr)
        target = self.root / "srv/projects/beta_docker/target.prod.env"
        self.assertFalse(target.exists())
        self.assertFalse(target.parent.exists(), "nothing is cloned before the target answers")
        result = self.run_add(*arguments)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("BatchMode=yes", self.ssh_log.read_text())
        self.assertIn("context create setup-beta_docker-prod --docker host=ssh://deploy@shop.example",
                      self.docker_log.read_text())
        text = target.read_text()
        for line in ("DEPLOY_CONTEXT=setup-beta_docker-prod", "DEPLOY_SSH=deploy@shop.example",
                     "DEPLOY_PATH=/home/deploy/shop", "APP_UID=1012", "APP_GID=1013"):
            self.assertIn(line + "\n", text)

    def test_another_ssh_port_goes_through_a_host_alias(self):
        config = self.root / "srv/.ssh/config"
        repository = "git@bitbucket.org:example-team/beta_docker.git"
        check = self.run_script("add-project", "--check", "--target", "prod=ssh://deploy@192.0.2.10:2022/home/deploy/shop", repository)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn(f"would add the host alias 192.0.2.10-port2022 (192.0.2.10, port 2022) to {config}", check.stderr)
        self.assertIn("    DEPLOY_SSH=deploy@192.0.2.10-port2022\n", check.stdout)
        self.assertFalse(config.exists(), "--check changes nothing")
        for spec in ("prod=ssh://deploy@192.0.2.10:2022/home/deploy/shop", "stage=files:ssh://deploy@192.0.2.10:2022/home/deploy/www"):
            with self.subTest(spec=spec):
                answer = {"FAKE_SSH_ANSWER": "rsync\\nwritable\\n"} if "files:" in spec else {}
                result = self.run_add("--target", spec, repository, **answer)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("deploy@192.0.2.10-port2022 echo @@setup-probe;", self.ssh_log.read_text().splitlines()[-1])
        self.assertIn("DEPLOY_SSH=deploy@192.0.2.10-port2022\n", (self.root / "srv/projects/beta_docker/target.prod.env").read_text())
        self.assertIn("context create setup-beta_docker-prod --docker host=ssh://deploy@192.0.2.10-port2022",
                      self.docker_log.read_text())
        self.assertEqual(config.read_text().count("Host 192.0.2.10-port2022\n"), 1, "the alias is added once")
        # Real ssh (and so Docker, rsync and the deploy, which run it as the account) reaches the port through the alias.
        resolved = subprocess.run(["ssh", "-G", "-F", str(config), "192.0.2.10-port2022"],
                                  capture_output=True, text=True, check=True).stdout.splitlines()
        for line in ("hostname 192.0.2.10", "port 2022"):
            self.assertIn(line, resolved)
        plain = self.run_add("--target", "prod=ssh://deploy@shop.example:22/home/deploy/shop", repository)
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)
        self.assertIn("DEPLOY_SSH=deploy@shop.example\n", (self.root / "srv/projects/beta_docker/target.prod.env").read_text())
        self.assertNotIn("shop.example", config.read_text(), "port 22 needs no alias")
        for spec in ("ssh://deploy@192.0.2.10:70000/home/deploy/shop", "ssh://deploy@192.0.2.10:0/home/deploy/shop",
                     "files:ssh://deploy@192.0.2.10:/home/deploy/www"):
            with self.subTest(spec=spec):
                refused = self.run_script("add-project", "--check", "--target", spec, repository)
                self.assertEqual(refused.returncode, 64, refused.stdout + refused.stderr)
                self.assertIn("USER@HOST[:PORT]/ABSOLUTE/PATH", refused.stderr)

    def test_check_plans_a_files_only_target_without_docker(self):
        build_root = self.root / "srv/projects/alpha_shop"
        self.stub("rsync", "exit 0\n")
        place = self.root / "www/alpha-demo"
        check = self.run_script("add-project", "--check", "--target", "stage=local",
                                "--target", "prod=files:ssh://deploy@client.example/var/www/shop",
                                "--target", f"demo=files:local:{place}", "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn(f"==> would write {build_root}/target.prod.env:\n    DEPLOY_MODE=files\n"
                      "    DEPLOY_SSH=deploy@client.example\n    DEPLOY_PATH=/var/www/shop\n==> would write", check.stdout)
        self.assertIn(f"==> would write {build_root}/target.demo.env:\n    DEPLOY_MODE=files\n    DEPLOY_PATH={place}\n==> Build root",
                      check.stdout)
        self.assertIn("would check over SSH as deploy on client.example: /var/www/shop exists (or is created) and is writable, "
                      "rsync is installed", check.stderr)
        self.assertIn(f"would create {place}", check.stderr)
        self.assertIn("DEPLOY_CONTEXT=default", check.stdout, "stage stays a Docker target")
        self.assertFalse((self.root / "srv").exists() or place.exists(), "--check changes nothing")
        for spec, message in (("files:local", "expected files:local:/PATH or files:ssh://USER@HOST[:PORT]/ABSOLUTE/PATH"),
                              ("files:ftp://x/y", "expected files:local:/PATH or files:ssh://"),
                              ("files:ssh://deploy@client.example/var/www/shop/app", "/var/www/shop/app ends in /app"),
                              (f"files:local:{self.root}/srv/projects/other", "belongs to setup-server"),
                              (f"files:local:{build_root}", "the build root itself"),
                              ("ftp://x/y", "(files:local:/PATH or files:ssh://… for files only)")):
            with self.subTest(spec=spec):
                refused = self.run_script("add-project", "--check", "--target", spec, "git@bitbucket.org:example-team/alpha_shop.git")
                self.assertEqual(refused.returncode, 64, refused.stdout + refused.stderr)
                self.assertIn(message, refused.stderr)

    def test_a_files_target_needs_ssh_rsync_and_a_writable_path_and_no_docker(self):
        arguments = ("--target", "prod=files:ssh://deploy@client.example/var/www/shop", "git@bitbucket.org:example-team/beta_docker.git")
        target = self.root / "srv/projects/beta_docker/target.prod.env"
        for answer, message in ((None, "cannot log in to deploy@client.example without a password"),
                                ("no-rsync\\nwritable\\n", "rsync is not installed for deploy"),
                                ("rsync\\nnot-writable\\n", "/var/www/shop is not writable for deploy"),
                                ("rsync\\nnot-creatable\\n", "/var/www/shop is missing and deploy cannot create it"),
                                ("1012\\n1013\\n", "Unexpected answer")):
            with self.subTest(answer=answer):
                refused = self.run_add(*arguments, **({"FAKE_SSH_FAIL": "1"} if answer is None else {"FAKE_SSH_ANSWER": answer}))
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertIn(message, refused.stderr)
                self.assertFalse(target.parent.exists(), "nothing is cloned before the target answers")
        result = self.run_add(*arguments, FAKE_SSH_ANSWER="rsync\\ncreated\\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("created /var/www/shop on deploy@client.example", result.stderr)
        self.assertEqual(target.read_text(), "# bin/add-project: where prod of beta_docker deploys (setup-server; not secret, not in git).\n"
                                             "DEPLOY_MODE=files\nDEPLOY_SSH=deploy@client.example\nDEPLOY_PATH=/var/www/shop\n")
        calls = self.ssh_log.read_text().splitlines()[-1]
        self.assertIn("BatchMode=yes", calls)
        self.assertIn("command -v rsync", calls)
        self.assertNotIn("docker", calls, "no Docker on a files target")
        self.assertNotIn("context create", self.docker_log.read_text() if self.docker_log.exists() else "")

    def test_a_local_files_target_is_a_directory_of_the_account(self):
        self.stub("rsync", "exit 0\n")
        place = self.root / "www/alpha"
        result = self.run_add("--target", f"files:local:{place}", "git@bitbucket.org:example-team/alpha_shop.git")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(place.is_dir())
        self.assertEqual((self.root / "srv/projects/alpha_shop/target.env").read_text().splitlines()[1:],
                         ["DEPLOY_MODE=files", f"DEPLOY_PATH={place}"])
        self.assertFalse(self.ssh_log.exists(), "no SSH for this host")

    def test_switching_a_target_to_files_removes_its_docker_context_and_back_to_docker_works(self):
        docker = ("--target", "prod=ssh://deploy@shop.example/home/deploy/shop", "git@bitbucket.org:example-team/beta_docker.git")
        files = ("--target", "prod=files:ssh://deploy@shop.example/home/deploy/shop", "git@bitbucket.org:example-team/beta_docker.git")
        target = self.root / "srv/projects/beta_docker/target.prod.env"
        self.assertEqual(self.run_add(*docker).returncode, 0)
        self.assertIn("DEPLOY_CONTEXT=setup-beta_docker-prod\n", target.read_text())
        check = self.run_add("--check", *files, FAKE_CONTEXT="1")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("would remove the Docker context setup-beta_docker-prod (the target is files only now)", check.stdout)
        self.assertNotIn("context rm", self.docker_log.read_text(), "--check changes nothing")
        moved = self.run_add(*files, FAKE_CONTEXT="1", FAKE_SSH_ANSWER="rsync\\nwritable\\n")
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertIn("context rm -f setup-beta_docker-prod", self.docker_log.read_text())
        self.assertIn("removed the Docker context setup-beta_docker-prod", moved.stdout)
        text = target.read_text()
        self.assertIn("DEPLOY_MODE=files\n", text)
        self.assertNotIn("DEPLOY_CONTEXT", text)
        self.assertNotIn("APP_UID", text)
        back = self.run_add(*docker)
        self.assertEqual(back.returncode, 0, back.stdout + back.stderr)
        text = target.read_text()
        self.assertNotIn("DEPLOY_MODE", text)
        for line in ("DEPLOY_CONTEXT=setup-beta_docker-prod", "APP_UID=1012", "APP_GID=1013"):
            self.assertIn(line + "\n", text)
        self.assertEqual(self.docker_log.read_text().count("context create setup-beta_docker-prod"), 2)

    def registered(self, name, *environments, shared=True):
        """A build root with target files as add-project writes them: target.env (local) and remote target.<env>.env."""
        build_root = self.root / "srv/projects" / name
        build_root.mkdir(parents=True)
        if shared:
            (build_root / "target.env").write_text(f"# bin/add-project\nDEPLOY_CONTEXT=default\nDEPLOY_SSH=\n"
                                                   f"DEPLOY_PATH={build_root}\nAPP_UID=1000\nAPP_GID=1000\n")
        for environment in environments:
            (build_root / f"target.{environment}.env").write_text(
                f"# bin/add-project\nDEPLOY_CONTEXT=setup-{name}-{environment}\nDEPLOY_SSH=deploy@{environment}.example\n"
                f"DEPLOY_PATH=/home/deploy/{environment}\nAPP_UID=1012\nAPP_GID=1013\n")
        return build_root

    def test_remove_target_checks_then_removes_an_environments_own_target(self):
        build_root = self.registered("shop", "demo")
        own, shared = build_root / "target.demo.env", build_root / "target.env"
        check = self.run_add("--check", "--remove-target", "demo", "--name", "shop", FAKE_CONTEXT="1")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn(f"==> would remove the deploy target of demo: {own}\n    DEPLOY_CONTEXT=setup-shop-demo\n"
                      "    DEPLOY_SSH=deploy@demo.example\n    DEPLOY_PATH=/home/deploy/demo\n", check.stdout)
        self.assertIn("would remove the Docker context setup-shop-demo", check.stdout)
        self.assertIn(f"==> demo would then deploy to the shared {shared}:\n    DEPLOY_CONTEXT=default\n", check.stdout)
        self.assertTrue(own.exists(), "--check changes nothing")
        self.assertNotIn("context rm", self.docker_log.read_text())
        if os.getuid() != 0:
            self.assertEqual(self.run_script("add-project", "--remove-target", "demo", "shop").returncode, 77, "a change needs root")
        removed = self.run_add("--remove-target", "demo", "shop", FAKE_CONTEXT="1")
        self.assertEqual(removed.returncode, 0, removed.stdout + removed.stderr)
        self.assertFalse(own.exists())
        self.assertTrue(shared.exists(), "the shared target stays")
        self.assertIn(f"==> removed the deploy target of demo: {own}\n    DEPLOY_CONTEXT=setup-shop-demo\n", removed.stdout)
        self.assertIn("context rm -f setup-shop-demo", self.docker_log.read_text())
        self.assertIn(f"==> demo now deploys to the shared {shared}:", removed.stdout)
        again = self.run_add("--remove-target", "demo", "shop")
        self.assertEqual(again.returncode, 65, again.stdout + again.stderr)
        self.assertIn(f"demo has no target of its own ({own}): it deploys to the shared {shared}", again.stderr)

    def test_remove_target_refuses_what_it_cannot_remove_safely(self):
        shop = self.registered("shop", "demo")
        split = self.registered("split", "stage", "prod", shared=False)
        outside = self.root / "elsewhere.env"
        outside.write_text("DEPLOY_PATH=/elsewhere\n")
        (self.registered("linked") / "target.demo.env").symlink_to(outside)
        (self.root / "srv/projects/alias").symlink_to(shop)
        for arguments, code, message in (
                (("--remove-target", "demo", "--name", "nosuch"), 65, "No build root"),
                (("--remove-target", "demo", "alias"), 65, "No build root"),
                (("--remove-target", "prod", "shop"), 65, "prod has no target of its own"),
                (("--remove-target", "prod", "split"), 65, "prod would have no target (there is no shared"),
                (("--remove-target", "demo", "linked"), 65, "is a symlink; not removed"),
                (("--remove-target", "demo", "--target", "local", "shop"), 64, "not with --target, --shared-key or --monorepo"),
                (("--remove-target", "demo", "--monorepo", "shop"), 64, "not with --target"),
                (("--remove-target", "demo", "shop", "git@bitbucket.org:example-team/shop.git"), 64, "no repository URL"),
                (("--remove-target", "demo", "git@bitbucket.org:example-team/shop.git"), 64, "no repository URL"),
                (("--remove-target", "demo"), 64, "give the project's NAME"),
                (("--remove-target", "demo", "--name", "shop", "other"), 64, "differ"),
                (("--remove-target", "test", "shop"), 65, "test has no target of its own"),
                (("--remove-target", "local", "shop"), 64, "local is not a deploy environment"),
                (("--remove-target", "DEMO", "shop"), 64, "ENV is stage, prod or an extra environment")):
            for check in (("--check",), ()):
                with self.subTest(arguments=arguments, check=check):
                    refused = self.run_add(*check, *arguments)
                    self.assertEqual(refused.returncode, code, refused.stdout + refused.stderr)
                    self.assertIn(message, refused.stderr)
        self.assertTrue((shop / "target.demo.env").is_file())
        self.assertTrue((split / "target.prod.env").is_file())
        self.assertTrue((self.root / "srv/projects/linked/target.demo.env").is_symlink())
        self.assertTrue(outside.exists())



class AddProjectDeployBranchTest(ScriptTest):
    """add-project --deploy-branch: the environment clone's origin/HEAD (the deploy branch) moves to a branch origin has,
    fetched first as the build root's account, never while a deploy of the project holds its lock."""

    def setUp(self):
        super().setUp()
        self.root_bin = self.fake_root()
        git = lambda *arguments: subprocess.run(["git", *arguments], env=GIT_ENV, check=True, capture_output=True, text=True)
        self.git = git
        work, self.remote = self.root / "work", self.root / "gamma.git"
        git("init", "-q", "-b", "master", str(work))
        (work / "Makefile").write_text("all:\n")
        git("-C", str(work), "add", "Makefile")
        git("-C", str(work), "commit", "-q", "-m", "first")
        git("-C", str(work), "branch", "feature/docker-environment")
        git("clone", "-q", "--bare", str(work), str(self.remote))
        self.work = work
        self.app = self.root / "srv/projects/gamma/app"
        git("clone", "-q", str(self.remote), str(self.app))
        git("-C", str(self.app), "remote", "set-head", "origin", "feature/docker-environment")

    def run_add(self, *arguments, **env):
        return self.run_script("add-project", *arguments, PATH=f"{self.root_bin}:{self.bin}:{os.environ['PATH']}",
                               SETUP_SERVER_USER=getpass.getuser(), GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                               **env)

    def head(self):
        return self.git("-C", str(self.app), "symbolic-ref", "refs/remotes/origin/HEAD").stdout.strip()

    def test_check_shows_the_move_and_the_run_makes_it_after_a_fetch(self):
        check = self.run_add("--check", "--deploy-branch", "master", "--name", "gamma")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("==> would move the deploy branch of gamma (origin/HEAD) from feature/docker-environment to master",
                      check.stdout)
        self.assertEqual(self.head(), "refs/remotes/origin/feature/docker-environment", "--check changes nothing")
        if os.getuid() != 0:
            self.assertEqual(self.run_script("add-project", "--deploy-branch", "master", "gamma").returncode, 77,
                             "a change needs root")
        moved = self.run_add("--deploy-branch", "master", "gamma")
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(self.head(), "refs/remotes/origin/master")
        self.assertRegex(moved.stdout, r"==> the deploy branch of gamma \(origin/HEAD\) is master at [0-9a-f]{7,} "
                                       r"\(it was feature/docker-environment\)")
        self.assertIn(f"-u {getpass.getuser()} -H git -C {self.app} remote set-head origin master",
                      self.sudo_log.read_text(), "as the build root's account")
        again = self.run_add("--check", "--deploy-branch", "master", "gamma")
        self.assertIn("is master already", again.stdout)
        # A branch made on origin after the clone: fetched before origin/HEAD points at it.
        self.git("-C", str(self.work), "branch", "release/next")
        self.git("-C", str(self.work), "push", "-q", str(self.remote), "release/next")
        made = self.run_add("--deploy-branch", "release/next", "--name", "gamma")
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.assertEqual(self.head(), "refs/remotes/origin/release/next")

    def test_a_monorepo_build_root_is_its_own_clone(self):
        shutil.rmtree(self.app.parent)
        self.git("clone", "-q", str(self.remote), str(self.app.parent))
        moved = self.run_add("--deploy-branch", "feature/docker-environment", "gamma")
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(self.git("-C", str(self.app.parent), "symbolic-ref", "refs/remotes/origin/HEAD").stdout.strip(),
                         "refs/remotes/origin/feature/docker-environment")

    def test_it_refuses_a_branch_origin_lacks_and_what_is_no_branch(self):
        for arguments, code, message in (
                (("--deploy-branch", "nosuch", "gamma"), 65, "origin of gamma has no branch nosuch (its branches: "),
                (("--deploy-branch", "origin/master", "gamma"), 64, "not origin/master"),
                (("--deploy-branch", "refs/heads/master", "gamma"), 64, "not origin/master"),
                (("--deploy-branch", "a..b", "gamma"), 64, "not a branch name"),
                (("--deploy-branch", "-x", "gamma"), 64, "not a branch name"),
                (("--deploy-branch", "master"), 64, "give the project's NAME"),
                (("--deploy-branch", "master", "--name", "nosuch"), 65, "No build root"),
                (("--deploy-branch", "master", "gamma", "git@bitbucket.org:example-team/gamma.git"), 64, "no repository URL"),
                (("--deploy-branch", "master", "--target", "local", "gamma"), 64, "moves the deploy branch only"),
                (("--deploy-branch", "master", "--remove-target", "demo", "gamma"), 64, "moves the deploy branch only")):
            for check in (("--check",), ()):
                with self.subTest(arguments=arguments, check=check):
                    refused = self.run_add(*check, *arguments)
                    self.assertEqual(refused.returncode, code, refused.stdout + refused.stderr)
                    self.assertIn(message, refused.stderr)
        self.assertEqual(self.head(), "refs/remotes/origin/feature/docker-environment")

    def test_it_waits_while_a_deploy_holds_the_lock(self):
        lock = self.app / ".generated/release/stage/deploy.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("")
        details = lock.stat()
        locks = self.root / "proc/locks"
        locks.write_text(f"1: FLOCK  ADVISORY  WRITE 1234 {os.major(details.st_dev):02x}:{os.minor(details.st_dev):02x}:"
                         f"{details.st_ino} 0 EOF\n")
        for check in (("--check",), ()):
            with self.subTest(check=check):
                busy = self.run_add(*check, "--deploy-branch", "master", "gamma")
                self.assertEqual(busy.returncode, 75, busy.stdout + busy.stderr)
                self.assertIn("A deploy of gamma is running", busy.stderr)
        self.assertEqual(self.head(), "refs/remotes/origin/feature/docker-environment")
        locks.unlink()  # cannot be told: as if a deploy ran
        self.assertEqual(self.run_add("--deploy-branch", "master", "gamma").returncode, 75)
        locks.write_text("1: FLOCK  ADVISORY  WRITE 1234 00:01:1 0 EOF\n")  # another file's lock
        moved = self.run_add("--deploy-branch", "master", "gamma")
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertEqual(self.head(), "refs/remotes/origin/master")

class PipelineMakesTest(unittest.TestCase):
    def test_the_scripts_that_wait_for_a_pipeline_step_tell_it_the_same_way(self):
        pattern = re.compile(r"^# The account's make processes.*?^}\n", re.M | re.S)
        copies = {name: pattern.findall((ROOT / "bin" / name).read_text()) for name in ("update", "update-setup", "server-unit")}
        self.assertTrue(all(len(found) == 1 for found in copies.values()), copies)
        self.assertEqual(len({found[0] for found in copies.values()}), 1, "account_makes drifted apart")

    def test_both_setup_updates_hold_and_drain_the_test_sessions_alike(self):
        pattern = re.compile(r"^# --- Test-session work while setup moves.*?^# --- end of the test-session work\n", re.M | re.S)
        copies = {name: pattern.findall((ROOT / "bin" / name).read_text()) for name in ("update", "update-setup")}
        self.assertTrue(all(len(found) == 1 for found in copies.values()), copies)
        self.assertEqual(copies["update"], copies["update-setup"], "the hold and drain drifted apart")
        # bin/test-session reads the file they write, where they write it.
        self.assertIn("UPDATE_HOLD = RUNS / '.setup-update-hold.json'", (ROOT / "bin/test-session").read_text())
        self.assertIn("HOLD_NAME=.setup-update-hold.json", copies["update"][0])


class UpdateSetupTest(ScriptTest):
    """bin/update-setup: the shared setup checkout to a release tag, as the setup account, without a password."""

    def setUp(self):
        super().setUp()
        self.root_bin = self.fake_root()
        self.stub("pgrep", 'echo ${FAKE_MAKE:-}\n')
        work, remote = self.root / "setup-work", self.root / "setup.git"
        git = lambda *arguments: subprocess.run(["git", *arguments], env=GIT_ENV, check=True, capture_output=True, text=True)
        git("init", "-q", "-b", "master", str(work))
        git("init", "-q", "--bare", str(remote))
        git("-C", str(work), "remote", "add", "origin", str(remote))
        self.setup = self.root / "srv/setup"
        for index, version in enumerate(("2.4.0", "2.6.0", "2.7.0", "3.0.0")):
            (work / "VERSION").write_text(version + "\n")
            git("-C", str(work), "add", "-A")
            git("-C", str(work), "commit", "-q", "-m", f"Release {version}")
            git("-C", str(work), "tag", f"v{version}")
            git("-C", str(work), "push", "-q", "--tags", "origin", "master")
            if index == 0:
                git("clone", "-q", str(remote), str(self.setup))
                git("-C", str(self.setup), "checkout", "-q", "--detach", "v2.4.0")

    def update(self, *arguments, **env):
        return self.run_script("update-setup", *arguments, PATH=f"{self.root_bin}:{self.bin}:{os.environ['PATH']}",
                               SETUP_SERVER_USER=getpass.getuser(), **env)

    def version(self):
        return (self.setup / "VERSION").read_text().strip()

    def test_check_shows_the_newest_release_of_the_major_and_changes_nothing(self):
        result = self.update("--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("==> setup 2.4.0 (v2.4.0) -> v2.7.0", result.stdout)
        self.assertIn("+ ", result.stdout)
        self.assertEqual(self.version(), "2.4.0")

    def test_it_moves_to_the_newest_or_the_given_release_and_says_so(self):
        newest = self.update()
        self.assertEqual(newest.returncode, 0, newest.stdout + newest.stderr)
        self.assertIn("==> setup at v2.7.0 (2.7.0)", newest.stdout)
        self.assertEqual(self.version(), "2.7.0")
        self.assertIn("Nothing to do", self.update().stdout)
        major = self.update("v3.0.0")
        self.assertEqual(major.returncode, 0, major.stdout + major.stderr)
        self.assertIn("new MAJOR version", major.stdout)
        self.assertEqual(self.version(), "3.0.0")

    def test_only_release_tags_a_clean_checkout_and_no_running_pipeline(self):
        self.assertEqual(self.update("master").returncode, 64)
        self.assertEqual(self.update("v2.7").returncode, 64)
        unknown = self.update("v2.9.9")
        self.assertEqual(unknown.returncode, 65)
        self.assertIn("Unknown setup release v2.9.9", unknown.stderr)
        busy = self.update(FAKE_MAKE="777")
        self.assertEqual(busy.returncode, 75)
        self.assertIn("pipeline step", busy.stderr)
        self.assertNotIn("778", busy.stderr)
        # A project's cron job runs make under the same UID, in its container: no step.
        moved = self.update(FAKE_MAKE="778")
        self.assertEqual(moved.returncode, 0, moved.stderr)
        self.assertIn("setup at v2.7.0", moved.stdout)
        (self.setup / "VERSION").write_text("edited\n")
        dirty = self.update()
        self.assertEqual(dirty.returncode, 65)
        self.assertIn("local changes", dirty.stderr)


    def test_test_session_makes_are_waited_for_with_new_work_held(self):
        # The test sessions' work lives in TEST_WORK_DIRECTORY here: the hold goes where bin/test-session reads it.
        work = self.root / "work"
        (work / "test-sessions").mkdir(parents=True)
        config = Path(os.environ["SETUP_SERVER_CONFIG"])
        config.mkdir(parents=True, exist_ok=True)
        (config / "test-sessions.env").write_text(f"TEST_WORK_DIRECTORY={work}\n")
        hold = work / "test-runs/.setup-update-hold.json"
        check = self.update("--check", FAKE_MAKE="779")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("note: 1 test-session make(s) running; a switch waits for them (new runs are held meanwhile)", check.stdout)
        busy = self.update(FAKE_MAKE="777 779")
        self.assertEqual(busy.returncode, 75, busy.stdout + busy.stderr)
        self.assertIn("A pipeline step of", busy.stderr)
        self.assertFalse(hold.exists())
        late = self.update(FAKE_MAKE="779", SETUP_SERVER_UPDATE_DRAIN_SECONDS="1", SETUP_SERVER_UPDATE_DRAIN_PAUSE="0.2")
        self.assertEqual(late.returncode, 75, late.stdout + late.stderr)
        self.assertIn(f"Holding new test-session work ({hold})", late.stdout)
        self.assertIn("Test-session make(s) still running after 1 s (PIDs 779): setup was not changed", late.stderr)
        self.assertFalse(hold.exists(), "the held runs start again")
        self.assertEqual(self.version(), "2.4.0")
        makes = self.root / "makes"
        makes.write_text("779\n")
        self.stub("pgrep", f"cat {makes}\n")
        process = self.start_script("update-setup", PATH=f"{self.root_bin}:{self.bin}:{os.environ['PATH']}",
                                    SETUP_SERVER_USER=getpass.getuser(), SETUP_SERVER_UPDATE_DRAIN_PAUSE="0.1")
        self.wait_for(hold.exists, "the hold")
        self.assertTrue(json.loads(hold.read_text())["by"].startswith("bin/update-setup by "))
        time.sleep(0.5)
        self.assertIsNone(process.poll(), "it waits for the test session's make")
        self.assertEqual(self.version(), "2.4.0")
        makes.write_text("")
        output, errors = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertIn("Waiting for 1 test-session make(s) to finish (PIDs 779) before switching setup", output)
        self.assertEqual(self.version(), "2.7.0")
        self.assertFalse(hold.exists())

    # Never back, nor to a release without a capability a live test session was built with, unless --allow-downgrade
    # (the Update page's explicit confirmation).
    def release(self, version, capabilities):
        work = self.root / "setup-work"
        git = lambda *arguments: subprocess.run(["git", "-C", str(work), *arguments], env=GIT_ENV, check=True,
                                                capture_output=True, text=True).stdout.strip()
        (work / "VERSION").write_text(version + "\n")
        (work / "docker").mkdir(exist_ok=True)
        (work / "docker/project.mk").write_text(f".PHONY: x\nSETUP_CAPABILITIES := {capabilities}\nsetup-capabilities:\n")
        git("add", "-A")
        git("commit", "-q", "-m", f"Release {version}")
        git("tag", f"v{version}")
        git("push", "-q", "--tags", "origin", "master")
        return git("rev-parse", "HEAD")

    def test_an_older_release_is_refused_unless_allowed(self):
        self.assertEqual(self.update("v2.7.0").returncode, 0)
        back = self.update("v2.6.0")
        self.assertEqual(back.returncode, 65, back.stdout + back.stderr)
        self.assertIn("downgrade: v2.6.0 is not a descendant of the checkout (v2.7.0): it moves setup 1 commits back", back.stdout)
        self.assertIn("--allow-downgrade", back.stderr)
        self.assertEqual(self.version(), "2.7.0")
        self.assertEqual(self.update("--check", "v2.6.0").returncode, 65, "the check refuses it too (the preview has no Run)")
        allowed = self.update("--allow-downgrade", "v2.6.0")
        self.assertEqual(allowed.returncode, 0, allowed.stdout + allowed.stderr)
        self.assertIn("--allow-downgrade: going ahead", allowed.stdout)
        self.assertEqual(self.version(), "2.6.0")

    def test_a_release_without_a_live_sessions_capability_is_refused(self):
        built = self.release("3.1.0", "test-session-v7 session-autotest-v1")
        self.release("3.2.0", "test-session-v7")
        self.assertEqual(self.update("v3.1.0").returncode, 0)
        sessions = self.root / "srv/test-sessions"
        for project, status in (("alpha", "ready"), ("beta", "expired")):
            (sessions / project).mkdir(parents=True)
            (sessions / project / "session.json").write_text(json.dumps(
                {"id": f"ts-00000000000{len(project)}", "project": project, "status": status, "setup": {"commit": built}}))
        lost = self.update("--check", "v3.2.0")
        self.assertEqual(lost.returncode, 65, lost.stdout + lost.stderr)
        self.assertIn("v3.2.0 lacks session-autotest-v1, which the live test session ts-000000000005 (alpha) was built with",
                      lost.stdout)
        self.assertNotIn("beta", lost.stdout, "an ended session needs nothing")
        # Live session blocks even with --allow-downgrade until --force is passed.
        active = self.update("--allow-downgrade", "v3.2.0")
        self.assertEqual(active.returncode, 65, active.stdout + active.stderr)
        self.assertIn("ts-000000000005 (alpha, ready)", active.stdout + active.stderr)
        self.assertIn("--force", active.stderr)
        self.assertEqual(self.update("--allow-downgrade", "--force", "v3.2.0").returncode, 0)
        (sessions / "alpha/session.json").write_text(json.dumps({"id": "ts-000000000005", "status": "expired"}))
        self.assertEqual(self.update("v3.2.0").returncode, 0, "nothing")


class AddGitHubProjectTest(ScriptTest):
    """add-project with GitHub repositories: a deploy key and host alias per repository (GitHub refuses one
    deploy key on several repositories), or the account's key with --shared-key."""

    def test_check_plans_a_deploy_key_and_alias_per_repository(self):
        result = self.run_script("add-project", "--target", "local", "--check", "git@github.com:BigSant/Beta_Docker.git",
                                 "ssh://git@github.com/BigSant/beta.git")
        self.assertEqual(result.returncode, 0, result.stderr)
        ssh = self.root / "srv/.ssh"
        self.assertIn(f"would create the deploy key {ssh}/github-bigsant.beta_docker (unless present) and the host "
                      f"alias github.com-bigsant.beta_docker in {ssh}/config", result.stdout)
        self.assertIn("would clone git@github.com-bigsant.beta_docker:BigSant/Beta_Docker.git into "
                      f"{self.root}/srv/projects/beta_docker/app", result.stdout)
        self.assertIn("would clone git@github.com-bigsant.beta:BigSant/beta.git into "
                      f"{self.root}/srv/projects/beta_docker/app/public", result.stdout)
        self.assertIn("Workflows of 'beta_docker' find it themselves", result.stdout)
        self.assertIn("GitHub environment secrets", result.stdout)
        self.assertFalse((self.root / "srv").exists(), "--check changes nothing")

    def test_a_shared_key_clones_the_url_as_given(self):
        result = self.run_script("add-project", "--target", "local", "--check", "--shared-key", "git@github.com:BigSant/alpha_shop.git")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would clone git@github.com:BigSant/alpha_shop.git into", result.stdout)
        self.assertNotIn("deploy key", result.stdout)

    def test_the_key_waits_for_github_and_the_alias_reaches_github_with_only_that_key(self):
        root_bin = self.fake_root()
        # git: ls-remote reads only with FAKE_ACCESS; clone records its URL as origin.
        self.stub("git", 'case "$1" in\n'
                         '  ls-remote) echo "$*" >> "$GIT_LOG"; [ -n "${FAKE_ACCESS:-}" ];;\n'
                         '  clone) for last; do :; done; mkdir -p "$last/.git"; echo "$3" > "$last/.git/origin"; echo "$*" >> "$GIT_LOG";;\n'
                         '  -C) cat "$2/.git/origin";;\n'
                         'esac\n')
        git_log = self.root / "git.calls"
        run = lambda **env: self.run_script("add-project", "--target", "local", "git@github.com:BigSant/Beta_Docker.git",
                                            PATH=f"{root_bin}:{self.bin}:{os.environ['PATH']}",
                                            SETUP_SERVER_USER=getpass.getuser(), GIT_LOG=str(git_log), **env)
        waiting = run()
        self.assertEqual(waiting.returncode, 1, waiting.stdout + waiting.stderr)
        key = self.root / "srv/.ssh/github-bigsant.beta_docker"
        self.assertIn("https://github.com/BigSant/Beta_Docker/settings/keys", waiting.stdout)
        self.assertIn(key.with_name(key.name + ".pub").read_text().strip(), waiting.stdout)
        self.assertNotIn("clone", git_log.read_text())
        public = key.with_name(key.name + ".pub").read_text()
        config = self.root / "srv/.ssh/config"
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)

        cloned = run(FAKE_ACCESS="1")
        self.assertEqual(cloned.returncode, 0, cloned.stdout + cloned.stderr)
        self.assertIn("clone -q git@github.com-bigsant.beta_docker:BigSant/Beta_Docker.git", git_log.read_text())
        self.assertEqual(key.with_name(key.name + ".pub").read_text(), public, "the key is made once")
        self.assertEqual(config.read_text().count("Host github.com-bigsant.beta_docker"), 1, "the alias is added once")
        again = run(FAKE_ACCESS="1")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("app: present", again.stdout)
        # Real ssh resolves the alias to github.com with only this key (the host key of github.com is checked).
        resolved = subprocess.run(["ssh", "-G", "-F", str(config), "github.com-bigsant.beta_docker"],
                                  capture_output=True, text=True, check=True).stdout.splitlines()
        for line in ("hostname github.com", "user git", f"identityfile {key}", "identitiesonly yes"):
            self.assertIn(line, resolved)


class AddMonorepoProjectTest(ScriptTest):
    """add-project --monorepo: one repository holds app/ (the environment) and app/public/ (the code), as
    BigSant/gamma.example does. It is cloned as the build root itself, and stage and prod each get a target of their own."""

    URL = "git@github.com:BigSant/gamma.example.git"

    def setUp(self):
        super().setUp()
        self.build_root = self.root / "srv/projects/gamma"
        self.places = self.root / "runtime/gamma"
        self.targets = ("--target", f"stage=local:{self.places}/stage", "--target", f"prod=local:{self.places}/prod")
        empty = self.root / "gitconfig"
        empty.write_text("")
        self.remote = self.root / "remote"
        self.git_env = {"GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_COUNT": "2",
                        "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "Test",
                        "GIT_CONFIG_KEY_1": "user.email", "GIT_CONFIG_VALUE_1": "test@example.invalid"}
        # Real git, except that the deploy key's host alias reads a local bare repository instead of github.com
        # (the clone keeps the alias URL as its origin, as a real one does).
        self.stub("git", f'real={shutil.which("git")}\n'
                         'case "$1" in clone|ls-remote) ;; *) exec "$real" "$@";; esac\n'
                         'command=$1 given=\n'
                         'for argument; do shift\n'
                         '    case "$argument" in git@github.com-bigsant.gamma.example:BigSant/*)\n'
                         '        given=$argument argument=$REMOTE/${argument#*:BigSant/};; esac\n'
                         '    set -- "$@" "$argument"\n'
                         'done\n'
                         '"$real" "$@" || exit\n'
                         'for last; do :; done\n'
                         '[ "$command" != clone ] || [ -z "$given" ] || "$real" -C "$last" config remote.origin.url "$given"\n')

    def git(self, *arguments):
        return subprocess.run(["git", *arguments], env={**os.environ, **self.git_env}, capture_output=True, text=True,
                              check=True).stdout

    def repository(self, *files):
        """github.com/BigSant/gamma.example with these files on master."""
        work = self.root / "work"
        for name in files:
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(f"{name}\n")
        self.git("init", "-q", "-b", "master", str(work))
        self.git("-C", str(work), "add", "-A")
        self.git("-C", str(work), "commit", "-q", "-m", "files")
        self.git("clone", "-q", "--bare", str(work), str(self.remote / "gamma.example.git"))

    def run_add(self, *arguments):
        root_bin = self.fake_root()
        self.stub("docker", "exit 0\n")
        return self.run_script("add-project", *arguments, PATH=f"{root_bin}:{self.bin}:{os.environ['PATH']}",
                               SETUP_SERVER_USER=getpass.getuser(), REMOTE=str(self.remote), **self.git_env)

    def test_check_plans_the_clone_as_the_build_root_and_a_target_per_environment(self):
        result = self.run_script("add-project", "--check", "--monorepo", *self.targets, "--name", "gamma", self.URL)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"would clone git@github.com-bigsant.gamma.example:BigSant/gamma.example.git into {self.build_root} "
                      "(--monorepo: the repository is the build root, its app/ the environment)", result.stdout)
        self.assertIn("would require app/Makefile and no tracked target*.env in it", result.stdout)
        self.assertNotIn(f"{self.build_root}/app", result.stdout, "no clone into app/, so no app/app/")
        for environment in ("stage", "prod"):
            self.assertIn(f"would write {self.build_root}/target.{environment}.env:\n    DEPLOY_CONTEXT=default\n"
                          f"    DEPLOY_SSH=\n    DEPLOY_PATH={self.places}/{environment}\n", result.stdout)
            self.assertIn(f"would create {self.places}/{environment}", result.stderr)
        self.assertIn("(monorepo: environment app/, code app/public/)", result.stdout)
        self.assertIn("Fill app/env/<stage|prod>.env.example", result.stdout)
        positional = self.run_script("add-project", "--check", "--monorepo", *self.targets, "gamma", self.URL)
        self.assertEqual((positional.returncode, positional.stdout), (0, result.stdout), "--name NAME is NAME")
        self.assertFalse((self.root / "srv").exists(), "--check changes nothing")
        self.assertFalse(self.places.exists(), "--check changes nothing")

    def test_a_dotted_repository_name_needs_a_name(self):
        refused = self.run_script("add-project", "--check", "--monorepo", *self.targets, self.URL)
        self.assertEqual(refused.returncode, 65, refused.stdout + refused.stderr)
        self.assertIn("The repository name 'gamma.example' is no NAME", refused.stderr)
        self.assertIn("e.g. --name gamma", refused.stderr)
        self.assertNotIn("would", refused.stdout + refused.stderr)
        differ = self.run_script("add-project", "--check", "--monorepo", *self.targets, "--name", "gamma", "other", self.URL)
        self.assertEqual(differ.returncode, 64, differ.stdout + differ.stderr)
        self.assertIn("--name gamma and NAME other differ", differ.stderr)
        invalid = self.run_script("add-project", "--check", "--monorepo", *self.targets, "--name", "gamma.example", self.URL)
        self.assertEqual(invalid.returncode, 65)
        self.assertIn("NAME must be lowercase letters, digits, _ or -", invalid.stderr)
        plain = self.run_script("add-project", "--check", "--target", "local", "--name", "beta",
                                "git@bitbucket.org:example-team/beta_docker.git")
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)
        self.assertIn(f"into {self.root}/srv/projects/beta/app\n", plain.stdout, "--name without --monorepo")

    def test_the_checkout_is_no_target_and_there_is_no_code_repository(self):
        for target in ("local", "prod=local", f"stage=local:{self.build_root}", f"local:{self.build_root}/"):
            with self.subTest(target=target):
                refused = self.run_script("add-project", "--check", "--monorepo", "--target", target, "gamma", self.URL)
                self.assertEqual(refused.returncode, 64, refused.stdout + refused.stderr)
                self.assertIn("give each environment its own directory", refused.stderr)
        code = self.run_script("add-project", "--check", "--monorepo", *self.targets, "gamma", self.URL,
                               "git@github.com:BigSant/gamma-code.git")
        self.assertEqual(code.returncode, 64, code.stdout + code.stderr)
        self.assertIn("no CODE_REPO_URL", code.stderr)
        self.assertFalse((self.root / "srv").exists())

    def test_a_symlink_into_the_build_root_or_the_setup_server_root_is_refused(self):
        # Compared as the deploy reaches them: symlinks resolved, a tail that does not exist yet below its existing parent.
        links = self.root / "links"
        links.mkdir()
        (links / "build").symlink_to(self.build_root)  # dangling now: the clone is made later
        (links / "srv").symlink_to(self.root / "srv")
        for spec, message in ((f"stage=local:{links}/build", "inside the build root"),
                              (f"stage=local:{links}/build/stage", "inside the build root"),
                              (f"prod=local:{links}/srv/elsewhere/prod", f"inside {self.root}/srv, which belongs to setup-server")):
            with self.subTest(spec=spec):
                refused = self.run_script("add-project", "--check", "--monorepo", "--target", spec, "gamma", self.URL)
                self.assertEqual(refused.returncode, 64, refused.stdout + refused.stderr)
                self.assertIn(message, refused.stderr)
                self.assertIn("(it resolves to ", refused.stderr)
                self.assertEqual(refused.stdout, "", "refused before anything is planned")
        self.assertFalse((self.root / "srv/projects").exists())

    def test_each_environment_deploys_to_a_place_of_its_own(self):
        shared = self.run_script("add-project", "--check", "--monorepo", "--target", f"local:{self.places}", "gamma", self.URL)
        self.assertEqual(shared.returncode, 64, shared.stdout + shared.stderr)
        self.assertIn("no environment in front (stage=, prod=)", shared.stderr)
        (self.root / "links").mkdir()
        (self.root / "links/stage").symlink_to(self.places / "stage")
        for prod in (f"{self.places}/stage", f"{self.places}/stage/", f"{self.root}/links/stage", f"{self.places}/stage/prod"):
            with self.subTest(prod=prod):
                refused = self.run_script("add-project", "--check", "--monorepo", "--target", f"stage=local:{self.places}/stage",
                                          "--target", f"prod=local:{prod}", "gamma", self.URL)
                self.assertEqual(refused.returncode, 64, refused.stdout + refused.stderr)
                self.assertIn("stage and prod would deploy to the same place", refused.stderr)
        remote = self.run_script("add-project", "--check", "--monorepo", "--target", "stage=ssh://deploy@shop.example/srv/z",
                                 "--target", "prod=ssh://deploy@shop.example/srv/z/", "gamma", self.URL)
        self.assertEqual(remote.returncode, 64, remote.stdout + remote.stderr)
        self.assertIn("stage and prod would deploy to the same place", remote.stderr)
        self.assertFalse(self.places.exists(), "nothing is created for refused targets")
        # Against the targets already registered: a new prod target on stage's directory.
        (self.build_root / ".git").mkdir(parents=True)
        (self.build_root / "target.stage.env").write_text(f"DEPLOY_CONTEXT=default\nDEPLOY_SSH=\nDEPLOY_PATH={self.places}/stage\n")
        registered = self.run_script("add-project", "--check", "--monorepo", "--target", f"prod=local:{self.root}/links/stage",
                                     "gamma", self.URL)
        self.assertEqual(registered.returncode, 64, registered.stdout + registered.stderr)
        self.assertIn("prod and stage would deploy to the same place", registered.stderr)
        (self.build_root / "target.env").write_text(f"DEPLOY_CONTEXT=default\nDEPLOY_SSH=\nDEPLOY_PATH={self.places}/all\n")
        everyone = self.run_script("add-project", "--check", "--monorepo", "--target", f"prod=local:{self.places}/prod",
                                   "gamma", self.URL)
        self.assertEqual(everyone.returncode, 65, everyone.stdout + everyone.stderr)
        self.assertIn("target.env is one target for every environment", everyone.stderr)

    def test_a_repository_that_tracks_a_target_file_is_refused(self):
        self.repository("app/Makefile", "app/env/common.env", "target.prod.env")
        result = self.run_add("--monorepo", *self.targets, "gamma", self.URL)
        self.assertEqual(result.returncode, 65, result.stdout + result.stderr)
        self.assertIn("tracks target.prod.env in its top directory", result.stderr)
        self.assertFalse(self.build_root.exists(), "the clone is not kept")

    def test_the_repository_becomes_the_build_root_and_a_rerun_keeps_it(self):
        self.repository("app/Makefile", "app/env/common.env", "app/public/index.php", "README.md")
        result = self.run_add("--monorepo", *self.targets, "--name", "gamma", self.URL)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.build_root / ".git").is_dir())
        self.assertTrue((self.build_root / "app/Makefile").is_file())
        self.assertTrue((self.build_root / "app/public/index.php").is_file())
        self.assertFalse((self.build_root / "app/app").exists(), "not cloned into app/")
        self.assertFalse((self.build_root / "app/.git").exists())
        self.assertEqual(self.build_root.stat().st_mode & 0o777, 0o750)
        self.assertEqual(self.git("-C", str(self.build_root), "remote", "get-url", "origin").strip(),
                         "git@github.com-bigsant.gamma.example:BigSant/gamma.example.git", "cloned through the deploy key")
        for environment in ("stage", "prod"):
            text = (self.build_root / f"target.{environment}.env").read_text()
            self.assertIn(f"DEPLOY_CONTEXT=default\nDEPLOY_SSH=\nDEPLOY_PATH={self.places}/{environment}\n", text)
            self.assertTrue((self.places / environment).is_dir())
        self.assertFalse((self.build_root / "target.env").exists(), "no shared target")
        self.assertEqual(self.git("-C", str(self.build_root), "status", "--porcelain"), "", "the targets are not untracked files")

        again = self.run_add("--monorepo", "gamma", self.URL)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn(f"{self.build_root}: present", again.stdout)
        self.assertIn(f"deploy target kept: {self.build_root}/target.prod.env {self.build_root}/target.stage.env (change",
                      again.stdout, "a target per environment is a registered target too")
        self.assertEqual((self.build_root / ".git/info/exclude").read_text().count("/target*.env"), 1)
        self.assertTrue((self.build_root / "target.prod.env").is_file())
        mixed = self.run_add("gamma", self.URL)
        self.assertEqual(mixed.returncode, 65, mixed.stdout + mixed.stderr)
        self.assertIn("is a monorepo clone (the repository is the build root): add --monorepo", mixed.stderr)
        self.assertFalse((self.build_root / "app/.git").exists(), "nothing is cloned into app/")
        moved = self.run_add("--monorepo", "--target", f"prod=local:{self.places}/stage", "gamma", self.URL)
        self.assertEqual(moved.returncode, 64, moved.stdout + moved.stderr)
        self.assertIn("prod and stage would deploy to the same place", moved.stderr)
        self.assertIn(f"DEPLOY_PATH={self.places}/prod\n", (self.build_root / "target.prod.env").read_text(), "kept")
        # A commit that starts tracking a target file in the clone: refused before a target is written.
        (self.build_root / "target.demo.env").write_text("DEPLOY_PATH=/elsewhere\n")
        self.git("-C", str(self.build_root), "add", "-f", "target.demo.env")
        self.git("-C", str(self.build_root), "commit", "-q", "-m", "track a target")
        tracking = self.run_add("--monorepo", *self.targets, "gamma", self.URL)
        self.assertEqual(tracking.returncode, 65, tracking.stdout + tracking.stderr)
        self.assertIn("tracks target.demo.env in its top directory", tracking.stderr)
        self.git("-C", str(self.build_root), "reset", "-q", "--hard", "HEAD~1")

        # The commands that read build roots find its app/ as before.
        history = self.build_root / "app/.generated/release/prod/deployments.json"
        history.parent.mkdir(parents=True)
        history.write_text("[]")
        removal = self.run_script("remove-project", "--check", "gamma")
        self.assertEqual(removal.returncode, 65, removal.stdout + removal.stderr)
        self.assertIn("database backups: 0; environments with deploy history: 1", removal.stdout)
        self.assertEqual(self.run_script("remove-project", "--check", "--with-backups", "gamma").returncode, 0)

    def test_a_repository_without_app_makefile_leaves_nothing(self):
        self.repository("Makefile", "env/common.env", "public/index.php")  # an environment repository of two
        result = self.run_add("--monorepo", *self.targets, "gamma", self.URL)
        self.assertEqual(result.returncode, 65, result.stdout + result.stderr)
        self.assertIn("has no app/Makefile", result.stderr)
        self.assertFalse(self.build_root.exists(), "the clone is not kept")

    def test_a_build_root_of_separate_repositories_is_kept(self):
        (self.build_root / "app/.git").mkdir(parents=True)
        result = self.run_script("add-project", "--check", "--monorepo", *self.targets, "gamma", self.URL)
        self.assertEqual(result.returncode, 65, result.stdout + result.stderr)
        self.assertIn("holds a project of separate repositories", result.stderr)
        self.assertIn("bin/remove-project gamma", result.stderr)


class RemoveProjectTest(ScriptTest):
    def setUp(self):
        super().setUp()
        self.build_root = self.root / "srv/projects/demo"
        (self.build_root / "app/.git").mkdir(parents=True)
        (self.build_root / "app/index.php").write_text("<?php\n")
        # No running containers unless a test says otherwise.
        self.stub("docker", 'case "$1" in ps) printf "%s" "${FAKE_CONTAINERS:-}";; '
                            'inspect) printf "%s\\n" "${FAKE_MOUNTS:-}";; esac\n')

    def test_check_shows_and_keeps_and_a_plain_build_root_is_removed(self):
        result = self.run_script("remove-project", "--check", "demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("database backups: 0", result.stdout)
        self.assertIn("would remove", result.stdout)
        self.assertTrue(self.build_root.exists(), "--check removes nothing")
        if os.getuid() != 0:
            self.assertEqual(self.run_script("remove-project", "demo").returncode, 77, "removing needs sudo")

    def test_backups_and_deploy_history_need_with_backups(self):
        (self.build_root / "app/.generated/backups").mkdir(parents=True)
        (self.build_root / "app/.generated/backups/demo-prod-20261009.sql.gz").write_text("x")
        (self.build_root / "app/.generated/release/prod").mkdir(parents=True)
        (self.build_root / "app/.generated/release/prod/deployments.json").write_text("[]")
        refused = self.run_script("remove-project", "--check", "demo")
        self.assertEqual(refused.returncode, 65)
        self.assertIn("database backups: 1; environments with deploy history: 1", refused.stdout)
        self.assertIn("add --with-backups", refused.stderr)
        self.assertEqual(self.run_script("remove-project", "--check", "--with-backups", "demo").returncode, 0)

    def test_the_older_app_docker_layout_counts_too(self):
        # backup-projects and worker-metrics also use app/docker/: its backups are not lost silently.
        (self.build_root / "app/docker/env").mkdir(parents=True)
        (self.build_root / "app/docker/Makefile").write_text("include x\n")
        (self.build_root / "app/docker/.generated/backups").mkdir(parents=True)
        (self.build_root / "app/docker/.generated/backups/worker-prod-20261009T013000Z.sql.gz").write_text("x")
        (self.build_root / "app/docker/.generated/release/stage").mkdir(parents=True)
        (self.build_root / "app/docker/.generated/release/stage/deployments.json").write_text("[]")
        refused = self.run_script("remove-project", "--check", "demo", SETUP_SERVER_CONFIG=str(self.root / "etc"))
        self.assertEqual(refused.returncode, 65, refused.stdout + refused.stderr)
        self.assertIn("database backups: 1; environments with deploy history: 1", refused.stdout)
        allowed = self.run_script("remove-project", "--check", "--with-backups", "demo",
                                  SETUP_SERVER_CONFIG=str(self.root / "etc"))
        self.assertEqual(allowed.returncode, 0, allowed.stdout + allowed.stderr)

    def test_a_build_root_used_by_a_running_container_is_kept(self):
        env_root = self.build_root
        os.environ["FAKE_CONTAINERS"] = "abc123"
        os.environ["FAKE_MOUNTS"] = f"/demo-prod-php-fpm {env_root}/app/public /var/run/docker.sock"
        self.addCleanup(os.environ.pop, "FAKE_CONTAINERS")
        self.addCleanup(os.environ.pop, "FAKE_MOUNTS")
        result = self.run_script("remove-project", "--check", "--with-backups", "demo")
        self.assertEqual(result.returncode, 65)
        self.assertIn("Containers still use", result.stderr)
        self.assertIn("demo-prod-php-fpm", result.stderr)

    def test_unknown_and_invalid_names_are_refused(self):
        self.assertIn("No build root", self.run_script("remove-project", "--check", "missing").stderr)
        self.assertEqual(self.run_script("remove-project", "--check", "../srv").returncode, 65)


PASSING_TESTS = "import unittest\n\nclass Health(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
FAILING_TESTS = PASSING_TESTS.replace("pass", "self.fail('broken release')")
# A broken release whose tests also leave the checkout unwritable, so the automatic return fails too.
LOCKING_TESTS = ("import os, unittest\nfrom pathlib import Path\n\nclass Health(unittest.TestCase):\n"
                 "    def test_locks(self):\n        os.chmod(Path(__file__).resolve().parents[1] / '.git', 0o500)\n"
                 "        self.fail('broken release')\n")
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
           "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


class UpdateTest(ScriptTest):
    """bin/update against temporary repositories: bare remotes, the admin's setup-server clone and the
    shared setup checkout, with systemctl and pgrep stubbed (the stubs record every call)."""

    def setUp(self):
        super().setUp()
        self.calls = self.root / "systemctl.calls"
        # The runner is active as PID 4242; FAKE_RESTARTED makes every later look see a new PID and
        # FAKE_STOPPED makes it inactive after the first look.
        self.stub("systemctl", f'echo "$*" >> {self.calls}\n'
                               'case "$1" in\n'
                               f'  is-active) n=$(grep -c "^is-active" {self.calls}); [ "${{FAKE_RUNNER:-active}}" = active ] '
                               '&& { [ -z "${FAKE_STOPPED:-}" ] || [ "$n" -le 1 ]; };;\n'
                               f'  show) n=$(grep -c "^show" {self.calls}); '
                               '[ -n "${FAKE_RESTARTED:-}" ] && [ "$n" -gt 1 ] && echo 5151 || echo 4242;;\n'
                               'esac\n')
        self.stub("pgrep", 'echo ${FAKE_MAKE:-}\n')
        self.server_remote = self.remote("server", [("v0.1.0", {"tests/test_health.py": PASSING_TESTS, "bin/x": "1"})])
        self.setup_remote = self.remote("setup", [("v1.0.0", {"Makefile": "VERSION=1.0.0\n"})])
        self.server = self.root / "home/setup-server"
        self.setup = self.root / "srv/setup"
        self.git("clone", "-q", str(self.server_remote), str(self.server))
        self.git("-C", str(self.server), "checkout", "-q", "v0.1.0")
        self.git("clone", "-q", str(self.setup_remote), str(self.setup))
        self.git("-C", str(self.setup), "checkout", "-q", "v1.0.0")
        # Newer releases appear on the remotes after the clones, so the update must fetch them.
        self.commit("server", "v0.2.0", {"tests/test_health.py": PASSING_TESTS, "bin/x": "2"}, "Second release")
        self.commit("server", "v0.3.0", {"tests/test_health.py": FAILING_TESTS, "bin/x": "3"}, "Broken release")
        self.commit("setup", "v1.1.0", {"Makefile": "VERSION=1.1.0\n"}, "Setup 1.1.0")
        self.commit("setup", None, {"Makefile": "VERSION=stage\n"}, "Stage fix", branch="stage-fix")

    def git(self, *arguments):
        return subprocess.run(["git", *arguments], env=GIT_ENV, check=True, capture_output=True,
                              text=True).stdout.strip()

    def remote(self, name, commits):
        work = self.root / f"{name}-work"
        self.git("init", "-q", "-b", "master", str(work))
        self.git("init", "-q", "--bare", str(self.root / f"{name}.git"))
        self.git("-C", str(work), "remote", "add", "origin", str(self.root / f"{name}.git"))
        for tag, files in commits:
            self.commit(name, tag, files, f"{name} {tag}")
        return self.root / f"{name}.git"

    def commit(self, name, tag, files, message, branch="master"):
        work = str(self.root / f"{name}-work")
        if branch != "master":
            self.git("-C", work, "checkout", "-q", "-b", branch)
        for path, text in files.items():
            (self.root / f"{name}-work" / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / f"{name}-work" / path).write_text(text)
            (self.root / f"{name}-work" / path).chmod(0o755 if path.startswith("bin/") else 0o644)
        self.git("-C", work, "add", "-A")
        self.git("-C", work, "commit", "-q", "-m", message)
        if tag:
            self.git("-C", work, "tag", tag)
        self.git("-C", work, "push", "-q", "--tags", "origin", branch)
        if branch != "master":
            self.git("-C", work, "checkout", "-q", "master")
        return self.git("-C", work, "rev-parse", "HEAD")

    def head(self, checkout):
        return self.git("-C", str(checkout), "describe", "--tags", "--always")

    def update(self, *arguments, **env):
        settings = dict(SETUP_SERVER_CHECKOUT=str(self.server), SETUP_SERVER_USER=getpass.getuser(),
                        SETUP_SERVER_SBIN=str(self.root / "sbin"), SETUP_SERVER_SYSTEMD=str(self.root / "systemd"),
                        SETUP_SERVER_CONFIG=str(self.root / "etc"), SETUP_SERVER_SUDOERS=str(self.root / "sudoers.d"),
                        SETUP_SERVER_LIBRARY=str(self.root / "lib"))
        return self.run_script("update", *arguments, **{**settings, **env})

    def runner_untouched(self):
        calls = self.calls.read_text() if self.calls.exists() else ""
        for verb in ("restart", "try-restart", "stop", "start", "reload", "kill", "daemon-reload", "enable", "disable"):
            for unit in ("setup-server-runner", "setup-server-github-runner@"):
                self.assertNotRegex(calls, rf"(?m)^{verb}( \S+)* {unit}", f"systemctl {verb} was called:\n{calls}")
            self.assertNotRegex(calls, rf"(?m)^{verb}$", f"systemctl {verb} was called:\n{calls}")

    def release_with_installers(self, tag, tests, marker):
        """A setup-server release that carries the real installers and commands, marked so its copies are known."""
        files = {"tests/test_health.py": tests}
        for name in ("install-backups", "install-metrics"):
            files[f"bin/{name}"] = (ROOT / "bin" / name).read_text()
        for name in ("backup-projects", "backup-remote", "worker-metrics"):
            files[f"bin/{name}"] = (ROOT / "bin" / name).read_text() + f"# {marker}\n"
        self.commit("server", tag, files, f"Release {tag}")

    def test_an_update_refreshes_the_installed_copies_and_a_return_restores_them(self):
        self.fake_root()
        sbin = self.root / "sbin"
        sbin.mkdir()
        (sbin / "setup-server-backup").write_text("previous backup copy\n")
        (sbin / "setup-server-backup-remote").write_text("previous remote backup copy\n")
        (sbin / "setup-server-metrics").write_text("previous metrics copy\n")
        self.release_with_installers("v0.5.0", PASSING_TESTS, "release 0.5.0")
        self.release_with_installers("v0.6.0", FAILING_TESTS, "release 0.6.0")

        check = self.update("--check", "--server-ref", "v0.5.0")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn(f"refresh the installed copies: {sbin}/setup-server-backup {sbin}/setup-server-metrics", check.stdout)
        self.assertEqual((sbin / "setup-server-backup").read_text(), "previous backup copy\n")

        broken = self.update("--server-ref", "v0.6.0")
        self.assertEqual(broken.returncode, 1, broken.stdout + broken.stderr)
        self.assertIn(f"wrote {sbin}/setup-server-backup", broken.stdout, "copied before the health check")
        self.assertIn("Restored the previous installed copies", broken.stdout)
        self.assertEqual((sbin / "setup-server-backup").read_text(), "previous backup copy\n")
        self.assertEqual((sbin / "setup-server-backup-remote").read_text(), "previous remote backup copy\n")
        self.assertEqual((sbin / "setup-server-metrics").read_text(), "previous metrics copy\n")
        self.assertEqual(self.head(self.server), "v0.1.0")

        result = self.update("--server-ref", "v0.5.0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        backup = (sbin / "setup-server-backup").read_text()
        self.assertIn("# release 0.5.0", backup)
        self.assertIn(f"os.environ.get('SETUP_SERVER_ROOT', '{self.root}/srv')", backup, "the host's paths are kept")
        self.assertIn("# release 0.5.0", (sbin / "setup-server-backup-remote").read_text())
        self.assertIn("# release 0.5.0", (sbin / "setup-server-metrics").read_text())
        self.assertIn("--refresh", self.sudo_log.read_text())
        self.assertRegex(self.calls.read_text(), r"(?m)^try-restart setup-server-metrics.service$",
                         "the metrics service runs the new copy")
        self.runner_untouched()
        # Only what is installed is refreshed.
        (sbin / "setup-server-metrics").unlink()
        self.assertEqual(self.update("--server-ref", "v0.2.0").returncode, 0)
        self.assertFalse((sbin / "setup-server-metrics").exists())

    def test_copies_older_than_a_checkout_already_at_the_ref_are_refreshed_all_the_same(self):
        self.fake_root()
        sbin = self.root / "sbin"
        sbin.mkdir()
        (sbin / "setup-server-backup").write_text("previous backup copy\n")
        self.release_with_installers("v0.5.0", PASSING_TESTS, "release 0.5.0")
        # The admin pulled by hand: the checkout is at the release, the installed copy is not.
        self.git("-C", str(self.server), "fetch", "-q", "--tags")
        self.git("-C", str(self.server), "checkout", "-q", "v0.5.0")
        check = self.update("--check", "--server-ref", "v0.5.0")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("already at v0.5.0, but installed copies are older", check.stdout)
        self.assertIn(f"refresh the installed copies: {sbin}/setup-server-backup", check.stdout)
        self.assertEqual((sbin / "setup-server-backup").read_text(), "previous backup copy\n")
        result = self.update("--server-ref", "v0.5.0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("# release 0.5.0", (sbin / "setup-server-backup").read_text())
        self.assertIn("Nothing to do", self.update("--server-ref", "v0.5.0").stdout, "now the copies match")

    def release_with_ui(self, tag, tests, marker):
        """A setup-server release with the whole real bin/ (what install-ui copies); its web-ui is marked."""
        files = {"tests/test_health.py": tests}
        for path in (ROOT / "bin").iterdir():
            if path.is_file():
                files[f"bin/{path.name}"] = path.read_text() + (f"# {marker}\n" if path.name == "web-ui" else "")
        self.commit("server", tag, files, f"Release {tag}")

    def test_an_update_refreshes_the_ui_copies_and_a_return_restores_them(self):
        self.fake_root()
        self.stub("systemctl", f'echo "$*" >> {self.calls}\ncase "$1" in show) echo 4242;; esac\n')
        sbin, library = self.root / "sbin", self.root / "lib/bin"
        sbin.mkdir()
        library.mkdir(parents=True)
        (sbin / "setup-server-ui").write_text("previous ui copy\n")
        (library / "add-project").write_text("previous add-project\n")
        (library / "server-status").write_text("previous server-status\n")
        marker = self.root / "lib/install.env"
        marker.write_text("VERSION=previous\nCHECKOUT=/elsewhere\nADMIN=someone\n")
        self.release_with_ui("v0.5.0", PASSING_TESTS, "release 0.5.0")
        self.release_with_ui("v0.6.0", FAILING_TESTS, "release 0.6.0")

        check = self.update("--check", "--server-ref", "v0.5.0")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn(f"refresh the installed copies: {sbin}/setup-server-ui", check.stdout)

        broken = self.update("--server-ref", "v0.6.0")
        self.assertEqual(broken.returncode, 1, broken.stdout + broken.stderr)
        self.assertIn(f"wrote {sbin}/setup-server-ui", broken.stdout, "copied before the health check")
        self.assertIn(f"restored {self.root}/lib/bin", broken.stdout)
        self.assertEqual((sbin / "setup-server-ui").read_text(), "previous ui copy\n")
        self.assertEqual(sorted(path.name for path in library.iterdir()), ["add-project", "server-status"])
        self.assertEqual((library / "add-project").read_text(), "previous add-project\n")
        self.assertEqual(marker.read_text(), "VERSION=previous\nCHECKOUT=/elsewhere\nADMIN=someone\n",
                         "the version marker goes back with the copies: the UI reports what is installed")
        self.assertIn(f"restored {marker}", broken.stdout)
        self.assertEqual(self.head(self.server), "v0.1.0")

        result = self.update("--server-ref", "v0.5.0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("# release 0.5.0", (sbin / "setup-server-ui").read_text())
        self.assertIn("# release 0.5.0", (library / "web-ui").read_text())
        self.assertIn(f"ROOT=${{SETUP_SERVER_ROOT:-{self.root}/srv}}", (library / "add-project").read_text(),
                      "the host's paths are kept")
        self.assertIn(f"CHECKOUT={self.server}", (self.root / "lib/install.env").read_text())
        self.assertIn("install-ui --refresh", self.sudo_log.read_text())
        restarts = re.findall(r"(?m)^try-restart setup-server-ui\.service$", self.calls.read_text())
        self.assertEqual(len(restarts), 3, "refreshed, restored, refreshed: the UI runs the copy in place")
        self.runner_untouched()

    def test_without_a_terminal_sudo_never_waits_for_a_password(self):
        # The web UI runs bin/update without a terminal: every sudo call is sudo -n, and a missing NOPASSWD
        # right is a clear refusal before anything changes.
        self.stub("sudo", f'echo "$*" >> {self.root}/sudo.calls\necho "sudo: a password is required" >&2\nexit 1\n')
        result = self.update("--server-ref", "v0.2.0", SETUP_SERVER_USER="setup-test-account-missing")
        self.assertEqual(result.returncode, 77, result.stdout + result.stderr)
        self.assertIn("Without a terminal sudo cannot ask for", result.stderr)
        self.assertEqual((self.root / "sudo.calls").read_text(), "-n -u setup-test-account-missing -H true\n")
        self.assertEqual(self.head(self.server), "v0.1.0")

    def test_check_shows_what_would_change_and_changes_nothing(self):
        result = self.update("--check", "--server-ref", "v0.2.0", "--setup-ref", "v1.1.0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("v0.1.0 -> v0.2.0", result.stdout)
        self.assertIn("1 commit forward", result.stdout)
        self.assertIn("Second release", result.stdout)
        self.assertIn("v1.0.0 -> v1.1.0", result.stdout)
        self.assertIn("Setup 1.1.0", result.stdout)
        self.assertIn("runner setup-server-runner active (PID 4242)", result.stdout)
        self.assertIn("nothing was changed", result.stdout)
        self.assertEqual((self.head(self.server), self.head(self.setup)), ("v0.1.0", "v1.0.0"))
        self.assertEqual(self.git("-C", str(self.server), "status", "--porcelain"), "")
        self.assertNotIn("Ran 1 test", result.stdout + result.stderr, "--check runs no health check")
        self.runner_untouched()

    def test_an_update_moves_both_checkouts_and_never_restarts_the_runner(self):
        result = self.update("--server-ref", "v0.2.0", "--setup-ref", "v1.1.0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.head(self.server), self.head(self.setup)), ("v0.2.0", "v1.1.0"))
        self.assertIn("setup-server tests: ok", result.stdout)
        self.assertIn("setup at v1.1.0, readable by", result.stdout)
        self.assertIn("runner setup-server-runner: still active, same PID 4242", result.stdout)
        self.assertIn("Updated", result.stdout)
        self.runner_untouched()
        # Only one side can be given; downgrading setup requires --allow-downgrade.
        refused = self.update("--setup-ref", "v1.0.0")
        self.assertEqual(refused.returncode, 65, refused.stdout + refused.stderr)
        self.assertIn("--allow-downgrade", refused.stderr)
        self.assertEqual(self.head(self.setup), "v1.1.0")
        only_setup = self.update("--allow-downgrade", "--setup-ref", "v1.0.0")
        self.assertEqual(only_setup.returncode, 0, only_setup.stdout + only_setup.stderr)
        self.assertIn("1 commit back", only_setup.stdout)
        self.assertEqual((self.head(self.server), self.head(self.setup)), ("v0.2.0", "v1.0.0"))

    def test_setup_ref_refuses_active_sessions_and_capability_downgrade_unless_forced(self):
        # Add v1.2.0 (with capability) and v1.3.0 (lacking it).
        self.commit("setup", "v1.2.0", {"VERSION": "1.2.0\n", "docker/project.mk": "SETUP_CAPABILITIES := cap-a cap-b\n"}, "v1.2.0")
        built = self.git("-C", str(self.root / "setup-work"), "rev-parse", "HEAD")
        self.commit("setup", "v1.3.0", {"VERSION": "1.3.0\n", "docker/project.mk": "SETUP_CAPABILITIES := cap-a\n"}, "v1.3.0")
        self.assertEqual(self.update("--setup-ref", "v1.2.0").returncode, 0)
        # Create a live test session (ready) and an ended one (expired).
        sessions = self.root / "srv/test-sessions"
        (sessions / "alpha").mkdir(parents=True)
        (sessions / "alpha/session.json").write_text(json.dumps({
            "id": "ts-111111111111", "project": "alpha", "status": "ready", "setup": {"commit": built},
        }))
        (sessions / "beta").mkdir(parents=True)
        (sessions / "beta/session.json").write_text(json.dumps({
            "id": "ts-222222222222", "project": "beta", "status": "expired", "setup": {"commit": built},
        }))
        # Refused by missing capability (downgrade) even on --check.
        lost = self.update("--check", "--setup-ref", "v1.3.0")
        self.assertEqual(lost.returncode, 65, lost.stdout + lost.stderr)
        self.assertIn("lacks cap-b", lost.stdout)
        self.assertIn("--allow-downgrade", lost.stderr)
        # With --allow-downgrade, still refused by active live session (printing which session is live) unless --force.
        blocked = self.update("--allow-downgrade", "--setup-ref", "v1.3.0")
        self.assertEqual(blocked.returncode, 65, blocked.stdout + blocked.stderr)
        self.assertIn("ts-111111111111 (alpha, ready)", blocked.stdout + blocked.stderr)
        self.assertNotIn("beta", blocked.stdout + blocked.stderr)
        self.assertIn("--force", blocked.stderr)
        self.assertEqual(self.head(self.setup), "v1.2.0")
        # With both --allow-downgrade and --force, succeeds!
        ok = self.update("--allow-downgrade", "--force", "--setup-ref", "v1.3.0")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual(self.head(self.setup), "v1.3.0")

    def test_a_failed_health_check_returns_both_checkouts_to_the_previous_commits(self):
        result = self.update("--server-ref", "v0.3.0", "--setup-ref", "v1.1.0")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("setup-server tests: FAILED", result.stdout)
        self.assertIn("broken release", result.stdout)
        self.assertIn("Returned both checkouts to the previous commits", result.stdout)
        self.assertEqual((self.head(self.server), self.head(self.setup)), ("v0.1.0", "v1.0.0"))
        self.runner_untouched()

    def test_a_restarted_or_stopped_runner_fails_the_health_check(self):
        for env, message in (({"FAKE_RESTARTED": "1"}, "PID changed from 4242 to 5151"),
                             ({"FAKE_STOPPED": "1"}, "not active any more (it was PID 4242)")):
            with self.subTest(message=message):
                self.calls.unlink(missing_ok=True)  # the stubs count their own calls
                result = self.update("--server-ref", "v0.2.0", **env)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(message, result.stdout)
                self.assertEqual(self.head(self.server), "v0.1.0")
        # A runner that was not active before is reported, not a reason to refuse an update.
        idle = self.update("--server-ref", "v0.2.0", FAKE_RUNNER="inactive")
        self.assertEqual(idle.returncode, 0, idle.stdout + idle.stderr)
        self.assertIn("runner setup-server-runner is not active; not checked", idle.stdout)

    def github_runner(self):
        """Both runners active: Bitbucket's as PID 4242, a GitHub one as PID 6161 (6262 after a restart
        with FAKE_GITHUB_RESTARTED)."""
        self.stub("systemctl", f'echo "$*" >> {self.calls}\n'
                               'for unit; do :; done\n'
                               'case "$1" in\n'
                               f'  list-units) echo "{GITHUB_UNIT} loaded active running GitHub Actions runner bigsant (setup-server)";;\n'
                               '  show) case "$unit" in\n'
                               f'    *github*) n=$(grep -c "^show.*github" {self.calls}); '
                               '[ -n "${FAKE_GITHUB_RESTARTED:-}" ] && [ "$n" -gt 1 ] && echo 6262 || echo 6161;;\n'
                               '    *) echo 4242;; esac;;\n'
                               'esac\n')

    def test_a_github_runner_beside_the_bitbucket_one_is_checked_and_never_restarted(self):
        self.github_runner()
        result = self.update("--server-ref", "v0.2.0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"runner {GITHUB_UNIT} active (PID 6161); an update never restarts it", result.stdout)
        self.assertIn("runner setup-server-runner: still active, same PID 4242", result.stdout)
        self.assertIn(f"runner {GITHUB_UNIT}: still active, same PID 6161", result.stdout)
        self.assertRegex(self.calls.read_text(), r"(?m)^list-units .*--state=active .*setup-server-github-runner@\*\.service")
        self.runner_untouched()
        self.calls.unlink()
        restarted = self.update("--server-ref", "v0.1.0", FAKE_GITHUB_RESTARTED="1")
        self.assertEqual(restarted.returncode, 1, restarted.stdout + restarted.stderr)
        self.assertIn(f"runner {GITHUB_UNIT}: FAILED — PID changed from 6161 to 6262 (restarted)", restarted.stdout)
        self.assertEqual(self.head(self.server), "v0.2.0", "the first update stays, the second returned")
        self.runner_untouched()

    def test_when_the_return_fails_too_the_manual_recovery_is_printed(self):
        if os.getuid() == 0:
            self.skipTest("root ignores the read-only .git the broken release leaves behind")
        self.commit("server", "v0.4.0", {"tests/test_health.py": LOCKING_TESTS}, "Locking release")
        self.addCleanup(lambda: (self.server / ".git").chmod(0o755))
        previous = self.git("-C", str(self.server), "rev-parse", "HEAD")
        result = self.update("--server-ref", "v0.4.0", "--setup-ref", "v1.1.0")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("The automatic return failed", result.stdout)
        self.assertIn(f"git -C {self.server} checkout --force {previous}", result.stdout)
        self.assertEqual(self.head(self.setup), "v1.0.0", "the other checkout is still returned")

    def test_unknown_refs_and_bad_states_are_errors_that_change_nothing(self):
        unknown = self.update("--setup-ref", "v9.9.9")
        self.assertEqual(unknown.returncode, 65)
        self.assertIn("Unknown setup ref v9.9.9", unknown.stderr)
        self.assertIn("v1.1.0", unknown.stderr, "the known tags are listed")
        self.assertEqual(self.update("--server-ref", "nope", "--check").returncode, 65)
        self.assertEqual(self.update().returncode, 64, "a ref is required")
        (self.server / "bin/x").write_text("local edit")
        dirty = self.update("--server-ref", "v0.2.0")
        self.assertEqual(dirty.returncode, 65)
        self.assertIn("local changes", dirty.stderr)
        (self.server / "bin/x").write_text("1")
        busy = self.update("--setup-ref", "v1.1.0", FAKE_MAKE="777")
        self.assertEqual(busy.returncode, 75)
        self.assertIn("pipeline", busy.stderr)
        self.assertEqual((self.head(self.server), self.head(self.setup)), ("v0.1.0", "v1.0.0"))
        self.runner_untouched()

    def start_update(self, *arguments, **env):
        settings = dict(SETUP_SERVER_CHECKOUT=str(self.server), SETUP_SERVER_USER=getpass.getuser(),
                        SETUP_SERVER_SBIN=str(self.root / "sbin"), SETUP_SERVER_SYSTEMD=str(self.root / "systemd"),
                        SETUP_SERVER_CONFIG=str(self.root / "etc"), SETUP_SERVER_SUDOERS=str(self.root / "sudoers.d"),
                        SETUP_SERVER_LIBRARY=str(self.root / "lib"), SETUP_SERVER_UPDATE_DRAIN_PAUSE="0.1")
        return self.start_script("update", *arguments, **{**settings, **env})

    def held_makes(self):
        """Test sessions on this host, their runs' hold file (not there yet) and the makes pgrep answers (a file)."""
        runs = self.root / "srv/test-runs"
        runs.mkdir(parents=True)
        makes = self.root / "makes"
        makes.write_text("779\n")
        self.stub("pgrep", f"cat {makes}\n")
        return runs / ".setup-update-hold.json", makes

    def test_test_session_makes_are_waited_for_with_new_work_held_until_the_end(self):
        hold, makes = self.held_makes()
        check = self.update("--check", "--setup-ref", "v1.1.0")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("Note: 1 test-session make(s) running; an update waits for them (new runs are held meanwhile)",
                      check.stdout)
        self.assertFalse(hold.exists(), "--check holds nothing")
        # A release whose health check sees the hold: it stays until the update has ended.
        self.commit("server", "v0.5.0", {"tests/test_health.py": PASSING_TESTS.replace(
            "pass", f"from pathlib import Path\n        self.assertTrue(Path({str(hold)!r}).exists())")}, "Hold seen")
        process = self.start_update("--server-ref", "v0.5.0", "--setup-ref", "v1.1.0")
        self.wait_for(hold.exists, "the hold")
        held = json.loads(hold.read_text())
        self.assertEqual(held["by"], f"bin/update by {getpass.getuser()}")
        self.assertLess(abs(held["since"] - time.time()), 60)
        time.sleep(0.5)
        self.assertIsNone(process.poll(), "it waits for the test session's make")
        self.assertEqual((self.head(self.server), self.head(self.setup)), ("v0.1.0", "v1.0.0"))
        makes.write_text("")
        output, errors = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertIn("Waiting for 1 test-session make(s) to finish (PIDs 779) before switching setup", output)
        self.assertIn("setup-server tests: ok", output, "the hold was there during the health check")
        self.assertIn("Released the test-session hold", output)
        self.assertEqual((self.head(self.server), self.head(self.setup)), ("v0.5.0", "v1.1.0"))
        self.assertFalse(hold.exists())
        self.runner_untouched()

    def test_a_pipeline_step_refuses_at_once_and_test_session_makes_that_do_not_end_in_time_too(self):
        hold, makes = self.held_makes()
        makes.write_text("777 779\n")
        busy = self.update("--setup-ref", "v1.1.0")
        self.assertEqual(busy.returncode, 75, busy.stdout + busy.stderr)
        self.assertIn("A pipeline step of", busy.stderr)
        self.assertFalse(hold.exists())
        makes.write_text("779\n")
        late = self.update("--setup-ref", "v1.1.0", SETUP_SERVER_UPDATE_DRAIN_SECONDS="1", SETUP_SERVER_UPDATE_DRAIN_PAUSE="0.2")
        self.assertEqual(late.returncode, 75, late.stdout + late.stderr)
        self.assertIn("Test-session make(s) still running after 1 s (PIDs 779): setup was not changed", late.stderr)
        self.assertFalse(hold.exists(), "the held runs start again")
        self.assertEqual(self.head(self.setup), "v1.0.0")
        # A pipeline step that starts during the wait refuses it too, and the hold goes.
        process = self.start_update("--setup-ref", "v1.1.0")
        self.wait_for(hold.exists, "the hold")
        makes.write_text("777\n")
        output, errors = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 75, output + errors)
        self.assertIn("A pipeline step of", errors)
        self.assertFalse(hold.exists())
        # Interrupted while it waits: the hold goes too.
        makes.write_text("779\n")
        process = self.start_update("--setup-ref", "v1.1.0")
        self.wait_for(hold.exists, "the hold")
        process.terminate()
        output, errors = process.communicate(timeout=60)
        self.assertNotEqual(process.returncode, 0, output + errors)
        self.assertFalse(hold.exists(), output + errors)
        self.assertEqual(self.head(self.setup), "v1.0.0")
        # Only setup-server moves: the test sessions' makes do not read it, nothing is held or waited for.
        only = self.update("--server-ref", "v0.2.0")
        self.assertEqual(only.returncode, 0, only.stdout + only.stderr)
        self.assertNotIn("Holding", only.stdout)
        self.assertEqual(self.head(self.server), "v0.2.0")

    def test_a_tag_moved_upstream_is_an_error_and_the_local_tag_stays(self):
        self.assertEqual(self.update("--check", "--setup-ref", "v1.1.0").returncode, 0)  # fetches v1.1.0
        before = self.git("-C", str(self.setup), "rev-parse", "v1.1.0")
        work = str(self.root / "setup-work")
        self.commit("setup", None, {"Makefile": "VERSION=rewritten\n"}, "Rewritten 1.1.0")
        self.git("-C", work, "tag", "-f", "v1.1.0")
        self.git("-C", work, "push", "-q", "-f", "origin", "v1.1.0")
        for arguments in (("--check", "--setup-ref", "v1.1.0"), ("--setup-ref", "v1.0.0")):
            with self.subTest(arguments=arguments):
                result = self.update(*arguments)
                self.assertEqual(result.returncode, 65, result.stdout + result.stderr)
                self.assertIn("tag v1.1.0 was moved on origin", result.stderr)
                self.assertEqual(self.git("-C", str(self.setup), "rev-parse", "v1.1.0"), before)
                self.assertEqual(self.head(self.setup), "v1.0.0")

    def test_branches_and_commits_are_allowed_but_setup_off_a_tag_is_stage_only(self):
        stage = self.update("--setup-ref", "stage-fix")
        self.assertEqual(stage.returncode, 0, stage.stdout + stage.stderr)
        self.assertIn("not a release tag", stage.stdout)
        self.assertIn("stage only", stage.stdout)
        self.assertEqual(self.git("-C", str(self.setup), "show", "HEAD:Makefile"), "VERSION=stage")
        commit = self.git("-C", str(self.root / "server-work"), "rev-parse", "v0.2.0")
        by_commit = self.update("--server-ref", commit[:10])
        self.assertEqual(by_commit.returncode, 0, by_commit.stdout + by_commit.stderr)
        self.assertEqual(self.git("-C", str(self.server), "rev-parse", "HEAD"), commit)
        self.assertNotIn("stage only", by_commit.stdout, "setup-server itself may run untagged")
        for ref in ("master", "origin/master"):  # a branch of origin, with or without the remote's name
            with self.subTest(ref=ref):
                branch = self.update("--server-ref", ref, "--check")
                self.assertEqual(branch.returncode, 0, branch.stdout + branch.stderr)


class InstallSshTest(ScriptTest):
    """install-ssh with stubbed system commands: sshd's settings, the package, the service and ufw."""

    def setUp(self):
        super().setUp()
        self.calls = self.root / "calls"
        self.config = self.root / "sshd_config.d"
        self.dropin = self.config / "10-setup-server.conf"
        self.stub("dpkg-query", '[ -n "${FAKE_SSH_INSTALLED:-}" ] && printf "install ok installed" || exit 1\n')
        self.stub("apt-get", f'echo "apt-get $*" >> {self.calls}\n'
                             f'[ "$1" != install ] || [ ! -f {self.dropin} ] || echo "settings were there first" >> {self.calls}\n')
        self.stub("sshd", f'echo "sshd $*" >> {self.calls}\n'
                          'case "$1" in -t) [ -z "${FAKE_SSHD_BAD:-}" ] || { echo "Bad configuration option" >&2; exit 255; };;\n'
                          '  -T) echo "port 22";; esac\n')
        self.stub("systemctl", f'echo "systemctl $*" >> {self.calls}\n'
                               'case "$1" in cat) exit 0;; is-enabled|is-active) [ -n "${FAKE_SSH_RUNNING:-}" ] || exit 3;; esac\n')
        self.stub("ss", 'printf "LISTEN 0 128 %s *\\n" ${FAKE_LISTEN:-0.0.0.0:22}\n')
        self.stub("ip", 'printf "2: enp3s0    inet 192.168.1.221/24 brd 192.168.1.255 scope global enp3s0\\n'
                        '5: tun0    inet 10.8.0.14 peer 10.8.0.13/32 scope global tun0\\n"\n')
        self.stub("ufw", f'case "$1" in status) printf "Status: %s\\n${{FAKE_UFW_RULES:-}}" "${{FAKE_UFW:-inactive}}";;\n'
                         f'  *) echo "ufw $*" >> {self.calls};; esac\n')
        self.stub("ssh-keygen", 'echo "256 SHA256:hostkeyfingerprint root@server (ED25519)"\n')
        (self.root / "host_key.pub").write_text("ssh-ed25519 AAAAhost root@server\n")

    def run_ssh(self, *arguments, root=True, **env):
        path = f"{self.bin}:{os.environ['PATH']}"
        if root:
            path = f"{self.fake_root()}:{path}"
        return self.run_script("install-ssh", *arguments, PATH=path, SETUP_SERVER_USER="setup",
                               SETUP_SERVER_SSHD_CONFIG=str(self.config), SETUP_SERVER_SSHD_RUN=str(self.root / "run-sshd"),
                               SETUP_SERVER_SSH_HOST_KEY=str(self.root / "host_key.pub"), **env)

    def logged(self):
        return self.calls.read_text() if self.calls.exists() else ""

    def test_check_on_a_host_without_sshd_plans_everything_and_changes_nothing(self):
        result = self.run_ssh("--check", "--from", "10.8.0.0/24", root=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("openssh-server: missing", result.stdout)
        self.assertIn("would apt-get install openssh-server", result.stdout)
        self.assertIn("Match Address *,!10.8.0.0/24,!127.0.0.0/8,!::1\n            PasswordAuthentication no", result.stdout)
        self.assertIn("would systemctl enable --now ssh.socket", result.stdout)
        self.assertIn("Developers connect to setup@10.8.0.14;", result.stdout)
        self.assertFalse(self.dropin.exists(), "--check changes nothing")
        self.assertNotIn("apt-get", self.logged())
        self.assertNotIn("enable --now", self.logged())

    def test_networks_are_required_and_never_every_address(self):
        for arguments, message in ((("--check",), "--from needs the VPN network"),
                                   (("--check", "--from", "0.0.0.0/0"), "not every address"),
                                   (("--check", "--from", "vpn"), "is not an IP address or network")):
            with self.subTest(arguments=arguments):
                result = self.run_ssh(*arguments, root=False)
                self.assertEqual(result.returncode, 64, result.stdout + result.stderr)
                self.assertIn(message, result.stderr)
        if os.getuid() != 0:
            self.assertEqual(self.run_ssh("--from", "10.8.0.0/24", root=False).returncode, 77)

    def test_it_writes_the_settings_before_installing_then_starts_sshd_and_a_rerun_keeps_the_networks(self):
        result = self.run_ssh("--from", "10.8.0.0/24,fd00::1/64")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.dropin.read_text(),
                         "# Written by setup-server bin/install-ssh; a rerun rewrites it.\n"
                         "# from: 10.8.0.0/24,fd00::/64\n"
                         "# From outside these networks and this host sshd takes keys only, never a password.\n"
                         "Match Address *,!10.8.0.0/24,!fd00::/64,!127.0.0.0/8,!::1\n"
                         "    PasswordAuthentication no\n    KbdInteractiveAuthentication no\nMatch all\n")
        calls = self.logged()
        self.assertIn("settings were there first", calls)
        self.assertIn("sshd -t", calls)
        self.assertIn("systemctl enable --now ssh.socket", calls)
        self.assertIn("SSH ready. Developers connect to setup@10.8.0.14;", result.stdout)
        self.assertIn("Port 22: listens on every address", result.stdout)
        self.assertIn("SHA256:hostkeyfingerprint", result.stdout)
        self.calls.unlink()
        again = self.run_ssh(FAKE_SSH_INSTALLED="1", FAKE_SSH_RUNNING="1")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("unchanged (keys only from outside 10.8.0.0/24,fd00::/64)", again.stdout)
        self.assertIn("sshd: running and starts after a reboot", again.stdout)
        self.assertNotIn("apt-get", self.logged())
        self.assertNotIn("reload", self.logged(), "unchanged settings need no reload")

    def test_changed_settings_reload_a_running_sshd_and_refused_ones_are_put_back(self):
        self.config.mkdir()
        self.dropin.write_text("# from: 10.9.0.0/24\n")
        running = {"FAKE_SSH_INSTALLED": "1", "FAKE_SSH_RUNNING": "1"}
        refused = self.run_ssh("--from", "10.8.0.0/24", FAKE_SSHD_BAD="1", **running)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("sshd refuses the settings", refused.stderr)
        self.assertEqual(self.dropin.read_text(), "# from: 10.9.0.0/24\n")
        self.assertNotIn("reload", self.logged())
        result = self.run_ssh("--from", "10.8.0.0/24", **running)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("systemctl reload ssh.service", self.logged())

    def test_an_active_ufw_gets_the_rule_once_and_an_inactive_one_is_left_off(self):
        running = {"FAKE_SSH_INSTALLED": "1", "FAKE_SSH_RUNNING": "1"}
        inactive = self.run_ssh("--from", "10.8.0.0/24", **running)
        self.assertIn("ufw: inactive; nothing to allow", inactive.stdout)
        self.assertNotIn("ufw allow", self.logged())
        self.run_ssh("--from", "10.8.0.0/24", FAKE_UFW="active", **running)
        self.assertIn("ufw allow proto tcp from 10.8.0.0/24 to any port 22 comment setup-server ssh", self.logged())
        self.calls.unlink()
        allowed = self.run_ssh(FAKE_UFW="active", FAKE_UFW_RULES="22/tcp                     ALLOW IN    10.8.0.0/24\\n",
                               **running)
        self.assertIn("ufw: 22/tcp from 10.8.0.0/24 already allowed", allowed.stdout)
        self.assertNotIn("ufw allow", self.logged())

    def test_sshd_listening_only_outside_the_networks_needs_attention(self):
        running = {"FAKE_SSH_INSTALLED": "1", "FAKE_SSH_RUNNING": "1"}
        vpn = self.run_ssh("--from", "10.8.0.0/24", FAKE_LISTEN="10.8.0.14:22", **running)
        self.assertEqual(vpn.returncode, 0, vpn.stdout + vpn.stderr)
        self.assertIn("Port 22: listens on 10.8.0.14:22", vpn.stdout)
        lan = self.run_ssh("--from", "10.8.0.0/24", FAKE_LISTEN="192.168.1.221:22", **running)
        self.assertEqual(lan.returncode, 1, lan.stdout + lan.stderr)
        self.assertIn("port 22 listens only on 192.168.1.221:22, none of them in 10.8.0.0/24", lan.stdout)


UBUNTU = os.environ.get("SETUP_SERVER_UBUNTU_IMAGE")
# The test containers share the host with running stacks: capped, removed when done.
DOCKER_RUN = ["docker", "run", "--rm", "--memory", "1g"]


@unittest.skipUnless(UBUNTU, "Set SETUP_SERVER_UBUNTU_IMAGE (e.g. ubuntu:24.04) to check on a real Ubuntu")
class RealUbuntuTest(unittest.TestCase):
    def test_check_runs_on_ubuntu_and_the_runner_java_is_installable(self):
        script = ("apt-get update -qq >/dev/null && apt-cache policy openjdk-25-jre-headless | grep -q 'Candidate: [0-9]' "
                  "&& echo JAVA_AVAILABLE; /setup-server/bin/prepare-host --check; true")
        result = subprocess.run([*DOCKER_RUN, "-v", f"{ROOT}:/setup-server:ro", UBUNTU, "bash", "-c", script],
                                capture_output=True, text=True, timeout=600)
        self.assertIn("JAVA_AVAILABLE", result.stdout, result.stderr)
        self.assertIn("would apt-get install", result.stdout)
        self.assertIn("Docker: missing", result.stdout)

    def test_install_ssh_installs_sshd_and_its_settings_take_passwords_only_inside_the_networks(self):
        # A stub systemctl (no systemd in the container); sshd -T shows what each source address gets, with a later
        # drop-in that allows passwords everywhere (as cloud-init writes) to prove the first value wins.
        script = """set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null && apt-get install -y -qq python3 iproute2 >/dev/null
mkdir -p /stubs && printf '#!/bin/sh\\ncase "$1" in is-*) exit 3;; esac\\nexit 0\\n' > /stubs/systemctl && chmod +x /stubs/systemctl
PATH=/stubs:$PATH /setup-server/bin/install-ssh --from 10.8.0.0/24 || true
echo 'PasswordAuthentication yes' > /etc/ssh/sshd_config.d/50-cloud-init.conf
for address in 10.8.0.230 192.168.1.5 127.0.0.1; do
    echo "$address $(sshd -T -C user=someone,host=h,addr=$address | awk '$1 == "passwordauthentication" {print $2}')"
done
"""
        result = subprocess.run([*DOCKER_RUN, "-v", f"{ROOT}:/setup-server:ro", UBUNTU, "bash", "-c", script],
                                capture_output=True, text=True, timeout=600)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("doing: apt-get install openssh-server", output)
        self.assertIn("10.8.0.230 yes\n192.168.1.5 no\n127.0.0.1 yes\n", output)

    def test_the_installed_runner_unit_verifies(self):
        # A stand-in archive (bin/start.sh) and a stub systemctl: the unit is checked by systemd-analyze.
        script = """set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null && apt-get install -y -qq systemd >/dev/null
useradd --system --create-home --home-dir /srv/setup-server --shell /bin/bash setup
mkdir -p /stubs /tmp/archive/bin
printf '#!/bin/sh\\nexit 0\\n' > /stubs/systemctl
printf '#!/bin/sh\\nexec java -jar runner.jar\\n' > /tmp/archive/bin/start.sh
chmod +x /stubs/systemctl /tmp/archive/bin/start.sh
tar -czf /tmp/runner.tar.gz -C /tmp/archive bin
PATH=/stubs:$PATH /setup-server/bin/install-runner --tarball /tmp/runner.tar.gz <<'DIALOG'
""" + RUN_COMMAND + """DIALOG
# verify only warns (exit 0) about a bad setting: any output is a finding.
systemd-analyze verify /etc/systemd/system/setup-server-runner.service >/tmp/verify.log 2>&1 || true
cat /tmp/verify.log; [ ! -s /tmp/verify.log ]
echo RUNNER_UNIT_VERIFIED
stat -c '%U %a %n' /etc/setup-server/runner.env
"""
        result = subprocess.run([*DOCKER_RUN, "-v", f"{ROOT}:/setup-server:ro", UBUNTU, "bash", "-c", script],
                                capture_output=True, text=True, timeout=600)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("RUNNER_UNIT_VERIFIED", output)
        self.assertIn("root 600 /etc/setup-server/runner.env", result.stdout)
        self.assertNotIn("s3cr3t", output)

    def test_the_github_runner_registers_through_real_sudo_and_its_unit_verifies(self):
        # A stand-in archive whose config.sh behaves like GitHub's on the points that matter here: it refuses
        # root and takes the token from ACTIONS_RUNNER_INPUT_TOKEN. Both runners' units then coexist.
        script = """set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null && apt-get install -y -qq systemd sudo >/dev/null
useradd --system --create-home --home-dir /srv/setup-server --shell /bin/bash setup
mkdir -p /stubs /tmp/archive/bin /tmp/bitbucket/bin
printf '#!/bin/sh\\nexit 0\\n' > /stubs/systemctl
cat > /tmp/archive/config.sh <<'CONFIG'
#!/bin/bash
[ "$(id -u)" != 0 ] || { echo "Must not run with sudo"; exit 1; }
[ "${ACTIONS_RUNNER_INPUT_TOKEN:-}" = """ + f'"{GITHUB_TOKEN}"' + """ ] || { echo "no token in the environment"; exit 1; }
case "$*" in *""" + GITHUB_TOKEN + """*) echo "token on the command line"; exit 1;; esac
echo "registered as $(id -un): $*"
echo '{}' > .runner
CONFIG
printf '#!/bin/sh\\nexit 0\\n' > /tmp/archive/bin/runsvc.sh
printf '#!/bin/sh\\necho dependencies installed\\n' > /tmp/archive/bin/installdependencies.sh
chmod +x /stubs/systemctl /tmp/archive/config.sh /tmp/archive/bin/*.sh
tar -czf /tmp/runner.tar.gz -C /tmp/archive .
printf '#!/bin/sh\\nexec java -jar runner.jar\\n' > /tmp/bitbucket/bin/start.sh
chmod +x /tmp/bitbucket/bin/start.sh
tar -czf /tmp/bitbucket.tar.gz -C /tmp/bitbucket bin
PATH=/stubs:$PATH /setup-server/bin/install-runner --tarball /tmp/bitbucket.tar.gz <<'DIALOG' >/dev/null
""" + RUN_COMMAND + """DIALOG
PATH=/stubs:$PATH /setup-server/bin/install-runner --provider github --tarball /tmp/runner.tar.gz \\
    --sha256 $(sha256sum /tmp/runner.tar.gz | cut -d' ' -f1) <<'PAGE'
""" + GITHUB_PAGE + """PAGE
for unit in setup-server-github-runner@bigsant.service setup-server-runner.service; do
    systemd-analyze verify /etc/systemd/system/$unit >/tmp/verify.log 2>&1 || true
    cat /tmp/verify.log; [ ! -s /tmp/verify.log ]
done
echo UNITS_VERIFIED
stat -c '%U %a %n' /srv/setup-server/github-runner/bigsant /srv/setup-server/github-runner/bigsant/.runner
! grep -rq """ + GITHUB_TOKEN + """ /srv /etc/systemd /etc/setup-server
echo TOKEN_NOWHERE
"""
        result = subprocess.run([*DOCKER_RUN, "-v", f"{ROOT}:/setup-server:ro", UBUNTU, "bash", "-c", script],
                                capture_output=True, text=True, timeout=600)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("registered as setup: --unattended --url https://github.com/BigSant", output)
        self.assertIn("UNITS_VERIFIED", output)
        self.assertIn("setup 750 /srv/setup-server/github-runner/bigsant\n", output)
        self.assertIn("TOKEN_NOWHERE", output)
        self.assertNotIn(GITHUB_TOKEN, output)


if __name__ == "__main__":
    unittest.main()


class MoveBitbucketSshTest(ScriptTest):
    """bin/move-bitbucket-ssh over build roots with old, new, GitHub and unreachable remotes (git stubbed)."""
    KEY = "ssh.bitbucket.org ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIIazEu89wgQZ4bqs3d63QSMzYVa0MuJ2e2gKTKqu+UUO\n"

    def setUp(self):
        super().setUp()
        self.calls = self.root / "git.calls"
        self.stub("git", f'echo "$*" >> {self.calls}\n'
                         'case "$1" in\n'
                         '  -C) case "$4" in "") echo origin;; set-url) echo "$6" > "$2/.git/origin";; *) cat "$2/.git/origin";; esac;;\n'
                         '  ls-remote) case " ${FAKE_UNREACHABLE:-} " in *" $3 "*) echo "Permission denied (publickey)." >&2; exit 128;; esac;;\n'
                         'esac\n')
        self.origins = {"a/app": "git@bitbucket.org:ws/a.git", "b/app": "ssh://git@bitbucket.org/ws/b.git",
                        "c/app": "git@ssh.bitbucket.org:ws/c.git", "d/app": "git@github.com-own.d:own/d.git",
                        "d/app/public": "git@bitbucket.org:ws/code.git"}
        for path, url in self.origins.items():
            (self.root / f"srv/projects/{path}/.git").mkdir(parents=True)
            (self.root / f"srv/projects/{path}/.git/origin").write_text(url + "\n")
        (self.root / "srv/.ssh").mkdir(parents=True)
        (self.root / "srv/.ssh/known_hosts").write_text(self.KEY)

    def move(self, *arguments, root=False, **env):
        path = f"{self.fake_root()}:{self.bin}" if root else str(self.bin)
        env = {"SETUP_SERVER_USER": getpass.getuser(), "FAKE_UNREACHABLE": "git@ssh.bitbucket.org:ws/code.git", **env}
        return self.run_script("move-bitbucket-ssh", *arguments, PATH=f"{path}:{os.environ['PATH']}", **env)

    def origin(self, path):
        return (self.root / f"srv/projects/{path}/.git/origin").read_text().strip()

    def test_check_reads_the_new_urls_and_changes_nothing(self):
        result = self.move("--check")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("would move " + str(self.root) + "/srv/projects/a/app (origin): git@bitbucket.org:ws/a.git -> git@ssh.bitbucket.org:ws/a.git", result.stdout)
        self.assertIn("ssh://git@bitbucket.org/ws/b.git -> ssh://git@ssh.bitbucket.org/ws/b.git", result.stdout)
        self.assertIn("git@ssh.bitbucket.org:ws/code.git does not answer; it stays git@bitbucket.org:ws/code.git", result.stdout)
        self.assertIn("would move 2, already on ssh.bitbucket.org 1, could not move 1", result.stdout)
        self.assertEqual({path: self.origin(path) for path in self.origins}, self.origins)
        self.assertNotIn("set-url", self.calls.read_text())

    def test_a_run_moves_what_answers_and_leaves_the_rest(self):
        result = self.move(root=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.origin("a/app"), "git@ssh.bitbucket.org:ws/a.git")
        self.assertEqual(self.origin("b/app"), "ssh://git@ssh.bitbucket.org/ws/b.git")
        self.assertEqual(self.origin("c/app"), "git@ssh.bitbucket.org:ws/c.git")
        self.assertEqual(self.origin("d/app"), "git@github.com-own.d:own/d.git", "GitHub is not touched")
        self.assertEqual(self.origin("d/app/public"), "git@bitbucket.org:ws/code.git", "an unreachable one stays")
        again = self.move(root=True, FAKE_UNREACHABLE="")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("moved 1, already on ssh.bitbucket.org 3, could not move 0", again.stdout)

    def test_without_the_new_host_key_or_root_nothing_moves(self):
        (self.root / "srv/.ssh/known_hosts").write_text("")
        refused = self.move(root=True)
        self.assertEqual(refused.returncode, 65, refused.stdout + refused.stderr)
        self.assertIn("run sudo bin/prepare-host first", refused.stderr)
        (self.root / "srv/.ssh/known_hosts").write_text(self.KEY)
        self.assertEqual(self.move(SETUP_SERVER_USER="someone-else").returncode, 77)
        self.assertEqual(self.origin("a/app"), "git@bitbucket.org:ws/a.git")

    def test_under_a_directory_it_moves_your_own_clones(self):
        clones = self.root / "Projects"
        for name, url in (("shop", "git@bitbucket.org:ws/shop.git"), ("tool", "git@github.com:me/tool.git")):
            (clones / name / ".git").mkdir(parents=True)
            (clones / name / ".git/origin").write_text(url + "\n")
        home = self.root / "home"
        (home / ".ssh").mkdir(parents=True)
        missing = self.move("--under", str(clones), HOME=str(home))
        self.assertEqual(missing.returncode, 65, missing.stdout + missing.stderr)
        self.assertIn("ssh-keyscan -t ed25519 ssh.bitbucket.org", missing.stderr)
        (home / ".ssh/known_hosts").write_text(self.KEY)
        result = self.move("--under", str(clones), HOME=str(home), SETUP_SERVER_USER="nobody-needed")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((clones / "shop/.git/origin").read_text().strip(), "git@ssh.bitbucket.org:ws/shop.git")
        self.assertEqual((clones / "tool/.git/origin").read_text().strip(), "git@github.com:me/tool.git")
        self.assertEqual(self.origin("a/app"), "git@bitbucket.org:ws/a.git", "the build roots are another run")
