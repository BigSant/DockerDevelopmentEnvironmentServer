# Server OPS – preparing the build server and targets

**Server OPS** (**OPS** for short) is the name of the system: CI/CD, SSH access, backups and server status in one
place; it used to be called setup-server. The technical names stay the old ones so that changing them does not require
a migration on every server: the clone directory `~/setup-server`, the services `setup-server-*`, the paths `/etc/setup-server`,
`/usr/local/lib/setup-server`, `/srv/setup-server`, the variables `SETUP_SERVER_*`.

Scripts that prepare an Ubuntu server for setup v2 projects. This server is at the same time the
**build server** (Bitbucket Pipelines and/or GitHub Actions self-hosted runners, building images and
releases) and the **target** (the project containers run there). Deploys are controlled in Bitbucket or GitHub,
while the work is done by the runner on this server, so no cloud build minutes are used. Both runners can
run on the same server together.

The first server is the VPN server (Ubuntu Desktop), the first project is alpha.local.

## What it sets up

| Script | What it does |
| --- | --- |
| `bin/prepare-host` | Packages (`git`, `make`, `rsync`, `python3`, OpenJDK 25 for the runner), Docker with Compose (if missing – from download.docker.com; an existing Docker is left unchanged), the `setup` account with the Docker group, the `/srv/setup-server` directories, the git key, the shared setup checkout. |
| `bin/install-runner` | Bitbucket Linux Shell runners as systemd services of the account `setup`: the first `setup-server-runner`, every further one `setup-server-runner@<name>` (several side by side, each runs one step at a time; `--list`, `--remove --name NAME`); with `--provider github` – the GitHub Actions runner, service `setup-server-github-runner@<scope>` (one per organization or repo). |
| `bin/add-project` | The project build directory `/srv/setup-server/projects/<repo name>`: the environment repo `app/`, a separate code repo `app/public/`; monorepo (`--monorepo`) – the repo itself is the build directory. A GitHub repo – with its own deploy key. |
| `bin/remove-project` | Removes a project build directory; DB backups and the deploy history – only with `--with-backups`; it does not delete a directory used by a running container. |
| `bin/update` | Updates this Server OPS checkout and the shared setup checkout to the given tag, checks health, and on failure returns both to their previous commits. It does not restart the runner service. |
| `bin/install-auto-update` | Installs a one-minute systemd timer for the administrator's two existing `master` clones: only after a successful GitHub CI, without touching local work. It also works on a manually prepared CachyOS; it does not need `prepare-host`. |
| `bin/install-backups` | DB backups: nightly (`setup-server-backup.timer`, according to the table registry) and weekly full (`setup-server-backup-full.timer`, the data of all tables); a nightly file backup (`setup-server-backup-files.timer`, the project's `BACKUP_FILE_PATHS` paths from the target); the command `/usr/local/sbin/setup-server-backup` (a copy of `bin/backup-projects`) and a sudo rule "backup now" for the pipeline. How often each project environment is backed up (or DB full only, or not at all): `bin/backup-projects --set`, the backup policy (step 6). |
| `bin/backup-remote` | Manage SSH destinations, new project defaults, bulk assignments and verified rsync deliveries. See [Remote backup copies](#remote-backup-copies). |
| `bin/backup-import` | A DB dump handed over by someone (`mysqldump … \| gzip`) stored as one environment's backup of a project (`fresh-<env>-<time>Z.sql.gz` in its build root), for a project whose environment has no target here yet, so a test session with `db=backup:<env>` finds it. See *Test environments*. |
| `bin/install-ssh` | SSH from the VPN: `openssh-server` (Ubuntu Desktop does not have it), started and starting after a reboot, settings `/etc/ssh/sshd_config.d/10-setup-server.conf` – from the given networks and from this server only with a key, no password; with ufw enabled – an allow rule for those networks. Needed for `make db-pull` and the web UI tunnel. |
| `bin/add-backup-key` | A developer's SSH key for downloading DB backups (`make db-pull`) – only for the allowed project environments (`--pull PROJECT:ENV=db`, `=fresh` – also to order a new backup, `make db-pull fresh=1`; `--pull-all` – all projects): only from the given network (VPN), only the command `/usr/local/sbin/setup-server-backup-pull` (a copy of `bin/backup-pull`), no shell and no Docker. With `--grant PROJECT:ENV=LEVEL` – also access to that project's target through this server (`make ssh`), via `/usr/local/sbin/setup-server-access` (a copy of `bin/server-access`). |
| `bin/tool-access` | Who opens the projects' browser tools (pma, cron, mailpit, backup, metrics, the project's `PROXY_TOOLS`) and from which addresses: a key name with a password set by the administrator and the allowed project environments, this server's addresses. A change on the target takes effect immediately (setup 3.6.0+ `make tool-access`). See "Tool access". |
| `bin/install-metrics` | The worker's Prometheus `/metrics`: systemd service `setup-server-metrics` (account `setup`, read-only), the command `/usr/local/sbin/setup-server-metrics` (a copy of `bin/worker-metrics`), settings `/etc/setup-server/metrics.env`. |
| `bin/install-ui` | The web UI in a browser (only `127.0.0.1`, through an SSH tunnel or a reverse proxy under `--allowed-hosts` names): service `setup-server-ui` (a separate account `setup-ui`), the command `/usr/local/sbin/setup-server-ui` (a copy of `bin/web-ui`), command copies in `/usr/local/lib/setup-server/bin/`, a sudo rule, settings `/etc/setup-server/ui.env`. |
| `bin/move-bitbucket-ssh` | Moves the build directories' Bitbucket remotes from `bitbucket.org` to `ssh.bitbucket.org` (Bitbucket SSH address since 2026-11-12); it moves them only when the new address responds. See "Bitbucket SSH address". |
| `bin/server-status` | Server status in JSON (read-only): services, timers, versions, disk, projects, containers. The web UI uses it; it can also be run by hand. |

All scripts are idempotent and can be repeated. With `--check` they only show what they would change
and change nothing. Run them with `--check` first.

```text
~/setup-server/                 this repo, the administrator's clone (the scripts are run from it)
/srv/setup-server/              home of the setup account
├── setup/                      the shared setup checkout (on servers – on a release tag)
├── projects/<name>/app/        the project build directory (BUILD_ROOT = projects/<name>)
│   └── .generated/backups/     DB backups: worker-<env>-<UTC time>Z.sql.gz – nightly and "backup now",
│                               full-<env>-…Z – weekly full, fresh(-full)-<env>-…Z – developers' "fresh";
│                               files-<env>-…Z.tar.gz – file backups (BACKUP_FILE_PATHS), .files-<env>/ – their mirror
├── runner/current/             the Bitbucket runner version; runner/temp – its work directory
├── github-runner/<scope>/      the GitHub runner (organization `bigsant`, repo `bigsant.<repo>`); _work – work directory
├── ui-actions.log              the web UI action log (setup-ui, 0640)
├── backup-pulls.log, access.log   developer key requests: backups and access to targets
├── access-sessions/<key>/      what was captured in interactive sessions (input, 0600; kept 180 days)
├── .ssh/id_ed25519             the git key (read-only): the setup repo and Bitbucket projects
└── .ssh/github-<owner>.<repo>  a GitHub project deploy key (read-only); host aliases (GitHub keys, SSH ports) – .ssh/config
/etc/setup-server/runner.env    the Bitbucket runner's OAuth credentials (root, 0600)
/etc/setup-server/metrics.env   the worker's /metrics address, allowed addresses and an optional token (root, 0600)
/etc/setup-server/ui.env        the web UI's first administrator login (password hash) and Bitbucket tokens (root, 0600)
/usr/local/lib/setup-server/bin/   command copies the web UI runs via sudo (root)
```

## Steps

1. **On the server**, clone this repo and check the machine:

   ```bash
   git clone git@github.com:BigSant/DockerDevelopmentEnvironmentServer.git ~/setup-server
   cd ~/setup-server
   bin/prepare-host --check
   ```

   The preview shows the Ubuntu version, RAM, free space, missing packages, whether Docker is present and
   whether Compose is new enough, and also what the script would create. The runner needs **≥ 8 GB RAM**
   and **OpenJDK 25**.

2. **Prepare** (needs sudo):

   ```bash
   sudo bin/prepare-host --setup-ref v2.0.0
   ```

   At the end the public git key is shown. Add it **read-only** to the setup repo (GitHub,
   deploy key) and to every Bitbucket project repo (Access keys); a GitHub project repo gets its own
   key (see step 4). Then run the script once
   more: it will clone setup. The `bitbucket.org`, `ssh.bitbucket.org` and `github.com` SSH host keys are written only when
   the scanned key's fingerprint matches the one published by the service (they are recorded in the script with links to
   the GitHub and Atlassian pages); otherwise the key is not written and "Needs attention" is shown.

3. **Runner.** Bitbucket: *Repository (or Workspace) settings → Runners → Add runner → Linux
   Shell*, add the label `setup.build`. **Do not run** the dialog's commands – the script will ask for
   the values in them one by one:

   ```bash
   sudo bin/install-runner --check   # asks for the values, changes nothing
   sudo bin/install-runner           # asks for the same values, installs
   ```

   It asks for: the download link (the whole `curl …` line can be pasted), `accountUuid`,
   `repositoryUuid` (for a workspace runner – Enter), `runnerUuid`, `OAuthClientId`, `OAuthClientSecret`
   (not shown while typing). You can also paste `--accountUuid {…}` – only the value is taken; an empty value is
   an error. The archive is taken only from `product-downloads.atlassian.com` (another one can be given with `--tarball`).
   The whole dialog text can also be fed through stdin (`sudo bin/install-runner < dialog.txt`).

   The OAuth credentials are written only to `/etc/setup-server/runner.env` (root, 0600); do not copy the dialog text
   anywhere else. While the runner is running, `OAuthClientId` and `OAuthClientSecret` on this server
   are readable (that is how Atlassian built it):

   - **on the command line**: systemd passes them to `start.sh` as arguments, and it passes them to the `java` process as
     `-D…` parameters; `ps` and `/proc/<PID>/cmdline` show them to **all** accounts on the server;
   - **in the environment** (`RUNNER_ARGS` from the root file): `/proc/<PID>/environ` is readable by the `setup` account, and so by
     all of its processes, **including pipeline steps**.

   `start.sh` (6.x) also accepts the values from environment variables (`OAUTH_CLIENT_SECRET` etc.), it has no configuration
   file, but it still passes them to the `java` process on the command line, so that would hide nothing –
   the argument method is kept. Because of this, do not let accounts onto this server that must not see these credentials.

   After a minute the runner must be **ONLINE** in Bitbucket. **Several Bitbucket runners** run side by side on one worker,
   each one pipeline step at a time, so more runners run more steps in parallel. The first keeps the service
   `setup-server-runner` (`/srv/setup-server/runner`, `/etc/setup-server/runner.env`; an older install is this one and is
   left as it is – nothing to migrate). The dialog of a **new** runner (another runnerUuid) **adds** one,
   `setup-server-runner@<name>` (`/srv/setup-server/bitbucket-runner/<name>`, `/etc/setup-server/runner-<name>.env`, its own
   working directory): `--name NAME`, else `r-<the runnerUuid's first 8 digits>`. The dialog of a runner already here (the
   same runnerUuid) **replaces only that one**. `sudo bin/install-runner --list` shows them all, `--remove --name NAME`
   removes one (without `--name` – the first). Prefer **workspace** runners (*Workspace settings → Pipelines → Workspace
   runners → Add runner*, Linux Shell, label `setup.build`; `repositoryUuid` – Enter): all repos of the workspace use them,
   while a repository runner serves only its own. One more parallel slot = one more workspace runner with the same label.
   Bitbucket has no public API for creating a runner (only an internal, unsupported one).

   **Parallel steps and the deploy lock.** setup holds one lock per project environment
   (`.generated/release/<env>/deploy.lock`) for a whole pipeline step: two steps of the same environment wait for each other.
   Steps of different projects run in parallel safely. Two steps of **the same project in different environments** (e.g.
   `deploy-stage` and `deploy-production` at once) share one build root, and each checks out its own commit there: do not run
   them at the same time until setup also locks the build root.

   **GitHub Actions runner** (for projects on GitHub; it runs alongside the Bitbucket runner and does not touch it).
   GitHub: *organization* (recommended: one runner for all of the organization's repos) or *repo
   Settings → Actions → Runners → New self-hosted runner*, Linux. An organization runner needs
   organization owner rights, a repo one – repo administrator rights. **Do not run** the page's commands:

   ```bash
   sudo bin/install-runner --provider github --check   # asks for the URL and token, changes nothing
   sudo bin/install-runner --provider github           # asks for the same values, installs
   ```

   It asks for: the organization or repo URL (the `--url` value, e.g. `https://github.com/BigSant` or
   `https://github.com/BigSant/<repo>`) and the registration token (the `--token` value, not shown while typing).
   The whole page text can also be fed through stdin (`sudo bin/install-runner --provider github < page.txt`) –
   only `--url` and `--token` are taken from it. The token **is valid for an hour** and registers once: when it expires –
   refresh the page and take a new one. The API also issues it (`POST /orgs/{org}/actions/runners/registration-token`,
   `admin:org`; `POST /repos/{owner}/{repo}/actions/runners/registration-token`).

   - **Archive** – the version pinned in the script (2.338.0) from the `github.com/actions/runner` releases; it is installed only
     if the SHA-256 matches (recorded in the script, the same as on the release page). Another version – `--tarball URL --sha256 HASH`.
     A newer version offered on the page is only shown: the runner updates itself.
   - **Labels.** GitHub itself adds `self-hosted`, `Linux`, `X64`, the script – `setup.build`. Workflow jobs:
     `runs-on: [self-hosted, linux, setup.build]` (the runner must have all the listed labels). `--no-default-labels`
     is not used: `self-hosted` would then be just a custom label, and `X64` does no harm.
   - **Name** on GitHub – the server name (`hostname -s`), another one – `--name`. It registers with `--replace`: when the
     server is reinstalled, the same name replaces the old registration.
   - **Where.** Each scope (organization or repo) is a separate directory `/srv/setup-server/github-runner/<scope>`
     (`bigsant`, `bigsant.<repo>`) and a separate service `setup-server-github-runner@<scope>` (one systemd template
     `setup-server-github-runner@.service`). For another organization or repo – the same script with another URL.
     The service runs as the `setup` account with the same `SETUP_SERVER_ROOT` and `SETUP_DIRECTORY` as Bitbucket's.
   - **Several runners for one scope.** One runner runs one job at a time; GitHub hands a queued job
     to any free runner with those labels. For parallel work –
     `--instance N --name <another name>` (N from 2 to 9): scope `<scope>.N`, directory
     `github-runner/<scope>.N`, service `setup-server-github-runner@<scope>.N`. The name is required and must differ:
     with the same name `--replace` would take over the first runner's registration, so an already registered name
     is rejected here. Metrics, status and the UI see the new directories by themselves.
   - **Run again** with an already registered scope (`.runner` exists) – it neither downloads nor registers,
     and does not ask for a token: it writes the unit and starts the service if it is not running. It does not restart a running one; if the
     unit changed it shows `sudo systemctl restart …` – run it when no job is running.
   - **Token** is never written or shown: `config.sh` (it refuses to run as root, so it is run as the
     `setup` account) gets it through the environment variable `ACTIONS_RUNNER_INPUT_TOKEN`, not on the command line.
     Once registered, the runner keeps its credentials in its own directory (0750; `.runner`, `.credentials`, the private key
     `.credentials_rsaparams` – 0600): the `setup` account reads them, and so do the jobs (like the Bitbucket OAuth credentials).
     There is no root file: the runner runs as the `setup` account and needs them itself.
   - **Updating.** The runner updates itself (GitHub's default; a runner not updated within 30 days of a new version
     no longer gets jobs from GitHub): it replaces `bin/` in its directory, and the service runs `bin/runsvc.sh`, so after a restart –
     the new version. The main process (`runsvc.sh`) stays the same, so the `bin/update` check is not affected.
   - **Why not GitHub's `svc.sh install setup`:** its unit name depends on the registration
     (`actions.runner.<…>.service`), and the pipelines need `SETUP_SERVER_ROOT`/`SETUP_DIRECTORY`. The own unit
     repeats the GitHub template (`KillMode=process`, `KillSignal=SIGTERM`, `TimeoutStopSec=5min` – a running job
     finishes cleanly) and adds `Restart=on-failure`.
   - **Why not `--ephemeral`:** such a runner does one job and unregisters, the next one needs a new
     registration (a token from the API with a PAT or a GitHub App). The build directories persist between jobs anyway.
   - **Access.** An organization runner goes into the *Default* runner group; by default the group's runners
     are used only by **private** repos. Do not allow a self-hosted runner for public repos: GitHub warns that anyone can
     open a pull request and run their code on this server.

   After a minute the runner must be **Idle** on GitHub. To check: `systemctl status setup-server-github-runner@bigsant`,
   `journalctl -u setup-server-github-runner@bigsant -n 50`. To remove – `sudo bin/install-runner --provider github
   --remove --scope <scope> [--check]` (or *Runners* in the UI): stops and disables the service, deletes
   `/srv/setup-server/github-runner/<scope>`. GitHub's *Runners → runner → Remove* command fed through stdin
   (`./config.sh remove --token …`, the token is valid for an hour) also unregisters the runner on GitHub; without it GitHub shows it as
   *Offline* until you remove it there. The command does not remove a runner that is running a job (its `Runner.Worker` process) (`75`);
   if GitHub refuses to unregister – the runner stays stopped, but nothing is deleted. A Bitbucket runner –
   `sudo bin/install-runner --remove [--name NAME]`: its service, its directory and env file (the first: its unit, `runner.env`
   and `/srv/setup-server/runner`); the others keep running (remove it in Bitbucket yourself).

4. **Project:**

   ```bash
   sudo bin/add-project --target local git@ssh.bitbucket.org:example-team/alpha_shop.git
   sudo bin/add-project --target prod=ssh://deploy@shop.example/home/deploy/shop git@ssh.bitbucket.org:example-team/beta_docker.git git@ssh.bitbucket.org:example-team/beta.git
   ```

   The build directory is named after the repo (`/srv/setup-server/projects/alpha_shop`), so
   the pipeline finds it by itself: `BUILD_ROOT=${BUILD_ROOT:-$SETUP_SERVER_ROOT/projects/$BITBUCKET_REPO_SLUG}`
   (`SETUP_SERVER_ROOT` is passed by the runner service, `BITBUCKET_REPO_SLUG` – by Bitbucket). The repository
   variable `BUILD_ROOT` is needed only when another name is given (`add-project NAME URL`). Put the passwords
   into Deployment variables (Secured). Every pipeline step must have
   `runs-on: [self.hosted, linux.shell, setup.build]`, otherwise it would run in the Bitbucket cloud and use
   minutes. The step script must start with `unset DOCKER_HOST`: Bitbucket sets
   `DOCKER_HOST=tcp://localhost:2375` for its cloud docker service, while on a shell runner Docker is the server's
   own (a unix socket) – otherwise `docker` and `make release/deploy` do not find the daemon.

   **Where it deploys (the target)** is the server's knowledge, not the project's. `add-project` writes it into the build directory's
   `target.env` (setup 2.6.0+ adds it to `env/<env>.env` during every deploy), and the project's
   `env/*.env.example` no longer mentions `DEPLOY_CONTEXT`, `DEPLOY_SSH`, `DEPLOY_PATH`, `APP_UID`, `APP_GID` (setup
   rejects such an example):

   ```bash
   sudo bin/add-project --target local git@ssh.bitbucket.org:example-team/alpha_shop.git   # this server
   sudo bin/add-project --target prod=ssh://deploy@shop.example/home/deploy/shop git@ssh.bitbucket.org:example-team/beta_docker.git
   ```

   - **The target is always given:** a new project without `--target` is not created (nothing is cloned).
   - **`local`** – this server (`DEPLOY_CONTEXT=default`), the project root is the build directory,
     the containers run as the `setup` account (its `APP_UID`/`APP_GID`).
   - **`local:/PATH`** – this server, but the project root is in another directory (e.g. `local:/home/name/Projects/alpha`),
     not inside `SETUP_SERVER_ROOT` (checked after resolving symlinks).
     The script creates a missing directory for the `setup` account (0750); an existing one must be writable by it. Files and containers –
     belong to the `setup` account. The deploy copies the code there, and setup 2.7.0+ also the environment files the containers mount
     (`config/` etc.). If the files must belong to the directory owner, use `ssh://OWNER@localhost/PATH`
     (then the copying is done and the containers run under that user; it needs the `setup` key and the `docker` group).
   - **`ssh://USER@SERVER[:PORT]/PATH`** – another server: the `setup` account connects with its key
     (`/srv/setup-server/.ssh/id_ed25519`; if it cannot – the script shows the key that has to be put into
     `USER`'s `authorized_keys`, and stops), checks Docker and whether `PATH` is writable, takes over the user's
     `id -u`/`id -g` and creates the Docker context `setup-<name>[-<env>]`. A new host key is written
     on the first connection (it is shown). SSH on another port than 22 (`ssh://USER@SERVER:2022/PATH`): the script adds
     the host alias `SERVER-port2022` (`HostName`, `Port`) to the account's `.ssh/config` and writes
     `DEPLOY_SSH=USER@SERVER-port2022`, so the deploy, the Docker context, rsync, backups, developer access and test sessions –
     all of them run `ssh` as the `setup` account – reach that port without a setting of their own.
   - **`files:ssh://USER@SERVER[:PORT]/PATH`** – a server **without Docker** (a client's server): this worker still builds the release
     in its Docker build container (and may test it there), but a deploy copies only the code there (rsync over SSH, the
     account's key, as for `ssh://`); nothing runs in containers there. **`PATH` is the shop's code root** – the directory
     its web server serves (e.g. `/home/USER/domains/example.com/public_html/shop`): setup 7.0.0+ copies the code straight
     into it and creates nothing else there (no `app/<env>/public`; the deploy history stays here). Refused: `/`, system and
     shared directories (`/home`, `/var/www`, `/srv`, …), a home directory itself, a `PATH` ending in `/app`. A first deploy
     into a directory that already holds a shop lists the files it replaces and deletes nothing; `DEPLOY_PROTECTED_PATHS`
     must name everything there outside Git that a deploy must not overwrite (uploads, `.env`, `.user.ini`, sitemaps, …).
     A files target deployed with setup before 7.0.0 has its code in `PATH/app/<env>/public`: register that directory as its
     `PATH` before the next deploy (nothing moves). The script logs in as `USER`, checks that `PATH`
     exists (or creates it) and is writable and that `rsync` is installed there – no Docker check, no Docker context, no
     `APP_UID`/`APP_GID` (the files belong to `USER`). It writes:

     ```
     DEPLOY_MODE=files
     DEPLOY_SSH=USER@SERVER
     DEPLOY_PATH=/PATH
     ```

     **`files:local:/PATH`** – the same into a directory of this server (`DEPLOY_MODE=files` and `DEPLOY_PATH` only; created for the
     `setup` account like `local:/PATH`, not the build directory; `rsync` must be installed here), handy for testing. A files
     target has no Docker and no secret store, but its database is still backed up: dumped on the target over the same SSH,
     with DB settings a deployment step stores (see "A files deploy target" under "DB backups"); its files backups
     (`BACKUP_FILE_PATHS`) work as for any target. Changing a target from `ssh://` to `files:ssh://` removes the stale Docker context `setup-<name>[-<env>]`
     (`--check` says it would); registering `ssh://` again creates it as before. What setup skips for such a target is in its own
     documentation.
   - **`--tests-only`** registers a project without a deployment target. Test sessions use the shared
     `TEST_HOSTS` pool. `--remove-target test NAME` removes a legacy test target file.
   - **`stage=…` / `prod=…` / `demo=…`** – one environment only (`target.<env>.env`, wins over the shared `target.env`),
     when stage and prod are on different servers, or for an extra environment (see "Extra environments"). `--target` can be repeated.
   - **Stage and prod on the same server – each in its own directory:** `--target stage=local:/PATH/stage --target
     prod=local:/PATH/prod`. With a single `local` both environments use the build directory, and its containers mount the environment
     files (`config/` etc.) directly from it: every stage deploy switches the build directory to its own commit, so
     prod would pick up the stage commit's files. With separate directories each environment gets its own copy of the deployed commit.
   - Run again without `--target` it does not change the target (neither `target.env` nor `target.<env>.env`); with `--target` –
     it overwrites it. `remove-project` removes both the build directory (with `target*.env`) and the project's Docker contexts.
   - **One environment's own target goes** with `sudo bin/add-project [--check] --remove-target ENV --name NAME` (or
     `--remove-target ENV NAME`; no URLs, not with `--target`/`--shared-key`/`--monorepo`): it deletes `target.<env>.env`
     (and the Docker context `setup-<name>-<env>` of a remote one), and the environment then deploys to the shared `target.env`.
     The shared `target.env` is never removed this way, and the command refuses when there is no shared `target.env` (the environment
     would have no target – register another with `--target ENV=…` first), when the environment has no file of its own, or when it is
     a symlink. `--check` shows the file with its `DEPLOY_*` values and the shared target that takes over; the UI's project page offers it too.
   - **The deploy branch moves** with `sudo bin/add-project [--check] --deploy-branch BRANCH --name NAME` (or `… BRANCH NAME`;
     no URLs, not with `--target`/`--remove-target`/`--shared-key`/`--monorepo`): the environment clone's `origin/HEAD`
     (`app/`, or the build directory itself for a monorepo) becomes `refs/remotes/origin/BRANCH`. That is the branch the UI's
     deploy forms default to, the one test sessions trust (a session's `env_ref` defaults to it) and the `branch` the
     project page and `GET /api/v1/projects/NAME` show; the clone gets it once (`git clone`) and nothing moves it later, so a
     project whose working branch changed keeps testing the old one until this is run. As the `setup` account it fetches
     that branch from `origin`, then runs `git remote set-head origin BRANCH`; `--check` asks `origin` (`git ls-remote`) and
     says what would move. It refuses (code 65) a branch `origin` does not have (listing those it has), `origin/BRANCH` or
     `refs/…` (give the name as `origin` has it), and (code 75) while a deploy of the project holds its
     `.generated/release/<env>/deploy.lock` (read from `/proc/locks`, never taken). The API: `POST /api/v1/projects/NAME/branch`.

   **GitHub project:**

   ```bash
   sudo bin/add-project --target local git@github.com:BigSant/<environment-repo>.git [git@github.com:BigSant/<code-repo>.git]
   ```

   A GitHub deploy key works for **only one** repo, and the account key `id_ed25519` is already the setup repo's deploy key. So
   every GitHub SSH URL gets its own key `/srv/setup-server/.ssh/github-<owner>.<repo>` and a host alias
   `github.com-<owner>.<repo>` in the account's `.ssh/config` (`IdentitiesOnly yes`, the same `github.com`
   host key is checked), and the clone goes through it. The first time the script creates the key, shows it and the link
   `https://github.com/<owner>/<repo>/settings/keys` and stops (code 1): add it (*Add deploy key*,
   "Allow write access" **not enabled**) and run the same command again. If there is a "machine user" account whose
   key (the account's `id_ed25519`) reads all repos – `--shared-key`: the clone uses it, through the given URL.

   `--access` (the web UI and the API always give it) first makes sure the account's key reads every repository
   (`git ls-remote`) and every submodule the environment repo's `.gitmodules` names (a relative URL such as
   `../test-framework.git` against the environment repo's), before anything is cloned: a shallow copy without a
   checkout reads `.gitmodules` when there is no clone yet. One it cannot read stops it with code 1 and the key to let
   in (Bitbucket: an access key of the repository or the workspace). A GitHub repository with a deploy key of its own
   is checked by that key's step instead.

   The build directory is the repo name in lowercase, so the workflow finds it by itself:
   `BUILD_ROOT=${BUILD_ROOT:-$SETUP_SERVER_ROOT/projects/<repo name in lowercase>}` (in bash:
   `repository=${GITHUB_REPOSITORY#*/}` and `${repository,,}`; `SETUP_SERVER_ROOT` is passed by the runner service).
   Under another name – the Actions variable `BUILD_ROOT`. Passwords – GitHub environment secrets. The job must have
   `runs-on: [self-hosted, linux, setup.build]`. `unset DOCKER_HOST` is not needed: GitHub does not set it.

   **A repo name with a dot** (`gamma.example`) is not a valid NAME (only `a-z`, `0-9`, `_`, `-`): the script stops and
   suggests a name. Give it as `--name gamma` (or `gamma` before the URL). The build directory then does not match the repo
   name: the workflow writes it itself (`${SETUP_SERVER_ROOT}/projects/gamma`) or gets it through the Actions variable `BUILD_ROOT`.

   **A monorepo GitHub project** – one repo containing both the DDE environment `app/` and the code `app/public/` (e.g.
   `example-team/gamma.example`). On this server (`SETUP_SERVER_ROOT=/home/user/Projects/runtime/setup-server`, account
   `tomas`):

   ```bash
   sudo SETUP_SERVER_ROOT=/home/user/Projects/runtime/setup-server SETUP_SERVER_USER=tomas \
       bin/add-project --check --monorepo \
       --target stage=local:/home/user/Projects/runtime/gamma/stage \
       --target prod=local:/home/user/Projects/runtime/gamma/prod \
       --name gamma git@github.com:example-team/gamma.example.git
   # then the same without --check: the first time it stops at the deploy key (see above), after adding it – once more
   ```

   - `--monorepo` clones the repo **as the build directory** (`projects/gamma/`), not into `app/` (otherwise it would be `app/app/`).
     The repo must have `app/Makefile`; any other repo is rejected and nothing is left behind. No code repo URL is given – the code is already in
     `app/public/`. `--check` shows the clone and the targets without changing anything.
   - **The target – its own `local:/PATH` (or `ssh://`) for each environment.** `local` (the build directory itself) is
     rejected with `--monorepo`: the build directory is a repo clone that every deploy switches to its own commit.
     So with `--monorepo`:
     - every `--target` has the environment in front (`stage=`, `prod=`); a shared `target.env` is not accepted;
     - the paths are compared the way the deploy will reach them: symlinks are resolved (a part of the path that does not exist yet – from
       the nearest existing parent directory). A directory inside the build directory or inside `SETUP_SERVER_ROOT` (also through a symlink) is
       rejected;
     - two environments cannot deploy to the same place or inside each other – this is also checked against already written
       `target.<env>.env`.

     The script creates missing directories for the `SETUP_SERVER_USER` account (0750), only after checking all targets.
   - `target.stage.env` and `target.prod.env` lie in the clone's root; they are written into the clone's `.git/info/exclude`, so
     `git status` stays clean. A repo whose root tracks (`git`) `target.env` or `target.*.env` is rejected: a checkout
     would overwrite them with the repo's tracked files.
   - Run again, the clone is kept (the same `origin` and `app/Makefile` are checked). A build directory with
     separate repos (`app/.git`) is not turned into a monorepo (first `bin/remove-project`), and a monorepo clone is not
     accepted without `--monorepo`.
   - Then in the project: `app/env/stage.env.example`, `app/env/prod.env.example` (without `DEPLOY_*`), GitHub environments
     `staging`/`production` with secrets and a runner for this repo (`bin/install-runner --provider github`, scope
     `example-team.gamma.example`). Backups, metrics, the overview and `remove-project` read a monorepo build directory like any
     other (the environment – `app/`).

   **example-app deployments** (example-app's `docs/development-delivery-contract.md`) go only through GitHub: example-app runs the project's
   `deploy.yml` (`workflow_dispatch` with `operation` `deploy|status`, `environment` `stage|prod`, `sha`, `attempt_id`,
   `request_id`, `expected_live`, `health_paths`; name `example-app <operation> <environment> <request_id>`), the job on this
   server's runner runs `make -C <build directory>/app pipeline-deploy`, and returns the status as the artifact
   `example-app-<request_id>` (`dde-deploy-status/v1`, setup's `make deploy-status`). Server OPS gives it only the build
   directory, the targets and the runner; example-app gets no server, SSH or Docker access.

5. **Removing a project:**

   ```bash
   ls /srv/setup-server/projects/
   sudo bin/remove-project --check alpha_shop    # shows the size, backups, deploy history
   sudo bin/remove-project alpha_shop
   ```

   If the directory holds DB backups or deploy history (`app/.generated` or in the older layout
   `app/docker/.generated`), `--with-backups` is needed – then the backups and the rollback are lost. The script does not delete
   a directory used by a running container.

6. **DB backups: nightly and weekly full** (the worker, not Bitbucket):

   ```bash
   sudo bin/install-backups --check          # units and what it would back up tonight; changes nothing
   sudo bin/install-backups                  # installs; --at 03:30 and --full-at "Sun 04:30" – the times (defaults)
   ```

   | Backup | Timer | What it contains | Files | Kept |
   | --- | --- | --- | --- | --- |
   | Nightly | `setup-server-backup.timer`, daily `--at` | according to the table registry: the structure of all tables, the data of `import` tables | `worker-<env>-…Z.sql.gz` | 7 days + 4 weeks |
   | Weekly full | `setup-server-backup-full.timer`, once a week `--full-at` | the data of all tables (`make db-backup full=1`) | `full-<env>-…Z.sql.gz` | the 2 newest |
   | "Fresh" | a developer's `make db-pull fresh=1 [full=1]` (see item 7) | registry or full | `fresh-<env>-…Z`, `fresh-full-<env>-…Z` | the 2 newest of each |

   Each series is rotated separately, rotation does not touch other files. One backup at a time is made for a project and
   environment (lock `.generated/backups/.lock-<env>`): if the nightly one is still running, the weekly or "fresh" one
   waits for it. A full backup may take up to 8 h, the others – up to 4. In a terminal (`sudo setup-server-backup --full
   alpha_shop prod`) a bar is shown: the bytes written, compared with the size of the previous backup of the same kind.

   **Which projects and environments.** Every environment of `/srv/setup-server/projects/<name>` is backed up
   for which the environment repo (`app/`, in the older layout `app/docker/`) has `env/stage.env`, `env/prod.env` or
   an extra environment's (`STAGE_ENVIRONMENTS`, see "Extra environments") `env/<env>.env`.
   This file is created by the project's deploy pipeline (`cp env/prod.env.example env/prod.env`), so what is backed up is
   what is deployed from this server. `local` and `test` are not backed up. The backup is setup's `make db-backup
   ENV=<env>`: stage/prod according to the table registry, with `DATABASE_EXTRA_SCHEMAS` – all schemas in one dump
   (alpha.local). Only the database is backed up: `data/` directories (search indexes and the like) are not backed up,
   and which schemas and tables go into the dump is decided by the project's `DATABASE_EXTRA_SCHEMAS` and the registry.

   **A files deploy target: no Docker there, its database is backed up all the same.** An environment whose target is
   `files:…` (`DEPLOY_MODE=files` in its own `target.<env>.env`, else in `target.env`) has no stack and no secret store, so
   the backup cannot run `make db-backup` there. Instead `mysqldump` runs **on the target**, over the files deploy's own SSH
   (`DEPLOY_SSH`, the `setup` account's key and `known_hosts`; `files:local:` – on this server), and its gzip streams back
   into the same series (`worker-<env>-…Z.sql.gz`, `full-<env>-…`, `fresh-…`), with the same locks, timers, backup policy,
   rotation, `--check` and "Backup now". It dumps **only the one database** the settings name:

   | Variable | | |
   | --- | --- | --- |
   | `DATABASE_NAME` | required | the database on the target's MySQL (the only one dumped) |
   | `DATABASE_USER`, `DATABASE_PASSWORD` | required | an account that may read it (`SELECT`, `SHOW VIEW`, `TRIGGER`, `EVENT`, `LOCK TABLES`) |
   | `DATABASE_HOST`, `DATABASE_PORT` | default `127.0.0.1`, `3306` | as seen from the target |

   They come from where setup takes a project's database settings: the environment's **Deployment variables** in
   Bitbucket (Secured; for a files target setup checks none of its own names, so list them in the env repo's
   `DEPLOY_REQUIRED_VARIABLES` if `make deploy-variables` should check them), or `env/common.env` / `env/<env>.env.example`
   (which win, as in setup; fine for `DATABASE_NAME` and `DATABASE_USER`). Deployment variables exist only inside a pipeline
   step, and a files target has no stack to keep them, so **a deployment step stores them** on this server – one line in the
   step's script, after `make pipeline-deploy` or on its own (it deploys nothing and touches no target):

   ```yaml
             script:
               - /usr/local/sbin/setup-server-backup --store-database
   ```

   It finds the build root by the repository (`$BITBUCKET_REPO_SLUG`, else the build root whose env repo clones
   `$BITBUCKET_REPO_FULL_NAME`) and the environment by the step's `deployment:` (Staging → `stage`, Production → `prod`, an
   extra environment by its name); `--store-database PROJECT ENV` names them (an ENV must match the step's), `--check` only
   says what it would store. It prints `==> NAME ENV: DB settings DB as USER@HOST:PORT (the password not shown): new` (or
   `changed DATABASE_PASSWORD`, `unchanged`) and writes `<env repo>/.generated/setup-server/database-<env>.json` (0600 in a
   0700 directory, the `setup` account's, like the stacks' secret stores the same account reads; root cannot run it: it has
   no Deployment variables). Every run refreshes it, so a password changed in Bitbucket is used after the next deploy or
   store run – as for a Docker target. Delete the file to forget them. Storing them also declares the environment: its
   database is backed up before its first deploy (no `env/<env>.env` yet).

   **The password never leaks:** it is sent to the target on the dump's standard input as a `[client]` option group, which
   `cat` hands to the client through a pipe it reads with `--defaults-extra-file=/dev/stdin` – never an argument (`ps`), an
   environment variable, a file or shell history there; it is never printed, logged or shown (the UI and the API show only
   whether settings are stored and the database, user, host and port).

   **What goes in:** the DB short backup (`db-short`) runs setup's own `database_backup.registry_passes` (from the setup
   checkout `make` uses) against the env repo's `database/table-registry.txt` and setup's profile defaults – every table's
   data except the registry's `skip` ones, then their structure only (`CREATE TABLE IF NOT EXISTS`, setup's `keep_existing`) –
   with the target's table list read through the same SSH; the dump options are setup's (`--single-transaction --quick
   --hex-blob --routines --events --triggers --no-tablespaces`, and `--set-gtid-purged=OFF` when the target's `mysqldump`
   knows it: MySQL's does, MariaDB's does not), so it imports like a `make db-backup` one (`db=backup:<env>`
   test sessions and `make db-pull` take it as any other). The DB full backup
   (`db-full`) dumps every table's data. Tables the registry does not classify are dumped with their data and named in a
   warning; classify them (e.g. `ps16_* legacy empty skip` for leftover tables of an older shop). Setup has no setting that
   leaves a table out of a dump altogether.

   Without stored settings its DB series are skipped – the nightly, full and fresh runs say `==> NAME ENV: skipped: files
   deploy target without DB settings; store them …` and exit 0 (a "backup now" of only such environments too) –, `--check`
   names it and exits 1, `bin/worker-metrics` expects its DB series (no backup: the usual alert) with
   `setup_worker_files_target_database_settings 0`, and the UI marks it `no DB settings`. No secret store is looked for. Its
   files backups are made as for any other environment.

   **Passwords live only in Bitbucket.** The server has no copy of them. The timer runs without Bitbucket, so
   `make db-backup` (account `setup`) takes them from the project's stack: setup 2.5.0+ keeps in every stage/prod
   environment a service `<PROJECT_NAME>-<env>-secrets`, which every deploy fills with the Bitbucket
   Deployment variables values (setup `doc/lt/09-aplinkos.md`, the section on commands on the server without a pipeline).
   After a password is changed in Bitbucket, the backup uses the new one after the next deploy – nothing else needs changing.
   A project not yet deployed with setup 2.5.0+ (no store) will not be backed up: `--check` and
   the log name it (`no secret store …`). With `DEPLOY_CONTEXT` the store is looked up through it (the `setup`
   account's Docker contexts). The old `/etc/setup-server/projects/<name>/<env>.env` is no longer used –
   `--check` (with sudo) reminds you to delete it.

   **Backup policy: how often, DB full only, or none.** The table above is the default. Per project environment three
   series can each get a frequency of their own (both DB series are database backups; they differ in what they hold):

   | Series | What | Frequencies | Default |
   | --- | --- | --- | --- |
   | `db-short` | the DB short backup (by the table registry: every table's structure, the data of the import tables), nightly, `worker-<env>-…Z.sql.gz` | `daily` `weekly` `off` | `daily` |
   | `db-full` | the DB full backup (every table's data), `full-<env>-…Z.sql.gz` | `daily` `weekly` `monthly` `off` | `weekly` |
   | `files` | the files backup, `files-<env>-…Z.tar.gz` (see "File backups") | `daily` `weekly` `off` | `daily` |

   ```bash
   sudo /usr/local/lib/setup-server/bin/backup-projects --set alpha_shop prod db-short=off db-full=daily --check   # shows the change
   sudo /usr/local/lib/setup-server/bin/backup-projects --set alpha_shop prod db-short=off db-full=daily           # DB full only, every night
   sudo /usr/local/lib/setup-server/bin/backup-projects --set beta stage db-short=off db-full=off files=off          # no backups
   sudo /usr/local/lib/setup-server/bin/backup-projects --set beta stage db-short=default db-full=default           # back to the default
   ```

   (`bin/backup-projects` of a clone works the same way; the web UI's project page sets it too.) Series not given keep
   their value, `SERIES=default` drops back to the default. It prints `alpha_shop prod: db-short daily → off, db-full
   weekly → daily` (or `no change`) and, without `--check`, `written to /etc/setup-server/backup-policy.conf`. An unknown project
   or an environment the project does not have (stage, prod, its `STAGE_ENVIRONMENTS`, a `target.<env>.env`) is
   refused (exit 65), a bad series or frequency is a usage error (exit 64). The policy lives in one root-owned file,
   `/etc/setup-server/backup-policy.conf` (0644), not in a build root: a pipeline cannot switch its backups off. The
   directory is 0711 (others may pass through, not list it; its secrets stay 0600 files): the metrics and the status page
   read the policy as the `setup` account. The installers create it so and `--set` adds the pass-through to an older
   0700 one. One line
   per environment that differs from the default, `#` comments, e.g. `alpha_shop prod db-short=off db-full=daily`; `--set`
   rewrites the file atomically, keeps the other lines and comments, and drops a line that is back at the default.
   Unknown or invalid items are ignored (the default applies: backing up rather than skipping), lines of removed
   projects are ignored.

   Only the timers follow it. A series is backed up when it is due: `daily` – every run; `weekly` – when the newest
   backup of that series (a fresh one does not count) is older than 6.5 days or there is none; `monthly` (every 4 weeks)
   – older than 27.5 days; `off` – never. The nightly run makes the DB short backup when due and, for `db-full=daily`,
   also the DB full one (so "DB full only, daily" needs no other timer); the weekly run backs up `db-full=weekly`,
   `db-full=monthly` when due, and skips `daily` (`skipped: db-full daily (the nightly run makes it)`) and `off`; the
   files run follows `files`. With `db-full=daily` the full series is rotated like the nightly one (7 days + 4 weeks)
   instead of keeping the 2 newest. `--check` shows per environment what the run would skip: `==> alpha_shop prod:
   skipped: db-short off`, `==> beta prod: not due: db-full monthly, newest 3 d ago`. **"Backup now"** (a project given: the pipeline, the web UI) and **fresh** backups
   (`bin/backup-pull`) ignore the policy – a person asked for them. Switching a series off deletes nothing at once: its
   kept backups stay until a later backup of that series rotates them.

   **Rotation.** For each project and environment, the newest backup of each of the last 7 days
   that have a backup is kept, plus the newest backups of 4 more weeks (ISO week) – up to 11 in total, roughly
   5 weeks back. Older ones are deleted only after a successful new backup; on failure nothing is deleted.
   Only `worker-<env>-…Z.sql.gz` files are touched: deploy backups (`<project>-<env>-….sql.gz`) and other
   files stay (setup's `make db-backup-prune` cleans those). Local rotation leaves [remote copies](#remote-backup-copies) alone.

   **Errors.** One project's error does not stop the others; at the end `==> Backups: N ok, M failed: project/env`,
   and the service ends with an error (`failed`). To check:

   ```bash
   systemctl list-timers 'setup-server-backup*'          # when the next nightly and weekly runs are
   sudo systemctl start setup-server-backup.service     # nightly now (waits for it to finish)
   sudo systemctl start setup-server-backup-full.service  # weekly full now
   systemctl status setup-server-backup.service         # status of the last run
   journalctl -u setup-server-backup.service -n 100     # what was backed up, what failed (-full – weekly)
   sudo setup-server-backup --check                     # what it would back up (and what the policy skips), whether each project has a secret store
   sudo setup-server-backup --check --full              # the same for the weekly full backup
   ```

   **"Backup now"** – a Bitbucket custom pipeline run by the runner on this server. It calls the same
   command through `sudo`, so it uses the same secret store and rotation, and creates no entry in
   the Deployments history; the backup policy does not apply to it. The sudo rule allows the `setup` account only this form:
   `/usr/local/sbin/setup-server-backup [--full] /srv/setup-server/projects/<name> [stage|prod]` (sudo 1.9.10+,
   e.g. Ubuntu 24.04, checks it with a regular expression). An older sudo (Ubuntu 22.04: 1.9.9) has only
   wildcards: the first argument must be the build directory (or `--full` and the build directory), and other
   arguments are rejected by the command itself.
   After updating Server OPS, repeat `sudo bin/install-backups` if `bin/update` shows a note that
   the sudo rule differs.

   ```yaml
   pipelines:
     custom:
       backup-now:            # "backup now"
         - variables:
             - name: FULL
               default: "no"
               allowed-values: ["no", "yes"]
         - step:
             name: Backup now
             runs-on: [self.hosted, linux.shell, setup.build]
             script:
               - unset DOCKER_HOST
               - BUILD_ROOT=${BUILD_ROOT:-${SETUP_SERVER_ROOT:-/srv/setup-server}/projects/$BITBUCKET_REPO_SLUG}
               - sudo -n /usr/local/sbin/setup-server-backup $([ "${FULL:-no}" = yes ] && echo --full) "$BUILD_ROOT"
   ```

   The second argument (`stage` or `prod`) limits the environment, `FULL=yes` – a full backup (into the `full-<env>` series).
   Code tree files that are not in git (e.g. translations) are kept by separate file backups – see "File backups".
   The installed copy of the command is updated by `bin/update` (see "Updating"). Run again,
   `sudo bin/install-backups` keeps the installed times unless `--at` and `--full-at` are given.

7. **Backup downloads for developers (optional).** On their computer, a developer uses the setup command
   `make db-pull` to download the newest project backup saved by this server (nightly, "backup now" or
   pre-deploy – whichever is newest; with `full=1` – the weekly full one) and sets up a working environment from it.
   With `fresh=1` the server makes the backup at that moment. LIVE is not reachable.

   First the server must accept SSH from the VPN. Ubuntu Desktop has no `openssh-server`, and then
   nothing listens on port 22 (`ssh: connect to host … port 22: Connection refused`):

   ```bash
   bin/install-ssh --check --from 10.8.0.0/24   # package, sshd settings, service, ufw; changes nothing
   sudo bin/install-ssh --from 10.8.0.0/24      # installs; later sudo bin/install-ssh is enough (the networks are kept)
   ```

   - **Settings** – `/etc/ssh/sshd_config.d/10-setup-server.conf` (written before the package is installed, so a new
     sshd never starts without it): from outside the `--from` networks and not from this server – key only
     (`PasswordAuthentication no`, `KbdInteractiveAuthentication no`). Inside the VPN the server's own settings apply.
     sshd takes the first value it reads, so the file name sorts before the others (`50-cloud-init.conf` and the like).
     If `sshd -t` does not accept it, the previous file is restored. The script does not change ports, `ListenAddress` or other files.
   - **Service** – on Ubuntu 22.10+ `ssh.socket` (sshd starts on the first connection), on older ones `ssh.service`;
     enabled so it also runs after a reboot. When the settings change, a running service is reloaded with `reload`
     (open sessions stay).
   - **It checks** whether sshd listens on all addresses or on the VPN address; if only on others (`ListenAddress`) – this is shown.
   - **ufw** – if enabled, `ufw allow proto tcp from 10.8.0.0/24 to any port 22` is added; a disabled one is left
     disabled (the script run again will add the rule once ufw is enabled).
   - At the end the server's ED25519 host key fingerprint is shown: when connecting for the first time, the developer
     compares it before answering `yes`.

   Then – the developer's key:

   ```bash
   sudo bin/add-backup-key ~/tomas.pub --name tomas --from 10.8.0.0/24 --pull shop=db --check   # shows what it would change
   sudo bin/add-backup-key ~/tomas.pub --name tomas --from 10.8.0.0/24 --pull shop=db           # shop stage and prod backups
   sudo bin/add-backup-key --name tomas --pull shop:prod=fresh --pull beta:stage=db         # an existing one – just the name
   sudo bin/add-backup-key --name qa --pull-all db                    # backups of all projects (including new ones)
   sudo bin/add-backup-key --list          # tomas  from 10.8.0.0/24  backups all=none beta:stage=db shop:prod=fresh
   sudo bin/add-backup-key --remove tomas                                        # revokes the permission
   ```

   **Backup permissions** – for each project environment separately, like access (step 8): `db` – download backups
   (registry and full, `make db-pull [full=1]`; files, `make files-pull`; the media set, `make media-pull`), `fresh` –
   also order a new one now (`make db-pull fresh=1`; loads the project's DB). The web UI calls them "download" and
   "download + fresh". `--pull PROJECT[:ENV]=LEVEL` (without `:ENV` – stage and prod, repeated or comma-separated), `--pull-all
   none|db|fresh` – all projects, including new ones; a project environment's permission can only raise it. A new key without them
   gets no backups. For an existing key, whatever is not given stays (the key, networks, the `--pull` and `--grant` lists, `--pull-all`);
   `--no-pulls`, `--no-grants` clear the list. Most convenient – the UI's *Access* → key → the "Backups" card (in bulk
   and per project). **Keys written before these permissions existed** (without `--pull-all`) keep pulling backups of all projects
   (`--allow-fresh` – fresh ones too) until they are changed for the first time: then this is written explicitly (`--pull-all db|fresh`).

   The key (the developer's `.pub` file, never the private one) is written into the `setup` account's
   `.ssh/authorized_keys` with restrictions: `from="10.8.0.0/24"` – connecting is possible only from the given network (VPN;
   `0.0.0.0/0` is rejected), `command="/usr/local/sbin/setup-server-backup-pull --key tomas --pull-all none --pull
   shop:prod=db …"` – the key runs only this command and only for allowed environments, `restrict` – no terminal, port or
   agent forwarding. The key gets no shell, Docker or other files. The same name again – the key is replaced;
   other `authorized_keys` entries are not changed. Login is by key only (the `setup` account has no password). A request for a
   disallowed environment is rejected: `this key may not download backups of PROJECT ENV`.

   The command understands:

   | Request | Response |
   | --- | --- |
   | `latest <project> <stage\|prod> [full\|files\|media]` | the newest backup's name: without `full` – a registry backup (nightly, "fresh", pre-deploy), with `full` – a full one (weekly or "fresh" full), with `files` – a file backup (`files-<env>-…Z.tar.gz`, "File backups"), with `media` – the environment's media set (`media-<env>-<the time it was made>Z.tar.gz`, "Media sets of an environment") |
   | `info <project> <stage\|prod> [full\|files\|media]` | the same plus the size in bytes: `<file> <size>` (for download progress) |
   | `get <project> <stage\|prod> <file>` | the contents of that backup |
   | `fresh <project> <stage\|prod> [full\|files]` | only for a key with the `fresh` permission for that environment: runs `setup-server-backup --fresh [--full\|--files]` as the `setup` account, sends progress to stderr (`progress backup BYTES EXPECTED`), at the end – `<file> <size>` |

   File backups (setup `make files-pull`) are guarded by the same permissions: `db` – download, `fresh` – order a new one.
   The media set (setup `make media-pull`) needs `db`; a new one is made on the project's Tests page, not here.
   "Fresh" loads the project's DB, so it is not done twice: if a backup of the same kind (registry, full or files)
   is younger than 30 min., that one is returned; if a backup is being made at that moment, it waits for it to finish (lock). It needs
   the installed `/usr/local/sbin/setup-server-backup` (`sudo bin/install-backups`). Every request (including rejected ones)
   is written to `/srv/setup-server/backup-pulls.log`: time, key name, address, request, result. The project
   name is the build directory name (`projects/<name>`, e.g. `alpha_shop`).

   The backups contain real customer data (stage/prod according to the table registry): allow them only to those who need them,
   and revoke the permission (`--remove`) when it is no longer needed. The installed copy of the command is updated by `bin/update`.

8. **Access to targets through this server (optional).** This server already reaches every project target:
   the deploy connects to `DEPLOY_SSH` with its key, and manages the containers through a Docker context. A developer can go
   the same way: their key is not needed on the LIVE server, and they need no direct access to LIVE. The same
   key as for backups gets permissions for each project and environment:

   ```bash
   sudo bin/add-backup-key ~/tomas.pub --name tomas --from 10.8.0.0/24 \
       --grant beta:prod=phpfpm-readonly --grant beta:stage=docker --check     # shows what it would change
   sudo bin/add-backup-key ~/tomas.pub --name tomas --from 10.8.0.0/24 \
       --grant beta:prod=phpfpm-readonly --grant beta:stage=docker             # writes it
   sudo bin/add-backup-key ~/tomas.pub --name tomas --from 10.8.0.0/24 --grant alpha_shop=full   # both environments
   sudo bin/add-backup-key --list          # tomas  from 10.8.0.0/24  access beta:prod=phpfpm-readonly …
   ```

   `--grant` can be repeated or comma-separated; without `:stage`/`:prod` – both environments. Run again with the same
   name, the whole entry is replaced: list all permissions (without `--grant` – only backups remain). For an existing key
   the key file and `--from` are not needed – the written key, networks and backup permissions stay: `sudo bin/add-backup-key --name
   tomas --grant beta=docker` changes only the access permissions. The project is the build directory name (`projects/<name>`);
   for a project that does not exist yet the permission is written with a note. Most convenient – the UI's *Access* page (see "Web UI").

   | Level | What it allows | What it does not allow |
   | --- | --- | --- |
   | `phpfpm-readonly` | a shell and commands in the environment's php-fpm container as the user `nobody` (65534) | writing to the project user's files. **Files only:** the DB password remains in the container environment and in the shop configuration (`parameters.php`), so the database can still be changed |
   | `phpfpm` | the same as the project user (`APP_UID`, the file owner) or `root` in the container | other containers, the target |
   | `docker` | the project's containers: `ps`, `logs`, `exec` (and `root`), `start`, `stop`, `restart`, `top`, `stats`, `inspect` | `docker run`, `exec --privileged`, images, volumes, other projects' containers and `exec` into a container with the Docker socket (`metrics-docker`, `metrics-logs`: that would be root on the server) |
   | `full` | a target shell: the `DEPLOY_SSH` user on the target, in the `DEPLOY_PATH` directory | – (as much as that user can). **For a `--target local` project this is the `setup` account on this server:** all projects, their secrets and Docker, i.e. root |

   Each level includes the lower ones. A key with permissions is written as
   `from="10.8.0.0/24",command="/usr/local/sbin/setup-server-access --key tomas --grant beta:prod=phpfpm-readonly …",restrict,pty`:
   only from the VPN, only this command, with a terminal (`pty`), but without port, agent and X11 forwarding, so neither `ProxyJump`
   nor a tunnel to LIVE works. Backup requests (`latest`, `info`, `get`, `fresh`) are passed by the command to
   `setup-server-backup-pull`, so `make db-pull` works as before.

   On the developer's computer – setup's `make ssh` (the same server and key as `make db-pull`) or directly:

   | Request (`ssh -t setup@10.8.0.14 …`) | What it does |
   | --- | --- |
   | `access` | where the key may connect: `PROJECT ENV LEVEL` lines |
   | `shell PROJECT ENV [root\|readonly]` | a shell in the php-fpm container (for a key with only `phpfpm-readonly` – always `readonly`) |
   | `exec PROJECT ENV [root\|readonly] -- COMMAND …` | one command there |
   | `host PROJECT ENV [-- COMMAND …]` | `full`: a shell (or a command) on the target, in the `DEPLOY_PATH` directory |
   | `docker PROJECT ENV ps [-a]` | the project's containers |
   | `docker PROJECT ENV logs [--tail N] [-f] [--since TIME] [-t] CONTAINER` | the log |
   | `docker PROJECT ENV exec [--root\|-u USER] [-w DIRECTORY] CONTAINER [COMMAND …]` | a shell or a command in the container |
   | `docker PROJECT ENV start\|stop\|restart CONTAINER …`, `top`, `stats`, `inspect` | management |

   A container is a name (`beta-prod-php-fpm-1`) or a service (`php-fpm`, `database`). The target, the Docker context and
   `APP_UID` are taken from the build directory (`target*.env`, `env/<env>.env`), like the deploy's. The command gives a terminal when
   the SSH session has one (`ssh -t`); without it – stdin is passed through, so `… exec … -- mysqldump … > file` works too.
   Every request (including rejected ones) and its end (exit code) are written to `/srv/setup-server/access.log`: time,
   key name, address, request, level and the command run. **An interactive session's** (with a terminal) input – what
   the person typed, not what the screen showed – is recorded with `script --log-in` into
   `/srv/setup-server/access-sessions/<key>/<UTC time>-<pid>.log` (account `setup`, 0600, kept for 180 days), and
   the `access.log` line names the file (`session=…`). This way the commands typed in a shell are known too; a
   password typed in them (e.g. `mysql -p`) is recorded as well. Without a terminal there is no recording: the command is already in the request. The UI shows
   each key's activity (logins, backups, shells with their duration, commands, rejected attempts) and the session recordings –
   `server-status --activity [KEY]`, `--session KEY FILE`. The installed copy of the command is updated by `bin/update`.

## Remote backup copies

Backups stay local by default. In **Projects → Backups → Remote backups**, an administrator can save one or more
destinations per project, environment and series (`db-short`, `db-full`, `files`). Scheduled runs and **Backup now**
then queue a copy of each matching archive automatically. The local schedule and rotation stay the same.
Fresh requests, imported dumps and pre-deploy backups are excluded from automatic delivery.

On the OPS server run `sudo bin/install-backups` and `sudo bin/install-ui` once after upgrading. The first installs the
delivery service, path trigger and retry timer. The second updates the UI's sudo rule. A normal `bin/update` refreshes
installed programs only. With no destinations there is no remote traffic.

### Connect a destination

1. Prepare an SSH account with a dedicated, writable directory on the receiver, for example `/srv/backups`.
   Use a non-root account, an absolute path without symlinks, rsync and GNU coreutils including `sha256sum`, `realpath`
   and `ln`. The receiver must allow hard links and offer an ED25519 host key.
2. Under **Destinations**, create a dedicated SSH key or select `default` for the worker's existing `id_ed25519`.
   Authorize its public key for the receiving account. Private keys stay in the worker's `.ssh` directory.
3. Add a name and `ssh://user@host[:port]/absolute/directory`. Give each directory its own name.
   Use **Read fingerprint**, compare it with the ED25519 fingerprint obtained independently from the receiver's
   administrator, then **Confirm host key**. A changed host key blocks transfers until confirmed.
4. **Check connection** checks the directory, tools and free space. **Test transfer** also sends a small random file,
   verifies its SHA-256 checksum and removes the test file. Each action goes through **Preview** and **Run**.

The same actions work through `bin/ops-cli backups` with an administrator token. On the host, use
`sudo bin/backup-remote` or `sudo setup-server-backup-remote` with the same arguments. Append `--check` to preview a change.

```bash
ops-cli backups key create archive
ops-cli backups destination add vault ssh://backup@vault.example:2222/srv/backups --key archive
ops-cli backups destination fingerprint vault
ops-cli backups destination trust vault "$VERIFIED_FINGERPRINT"
ops-cli backups destination check vault
ops-cli backups destination test vault
```

### Choose what to copy

**New project defaults** applies once when adding a project with a deploy target. Choose series for production,
stage and additional environments separately for each destination. Additional environments are the other names
known at registration, such as `demo`. Development projects, `local` and `test` are excluded. Changing defaults
leaves existing projects alone, including any exceptions. Use **Environments** for those projects or for environments
added later. Check individual rows or apply a bulk change to all projects in one group. **Set** replaces the series
for this destination, **Add** keeps existing series, and **Remove** detaches the destination. Repeat for each receiver.

```bash
ops-cli backups defaults set prod vault --series db-full,files
ops-cli backups defaults set stage vault --series db-full
ops-cli backups bulk set prod vault --series db-full,files --check
ops-cli backups bulk set prod vault --series db-full,files
ops-cli backups bulk add all vault --pairs alpha:prod,beta:demo --series db-short
ops-cli backups bulk remove stage vault --projects alpha,beta
ops-cli backups route set alpha prod vault --series db-full
ops-cli backups route list
```

**Edit** an environment for a one-time override or to send an existing archive. Saved rules apply to future backups.
Enabling a rule does not upload old archives. A rule for a series with its schedule off only runs on a manual backup.

```bash
ops-cli backups create alpha prod db-full                         # saved destinations
ops-cli backups create alpha prod db-full --destinations local    # local only this time
ops-cli backups create alpha prod files --destinations vault      # local and vault this time
ops-cli backups archives alpha
ops-cli backups send alpha full-prod-20261214T033000Z.sql.gz vault
```

### Delivery and recovery

The queue in `/srv/setup-server/backup-transfers` holds a hard link to each pending archive before local rotation.
Keep this directory on the same filesystem as the project archives. **Settings** controls the queue limit (100 GiB),
minimum free disk space (5 GiB) and retry interval (300 seconds). A queue refusal leaves the local archive in place
and reports an error. After fixing the cause, send the archive from **Environments** while it is still available.

The worker starts on new files and checks for retries every minute. It sends with rsync over SSH, compares SHA-256
checksums, and publishes the file under `DIRECTORY/PROJECT/ENV/SERIES/FILENAME`. An identical file counts as delivered.
A different file with the same name stays untouched and raises a conflict. **Configure retention on the receiver**.
OPS never prunes remote archives.

**Transfers** shows outcomes for each destination. Retry or cancel an outstanding delivery, or verify a delivered
file again. A pause keeps new and pending archives queued. Removing an assignment cancels its pending automatic
deliveries on the next worker pass. Replacing a destination or its trusted host key invalidates old queued jobs.

```bash
ops-cli backups destination pause vault
ops-cli backups destination resume vault
ops-cli backups settings set --retry 600 --limit-gib 200 --reserve-gib 10
ops-cli backups queue
ops-cli backups retry "$JOB"
ops-cli backups history
ops-cli backups verify "$JOB"
```

The root-owned `/etc/setup-server/backup-remotes.json` holds assignments, destinations and recent changes.
`ops-cli backups overview` and `GET /api/v1/backups` show per-environment status with normal project read access.
Management through `POST /api/v1/backup-remotes` requires an administrator without a project scope. Send
`{"arguments":["route","list"]}` or pass a change with `"check":true` for a preview. Poll jobs at
`GET /api/v1/backup-remotes/{job}`. The worker exposes `setup_worker_backup_remote_*` metrics per destination
for pending, failed and rejected transfers, the oldest pending age and free space at the last successful check.

## File backups (`BACKUP_FILE_PATHS`)

Some code tree files are written by the shop itself on the target and are not in git (e.g. module translations
`modules/*/translations/`). The deploy does not delete them, but they exist nowhere else either: if the target broke they would be lost. The project
lists them in the setup variable `BACKUP_FILE_PATHS` (like `DEPLOY_PROTECTED_PATHS`: paths from the code root, space-separated, a directory
ends with `/`, `*` is allowed), and the worker downloads them every night and keeps backups. For a PrestaShop project (`PROFILE=prestashop`)
nothing needs to be set: the setup 4.0.0+ profile always backs up the translations (`modules/*/translations/`,
`themes/*/modules/*/translations/` and the language packs `translations/*-*/`; setup 5.3.0+ – also the mail templates `mails/*/lang.php`,
`themes/*/mails/*/lang.php`), and `BACKUP_FILE_PATHS` adds the project's paths:

```dotenv
# env/common.env (the env/<env>.env value wins)
BACKUP_FILE_PATHS="modules/*/translations/ themes/*/lang/"
```

```bash
sudo bin/install-backups --check                  # among other things – setup-server-backup-files.timer and what it would back up tonight
sudo bin/install-backups [--files-at 02:30]       # default – the same time as the nightly DB backup (--at)
sudo setup-server-backup --check --files          # which projects' environments and which paths
sudo setup-server-backup --files shop prod        # a backup of one environment now (or "Files backup now" in the UI)
```

- **Which environments** – the same ones whose DB is backed up (`env/<env>.env` in the build directory), if the project is PrestaShop or
  `BACKUP_FILE_PATHS` is not empty for them. **Before an environment's first deploy from here** (no `env/<env>.env` yet – e.g. a safety copy of a files target
  before the first deploy overwrites it): a files backup asked for by hand (*Files backup now*, `setup-server-backup --files
  PROJECT ENV`) writes `env/<env>.env` from the checked-out `env/<env>.env.example` exactly as `make pipeline-deploy` would
  (setup's own `Step.write_env`: the example, the server's `target.<env>.env`, the runner account's APP_UID/APP_GID for a
  target on this host; no Deployment variable), under setup's deploy lock of the environment (a deploy waits), runs the
  backup and removes the file again (unless a deploy replaced it): nothing counts the environment as deployed from here
  afterwards, and the first deploy writes its file as always. The nightly timer still skips such an environment. Without
  the example it is refused ("has no env/<env>.env: it is not deployed to <env> from here", and that the project must add
  `env/<env>.env.example`); when only a newer origin commit has the example, it says so – the build root is never
  checked out or pulled for a backup.
  A files target's files are read from its `DEPLOY_PATH` itself, the shop's code root: this needs setup 7.0.0+ (an older
  setup would read `DEPLOY_PATH/app/<env>/public`, so its files backup is refused, saying so). The nightly run of other projects does not change. A PrestaShop project without `BACKUP_FILE_PATHS`
  needs setup 4.0.0+: an older setup does not back up such a project (`BACKUP_FILE_PATHS is empty`).
- **How** – setup's `make files-backup ENV=<env> file=…` (setup 3.1.0+; older – "setup has no make files-backup"; from 2.x – a new MAJOR,
  `sudo bin/update-setup v3.1.0`), account `setup`, the same way as the deploy (`DEPLOY_SSH` with its key or a local directory). rsync
  downloads only the listed paths into the mirror `.generated/backups/.files-<env>/` (the next night – only the changes), from which
  `files-<env>-<UTC time>Z.tar.gz` is packed. **The target is only read**: nothing is written to it and nothing is restored
  from there.
- **Rotation** – like the nightly DB backups: the newest of the last 7 days and 4 weeks (up to 11); older ones are deleted only after
  a successful new one. It does not touch the DB backups, and the DB backups do not touch it. Its own lock (`.lock-files-<env>`): it does not wait for DB backups.
- **No passwords are needed** (the secret store is not read). Errors – like the DB backups: one environment's error does not stop the others,
  the service ends `failed`, `journalctl -u setup-server-backup-files.service`.
- **For developers** – setup's `make files-pull [from=prod] [fresh=1] [extract=1]` downloads the newest (with `fresh=1` – just
  made) file backup through the same key and permissions as `make db-pull` (see "Steps", step 7): `db` – download,
  `fresh` – order a new one (one younger than 30 min. is returned as is).
- **Viewing** – the UI's *Files*: the environments with file backups (PrestaShop or `BACKUP_FILE_PATHS`), their backups, a backup's files (new, changed and missing
  since the previous backup), a file's contents, the differences from the previous backup and a download (up to 2 MiB). Read-only.
- **Metrics** – `setup_worker_files_backup*` (see "Worker metrics"). After updating Server OPS, `bin/update` shows that
  the timer does not exist yet (`note: … differs`) – run `sudo bin/install-backups`.

## Tool access (`bin/tool-access`)

The projects' tools (`pma.`, `cron.`, `mailpit.`, `backup.`, `metrics.<domain>` and the project's `PROXY_TOOLS`) on stage/prod
let in only from an IP list. Until now every project kept that list and the htpasswd lines in its own Deployment variables:
the same VPN address had to be repeated everywhere, and revoking a person's access meant changing and deploying every project.
Now this is managed here, in one place (setup 3.6.0+):

- **Addresses** – this server's addresses that the targets let in, e.g. the VPN server's public IP (developer
  traffic to the targets goes through it). They are added to every tool's IP list, but not to the website's.
- **Users** – the developer key names (`bin/add-backup-key`). For each one the administrator sets a tools
  password and marks which project environments' tools they may open. The tool asks for a name and password on top of the IP
  rule. If the project has its own `<TOOL>_HTPASSWD` for a tool, both lists let in (setup 3.8.0+; an older setup
  then uses only the project's list); a name present in both is checked against the project's password.
- **Person** – the key owner's first and last name (`--full-name`), which the UI shows instead of the key name (in the list,
  on the key page, in the activity; search finds by it too), and the login name for the tools (`--login`): a name or e-mail
  address the person chooses, instead of the key name. The login name is Latin letters, digits,
  `. _ @ + -` (no spaces or colon: that way all browsers send it the same), unique regardless of case
  and different from any other key's name; the tools are case-sensitive. An empty value returns to the key name. In the logs
  and in `authorized_keys` the key stays the key.
- **Immediately.** After every change the command writes `projects/<name>/tool-access/<env>/users.htpasswd` and
  `allowed-ips` and runs `make tool-access ENV=<env>` there: setup copies them to the target's `data/<env>/tool-access/`
  and reloads nginx-proxy. Granting or revoking takes effect within a few seconds, without a deploy; every deploy brings them
  again. For an environment not yet deployed the files wait for the first deploy.
- **When the last permission is revoked** the environment's file stays empty: the tools let nobody in, rather than falling back to the IP
  list alone. Environments that nobody ever got are not changed.

```bash
sudo bin/tool-access --allowed-ips 198.51.100.7                 # the VPN server's public IP
sudo bin/tool-access --name tomas --password - < password.txt    # 12+ characters, via stdin; only the hash is stored
sudo bin/tool-access --name tomas --tools shop:prod,blog         # without :ENV – stage and prod; the list is replaced
sudo bin/tool-access --name tomas --no-tools                     # revokes all
sudo bin/tool-access --name jane --full-name 'Jane Doe' --login jane@example.com  # the person; '' – none / the key name
sudo bin/tool-access --apply                                     # sends all files again (e.g. after an error)
sudo bin/tool-access --show                                      # the state as JSON, without hashes
```

- State – `/etc/setup-server/tool-access.json` (root, 0600): addresses, user password hashes (crypt SHA-512,
  `openssl passwd -6`), allowed environments, names and login names, the result of the last send. The password is never written anywhere.
- `bin/add-backup-key --remove NAME` removes the user too: their lines disappear from all targets at once. A new key's
  name cannot be another key's login name.
- After updating Server OPS the UI needs a new sudo rule (`tool-access`): `sudo bin/install-ui`. The shared setup
  must be 3.6.0+ (`sudo bin/update-setup`); while it is older, the files wait in the build directories – after updating,
  `sudo bin/tool-access --apply`.
- In the UI – the key page's *Tools* tab (password and environments) and *Access* → "Tool access" (addresses,
  failed sends, "Send again").
- Target DNS and TLS: the tool subdomains can be a single wildcard record `*.<domain>` and a wildcard certificate
  `*.<domain>` – then the individual tool names do not show up in the Certificate Transparency logs. Protection comes not from the names but from the IP list
  and the password.

## Extra environments (e.g. a temporary `demo`)

For a bigger piece of work a project can have more environments than stage and prod. The project's `env/common.env` lists them:
`STAGE_ENVIRONMENTS="demo"` (setup; the name is lowercase letters and digits, 2–16 characters, not `local`/`test`/`stage`/`prod`).
Each such environment behaves like stage in setup (see setup `doc/lt/09-aplinkos.md`), and on this server – like any
other environment:

- **Target** – the shared `target.env` or its own: `sudo bin/add-project --target demo=ssh://deploy@demo.example/home/deploy/shop NAME URL`
  (`target.demo.env`). On the same target as stage or prod the environment needs its own ports or address (setup checks this).
- **Deploy** – the project's `bitbucket-pipelines.yml` custom pipeline `deploy-demo` with `deployment: demo` (Bitbucket
  deployment environment `demo`, type Staging) or the GitHub environment `demo`; on the project page in the UI – "Deploy to demo"
  (shown once the environment is listed, even before the first deploy).
- **Backups** – nightly, weekly full and "backup now" (`… setup-server-backup "$BUILD_ROOT" demo`), when
  `env/demo.env` exists; `make db-pull from=demo`. The "backup now" sudo rule also accepts an extra environment's name: after updating
  Server OPS repeat `sudo bin/install-backups` (`bin/update` shows that the rule differs).
- **Metrics** – the same lines with `environment="demo"`.
- **Access** – `--grant project:demo=LEVEL` and the UI's *Access* (on the key page demo stands next to prod and stage;
  "All at once" – the row "others"). `--grant project=LEVEL` without an environment – only stage and prod.
- **When the environment is no longer needed** – on the setup side `make down ENV=demo`, removing `data/demo` and the name from `STAGE_ENVIRONMENTS`;
  here – the environment's own target goes with `sudo bin/add-project --remove-target demo --name NAME` (the UI's project page also offers it;
  it is refused when there is no shared `target.env` to fall back to), `app/.generated/backups/*-demo-*` (if the backups are no longer needed)
  are deleted by hand, the keys' `…:demo` permissions are revoked in *Access* (the gate does not let anyone connect to an unlisted environment anyway).

## Bitbucket SSH address (since 2026-11-12)

Since 2026-11-12 Bitbucket answers git over SSH only on `ssh.bitbucket.org` (`git@ssh.bitbucket.org:workspace/repo.git`);
`bitbucket.org` will no longer accept SSH connections. HTTPS (API, the alpha.local git mirror) does not change. The new name has the same
host keys (ED25519 `SHA256:ybgmFkzwOSotHTHLJgHO0QN8L0xErw6vd0VhFA9m3SM`), but a `known_hosts` entry is bound to the
name, and the build directories' `origin` stays the one they were cloned with. So on the server, before that date:

```bash
cd ~/setup-server
sudo bin/prepare-host --check          # must show: would record the SSH host key of ssh.bitbucket.org
sudo bin/prepare-host                  # records it (only with the published fingerprint)
sudo bin/move-bitbucket-ssh --check    # which remotes will move and whether the new address responds
sudo bin/move-bitbucket-ssh            # moves the app/ and app/public/ remotes; does not touch GitHub
sudo bin/install-ui                    # the sudo rule for the web UI (the "Bitbucket SSH" action)
```

- `move-bitbucket-ssh` first reads every new URL with `git ls-remote` as the `setup` account (with its key and
  `known_hosts`); it does not change a remote that did not respond and ends with code 1. It can be repeated.
- `bin/add-project` from now on clones an old `git@bitbucket.org:…` URL through `ssh.bitbucket.org`, and when run again
  it moves an existing build directory's remote by itself.
- The web UI recognizes both names (pipelines, deploys).
- **On a developer's computer** the same command without sudo moves the remotes of their clones (all of them, not only `origin`):
  `bin/move-bitbucket-ssh --check --under ~/Projects`, then without `--check`. First write the
  `ssh.bitbucket.org` key into `~/.ssh/known_hosts`, after comparing its fingerprint with the published one (`ssh-keyscan -t ed25519 ssh.bitbucket.org | ssh-keygen -lf -`).

## Updating

One command updates both checkouts: this repo (`~/setup-server`, the administrator's clone from which
the command is run) and the shared setup checkout `/srv/setup-server/setup` (of the `setup` account). The manual
update of the shared server is described below. For the administrator's two working clones an automatic
update after the GitHub Actions checks can also be enabled (see "Automatic update of local clones").

```bash
cd ~/setup-server
bin/update --check --server-ref v0.2.0 --setup-ref v2.0.0   # shows what would change
bin/update --server-ref v0.2.0 --setup-ref v2.0.0           # updates, checks, rolls back on failure
```

- Run it **without sudo**, as the owner of this clone (Server OPS is fetched with your git key); the setup checkout
  part the script runs itself through `sudo -u setup` (it will ask for a password). Run with sudo – it refuses.
- Only one side can be given (`--setup-ref` or `--server-ref`); the other stays where it was.
- **Installed command copies.** When Server OPS changes, after the switch (before the health check) the installed copies
  `/usr/local/sbin/setup-server-backup`, `/usr/local/sbin/setup-server-metrics`,
  `/usr/local/sbin/setup-server-backup-pull`, `/usr/local/sbin/setup-server-access` and the web UI's `/usr/local/sbin/setup-server-ui` together with
  `/usr/local/lib/setup-server/bin/` (only those installed) are overwritten through `sudo` from the new version: `bin/install-backups --refresh`,
  `bin/install-metrics --refresh`, `bin/add-backup-key --refresh` and `bin/install-ui --refresh`.
  When the metrics or UI copy changes, the service `setup-server-metrics` or `setup-server-ui` is restarted (the runner's – not).
  On a failed health check the previous copies come back with `/usr/local/lib/setup-server/install.env` (the version the UI
  and `server-status` report), and the UI is restarted again. A restart is short: the UI stops accepting at once,
  answers the requests it already accepted (up to 60 s, so a `POST /runs` in flight is not cut off) and listens again
  about a quarter of a second after it starts; in that gap a reverse proxy in front of it answers `502` (nginx: it
  cannot connect), which a client retries (see "What the API guarantees").
  If the clone is already on the given ref (e.g. after `git pull`), `bin/update` still compares the installed copies with the clone
  (`bin/… --refresh --check`) and overwrites outdated ones – otherwise the UI, the gates and the timers would stay on the old version.
  Other files (units, sudo rules, settings) are not changed; if they differ in the new version, a note
  `note: … differs` is printed – then repeat `sudo bin/install-backups` (the time is kept), `sudo bin/install-metrics` or
  `sudo bin/install-ui`. If the overwrite or the health check fails, the previous copies are restored together with the checkouts.
- **From the web UI** (*Actions → Update*) `bin/update` runs as the clone owner, but without a terminal:
  it cannot ask for the sudo password, so its calls are then `sudo -n`. If the owner is not allowed sudo without a password,
  `bin/update` refuses right away (code 77, nothing changed) – update in a terminal. The clone must also be able to
  fetch (`git fetch`) without a passphrase. During the update the UI restarts into the new copy, and the action continues.
- **From the API** (*update: manage*): `POST /api/v1/server/update {"ref": "origin/master"}` (the default) runs the same
  `bin/update --server-ref` and `POST /api/v1/setup/update {"ref": …}` `bin/update --setup-ref`, each after its `--check`
  (refused: `409`/`400` with its words, nothing run); `202` with the job, `GET …/update/{job}` until `running` is false
  (see "API for agents"). The restart in the middle is expected: retry a `502`/`503`/`504` or a refused connection.
- **Ref** – a tag (preferred), an `origin` branch (`master` or `origin/master`) or a commit id. Server OPS may also be off a tag
  (there are no tags yet). setup off a `vX.Y.Z` tag is fine **for stage only**: for a prod release setup must be on a
  release tag – the preview shows this as a note.
- `--check` fetches (`git fetch`) and shows, for each checkout, the current and new ref, the number of commits
  ahead/behind, a summary of changed files and the list of commits (`+` – will appear, `-` – will disappear).
  It does not change the checkouts.
- It refuses if a checkout has local changes, the ref is unknown (it shows the newest tags) or a
  pipeline step is running (code 75: a `make` process of the `setup` account outside a container and outside the test
  sessions' slice; `make` of the project cron container's jobs with the same UID is not counted) – then wait until it finishes.
- **Test sessions are waited for, not refused.** The test sessions' work (`bin/test-session`: a session's create, every
  run's `make e2e` …) runs as `setup` too, in transient scopes of `setup_server_tests.slice`, and reads the setup checkout
  as well; with queued runs of several projects there is hardly ever a moment without one. So when setup moves (a
  `--setup-ref` that changes it; `bin/update-setup` alike), the update first **holds new test work**: it writes
  `$WORK/test-runs/.setup-update-hold.json` (`{"since", "by"}`, as `setup`; `$WORK` is `TEST_WORK_DIRECTORY` of
  `test-sessions.env`, else `/srv/setup-server`). While that file is there `bin/test-session` starts no queued run (it
  waits in its queue, its `queue_note` says "setup update in progress …"; a new run is queued, not refused), a stage/live
  run's worker and a new session's create wait before their first `make`, and what already runs goes on. Then the update
  waits until none of the test sessions' `make`s runs (twice in a row, 5 s apart), printing `==> Waiting for N
  test-session make(s) to finish (PIDs …) before switching setup`, at most `SETUP_SERVER_UPDATE_DRAIN_SECONDS` (1800 s):
  past that it removes the hold and refuses with code 75, setup unchanged. A pipeline step that starts meanwhile still
  refuses it (75). Then it switches and checks as below; the hold stays until the update has ended – also on a return
  and when it is interrupted – and the test sessions' timer (`reconcile`, every minute) then starts the held runs. A
  hold older than 45 minutes counts no more in `bin/test-session`, so an update that died cannot stop the test queues
  for good. A snapshot is not held (it is short; the update waits for its `make`). When only Server OPS moves, the test
  sessions' `make`s do not matter: nothing is held or waited for. `--check` notes `N test-session make(s) running; an
  update waits for them`. On a host without systemd's `systemd-run` the test sessions' `make`s have no slice and still
  count as a pipeline step. The web UI's job allows the update 90 minutes (setup only: 40).
- **Downgrade & active-session guards (`bin/update --setup-ref` and `bin/update-setup`):** both refuse moving setup to an
  older version, non-ancestor commit, or a commit missing capabilities required by a live test session unless
  `--allow-downgrade` is passed, and both refuse mutating setup while live test sessions (`creating`, `ready`, `destroying`)
  are active (printing which sessions are live) unless `--force` is passed.
- Tags are fetched without `--force`: if an `origin` tag was moved to another commit (rewritten), the local one
  stays where it was, and `bin/update` (and `--check`) ends with an error, showing the tag and both commits.
  A release tag must not move – find out who moved it and why.

**Health check after the update** (all three; any failure = rollback):

1. The Server OPS tests (`python3 -m unittest discover -s tests`) from the new version – they check that the
   scripts work on this server;
2. the setup checkout is on the new commit and the `setup` account reads it without changes – that is exactly what
   the pipelines use (`SETUP_DIRECTORY`);
3. the runner service `setup-server-runner` and every GitHub runner service `setup-server-github-runner@<scope>`
   that was running before the update are still active **with the same PID** – this proves they were not
   restarted. If the Bitbucket runner was not running before the update, this is only shown; GitHub services that were not running
   are not checked.

The runner services are never restarted: they are run from `/srv/setup-server/runner/current` and
`/srv/setup-server/github-runner/<scope>`, not from this repo, and every pipeline step reads the setup checkout
afresh. Whether the runner is ONLINE (on GitHub – Idle), check in Bitbucket or GitHub (the script does not read their
API).

If the check fails, both checkouts are returned to their previous commits (or to the branch, if the checkout was on
one), and the installed command copies – to the previous ones; it prints which check failed and returns code 1. Code 2 means that the rollback failed too –
the commands for manual recovery are printed.

### Updating an old install (no API, no automatic update)

A server installed before the API (e.g. 2026-11-06) is updated by hand, in this order:

1. **Look first** (as the clone's owner, no sudo): `cd ~/setup-server && bin/update --check --server-ref origin/master
   --setup-ref v5.15.0` – setup must be 5.15.0 or newer for test sessions (`test-session-v7`, `media-set-v1`,
   `e2e-shop-source-v1`).
2. **Update** (no sudo; it asks for the password of its own `sudo` calls): `bin/update --server-ref origin/master
   --setup-ref v5.15.0`. It fetches and switches both checkouts, rewrites the installed copies
   (`install-backups`, `install-metrics`, `add-backup-key` and `install-ui --refresh`: `/usr/local/sbin/setup-server-*` and
   every command in `/usr/local/lib/setup-server/bin/`, `bin/test-session` too), restarts the UI, runs the health check
   (these tests, the setup checkout, the runners' PIDs) and returns everything on a failure. It never changes units,
   sudo rules or settings: it prints `note: … differs` for them.
3. **Root, once:** `sudo bin/install-ui`. It writes the sudo rule that now names `test-session`, installs and enables
   `setup-server-test-sessions.service` and `.timer`, and keeps the login, port and Bitbucket tokens. Without it the
   UI cannot run `test-session` (the API answers `503`) and nothing expires sessions.
4. Optional: `/etc/setup-server/test-sessions.env` (root, 0644) with other gate values; `sudo bin/install-auto-update`
   only if this server should follow CI by itself.

**Verify:**

```bash
sudo bin/install-ui --check | grep -E 'would|differs' || echo "install-ui: nothing left to apply"
systemctl list-timers setup-server-test-sessions.timer --no-pager      # next run within a minute
sudo journalctl -u setup-server-test-sessions --since -5min --no-pager  # {"reconciled": []}
sudo -u setup-ui sudo -n /usr/local/lib/setup-server/bin/test-session list   # {"sessions": []}
sudo -u setup make -s -f /srv/setup-server/setup/docker/project.mk setup-capabilities  # … test-session-v7 media-set-v1 e2e-shop-source-v1
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9102/api/v1          # 401 without a token
curl -s -H "Authorization: Bearer $OPS_TOKEN" http://127.0.0.1:9102/api/v1 | jq '[.endpoints[] | select(.needs == "testenv: manage")] | length'  # 10
```

### Automatic update of local clones

All `tests` workflow jobs run on this repository's local runner
`[self-hosted, linux, setup.build]`: tests, channel publishing and the local update. The tests keep the
Ubuntu 22.04 / Python 3.10 environment from `tests/fixtures/ci.Dockerfile`, run in a Docker container on this PC.
The container works with the runner's UID/GID; only the checkout is mounted, without the Docker socket or the user's home directory.
CI runs on a push to any branch of the repo and on a manual workflow_dispatch; PR checks come from the branch push.
The workflow does not run automatically for PRs from external forks. Only a `master` push may, after the tests, publish the channel or update the environment.

GitHub Actions checks `master` and publishes only a verified version on the `deploy/local` branch:

- setup's `Release` workflow, after a successful `Setup compatibility`, publishes in one atomic push the release commit,
  its `vX.Y.Z` tag and `deploy/local`. If `master` changed in the meantime, the whole push is rejected.
- In the Server OPS `tests` workflow, the dependent `publish-local` job, after successful tests, checks the pushed commit
  and pushes `deploy/local`. A PR, a failed CI and an outdated check result do not push the channel.

The local `setup-server-auto-update.timer` checks both channels every minute (with up to 10 s of extra delay).

The workflow also has a dependent `local-update` job: after `publish-local` it runs on this
repository's registered GitHub runner with the labels `[self-hosted, linux, setup.build]`.
It starts the existing `setup-server-auto-update.service`, waits for it to finish and checks that both local
clones are clean, match the channels confirmed by CI and have the commit verified by the workflow. The runner's systemd
service passes `SETUP_SERVER_ROOT`; its account must be allowed to start the update
service non-interactively. The job does not run for PR code. If this repository's runner is not connected, it will wait in the queue;
the independent timer keeps working even when the GitHub job cannot reach the PC.

For the local checks Python 3.10+, Git, Make, Docker with Compose and PHP CLI must be in place; the installer
does not install missing packages. On CachyOS the PHP CLI package is `php`.
It needs only the existing non-interactive Git SSH access. No GitHub API token, self-hosted runner or incoming
network port is needed. After the PC was off it checks again; it also works before a graphical login.

An example for user `tomas`'s two clones; first the preview, then the same command without `--check`:

```bash
cd /home/user/Projects/setup-server
sudo env SETUP_SERVER_USER=tomas SETUP_SERVER_ROOT=/home/user/Projects/runtime/setup-server \
  SETUP_DIRECTORY=/home/user/Projects/setup bin/install-auto-update --check
sudo env SETUP_SERVER_USER=tomas SETUP_SERVER_ROOT=/home/user/Projects/runtime/setup-server \
  SETUP_DIRECTORY=/home/user/Projects/setup bin/install-auto-update
```

The default Server OPS clone is the one the installer is run from, setup is its sibling `setup`;
another server clone is given by `SETUP_SERVER_CHECKOUT`. Both must belong to `SETUP_SERVER_USER` (default –
the owner of the server clone). `SETUP_SERVER_ROOT` here chooses only the state directory `auto-update/`, not the other clones.
The installer does not require Ubuntu and does not change `prepare-host`, packages, projects or runners. When repeated, the existing
units are compared; a running update is not stopped. To change these paths, stop the timer and wait for
the running update service to finish.

`bin/auto-update` keeps `master` in both clones and only does a fast-forward. If there are modified or
untracked files, another branch, an unfinished Git operation, unpublished commits or that user's `make` outside a
container (and outside the test sessions' slice), the update is postponed. When the setup clone it moves is the test
sessions' `$SETUP_SERVER_ROOT/setup`, their running `make`s are waited for with new test work held, as `bin/update` does
(at most `SETUP_SERVER_UPDATE_DRAIN_SECONDS`, then postponed); the unit allows it 85 minutes (re-run
`bin/install-auto-update` for that). A newer local `master` whose CI is still running is not moved back.
The setup update commit must match the release tag corresponding to its `VERSION`. New MAJOR
releases are allowed too: these are two working clones, not a production project's choice of version.

After the change the local tests of both repositories run: the Server OPS unittest and setup level A (`tests/run`,
without the optional Docker integrations). On failure both clones return to their previous commits via `git reset --keep`.
If you started editing during the check, the automation does not delete your work and leaves a clear manual recovery error.
An interrupted update is recovered from the transaction log before the next attempt. Only one
update runs at a time; a version that failed the same checks is not retried until a new one appears or you pass `--retry`.

This mode updates **only the code of the two Git clones**. It does not change the root-owned installed command copies, sudo rules,
units or containers. For those there are still `bin/update` and the corresponding `bin/install-*`; for setup's host helper
copies – `setup/install-host` (on CachyOS update them by hand, do not run the Ubuntu package installation).

```bash
systemctl list-timers setup-server-auto-update.timer
journalctl -u setup-server-auto-update.service -n 50
cat /home/user/Projects/runtime/setup-server/auto-update/status.json
bin/auto-update --check --state-dir /home/user/Projects/runtime/setup-server/auto-update
sudo systemctl disable --now setup-server-auto-update.timer  # stops future attempts
```

Disabling the timer does not interrupt an update already in progress. Wait for it to finish before a manual recovery.
`--check` only fetches and shows; it does not change the working clones. For a manual retry add `--retry` and use
the same `--state-dir` as the service. The status of a successful run is `updated` or `up_to_date`; a channel not yet created –
`waiting_for_ci`; a rolled-back version – `rolled_back`; `updating` after the process has ended requires recovery.

### Setup only (no password)

The shared setup checkout (`/srv/setup-server/setup`) is updated by one command, without the administrator's password and without
updating Server OPS – or in the UI's *Update* ("Update to the newest"):

```bash
sudo bin/update-setup --check          # the current version, the newest release of the same MAJOR, commits
sudo bin/update-setup                  # switches to it
sudo bin/update-setup v2.6.0           # or to the given release tag
sudo bin/update-setup --allow-downgrade v2.6.0   # also when that moves setup back (below)
sudo bin/update-setup --force v2.7.0             # also while live test sessions are active
```

- Only release tags (`vX.Y.Z`), only a clean checkout, not during a pipeline step (`make` of the `setup` account outside a
  container and outside the test sessions' slice: code 75). The test sessions' running `make`s are waited for with new
  test work held, as `bin/update` does (above). If live test sessions are active (`creating`, `ready`, `destroying`), both
  `bin/update-setup` and `bin/update --setup-ref` print which sessions are live and refuse with exit 65 unless `--force`
  is passed. If the switch fails the checkout returns. The Git work is done by the `setup` account.
- **Never back by itself.** A release that is not a descendant of the checkout (setup moved past its newest release with
  `bin/update --setup-ref`, then "Update to the newest") or that lacks a capability (`SETUP_CAPABILITIES` of its
  `docker/project.mk`, read as data) a live test session (creating, ready; `$WORK/test-sessions/*/session.json`'s `setup`)
  was built with is refused – by `--check` too, so the UI's preview has no *Run* – with exit 65 and each reason
  (`downgrade: …`). `--allow-downgrade` does it anyway: in the UI the box *allow a downgrade* of *setup to a release tag*
  (the preview then shows the hazard tape), in the API `{"tag", "allow_downgrade": true}`.
- **The newest release is `master`:** setup releases every merge into `master` itself after a successful CI
  (`Release X.Y.Z`, tag `vX.Y.Z`), so "to the latest" means what `master` has, and prod deploys work (setup's
  `make release ENV=prod` builds only from a release tag). If setup was ever left off a tag (switched by hand),
  *Update* and *Overview* ("Needs attention") show it; to go back – "Update to the newest".
- A new MAJOR – only when the tag is given; the preview warns that projects may need changes.
- **The deploy also does this by itself:** when the deployed commit's `SETUP_MIN_VERSION` is newer than the server's setup, setup 2.7.0+
  `pipeline-deploy` switches setup to the newest release of the same MAJOR and restarts the step.
- A full update (Server OPS and setup together, with the health check) – `bin/update`, below.
- **Off a tag.** When merged setup changes have no release tag yet (its CI, which tags them, is offline), setup goes to
  the branch or commit itself with `bin/update --setup-ref origin/master` (or a commit id) – the UI's "A specific version or
  ref", or `POST /api/v1/setup/update {"ref": "origin/master"}`. Overview and *Update* then say setup is off a tag; for a
  prod release go back to a tag ("Update to the newest") once there is one.

### Manual recovery

When `bin/update` ends with "The automatic return failed" (code 2) or was interrupted unexpectedly:

1. **The previous commits.** They are printed by the line `Previous commits (for a manual return): …`. If you
   no longer have it – the reflog (the first line before the update's `checkout`):

   ```bash
   git -C ~/setup-server reflog -n 5
   (cd / && sudo -u setup -H git -C /srv/setup-server/setup reflog -n 5)
   ```

2. **Why the return failed.** Most often – permissions (`.git` not writable) or corrupted files:

   ```bash
   ls -ld ~/setup-server/.git /srv/setup-server/setup/.git
   sudo chown -R "$USER": ~/setup-server
   sudo chown -R setup:setup /srv/setup-server/setup
   ```

3. **Return** (the same commands the script prints):

   ```bash
   git -C ~/setup-server checkout --force <setup-server commit>
   (cd / && sudo -u setup -H git -C /srv/setup-server/setup checkout --force <setup commit>)
   ```

   If the script also printed a `sudo install … /usr/local/sbin/setup-server-…` (or `… /usr/local/lib/setup-server/bin/`)
   line, run it (the previous copy is kept in a `/tmp/tmp.…` directory). Without it, the installed copies are overwritten from the returned checkout
   by `sudo bin/install-backups --refresh`, `sudo bin/install-metrics --refresh`, `sudo bin/add-backup-key --refresh`
   and `sudo bin/install-ui --refresh`.

4. **Check:**

   ```bash
   cd ~/setup-server && python3 -m unittest discover -s tests
   (cd / && sudo -u setup -H git -C /srv/setup-server/setup describe --tags --always)
   systemctl is-active setup-server-runner 'setup-server-runner@*'   # active; in Bitbucket the runners are ONLINE
   systemctl is-active 'setup-server-github-runner@*'   # active; on GitHub the runner is Idle
   ```

   If the runner is not active, see `journalctl -u setup-server-runner -n 50` (`-u setup-server-github-runner@<scope>`)
   and only then `sudo systemctl start setup-server-runner` (`setup-server-github-runner@<scope>`).

5. **If the checkout is corrupted** (git errors even after `chown`): setup – move the old one aside and let
   `prepare-host` clone it again (while there is no `setup/`, the pipelines will fail):

   ```bash
   sudo mv /srv/setup-server/setup /srv/setup-server/setup.broken
   sudo bin/prepare-host --setup-ref <tag>
   ```

   Server OPS – clone it again alongside and swap:

   ```bash
   git clone git@github.com:BigSant/DockerDevelopmentEnvironmentServer.git ~/setup-server.new
   git -C ~/setup-server.new checkout <commit>
   mv ~/setup-server ~/setup-server.broken && mv ~/setup-server.new ~/setup-server
   ```

## Worker metrics

The worker serves its own Prometheus `/metrics` – what only it knows: DB backups, deploys, the runner and
the disk. The target's metrics (system, website, containers, cron) are a separate setup endpoint on the project's
domain; this one does not duplicate them.

```bash
cd ~/setup-server
sudo bin/install-metrics --check --address 10.8.0.14 --allow 10.8.0.20   # shows the unit and the settings; changes nothing
sudo bin/install-metrics --address 10.8.0.14 --allow 10.8.0.20           # installs and starts
```

- `--address` – where it listens: on the VPN server its VPN address (`10.8.0.14`); the default is `127.0.0.1` (only from the
  server itself). `--allow` – the Prometheus address(es), IP/CIDR, separated by spaces or commas; required with any
  address except `127.0.0.1`/`::1`. `--port` – the default is `9101`.
- **The token is optional.** Access is protected by the IP list; without a token it answers every address on the list.
  `--new-token` – generates a 43-character token (or replaces the existing one; for Prometheus:
  `sudo sed -n 's/^METRICS_TOKEN=//p' /etc/setup-server/metrics.env`), `--no-token` – removes the existing one.
  A token is useful when the list has more addresses than Prometheus (e.g. the whole VPN subnet).
- The settings are kept in `/etc/setup-server/metrics.env` (root, 0600). When run again, settings not given
  (and the token) stay, the service is restarted only if the file changed; the runner service is not touched. The installed copy
  of the command is updated by `bin/update` (see "Updating").
- Access like the target's `/metrics`: not from the list – `403`, with a token – without it or with a wrong one `401`, another path –
  `404`. Without a list or with a token shorter than 24 characters the service does not start (`journalctl -u setup-server-metrics`).
  `X-Forwarded-For` is ignored: there is no proxy in front, clients connect directly.

**Why a separate service, not nginx-proxy.** The worker has no nginx-proxy of its own (the projects' nginx-proxy belongs to
the projects and their releases). A Python standard library HTTP server running as the `setup` account (the owner of the build
directories) reads the files directly: no Docker socket, no root, no new packages. systemd keeps it
read-only (`ProtectSystem=strict`, `NoNewPrivileges`, no capabilities). It listens on one address, so
it is not visible publicly; it takes the VPN address even when the VPN interface comes up later (`IP_FREEBIND`).

**Metrics** (labels `project` – the build directory name, `environment` – `stage`/`prod`):

| Metric | Meaning |
| --- | --- |
| `setup_worker_backup_newest_age_seconds` | How many seconds have passed since the newest backup (file time) |
| `setup_worker_backup_newest_size_bytes` | The size of the newest backup |
| `setup_worker_backups` | How many backups are kept; `0` – the environment is deployed from here (`env/<env>.env`), but there is no backup |
| `setup_worker_deploy_last_timestamp_seconds` | The time of the last deploy (including a failed one) |
| `setup_worker_deploy_last_success` | `1` – the last deploy finished; `0` – it stopped after rsync (`"failed": "after-rsync"`) |
| `setup_worker_deploy_last_success_timestamp_seconds` | The time of the last finished deploy |
| `setup_worker_deploy_last_rollback` | `1` – the last deploy was `rollback=1` |
| `setup_worker_deploy_last_info{ref,commit}` | The last deploy's ref (up to 64 characters) and commit (12 characters) |
| `setup_worker_files_backups`, `setup_worker_files_backup_newest_age_seconds`, `_newest_size_bytes` | The same for file backups (`files-<env>-…Z.tar.gz`, `BACKUP_FILE_PATHS`); `0` – only for an environment with `BACKUP_FILE_PATHS` and only once `setup-server-backup-files.timer` is installed |
| `setup_worker_backup_policy_interval_seconds{series}` | The backup policy (see step 6) of each environment deployed from here: how often the series (`db-short`, `db-full`, `files`) is backed up – `86400` daily, `604800` weekly, `2419200` monthly, `0` off; for alert thresholds that follow the policy |
| `setup_worker_files_target_database_settings` | Each environment with a files deploy target: `1` – its DB settings are stored (`--store-database`, see step 6), `0` – they are not, and none of its DB backups can run |
| `setup_worker_runner_up`, `setup_worker_runner_state{state}`, `setup_worker_runner_restarts` | The `setup-server-runner` (Bitbucket) state from `systemctl show` (`active`, `failed`, `not-found` …) and automatic restarts |
| `setup_worker_bitbucket_runner_up{name}`, `setup_worker_bitbucket_runner_state{name,state}`, `setup_worker_bitbucket_runner_restarts{name}` | The same for every further Bitbucket runner (`bitbucket-runner/<name>`): the service `setup-server-runner@<name>`. If there are none – these lines are absent |
| `setup_worker_github_runner_up{scope}`, `setup_worker_github_runner_state{scope,state}`, `setup_worker_github_runner_restarts{scope}` | The same for every registered GitHub runner (`github-runner/<scope>` with `.runner`): the service `setup-server-github-runner@<scope>`. If there are none – these lines are absent |
| `setup_worker_disk_size_bytes`, `_used_bytes`, `_available_bytes` `{path}` | The file system holding `/srv/setup-server` (like `df`) |
| `setup_metrics_group_up{group}` | `0` if part of a group (`backups`, `deploys`, `runner`, `bitbucket_runner`, `github_runner`, `disk`) could not be read (the reason is in the journal) |

The Bitbucket runner metrics were left as they were (without labels) so that existing alerts and graphs do not change; GitHub
runners have separate metrics with the `scope` label, because there may be several.

Backups – only `worker-<env>-…Z.sql.gz` (nightly and "backup now"). Deploy and "fresh" backups
are not counted, so that they do not hide a stopped timer. The weekly full series (`full-<env>-…Z.sql.gz`) has its own
metrics `setup_worker_full_backups`, `setup_worker_full_backup_newest_age_seconds` and
`setup_worker_full_backup_newest_size_bytes`; `0` for an environment without a full backup is shown only once
`setup-server-backup-full.timer` is installed, so that a server without weekly backups does not raise an alert (or when the policy makes it nightly: `db-full=daily`). A series the backup policy switches off (`off`) expects nothing: no `0` count for it; backups that exist keep their metrics. Deploys – from setup's history
`app/.generated/release/<env>/deployments.json` (the last entry). To check without Prometheus:

```bash
systemctl status setup-server-metrics
sudo -u setup /usr/local/sbin/setup-server-metrics --once          # metrics without the server and the token
curl http://10.8.0.14:9101/metrics                                  # from a listed address, without a token
curl -H "Authorization: Bearer $(sudo sed -n 's/^METRICS_TOKEN=//p' /etc/setup-server/metrics.env)" http://10.8.0.14:9101/metrics   # with the token
```

**Prometheus** (the server is connected to the VPN; `authorization` – only with a token):

```yaml
scrape_configs:
  - job_name: 'setup-worker'
    scheme: http                      # the VPN encrypts the traffic
    metrics_path: /metrics
    scrape_interval: 1m
    authorization:
      credentials_file: /etc/prometheus/tokens/setup-worker
    static_configs:
      - targets: ['10.8.0.14:9101']
```

**Suggested Grafana alert "backup older than 26 h"** (enabled together with the other alerts):

```promql
max by (project, environment) (setup_worker_backup_newest_age_seconds) > 26 * 3600
  or setup_worker_backups == 0
```

For the file backup – the same with `setup_worker_files_backup_newest_age_seconds` and `setup_worker_files_backups`.
For the weekly full backup – "older than 8 days":

```promql
max by (project, environment) (setup_worker_full_backup_newest_age_seconds) > 8 * 24 * 3600
  or setup_worker_full_backups == 0
```

With backup policies (step 6) the thresholds can follow each environment's frequency, and a series that is `off`
raises nothing (here `db-short`, the DB short backup; the same with `series="db-full"` / `"files"` and their metrics):

```promql
max by (project, environment) (setup_worker_backup_newest_age_seconds)
  > on (project, environment) (setup_worker_backup_policy_interval_seconds{series="db-short"} > 0) * 1.1
  or setup_worker_backups == 0
```

Also worth having: `up{job="setup-worker"} == 0` or "no data" (the VPN or the service is down),
`setup_metrics_group_up == 0`, `setup_worker_runner_up == 0`, `setup_worker_github_runner_up == 0`,
`setup_worker_deploy_last_success == 0`.

## Web UI

The server status and the same `bin/` actions in a browser. The UI listens only on `127.0.0.1` (default port `9102`),
so from a computer it is reachable through an SSH tunnel, or through a reverse proxy on the host (nginx) under a public
name the UI is told: `sudo bin/install-ui --allowed-hosts "tests.local"` (`UI_ALLOWED_HOSTS` in `ui.env`; names
separated by spaces, a `:PORT` when the proxy uses one, `""` removes them). The proxy passes the request as it is
(`proxy_set_header Host $host;`, no `Host` or `Origin` rewrite; `X-Forwarded-Proto https` makes the session cookie
`Secure`).

The pages are a dark monospace control board (amber accent, lamps, hazard tape for prod); every text colour keeps at least
4.5:1 contrast on its background and nothing is smaller than 12 px. New pages reuse its parts as described in DESIGN.md.

```bash
cd ~/setup-server
sudo bin/install-ui --check        # account, unit, sudo rule, settings (secrets hidden); changes nothing
sudo bin/install-ui                # installs, starts and shows the password once
```

- `--port` – another port (1024–65535). There is no other address: `--address` accepts only `127.0.0.1`, the service itself does not
  start on another address.
- `--user` – the first administrator's name (default `admin`), `--new-password` – a new password for them (the old one
  no longer works; see "Users and groups" – this is how root always gets access back).
- Run again, it keeps the name, port, password and tokens; it restarts the service only if the file changed.
  The installed copies are updated by `bin/update` (see "Updating").

**Signing in.** On your computer open the tunnel and in the browser – `http://localhost:9102/`:

```bash
ssh -L 9102:127.0.0.1:9102 <server>    # the UI is reachable while the tunnel is open
```

The tunnel goes through the server's SSH; if it does not respond, see `bin/install-ssh` ("Steps", step 7).

A sign-in page opens (name and password; SSH encrypts the traffic). The first time – the `admin` password shown by `install-ui`;
the server keeps only its PBKDF2 hash in `/etc/setup-server/ui.env` (root, 0600). If you forget it –
`sudo bin/install-ui --new-password`. For scripts (`curl -u name:password`) Basic auth also works with any enabled
user's name; the browser's pop-up dialog is gone.

**Users and groups.** The *Users* section (`/users`): who signs in to the UI and what they can do there.

- **A group** gives, for each section (Overview, Projects, Runners, Access, Files, Update, Actions, Instructions, Logs,
  Metrics, Users), "none", "view" (the section is shown) or "manage" (its actions as well: preview and run; Instructions,
  Logs and Metrics are only shown). An action is allowed if the user manages at least one section that contains its form
  (e.g. "Backup now" – Overview, Projects, Files or Actions; starting, stopping, restarting a runner – Overview or
  Runners; adding a project, its targets, its deploy branch and its backup policy – Projects; removing a project – Projects or Overview). Where the user can only view, there are no buttons, and a direct POST gets `403`.
- **A user** belongs to one or more groups; their permission for a section is the highest of them. They can (optionally) be linked
  to a person in *Access* (an SSH key and tools): this is only a link, signing in does not depend on the key. A disabled
  user cannot sign in, their sessions end immediately; a new password ends their other sessions.
- **Default groups:** *Administrators* (manages everything, cannot be changed or deleted), *Operators* (manages Overview, Projects, Runners,
  Files and Actions, views the other sections except Users), *Viewers* (views everything except Users). Their ids are
  `administrators`, `operators` and `viewers`; on start the UI automatically migrates the old Lithuanian group ids in an existing
  `accounts.json` (`administratoriai`, `operatoriai`, `stebetojai`) to them. At least
  one enabled administrator must remain: the UI does not allow the last one to be disabled, removed from the group or deleted. When a new
  section appears, the existing groups get it at the level they have on the closest one (*Runners* and *Projects* – like
  *Actions*; a group that sees the *Overview* also gets "view" on *Projects*, where the project pages moved); later this
  is changed like any other permission.
- **The first administrator.** When the UI starts for the first time, it makes the `ui.env` name (`admin`) a member of the
  *Administrators* group. When the `ui.env` password is changed (`sudo bin/install-ui --new-password`) that user is
  enabled again, put back into *Administrators* with the new password, and their sessions are ended – root's way back if
  everyone got locked out.
- **My account** (`/account`, the name at the top right) – one's own groups, permissions and password change (12–128 characters).
- **Where it is kept:** `/var/lib/setup-server-ui/accounts.json` (`setup-ui`, 0600; passwords – PBKDF2 hashes) and
  `sessions.json` (only the sha256 of session cookies). A session is the cookie `ops_session` (HttpOnly, SameSite=Lax; behind an HTTPS proxy –
  also Secure), it ends after 12 h of inactivity and no later than after 14 days; the "Sign out" button ends it. After 10 failed
  sign-ins from one address within 15 min. (behind the LAN proxy – by the `X-Real-IP` it passes) – `429` from then on until the time has passed. A corrupted `accounts.json` – the UI
  does not start (the journal says why); once it is removed, the `ui.env` user becomes the first administrator again.
- Every change (sign-in, sign-out, saving a user or group, deletion, refusal) is written to
  `ui-actions.log` (`users …`); passwords – never. If the line cannot be written, the change is not made.

**What it shows.** In the navigation, next to *Access* – the number of keys, next to *Update* – a dot: yellow when there is a newer
commit, red when setup is not on a release tag.

- *Runners* (`/runners`) – all of this server's CI runners on one page. GitHub runners are grouped by
  organization or repo (with a link to their GitHub settings): the name on GitHub, the service state, whether it is running a job now,
  the version, whether it starts with the server, restarts and the start, stop, restart buttons. On a runner's page
  (`/runners/github/<scope>`) – its details (and the GitHub ID with a link), **an extra instance** (a free number 2–9,
  the name and the `./config.sh --url …` line already filled in – only the token remains to be pasted) and **removal** (with GitHub's
  "Remove" command or without it). *Add runner* (`/runners/new`) – a new GitHub or Bitbucket runner.
  The Bitbucket runner – `/runners/bitbucket` (replace, remove). The name and labels on GitHub cannot be changed – only by
  removing and adding again. In the Overview the runners are one card (how many are running, how many are running a job).
- *Overview* – at the top "Needs attention": everything that is broken or waiting (failed units, setup off a tag, a newer
  version, little space, a failed deploy, a stopped secret store, unhealthy containers, a late or missing backup),
  each with a link. Which backup is watched follows the environment's backup policy (see "DB backups"): the DB short (registry)
  series while `db-short` is not `off`, else the DB full series while `db-full` is not `off`, else none (the alarm says
  `old DB short backup`, `no DB full backup`, …); it is late after 26 h (`daily`),
  8 days (`weekly`) or 29 days (`monthly`). The files backup is watched the same way by its own frequency, while the files
  timer is installed and `files` is not `off`. An environment whose policy is all `off` raises no backup alarm; one without a
  target or a development one none either. A backup alarm leads to the environment's backup forms (`/project/NAME#backup-ENV`). Then – the Server OPS version (installed and of the administrator's clone), the shared setup checkout's version
  (commit, whether it is a release tag, how far ahead origin/master is as of the last fetch), the runner summary, the nightly and weekly full backup timers (last run, result, next), the metrics service,
  the nightly file backup timer, the UI itself, the free space on the disk holding `/srv/setup-server`. Next to every installed service – its buttons
  (start, stop, restart; backups – "Start"), which lead to the same preview as the other actions.
- *Overview → Projects* – every build directory: repo URL, environments (stage/prod), target (`target*.env`, not a secret),
  the last deploy (time, commit, success or not, rollback), the newest nightly and weekly full backup (age,
  size, how many are kept), whether `<PROJECT_NAME>-<env>-secrets` is running, the containers (state, health) and the latest
  Bitbucket pipelines.
- *Projects* (`/projects`) – where projects are managed. The list: how many projects and environments, how many have no target,
  deploy to another server or failed their last deploy; per environment its target, the last deploy and its state, with a link to
  the project's settings. A deploy names the branch its commit comes from (`master · v1.2.0 · 2 h ago · 3 behind`; on the project
  page `branch master (3 commits behind origin/master)`), read from the code clone's already fetched `origin/*` branches – the
  server fetches nothing for it, and git runs there without hooks, fsmonitor or system config; unknown, it is left out. *+ Add a project* (`/projects/new`) – the env repo URL, the code repo URL (optional), the name (optional),
  *monorepo* (`--monorepo`), *the account key* (`--shared-key`) and the targets: one for every environment (`target.env`), prod's and
  stage's own, and further `ENV=target` lines (`local`, `local:/PATH`, `ssh://USER@HOST[:PORT]/PATH`, `files:` in front for files only).
  Each target field has its type in front: *Docker stack* or *Files only* (`--target …=files:…`: a server without Docker, only the
  code goes there); *Change the target* and *Add an environment* have the same choice. A files-only environment carries a quiet
  `files only` chip on the Projects list and on the project page, where *Containers* and *Secret store* read `not used (files
  only)` and no container or secret-store alarm is raised for it. Its database is backed up over SSH (step 6, "A files deploy
  target"): its DB backup rows, policy form and "Backup now" are as for any environment, plus a *DB settings* row – the
  database, user, host, port and when a deployment step stored them (never the password), or `not stored` with what to do;
  without them the environment is bad (`no DB settings` on Projects, Backups and the Overview). The project page (`/project/<name>`)
  shows each environment (the last successful deploy, all of its backups – DB short, DB full, DB short/full fresh, DB
  pre-deploy, files –, each container's
  `docker logs` – the last 200, 500 or 2000 lines – and "Backup now on the server"), then **Settings**: the layout and repos, every
  environment with its target and target file (`target.env` shared or `target.<env>.env` its own), *Change the target* and
  *Add an environment* (a name of lowercase letters and digits, 2–16, not `local`/`test`; it deploys once the project lists it in
  `STAGE_ENVIRONMENTS`), and *Remove an environment's own target* (only when a shared `target.env` remains). Each environment
  (not a development one) also has *DB short backup*, *DB full backup*, *DB short, fresh* and *Files backup* rows and a
  *Backup policy* row (`DB short daily · DB full weekly · files daily`, `DB full only, daily`, `DB off · files daily`, `off`;
  "(default)" when nothing is changed) and, next to "Backup now", a *Backup policy* form (`#backup-ENV`): a select for the DB
  short (`db-short`: daily, weekly, off), DB full (`db-full`: daily, weekly, monthly – every 4 weeks, off) and files series
  (`files`: daily, weekly, off – only when the environment has `BACKUP_FILE_PATHS` or files backups; otherwise its value is sent
  unchanged); the preview lists what changes (`db-short: daily → off`) and warns above "Run" when the database would no longer be
  backed up at all. In the list each environment's second line shows the newest DB backup the policy watches: `DB short 5 h ago`,
  `DB full 2 d ago` (DB full only), `no DB short backup`, or a quiet `backups off`. *Backups* (`/projects/backups`, linked from *Projects* and *Actions → Backups*) – every
  project environment in one table (50 projects fit): the project, the environment, its policy (`· default` when unchanged), the
  age of the newest backup in the *DB short*, *DB full* and *Files* columns (`late` / `none` in red for the series the alarm
  watches, `off` quiet); late or missing ones first (`?sort=name` by name), a filter by name or repo, "only late or missing" and
  the policy (not the default, DB full only, DB off), with "N of M"; each row leads to the environment's policy form. Then who reaches the project
  (*Access*), its pipelines and *Remove*.
- *Access* – developer keys: for each – how many prod, stage and other environments it reaches and at what level (`make ssh`),
  backups (`make db-pull`: the all-projects level and the environments above it), networks and last use; search by key
  or project; the latest activity of all keys. "Add key" – public key, name, networks, initial backups (all
  projects, prod, stage) and access (prod, stage). On a key's page there are two cards – *Access (make ssh)* and *Backups
  (make db-pull)*, both with:
  - *All at once* – one level (or "—", revoke) for all prod, all stage or all environments, for all projects
    or only where the key already has a permission; the backups card also has "all projects" (including new ones);
  - *Projects* – a row per project, its environments (prod, stage, others) side by side, the level – a button bar (in backups "all: db"
    – an environment without its own permission, the all-projects level applies); a filter by name and "only with permission" (only the shown
    environments are changed, hidden ones stay);
  - *Key settings* – "Person" (first and last name, shown instead of the key name, and the login name for the tools –
    `bin/tool-access --full-name … --login …`), networks, a new public key (applies to all environments), permissions for a project
    that does not exist yet; revoking the key;
  - *Activity* – who, when, from where: logins, backups, shells (level, duration, result, session recording), commands,
    rejected attempts; on a session's page – the typed lines.

  All changes are the same `add-backup-key` command with the key's full permission list; the preview above the command shows what
  will change (`+` new, `~` another level, `−` revoked). On the project page – who reaches that project's environments.
  The third tab *Tools* – `bin/tool-access`: the key's tools password (entered, not shown, the date it was set) and
  the project environments whose tools it opens (a failed send is marked), with the same *All at once*
  (tools or "—" for all prod, stage, other or all environments; local and test – never). In the list – a *Tools* column, at the bottom of the
  page "Tool access" – this server's addresses and "Send again" (see "Tool access").
- *Files* – file backups (`BACKUP_FILE_PATHS`, see "File backups"): every environment with its paths and newest backup;
  on the environment page – all of its backups and "Files backup now"; on a backup's page – the files with search, what is new, changed
  and gone since the previous backup; on a file's page – the contents, the differences from the previous backup and "Download". Read-
  only: neither the backups nor the target are changed. "Needs attention" shows a file backup older than 26 h (when the timer is installed).
- *Update* – Server OPS and setup: version, commit, whether it is a release tag, how far ahead origin/master is.
  "Update to the newest" – Server OPS to `origin/master` (`bin/update`, see "Updating"), setup – to the newest
  release of the same MAJOR (`bin/update-setup`; every merge into master makes a setup release); a specific version
  or a new MAJOR – "A specific version or ref".
- *Users* – the UI's users and groups (see "Users and groups"); without the "view" permission the section is not shown.
- *Metrics* – the worker's `/metrics` as Prometheus sees it (`setup-server-metrics --once`, without a token), and which
  groups were collected.
- *Logs* – developer activity (all keys), `ui-actions.log`, `backup-pulls.log`, `access.log`, the Server OPS services' journal (50 lines each) and the latest
  actions with their output.
- *Instructions* – how to prepare another server as a project target (`bin/add-project --target ENV=ssh://…`): you choose the OS
  (Ubuntu, Debian; CentOS/AlmaLinux/Rocky – untested), the control panel (DirectAdmin or none), the environment (prod, stage) and
  SSL (Let's Encrypt, own, no SSL – VPN only), enter the server, user, directory, domain, port and get
  numbered steps with commands: how to find out the OS and architecture on the target (`/etc/os-release`, `uname -m`),
  packages, Docker, the user and the `docker` group, the directory, the worker's key (the real one, from
  `/srv/setup-server/.ssh/id_ed25519.pub`), the firewall (DirectAdmin – also CSF: after `csf -r` Docker restores its
  rules, `live-restore` keeps the containers running), swap, ports, the DirectAdmin domain (directories
  `/home/USER/docker/<environment>`: stage and prod can belong to one user), DNS (the website and `*.` for the tools;
  Cloudflare – the tools' wildcard DNS only), the certificate and the proxy (enabled after the first deploy),
  `env/<env>.env.example` (limits – ceilings, stage – a small buffer pool), passwords (exporting the PS keys from the existing
  shop's `parameters.php`), Access keys for both repos, registration, host key comparison, the workspace runner and
  the first deploy. Every step
  names its source; where setup does not describe anything yet (DirectAdmin proxy, a certificate without a panel, a non-Debian OS), this
  is marked with a warning. The page runs nothing; the button opens *Projects → Add a project* with the target filled in.
  Next to it – an *example* (`/instructions/example`): the whole addition of a project with made-up names (PrestaShop with an environment
  repo and a separate code repo, stage on a DirectAdmin server, the website in a subfolder of a shared hostname) and what trips up a real
  addition: versions and disk space, Docker for the user, Access keys for both repos, the host key before `BatchMode`,
  the runner level, `Alias` and the proxy for a subfolder, cancellation.

**Actions.** Each one is first run with `--check`: the page shows the command and its output. Only then does
"Run" start **the same** command without `--check` (the preview is valid for 15 min. and once; if `--check` ended
with an error, there is no "Run"). One action runs at a time; its page refreshes until it finishes.

| Action | What it runs (`L` = `/usr/local/lib/setup-server/bin`) |
| --- | --- |
| Add a project (*Projects*; API: `POST /api/v1/projects`) | `sudo -n L/add-project --access [--shared-key] [--monorepo] --target … [NAME] URL [CODE_URL]` (the target is required for a new project) |
| Change the target, add an environment (project page; API: `POST /api/v1/projects/NAME/targets`) | `sudo -n L/add-project [--monorepo] --target ENV=TARGET NAME URL [CODE_URL]` – the project's own URLs, as the status reads them from its clones; the clones are kept |
| Remove an environment's own target (project page; API: `DELETE /api/v1/projects/NAME/targets/ENV`) | `sudo -n L/add-project --remove-target ENV --name NAME` |
| DB dump for test sessions (API only: `POST /api/v1/projects/NAME/backups/import`) | `sudo -n L/backup-import --project NAME --env ENV [--time T] UPLOAD.sql.gz` |
| Deploy branch (API: `POST /api/v1/projects/NAME/branch`) | `sudo -n L/add-project --deploy-branch BRANCH --name NAME` |
| Remove project (on the project page) | `sudo -n L/remove-project [--with-backups] NAME` |
| Remote backups (*Projects → Backups*) | `sudo -n L/backup-remote --manage …` ([destinations, assignments, transfers and settings](#remote-backup-copies)) |
| Install runner (*Runners*) | `sudo -n L/install-runner --provider bitbucket\|github [--name …] [--instance N] [--tarball URL\|FILE [--sha256 …]]`; the dialog text – via stdin |
| Remove runner (*Runners*) | `sudo -n L/install-runner --provider github --remove --scope …` (the GitHub "Remove" command – via stdin, not shown) or `--remove` (Bitbucket) |
| Backup timers (nightly DB short, weekly DB full and files) | `sudo -n L/install-backups [--at HH:MM] [--full-at "DAY HH:MM"] [--files-at HH:MM]` – when they run; how often each environment is backed up is its backup policy (project page, *Projects → Backups*) |
| Backup now on the server (also on the project and *Files* pages) | `sudo -n L/backup-projects [--full\|--files] [PROJECT [ENV]]` – without Bitbucket, works for GitHub projects too; it backs up whatever the backup policy says |
| Backup policy (project page) | `sudo -n L/backup-projects --set PROJECT ENV db-short=… db-full=… files=…` (the preview: the same with `--check` at the end); the project and environment must be in the status, not a development one |
| SSH from the VPN | `sudo -n L/install-ssh [--from NETWORKS]` |
| Services (also in the Overview) | `sudo -n L/server-unit start\|stop\|restart UNIT` (see below) |
| Worker metrics | `sudo -n L/install-metrics [--address …] [--allow …] [--port …] [--new-token\|--no-token]` |
| Keys (*Access*) | `sudo -n L/add-backup-key [-] --name … [--from …] --pull-all … --pull …\|--no-pulls --grant …\|--no-grants` (all lists explicit; a new key via stdin, for an existing one – without it), `--remove NAME` |
| Tool access (the key's *Tools*, *Access*) | `sudo -n L/tool-access --name … --tools …\|--no-tools`, `--name … --password -` (the password via stdin, in the output – `<hidden>`) `\|--no-password`, `--name … --full-name … --login …`, `--allowed-ips …\|--no-allowed-ips`, `--apply` |
| Prepare the server | `sudo -n L/prepare-host [--setup-ref …]` (`--check` code 1 – "Needs attention" – still allows running) |
| Update setup (*Update*) | `sudo -n L/update-setup [--allow-downgrade] [vX.Y.Z]` (only release tags, no password; never back without `--allow-downgrade`) |
| Update Server OPS (*Update*) | `sudo -n -H -u <clone owner> <clone>/bin/update --server-ref origin/master` (or other `--server-ref`/`--setup-ref`) |
| Deploy, "backup now", runner test | Bitbucket API (see below) |

- Names, URLs, targets, refs, times and addresses are checked against strict patterns, the command is passed as an argument list
  (not a shell line): `;`, `$(…)` or `--option` in place of a value are rejected even before `--check`.
- **Runner dialog.** The text of the Bitbucket "Runner installation" dialog or the GitHub "New self-hosted runner" page
  is pasted into a field and passed to the command through stdin – like `sudo bin/install-runner < dialog.txt`. It is never
  written anywhere; the `--OAuthClientSecret` and `--token` values are replaced with `<hidden>` in the output. Between the preview and "Run"
  the text is kept only in the UI's memory (after a restart – paste it again).
- **Update** runs as the owner of the clone `install-ui` was run from; sudo must work for them without a
  password (see "Updating"), otherwise – in a terminal.
- **Services.** `bin/server-unit` manages only Server OPS units and only with allowed actions; what to do and with what is
  set by its own list, not by the caller. `--check` shows the unit's state and whether a pipeline step is running (stopping
  or restarting the runner would interrupt it).

  | UNIT | Actions | systemd unit |
  | --- | --- | --- |
  | `runner` | start, stop, restart | `setup-server-runner.service` (the first Bitbucket runner) |
  | `runner@NAME` | start, stop, restart | `setup-server-runner@NAME.service` (a further Bitbucket runner) |
  | `github-runner@SCOPE` | start, stop, restart | `setup-server-github-runner@SCOPE.service` (only a registered SCOPE) |
  | `metrics` | start, stop, restart | `setup-server-metrics.service` |
  | `backup`, `backup-full`, `backup-files` | start (waits until the backup finishes) | `setup-server-backup.service`, `setup-server-backup-full.service`, `setup-server-backup-files.service` |
  | `ui` | restart (rereads `ui.env`, e.g. new tokens) | `setup-server-ui.service` |

  By hand: `sudo bin/server-unit --check restart runner`.
- **What the UI does not do:** `bin/install-ui` (port, name, password) and the manual recovery after a failed
  `bin/update` (see "Manual recovery") stay in the terminal: they change the UI itself or are needed when it is not working.

**Test environments in the web UI** (`/testenv`, *Tests* in the navigation; the section *Test environments*: "view"
reads, "manage" acts – the API's permission, the same groups). The pages run the API's own requests (`testenv_request`
and `bin/test-session`, the same validation and audit lines), each action previewed first and run on "Run":
- **`/testenv`** – every project: its session (state, commits, data set, expiry, URL, memory counted) and its newest runs.
- **`/testenv/sessions/<id>`** – one session by its id, live or ended (while its record is readable, 24 h): its facts (a
  failed create's diagnostics: the step, its containers' states, the shop logs read, and with "manage" their text at
  `/testenv/sessions/<id>/diagnostics`), its runs, its *Log* and, while it is ready, its *Shop logs* (both "manage";
  `/testenv/sessions/<id>/shop-logs`: a form of `since`, `lines` and `level` over the shop's and php-fpm's log lines) and its **unified report** (`/testenv/sessions/<id>/report`: the gate, the cases per outcome,
  the failed and blocked ones by category – `defect`, `question`, `environment`, unannotated, each a filter –, its kinds,
  and its cases 200 a page, by default the ones that did not pass, with their annotations, file:line and error;
  *Download report.zip*, the HTML report).
  The **Security** tab at `/testenv/sessions/<id>/report?view=security` shows the report's security status,
  new findings by risk, catalog time in UTC, source results, accepted exceptions, browser tests and CWE coverage.
  Each result list shows up to 200 rows per page. A version match adds no test coverage by itself.
  The overview links to the tab and shows the same status, new count and catalog time. Older reports without
  the optional `security` summary show **Unavailable**. Rebuilding the report with a current `tf report render`
  recovers what the saved results support. Both views use the same session permissions and report API.
- **`/testenv/project/<name>`** – the session, the project's sessions (the ended ones still readable, each to its page),
  the project's runs newest first (20 a page, *Older →*), and with "manage":
  *Create a session* (data set, environment ref, shop ref, TTL), *Run the suite* – the API's fields: target
  test/stage/live, `kind` (e2e or a check kind), `workers` (1–8 or `auto`; empty: the project's default), grep,
  grep_invert, spec files, `deploy_check`, `stage_write_safe`; folded below them `projects`, `report` (add/new) and
  `tests_ref`, a check kind's selection (`area`, `module`, `asana`, `changed`, `suite`, `case`), and `rerun_failed`,
  `rerun_not_run`, `env_ref` (stage/live) and a `patch` (test; the form's 256 KiB limit, the API takes 1 MiB; the
  preview shows it as a diff) – each checked as the API checks it, and the fields of the shared framework only where the
  API takes them (a check kind not on stage/live, `env_ref` not on test) –, *Extend* and *Destroy*. The session's facts
  include its setup (tag or commit, whether its images were built first), the shared framework and when
  `autotest-prepare` made it ready, its media set, what was left out of its shop code, its `client_run_id`, and when it
  was ready and ended.
- **`/testenv/runs/<id>`** – a run as a page: state, target, selection (kind, a check kind's selection, report mode,
  projects, tests_ref, the run it continues), counts, commits (env, specs, the project's own specs with a `tests_ref`,
  shop), times (created, started, finished), its place in the queue and `queue_note`, how `workers: auto` chose
  (`workers_auto`), Playwright's errors, while
  it runs its failures so far (*Failed so far*: title, id, file:line, error, annotations), each
  test that did not pass with its `[CODE]` id, file:line, failed step, annotations (`defect`, `question`, `environment`, …),
  error and artifacts (downloaded as files, `Content-Security-Policy: sandbox`), a
  snapshot's page; with "manage" the end of its log (64 KB, credentials redacted) and *Cancel* while it runs, and on a
  finished e2e run of a session *Run the N tests that did not run* (a timed-out or cancelled run: `rerun_not_run`) and
  *Rerun the N failed* (`rerun_failed`), each previewed as its `POST /runs`; a run that continues another links it.
  A finished run's *Timing*: wall time, its tests together, the wait for locks and its share, the resources waited for
  longest, and every test – the slowest 20 first, *by total* / *by waiting* / *by own time* (`?sort=`, `?toffset=`) –
  each linked to its history: **`/testenv/project/<name>/test?id=<test_id>`**, that test in the project's runs and
  sessions, newest first, with its outcome, total, waiting and own time (median, fastest, slowest).
  Playwright's HTML report is not served: the page is built from its JSON (the session's unified report has its own
  page and zip, above).
- **A snapshot** (*A snapshot of a page* on the project page, "manage"): of the session (target test) or of the STAGE or
  LIVE site, a path of the site; it waits for the page (up to 4 minutes) and opens the snapshot's run page (its
  accessibility tree, screenshot). **A run's whole log** page by page: `/testenv/runs/<id>/log` (the last page;
  `?offset=` any; "manage"), linked under the end of the log on the run page.
- **Parity with the API.** Every route of the test-environment API and every field of its request bodies has its page,
  link or form field here; `tests/test_ui.py` holds them against each other (`WEB_COUNTERPARTS`) and fails on a new one
  without it. API-only, each with its reason there: `POST /runs/cancel` (an agent's `client_run_id`; a person cancels
  the run itself), `client_run_id` (an agent's retry key), `storage_states` (Vault's handoff, read by root for an
  agent), a snapshot's `role` (only `guest`) and the server actions' `check` (the UI previews every action first).
- **`/testenv/settings`** – the group *Administrators* only: every key of `/etc/setup-server/test-sessions.env` with what it
  does, its value in the file, the default and the effective value; a change is previewed, then written by
  `bin/test-session settings-set` as root (each value checked first; other lines kept). `UI_ALLOWED_HOSTS` and the tests
  slice's `MemoryMax` are shown read-only with their command: `bin/install-ui` writes the UI's own sudo rule and unit, so
  the UI never runs it.
- **Projects** can be registered for testing alone. *Add an environment* adds a deployment target later.
  *Deploy branch* sets the branch that new sessions trust.
- **Test settings** lets administrators configure and check the test host pool. Sessions and runs show their
  assigned hosts. Select the session by ID to see its queue, reports and controls.

**Deploys through Bitbucket.** On the project page – "Deploy to stage", "Deploy to prod" and for every extra environment
"Deploy to demo" (custom pipelines `deploy-stage`, `deploy-<env>`, `deploy-production` with the variables `REF` (only when
given; empty – setup 6 deploys the newest commit of the deploy branch), `IMAGES`, `BACKUP`), "Roll back stage", "Roll back
prod" and "Roll back demo" (setup 6: `rollback-stage`, `rollback-production`, `rollback-<env>` with `REF` – the deployed tag
or commit to return to, empty – the deploy before the last – and `IMAGES`; setup takes a database backup, undoes the
script migrations and SQL migrations of the later deploys, then returns the code), "Backup now" (`backup-now`, with
FULL checked – with the variable `FULL=yes`; unchecked the variable is not sent) and "Runner
test" (`runner-test`).

The forms follow the project's `bitbucket-pipelines.yml` as `bin/server-status` reads it in the build root (its custom
pipelines and the variable names its `variables:` lists declare):

- **setup 6 template** (it has `rollback-*`): the rollback forms, no ROLLBACK box on the deploy. **Project variables** –
  setup 6 passes every variable the project declares, except its own (`REF`, `IMAGES`, `CRON`, `BACKUP`, `ROLLBACK`,
  `HEALTH`), to the project's deploy scripts: the deploy form takes them as `NAME=value` lines (checked like setup does:
  capitals, digits and `_`, not `DEPLOY_`/`SETUP_`/`BITBUCKET_`/`GITHUB_`, one line of at most 1024 characters, and
  declared by the project). `CACHE=yes` stays a box when the project declares `CACHE`: it goes to the project's cache
  script; unticked, the script decides.
- **setup 5 template** (no `rollback-*`): the deploy keeps the ROLLBACK box (sent as `ROLLBACK=yes` only when ticked) and
  no rollback forms are offered; a `rollback-*` request is refused.
- **No file read** (an older status, or none in the build root): both are offered, with a note.

**Moving a project to setup 6** (a new MAJOR): `bin/update-setup` and the nightly update stay within the current MAJOR, so
a build server moves only by hand – Update → "setup to a release tag" (`v6.0.0`) – together with the projects'
`bitbucket-pipelines.yml` (setup 6 template) and their own cache and OPcache deploy scripts (setup's RELEASES, 6.0.0). The UI starts them through the Bitbucket API, so the history stays in Bitbucket (Pipelines,
Deployments), while the work is done by the runner on this server. The repo is the `origin` URL of the build directory's `app/`, the branch – its
`origin/HEAD` (it can be changed in the form). The preview shows the request (JSON), "Run" sends it and shows a link to
the pipeline. Starting pipelines for GitHub projects is not supported yet.

```bash
sudo nano /etc/setup-server/ui.env        # write the token (see below)
sudo systemctl restart setup-server-ui    # the service reads the tokens when it starts (or in the Overview: Web UI → Restart)
```

```ini
BITBUCKET_ACCESS_TOKEN_ALPHA_SHOP=…    # for one build directory: the name in uppercase, - replaced with _
BITBUCKET_ACCESS_TOKEN=…                  # for all others (e.g. a workspace access token)
```

The token is a Bitbucket *Repository* or *Workspace access token* (Bearer) with the permissions **Repositories: Read** and
**Pipelines: Read, Write** (and **Pull requests: Read** for the API's `pull-requests`, see "API for agents"). It is kept only in `ui.env` (root, 0600), the service gets it through the environment; it is
not passed to commands, not shown on pages, not written to logs (the log has only the variable name). It is sent only to
`api.bitbucket.org`, redirects are not followed.

**Permissions and why.**

- The UI runs as **a separate account `setup-ui`** (no shell and no home directory), not `setup`: pipeline steps run as
  `setup`, and they must not be given the UI's permissions. `setup-ui` is in the `setup` group (it reaches `/srv/setup-server`, 0750, and
  its own log), but **not** in the `docker` group (if it is, `install-ui` refuses).
- What needs root the UI does only through `sudo -n` according to `/etc/sudoers.d/setup-server-ui` (checked with `visudo -cf`):
  with root permissions – only the root-owned copies in `/usr/local/lib/setup-server/bin/` (`add-project`, `remove-project`,
  `install-backups`, `install-metrics`, `install-runner`, `install-ssh`, `add-backup-key`, `backup-projects`, `prepare-host`,
  `server-status`, `server-unit`, `update-setup`), never
  the administrator's clone, which its owner can change. `bin/update` – only with the clone owner's permissions (it does not run as root).
- sudo does not restrict the arguments: the limit is set by the UI's check and by the commands themselves. So through these commands `setup-ui`
  (e.g. `install-runner`, `prepare-host`) has administrator power; it is protected by `127.0.0.1`, the sign-in, group permissions
  and the CSRF token.
- The status is read by one read-only command `server-status` (JSON): `systemctl show`, `journalctl`, versions and disk –
  with root permissions, and the build directories, Docker containers and the secret store – with the `setup` account's permissions. A symlink planted by a pipeline
  therefore reveals nothing more, and only the target values come out of the env files. Container logs –
  only of that project environment's container (from the same list the overview shows), in its Docker context. By hand:
  `sudo /usr/local/lib/setup-server/bin/server-status | less` (`--logs 100` – logs,
  `--container-logs PROJECT ENV CONTAINER [LINES]`, `--metrics`, `--files PROJECT ENV BACKUP` – a file backup's list,
  `--file PROJECT ENV BACKUP PATH` – one of its files). File backups are read with the `setup` account's permissions and are never
  unpacked anywhere: only the requested file is read.
- **systemd.** `NoNewPrivileges` is off: no `sudo` would work with it. `ProtectSystem`, `ProtectHome`, `PrivateTmp`
  are off too: the actions run in the service's namespace and write `/usr`, `/etc` (installations), the administrator's clone
  (`bin/update`) and `/tmp` (previous copies for a manual return). What does no harm is kept: `ProtectKernelModules`,
  `ProtectControlGroups`, `LockPersonality`, `RestrictRealtime`. `KillMode=process`: only the UI is restarted, a running
  action continues.
- **CSRF.** Every form (including sign-out) has a token – an HMAC of the user name with a key the service creates when it starts
  (after a restart open forms no longer work: refresh the page). A POST without it or with a foreign `Origin` – `403`. `Host` must be
  `127.0.0.1` or `localhost`, or exactly a `UI_ALLOWED_HOSTS` name (protection against DNS rebinding: the name is the
  operator's, a request's own name is never trusted), otherwise – `400`; an `Origin`, when a browser sends one, exactly
  `http://<that name>` or `https://<that name>` (or a loopback one), otherwise – `403`. The name, password and tokens are compared
  in constant time.

**Log.** Every action is written to `/srv/setup-server/ui-actions.log` (append-only): time, user,
client, command (argv) and exit code; for pipelines – repo, pipeline, variables, the HTTP response and the token's
variable name. Stdin (the runner dialog, a key) and tokens are not written. If the line cannot be written, the action is not run.
sudo itself also records every command. The actions' output – `/var/lib/setup-server-ui/jobs/` (`setup-ui`, 0700;
the last 100 are kept).

```bash
systemctl status setup-server-ui
journalctl -u setup-server-ui -n 50                 # rejected sign-ins and CSRF, errors
sudo tail -n 20 /srv/setup-server/ui-actions.log
```

### API for agents

A read-only JSON API for LLM agents and scripts on other computers: when each project environment was deployed (which
ref, commit and branch) and whether that worked, its backups against the backup policy, the newest pipeline runs and pull
requests, what needs a look. It is part of the web UI (the same status and the same alarm logic as the pages), so it is
reached the same way: `https://ops.local/api/v1/…` on the LAN (nginx), or `http://localhost:9102/api/v1/…` through the
SSH tunnel.

**A token.** *Users* → *API tokens* → "+ New token": a name (who uses it, e.g. `release-agent`), its groups, and an
optional **project scope** (space/comma-separated project names; empty = all projects). Project-scoped tokens may also
be supplied via the `API_PROJECT_TOKENS` environment variable (`token:label:alpha,beta`, semicolon/newline-separated).
A token scoped to `alpha` can manage `alpha`'s sessions and runs, and receives `403` (`reason: "project_scope"`) when
attempting to mutate another project's session or run. Every mutating test-session and run action records `actor` (the
token label or web user) in both `ui-actions.log` and the session/run `audit` trail. The groups
decide what it reads, as they do for a user: the endpoints need "view" of *Overview* or *Projects* (make e.g. a group
"Agents" with those two). The token (`ops_` and 43 characters) is shown **once**, on the page right after it is made;
only its sha256 is kept (`accounts.json`, next to the users), it is never written to a log. Lost – "Regenerate" (the old one
stops working at once). "Disabled" or deleted – its requests get `401`. "Last used" is updated at most every 5 minutes.
Creating, changing, regenerating and deleting a token are `users token …` lines in `ui-actions.log` and need *Users*: manage.

```bash
export OPS_TOKEN=ops_…
curl -s -H "Authorization: Bearer $OPS_TOKEN" https://ops.local/api/v1             # who am I, every endpoint
curl -s -H "Authorization: Bearer $OPS_TOKEN" https://ops.local/api/v1/projects | jq '.projects[] | {name, state}'
```

(`ops.local` has a certificate of its own: give curl `--cacert` with it, or `-k` on a trusted LAN.)

**Endpoints** (GET; JSON; `Cache-Control: no-store`; timestamps ISO 8601 UTC, ages in seconds; `ui` fields are paths of the web UI):

| Path | Needs | What |
|---|---|---|
| `/api/v1` | a token | the caller, its permissions and every endpoint with a description (an agent's first call) |
| `/api/v1/openapi.json` | a token | the OpenAPI 3.1 description |
| `/api/v1/overview` | Overview: view | `attention` (the Overview's "Needs attention" as text: failed units, failed deploys, late or missing backups, disk), the units and timers, the versions of Server OPS and setup (commit, tag, how far behind), the free disk |
| `/api/v1/projects` | Projects: view | every project: repositories, branch, `last_deploy_at`, and per environment `state` (ok / bad / idle) and `problems` (the words of the Projects board), `mode` (docker / files), `last_deploy` and `last_successful_deploy` (`at`, `ref`, `commit`, `branch`, `succeeded`, `failed`, `rollback`), `backup_policy`, the newest backup of each series (`db-short`, `db-full`, `files`, `fresh`: `newest_at`, `age_seconds`, `size_bytes`, `count`), and `database_settings` (a files target: `stored`, and when stored `name`, `user`, `host`, `port`, `stored_at` – never the password; `null` for a Docker target) |
| `/api/v1/projects/NAME` | Projects: view | one project as above, each environment also with its `target` (mode, ssh, path, Docker context), `containers` (name, state, health) and `secret_store` |
| `/api/v1/projects/NAME/pipelines` | Projects: view | the newest Bitbucket pipeline runs (as on the project page): number, state, result, trigger, pipeline, ref, commit, pull request, times, link. A GitHub project: `runs: null` and a link to its Actions |
| `/api/v1/projects/NAME/pull-requests` | Projects: view | the 10 most recently updated pull requests (open, merged, declined, superseded) of the environment repo and the code repo on Bitbucket, and `latest`: id, title, state, author, branches, merge commit, times, link |
| `/api/v1/backups` | Projects: view | the *Backups* page as a list: every environment's `mode`, policy, the newest backup of each series, `problems`, `database_settings` (as above), the late or missing first |
| `/api/v1/deploys` | Projects: view | every deploy of every project environment, oldest first, for polling: `?since=CURSOR` gives only the deploys new or changed since the answer that gave the cursor (see below) |
| `/api/v1/server/ssh-key` | Projects: view | `{"public_key", "fingerprint"}`: the setup account's public key, which a new project's repositories (a Bitbucket access key) and deploy targets (`authorized_keys`) must let in before `POST /projects`; `503` when the host has none (`bin/prepare-host`) |

**Polling deploys** (`/api/v1/deploys`). The answer is `{"deploys": [...], "cursor": "…", "more", "reset", "gap", "errors"}`;
send `cursor` back as `?since=` next time. Without `since` it gives the newest 20 (no replay of the history) and a
cursor after them; with it, what came since, at most `?limit=` (default 200, at most 1000; `more: true`: call again
with the new cursor). Each deploy: `id`, `project`, `environment`, `mode` (docker / files: its target now), `ref`,
`commit`, `branch` (the code repo's branch holding it; the newest 20 per environment, else `null`), `at`,
`outcome` (`succeeded`, `failed` or `incomplete`: running now, or killed), `succeeded`, `failed_step`, `health`,
`rollback`, `attempt` (setup's attempt id, when the deploy had one). setup records a deploy as `incomplete` as soon
as the code reaches the target and rewrites that entry when it completes or fails, so **a deploy comes again under
the same `id` when its outcome changes** – keep the newest per `id`. The id is a hash of the project, environment,
position in that environment's `deployments.json`, time, commit and attempt: setup only appends to the history and
keeps those fields when it rewrites the last entry, so the id holds for the entry's life (a deleted and remade
history gives new ids). Server OPS keeps a journal of what it has seen and when (`deploy-journal.json` beside the
access log, newest 20 000 records); the cursor is that journal's generation and the last record given, so it survives
restarts. A cursor of another journal (the file lost) gets everything kept with `reset: true`; one older than what is
kept gets what is kept with `gap: true` – the ids tell what is known already. A bad `since` or `limit` is `400`. A
change shows up within 10 s (the cache; `?fresh=1` reads again now), the same way as on the pages.

`?fresh=1` reads again now: the status is otherwise cached for 10 s, Bitbucket's answers for a minute. Bitbucket is read
with the same `BITBUCKET_ACCESS_TOKEN…` as the pipelines; without one (or on an error) the answer is `200` with
`runs` / `pull_requests` `null` and `error` saying why. Errors are `{"error": …, "status": N}`: `401` (no or a wrong
token; `WWW-Authenticate: Bearer`), `403` (the token's groups do not give the section), `404` (no such endpoint or
project), `405` (a method the path does not take), `429` (too many wrong tokens from one address: they count with the wrong
sign-ins), `503` (the status could not be read).

**What it never returns:** the values of env files (only the target's mode, SSH address, path and Docker context, as the
project page shows them), passwords, tokens, the secret store's contents, database or backup contents.

**Instead of a token** a script may send Basic auth of a UI user (as on the pages); a browser session cookie does not
count for the API. **Log:** every API request is a line of `/var/lib/setup-server-ui/api-access.log` (`setup-ui`, 0600):
time, `token=NAME` or `user=NAME` (`caller=-` when refused), the client (the LAN proxy's `X-Real-IP`), method, path and
status – never the token. Past about 10 000 lines (1.5 MB) it keeps the newest 5000.

```bash
sudo tail -n 20 /var/lib/setup-server-ui/api-access.log
```

The API also manages [remote backup copies](#remote-backup-copies), test environments and the server actions an agent
needs to register a project and run its test cycle without SSH (see "The server's own actions").

### Test environments (sessions, runs, snapshots)

An agent gets an isolated ENV=test of a project on an automatically selected host (a **session**), runs the project's Playwright tests there
or against the real STAGE/LIVE site (a **run**), and looks at a page without a browser of its own (a **snapshot**). The
work is done by `bin/test-session`, which the UI runs as root through its sudo rule. As root it accepts only the public
commands (`create`, `list`, `show`, `extend`, `destroy`, `reset-db`, `run`, `snapshot`, `run-show`, `runs`, `artifact`, `cancel`,
`cancel-key`, `session-report`, `reconcile`; a run's request only on stdin, at most 2 MiB), reads the storage states only root may read,
and runs itself again as the `setup` account; on a systemd host every command runs in a transient scope of the slice
`setup_server_tests.slice` with `MemoryMax=TEST_WORKER_MEMORY_MB` (1536), no swap and at most 1024 tasks, which its
background workers stay in; root makes the scope and `setpriv --init-groups` drops to `setup` inside it (its own groups,
the docker group among them, none of root's). The slice (bin/install-ui: `MemoryMax` 6G, `CPUWeight` and `IOWeight`
20) also holds every session container (`cgroup_parent`) and the timer's unit. Needs setup 5.15.0+ (`test-session-v7`, `media-set-v1`,
`e2e-shop-source-v1`)
and Docker Engine 28.2+ (an isolated network gateway; else `503 gate_unknown`).

**The session's database: a data set or a backup.** `db=dataset:<name>` loads the committed data set
(`database/data/<name>`). `db=backup:<env>` (setup 6.0.0+, `test-from-backup-v1`) loads the project's **newest DB
backup of that environment** in the build root's `.generated/backups` (any series: `worker`, `fresh`, `full`,
`fresh-full`) with setup's `make test-prepare backup=FILE`:
the shop as the server has it, so a back-office change reaches the tests with the next backup. Whether setup
anonymises it is the project's `TEST_ANONYMIZE` (`off` by default; `contacts`, `full`), and the runner always gives
the BO/FO test accounts `@example.test` addresses. Without `db` the project's `TEST_DB_DEFAULT` (its
`env/common.env`, e.g. `backup:stage`) is used. The session (`show`, the UI's session page, the API's `db_backup`)
names the file and when it was made; no backup of that environment is `409 no_backup`.

**Prepare data separately from a test session.** Inspect `GET /api/v1/projects/alpha?fresh=1` for
`test_db_default`, `test_db_kinds`, deployment times and available archives. For media use
`GET /api/v1/media-sets?project=alpha`. Reuse an existing snapshot when a check only needs
the screen layout. A check of a recently changed record needs data from after the change.

To fetch a missing or stale archive, send `POST /api/v1/projects/alpha/backups/refresh` with
`{"environment":"stage","kind":"db-short"}`. The archive stays on the server. No test session starts.

| Kind | Content | How to confirm completion |
|---|---|---|
| `db-short` | Registry dump, including the structure of skipped tables | Follow `job.poll` and check the short or fresh series |
| `db` | All database tables | Follow `job.poll` and check the full or fresh-full series |
| `files` | Configured backup paths | Follow `job.poll` and check the files series |
| `media` | The environment's test media set | Check `GET /api/v1/media-sets?project=alpha` for the selected set |

Database and files requests use the local on-demand backup worker with `--fresh --no-reuse`.
Check timestamps before requesting a new copy. An explicit refresh bypasses the normal
30-minute reuse window. After the job exits with code zero, verify the new timestamp.
A files archive stays separate from test media and is never unpacked into a test session.

To load an archive, send a separate `POST /api/v1/test-sessions` with
`{"project":"alpha","db":"backup:stage","db_kind":"db-short"}` or run
`bin/ops-cli create alpha --db backup:stage --db-kind db-short`. The Tests page has the same
source and content choices. The source selects the environment and `db_kind` selects
the newest matching file by its UTC start time. A missing match returns `409 no_backup`.
No timestamp or filename is accepted as a selector. Session creation never orders a backup.

`db_kind=db` requires setup capability `test-backup-kind-v1`. It includes rows normally
skipped by the registry. The project's anonymisation and after-import steps still apply.
Without `db_kind` the original behaviour remains, including the registry filter even on a
full file. A fixed data set cannot take `db_kind`. A reset uses the session's own copy and import mode.

**Check the backup over SSH.** The projects API exposes `test_db_default`
(`backup:<env>`, `dataset:<name>` or null). For a backup, compare the start of the dump with the later of
the delivery and the environment's `last_successful_deploy.at`. The filename records the start in UTC.
`newest_at` is the file modification time and can be later than a deployment that started during the dump.
For example, to prepare a project whose default is `backup:stage`, use the same local SSH settings as `make db-pull`.

```bash
bin/ops-cli --json ensure-db alpha stage --since 2026-09-10T12:30:00Z --backup-config /path/to/setup/docker/.env.backup
```

This command uses the backup key's `info` and, only if necessary, `fresh` permissions.
It waits for a registry backup without downloading a dump, ordering a full backup or scheduling a remote copy.
Add `--check` for a read-only check. A missing grant, a timeout or reuse of a recent backup older than
the cutoff returns a nonzero exit. Wait for the reuse interval before trying again. Confirm the session's
`db_backup.created_at` before running tests. A committed dataset needs no backup.

**A project without that environment's target here** (its STAGE deploys elsewhere, so no nightly backup) gets one
with `sudo bin/backup-import --project NAME --env stage FILE.sql.gz` (`--check` first; `--time YYYYMMDDTHHMMSS`
when the file's time is not the dump's): a complete gzip whose start is SQL, stored as the build root's account as
`fresh-<env>-<time>Z.sql.gz` (0600), never over an existing file; rotated with the other fresh backups (2 kept).
Without SSH: `POST /api/v1/projects/NAME/backups/import?environment=stage` with the dump as the body, or
`bin/ops-cli backup-import NAME FILE.sql.gz --env stage` (see "The server's own actions").
A backup session's media set is the one named after its environment (`stage`, `prod`), when there is one (see
"Media sets" below: it is made from that environment); its log and `media` (`set`, `present`) say which set it used or
that there is none.

**Media sets: a data set's images and uploads.** A data set (`database/data/<set>` in the environment repository,
made by setup's `make db-dataset` from a LIVE copy and committed) holds rows, not files: its products, categories and
manufacturers would show without images, its languages without their packs, modules without what they upload. A
**media set** is those files of one data set, made on this server from the project's LIVE (ENV=prod of the build root,
the same Deploy settings and read-only rsync as the nightly files backups): setup's `make media-set ENV=prod set=<set>`
reads the set's own files for the image ids (`img/p/1/2/3/123*`), categories (`img/c/<id>*`), manufacturers
(`img/m/<id>*`), language flags and locales (`translations/<locale>/`, e.g. `lt-LT`), and adds `DEPLOY_PROTECTED_PATHS`
and `MEDIA_SET_PATHS` (the module uploads). Never in it: PHP and other code or configuration (`*.php`, `.htaccess`,
`.env*`, keys, `config/`, `app/config/`, `var/`), links, anything else of the tree; a file LIVE lacks is missing, no
placeholder. At most `MEDIA_SET_MB` (1024) MB, else nothing is written and the previous set stays. It is kept in
`$WORK/media-sets/<project>/<set>.tar.gz` (account `setup`, 0600) with `<set>.tar.gz.json` (what it holds), the last
refresh's state and log beside it; a mirror there makes the next refresh copy only what changed. Nothing makes it on a
timer: **refresh it** from the project's Tests page (*Media set dev* – its age, size, files and counts, *Refresh from
LIVE*; testenv: manage) or `POST /api/v1/media-sets/refresh`, after the data set changes or when it is old (over 30 days
is shown red). A refresh runs in the background (at most an hour; one at a time per set); a failure keeps the set before
it and says why: setup's error and the last lines of rsync itself (which file, and why; at most 4, secrets hidden as in
the shop logs). Every session of that data set made afterwards gets it in its shop copy.

**Media sets of an environment: a backup session's images.** A project whose test database is a server backup
(`TEST_DB_DEFAULT=backup:stage`, `db: backup:<env>`) has no data set to choose images by. Its media set is the one
named after the environment (`stage`, `prod` or a `STAGE_ENVIRONMENTS` one), made **from that environment**: `make
media-set ENV=<env> set=<env>`, which without a data set of that name takes `MEDIA_SET_PATHS` (e.g. `"img/p/ img/c/
img/m/ img/su/ img/st/ img/cms/ img/l/ img/os/"` with `MEDIA_SET_MB=3072` in the project's `env/common.env`) and
`DEPLOY_PROTECTED_PATHS` alone, with the same exclusions and cap (setup 7.1.0+, `media-set-v2`; an older setup is
refused with `503`, "too old … bin/update-setup"). A data set's name (`dev`, …) keeps making its set from LIVE. The
Tests page and `GET /api/v1/media-sets` list a project's environment sets (`kind: environment`, `from: <env>`): the one
its `TEST_DB_DEFAULT` names and every server environment with a DB backup here (a project whose default is a backup has
no `dev` row until one is made); refresh one with *Refresh from STAGE* (the label after the environment; prod is LIVE)
or `POST /api/v1/media-sets/refresh {"project": "delta", "set": "stage"}`. A **files target** (`DEPLOY_MODE=files`)
is read over its `DEPLOY_SSH` from its code root, as its files backups; one never deployed from here (no
`env/<env>.env`) gets the file written from `env/<env>.env.example` for the copy and removed after it, exactly as a
files backup before the first deploy does (bin/backup-projects' own code, under setup's deploy lock); without the
example it fails saying so. A files target needs setup 7.0.0+ (its `DEPLOY_PATH` is the code root).
A developer whose key may download the environment's backups gets the set too, for a test copy of their own: setup's
`make media-pull [from=<env>]` (see "Steps", step 7).

**Automatic test host selection**

An administrator configures `TEST_HOSTS` once for all projects. Creating a session reserves one host for that
project. Create another to run concurrently on a different host. Each has its own checkout, database, Docker
resources, queue, artifacts and report. Runs in a session stay on its host for its entire lifetime, including
resets and teardown. Changes to the pool affect future placements.

OPS probes eligible hosts concurrently before taking the session lock. A host needs a compatible Docker engine,
permission to run tests, and measurable memory and disk capacity. Remote hosts also need working SSH, tools
and a writable directory. Under the lock OPS checks the project and host reservations again. It ranks the
servers that can start now first. Among them OPS prefers a one-minute load below one per logical CPU and
spare CPU capacity. It estimates how many sessions fit by memory, disk and CPU count, then discounts that
estimate for load, CPU reservations and resident sessions. Creating sessions reserve their configured
memory and disk. Ties follow pool order.
`wait_for_memory` queues a session only if no eligible host can start it immediately. The host shown while
waiting is provisional. The timer checks the current pool again and can start the session on another
eligible host. Once creation begins, the host stays fixed. A full disk cannot be bypassed by queueing.
An unreachable host is skipped. When all probes fail, check Test settings.
Use one canonical address per physical machine. Aliases for the same machine would count it twice.

- *On a remote test target* the trusted clone, the specs and the shop code are made here as for a local session (the
  trust rules above), then copied to `PATH/test-sessions/<project>.<id>/` (single host also supports `<project>/`) there (rsync over SSH; their `.generated/` is the
  remote's own), with this host's setup checkout to `PATH/setup/`, and every `make` step runs there over SSH (a stopped
  ssh ends it there too). What this host reads comes back: `env/`, the session budget, a run's results (its report,
  traces, screenshots, so the run pages and artifacts read as for a local one). This host's own Docker calls (the
  networks' check, `compose down`, the images, the OOM events, the build cache, a run's container) go to the remote's
  daemon (`DOCKER_HOST=ssh://USER@HOST`). The memory and disk gates and the disk floor are measured there.
  If rsync exits with SSH status 255, the worker retries that copy after one second and again after three seconds.
  A failed transfer after a remote command never causes the worker to repeat the command.
- *Safety:* a remote test host that is also a deploy target of a project registered here (or this host itself) is
  refused (`503 host_unconfigured`) unless `TEST_SHARED_HOSTS` names it (the operator's acceptance, per host; Test
  settings). `TEST_HOST_ROLE` and `TEST_SESSIONS_SHARE_PRODUCTION_HOST` are about this host only.
- *Unreachable:* a session whose host does not answer shows `host_problem` (never destroyed for a disk floor it cannot
  read); a teardown that cannot reach it stays `destroying` with `cleanup` saying so (the session's `cleanup`, the UI's
  *Teardown* fact) and is tried again every minute. The session's copy there is removed with `rm -rf` over SSH; what the
  login user cannot remove (files a container wrote as root) is removed as on this host: through a throwaway container
  on that host's daemon (the Playwright image, `--network none --user 0 --security-opt no-new-privileges:true`, only that
  directory mounted, `find -mindepth 1 -delete`), then `rm -rf` again.
- *Not supported there (yet):* `storage_states` (Vault's handoff is on this host: `400 storage_state_unsupported`);
  `TEST_RUN_DISK_MB` is checked once a run's results are back, not while it runs; the slice `setup_server_tests.slice`
  bounds the containers there only when that host has one (bin/install-ui is not run there); reconcile removes orphaned
  containers on this host only.
- *Tests → Test settings → Check saved hosts* runs `bin/test-session check-host` across the pool.

**Local sessions.** OPS skips `local` until the operator configures isolation. If it is the only host, creation
returns `503 host_unconfigured`. Remote hosts have their own checks above. For `local`, choose either
`TEST_WORK_DIRECTORY` on a filesystem of its own together with `TEST_DOCKER_HOST` (another daemon) and `TEST_DOCKER_ID`
(that daemon's `docker info --format {{.ID}}`, checked before use), or `TEST_HOST_ROLE=dedicated` – a host for test
sessions only (*Dedicated test server* below), refused (`503 host_unconfigured`, naming what it found) while the host
has a deploy runner (`$ROOT/runner`, `$ROOT/github-runner/`) or a project with a deploy target (`target.env`,
`target.<env>.env`) – or the explicit acceptance `TEST_SESSIONS_SHARE_PRODUCTION_HOST=accept-risk`. With the acceptance nothing of the following is protected by more
than the limits below: the disk under `$ROOT` and Docker's data root, the host's I/O and kernel, and that client code
in php-fpm and Playwright runs with the host's `setup` uid (the Docker group and the deploy keys stay outside the
containers, but files they write are that uid's). An invalid `TEST_DOCKER_HOST` is refused, never ignored. A remote
daemon resolves bind-mount sources on its own machine: the work directory must exist there at the same path (or the
worker run there).

**Where this runs, and what is a hard limit.** By default sessions share this host with the production shops: its
Docker daemon, its disk, its memory. What is confined (below) keeps a session's code off the host and away from the
network, and the limits keep it small, but **the only hard limits on disk are filesystems of their own**: put
`TEST_WORK_DIRECTORY=/abs/path` (sessions, stage/live clones and runs; default `$ROOT`) and Docker's data root on a
separate filesystem, or point `TEST_DOCKER_HOST=unix:///…|tcp://…|ssh://…` at another Docker daemon (a separate,
resource-limited VM without the production deploy keys is the operator's strongest option). Both are settings in
`/etc/setup-server/test-sessions.env`; nothing else changes. Without them, what stays shared: the Docker daemon and its
data root (images, the session's volumes and containers' writable layers), the disk under `$ROOT`, the kernel, the
build cache of `docker compose build` (BuildKit is not bounded by these limits: once a session has ended it is pruned to
`TEST_BUILD_CACHE_GB`, 10, least recently used first, the project's own builds' cache included; `0` leaves it alone), the
images named by their content (`php-fpm-base-…`, `nginx-proxy-…`, the database, Playwright: one per version, shared by
every session and kept), and the build root's Git objects (read only).

**Trust.** This runs as `setup` (docker group: root-equivalent, deploy keys), so what a caller sends or chooses is never
trusted:
- *Code that runs on the host* – the environment repository's Makefile, `env/`, compose files, Dockerfiles and whatever
  `make` runs here – comes only from a **trusted commit**: one reachable from the project's deploy branch (the build
  root's `origin/HEAD`, read by its full name; every reference is resolved by its exact name
  `refs/remotes/origin/<branch>`, never by a short name a tag could shadow, and the commit id is carried through), or
  from a branch the operator lists as `TEST_TRUSTED_REFS_<PROJECT>=release next`. **A session's create fetches the build root first** (`git fetch
  --prune --recurse-submodules=on-demand origin` of its environment and code repositories, as `setup`: refs only, no
  working tree, no local branch, so no deploy's checkout is touched), for every project: a tests-only one is fetched by
  nothing else, and a deploy project's session then tests the newest trusted commit, not only the last deployed one.
  While a deploy of the project runs it is not fetched (the deploy does; `fetch_note` says so). A failed fetch refuses
  (`503 fetch_failed`, nothing created): a session never silently tests an old commit. Without `shop_ref` the shop code
  is the code repository's `origin/<its branch>` tip (its working tree never moves for a tests-only project). The project
  and Tests pages show each repository's `origin/<branch>` tip and when it was fetched, with *Fetch now* (manage;
  `bin/test-session fetch --project=NAME`, audited), and a live session older than that tip says so. The
  session's tree is a clone of that commit and nothing of the caller's is ever written into it; its images are built
  before anything of the caller's exists.
- To check a single fix against a working version, create two isolated test sessions with the same full
  `shop_ref`, tests and data. For the first session only, supply the fix's full commit ID as `shop_revert` on
  `POST /api/v1/test-sessions` or use `ops-cli create alpha --shop-ref "$BASE" --shop-revert "$FIX" --wait`.
  Use distinct client run IDs. Run the same check in both sessions and verify that it fails for the expected
  reason only in the first one. A startup failure cannot demonstrate a regression.
  The worker reverses the commit's change relative to its first parent in a temporary Git index inside
  the test workflow. A single repository contributes only changes under the shop directory. The trusted
  environment, framework, test selection and original checkout stay intact. The fix must be in the pinned
  history and have a parent. Conflicts, missing commits, empty shop changes, symlinks, submodule changes
  and diffs larger than 1 MiB fail the comparison. Supply both IDs as 40 lowercase hex digits.
- *Content the caller chooses* – the specs and their configuration (`tests/playwright/`, `config/playwright/`) of an
  untrusted `env_ref` or of a `patch`, and the shop code of `shop_ref` – may come from any branch, but only as **data
  directories outside the tree** (`$WORK/test-sessions/<project>/content/{tests,config,public}`; regular files only, no
  symlink; the specs without `node_modules`, the shop code with them), and it runs only **inside the session's
  containers**. setup's session mode (`TEST_SESSION=on`) mounts them read-only (the specs) or copies them into
  ENV=test (the shop code) and refuses a compose file, `env_file`, build context or writable mount from them.
  `tests/playwright`'s `package.json`, `package-lock.json` and `.npmrc` are always the trusted commit's; `make
  e2e-install` runs `npm ci --ignore-scripts` in a one-off, bounded Playwright container into `.generated/e2e/`, which
  every run mounts read-only over the specs' `node_modules`.
- *The shared test framework* (`app/tests/test-framework`, a submodule; setup's `test-framework-v1` runs e2e only
  through it) is the commit the build root's checkout of it is at – what the project's own deploy pipeline pulled
  there (`git submodule update --init --remote tests/test-framework`), so a session tests the framework the project
  updated without a re-pin commit; the commit the trusted commit's gitlink names when the build root has no checkout of
  it; never a caller's `env_ref`'s. The session records `framework_commit` and `framework_pinned`. It is written as
  regular files to the data directory `content/framework` (empty for a project without one) and handed to setup as
  `E2E_FRAMEWORK_DIRECTORY`, which mounts it read-only at `/e2e/framework`; it is written before `make build`, which
  already reads its stub sets and seeds. setup refuses a session without that
  directory. On a remote test target it is copied with the other data directories. Stage and live runs get it too.
- *A PrestaShop shop whose core is the official release* (`PS_RELEASE=on`; the `PS_RELEASE_PATHS` – `vendor/`,
  `config/defines.inc.php`, the default themes … – ignored in the shop repository): the caller's shop code has none of
  them, so setup's `make test-prepare` copies them into ENV=test's copy from the release in the session's php-fpm
  image, as `make app-prepare` does for ENV=local. That release is `PS_VERSION`'s, baked in by the session's `make
  build` from the trusted commit's settings (the official `prestashop/prestashop:<version>` image, or for 1.6 the GitHub
  zip checked against `PS_RELEASE_SHA256`): the build is the only step with a network (pulls from Docker Hub/GitHub,
  bounded by the 60-minute timeout of the session's `make build`, cached in Docker's image layers and build cache, so a
  second session of that version downloads nothing). The copy runs in a one-off ENV=test container of the session
  (confined, no network) and replaces whatever the caller's code had at those paths, so nothing of the caller's takes
  the release's place. A project with `config/composer/composer.json` (Composer would need the network) is refused.
- *stage and live* run only the trusted commit's suite: no `patch` (`400`), and `env_ref` only when it is trusted. Their
  clone holds the specs only (no shop code).
- *Confinement* (setup's session mode, derived from the rendered ENV=test model and checked again): every network is
  `internal` with its gateway `isolated` (no address on the host, so no host service listening on `0.0.0.0` – sshd,
  the host's Nginx – is reachable; verified against the session network itself, with a control network that does
  reach such a listener); every container and network carries the label `setup.session=<id>` and the stacks are named
  after the session (`<PROJECT_NAME>-<id>-test`), so a teardown removes only what carries this session's label; no service publishes a port, has `host.docker.internal`/`host-gateway`, mounts the Docker socket or a
  host directory outside the session; the `metrics` service is left out; every service has `cap_drop: ALL` with at
  most `CHOWN DAC_OVERRIDE FOWNER FSETID KILL NET_BIND_SERVICE SETGID SETUID` back only when it starts as root
  (Apache, `nginx-proxy`, `pma`, `memcached`, `mailpit`; MySQL/MariaDB, PHP-FPM, cron and backup run as their `user`
  and get none), `no-new-privileges`, a process and a CPU limit and memory equal to its memory-and-swap limit;
  Playwright runs as `setup`, without capabilities, with a read-only root and a 256 MB `/tmp` (it counts against its
  memory). ENV=test mounts the cron, backup and Doctrine configuration read-only.
- *What test and shop code can reach.* In a session: the session's own services (its site, PHP, database, mail catcher)
  and nothing else – not the host, the bridge gateway, another project, cloud metadata or the internet (verified from
  PHP-FPM and from a spec). Against stage/live a run's container is on Docker's bridge network (it has to reach the
  site). A snapshot's browser reaches the network only through a proxy in its own process that connects to the site's
  host and port alone, and its requests are only GET and HEAD of the site's origin: a redirect hop, an image or a form
  aimed elsewhere never leaves the container, and a page that ends elsewhere gives `error` and nothing of it.

**Permission.** A section of its own, *Test environments* (Users → a group): "view" reads sessions and runs, "manage"
creates, extends and destroys sessions and starts runs and snapshots. On a new install only Administrators have it. Of
a run that used storage states (its titles, steps, errors and traces may hold text of an authenticated page) "view"
sees only `id`, `kind`, `status`, `target`, `project`, `environment`, `session`, `client_run_id`, `summary`, `roles`,
times, `executed` and the commits; its artifacts need "manage". Only a token or Basic auth counts (never the browser's
cookie), so the writes need no CSRF token. Every change is two `testenv …` lines of `ui-actions.log`: what is asked,
written before anything is done (if it cannot be written, nothing is done – `500` – except a `DELETE` of a session
and a cancel, which go on without it: stopping work frees the disk that is full), then its outcome – never a patch
(its sha256 only), a storage state, a password or a page path's query string (not in the work logs and answers
either).

**A session** lives in `$WORK/test-sessions/<project>.<id>/` (or `<project>/` on a single host): `repo/` (a clone of the environment repository at the trusted
commit; a monorepo build root, or add-project's two-repository layout `projects/<p>/app` + `app/public`), its submodules
from the build root's own copies (else their remotes), and `content/`. Its `env/local.env` is the committed
`local.env.example` (else generated names, no secrets) and its `env/test.env` this program's: `TEST_TLS=self-signed`,
`TEST_HOST_ROUTE=off`, `CRON_SCHEDULE=off`, session mode, and the container limits. Memory, each a Test setting
`TEST_<SERVICE>_MEMORY_MB` (64–65536): PHP 512 MB, database 768 MB, web server 192 MB, proxy 96 MB, cron 128 MB,
mailpit 256 MB (it keeps a run's mails: at 64 MB a long run restarted it 16 times), mock 1024 MB (WireMock's request
journal grows with a run, and 512 MB with half a CPU restarted it under a design-matrix run); the other optional services 64–128 MB, fixed; Playwright `TEST_RUN_MEMORY_MB` (1024): 4960
MB in all with the defaults and setup's 512 MB Doctrine runner. The memory gate and the check of the final model count
the configured values. For a request-heavy suite, add `--mock-memory-mb 1536` to `ops-cli create`
(API field `mock_memory_mb`, 64–2048 MB). The create form accepts the same optional minimum for that copy. A higher host setting still
wins. Placement, pending-session admission and the generated environment count the reservation. Existing
sessions and other projects keep their limits. The session response reports the reserved `mock_memory_mb`.
**A session's own size (`memory_mb`).** `POST /test-sessions` with `"memory_mb": 5000`, `ops-cli create --memory-mb 5000` or
the create form's *Session memory* sets the memory of the whole session, its Playwright container included (3968–32768
MB), in place of the host's settings, so light tests can run on a host too small for a session of the usual size. Each
part keeps a floor (PHP 512 MB, database 768, web server 192, proxy and cron 64, mailpit 128, mock 256 or the request's
`mock_memory_mb`, Playwright 1024; the fixed services as always) and the rest is shared in the proportions of the host's
settings. A larger `mock_memory_mb` raises the least total by as much. The host still needs `memory_mb` plus
`TEST_SESSION_RESERVE_MB` available. The server goes on selecting the host. `TEST_TMPFS` is off in such a session. Runs take the
session's Playwright memory; `workers: "auto"` is 1 when the session is smaller than its host's own size, while a number
of workers asked for explicitly still adds `TEST_RUN_WORKER_MEMORY_MB` for each one beyond the first, on top of
`memory_mb`, checked when the run starts. The analysis kinds (`phpstan`, `psalm-taint`) keep their own larger tool
memory. The answer shows `requested_memory_mb`; without it a session is sized as before.
For new sessions, `TEST_DATABASE_QUERY_RESERVE_MB` (default 1280) leaves room inside the
database limit for temporary tables, queries and connections. The runner subtracts this target from the limit,
keeps at least 256 MB for the pool when space allows and caps the result at half the limit. It rounds
`DATABASE_BUFFER_POOL` down to 128 MB chunks below 1 GB or whole GB above it, with a 64 MB minimum.
For example, a 1664 MB database gets a 384 MB pool. Set the reserve to 0 for the previous half-limit policy.
The container limit and host admission budget stay the same. A project's database configuration can override the pool.
CPUs, each a Test setting `TEST_<SERVICE>_CPUS`: PHP `TEST_PHP_CPUS` (1) and database
`TEST_DATABASE_CPUS` (1) in whole CPUs (1–64), web server 0.5, proxy, cron and mailpit 0.25, mock 1 (0.05–64); the
rest 0.25 each, fixed; Playwright `TEST_RUN_CPUS` (2, scaled per run to `workers + 1` up to `TEST_RUN_CPUS_MAX`, default
8, passed as `cpus=` alongside `memory=`): at most 8 CPUs together with the defaults. `CACHE_MODE=on` is written to
`env/test.env` by default (configurable via `TEST_CACHE_MODE=on|off`) so PHP OPcache and Smarty caching run in test
sessions. **`TEST_TMPFS=off|cache|on`** (default `off`; opt-in because it takes memory) writes setup's `TEST_TMPFS` into
`env/test.env` with explicit sizes: `cache` keeps PrestaShop's `var/cache` in memory (`TEST_TMPFS_CACHE_SIZE=512m`,
mounted by php-fpm and cron), `on` also the test database's data (`TEST_TMPFS_DB_SIZE`, twice the database's memory, at
least 1024 MB) and its 512 MB `/tmp`. setup adds each cap to its container's memory limit, and the memory gate and the
check of the final model count them too (`cache`: 1024 MB more, `on` with the default database: 3072 MB more). A database
container that restarts loses the test data with `on`: the session's next prepare or run fails and the session is
recreated. A session records it (`tmpfs`) and takes the value at its create. **Per-host resource profiles (`TEST_HOST_RESOURCES`)** allow per-host overrides in `test-sessions.env` (and
*Test settings*, e.g. `test-host.example:php_memory_mb=2048,database_memory_mb=2048,php_cpus=4,database_cpus=2,playwright_cpus_max=8,tmpfs=on`)
so a dedicated remote test host is not constrained by local host caps. `workers: "auto"` also caps workers against the
session's `PHP_CPUS` and estimated `pm.max_children` (derived from `php_memory_mb` and `PHP_MEMORY_LIMIT`, requiring
`pm.max_children >= workers * 2`) with the explanation recorded in `workers_auto.php_cap`; explicit `workers` exceeding
PHP capacity adds a warning in the run's `note`. A session takes the values at its create. Size them per server: on a host with more cores and memory, raise `TEST_PHP_CPUS` and
`TEST_DATABASE_CPUS` first (php-fpm at its limit is what slows a run), and give mailpit and the mock room for a long run. Then `make build`, the specs and the shop code are written,
`make test-init`, `make test-prepare set=<data set>` and `make e2e-install`. At the end of `make test-prepare` setup
runs the project's after-load scripts in ENV=test's php-fpm (setup 5.13.0+: the trusted commit's
`config/after-load/common/*.php`, then `config/after-load/test/*.php`, in name order, cwd the shop – search index,
sitemap and the like); their output is in the session's log, and a failing one fails the create with its name and exit
code. Before `make test-prepare` the project's media set of the session's data set (of a backup session: the one
named after its environment), when there is one, is copied into the session (`content/media/`, so it reaches a remote
test target too) and passed as `media=`: setup extracts it into ENV=test's shop copy (the session's `media` says which
`set`, `present`, when it was made, from where, its files and size; without one `present` is false, the log says so
and the shop has no images of its own). The shop code of a branch is counted from
the Git listing before anything is read (at most `TEST_CONTENT_FILES` 400 000 files, `TEST_CONTENT_MB` 4096; twice that
free on the disk), the specs likewise (`TEST_SPECS_FILES` 5000, `TEST_SPECS_MB` 50); what was left out (symlinks,
special files) is the session's `shop_dropped`. A project can hold one live session per configured host. If every host is occupied by
that project, creation returns `409 session_exists` with an existing session ID or `503 cleanup_pending` during
teardown. Use a distinct `client_run_id` for each session. Retrying the same request returns its session. It expires after `ttl_minutes` (default 120: its **idle time**); `extend` adds minutes up to 6 h after its creation
(`TEST_SESSION_MAX_MINUTES`, the ceiling of an idle session; at that limit it answers `200` with the same `expires_at`,
and it never shortens a session). **A busy session does not end:** while a run of it runs or waits in its queue, it
extends itself – at each run's start and every minute by the timer – to its idle time from now, past
`TEST_SESSION_MAX_MINUTES`, up to its absolute limit `TEST_SESSION_BUSY_MAX_MINUTES` (1440 from its creation; 0: none;
Test settings); each extension is counted (`auto_extensions`, `auto_extended_at`) and a line of its log. When its
queue empties, its idle time counts from the end of the last run, then it expires as before. The safeguards stay: each
run's `TEST_RUN_TIMEOUT_MINUTES`, the disk floor and the tree size teardown, the memory gates. Only at the absolute limit
does its work end, gracefully: from about 4 minutes before it (`RUN_STOP_GRACE` and the stop's grace) the runs waiting
end not executed (`cancelled`, `executed: false`, `end_reason: session_ending`), a running one is stopped as a timeout
is (SIGINT first: its report, tests and artifacts kept; `timed_out`, `end_reason: session_ending`), and a queued run
that would not finish before the limit (a run's estimate: the mean of the session's finished runs, else
`TEST_RUN_TIMEOUT_MINUTES`) is not started (as the first in line: `409 session_ending`, nothing created). A run asked for
when the work ahead of it does not fit says so in its `note`. Runs a destroy or an expiry takes out of the queue carry
`end_reason: session_ended`. The session shows `busy_max_expires_at` and `queue` (`running`, `queued`, `estimate_s`,
`run_estimate_s`, `basis`, `fits`, `left_s`); the UI its expiry, "extended automatically while busy", the absolute
limit with the time left, the queue's estimate and a warning when it does not fit. The compose project name is kept in `session.json`, the command a
create is running too, so a destroy or the timer stops it.
- **Queueing a session when memory is full (`pending_memory`):** passing `"wait_for_memory": true` on `POST /test-sessions`
  (or ticking the *wait for memory if full* box in the Web UI) creates the session in `status: "pending_memory"` instead
  of failing with `409 memory`. Each `reconcile` pass probes the configured pool once for waiting sessions,
  then considers them oldest first. An older waiter keeps priority on its reserved host, including during
  a deployment. A later waiter can still start on a different host where its project has no live session.
  At promotion OPS applies the selected host's resource profile, keeps the session ID and requested mock
  memory minimum, and records the previous and selected hosts in the audit log. Removing a host excludes
  it from future promotions. With `TEST_HOSTS=none`, sessions wait until re-enabled, cancelled or expired.
  Without waiting, a queue can still cause `409 memory` after RAM frees up. In that case `waiting_sessions` gives the number
  ahead instead of a memory shortfall.
- **Sentinel-poisoned sessions pause the queue:** if a test run stops with `ISOLATED RUN STOPPED` (isolation sentinel
  check failure), the session is marked `poisoned: true` (with `poisoned_at`, `poisoned_by`, `poisoned_reason`) and queue
  dispatch pauses so queued runs are not burned. The Web UI shows a warning banner with *Reset DB & resume queue* and
  *Resume queue*. A successful `POST /test-sessions/{id}/reset-db` clears `poisoned` and resumes dispatching queued runs;
  `POST /test-sessions/{id}/resume` clears `poisoned` and resumes dispatch without resetting the database.
- **Resetting the database** (`POST /test-sessions/{id}/reset-db`, the session page's *Reset the database*): a leftover row of
  a test case that stopped early would poison every later run of a session, and a new session takes about 20 minutes (clone,
  image build, load, prepare). The reset puts the database back without a re-clone, a rebuild of the stack or new
  containers: the answer is `202` with the session at `step: "reset-db"` (its status stays `ready`; `db_reset_step` says
  where it is) and a background worker, in the same `setup_server_tests.slice` scope as every test command, does what the
  create did to the database, in this order: waits while a setup update holds new work (`db_reset_step: setup-update`);
  on a remote test target copies setup there; builds the images first only when setup changed since the session was made
  (`make build`, as the create does). It stops the session's PHP workers before restarting the database to release locks.
  If either command fails, the reset stops before importing. PHP stays stopped until the loaded shop starts, so the import
  cannot run policy or cache commands inside a worker from the previous copy. The worker runs `make test-prepare`
  with the source the create loaded (the session's own copy of
  its DB backup, or the data set) and its media set, which reloads the database and runs setup's after-import SQL (common,
  the environment's, `after-import/test`, the project's own), the one-time scripts and the after-load scripts; `make
  autotest-prepare` for a session with the shared test framework (fresh accounts, the attestation and markers) and sets
  `autotest_prepared_at`; then the same network and steady-stack checks as the create. On a remote test target every make runs
  there as the create's does. Each step is a line of the session's log. Done: `step` is null again, `db_reset_at` and
  `db_resets` (a count) are set, the idle time starts from now and the queue resumes. While it runs the session counts as busy
  (it extends itself like a session with a run, up to `TEST_SESSION_BUSY_MAX_MINUTES`). `409`: a run is running or cancelling
  (`run_active`), the session is not `ready` (`session_not_ready`), a reset runs already (`reset_in_progress`); `404` for an
  unknown session. Runs queued meanwhile stay queued (`queue_note` says why) and start after the reset; a snapshot is
  refused (`session_resetting`). *Failure:* a reset that fails before it changed anything (the session's stored backup copy
  or media is gone) leaves the session `ready` with `db_reset_error`; a reset that fails once `make test-prepare` has
  started (a half-loaded database would mislead every later run) ends the session like a failed create: diagnostics, queue
  cancelled, status `destroying` then `failed`, `step: "reset-db"`, `error` saying where and why; create the next one. A
  reset whose process vanishes (a host restart) ends the same way. A destroy or the absolute limit stops a reset.
- **`expired`**: the timer reached `expires_at` and tore the session down itself. **`destroyed`**: the same after a
  `DELETE`, or by the timer when free space under `$WORK` or Docker's data root fell below `TEST_DISK_FLOOR_MB` (4096) or
  the session's tree grew over `TEST_SESSION_TREE_MB` (12288; what `setup` can read of it) – `error` says why.
  **`failed`**: creating stopped (`step` and `error` say where and why) and was torn down. Before that teardown its
  **diagnostics** are collected: the failing step and error, each container of its stack (state, restarts, OOM kill, exit
  code) with the last 80 lines of its log, and the newest shop logs (`var/logs/*.log`, else `log/*.log`, the last 80
  lines of 3) read in its PHP container – credentials redacted (URLs' user:password, secret query strings, `Cookie` and
  `Authorization`, `NAME=value` of a password, secret, token or key), at most 512 KiB, in the file `diagnostics` beside
  the session's log, kept with it as long as the record (the history too). The session's `diagnostics` is its summary
  (`step`, `error`, `collected_at`, `bytes`, `containers`, `shop_logs`); `GET /test-sessions/{id}/diagnostics`
  ("manage") pages the text as the log; the UI shows the summary on the session and project pages and the text at
  `/testenv/sessions/<id>/diagnostics`. A teardown (its run
  cancelled, its command stopped, `docker compose down --volumes` of its `-test` and `-local` projects (only containers with this session's
  label), the images it built removed (those named after its `PROJECT_NAME`, `<project>-<12 hex of its id>-…`; the
  teardown is not done while one is left), `repo/` and `content/` deleted) that does not complete stays
  `destroying` (with `cleanup`, `error` keeps the reason) and is tried again
  every minute; it is never reported as done. One cleaner per session. A destroyed or expired session stays readable
  (`GET` answers it with its final status) for 24 h, then `404`. Its **unified report** is kept by its id: the teardown
  moves the clone's `report/` to `$WORK/test-sessions/.history/<id>.results/` before the clone is deleted, and
  `GET /test-sessions/{id}/report` (and `.zip`) serve that session's own report – never the project's next session's – as
  long as its record is readable; it is removed with the record.

**The web UI's commands** (through the same sudo rule; README: Web UI, *Test environments in the web UI*): `list
--project=NAME` (that project's sessions, the ended ones still readable too, newest first; `list` alone: every project's
record, as the API), `runs
--project=NAME --offset=N --limit=N` (newest first, `more` says whether older ones remain), `run-log --id=RUN --manage`
(the end of a run's log, 64 KB, credentials redacted; without `--manage` `403`), `settings` (every key, its default and
effective value, what it does) and `settings-set` (root only: `{"changes": {KEY: value or null}}` on stdin, each checked,
the file rewritten 0644). A session records the memory the gate counted for it (`memory_mb`, `playwright_memory_mb`).

**Gates** (before every create, run and snapshot; closed when they cannot be checked: `503 gate_unknown`): `memory` –
MemAvailable minus the limits of each session still being created, minus what is asked (a session: its configured
limits, 4960 MB by default; a run or snapshot: `TEST_RUN_MEMORY_MB`), must leave `TEST_SESSION_RESERVE_MB` (2048);
`disk` – at least `TEST_SESSION_DISK_MB` (5120) for a session, `TEST_RUN_DISK_MB` (1024) + `TEST_RUN_ARTIFACTS_MB` (200)
for a run, free under `$WORK` and in Docker's data root (with `TEST_DOCKER_HOST`: under `$WORK` only); `deploy_locked` –
a deploy of the project holds its lock. Integers in `/etc/setup-server/test-sessions.env` (the CPUs of the smaller
services may be fractions, e.g. 0.5); `TEST_URL_<PROJECT>_<ENV>=https://…` there gives a run another
address than `https://<DOMAIN>`.

**A run** is `make e2e json=1` with a selection built here, in a container named after the run. The **tag rule**
(the caller cannot widen it): the isolated `test` environment may run every test, and a tag only widens where a test may
also run:

| Tag on the test | Where it may run |
|---|---|
| none | `test` only |
| `@stage` | `test` and `stage` (the test only reads) |
| `@stage-write` | `test`; `stage` only with `stage_write_safe: true` (and "manage"), for a project whose STAGE is safe for writes; never `live` |
| `@live` | `test`, `stage`, `live` (the test only reads) |

So `test` applies no tag exclusion; `stage` runs `@stage` or `@live` (plus `@stage-write` with `stage_write_safe`);
`live` runs `@live` (never one also tagged `@stage-write`); `deploy_check: true` also requires `@deploy`. A tag counts
only as a word of Playwright's grep text. The caller's `grep` (a JavaScript regular expression, at most 1000
characters, its parentheses balanced) is ANDed in, `grep_invert` ORed into the exclusions and `files` (spec paths,
`FILE[:LINE]`, at most 100) passed as filters: they only narrow. `test` runs in a ready session (its specs rebuilt from
`tests_commit` before every run, then the patch); `stage`/`live` from `$WORK/test-external/<project>/` (the trusted
commit; its dependency install kept between runs; `env_ref` only a trusted ref). One run at a time per session: a
session's next runs **wait in its queue** (below); one at a time per project for stage/live (`409 run_active`).
- **Why the shop answered a 500: shop logs.** `GET /test-sessions/{id}/shop-logs?since=&lines=&level=` ("manage", as the
  log) reads a *ready* session's own logs, live: the newest `var/logs/*.log` (PrestaShop 1.6: `log/*.log`) of its shop copy
  (`<session clone>/.generated/test/app`, where setup puts ENV=test's shop copy; a project that moves it with its own test
  `APP_SOURCE_DIRECTORY` is not followed; at most the 5 newest files, the last 2 MiB
  of each) and the docker logs of its php-fpm container (`--since`, at most the last 20000 lines). On a remote test
  target (`host` not local) the same files are read over ssh on that host and the container's output through its
  `DOCKER_HOST=ssh://`; nothing is written, no lock is taken (a running run is never held up). `since` is an ISO 8601
  time or Unix seconds (default: everything read; the shop's own timestamps carry no zone – setup's php.ini says
  Europe/Paris, a shop may set its own – so each file's clock is worked out from its modification time against its last
  entry, to the quarter hour, and `since` is always real UTC),
  `lines` the newest per file (default 200, at most 2000), `level` `error` (default) or `all`. An entry is a line with
  its own timestamp (Monolog `[YYYY-MM-DD HH:MM:SS]`, ISO 8601, php-fpm `[DD-Mon-YYYY HH:MM:SS]`, docker's, PrestaShop 1.6's
  `*ERROR* YYYY/MM/DD - HH:MM:SS`) and the
  lines after it that have none (a stack trace stays with it). `error` keeps Monolog `channel.ERROR|CRITICAL|ALERT|EMERGENCY:`,
  PHP "Fatal error", "Parse error" and "Uncaught", and php-fpm `WARNING: [pool …`, `ERROR:`, `ALERT:` and `NOTICE: … child
  … exited` (1.6: `*ERROR*`). Answer `{"session", "since", "files": [{"name", "lines", "truncated"}], "note"?}`: `name` is
  `var/logs/<file>`, `log/<file>` or `docker:<container>`; `truncated`: older lines exist (more matched than `lines`, a
  file cut to its end, or 1 MiB of lines); `note` says what could not be read (no log yet, no php-fpm container, host not
  reachable). Every line is redacted as the diagnostics are (URLs' user:password, secret query strings, `Cookie` and
  `Authorization`, `NAME=value` and JSON `"password":"…"` of a secret, `Bearer` tokens, `PHPSESSID` and other session ids,
  token-shaped 40+ character values) and cut at 2000 characters. Directories and files are opened without following a
  symlink (a link out of the copy is never read). 404: no such session; 409: not ready (creating; ended – the message says
  when the diagnostics of a failed create were kept, `GET /test-sessions/{id}/diagnostics`); 400: bad `since`, `lines`
  or `level`. A run on a session that ends `failed`, `error` or `timed_out` keeps the error lines logged between its start
  and its end the same way as its first artifact, `shop-logs.txt` (up to 500 lines per source; none is written when
  nothing was logged; best effort, it never changes the run's outcome); it is listed in the run's `artifacts` and linked on
  its page like any artifact, but read only with "manage" (`GET /runs/{id}/artifacts/shop-logs.txt` is 403 below it).
- **What a run reached (observed coverage).** Every run on a session's stack, whatever its outcome, keeps three more
  artifacts after its tests' own, for the test framework's `tf gaps --access-log/--templates/--mock-journal` (merge the
  runs' files first): `observed-access.log` – the shop proxy's access lines logged between the run's start and end, static
  files (CSS, JS, images, fonts) left out, each line redacted as a shop log line; `observed-templates.txt` – one line
  `created on <time> from '<source .tpl>'` per compiled Smarty template of the copy (the whole session so far: a template
  is compiled once). For `observed-mock-journal.json`, the collector asks the mock for requests since two seconds before
  the run started. This keeps earlier runs' response bodies out of the transfer. The file contains `{"requests": [{"request": {method,
  host, url, loggedDateString}, wasMatched, stubMapping: {id, name}}]}`, without headers or bodies and with secret query
  values redacted. Tests may reset the journal while a run goes on. The collector keeps whole entries in the order
  returned and sets `truncated` to true if the next entry would exceed the size limit. An unreadable journal or an error
  response produces no journal artifact. A valid empty journal records zero requests. Each artifact is at most 32 MiB
  (the newest lines), best effort (a source that cannot be read is left out; it never changes the run's outcome), and
  read only with "manage", like `shop-logs.txt`.
- **Everything of a run through the API** (what a runner reads; the pages show the same). `GET /runs/{id}` carries a
  page of its tests – every one is kept (`tests.json` beside the run, the passed ones too), failures first:
  `?status=failed,timedOut,interrupted,flaky,skipped,passed` (default the ones that did not pass, not `skipped`),
  `?offset=&limit=` (default 100, at most 1000), with `tests_total` (of that filter) and `tests_counts` (per status).
  Each test is data: `id` (the `[CODE] <ID>` of its title, null without one), `project`, `file`, `line` (its spec's),
  `title`, `status`, `error`, `step` (the failed step, else the error's `file:line`), `annotations` (`[{type,
  description}]` – `defect`, `question`, `environment`, `config-dependent`, `data-conditional`, `warning`, … as the
  test recorded them) and `artifacts` (the names of its traces, screenshots and videos; only of a test that did not
  pass). `?wait=<seconds>` (at most 600) is a long poll: the answer comes when the run is final or the time is up (a
  reverse proxy in front of the UI needs a read timeout above that, e.g. nginx `proxy_read_timeout 660s`) – and of its artifacts
  (`?artifacts_offset=&artifacts_limit=`, default 200; `?test_id=` for one test's; each artifact names its `test_id`,
  each test its artifacts), with `artifacts_total`. `GET /runs/{id}/log?offset=&limit=` ("manage", as the log on the
  page): a page of bytes (default 64 KiB, at most 1 MiB) cut to whole lines, terminal codes removed, credentials
  redacted, with `next_offset`, `size` and `eof` – follow a running run with `offset=next_offset`. `resources`: the run's
  Playwright container's and its session's containers' memory and CPU, sampled every 10 s (`docker stats`, on the
  session's host). Remote sampling runs the Docker CLI directly on the host over one SSH connection per sample.
  Running tests show current values and finished runs keep the peaks for sizing `TEST_RUN_WORKER_MEMORY_MB`.
  If SSH drops during key exchange, OPS retries host probes up to twice. Remote make gets one retry only
  when the SSH client's own log confirms a dropped handshake. A lost connection after login never triggers
  a repeat of make.
- **Run evidence.** A check kind needs a fresh completed report pass. Its summary gives the report pass,
  the tool exit code and the make exit code separately. Earlier failures stay in the session report. A clean
  imported analysis can have zero findings. PHPStan and Psalm reserve their configured memory (defaults
  4 and 6 GiB). A prepared test runner reporting `TEST STATE NOT RESTORED` pauses the queue until the
  operator verifies the copy and resumes it or resets the database. With a runner that labels phases, progress totals count E2E cases
  only. The phases still show the unit gates, and `stage` identifies checks, E2E or report import.
- **Timing.** Every test of a run (`tests.json`, the passed ones too) carries `duration_ms` (its attempts together) and
  `timing`: the framework's own (`totalMs`, `lockWaitMs`, `setupMs`, `bodyMs`, `teardownMs`, `locks` {resource: ms};
  `source: framework`) when it writes one, else from Playwright's steps of its last attempt (`Before Hooks` – fixtures,
  where the wait for locks is – as `setupMs`, `After Hooks`, the rest its body; `lockWaitMs` null; `source: steps`); a
  check kind's case its `durationMs` and `timing`. A finished run's `GET /runs/{id}` carries `timing`: `wall_s`,
  `tests_ms` (its tests together), `wait_ms` (measured lock wait, null when unknown), `wait_measured` (tests with measurements),
  `wait_measured_ms` (their total time), `wait_share` (fraction of that time waiting), `source`
  (`framework`, `steps`, `mixed`), `resources` (the ten waited for longest) and a page of every test by
  `?timing_sort=total|wait|own` (`&timing_offset=`, 20 a page): `tests` [`test_id`, `id`, `title`, `status`, `total_ms`,
  `wait_ms`, `own_ms`], `total`. A session's queue estimate (above) takes a waiting rerun's time from its tests' own
  durations in the run it reruns.
- **Progress.** While a run goes on, `GET /runs/{id}` (and its page) carries `progress`, read from Playwright's list
  reporter in its log (any project using it; setup's `json=1` adds it): each phase's `Running N tests using W workers`
  with total, done, passed, failed, skipped, flaky (a test that passed on a retry), the tests running now (when the
  reporter prints them, on a terminal), a rough ETA from the average duration so far, the last finished tests and the
  failures so far, each with `at`, its byte offset in the log (the page links it to the lines around it, "manage"). The
  A test counts once, by its index (a retry, `(retry #N)`, replaces the status of the attempt before: ✘ then ✓ is
  flaky); a phase's summary lines (`N passed`, `N failed`, `N flaky`, `N skipped`, `N did not run`, `N interrupted`)
  are authoritative and finish it (a phase that prints only its summary, as a framework's unit phase, too); once the
  run has ended a phase without its summary is `incomplete`, never `running`. A finished run's `failures` are its
  report's (`tests.json`, or its kept `report.json` for a run recorded before it), so they agree with Playwright's count:
  the list reporter marks every failed attempt ✘, also of a test expected to fail (`test.fail()`, green), which
  Playwright counts as passed – while a run goes on, a green ✘ counts as passed when the log has colours. The page's bars are segmented: passed
  green, flaky amber, failed red, skipped grey, what has not run dark. The
  log is read incrementally: `progress.json` beside it keeps the offset, so each look reads only what is new; partial,
  garbled and coloured lines are handled, and the final progress stays beside the report. Like the run's other text,
  "view" does not see it for a run that used storage states.
- **Results between runs**: before each run the session's results directory (`.generated/test/data/playwright`, here
  or on the remote test target) is emptied except the unified report (`report/`) and setup's unit-gate cache
  (`.gate-cache`: a clean pass of the framework's pre-run unit gates per input), so a later run with the same framework,
  specs, environment and workers skips the gates (`[gate-cache] hit <sha8>` in its log); any change runs them again,
  and only a clean pass is kept.
- **Failures as they come** (a session's e2e run with the shared framework). Its reporter writes every finished test to
  the results' `report/inbox/e2e/<n>.json` while the run goes on (setup runs it with `TF_REPORT_LIVE=0`); while the run
  is not final `GET /runs/{id}` (and its page) carries `live`: `tests` (finished so far) and `failures` – each test that
  did not end as expected, with `id`, `title`, `file`, `line`, `project`, `status`, `attempts`, `error` (terminal codes out,
  credentials redacted), `step`, `annotations` and `attachments` (their names: the files become the run's artifacts when
  it ends). Read incrementally (`live.json` beside the run), only records written since the run started (a record being
  written waits for the next look), at most 200 failures. Not on a remote test target (its results come back when the
  run ends): there `live` is absent. The run page shows them as *Failed so far*, newest first, and reloads itself every
  5 s (*Refresh* reloads it now).
- **A session is ready only with a steady stack.** After `make e2e-install` and the network check, every container of
  the session must be running, none restarted or OOM-killed, and the same again a few seconds later (a crash loop looks
  "running" between its restarts, and `up --wait` passes it): else the create fails, its error names the containers and
  the session log has each one's state and nginx-proxy's last lines.
- **A run that ends in error** (no report, a refusal of setup's runner) gets the session's stack in its log: every
  container's state, restarts, OOM kill and exit code when it ended, and nginx-proxy's last 20 lines. When nginx-proxy –
  whose network alias is the shop's host – was not running steadily, the run's `error` says so: then the shop's host does
  not resolve in the run's container (`EAI_AGAIN`).
- **Workers.** A run says how many Playwright workers it wants: `workers` (1–8) in `POST /runs` and the *Run the suite*
  form; without it the project's `AUTOTEST_WORKERS_DEFAULT` in `env/common.env` at the trusted commit, else 1 (it lives
  in git, like the specs) – a session's run with setup's `session-autotest-v1` gets `"auto"` instead of 1 (below). The run's container gets `AUTOTEST_WORKERS=<n>` as its own environment (setup 5.12.0+, `make
  e2e run_env=`; never in an env file) and a memory limit of `TEST_RUN_MEMORY_MB` + (n−1) × `TEST_RUN_WORKER_MEMORY_MB`
  (512), checked on the session's host when the run starts: `409 memory` ("a run of 8 workers (4608 MB)") instead of an
  OOM later. A session's own gate counts one worker. `workers` and `memory_mb` are in the run (API, list, page).
- **The shop's code.** A run's Playwright container has the session's shop code read-only at `/e2e/shop` and
  `AUTOTEST_SHOP_SOURCE=/e2e/shop` (setup 5.15.0+, `e2e-shop-source-v1`), for specs that read the shop's files (a
  module's version, a template's text): the code the session was given – its Git files, before the release layer,
  the media set and ENV=test's generated configuration are added – never writable. Runs against stage or live have none.
- **Outbound hosts (egress).** A session's browser reaches nothing outside its network – unless the project lists hosts
  in `config/autotest/egress-allow.txt` of its environment repository, read at the session's trusted commit (the UI
  shows it read-only, with that commit). One `host:port` a line (`fonts.googleapis.com:443`, `*.gstatic.com:443` for
  subdomains only), port 80 or 443, lower case, two labels or more, no IP literal, no `.local`/`.internal`/`.localhost`,
  no duplicate; `#` comments on lines of their own, blank lines. Missing or empty: closed, as before. An invalid line
  refuses the session (`409 egress_invalid`, naming the line) – the framework's `egressConfig` checks the same.
  Then the session gets an **egress proxy** on its host (a Node program in the session's Playwright image; read-only,
  no capabilities, `nobody`, 128 MB), on the session's internal networks as `egress` and on an outbound network of its
  own. Runs get `AUTOTEST_EGRESS_PROXY=http://egress:3128` and `AUTOTEST_EGRESS_ALLOW=<the entries, comma-separated>`.
  It takes `CONNECT` (https) and `GET`/`HEAD` of `http://` to a listed host:port only; it resolves the name itself and
  refuses unless every address is public unicast (loopback, RFC 1918 – the VPN too –, CGNAT, link-local and metadata,
  multicast, reserved, IPv6 ULA and link-local, IPv4-mapped and NAT64, and the session host's own addresses are
  refused), then connects to exactly the address it checked (no second lookup: no DNS rebinding). Any answer but 200
  is a refusal. It logs each decision; a run shows how many it allowed and refused (`egress`). This host decides last:
  `TEST_EGRESS=off` (Test settings) gives no session an egress, `TEST_EGRESS_DENY` (host:port patterns) wins over every
  project's list (the proxy refuses them too). A teardown removes the proxy and its network.
  Proxies clear the shared Playwright image's Compose project and service labels. If only older proxies from
  other sessions carry a project's label, cleanup skips Compose after verifying that the project has no networks
  or volumes left. A mix of owned and foreign containers still blocks teardown. Image cleanup removes only
  session-specific tags so other sessions can reuse shared images during database resets.
- **Out of memory.** Each run's Playwright container has `TEST_RUN_MEMORY_MB` (1024) of memory and no swap (for
  `test`, the value its session's create wrote into the session; a new session takes a changed setting). When the
  kernel kills Playwright or a browser in it for that limit, the run's `error` says `the test container ran out of
  its N MB (TEST_RUN_MEMORY_MB)` and the run has `oom: true` – also when Playwright then ended without a report. Raise
  it in `/etc/setup-server/test-sessions.env` (`TEST_RUN_MEMORY_MB=2048`; the memory gate counts it) or run fewer
  workers. The tests whose attempt spans the kill (the report's start time and duration against the time Docker gives
  the event) are named in the `error` (`… while [CODE] X-1 … ran`) and in `oom_tests`: one page that needs the memory
  (a report listing a whole catalogue) shows as that test, not as the run.
- **Session services that restart during a run.** The session's stack is read before and after each run: a container
  whose restart count or start time changed (MySQL killed for memory and brought back by its restart policy refuses
  connections for about a minute) is listed in the run's `service_restarts` (name, restarts before and after, OOM kill,
  start time), in its log and in `warnings`, which name the start time and, for an OOM kill, the setting that sizes the
  service (`TEST_DATABASE_MEMORY_MB`, `TEST_PHP_MEMORY_MB`, …). The runner also records Docker OOM events for the
  session's containers so a restart that clears the OOM flag still has a cause. Only the run container's events
  count as Playwright OOMs. With `TEST_TMPFS=on` a restarted database comes back
  empty: the session is then marked poisoned (queue paused until `reset-db`).
- **Stopping.** On a timeout (`TEST_RUN_TIMEOUT_MINUTES`, 60, Test settings) or a cancel Playwright is interrupted
  first, as Ctrl-C would (SIGINT to its own processes in the container, not to `npx`, PID 1, which passes nothing on): it
  stops, marks what had not run skipped and writes its report within `RUN_STOP_GRACE` (60 s). That report is kept: a
  timed-out run ends `timed_out`, a cancelled one `cancelled`, each with the summary, tests and artifacts of what had run.
  A session extends itself while a run of it runs or waits (above: up to `TEST_SESSION_BUSY_MAX_MINUTES`; the run's
  `note` says when the work ahead does not fit before it, and at that limit a running run is stopped as on its timeout,
  `end_reason: session_ending`). Then, as for a run over its disk quota (`TEST_RUN_DISK_MB` of results,
  looked at every 20 s and once more when it ends), the run's command is stopped (SIGTERM, SIGKILL after 15 s) and
  removes its containers (`docker rm -f`; every container a run or session starts is named or labelled
  `setup.owner=<id>`, the one-off `npm ci` of `make e2e-install` too). A **cancel** first sets `cancelling` (the run keeps
  its slot, no other run can start there), lets the worker stop its command (it looks every 2 s), kills the worker if it
  has not stopped within 30 s, reads the record again and stops the command recorded last, removes the containers, and
  only when the processes and containers are **confirmed** gone sets `cancelled` and frees the slot (under the lock, and
  only if the run still owns it); a failed `docker rm` or an unreachable daemon is no confirmation: the run stays
  `cancelling` and the timer tries again. A run whose process died goes the same way (`cancelling`, then `error`). Every
  `git clone`/`fetch`/`submodule` and `make` a worker starts is recorded, so a cancel or a destroy stops it. A cancel that comes before the
  worker starts wins: the suite never starts. A cancel never overwrites a finished outcome. The timer finishes a cancel
  whose canceller died, ends runs whose process died, and removes every run container without an active run.
- **patch** (target `test` only, ≤ 1 MiB, else `413`): a unified diff relative to `app/` (as `git diff --relative=app`
  writes it) under `tests/playwright/` or `config/playwright/`, judged by what `git apply --numstat --summary -p1`
  reads: no path outside them (a rename's source too), no `node_modules`, no `package.json`/`package-lock.json`/`.npmrc`,
  no mode but `100644`/`100755`, no binary patch, no `copy from`/`copy to` (content the patch does not carry). Applied
  to a staging copy outside any repository, whose result is counted (`TEST_SPECS_FILES`, `TEST_SPECS_MB`) before a byte
  of it is read and checked again (regular files only). The run's record and its slot exist before the patch is
  prepared; a run directory without its record (a preparation that was killed) is removed by the timer after 10 min. A patch that does not apply is a `400` when the run is asked for.
- **client_run_id** (1–100 of `A-Za-z0-9._:-`): **one index per project**, whoever asks. A second `POST /runs` with it
  returns the first run (`200`, `"created": false`) – unless that run is of another target or kind (`409
  client_run_id_conflict`) or the key was cancelled first (`409 cancelled`). `POST /runs/cancel {project,
  client_run_id}` cancels what the key names, **also before it exists**: the key is kept cancelled for 48 h (at most
  `TEST_TOMBSTONES` 200 per project, then `409 tombstones_full`), and a later `POST /runs` or `POST /test-sessions` with
  it is refused (`409 cancelled`, no `capacity`), nothing started, no storage state read. A run with that key is
  cancelled by it (synchronously: the answer's `run` is `cancelled`, or `cancelling` if the stop did not complete, which
  the timer finishes), and a session created with that key is destroyed.
- **storage_states** `{role: operation_uuid}`: each file `/run/vault-handoff/<env>/<uuid>.json` (`stage`, `prod`;
  `test` for a session) must be a regular file (not a symlink, at most 1 MiB, JSON; 4 MiB together) written within
  `TEST_STORAGE_STATE_MAX_AGE` (900 s), else `409 storage_state_missing` / `storage_state_expired`. Root reads it (Vault
  writes them `0640 root:vault-handoff`; `setup` needs no group) and hands the run its own copy (`0600 setup`, removed
  when the run ends), mounted read-only as `/e2e/auth/<role>.json`.
- **Results**: `$WORK/test-runs/<id>/` (`run.json`, `report.json`, `log`, the artifacts of the tests that did not
  pass). The report and every attachment are read only inside the results directory (no symlink followed, no absolute or
  `//` path, regular files only), the report at most 32 MiB, at most 500 tests, 200 artifacts and
  `TEST_RUN_ARTIFACTS_MB` (200) per run; every string taken from it is cut (a title 500 characters, a file 300) and a
  run's record is at most 2 MiB (tests beyond that are left out, `tests_truncated: true`; the summary keeps the
  counts). Every log is at most `TEST_LOG_MB` (20). A stage/live run's traces and HTML report are deleted when it ends,
  whatever the outcome. Finished runs are kept `TEST_RUN_KEEP_DAYS` (7) and within `TEST_RUNS_TOTAL_MB` (2048), and at
  least 24 h after they finished whatever the budget; a run outlives its session (its record and artifacts stay).

**A session's queue.** A `POST /runs` to a session whose run is still going is no longer refused: it answers `202`
with the run `queued` (`queued: true`, `position`: 1 is next) and the run starts by itself, in order, once the one
before it has ended (its worker starts the next; the timer looks every minute too). Its gates (memory, disk) and its
workers are decided when it starts, not when it was asked for: a run waiting for room stays first with `queue_note`
saying why. A run first in line that does not fit is still refused at once (`409 memory`, nothing created), as before.
While a setup update holds new test work (see "Updating": at most 45 minutes) every run waits in its queue, also the
first in line (`202`, `queue_note` "setup update in progress …"), and starts once the hold is gone; a stage/live run's
worker and a new session's create wait before their first `make` as well (the session's `step` is `setup-update`).
`POST /runs/{id}/cancel` and `POST /runs/cancel` take a waiting run out of the queue (`cancelled`, `executed: false`);
`DELETE` of the session, its expiry or a teardown cancel the whole queue. `GET /runs?session=` and the session's
`runs` list the waiting ones with their position. Runs against stage/live and snapshots have no queue (`409
run_active`).

**Runs of the shared test framework** (setup 10.4.0+, `session-autotest-v1`; without it every field below is refused
with `503` "setup … is too old … bin/update-setup", and a run is as before). What a test host's own runner script did
(prepare, retry, choose workers, keep one report, rerun what failed) is the API's, so an agent needs nothing but it:
- *The session.* A project with the shared test framework (`app/tests/test-framework`, its runner contract) gets
  `make autotest-prepare` after `make test-prepare` and `make e2e-install` (the framework's facts for `tf resolve`, fresh
  accounts, the warm-up – inside the session's network, `TEST_HOST_ROUTE=off`); the session is `ready` only after it
  (`autotest_prepared_at`). A run that setup refuses with "containers changed since make autotest-prepare" runs `make
  autotest-prepare` once and the suite again (`autotest_retried: true`).
- *`kind`*: `e2e` (default: `make e2e` as before, with the fields below) or a check kind – `phpstan`, `psalm-taint`,
  `php-compat`, `smarty`, `deps-audit`, `exposed-files`, `leaks`, `unit-ts` (code only) or `phpunit`, `migrations`,
  `integrity` (ENV=test) – which runs `make test kind=<kind> report=add` with its selection `area`, `module`, `asana`,
  `changed`, `suite`, `case`. setup's own check (its `check_selection`) is asked when the run is: a selection argument
  the kind does not take is a `400` with setup's words. A check kind takes no `grep`, `files`, `patch`, `projects`,
  `workers`; its `tests` are its cases of the unified report written during the run, its status from `make test`'s exit
  (0 passed, 1 failed, else `error` with setup's or the framework's last words).
- *`projects`*: Playwright projects (`["candidate", "project", "project-alone"]`) → `make e2e projects="…"`; the kit runs
  the shared suites in `candidate`.
- *`report`*: `add` (default) adds the run to the session's **one unified run report** (`tf report`, kept in its
  results' `report/` from run to run: the latest result per case; the session's first run, with no report yet, starts
  it as `new`, since setup refuses `add` with nothing to add to); `new` starts it again. `GET
  /test-sessions/{id}/report` gives its JSON, `…/report.zip` its directory (the HTML report).
- With setup capability `session-report-v2`, the host records the resolved shop, environment, setup,
  project spec and effective framework commits for a fresh report. Patched runs cannot prove a committed
  revision. Older setup versions receive only the original overlay directories and cannot test archetype changes.
  Save each closed report with `ops-cli report SESSION --out DIR` before starting a new report.
- A run's status describes its own execution. A fresh framework report also supplies the cumulative
  `release_gate` for E2E and check runs. `ops-cli wait` displays both decisions. A confirmed all-inapplicable shard can finish with `executed=false`. A requested report must be fresh and closed, even after a retry. Incomplete attempts cannot pass. A candidate failure can fail the Playwright
  run while leaving the release gate green. An earlier gating failure can keep that gate red after a
  successful partial rerun. Check-kind results keep their raw `outcome` alongside the session status.
  Accepted, excluded, overridden, quarantined and environment cases are counted under skipped.
- *`rerun_failed`*: a run id of the same session → its `failed`, `timedOut` and `interrupted` tests run again: their
  spec files as `files` (omitted above 100 or when any path cannot be expressed as a file filter) and a `grep` of their exact ids (`\[CODE\] <ID>`, not a longer id) or
  titles, their projects unless `projects` is given; `report` is `add`. A run without such tests is a `400`.
- *`rerun_not_run`*: a run id of the same session that stopped (a timeout or a cancel) → the tests it never started run
  as a new run, chosen as `rerun_failed` chooses (their spec files, a grep of their exact ids or titles, their projects;
  `report` `add`; its grep may be up to 60 000 characters, as a stopped full suite leaves hundreds). A test never started
  is one Playwright marked skipped without an attempt; a run records them per test (`not_run: true`) and counts them
  (`not_run`); of a record from before that, a timed-out or cancelled run's skipped tests not skipped on purpose (`skip`,
  `fixme` annotations). Not with `rerun_failed` (`400`; run one, then the other); a run whose tests all ran is a `400`.
- *`shard`* selects one Playwright shard (`i/N`, up to 64). Start with `report=new` and append the remaining shards with `report=add`. Verify that all N finished on the same revisions before reporting full results.
- *`specs_ref`* selects the project specs at a branch, tag or commit of the environment repository for this run.
  The session fetches that revision without recursively fetching submodules. A changed framework pin can therefore
  refer to a revision outside the session's local mirror. The trusted runner and kit stay at the session revision.
  Use `tests_ref` to select shared specs independently.
- *`tests_ref`*: a branch, tag or commit of the test framework's repository (any, trusted or not). This program fetches it
  from the framework's remote into the session's own copy of the framework (never the build root's) and writes its spec
  directories (`modules/`, `core/`, `theme/`, `mocks/`, `archetypes/`) as regular files to `content/framework-ref`; setup mounts them
  read-only over the trusted framework's (`make e2e framework_content=<dir>`), while the runner, the kit and `tf` stay the
  trusted commit's. The run records `tests_ref` and `tests_commit` (that framework commit; the project's own specs'
  commit is `specs_commit`). A ref that is none is the run's `error`.
- *`workers: "auto"`* (the default of a session run without `AUTOTEST_WORKERS_DEFAULT`): 3; 4 for the shared suites
  (`projects` only `candidate`) or front-office project specs only (every `files` entry under `FO/` or `specs/FO/`); one
  less when MemAvailable of the session's host is under 5632 MB or the session's previous run was OOM-killed or left that
  host under 3072 MB (`memory_available_min_mb`, its lowest MemAvailable while it ran); then as many as the memory gate
  and remaining CPU capacity allow, at least 1. `workers_auto` records the decision, including `cpu_cap`
  when CPU availability reduces the count.

Session runs share a CPU budget per host. OPS reserves the run's CPU limit before launching its worker.
When the one-minute load reaches one per logical CPU, OPS waits for active runs to finish and aims for
half the host's CPUs for the next automatic run. Explicit worker counts stay fixed. A single run can
start alone even if its minimum or requested limit exceeds the budget. A run waiting for CPU shows the
reason in `queue_note`. When a slot opens, OPS checks the host's waiting sessions in order of their oldest
queued runs. The timer also retries waiting runs. Each run stays with its session.

**Moving setup** (`POST /setup/update {"tag": "vX.Y.Z"}`, the section *Update*: manage) runs `bin/update-setup` as the
Update page does (one action at a time: `409 job_running`); `{"ref": "origin/master"}` (or a commit id) instead moves it
off a tag with `bin/update --setup-ref` (see "The server's own actions" below); `GET /setup/update/{job}` and `GET
/overview` show the version. The next session create on each host (this one, a remote test target) says so when setup's
commit differs from the one the last session there was built with (`setup_rebuilt: true`; `$WORK/test-sessions/.setup-built.json`);
its own `make build` makes the images of the new fingerprint before `make test-prepare` (a separate `make build ENV=test`
cannot run there: `env/test.env` has no database password before `make test-init`).

**A snapshot** (synchronous, up to `TEST_SNAPSHOT_TIMEOUT`, 240 s): one GET navigation to `path` (one leading `/`, never
`//`) in a fresh browser context confined as above; then the page's ARIA snapshot, its DOM without scripts, styles,
comments, `style`/`on…` attributes and SVG contents (at most 200 000 characters, `dom_truncated`), a full-page screenshot
artifact, `blocked` (how many requests were refused), `page_errors` (the page's uncaught errors with their stack) and
`console` (its console errors and warnings with their location), at most 50 each and redacted. Only `role: "guest"`. A stage/live snapshot runs the Playwright
image directly (nothing is cloned or installed; `503 gate_unknown` when this host has no Playwright image yet).

**The timer** `setup-server-test-sessions.timer` (every minute, `bin/test-session reconcile` as root → setup, bounded as
above) tears expired and oversized sessions down itself, retries failed teardowns, fails a session whose creating
process died, finishes cancels, ends runs whose process died, cancels runs past their timeout, removes run containers
without an active run and the Compose projects under the sessions' directory that no live session owns (a live
session's `-test` and `-local` projects are its own) and the networks labelled `setup.session` of a session that is not
live, starts the first run of a session's queue when there is room, and deletes old runs and tombstones.

**Endpoints** (`/api/v1`; JSON bodies, `Content-Type: application/json`, at most 2 MiB; `/api/v1/openapi.json` has the
schemas):

| Method, path | Needs | Answer |
|---|---|---|
| `POST /projects/{project}/backups/refresh` | projects: manage, also testenv: manage for media | `{"environment":"stage","kind":"db-short"}`. Returns `202` with a job or a media set. |
| `GET /projects/{project}/backups/refresh/{job}` | projects: manage | Project-scoped job status, without command output. |
| `GET /test-sessions` | testenv: view | `{"sessions": [Session…]}`: every project's sessions (each with `project`, `status`) |
| `POST /test-sessions` | testenv: manage | `202 {"session": Session}` (status `creating`, or `pending_memory` with `"wait_for_memory": true` when RAM is full); `400`, `404`, `409`, `503` |
| `GET /test-sessions/{id}` | testenv: view | `{"session": Session, "runs": [Run…]}` (each run with its `client_run_id`) |
| `GET /test-sessions/{id}/log` | testenv: manage | `{"log", "offset", "next_offset", "size", "eof"}`: a page of the session's log as for a run (`?offset=&limit=`, whole lines, credentials redacted): the create's steps, `make test-prepare` with the data set, the media set and the after-load scripts' output, why it failed; an ended session's for 24 h. The UI: the session's *Log* (`/testenv/sessions/{id}/log`, the last page first) |
| `GET /test-sessions/{id}/shop-logs[?since=&lines=&level=]` | testenv: manage | `{"session", "since", "files": [{"name", "lines", "truncated"}], "note"?}`: the lines of a ready session's shop logs (`var/logs`, `log`) and its php-fpm container since a time, `level=error` (default) or `all`, the newest `lines` (200, at most 2000) per file, redacted. The UI: the session's *Shop logs* (`/testenv/sessions/{id}/shop-logs`) |
| `GET /test-sessions/{id}/diagnostics` | testenv: manage | `{"log", "offset", "next_offset", "size", "eof"}`: a page of a failed create's diagnostics (collected before its teardown: the step, the stack's containers and their logs' ends, the shop's `var/logs`; credentials redacted), as long as its record is readable. The UI: `/testenv/sessions/{id}/diagnostics` |
| `POST /test-sessions/{id}/extend` | testenv: manage | `200 {"session": Session}`; body `{"minutes": 120}` |
| `POST /test-sessions/{id}/reset-db` | testenv: manage | `202 {"session": Session}` (no body; `step: "reset-db"`, `db_reset_step`); clears `poisoned` and resumes queued runs on success. `409` (`run_active`, `session_not_ready`, `reset_in_progress`) |
| `POST /test-sessions/{id}/resume` | testenv: manage | `200 {"session": Session}` (no body): clears a poisoned session's paused state and resumes dispatching queued runs without resetting the database. `409` (`session_not_ready`, `reset_in_progress`) |
| `DELETE /test-sessions/{id}` | testenv: manage | `202 {"session": Session}` (status `destroying`; later `destroyed`) |
| `POST /test-sessions/{id}/snapshot` | testenv: manage | `200 {"run": Run}` with `snapshot`; body `{"path": "/", "role": "guest"}` |
| `POST /snapshots` | testenv: manage | the same of a real site; body `{"project", "environment": "stage"\|"live", "path"}` |
| `GET /media-sets[?project=NAME]` | testenv: view | `{"media_sets": [MediaSet…]}`: `set`, `kind` (`data_set`: made from LIVE; `environment`: named after a server environment and made from it - the one `TEST_DB_DEFAULT` names and those with a DB backup), `from` (the environment it is made from), `from_label` (`LIVE`, `STAGE`, …), `status` (`missing`, `ready`, `refreshing`, `failed`), `created_at`, `age_s`, `bytes`, `files`, `data_set` (false: the named paths alone), `images`, `categories`, `manufacturers`, `languages`, `paths`, `refresh {status, started_at, finished_at, by, error}` |
| `POST /media-sets/refresh` | testenv: manage | `202 {"media_set": MediaSet, "started": true}` (`false`: one is running); body `{"project", "set": "dev"}` (a data set's, from LIVE) or `{"project", "set": "stage"}` (an environment's, from it; setup 7.1.0+ `media-set-v2`, else `503`) |
| `GET /test-sessions/{id}/report` | testenv: view (manage after a run with roles) | `{"session", "report"}`: the session's unified run report (tf report's `report.json`: every case of every run and check kind with `outcome`, `annotations`, `kind`); `404` until a run wrote one. An ended session's own report, kept at its teardown, as long as its record is readable (24 h). The UI: `/testenv/sessions/{id}/report` |
| `GET /test-sessions/{id}/report.zip` | testenv: view (manage after a run with roles) | the report's directory (its HTML report) as a zip; regular files only, at most 512 MiB |
| `GET /runs[?session=ID]` | testenv: view | `{"runs": [Run…]}` (newest 200, the ones waiting in a queue too; summaries: no `tests`, `artifacts`, `snapshot`, `errors`) |
| `POST /runs` | testenv: manage | `202 {"run": Run, "created": true}` (supports optional `shard`: `"i/N"` with `1 <= i <= N <= 64` passed as `shard=i/N` to `make e2e`; warns in `note`/`warnings` when `projects` omits a `-alone` counterpart; a session's run while another runs there: `status: "queued"`, `queued: true`, `position`); `200 … "created": false` for a known `client_run_id` |
| `POST /runs/cancel` | testenv: manage | `200 {"cancelled": true, "run": Run\|null}`; body `{"project", "client_run_id"}`; idempotent |
| `GET /runs/{id}[?wait=S]` | testenv: view | `{"run": Run}`; `?wait=` (≤ 600 s) waits for the final verdict and release of that run’s session slot. If the time expires during cleanup, the verdict includes `cleanup_pending: true` |
| `POST /runs/{id}/cancel` | testenv: manage | `200 {"run": Run}` (no body): `cancelled` (or `cancelling` while the stop completes); a finished run unchanged |
| `GET /runs/{id}/artifacts/{name}` | testenv: view (manage with roles) | the file |
| `POST /setup/update` | update: manage | `202 {"job", "setup"}`: `bin/update-setup <tag>` in the background (body `{"tag": "vX.Y.Z"}`; without it the newest of setup's MAJOR version; `"allow_downgrade": true` also back or without a live session's capability; `"force": true` also while live test sessions are active; else exit 65), as the Update page's form; `409 job_running` while another action runs |
| `GET /setup/update/{job}` | update: view | `{"job": Job, "setup": {describe, commit, tag}}` |
| `POST /setup/update {"ref"}` | update: manage | `bin/update --setup-ref <ref>` (also accepts `allow_downgrade` and `force`) after its `--check` (below) → `202 {"job", "check", "setup"}` |
| `POST /server/update` | update: manage | `bin/update --server-ref <ref>` (body `{"ref"}`, default `origin/master`) after its `--check` → `202 {"job", "check", "server_ops", "note"}`; it restarts the UI |
| `GET /server/update/{job}` | update: view | `{"job": Job, "server_ops": {installed, checkout, commit, tag}}` |
| `GET /projects/{name}/targets` | projects: view | `{"project", "targets": [{environment, file, mode, remote, ssh, path, docker_context}], "branch"}` |
| `POST /projects/{name}/branch` | projects: manage | `{"branch", "check"?}` → `bin/add-project --deploy-branch` after its `--check`: `200 {"job", "check", "branch"}`, `202 {"job"}` past 45 s |
| `GET /projects/{name}/branch/{job}` | projects: view | `{"job": Job, "branch"}` |
| `POST /projects` | projects: manage | `{"env_repo", "code_repo"?, "name"?, "tests_only"?, "monorepo"?, "shared_key"?, "targets"?: {ENV: TARGET}, "check"?}` → `bin/add-project` after its `--check`: `200 {"job", "check", "project", "targets"}` (`project` and `targets` when `name` is given), `202 {"job"}` past 45 s |
| `POST /projects/{name}/targets` | projects: manage | `{"environment", "target", "check"?}` → `bin/add-project --target ENV=TARGET NAME URL [CODE_URL]`: `200 {"job", "check", "targets"}` |
| `DELETE /projects/{name}/targets/{env}` | projects: manage | body optional `{"check"?}` → `bin/add-project --remove-target ENV --name NAME`: `200 {"job", "check", "targets"}` |
| `POST /projects/{name}/backups/import?environment=ENV[&time=T][&check=1]` | projects: manage | the body is the dump (`mysqldump … \| gzip`, `Content-Type: application/gzip`, with `Content-Length`) → `bin/backup-import` after its `--check`: `200 {"job", "check", "backup": {environment, size_bytes}}`, `202 {"job"}` past 45 s; `413`, `415`, `507` |
| `POST /projects/{name}/backup-policy` | projects: manage | `{"environment", "db-short", "db-full", "files", "check"?}` (all three series) → `bin/backup-projects --set` after its `--check` |
| `DELETE /projects/{name}` | projects: manage | `{"confirm": "<name>", "with_backups"?, "check"?}` → `bin/remove-project [--with-backups]` after its `--check` (refused while a container uses the build directory) |
| `GET /runners` | runners: view | `{"github": [{scope, name, url, agent_id, version, busy}], "bitbucket": [{name, unit, runner_uuid, scope, repository_uuid, installed}]}` |
| `POST /runners` | runners: manage, unscoped | `{"provider"?, "dialog", "name"?, "instance"?, "tarball"?, "sha256"?, "check"?}` → `bin/install-runner`, the dialog on stdin only |
| `DELETE /runners/{runner}` | runners: manage, unscoped | `{"dialog"?, "check"?}` → `bin/install-runner --remove` (a Bitbucket runner's name or a GitHub runner's scope) |
| `GET /test-hosts/check[?project=]` | an unscoped administrator | `bin/test-session check-host`: the saved test hosts, as *Test settings → Check saved hosts* |
| `POST /projects/{name}/pipelines` | projects: manage | `{"pipeline", "branch"?, "ref"?, "images"?, "backup"?, "rollback"?, "cache"?, "full"?, "variables"?: {NAME: value}, "check"?}` → the project page's pipeline request to Bitbucket with Server OPS's token: `200 {"pipeline": {number, url}, "request"}`, `502` with Bitbucket's words |
| `GET /projects/{name}/variables[?environment=ENV]` | projects: view | `{"project", "environment", "variables": [{key, secured}]}`: the names of the deployment environment's (stage → Staging, prod → Production) or the repository's variables, never a value |
| `POST /projects/{name}/variables` | projects: manage | `{"environment"?, "variables": {NAME: {"value", "secured"?}}, "check"?}` → each created or updated on Bitbucket: `200 {"created", "updated"}` |
| `GET /jobs/{job}` | the view of the job action's section | `{"job": Job, "project"}`: any action's job, whichever route or page started it |

**Thin CLI (`bin/ops-cli`):** a zero-dependency Python 3.10 CLI reading `OPS_URL` and `OPS_TOKEN` from flags (`--url`,
`--token`), environment variables, or `~/.config/setup-server/ops.env` (or `config.json`):

```bash
bin/ops-cli create alpha --db dataset:dev --wait
bin/ops-cli sessions [--project alpha]
bin/ops-cli status ts-0123456789ab
bin/ops-cli run ts-0123456789ab --projects candidate --workers auto --shard 1/4 --wait
bin/ops-cli report ts-0123456789ab --out base-run   # private report.json, refuses overwrite
bin/ops-cli run ts-0123456789ab --kind phpunit --module alpha --case A-1 --wait
bin/ops-cli wait ts-0123456789ab run-0123456789ab   # uses ?wait= long-polling (no sleep loops)
bin/ops-cli logs ts-0123456789ab run-0123456789ab --all
bin/ops-cli failures ts-0123456789ab run-0123456789ab
bin/ops-cli run ts-0123456789ab --files specs/x.spec.ts --patch probe.patch   # a diff applied to the specs for this run only
bin/ops-cli artifact run-0123456789ab trace.zip -o trace.zip
bin/ops-cli reset-db ts-0123456789ab
bin/ops-cli resume ts-0123456789ab
bin/ops-cli destroy ts-0123456789ab --wait
bin/ops-cli ssh-key                                 # the key repositories and deploy targets must let in
bin/ops-cli add-project git@bitbucket.org:example-team/alpha-docker.git git@bitbucket.org:example-team/alpha.git \
    --name alpha --tests-only --check               # then again without --check; waits for the job
bin/ops-cli set-target alpha stage ssh://deploy@stage.example/home/deploy/alpha
bin/ops-cli remove-target alpha stage --check
bin/ops-cli backup-import alpha stage.sql.gz --env stage --time 20261220T030000   # streamed; waits for the job
bin/ops-cli job 20261221T101500Z-a1b2c3             # any action's job, waiting while it runs
bin/ops-cli backup-policy alpha prod --db-short daily --db-full weekly --files off
bin/ops-cli remove-project alpha --confirm alpha [--with-backups] [--check]
bin/ops-cli runners
bin/ops-cli add-runner < dialog.txt                 # the Bitbucket Add runner dialog (or --provider github)
bin/ops-cli remove-runner second --check
bin/ops-cli check-hosts [--project alpha]
bin/ops-cli variables alpha --env stage             # names and secured, never values
printf '%s\n' "$DB_PASSWORD" | bin/ops-cli set-variable alpha DATABASE_PASSWORD --env stage
bin/ops-cli set-variable alpha BUILD_ROOT --plain <<< /srv/setup-server/projects/alpha
bin/ops-cli pipeline alpha deploy-stage --ref v1.2.0 --images
```

The CLI waits for a finished run to release its session slot before returning from `wait`, `run --wait` or
`parallel`. This includes remote container cleanup. A different run may already own the slot if work was queued.
A timeout during cleanup returns exit code 2 and keeps the verdict available in JSON.

**Faster feedback on multiple hosts**

Create two or more sessions of the same project with identical inputs. Submit creates without `--wait` to let
their builds overlap. Once they are ready and idle, pass their IDs in shard order. Save any reports you need
before using `--report new`.

```bash
bin/ops-cli --json parallel ts-0123456789ab ts-0123456789ac --projects candidate --report new
```

The CLI submits one Playwright shard per session and waits for all results. It checks matching revisions,
data sources and selection, rejects overlapping cases, and verifies each run's fresh `shard_evidence` from the framework. This requires
`session-report-v2` and a framework with shard reporting. Use at least one test group per shard.
A partial failure, missing evidence or a batch in which nothing ran exits nonzero. Timeouts leave runs and
sessions available for inspection. Each session keeps its own report, so the batch returns `all_passed` for
this invocation and `release_gate: null`. For release evidence, finish the whole selection in a single
session, either unsharded or with all parts in the same report. Independently queued checks can also run
in separate sessions while a longer suite runs.

**What the API guarantees** (the runner relies on these):
- A Session always has `id`, `project`, `status`, `db` (as given), `env_ref` (as given, else the deploy branch),
  `shop_ref` (as given, or null), `env_commit` and `tests_commit` (40 hex), `created_at`, `expires_at`,
  `max_expires_at`; once ready `url`. Statuses: `creating` → `ready`, then `destroying` → `destroyed` | `expired`, or
  `failed`. Final: `destroyed`, `expired`, `failed`.
- For a comparison, verify that the server echoed both `shop_ref` and `shop_revert`. Once ready, the session
  and its runs identify the resulting Git tree by `shop_tree`. The session has a null `shop_commit` and the run
  omits it. This keeps comparison results out of commit attestations and parallel release checks. Reusing the
  same session creation key for a different reversal or base returns `409 client_run_id_conflict`.
- A Run always has `id`, `kind`, `status`, `target`, `project`, `created_at`; `env_commit` (40 hex). Statuses: `queued`
  (with `queued: true` and `position` while it waits in its session's queue),
  `running`, `cancelling` (not final); `passed`, `failed`, `error`, `cancelled`, `done` (a snapshot) (final). **Every
  final run carries `executed`**: `true` when tests ran and were reported (some may have failed; also an `error`
  after a global timeout), or for a `cancelled` run when its suite had been started (some tests may have run, so a
  repeat may not be safe); `false` when none ran. `error` is one sentence; `errors` (when present) is Playwright's own
  list.
- `POST /runs` takes `target` (`test`|`stage`|`live`), `project` (or `session` for `test`), `session`, `grep`,
  `grep_invert`, `files`, `patch` (test), `deploy_check`, `stage_write_safe` (stage, "manage"), `client_run_id`,
  `env_ref` (stage/live: a trusted ref only; test: refused, it belongs to the session), `storage_states`, `workers`; for
  `test` with setup's `session-autotest-v1` also `kind`, `area`, `module`, `asana`, `changed`, `suite`, `case`,
  `projects`, `report`, `rerun_failed`, `rerun_not_run`, `tests_ref` (below); it answers `{run, created}`.
- **Nothing was created** when the answer is `400`, `401`, `403`, `404`, `405`, `409`, `413`, or `503` with `reason`
  (`gate_unknown`, `cleanup_pending`); a retry of the same request is then safe. `429` (too many wrong logins) also
  creates nothing. A `503` **without** `reason` (the helper failed or timed out) or a lost connection leaves it open:
  repeat with the same `client_run_id`, which returns the run if it was created.
- **Retry on `502`, `503`, `504` and a refused or reset connection**, with the same request (and the same
  `client_run_id` for a create, run or snapshot): `502`/`504` come from a reverse proxy while the UI restarts (`bin/update`,
  a second or less), `503` from the UI when a helper could not answer. A `503` carries `Retry-After: 5`, a `409` for
  want of capacity (`"capacity": true`) `Retry-After: 60`; without the header wait 2 s, then double it, for about two
  minutes in all.

Session fields beyond those: `step`, `error` (credentials redacted), `cleanup` (why a teardown is not complete yet), `env_branch`, `shop_commit`, `shop_dropped`,
`client_run_id`, `ready_at`, `ended_at`, `created_by`, `active_run`, `domain` (from `make test-init` on, so a session
that failed after it says it too), `reachable`, `shop_ref_used` (the ref the shop code came from: `shop_ref`, else, in
one repository, the deploy branch, with a code repository of its own that repository's current branch in the build
root – its `HEAD` as `git symbolic-ref` reads it, the commit when detached; never assumed), `framework`,
`autotest_prepared_at`, `setup` (`commit`, `tag` it was created with), `setup_rebuilt`, `ttl_minutes`, `auto_extensions`,
`auto_extended_at`, `busy_max_expires_at`, `queue` (a live one's), `diagnostics` (a failed create's,
above), `db_resets`, `db_reset_at`, `db_reset_started_at`, `db_reset_step`, `db_reset_by`, `db_reset_error` (database reset, above). Run fields beyond those:
`step`, `session`/`environment`, `url`, `tests_commit`, `shop_commit`, `cancelled_by`, `grep`/`grep_invert` (what
Playwright got), `files`, `deploy_check`, `stage_write_safe`, `patch_sha256`, `patch_files`, `client_run_id`, `roles`,
`created_by`, `started_at`, `finished_at`, `workers`, `memory_mb`, and when done `summary` `{passed, failed, flaky,
skipped, duration_s}`, `tests` (each: `test_id`, `id`, `file`, `line`, `title`, `status`, `attempts`, `error`, `step`,
`annotations`, `artifacts`, `project`; a check kind's also `kind`; a test the run never started `not_run: true`), `not_run`
(how many), `artifacts` (`name`, `size`, `content_type`,
`test_id`), `snapshot`, `memory_available_min_mb`; a session run with setup's `session-autotest-v1` also `test_kind`,
`selection`, `projects`, `report`, `rerun_failed`, `rerun_not_run`, `tests_ref`, `tests_source`, `specs_commit`, `workers_auto`,
`queued`/`position`/`queue_note` while it waits, `autotest_retried`, `end_reason` (`session_ending`, `session_ended`).

Refusals are `{"error", "status", "reason"?, "capacity"?}`: `409` reasons `memory`, `disk`, `run_active` (stage/live, a
snapshot), `job_running` (the server's own actions),
`deploy_locked` carry `"capacity": true` (no room now, retry later); `session_exists`, `session_not_ready`,
`session_ended`, `storage_state_missing`, `storage_state_expired`, `cancelled`, `client_run_id_conflict`,
`tombstones_full`, `refused` (a server action's command refused it: its words in `error`), `session_ending` (the session's
absolute limit comes before the run could finish) do not; `400 content_too_large` (a branch's specs or shop code over the limits).

```bash
H=(-H "Authorization: Bearer $OPS_TOKEN" -H "Content-Type: application/json")
curl -s "${H[@]}" -d '{"project":"shop","db":"dataset:dev","ttl_minutes":120}' https://ops.local/api/v1/test-sessions
curl -s "${H[@]}" https://ops.local/api/v1/test-sessions/ts-6de03ce5d957 | jq .session.status        # until "ready"
jq -n --rawfile p fix.diff '{target:"test",session:"ts-6de03ce5d957",client_run_id:"pr-41-1",grep:"@cart",patch:$p}' |
  curl -s "${H[@]}" -d @- https://ops.local/api/v1/runs | jq .run.id
curl -s "${H[@]}" https://ops.local/api/v1/runs/run-5d864778d7db | jq '.run | {status, executed, summary, errors, tests}'
curl -s "${H[@]}" -d '{"project":"shop","client_run_id":"pr-41-1"}' https://ops.local/api/v1/runs/cancel
curl -s "${H[@]}" -X DELETE https://ops.local/api/v1/test-sessions/ts-6de03ce5d957
```

**The server's own actions** (so an agent needs no SSH and no person for a test cycle). Each is the plan the pages
preview and run – the same command, its `--check` first – run as the UI's job (one action at a time, `409 job_running`;
its output in `/var/lib/setup-server-ui/jobs/`, the job page `/job/<id>`), and each step is a line of `ui-actions.log`:
what was asked (`setup|server|project POST … (asked)`), the check (`check <action>: <argv> -> exit N`), the run
(`run job=… <action>: <argv>`), its end (`finished job=… -> exit N`) and the answer (`… job=… status=N`). The commands
print no secret, and the answers carry only the end of their output.

- **setup off a tag** – `POST /setup/update {"ref": "origin/master"}` (a branch of `origin`, a tag or a commit id; not with
  `tag`) → `bin/update --setup-ref <ref>`: the merged setup changes whose release was not tagged (setup's CI, which tags,
  offline). `{"tag"}` and no body stay `bin/update-setup` as before.
- **Server OPS itself** – `POST /server/update {"ref"?}` (default `origin/master`) → `bin/update --server-ref <ref>`, as the
  Update page runs it (with its health check and rollback). It refreshes the installed copies and **restarts this UI**:
  the answer comes first (`202`, `Retry-After: 15`, `job.poll`), then for about a second the UI (or nginx in front of it)
  answers `502`/`503`/`504` or refuses the connection – retry. The job is a separate process and its state is files, so
  `GET /server/update/{job}` after the restart reads it (`running`, `exit`: 0 done, 1 the health check failed and all was
  rolled back, 2 the rollback failed too – see "Manual recovery"; `output`: the end of its output).
- **A project's deploy branch** – `POST /projects/{name}/branch {"branch": "master"}` → `bin/add-project --deploy-branch
  master --name NAME` (see "Steps": a fetch, then `git remote set-head origin master`, as the build directory's account).
  `400` for a branch `origin` does not have (its branches listed), `409 deploy_locked` (`capacity`, `Retry-After: 60`)
  while a deploy of the project runs. Test sessions created after it trust and default to that branch.
- **Register a project** – `GET /server/ssh-key` first: Bitbucket (an access key of the environment and code repositories)
  and each deploy target must let that key in. Then `POST /projects` with the *Add a project* form's fields as JSON:
  `env_repo`, `code_repo` (none for a `monorepo`), `name` (default: the environment repo's slug), `tests_only` (test
  sessions only; no `targets`), `shared_key`, and `targets` – environment → target (`local`, `local:/PATH`,
  `ssh://USER@SERVER/PATH`, `files:` in front for files only; `"all"`: the shared `target.env`; never `test`, whose hosts
  are *Test settings*). The form's rules apply (`400` for a wrong or unknown field), then `bin/add-project --access`'s
  `--check`, which refuses (`409 refused`, its words in `error` and `check.output`) a repository or a submodule of the
  environment repo (e.g. a test framework) the key cannot read – so `{"check": true}` is the access check before a
  registration; a GitHub repository's first run prints the deploy key to add there. Run again with the same repositories: the clones are kept.
  A project-scoped token must give `name`, one of its projects (else `403 project_scope`). Poll `GET /jobs/{job}`.
- **A project environment's target** – `POST /projects/{name}/targets {"environment": "stage", "target": "ssh://…"}` →
  `bin/add-project --target stage=… NAME URL [CODE_URL]` with the project's own repositories, as the project page;
  `DELETE /projects/{name}/targets/stage` → `--remove-target stage` (`400` when stage has no target of its own or there is
  no shared `target.env` to fall back to).
- **A DB dump for test sessions** – `POST /projects/{name}/backups/import?environment=stage` with the dump itself as the
  body (`mysqldump … | gzip`, `Content-Type: application/gzip` and `Content-Length`; no chunked upload) stores it as
  `bin/backup-import` does (see "Test environments"), for a project whose environment has no target here to back up;
  `?time=YYYYMMDDTHHMMSS` is when it was dumped (UTC; default now), `?check=1` only checks it. The body is streamed to a
  0600 file of `/var/lib/setup-server-ui/uploads/`, never held in memory: refused before it is read when larger than
  `API_BACKUP_IMPORT_MAX_BYTES` (ui.env; default 20 GiB; `413`), when it does not start as a gzip (`415`) or when that
  disk would keep less than 1 GiB free beside it (`507`). `bin/backup-import --check` then reads the whole dump (a
  complete gzip whose start is SQL) before the answer – minutes for a dump of many GB: give the client a timeout to
  match, and a reverse proxy in front of the UI a `client_max_body_size` above the dump and a `proxy_read_timeout`
  above the check. The job stores it and removes the upload, as does a refused or check-only request; an upload left
  by a killed job goes with the next one after two days. A project token imports only for its projects. The UI runs
  `backup-import` through its sudo rule, which `bin/update` does not change: after the update that brings this
  endpoint, run `sudo bin/install-ui` once on the host.
- **Backup policy, removal, runners** – the project page's *Backup policy* (`POST /projects/{name}/backup-policy`, all
  three series, as the form sends them) and *Remove* (`DELETE /projects/{name}` with `{"confirm": "<name>"}`: the name
  again, so a wrong path removes nothing; `with_backups` deletes the DB backups and the deploy history too), and the
  *Runners* page (`GET /runners`; `POST /runners` with the Bitbucket *Add runner* dialog text or GitHub's `./config.sh`
  line as `dialog`, which goes on stdin and is never stored, logged or returned; `DELETE /runners/{runner}`). Runners are
  the host's: a project-scoped token gets `403 project_scope`. `GET /test-hosts/check` checks the saved test hosts and,
  as its page, needs an unscoped administrator.
- **Bitbucket, without a token of the agent's own** – Server OPS's Bitbucket token (`BITBUCKET_ACCESS_TOKEN…` in ui.env,
  the one the pipelines are read with; starting a pipeline and editing variables need the token's Pipelines permissions
  for that – Bitbucket's refusal comes back as `502` with its words) also starts a project's pipelines and fills its variables. `POST /projects/{name}/pipelines` is
  the project page's pipeline form as JSON (the same checks against its `bitbucket-pipelines.yml`), sent at once – no job;
  `check: true` shows the request instead. `GET /projects/{name}/variables?environment=stage` lists the names of the
  `Staging` deployment variables (`prod`: `Production`; another environment: the deployment environment of that name;
  none: the repository variables such as `BUILD_ROOT`), with `secured`, never a value; `POST` with
  `{"environment": "stage", "variables": {"DATABASE_PASSWORD": {"value": "…"}}}` creates each one or updates the one of
  that name (`secured` unless `"secured": false`). The values go to Bitbucket only: not into a log, a job or an answer.
  Compare the names with setup's `make deploy-variables ENV=stage names=1` in the environment repo.
- **Any job** – `GET /jobs/{job}` reads a job of any action (`{"job", "project"}`) for whoever may open its page
  `/job/{job}` ("view" of one of its action's sections); a project token sees only its projects' jobs, the remote-backup
  and test-settings jobs need an unscoped administrator.

`{"check": true}` with any of them runs only the check: `200 {"check": {exit, command, output}, "changed": false}`. A
project's registration, target or branch change is waited for up to 45 s: `200` with the job (and the targets or the branch read
again) when it ended, `202` with `job.poll` when not. A Job is `{id, action, title, running, exit, started_at,
finished_at, seconds, output, poll, ui}`, with `retry_after` (seconds; also the `Retry-After` header) while it runs.

```bash
curl -s "${H[@]}" -d '{"ref":"origin/master"}' https://ops.local/api/v1/setup/update | jq .job.poll
curl -s "${H[@]}" -d '{}' https://ops.local/api/v1/server/update | jq '{poll: .job.poll, retry_after: .job.retry_after}'
curl -s "${H[@]}" --retry 10 --retry-all-errors https://ops.local/api/v1/server/update/20261207T101500Z-a1b2c3 | jq '.job | {running, exit}'
curl -s "${H[@]}" -d '{"branch":"master","check":true}' https://ops.local/api/v1/projects/shop/branch | jq .check.output -r
```

**Verified end to end.** `python3 tests/fixtures/test_session_e2e.py <setup checkout> [--lock-file FILE]` runs the whole
cycle against this machine's Docker as the account running it: a project with `metrics` and `cron`, a session of an
untrusted branch (its specs, never its Makefile), every container and network of the session inspected (no metrics,
capabilities, limits, no ports, internal networks), PHP-FPM and a spec trying the internet, the host gateway and cloud
metadata, a spec filling `/tmp` and one filling the results directory, a failing test, the patch that fixes it, a cancel
during `make e2e`, snapshots against a site and a second server that count what they receive, a stage run, and expiry
through reconcile.

## Dedicated test server

Test sessions run client code. Use dedicated Docker hosts that Server OPS controls over SSH. The runner
keeps talking to Server OPS. Repeat the provisioning steps for each host. The examples below use
`ops-host` (the Server OPS host), `test-host.lan` / `192.0.2.10` (the test host), `admin` (its administrator),
`shop` (a project); put in your own.

**What the test host needs.** Docker Engine **28.2+** (an isolated network gateway); `rsync`, `make`, `python3`, `git`;
the login user `tests` in the `docker` group with the Server OPS key; outgoing access to Docker Hub (base and
PrestaShop images), the npm registry (the specs' dependencies) and the hosts in a project's
`config/autotest/egress-allow.txt`. It needs no Server OPS, no setup checkout of its own (Server OPS copies its own),
**no Bitbucket or GitHub access and no deploy key**: only the Server OPS host fetches code; it rsyncs the session's
tree to the test host. `git` is there only because setup's make steps use it locally on that synced tree.

### 1. The operating system

- **Ubuntu Server LTS without a desktop: 26.04 or 24.04.** Docker's apt repository has both (`resolute`, `noble`);
  whatever the OS, Docker Engine must be 28.2 or newer. A desktop install works too, but costs RAM the sessions need.
- **Installer:** tick *Install OpenSSH server*; do **not** tick the `docker` snap (Docker comes from Docker's own
  repository, step 2).
- **Disks:** with both an SSD and an HDD, put the system, `/var/lib/docker` and `/srv` on the SSD (images, databases
  and the session trees are read and written constantly).
- **Network:** wired, with a fixed address (a DHCP reservation on the router, e.g. `192.0.2.10`).

### 2. Docker Engine from Docker's apt repository

Not Docker Desktop and not the snap: Server OPS and setup talk to the **system daemon** (`/var/run/docker.sock`);
bind-mount paths must be this host's own paths (Desktop runs containers in a VM, the snap confines which paths it may
mount); Desktop's VM takes a fixed share of memory and has other network semantics (no isolated gateway); and the
daemon must run with **nobody logged in** (Desktop runs only inside a user's session).

```bash
sudo apt update && sudo apt install -y ca-certificates curl rsync make python3 git
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" | sudo tee /etc/apt/sources.list.d/docker.list
sudo apt update && sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

Check: `sudo docker version` shows a **Server** of 28.2 or newer, and `docker context ls` has `default`
(`unix:///var/run/docker.sock`) active – not `desktop-linux`.

### 3. The `tests` user, `/srv/tests` and the Server OPS key

The key is the public key of the `setup` account on the Server OPS host: `/srv/setup-server/.ssh/id_ed25519.pub`
there (`bin/prepare-host` printed it when it made it). Copy that one line; it looks like
`ssh-ed25519 AAAA… setup@ops-host`.

```bash
sudo adduser --disabled-password --gecos "" tests && sudo usermod -aG docker tests
sudo install -d -o tests -g tests -m 0750 /srv/tests
sudo install -d -o tests -g tests -m 0700 /home/tests/.ssh
echo 'ssh-ed25519 AAAA… setup@ops-host' | sudo tee /home/tests/.ssh/authorized_keys
sudo chown tests:tests /home/tests/.ssh/authorized_keys && sudo chmod 600 /home/tests/.ssh/authorized_keys
```

### 4. SSH hardening (optional)

Key-only logins, and a firewall that lets SSH in from the Server OPS host and the administrator's machine only.
**Add your own machine first** (and check you have a key login): `ufw enable` with no rule for it locks you out.

```bash
echo 'PasswordAuthentication no' | sudo tee /etc/ssh/sshd_config.d/10-keys-only.conf && sudo systemctl reload ssh
sudo ufw allow from 192.0.2.5 to any port 22 proto tcp     # the Server OPS host (ops-host)
sudo ufw allow from 192.0.2.20 to any port 22 proto tcp    # admin's machine – before enabling
sudo ufw enable && sudo ufw status
```

### 5. Playwright on a host without a desktop

Playwright runs **headless** in the session's Playwright image: screenshots, video, traces and `toHaveScreenshot`
need no desktop. Visual baselines must be made in that same image, in a session – not on a developer's machine (other
fonts and rendering); the image has no Georgia or Arial, so a page falls back to the fonts it has. The interactive
modes (`--ui`, `codegen`, `--headed`) belong on a developer's machine: read a failure through its `trace.zip` (the
run's artifacts in the API) with `npx playwright show-trace trace.zip`.

### 6. Sizing

Measured: one session uses about **3.7 GB**; a run's Playwright container `TEST_RUN_MEMORY_MB` (1024 MB) plus
`TEST_RUN_WORKER_MEMORY_MB` for each worker beyond the first (2 workers peaked at about 1.5 GB). **16 GB RAM and 4
cores** are enough for one session with 2 workers; **150 GB or more of SSD** (images, the build cache, the session
trees and databases).

**Docker's address pools.** Every network takes a subnet from the daemon's address pools, and a session takes several
(its stack's internal networks, the egress proxy's outbound one), a deploy's stack one or more. Docker's defaults give
about 31 networks (`172.17–31.0.0/16`, one each, and `192.168.0.0/16` in `/20`s); when they run out, `docker network
create` fails and with it the next session or deploy. Give the daemon smaller networks from a larger block, in
`/etc/docker/daemon.json` (then `sudo systemctl restart docker`, in a quiet moment: it restarts every container
without a restart policy too):

```json
{"default-address-pools": [{"base": "10.200.0.0/16", "size": 24}]}
```

– 256 networks of 254 addresses, which a session's networks have plenty of. Choose a block no network of the host
uses (not the VPN's `10.8.0.0/24`, not a LAN's); existing networks keep their subnets. The Overview shows how many of
them are free (*docker networks free*, from `bin/server-status`'s `docker_networks`: the daemon's networks, how many
are test sessions', the pools' capacity, used and free; the API's `/api/v1/overview` too; this host's own daemon,
not a `TEST_DOCKER_HOST` or a remote test target) and warns in "Needs attention" when a quarter or less is left
(red at a tenth). The timer's reconcile removes networks labelled
`setup.session=<id>` of a session that is no longer live (a teardown that lost them): only networks with that label,
on this host's daemon (`TEST_DOCKER_HOST`'s when set) and, over ssh, on every remote test target a session has run on
(a lost network there would otherwise hold one of that host's pools until its next session fails at test-prepare with
"all predefined address pools have been fully subnetted"); an unreachable target is skipped.

### 7. Register test hosts and check the pool

Verify each SSH host key as the OPS service account before adding the host. In *Tests → Test settings*
enter one host per line or edit `/etc/setup-server/test-sessions.env` with the hosts on one line.

```ini
TEST_HOSTS=ssh://tests@192.0.2.10/srv/tests ssh://tests@192.0.2.11/srv/tests
```

Use the pool check on that page or run `bin/test-session check-host` as the service account. Verify memory,
disk space and load for each host. A pool supports up to 32 entries. Use `local` to include the OPS host
with its existing isolation requirements, or `none` alone to disable new sessions. Set `TEST_HOST_RESOURCES`
to tune budgets per host. `TEST_SHARED_HOSTS` explicitly allows sharing a deployment host and its risks.

**Upgrading**. Review which machines may receive code and data from **every** registered project before
setting the pool. If any `target.test.env` exists, set `TEST_HOSTS` to an approved pool or `none`,
even if the old default was disabled. Without legacy files or an explicit pool, `TEST_TARGET_DEFAULT=none`
keeps sessions disabled and other installations default to `local`. With a pool configured, project test
files are ignored. Remove each obsolete file with
`sudo bin/add-project --remove-target test NAME`. Sessions that have begun creation keep their host. The old project target
POST is retired. Clients create sessions without a host parameter.

**Smoke check through the API** (from anywhere that reaches Server OPS, with a token of a group with *Test
environments: manage*):

```bash
H=(-H "Authorization: Bearer $OPS_TOKEN" -H "Content-Type: application/json")
curl -s "${H[@]}" -d '{"project":"shop","db":"dataset:dev"}' https://ops-host/api/v1/test-sessions   # "host": "192.0.2.10"
curl -s "${H[@]}" https://ops-host/api/v1/test-sessions/ts-…                                          # creating → ready
curl -s "${H[@]}" https://ops-host/api/v1/test-sessions/ts-…/log                                      # why, if it failed
curl -s "${H[@]}" "https://ops-host/api/v1/test-sessions/ts-…/shop-logs?since=2026-12-09T10:00:00Z"   # why a page answered 500
curl -s "${H[@]}" -d '{"target":"test","project":"shop","session":"ts-…"}' https://ops-host/api/v1/runs
curl -s "${H[@]}" https://ops-host/api/v1/runs/run-…                                                  # passed | failed
curl -s "${H[@]}" -X DELETE https://ops-host/api/v1/test-sessions/ts-…
```

The same as root on the Server OPS host: `sudo /usr/local/lib/setup-server/bin/test-session create --project=shop
--db=dataset:dev --by=smoke` (or `--db=backup:stage`, or no `--db` for the project's `TEST_DB_DEFAULT`), then `show`,
`run`, `run-show` and `destroy`.

Once the last local session ends and the pool no longer includes `local`, remove
`TEST_SESSIONS_SHARE_PRODUCTION_HOST=accept-risk` from the OPS host.

**Not on a remote test target (yet):** `storage_states` (Vault's handoff is on the Server OPS host), the run disk quota while a
run runs (checked when its results are back), the tests slice there, orphan cleanup there (a teardown removes what its
session made; reconcile's orphan sweep looks at this host only).

A standalone Server OPS instance can use `TEST_HOST_ROLE=dedicated`, `TEST_HOSTS=local` and
`bin/add-project --tests-only`. Register the project on that instance and point the runner at its API.

## Project containers on the server

- **Which Docker.** The projects are started by the `setup` account through `DEPLOY_CONTEXT=default`, i.e. the server's system
  Docker (`/var/run/docker.sock`). On Ubuntu Desktop the administrator's `docker` often points to Docker Desktop
  (`docker context ls` marks `desktop-linux` with an asterisk) – that is another VM with other containers, so
  the projects are not visible there. The projects' containers, logs and `exec`:
  ```sh
  sudo docker --context default ps -a --filter name=<project>-prod
  sudo docker --context default logs --tail 50 <container>
  ```
  zsh does not split a variable into words: `D="sudo docker --context default"; $D ps` does not work, write the whole command.
- **Ports 80/443.** If on the target they are held by the computer's web server (e.g. the nginx of an earlier stack),
  the project's nginx-proxy does not get them. A setup newer than 2.7.1 checks this before starting the containers and stops;
  free the port (`sudo ss -ltnp 'sport = :80'`, then e.g. `sudo systemctl disable --now nginx`) and deploy
  again.
- **Changing data directories.** Before changing or renaming a project's data directory
  (`data/<env>/mysql`, `…/meilisearch` and the like), stop that container: a running container stays attached
  to the renamed directory (if it is deleted – `No such file or directory`), and sees the new directory only after
  `docker restart`.

## Security

- The `setup` account is in the Docker group, which on this server is equivalent to root permissions. This is accepted
  because the server is both the build server and the target. For remote targets this question is solved
  separately.
- The existing Docker is never replaced or restarted, so the containers already running
  (the current alpha.local) keep running.
- The runner's OAuth credentials are kept only in `/etc/setup-server/runner.env` (root, 0600), but on the running runner's
  command line they are visible to all accounts on the server, and in its environment – to the `setup` account's processes and pipeline
  steps (see "Steps", step 3).
- The GitHub runner's registration token is never written anywhere; a registered runner's key is in its directory
  (account `setup`, so it is reachable by jobs too). A self-hosted runner – only for private repos.
- GitHub project deploy keys – one per repo, read-only (`/srv/setup-server/.ssh/github-…`).
- Passwords are not written to this repo, to the project directories or to server files: they live only in Bitbucket and in the running
  containers' environment (Docker configuration, just like the DB passwords in the DB container); the nightly backups take them
  from the project's `secrets` container. The sudo rule adds no new permissions to the `setup` account: it is in the Docker group anyway.
- SSH (`bin/install-ssh`) accepts only keys from outside the VPN network and not from this server; password login is possible only
  from the VPN (if the server's settings allow it). The port is not opened to the internet: that is decided by the router or ufw.
- Backup download keys (`bin/add-backup-key`) connect to the `setup` account, but only from the given network
  and only with a forced command that hands out only the backups of the allowed project environments (`restrict`: no terminal and no
  forwarding). The backups contain real customer data: give only the projects that are needed (`--pull`, not `--pull-all`);
  every download and rejected request is recorded in `backup-pulls.log`.
- Keys with `--grant` reach the project targets through this server the same way as the deploy (see "Steps", step
  8): the permissions are written in the key line, the forced command checks them, there is no forwarding (`restrict,pty`),
  every request – `access.log`, an interactive session's input – `access-sessions/` (including passwords typed in it). `full` for a local target and `docker` (`exec` as root into project containers with
  their mounted directories) are high permissions; `phpfpm-readonly` protects only the files, not the database. `authorized_keys`
  belongs to the `setup` account, so a pipeline step could change it – but it already is `setup` with Docker anyway.
- Tool passwords (`bin/tool-access`) are set by the administrator; the UI passes them only through stdin, in the output they are
  replaced with `<hidden>`, and the server keeps only crypt SHA-512 hashes (`/etc/setup-server/tool-access.json`, root 0600;
  in the build directory and on the target – `users.htpasswd`). The tools get the Basic-auth password with every request, so their
  subdomains need HTTPS.
- File backups (`BACKUP_FILE_PATHS`) only read the target, with the same `setup` key as the deploy; nothing is written to it. The backups are
  the `setup` account's files (0600) in the build directory, next to the DB backups; the UI only shows them. Do not put
  paths with secrets into `BACKUP_FILE_PATHS` (e.g. `app/config/parameters.php`): the UI shows file contents.
- The worker's `/metrics` token (if used) is only in `/etc/setup-server/metrics.env` (root, 0600); the service
  gets it through the environment. The endpoint listens only on the given address (VPN), answers only allowed addresses (and, when
  a token is set, only with it) and changes nothing.
- The web UI listens only on `127.0.0.1` (from elsewhere – through an SSH tunnel or a reverse proxy under a `UI_ALLOWED_HOSTS`
  name), requires a password and, for every form, a
  CSRF token. It runs as a separate account `setup-ui` (not `setup`, not in the `docker` group) and with root permissions runs only
  the root-owned command copies in `/usr/local/lib/setup-server/bin/` according to its sudo rule. Through them it has
  administrator power, so protect its password like an administrator's. Bitbucket tokens – only in
  `/etc/setup-server/ui.env` (root, 0600); every action – `ui-actions.log`.
- `bin/update` from the UI works only when the clone owner can use sudo without a password. Server OPS does not grant
  such permissions: granting them is the administrator's decision (the owner's account then becomes equivalent to root without a
  password).

## Not yet included

These parts are still in progress (the map "Map — setup-server"):

- Connecting Prometheus through the VPN and the Grafana alerts (backup older than 26 h, "no data");
- Starting GitHub Actions workflows from the web UI (Bitbucket pipelines can already be started);

## Tests

```bash
python3 -m unittest discover -s tests                                    # without root and without network
SETUP_SERVER_UBUNTU_IMAGE=ubuntu:24.04 python3 -m unittest discover -s tests   # + a real Ubuntu container
SETUP_PROMTOOL_IMAGE=prom/prometheus:latest python3 -m unittest discover -s tests  # + a metrics format check (without promtool)
```

### Existing local monorepo development environment

When the DDE files are in the monorepo's `app/` and the code in `app/public/`, do not use `add-project` to clone into an already working directory (for a server stage/prod build directory of a monorepo – `add-project --monorepo`, see "GitHub project"). Run as its owner:

```sh
SETUP_SERVER_ROOT=/home/user/Projects/runtime/setup-server bin/register-development-project example-app /home/user/Projects/example-app
```

Registration creates the `projects/example-app/app` link and `development.json`; the code, private env files and the DB are not moved. The web overview shows the `local` containers, their logs, the DDE-format deployment history and a link to GitHub Actions; deployment metrics are read too. This grants no server SSH, DB copy or backup permissions for the `local` environment. example-app uses its own encrypted recovery backups. CI/CD is run by this repo's separate GitHub runner (`bin/install-runner --provider github`); the deployment of a specific product is described by the product's pipeline and its DDE commands.

The automatic update systemd service uses `--wait-lock`: an active DDE CI or deployment lock postpones the update until the jobs finish. A plain `bin/auto-update` without this option stays non-blocking. If a local `ExecStartPost` is used to update the installed copies, its `flock` must also wait for the lock rather than use `-n`.

After a `bin/auto-update` update, repeat `bin/install-auto-update` with the same `SETUP_SERVER_ROOT`, `SETUP_SERVER_USER`, `SETUP_DIRECTORY` and `SETUP_SERVER_CHECKOUT`: a Git pull alone does not change the already installed systemd command. `systemctl cat setup-server-auto-update.service` must show `--wait-lock`; for the local installed-copies `ExecStartPost` use `flock --wait 1800`, not `flock -n`.

The CI step `bin/apply-local-update` waits for the service and checks its own tested commit. If a finished update was started before this publication, it starts another update (up to three attempts, without blind waiting). Real health check errors, local changes or an unconfirmed version stop the step immediately. This protects against a falsely green old deployment and against an error merely because the service was already running an earlier job.

The local version check takes a shared read lock: another timer update cannot change the version being checked between reading the state file and the Git HEAD/ref.

## License

[MIT](LICENSE): free to use, copy, modify and distribute, including for commercial use, as long as the copyright and
licence notice stay with the copies. Only the owner and the collaborators the owner adds push to this repository or
open pull requests in it.
