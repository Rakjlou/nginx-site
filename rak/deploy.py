"""Turn a commit into a complete release, next to the one that is running.

Root fetches the repository into its own copy and reads the manifest there. The
code of the app only runs as the account of the app, in a systemd sandbox.
"""

import dataclasses
import filecmp
import json
import os
import re
import shutil
import stat
from pathlib import Path

from . import system
from .model import Release, from_json, parse_manifest, tomllib
from .resources import APPS_DIR, HARDENING, HEADER, RUNTIME_UNITS, InterruptedBuild, digest
from .system import Error, Temporary

MANIFEST = "rak.toml"
MARGIN = 512 << 20  # bytes left free for the rest of the server
PLACEHOLDERS = {".gitkeep", ".gitignore"}


def git_environment(config):
    ssh = "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/etc/rak/known_hosts"
    ssh += " -o ConnectTimeout=20 -o ServerAliveInterval=20"
    if config.key_path.exists():
        ssh += f" -o IdentitiesOnly=yes -i {config.key_path}"
    return {**os.environ, "GIT_SSH_COMMAND": ssh, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https:ssh:file",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


def public_key(config):
    if not config.key_path.exists():
        temporary = config.key_path.with_name(f".{config.key_path.name}.tmp")
        for path in (temporary, Path(f"{temporary}.pub")):
            system.delete(path)
        system.run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"rak {config.name}", "-f", str(temporary))
        system.delete(Path(f"{temporary}.pub"))
        system.move(temporary, config.key_path)
    code, output = system.query("ssh-keygen", "-y", "-f", str(config.key_path))
    if code:
        raise Error(output)
    return output


class Repository:
    """Copy of the repository that only root can write."""

    def __init__(self, config):
        self.config, self.path = config, config.state_dir / "repo.git"
        self.command = ("git", "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60",
                        "--git-dir", str(self.path))
        self.env = git_environment(config)

    def fetch(self, report):
        report(f"fetch {self.config.repo}")
        if not (self.path / "HEAD").exists():
            system.run("git", "init", "-q", "--bare", str(self.path), env=self.env)
        try:
            system.run(*self.command, "fetch", "-q", "--prune", "--no-write-fetch-head", "--", self.config.repo,
                       "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*", env=self.env)
        except Error as error:
            raise Temporary(str(error)) from None

    def candidates(self, mark):
        """Digest of what could lead to an update, asked to the remote repository without fetching anything.

        Covers the versions above "mark" and the branch, since a tag may be merged into it later.
        Empty when there is no such version.
        """
        branch = f"refs/heads/{self.config.branch}"
        code, output = system.query("timeout", "60", *self.command, "ls-remote", "--", self.config.repo, branch,
                                    "refs/tags/*", env=self.env)
        if code:
            raise Temporary(f"cannot read {self.config.repo}: {output or 'no answer'}")
        found = {name: commit for commit, name in re.findall(r"^([0-9a-f]{40,64})\t(\S+)$", output, re.MULTILINE)}
        if branch not in found:
            raise Temporary(f"the branch {self.config.branch} does not exist in {self.config.repo}")
        # An annotated tag has a second line, with ^{}. The first one is enough to notice a change.
        tags = [f"{name} {commit}" for name, commit in sorted(found.items())
                if name.startswith("refs/tags/") and newer(name.removeprefix("refs/tags/"), mark)]
        return digest(found[branch], *tags) if tags else ""

    def highest(self, reference=None):
        """The highest version among the fetched tags, or among those that a commit contains."""
        merged = [f"--merged={reference}"] if reference else []
        code, output = self.query("for-each-ref", *merged, "--format=%(refname:strip=2)", "refs/tags")
        return "" if code else max((tag for tag in output.split() if version(tag)), key=lambda tag: (version(tag), tag),
                                   default="")

    def followed(self):
        """The highest version on the branch of the app."""
        return self.highest(f"refs/heads/{self.config.branch}")

    def contains(self, commit, other):
        return self.query("merge-base", "--is-ancestor", other, commit)[0] == 0

    def query(self, *arguments):
        return system.query(*self.command, *arguments, env=self.env)

    def commit(self, reference):
        code, output = self.query("rev-parse", "--verify", "-q", "--end-of-options", f"{reference}^{{commit}}")
        if code:
            raise Error(f"{reference} does not exist in {self.config.repo}")
        return output

    def date(self, commit):
        return self.query("show", "-s", "--format=%ct", commit)[1]

    def manifest(self, commit):
        code, text = self.query("show", f"{commit}:{MANIFEST}")
        if code:
            raise Error(f"there is no {MANIFEST} at the root of the repository, in {commit[:12]}")
        if self.query("cat-file", "-e", f"{commit}:.gitmodules")[0] == 0:
            raise Error("git submodules are not supported")
        try:
            return text + "\n", parse_manifest(tomllib.loads(text), MANIFEST)
        except tomllib.TOMLDecodeError as error:
            raise Error(f"{MANIFEST}: {error}") from None

    def export(self, commit, directory):
        """Write the files as the app, so that nothing in the archive can reach outside."""
        system.pipe([*self.command, "archive", "--format=tar", commit],
                    ["runuser", "-u", self.config.user, "--", "tar", "-x", "-C", str(directory)], env=self.env)


def version(tag):
    """(1, 2, 3) for the tags 1.2.3 and v1.2.3, None for the others, pre-releases included."""
    found = re.fullmatch(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag)
    return tuple(int(part) for part in found.groups()) if found else None


def newer(tag, mark):
    """Whether a tag is a version above another. Any version is above no version."""
    return version(tag) is not None and (not mark or version(tag) > version(mark))


@dataclasses.dataclass
class Followed:
    """What the automatic updates have already dealt with, whatever the outcome.

    They only deploy a version above "mark", so that a refused version is not
    tried in a loop, a rollback is not undone and a moved tag changes nothing.
    """

    mark: str = ""
    error: str = ""
    # Result of the last search, to fetch the repository only when something changed.
    seen: str = ""
    outside: str = ""  # highest version that is not on the branch

    @staticmethod
    def path(config):
        return config.state_dir / "followed.json"

    @classmethod
    def load(cls, config):
        text = system.read(cls.path(config))
        found = cls() if text is None else from_json(cls, text)
        if not found.mark:
            # Nothing deployed from a tag yet: start above the versions that the current release contains.
            current = Release.load(config).current
            found.mark = Repository(config).highest(current) if current else ""
        return found

    def save(self, config):
        if not newer(self.outside, self.mark):
            self.outside = ""
        text = json.dumps(dataclasses.asdict(self)) + "\n"
        # Compared with the file and not with load(), whose mark may only be deduced from the current release.
        if self != type(self)() and text != system.read(self.path(config)):
            system.write(self.path(config), text, 0o600)

    @classmethod
    def record(cls, config, error=""):
        """After a deployment or before a rollback: wait for a version above all those of the branch."""
        found = cls.load(config)
        best = Repository(config).followed()
        if newer(best, found.mark):
            found.mark = best
        found.error = error if config.auto_update else ""
        found.save(config)


def prepare(config, commit, report):
    """Build a commit that is already fetched. Return the name of a complete release."""
    repository = Repository(config)
    name = commit[:12]
    marker = Release.manifest_path(config, name)
    if marker.exists():
        return name
    text, manifest = repository.manifest(commit)
    release = Release.load(config)
    kept = [config.releases_dir / other for other in release.kept]
    check_space(kept)
    directory = config.releases_dir / name
    try:
        if directory.exists():  # left by an interruption
            system.delete(directory)
        system.run("install", "-d", "-m", "755", "-o", config.user, "-g", config.user, str(directory))
        repository.export(commit, directory)
        if manifest.build:
            report(f"build {name}")
            build(config, manifest, directory, repository.date(commit))
        link_data(config, manifest, directory)
        seal(manifest, directory)
        size = sum(size_on_disk(info) for info in files_of(directory).values())
        saved = share(directory, kept)
        report(f"{name} takes {megabytes(size)}" + (f", {megabytes(saved)} shared with another release" if saved else ""))
    except Error:
        system.delete(directory)
        raise
    system.write(marker, text)
    return name


def check_space(releases):
    """Refuse to build when the disk could fill up: the other apps need it too."""
    largest = max((sum(size_on_disk(info) for info in files_of(path).values()) for path in releases), default=0)
    # The build also needs room for its temporary files.
    needed = MARGIN + max(MARGIN, largest * 3 // 2)
    free = shutil.disk_usage(APPS_DIR).free
    if free < needed:
        raise Temporary(f"not enough disk space to build: {megabytes(free)} free, {megabytes(needed)} needed")


def megabytes(size):
    return f"{size / (1 << 20):.0f} MB"


def build(config, manifest, directory, date):
    """Run the build in its own sandbox: no secrets, no data, its own memory limit."""
    unit = InterruptedBuild(config).unit
    log = config.state_dir / "build.log"
    escaped = manifest.build.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    system.run("mkdir", "-p", str(RUNTIME_UNITS))
    system.write(RUNTIME_UNITS / unit, f"""\
{HEADER}{config.name}
[Unit]
Description={config.name}: build

[Service]
Type=oneshot
User={config.user}
Group={config.user}
UMask=0022
WorkingDirectory={directory}
Environment=HOME=/tmp
# Standard variable for reproducible builds: more files stay identical between releases.
Environment=SOURCE_DATE_EPOCH={date}
ExecStart=/bin/sh -c "{escaped}"
TimeoutStartSec=1800
StandardOutput=truncate:{log}
StandardError=inherit
MemoryMax={config.build_memory}
MemorySwapMax=0
TasksMax=512
CPUWeight=20
Nice=10
OOMScoreAdjust=500
{HARDENING}TemporaryFileSystem={APPS_DIR}:ro
BindPaths={directory}
""")
    system.run("systemctl", "daemon-reload")
    system.checkpoint(f"build {directory}")
    try:
        code, output = system.query("systemctl", "start", "--", unit)
        _, result = system.query("systemctl", "show", "-P", "Result", "--", unit)
        _, status = system.query("systemctl", "show", "-P", "ExecMainStatus", "--", unit)
    finally:
        InterruptedBuild(config).fix()
    if code:
        reason = "it lasted more than 30 minutes" if result == "timeout" else f"exit code {status}"
        if result == "oom-kill" or status in ("9", "137"):  # killed, itself or one of its commands
            reason = f"it was killed, probably because it needs more than build_memory = {config.build_memory}"
        lines = "\n".join((system.read(log) or output).splitlines()[-30:])
        raise Error(f"the build failed: {reason}\n{lines}\nFull log: {log}")


def link_data(config, manifest, directory):
    """Replace each persistent directory of the release by a link to the data of the app."""
    data = config.home / "data"
    # Everything here is writable by the app, so only the app's own rights are used.
    as_app = ("runuser", "-u", config.user, "--")
    for path in manifest.persist:
        inside, kept = directory / path, data / path
        if os.path.lexists(inside):
            if inside.is_symlink() or not inside.is_dir() or {item.name for item in inside.iterdir()} - PLACEHOLDERS:
                raise Error(f"persist: {path} must not contain files from git or from the build")
            system.run(*as_app, "rm", "-r", "--", str(inside))
        system.run(*as_app, "mkdir", "-p", "--", str(inside.parent), str(kept))
        system.run(*as_app, "ln", "-s", "--", str(kept), str(inside))


def seal(manifest, directory):
    """The app can read its code but no longer change it."""
    system.run("chown", "-hR", "root:root", str(directory))
    system.run("chmod", "-R", "u+rwX,go+rX,go-w,a-s", str(directory))
    if manifest.static:
        root = directory / manifest.static
        if not root.is_dir():
            raise Error(f"static.root: there is no directory {manifest.static}")
        # nginx reads more files than the app: a link must not publish them.
        for path in [root, *root.rglob("*")]:
            if path.is_symlink() and not path.resolve().is_relative_to(directory):
                raise Error(f"static.root: {path.relative_to(directory)} links outside the repository")


def files_of(directory):
    """Regular files by relative path, with the attributes that a hard link would share."""
    found = {}
    for folder, _, names in os.walk(directory):
        for name in names:
            path = os.path.join(folder, name)
            info = os.lstat(path)
            if stat.S_ISREG(info.st_mode) and info.st_size:
                found[os.path.relpath(path, directory)] = info
    return found


def size_on_disk(info):
    return info.st_blocks * 512


def share(directory, others):
    """Store once the files that another release already has. Return the bytes saved.

    Safe because a sealed release never changes: its files belong to root and are
    replaced, never edited. Deleting one release leaves the files of the others.
    """
    saved = 0
    mine = files_of(directory)
    for other in others:
        theirs = files_of(other)
        for name, info in mine.items():
            match = theirs.get(name)
            if (match is None or match.st_ino == info.st_ino or match.st_size != info.st_size
                    or (match.st_mode, match.st_uid, match.st_gid) != (info.st_mode, info.st_uid, info.st_gid)
                    or not filecmp.cmp(other / name, directory / name, shallow=False)):
                continue
            temporary = directory / f"{name}.rak-link"
            temporary.unlink(missing_ok=True)
            os.link(other / name, temporary)
            os.replace(temporary, directory / name)
            mine[name] = match
            saved += size_on_disk(info) if info.st_nlink == 1 else 0
    return saved
