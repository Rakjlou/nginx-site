"""Desired state: what the server grants (config) and what the app needs (manifest)."""

import dataclasses
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import system
from .system import Error

CONFIG_DIR = Path("/etc/rak/apps")
STATE_DIR = Path("/var/lib/rak/apps")
REMOVED_DIR = Path("/srv/removed")
APPS_DIR = Path("/srv/apps")
SITES_DIR = Path("/etc/nginx/sites-enabled")

# A DNS label. Kept short because the Linux account is "app-<name>" (32 characters).
APP_NAME = re.compile(r"[a-z]([a-z0-9-]{0,26}[a-z0-9])?")
# No dash: "app-<app>-<unit>" must identify one app and one unit.
UNIT_NAME = re.compile(r"[a-z][a-z0-9_]{0,30}")
DOMAIN = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]*[a-z][a-z0-9-]*")
STATES = ("running", "stopped", "removed")


def require(condition, message):
    if not condition:
        raise Error(message)


def check_app_name(name):
    # Also the name of a personal account and of the server: an app called "rak" would only confuse.
    require(name != "rak", "an app cannot be called rak")
    require(APP_NAME.fullmatch(name), f"invalid app name: {name!r} (letters, digits, dashes, 28 characters at most)")


@dataclass
class Config:
    """/etc/rak/apps/<name>.toml, owned by root and edited by the administrator."""

    name: str
    repo: str
    domain: str
    port: int
    branch: str = "main"
    memory: str = "512M"
    tls: bool = True
    state: str = "running"
    # Set by "remove", so that an interrupted removal resumes with the same choices.
    purge: bool = False
    archive: str = ""

    def __post_init__(self):
        check_app_name(self.name)
        where = f"{self.name}: "
        for item in dataclasses.fields(self):
            value = getattr(self, item.name)
            require(type(value) is item.type, f"{where}{item.name} must be of type {item.type.__name__}")
        require(self.repo and not re.search(r"[\s\x00-\x1f]", self.repo) and not self.repo.startswith("-"),
                f"{where}invalid repository")
        require(not re.match(r"https?://[^/]*@", self.repo),
                f"{where}the repository URL must not contain credentials; use a deploy key")
        require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", self.branch) and ".." not in self.branch,
                f"{where}invalid branch")
        require(DOMAIN.fullmatch(self.domain), f"{where}invalid domain: {self.domain!r}")
        require(1024 <= self.port <= 65535, f"{where}port must be between 1024 and 65535")
        require(re.fullmatch(r"[1-9][0-9]*[MG]", self.memory), f"{where}memory must look like 300M or 1G")
        require(self.state in STATES, f"{where}state must be one of {', '.join(STATES)}")
        require(re.fullmatch(r"[a-z0-9-]*", self.archive), f"{where}invalid archive name")

    @property
    def path(self):
        return CONFIG_DIR / f"{self.name}.toml"

    @property
    def env_path(self):
        return CONFIG_DIR / f"{self.name}.env"

    @property
    def manifest_path(self):
        return STATE_DIR / self.name / "manifest.toml"

    @property
    def home(self):
        return APPS_DIR / self.name

    @property
    def user(self):
        return f"app-{self.name}"

    def render(self):
        lines = ["# Managed by rak. Edit it, then run: rak apply " + self.name]
        for item in dataclasses.fields(self):
            value = getattr(self, item.name)
            if item.name != "name" and (value or item.default is dataclasses.MISSING or item.name == "tls"):
                # JSON strings, integers and booleans are also valid TOML here.
                lines.append(f"{item.name} = {json.dumps(value)}")
        return "\n".join(lines) + "\n"

    def save(self):
        if system.read(self.path) != self.render():
            system.write(self.path, self.render())


@dataclass
class Manifest:
    """What the deployed release needs. Read from a root-owned copy, never from the app's files."""

    processes: dict = field(default_factory=dict)  # name -> command
    http: str = ""  # name of the process that receives PORT
    tasks: dict = field(default_factory=dict)  # name -> (command, schedule)
    static: str = ""


def parse_toml(path):
    text = system.read(path)
    if text is None:
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise Error(f"{path}: {error}") from None


def load_config(name):
    check_app_name(name)
    path = CONFIG_DIR / f"{name}.toml"
    data = parse_toml(path)
    if data is None:
        return None
    known = {item.name for item in dataclasses.fields(Config)} - {"name"}
    require(not data.keys() - known, f"{path}: unknown keys: {', '.join(sorted(data.keys() - known))}")
    try:
        return Config(name=name, **data)
    except TypeError:
        raise Error(f"{path}: repo, domain and port are required") from None


def load_configs():
    return [load_config(path.stem) for path in sorted(CONFIG_DIR.glob("*.toml")) if not path.name.startswith(".")]


def check_keys(table, allowed, where):
    require(isinstance(table, dict), f"{where} must be a table")
    require(not table.keys() - allowed, f"{where}: unknown keys: {', '.join(sorted(table.keys() - allowed))}")


def check_command(value, where):
    require(isinstance(value, str) and value.strip() and value.isprintable(), f"{where}: run must be a one-line command")
    return value


def parse_manifest(data, where):
    check_keys(data, {"version", "process", "task", "static"}, where)
    require(data.get("version") == 1, f"{where}: version must be 1")
    manifest = Manifest()
    processes, tasks = data.get("process", {}), data.get("task", {})
    for kind, tables in (("process", processes), ("task", tasks)):
        require(isinstance(tables, dict), f"{where}: {kind} must be a table")
        for name in tables:
            require(UNIT_NAME.fullmatch(name), f"{where}: invalid {kind} name: {name!r}")
    require(not processes.keys() & tasks.keys(), f"{where}: a process and a task have the same name")
    for name, table in processes.items():
        check_keys(table, {"run", "http"}, f"{where}: process.{name}")
        manifest.processes[name] = check_command(table.get("run"), f"{where}: process.{name}")
        require(isinstance(table.get("http", False), bool), f"{where}: process.{name}: http must be true or false")
        if table.get("http"):
            require(not manifest.http, f"{where}: only one process can have http = true")
            manifest.http = name
    for name, table in tasks.items():
        check_keys(table, {"run", "schedule"}, f"{where}: task.{name}")
        schedule = table.get("schedule")
        require(isinstance(schedule, str) and schedule.strip() and schedule.isprintable() and "%" not in schedule,
                f"{where}: task.{name}: schedule is required")
        code, _ = system.query("systemd-analyze", "calendar", "--", schedule)
        require(code == 0, f"{where}: task.{name}: invalid schedule: {schedule!r}")
        manifest.tasks[name] = (check_command(table.get("run"), f"{where}: task.{name}"), schedule)
    if "static" in data:
        check_keys(data["static"], {"root"}, f"{where}: static")
        root = data["static"].get("root", ".")
        require(isinstance(root, str) and re.fullmatch(r"[A-Za-z0-9_./-]+", root)
                and not root.startswith("/") and ".." not in root.split("/"),
                f"{where}: static.root must be a path inside the repository")
        manifest.static = root
    require(not (manifest.static and manifest.http), f"{where}: choose either static or an http process")
    require(manifest.static or processes or tasks, f"{where}: nothing to run or serve")
    return manifest


def load_manifest(config):
    """Return the manifest of the deployed release, or None before the first deployment."""
    data = parse_toml(config.manifest_path)
    return None if data is None else parse_manifest(data, str(config.manifest_path))
