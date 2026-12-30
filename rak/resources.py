"""The parts of an app on the server.

Each resource has two methods. drift() reads the machine and says what differs
from the desired state, or returns None. fix() corrects it. Both can run at any
time, including after an interruption, so no history has to be remembered.
"""

import hashlib
import os
import pwd
import re
import stat
import time
from pathlib import Path

from . import system
from .model import APPS_DIR, CONFIG_DIR, REMOVED_DIR, SITES_DIR, STATE_DIR, load_configs
from .system import Error

SYSTEMD_DIR = Path("/etc/systemd/system")
CERTIFICATES_DIR = Path("/etc/letsencrypt/live")
ACME_DIR = Path("/var/lib/rak/acme")
NGINX_COMMON = Path("/etc/nginx/conf.d/rak.conf")
# Emptied at boot, like the processes it describes.
RUN_DIR = Path("/run/rak")
RUNTIME_UNITS = Path("/run/systemd/system")
NGINX_LOGS = Path("/var/log/nginx")

HEADER = "# Managed by rak, do not edit. App: "


# Common to the processes, the tasks and the builds.
HARDENING = """\
NoNewPrivileges=true
CapabilityBoundingSet=
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
ProtectProc=invisible
ProtectClock=true
ProtectControlGroups=true
ProtectKernelLogs=true
ProtectKernelModules=true
ProtectKernelTunables=true
RestrictSUIDSGID=true
LockPersonality=true
InaccessiblePaths=-/etc/rak
"""


def digest(*parts):
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


def account(name):
    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def check_owned(path, app):
    """Refuse to touch a file that was not generated for this app."""
    text = system.read(path)
    if text is not None and text.partition("\n")[0] != HEADER + app:
        raise Error(f"{path} exists and is not managed by rak for {app}")
    return text


class User:
    def __init__(self, config):
        self.config = config

    def drift(self):
        entry = account(self.config.user)
        if entry is None:
            return f"create the account {self.config.user}"
        if entry.pw_uid == 0 or entry.pw_dir != str(self.config.home):
            raise Error(f"the account {self.config.user} exists and does not belong to rak")
        return None

    def fix(self):
        system.run("useradd", "--system", "--user-group", "--no-create-home", "--home-dir", str(self.config.home),
                   "--shell", "/usr/sbin/nologin", self.config.user)


class Directory:
    def __init__(self, path, mode, user="root"):
        self.path, self.mode, self.user = Path(path), mode, user

    def drift(self):
        entry = account(self.user)
        try:
            found = os.lstat(self.path)
        except FileNotFoundError:
            return f"create {self.path}"
        if not stat.S_ISDIR(found.st_mode):
            raise Error(f"{self.path} exists and is not a directory")
        # Without an account yet, the resource that creates it is reported instead.
        if entry and (found.st_uid, found.st_gid, stat.S_IMODE(found.st_mode)) != (entry.pw_uid, entry.pw_gid, self.mode):
            return f"correct the owner and mode of {self.path}"
        return None

    def fix(self):
        entry = account(self.user)
        system.set_directory(self.path, entry.pw_uid, entry.pw_gid, self.mode)


class EnvFile:
    """Secrets. Created once, then only the administrator changes the content."""

    def __init__(self, config):
        self.path = config.env_path

    def drift(self):
        text = system.read(self.path)
        if text is None:
            return f"create {self.path}"
        if re.search(r"^\s*(PORT|DATA_DIR)\s*=", text, re.MULTILINE):
            raise Error(f"{self.path} must not set PORT or DATA_DIR: rak provides them")
        found = os.stat(self.path)
        if (found.st_uid, stat.S_IMODE(found.st_mode)) != (0, 0o600):
            return f"correct the owner and mode of {self.path}"
        return None

    def fix(self):
        if self.path.exists():
            system.checkpoint(f"protect {self.path}")
            os.chown(self.path, 0, 0)
            os.chmod(self.path, 0o600)
        else:
            system.write(self.path, "# Environment of the app, one NAME=value per line. PORT and DATA_DIR are provided.\n",
                         0o600)


class Units:
    """systemd units of the app, and whether they run the current definition."""

    def __init__(self, config, release):
        self.config, self.release, self.manifest = config, release, release.manifest(config)

    # Definitions -----------------------------------------------------------

    @property
    def slice(self):
        # systemd reads a dash in a slice name as nesting. App names have no underscore.
        return f"rak-{self.config.name.replace('-', '_')}.slice"

    def unit(self, name, suffix="service"):
        return f"app-{self.config.name}-{name}.{suffix}"

    def sandbox(self, port):
        """Account, environment, limits and isolation of everything that runs with the data of the app."""
        config = self.config
        return f"""\
Slice={self.slice}
User={config.user}
Group={config.user}
UMask=0027
WorkingDirectory={config.releases_dir}/{self.release.current}
Environment=HOME={config.home}/data
Environment=DATA_DIR={config.home}/data
{f"Environment=PORT={config.port}" if port else ""}
EnvironmentFile={config.env_path}
{HARDENING}TemporaryFileSystem={APPS_DIR}:ro
BindReadOnlyPaths={config.home}
BindPaths={config.home}/data
"""

    def service(self, name, command, task=False):
        config, unit = self.config, self.unit(name)
        escaped = command.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
        kind = "Type=oneshot" if task else "Type=exec\nRestart=always\nRestartSec=5"
        install = "" if task else "\n[Install]\nWantedBy=multi-user.target\n"
        body = f"""\
[Unit]
Description={config.name}: {name}
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=10

[Service]
{kind}
ExecStart=/bin/sh -c "{escaped}"
{self.sandbox(port=name == self.manifest.http)}"""
        if not task:
            # Recorded by systemd at each start, so it always describes the running process.
            revision = self.revision(body)
            body += (f"ExecStartPre=+/bin/sh -c \"mkdir -p {RUN_DIR}/units && "
                     f"echo {revision} > {RUN_DIR}/units/{unit}\"\n")
        return HEADER + config.name + "\n" + body + install

    def revision(self, body):
        try:
            changed = str(os.stat(self.config.env_path).st_mtime_ns)
        except FileNotFoundError:
            changed = ""
        return digest(body, changed)

    def files(self):
        """Unit files wanted, by name."""
        if self.manifest is None or self.config.state == "removed":
            return {}
        head = HEADER + self.config.name + "\n"
        files = {self.slice: f"{head}[Unit]\nDescription={self.config.name}: limits\n\n[Slice]\n"
                             f"MemoryAccounting=true\nMemoryMax={self.config.memory}\nMemorySwapMax=0\nTasksMax=512\n"}
        for name, command in self.manifest.processes.items():
            files[self.unit(name)] = self.service(name, command)
        for name, (command, schedule) in self.manifest.tasks.items():
            files[self.unit(name)] = self.service(name, command, task=True)
            files[self.unit(name, "timer")] = (
                f"{head}[Unit]\nDescription={self.config.name}: {name}\n\n[Timer]\nOnCalendar={schedule}\n"
                "Persistent=true\n\n[Install]\nWantedBy=timers.target\n")
        return files

    def started(self):
        """Units that must be enabled and active."""
        if self.config.state != "running":
            return []
        return [name for name in self.files() if name.endswith(".timer")
                or name.endswith(".service") and name[:-8].rpartition("-")[2] in self.manifest.processes]

    def installed(self):
        """Unit files on disk that belong to this app."""
        found = []
        for path in SYSTEMD_DIR.glob("*"):
            if path.name.startswith(("app-", "rak-")) and path.is_file() and not path.is_symlink():
                if path.read_text(errors="replace").partition("\n")[0] == HEADER + self.config.name:
                    found.append(path.name)
        return sorted(found)

    # Comparison ------------------------------------------------------------

    @staticmethod
    def show(unit):
        _, output = system.query("systemctl", "show", "-p", "ActiveState,UnitFileState,NeedDaemonReload", "--", unit)
        return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)

    def outdated_files(self):
        return {name: text for name, text in self.files().items()
                if check_owned(SYSTEMD_DIR / name, self.config.name) != text}

    def needs_restart(self, unit):
        if not unit.endswith(".service"):
            return False
        running = (system.read(RUN_DIR / "units" / unit) or "").strip()
        return f"echo {running} >" not in self.files()[unit]

    def drift(self):
        changes = []
        files, outdated, started = self.files(), self.outdated_files(), self.started()
        changes += [f"write {name}" for name in outdated]
        for name in sorted(set(files) | set(self.installed())):
            state = self.show(name)
            if name not in files:
                changes.append(f"remove {name}")
            elif name in started:
                if state.get("ActiveState") != "active" or state.get("UnitFileState") != "enabled":
                    changes.append(f"start {name}")
                elif name in outdated or self.needs_restart(name):
                    changes.append(f"restart {name}")
            elif not name.endswith(".slice") and (
                    state.get("UnitFileState") == "enabled" or self.config.state != "running" and
                    state.get("ActiveState") not in ("inactive", "failed", None)):
                changes.append(f"stop {name}")
            if name in files and name not in outdated and state.get("NeedDaemonReload") == "yes":
                changes.append(f"reload the definition of {name}")
        return "; ".join(changes) or None

    def stop(self, name):
        system.run("systemctl", "disable", "--now", "--", name)

    def fix(self):
        files, started = self.files(), self.started()
        for name in self.installed():
            if name not in files:
                if not name.endswith(".slice"):
                    self.stop(name)
                system.run("systemctl", "stop", "--", name)
                # The definition goes last: it is what tells an interrupted command to come back here.
                system.delete(RUN_DIR / "units" / name)
                system.delete(SYSTEMD_DIR / name)
        for name, text in self.outdated_files().items():
            system.write(SYSTEMD_DIR / name, text)
        system.run("systemctl", "daemon-reload")
        starting = []
        for name in files:
            state = self.show(name)
            if name in started:
                if state.get("UnitFileState") != "enabled":
                    system.run("systemctl", "enable", "--", name)
                if state.get("ActiveState") != "active" or self.needs_restart(name):
                    starting.append(name)
                    # systemd gives up on a process that keeps failing: allow a new attempt.
                    if state.get("ActiveState") == "failed":
                        system.run("systemctl", "reset-failed", "--", name)
            elif not name.endswith(".slice"):
                if state.get("UnitFileState") == "enabled":
                    self.stop(name)
                if self.config.state != "running":
                    system.run("systemctl", "stop", "--", name)
        if starting:
            # Two releases must never use the data at the same time.
            system.run("systemctl", "stop", "--", *starting)
            system.run("systemctl", "start", "--", *starting)


class NginxCommon:
    """Definitions shared by the sites. Must exist before any of them."""

    text = """\
# Managed by rak, do not edit.
map $http_upgrade $rak_connection {
    default upgrade;
    '' '';
}
"""

    def drift(self):
        return None if system.read(NGINX_COMMON) == self.text else f"write {NGINX_COMMON}"

    def fix(self):
        system.write(NGINX_COMMON, self.text)


class NginxSite:
    def __init__(self, config, release):
        self.config, self.release, self.manifest = config, release, release.manifest(config)
        self.path = SITES_DIR / f"rak-{config.name}.conf"
        # Written after a successful reload: tells whether nginx uses the current file.
        self.loaded = STATE_DIR / config.name / "nginx-loaded"

    def text(self):
        config, manifest = self.config, self.manifest
        if config.state == "removed":
            return None
        if manifest is None or config.state == "stopped" or not (manifest.static or manifest.http):
            content = "    location / { return 503; }\n"
        elif manifest.static:
            root = os.path.normpath(f"{config.releases_dir}/{self.release.current}/{manifest.static}")
            content = f"""\
    root {root};
    index index.html;
    disable_symlinks if_not_owner from={root};
    location ~ /\\.(?!well-known/) {{ return 404; }}
    location / {{ try_files $uri $uri/ $uri.html =404; }}
"""
        else:
            content = f"""\
    client_max_body_size {config.max_upload};
    location / {{
        proxy_pass http://127.0.0.1:{config.port};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $rak_connection;
        proxy_buffering off;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }}
"""
        content += (f"    access_log {NGINX_LOGS}/{config.name}.access.log;\n"
                    f"    error_log {NGINX_LOGS}/{config.name}.error.log;\n")
        ipv6 = Path("/proc/net/if_inet6").exists()
        plain = (f"{HEADER}{config.name}\nserver {{\n    listen 80;\n" + ("    listen [::]:80;\n" if ipv6 else "")
                 + f"    server_name {config.domain};\n")
        if not config.tls:
            return f"{plain}{content}}}\n"
        plain += f"    location /.well-known/acme-challenge/ {{ root {ACME_DIR}; }}\n"
        certificate = CERTIFICATES_DIR / config.domain
        if not (certificate / "fullchain.pem").exists():
            # Never serve in clear an app that asks for HTTPS.
            return f"{plain}    location / {{ return 503; }}\n}}\n"
        listen = "    listen 443 ssl;\n" + ("    listen [::]:443 ssl;\n" if ipv6 else "")
        return f"""\
{plain}    location / {{ return 301 https://$host$request_uri; }}
}}
server {{
{listen}    server_name {config.domain};
    ssl_certificate {certificate}/fullchain.pem;
    ssl_certificate_key {certificate}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
{content}}}
"""

    def drift(self):
        wanted, found = self.text(), check_owned(self.path, self.config.name)
        if found != wanted:
            return f"remove {self.path}" if wanted is None else f"write {self.path}"
        if (system.read(self.loaded) or "") != digest(wanted or ""):
            return None if wanted is None and not self.loaded.exists() else "reload nginx"
        if wanted is not None and system.query("systemctl", "is-active", "nginx")[0]:
            return "start nginx"
        return None

    def fix(self):
        wanted, found = self.text(), check_owned(self.path, self.config.name)
        if wanted is None:
            system.delete(self.path)
        elif wanted != found:
            system.write(self.path, wanted)
        code, output = system.query("nginx", "-t")
        if code:
            # One app must not be able to block nginx for the others.
            if found is None:
                system.delete(self.path)
            else:
                system.write(self.path, found)
            raise Error(f"nginx refuses the configuration, the previous one was restored:\n{output}")
        system.run("systemctl", "reload-or-restart", "nginx")
        if wanted is None:
            system.delete(self.loaded)
        else:
            system.write(self.loaded, digest(wanted))


class Certificates:
    """Issued by certbot in webroot mode, so that certbot never edits the nginx files.

    The names requested here are recorded, to delete them once they are no longer
    used and to leave the other certificates of the server alone.
    """

    # Another attempt cannot help: a domain that does not lead here, or too many requests.
    final = ("failed to authenticate", "challenges have failed", "ratelimited", "too many")
    pause = 10  # seconds

    def __init__(self, config):
        self.app = config.name
        self.wanted = [config.domain] if config.tls and config.state != "removed" else []
        self.record = STATE_DIR / config.name / "certificates"

    @staticmethod
    def exists(domain):
        return (CERTIFICATES_DIR / domain / "fullchain.pem").exists()

    def missing(self):
        return [domain for domain in self.wanted if not self.exists(domain)]

    def recorded(self):
        return (system.read(self.record) or "").split()

    def save(self, domains):
        if domains != self.recorded():
            system.write(self.record, "".join(f"{domain}\n" for domain in domains))

    def unused(self):
        return [domain for domain in self.recorded() if domain not in self.wanted]

    def drift(self):
        changes = [f"obtain a certificate for {domain}" for domain in self.missing()]
        changes += [f"delete the certificate of {domain}" for domain in self.unused()]
        return "; ".join(changes) or None

    def fix(self):
        # Recorded before the request, so that an interruption cannot lose track of a certificate.
        self.save(sorted(set(self.missing() + self.recorded())))
        for domain in self.unused():
            if self.exists(domain):
                system.run("certbot", "delete", "--non-interactive", "--cert-name", domain)
        for domain in self.missing():
            try:
                self.obtain(domain)
            except Error as error:
                raise Error(f"{error}\nThere is no certificate for {domain}. When the cause is fixed, run: "
                            f"rak apply {self.app}\nLet's Encrypt refuses a domain after 5 failures in an hour.") from None
        self.save([domain for domain in self.recorded() if domain in self.wanted])

    def obtain(self, domain):
        """Try twice at most: Let's Encrypt allows 5 certificates a week for the same domain, even if they get lost."""
        command = ("certbot", "certonly", "--webroot", "-w", str(ACME_DIR), "--cert-name", domain, "-d", domain,
                   "--non-interactive", "--agree-tos", "--register-unsafely-without-email",
                   "--deploy-hook", "systemctl reload nginx")
        try:
            system.run(*command)
        except Error as error:
            if any(reason in str(error).lower() for reason in self.final):
                raise
            time.sleep(self.pause)
            system.run(*command)


class RemovedFiles:
    """Delete the files of a removed app, after archiving its data and secrets unless purged."""

    def __init__(self, config):
        self.config = config
        self.archive = REMOVED_DIR / config.archive

    def paths(self):
        config = self.config
        paths = [config.home, config.env_path, config.key_path, STATE_DIR / config.name, update_problem(config)]
        for kind in ("access", "error"):  # with the rotated ones
            paths += sorted(NGINX_LOGS.glob(f"{config.name}.{kind}.log*"))
        return [path for path in paths if os.path.lexists(path)]

    def drift(self):
        config = self.config
        if not self.paths():
            return None
        if config.purge:
            return "delete the files, data and secrets"
        return f"delete the files, keep the data and secrets in {self.archive}"

    def fix(self):
        if not self.config.purge:
            Directory(REMOVED_DIR, 0o700).fix()
            Directory(self.archive, 0o700).fix()
            secrets = system.read(self.config.env_path)
            if secrets is not None:
                system.write(self.archive / "env", secrets, 0o600)
            if os.path.lexists(self.config.home / "data"):
                system.move(self.config.home / "data", self.archive / "data")
        for path in self.paths():
            system.delete(path)


class RemovedUser:
    def __init__(self, config):
        self.config = config

    def drift(self):
        return f"delete the account {self.config.user}" if account(self.config.user) else None

    def fix(self):
        # Archived files must not end up owned by the next account with this number.
        archive = REMOVED_DIR / self.config.archive
        if not self.config.purge and archive.exists():
            system.run("chown", "-hR", "root:root", str(archive))
        system.run("userdel", self.config.user)


def update_problem(config):
    """Why the last search for updates could not finish. Forgotten at boot."""
    return RUN_DIR / f"update-{config.name}"


class InterruptedBuild:
    """systemd runs the builds, so one can outlive the command that started it."""

    def __init__(self, config):
        self.unit = f"rak-build-{config.name}.service"
        self.path = RUNTIME_UNITS / self.unit

    def drift(self):
        # Checked with the lock held: no command is waiting for this build.
        _, state = system.query("systemctl", "is-active", "--", self.unit)
        # A failed unit stays known to systemd even without its file.
        left = self.path.exists() or state in ("activating", "active", "deactivating", "failed")
        return "clean up an interrupted build" if left else None

    def fix(self):
        """Also used at the end of each build."""
        system.query("systemctl", "stop", "--", self.unit)
        system.query("systemctl", "reset-failed", "--", self.unit)
        system.delete(self.path)
        system.run("systemctl", "daemon-reload")


class InterruptedRun:
    """The same for the command of "rak run"."""

    def __init__(self, config):
        self.unit = f"rak-run-{config.name}.service"

    def drift(self):
        _, state = system.query("systemctl", "is-active", "--", self.unit)
        return "stop an interrupted rak run" if state in ("activating", "active", "deactivating") else None

    def fix(self):
        system.run("systemctl", "stop", "--", self.unit)


class OldReleases:
    """Keep the current release and the previous one, plus the one before during a trial. Also cleans up after an interrupted build."""

    def __init__(self, config, release):
        self.config, self.kept = config, release.kept

    def paths(self):
        directories = self.config.releases_dir.glob("*")
        manifests = (self.config.state_dir / "releases").glob("*.toml")
        # The manifest goes first: without it, a release counts as incomplete.
        return [path for path in [*sorted(manifests), *sorted(directories)]
                if path.name.removesuffix(".toml") not in self.kept]

    def drift(self):
        names = sorted({path.name.removesuffix(".toml") for path in self.paths()})
        return "; ".join(f"delete the release {name}" for name in names) or None

    def fix(self):
        for path in self.paths():
            system.delete(path)


class AutoUpdate:
    """One timer for the server, present while at least one app follows its branch."""

    timer = SYSTEMD_DIR / "rak-update.timer"
    files = {
        SYSTEMD_DIR / "rak-update.service": """\
# Managed by rak, do not edit.
[Unit]
Description=rak: automatic updates
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/rak update
# Like Ctrl-C: also stops the build in progress.
KillSignal=SIGINT
KillMode=mixed
""",
        timer: """\
# Managed by rak, do not edit.
[Unit]
Description=rak: automatic updates

[Timer]
OnBootSec=2min
OnUnitInactiveSec=2min
AccuracySec=10s

[Install]
WantedBy=timers.target
""",
    }

    @staticmethod
    def wanted():
        return any(config.auto_update and config.state != "removed" for config in load_configs())

    def drift(self):
        found = {path: system.read(path) for path in self.files}
        if not self.wanted():
            return "stop the automatic updates" if any(text is not None for text in found.values()) else None
        state = Units.show(self.timer.name)
        if (found == self.files and state.get("ActiveState") == "active" and state.get("UnitFileState") == "enabled"
                and state.get("NeedDaemonReload") != "yes"):
            return None
        return "start the automatic updates"

    def fix(self):
        if self.wanted():
            for path, text in self.files.items():
                if system.read(path) != text:
                    system.write(path, text)
            system.run("systemctl", "daemon-reload")
            system.run("systemctl", "enable", "--", self.timer.name)
            system.run("systemctl", "restart", "--", self.timer.name)
            return
        if self.timer.exists():
            system.run("systemctl", "disable", "--now", "--", self.timer.name)
        for path in self.files:
            system.delete(path)
        system.run("systemctl", "daemon-reload")


def resources(config, release):
    """The resources of an app, in the order in which they must be corrected."""
    site = NginxSite(config, release)
    if config.state == "removed":
        return [InterruptedBuild(config), InterruptedRun(config), Units(config, release), site,
                Certificates(config), RemovedFiles(config), RemovedUser(config), AutoUpdate()]
    home = config.home
    return [
        InterruptedBuild(config),
        InterruptedRun(config),
        Directory(CONFIG_DIR, 0o755),
        Directory(STATE_DIR, 0o755),
        Directory(STATE_DIR / config.name, 0o755),
        Directory(STATE_DIR / config.name / "releases", 0o755),
        Directory(ACME_DIR, 0o755),
        User(config),
        Directory(APPS_DIR, 0o755),
        Directory(home, 0o711),
        Directory(config.releases_dir, 0o711),
        Directory(home / "data", 0o700, config.user),
        EnvFile(config),
        Units(config, release),
        NginxCommon(),
        site,
        Certificates(config),
        site,  # again, to enable HTTPS once the certificate exists
        OldReleases(config, release),
        AutoUpdate(),
    ]
