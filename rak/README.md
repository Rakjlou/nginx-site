# rak

Deploys and supervises the apps of one Debian server. `rak` replaces the `nginx-site` script and shares nothing with it.

**Status: step 2.** `rak` deploys an app from git and goes back if it fails. Never used on a real server yet. Next: several services on one domain, redirections and other nginx settings, then automatic updates from git.

## Principle

Each app has a desired state. Every command records what you want, then applies the difference with the machine:

- repeating a command changes nothing;
- repeating an interrupted command finishes it;
- `rak status` exits with 1 when the machine differs from what you asked.

## Install

`rak` is one file. It needs Python 3.11 and systemd 252 or later (Debian 12), nginx, certbot and git.

```bash
./build.sh
sudo install -m 755 dist/rak /usr/local/bin/rak
```

Install the new file over the old one to upgrade. To uninstall, remove the apps, then the file.

## Commands

```bash
sudo rak create blog --repo https://github.com/me/blog.git --domain blog.example.com
sudo rak key blog                # deploy key for a private repository
sudo rak deploy blog             # last commit of the branch; --ref for another one
sudo rak rollback blog           # previous release
sudo rak plan [app]              # what apply would change
sudo rak apply [app]             # correct the difference
sudo rak status [app]
sudo rak set blog memory=300M    # repo, branch, domain, port, memory, build_memory, tls
sudo rak stop blog               # stays stopped after a reboot
sudo rak start blog
sudo rak remove blog             # keeps data and secrets in /srv/removed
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

The current and previous releases are kept, older and failed ones are deleted. A build is refused when it could leave less than 512 MB free.

**Going back restores the code, not the data.** An app that changes its database schema must save it first, or stay compatible with the previous release. Git submodules and Git LFS are not supported.

## Files

| Path | Content |
| --- | --- |
| `/etc/rak/apps/<app>.toml` | Desired state, editable |
| `/etc/rak/apps/<app>.env` | Secrets, readable by root only |
| `/etc/rak/apps/<app>.key` | Deploy key, readable by root only |
| `/var/lib/rak/apps/<app>/` | Copy of the repository, manifests, last `build.log` and records of the tool |
| `/srv/apps/<app>/` | `releases/` and `data/` |
| `/srv/removed/` | Data and secrets of removed apps |
| `/var/log/nginx/<app>.*.log` | nginx logs, rotated with the others |

Each app runs as `app-<name>`, never as an existing account. Other apps are invisible to it, the system is read-only, and `memory` limits the app as a whole.

## Tests

`test/e2e/run.sh` needs Docker. It starts disposable Debian 12 machines with real systemd and nginx, and a stand-in for certbot. Each command is repeated, then killed before each of its changes and resumed.
