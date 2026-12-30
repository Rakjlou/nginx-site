# rak

Deploys and supervises the apps of one Debian server.

**Status:** `rak` deploys an app from git, goes back if it fails, and can deploy each new version tag. It runs a first app in production. Not supported yet: several services on one domain, redirections.

## Principle

Each app has a desired state. Every command records what you want, then applies the difference with the machine:

- repeating a command changes nothing;
- repeating an interrupted command finishes it;
- `rak status` exits with 1 when the machine differs from what you asked.

## Install

`rak` is one file. It needs Python 3.11 and systemd 252 or later (Debian 12), nginx, certbot, git and dbus (installed by default on most Debian servers).

```bash
curl -fLO https://github.com/Rakjlou/rak/releases/latest/download/rak
sudo install -m 755 rak /usr/local/bin/rak
```

Keep this path: the automatic updates of the apps and `rak upgrade` use it. `./build.sh` makes the same file from the sources, as `dist/rak`.

To uninstall, remove the apps, then `/usr/local/bin/rak`, `/etc/rak`, `/var/lib/rak`, `/srv/apps` and `/etc/nginx/conf.d/rak.conf`, and reload nginx. `/srv/removed` holds the archives: look at it before deleting it.

## Upgrade

```bash
sudo rak upgrade          # install the last published version of rak
sudo rak upgrade --back   # return to the version before
rak --version
```

This is never automatic, because `rak` runs as root and manages all the apps. Before replacing anything, `rak upgrade` checks the digest of the file, starts it, and makes it read the apps of the server. The apps are not touched: the command shows what `rak apply` would now change, if anything. The replaced versions stay in `/var/lib/rak/tool`.

The digest detects a damaged file. It does not protect from someone who controls the GitHub repository: they could publish both files.

To publish a version, push its tag. GitHub runs all the tests on it, and publishes it only if they pass:

```bash
git tag v1.2.3 && git push origin v1.2.3
```

## Commands

```bash
sudo rak create blog --repo https://github.com/me/blog.git --domain blog.example.com
sudo rak key blog                # deploy key for a private repository
sudo rak deploy blog             # highest version tag; --ref for another tag, branch or commit
sudo rak rollback blog           # previous release
sudo rak set blog auto_update=true  # deploy each new version tag
sudo rak run blog -- ./bin/import --all  # one command, as the app
sudo rak plan [app]              # what apply would change
sudo rak apply [app]             # correct the difference
sudo rak status [app]
sudo rak set blog memory=300M    # repo, branch, domain, port, memory, build_memory, max_upload, tls, auto_update
sudo rak stop blog               # stays stopped after a reboot
sudo rak start blog
sudo rak remove blog             # keeps data and secrets in /srv/removed, not the logs
sudo rak remove blog --purge
```

## Manifest

`rak.toml`, at the root of the repository, says what the app needs, whatever its technology. Nothing in it runs as root.

```toml
version = 1
persist = ["uploads"]    # directories of the code kept between releases, not tracked by git

[build]
run = "./deploy/build.sh"  # installs the runtime and the dependencies in the release

[process.web]
run = "./bin/server"     # any command
http = true              # receives PORT and the traffic of the domain

[process.worker]
run = "./bin/worker"

[health]
path = "/health"         # must answer 2xx or 3xx on the local port
timeout = 30             # seconds

[task.cleanup]
run = "./bin/cleanup"
schedule = "daily"       # systemd calendar expression
```

Only `version` and one of `process`, `task` or `static` are required. A static site has `[static]` with `root = "public"` instead of an http process. Without `[health]`, the http process must accept connections within 30 seconds.

Processes must listen on `127.0.0.1:$PORT`. They can write to `DATA_DIR`, to the `persist` directories, which are links into it, and to a private `/tmp`. The code is read-only.

The build has network access, but neither the secrets nor the data. Its temporary files are deleted.

## Deployment

1. Root fetches the repository into its own copy and reads the manifest there.
2. The release is built in its own directory while the current one keeps running.
3. Files identical to those of the kept releases are stored once.
4. The processes stop, then start on the new release.
5. The release must answer the health check and its processes must stay up. Otherwise the previous release is put back and the command fails.

The current and previous releases are kept, older and failed ones are deleted. A refused release takes nothing away: both releases before it stay. A build is refused when it could leave less than 512 MB free.

**Going back restores the code, not the data.** An app that changes its database schema must save it first, or stay compatible with the previous release. Git submodules and Git LFS are not supported.

## One command in the app

`rak run <app> -- <command>` starts in the directory of the current release, with the account, secrets, data, memory limit and isolation of the app. It also works while the app is stopped.

The command sees the files of the app and of the system, not `/home` or `/root`: put what it needs in the data directory, or send it on the standard input. `rak` returns its exit code. Other `rak` commands and automatic updates wait until it ends.

## Existing data

`rak create` makes the empty data directory `/srv/apps/<app>/data`. Fill it before the first deployment, with the old service stopped:

```bash
sudo rak create blog --repo https://github.com/me/blog.git --domain blog.example.com
sudo cp -R /old/place/data/. /srv/apps/blog/data/
sudo chown -R app-blog:app-blog /srv/apps/blog/data
sudoedit /etc/rak/apps/blog.env
sudo rak deploy blog   # or --ref main, without a version tag yet
```

The app finds these files in `DATA_DIR`. A directory listed in `persist` keeps its path: `persist = ["var/files"]` reads `/srv/apps/<app>/data/var/files`. For SQLite, copy the `-wal` file along with the database.

`rak` refuses a domain that another nginx site still uses: create the app with a temporary domain, then remove the old site and run `rak set blog domain=blog.example.com`.

## Large uploads

nginx refuses a request larger than `max_upload` (100M by default) with an error 413. It writes a large request to the disk before passing it to the app: allow for that space.

## Versions

A version is a tag such as `v1.2.3` or `1.2.3`, on the branch of the app (`main` by default). Pre-releases such as `v1.3.0-rc.1` are only deployed when named with `--ref`.

`rak deploy` deploys the highest version. Without any, it stops: push a tag, or deploy the branch itself with `--ref main`. It also stops when the current release, deployed with `--ref`, already contains that version, because this would go back.

## Automatic updates

With `auto_update=true`, pushing a higher version is enough to deploy it:

```bash
git tag v1.2.3 && git push origin v1.2.3
```

A systemd timer looks at the repository every two minutes, without any webhook or open port. The first deployment stays manual, and a stopped app is not updated.

- Pushing commits without a tag deploys nothing. If several versions are new, only the highest is deployed.
- A tag outside the branch is ignored until it is merged; `rak status` shows it.
- A version that fails is refused once, the previous release stays online, and `rak status` says why. Push a higher version, or try again with `rak deploy`.
- After `rak rollback` or `rak deploy --ref`, the app stays there until a version above all the existing ones is pushed. Moving a tag deploys nothing.
- When the repository cannot be read or the disk is too full, the next pass tries again.

Anyone who can push a tag and its commit to the branch can change what the app runs, with the rights of that app only. While an update runs, other commands are refused. `sudo systemctl stop rak-update` interrupts it, `journalctl -u rak-update` shows what it did.

## Files

| Path | Content |
| --- | --- |
| `/etc/rak/apps/<app>.toml` | Desired state, editable |
| `/etc/rak/apps/<app>.env` | Secrets, readable by root only |
| `/etc/rak/apps/<app>.key` | Deploy key, readable by root only |
| `/var/lib/rak/apps/<app>/` | Copy of the repository, manifests, last version dealt with, last `build.log` and records of the tool |
| `/srv/apps/<app>/` | `releases/` and `data/` |
| `/srv/removed/` | Data and secrets of removed apps |
| `/var/log/nginx/<app>.*.log` | nginx logs, rotated with the others |

Each app runs as `app-<name>`, never as an existing account. Other apps are invisible to it, the system is read-only, and `memory` limits the app as a whole.

## Tests

`test/e2e/run.sh` needs Docker. It starts disposable Debian 12 machines with real systemd and nginx, and a stand-in for certbot. Each command is repeated, then killed before each of its changes and resumed.

## History

This repository was `nginx-site`, a Bash script that `rak` replaces without sharing anything with it. Its last version is [in the tag v1.0.0](https://github.com/Rakjlou/rak/blob/v1.0.0/nginx-site), with [its documentation](https://github.com/Rakjlou/rak/blob/v1.0.0/README.md).
