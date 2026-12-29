# rak

Deploys and supervises the apps of one Debian server. `rak` replaces the `nginx-site` script and shares nothing with it.

**Status: step 1.** The engine is here: accounts, directories, systemd units, nginx sites and certificates. It cannot fetch or build an app yet, so it is not ready to use on a server. Next steps: deployment with rollback, then automatic updates from git.

## Principle

Each app has a desired state. Every command records what you want, then applies the difference with the machine:

- repeating a command changes nothing;
- repeating an interrupted command finishes it;
- `rak status` exits with 1 when the machine differs from what you asked.

## Install

`rak` is one file. It needs Python 3.11 and systemd 252 or later (Debian 12), nginx and certbot.

```bash
./build.sh
sudo install -m 755 dist/rak /usr/local/bin/rak
```

Install the new file over the old one to upgrade. To uninstall, remove the apps, then the file.

## Commands

```bash
sudo rak create blog --repo https://github.com/me/blog.git --domain blog.example.com
sudo rak plan [app]              # what apply would change
sudo rak apply [app]             # correct the difference
sudo rak status [app]
sudo rak set blog memory=300M    # repo, branch, domain, port, memory, tls
sudo rak stop blog               # stays stopped after a reboot
sudo rak start blog
sudo rak remove blog             # keeps data and secrets in /srv/removed
sudo rak remove blog --purge
```

## Manifest

What the app needs, whatever its technology. Nothing in it runs as root.

```toml
version = 1

[process.web]
run = "./bin/server"     # any command
http = true              # receives PORT and the traffic of the domain

[process.worker]
run = "./bin/worker"

[task.cleanup]
run = "./bin/cleanup"
schedule = "daily"       # systemd calendar expression
```

A static site has `[static]` with `root = "public"` instead of an http process. Processes receive `DATA_DIR`, the only directory they can write to besides a private `/tmp`. Until deployment exists, the manifest is read from `/var/lib/rak/apps/<app>/manifest.toml`.

## Files

| Path | Content |
| --- | --- |
| `/etc/rak/apps/<app>.toml` | Desired state, editable |
| `/etc/rak/apps/<app>.env` | Secrets, readable by root only |
| `/var/lib/rak/apps/<app>/` | Manifest of the current release and records of the tool |
| `/srv/apps/<app>/` | Releases and `data/` |
| `/srv/removed/` | Data and secrets of removed apps |
| `/var/log/nginx/<app>.*.log` | nginx logs, rotated with the others |

Each app runs as `app-<name>`, never as an existing account. Other apps are invisible to it, the system is read-only, and `memory` limits the app as a whole.

## Tests

`test/e2e/run.sh` needs Docker. It starts disposable Debian 12 machines with real systemd and nginx, and a stand-in for certbot. Each command is repeated, then killed before each of its changes and resumed.
