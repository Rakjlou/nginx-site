"""End-to-end scenarios. Runs as root inside the disposable machine only."""

import hashlib
import itertools
import json
import os
import signal
import subprocess
import sys
import time
import traceback
import zipfile
from pathlib import Path

TOOL = "/usr/local/bin/rak"
# Runs the tool, and kills it right before its Nth change.
KILLER = f"""
import os, signal, sys
sys.path.insert(0, {TOOL!r})
from rak import cli, system, upgrade
upgrade.RELEASES = "file:///root/releases"
left = int(sys.argv.pop(1))
def checkpoint(label):
    global left
    left -= 1
    if left == 0:
        print("KILLED BEFORE", label, flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
system.checkpoint = checkpoint
sys.exit(cli.main())
"""
SERVER = '''
import http.server, os
from pathlib import Path
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path
        if path.startswith("/read/"):
            try: body = str(os.listdir(path[5:]) if os.path.isdir(path[5:]) else open(path[5:]).read())
            except OSError as error: body = type(error).__name__
        elif path.startswith("/write/"):
            try: Path(path[6:]).write_text("x"); body = "written"
            except OSError as error: body = type(error).__name__
        elif path == "/version": body = Path("version").read_text()
        else: body = os.environ.get("MESSAGE", "hello")
        self.send_response(500 if path == "/health" and os.path.exists("broken") else 200); self.end_headers(); self.wfile.write(body.encode())
    def do_POST(self):
        left = int(self.headers["Content-Length"])
        while left: left -= len(self.rfile.read(min(left, 1 << 20)))
        self.send_response(200); self.end_headers(); self.wfile.write(b"received")
    def log_message(self, *args): pass
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
'''
MANIFEST = """version = 1
[process.web]
run = "exec python3 server.py"
http = true
[process.worker]
run = "echo \\"$HOME 100%\\" > $DATA_DIR/worker; exec sleep infinity"
[health]
path = "/health"
timeout = 5
[task.clean]
run = "date > $DATA_DIR/cleaned"
schedule = "daily"
"""
CREATE = ("create", "blog", "--repo", "/root/git/blog", "--domain", "blog.test")


def shell(command):
    return subprocess.run(command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout.strip()


def tool(*arguments, code=0, kill=None):
    command = [TOOL] if kill is None else [sys.executable, "-c", KILLER, str(kill)]
    result = subprocess.run([*command, *arguments], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if kill is None:
        assert result.returncode == code, f"{arguments}: exit {result.returncode}, expected {code}\n{result.stdout}"
    elif result.returncode != -signal.SIGKILL:
        assert result.returncode == 0, f"{arguments}: {result.stdout}"
        return None
    return result.stdout


def settled(*arguments):
    """Repeating a command must succeed and change nothing."""
    before = machine(times=True)
    output = tool(*arguments)
    assert "nothing" in output and "done" not in output, f"{arguments} changed something again:\n{output}"
    after = machine(times=True)
    different = "\n".join(sorted(set(before.splitlines()) ^ set(after.splitlines())))
    assert after == before, f"{arguments} touched the machine again:\n{different}"


def commit(app="blog", manifest=MANIFEST, **files):
    """Publish a new version in the git repository of an app."""
    repo = Path(f"/root/git/{app}")
    if not repo.exists():
        shell(f"git init -q -b main {repo}")
    files = {"rak.toml": manifest, "server.py": SERVER, "index.html": "static page", **files}
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink(missing_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    # Fixed dates give the same commit names in each run.
    shell(f"cd {repo} && git add -A && GIT_AUTHOR_DATE='2026-01-01T00:00Z' GIT_COMMITTER_DATE='2026-01-01T00:00Z' "
          "git -c user.name=t -c user.email=t@t commit -q --allow-empty -m version")
    return shell(f"git -C {repo} rev-parse HEAD")[:12]


def release(app="blog", manifest=MANIFEST, **files):
    name = commit(app, manifest, **files)
    tool("deploy", app, "--ref", "main")
    return name


def tag(name, app="blog", **files):
    """Publish a new version with its tag."""
    commit(app, **files)
    return shell(f"git -C /root/git/{app} tag {name}; git -C /root/git/{app} rev-parse {name}^{{commit}}")[:12]


def get(path="/", app="blog", scheme="https", tries=30):
    for _ in range(tries):
        output = shell(f"curl -sk -w '|%{{http_code}}' --resolve {app}.test:443:127.0.0.1 "
                       f"--resolve {app}.test:80:127.0.0.1 '{scheme}://{app}.test{path}'")
        if not output.endswith(("|502", "|000")):
            break
        time.sleep(0.1)
    return output


def serves(expected, **options):
    """nginx reloads in the background: its previous workers may still answer for a moment."""
    for _ in range(30):
        found = get(**options)
        if expected in found:
            return True
        time.sleep(0.1)
    print(f"expected {expected!r}, got {found!r}")
    return False


def machine(times=False):
    """Everything the tool manages, as a comparable text."""
    lines = []
    for root in ("/etc/rak", "/etc/systemd/system", "/etc/nginx", "/var/lib/rak", "/srv", "/etc/letsencrypt"):
        for path in sorted(Path(root).rglob("*")):
            if path.name in ("worker", "cleaned") or {"repo.git", "tool"} & set(path.parts):
                continue
            info = path.lstat()
            line = f"{path} {info.st_uid} {info.st_mode:o}"
            if times and not path.is_dir():
                line += f" {info.st_mtime_ns}"
            if path.is_file() and "rak" in str(path) or path.name.startswith("app-") and path.is_file():
                # The revision depends on the date of the secrets file.
                line += " " + "".join(part for part in path.read_text().splitlines(True) if "ExecStartPre" not in part)
            if path.name not in ("nginx-loaded", "build.log") or times:
                lines.append(line)
    lines.append(shell("getent passwd | grep app- | cut -d: -f1,6,7"))
    lines.append(shell("systemctl list-units --all --plain --no-legend 'app-*' 'rak-*' | awk '{print $1, $3}' | sort"))
    if times:
        lines.append(shell("systemctl show -p MainPID,InvocationID 'app-*'"))
    return "\n".join(lines)


def leftovers(app="blog"):
    """What an app leaves outside the archives. Must be empty once it is removed."""
    return shell(f"ls -d /var/log/nginx/{app}.* /run/systemd/system/rak-build-{app}.* /run/rak/update-{app} "
                 f"/run/rak/units/app-{app}-* 2>/dev/null; systemctl list-units --all --plain --no-legend "
                 f"'rak-build-{app}.*' 'app-{app}-*'")


def reset():
    tool("remove", "blog", "--purge", "--yes")
    assert not leftovers(), leftovers()
    shell("rm -rf /root/git")


def deployed():
    commit()
    tool(*CREATE)
    tool("deploy", "blog", "--ref", "main")


# Scenarios ---------------------------------------------------------------------


def lifecycle():
    tool(*CREATE)
    settled(*CREATE)
    assert serves("|503"), "an app without a release must answer 503"
    release()
    settled("apply")
    settled("start", "blog")
    tool("status")
    assert serves("hello|200")
    assert "|301" in get(scheme="http")
    assert Path("/srv/apps/blog/data/worker").read_text() == "/srv/apps/blog/data 100%\n"
    shell("systemctl start app-blog-clean.service")
    assert Path("/srv/apps/blog/data/cleaned").exists()

    # Only what changed is restarted, and new secrets restart the processes.
    unit = Path("/etc/systemd/system/app-blog-web.service")
    before = shell("systemctl show -P InvocationID app-blog-worker")
    unit.write_text(unit.read_text().replace("RestartSec=5", "RestartSec=6"))
    shell("systemctl daemon-reload; systemctl restart app-blog-web")
    assert "restart" in tool("plan") or "write app-blog-web" in tool("plan")
    tool("apply")
    assert "RestartSec=5" in unit.read_text()
    assert before == shell("systemctl show -P InvocationID app-blog-worker"), "unrelated process restarted"
    Path("/etc/rak/apps/blog.env").write_text("MESSAGE='new secret'\n")
    tool("apply")
    assert serves("new secret|200")
    settled("apply")

    # A crash of the app is repaired by systemd and is not a difference.
    shell("systemctl kill -s KILL app-blog-web; sleep 7")
    assert serves("new secret|200")
    settled("apply")

    tool("stop", "blog")
    settled("stop", "blog")
    assert serves("|503")
    assert shell("systemctl is-enabled app-blog-web app-blog-worker app-blog-clean.timer") == "disabled\n" * 2 + "disabled"
    assert shell("systemctl is-active app-blog-web app-blog-worker app-blog-clean.timer") == "inactive\n" * 2 + "inactive"
    tool("start", "blog")
    assert serves("new secret|200")

    # Manual changes are found and corrected.
    shell("systemctl stop app-blog-worker; chmod 644 /etc/rak/apps/blog.env; echo '#' >> /etc/nginx/sites-enabled/rak-blog.conf")
    assert "4 differences" in tool("status", code=1) or "3 differences" in tool("status", code=1)
    tool("apply")
    settled("apply")

    # A process that keeps failing is given up, reported, and can be started again.
    shell("for i in $(seq 15); do systemctl restart app-blog-worker; done")
    assert shell("systemctl is-active app-blog-worker") == "failed"
    assert "start app-blog-worker" in tool("status", code=1)
    tool("apply")
    settled("apply")

    # Units that are no longer declared disappear.
    release(manifest=MANIFEST[:MANIFEST.index("[process.worker]")])
    assert not shell("ls /etc/systemd/system | grep -E 'app-blog-(worker|clean)'")
    settled("apply")

    # A new domain replaces the certificate.
    tool("set", "blog", "domain=blog2.test")
    assert shell("ls /etc/letsencrypt/live") == "blog2.test"
    settled("apply")

    Path("/srv/apps/blog/data/kept").write_text("precious")
    tool("remove", "blog", "--yes")
    settled("remove", "blog", "--yes")
    left = shell("ls -A /srv/apps /etc/rak/apps /etc/letsencrypt/live; ls /etc/systemd/system /etc/nginx/sites-enabled | grep blog; id app-blog")
    assert "no such user" in left and left.count("blog") == 1, left
    assert shell("cat /srv/removed/blog-*/data/kept") == "precious"
    assert shell("cat /srv/removed/blog-*/env") == "MESSAGE='new secret'"
    assert shell("find /srv/removed ! -user root") == ""


def refusals():
    """Invalid or conflicting requests are refused before any change."""
    Path("/etc/nginx/sites-enabled/other").write_text(
        "server { listen 80; server_name other.test; location / { proxy_pass http://127.0.0.1:3000; } }\n")
    empty = machine(times=True)
    base = ("--repo", "https://example.com/x.git")
    for arguments in (
        ("create", "../x", *base, "--domain", "x.test"),
        ("create", "rak", *base, "--domain", "x.test"),
        ("create", "Blog", *base, "--domain", "x.test"),
        ("create", "x", *base, "--domain", "x.test; evil"),
        ("create", "x", *base, "--domain", "other.test"),
        ("create", "x", *base, "--domain", "x.test", "--port", "3000"),
        ("create", "x", *base, "--domain", "x.test", "--port", "80"),
        ("create", "x", *base, "--domain", "x.test", "--memory", "lots"),
        ("create", "x", "--repo", "https://user:secret@example.com/x.git", "--domain", "x.test"),
        ("create", "x", "--repo", "--upload-pack=evil", "--domain", "x.test"),
        ("start", "x"), ("apply", "x"), ("set", "x", "port=4000"),
    ):
        tool(*arguments, code=2 if "--repo" in arguments and "--upload-pack=evil" in arguments else 1)
    assert machine(times=True) == empty

    deployed()
    assert "port = 3001" in Path("/etc/rak/apps/blog.toml").read_text(), "a port owned by another site was given"
    tool("stop", "blog")
    tool("create", "two", *base, "--domain", "two.test")
    assert "port = 3002" in Path("/etc/rak/apps/two.toml").read_text(), "the port of a stopped app was given"
    tool("start", "blog")
    tool("create", "blog", *base, "--domain", "blog.test", code=1)
    tool("set", "blog", "domain=two.test", code=1)
    tool("set", "blog", "state=removed", code=1)
    tool("status")

    # A bad manifest changes nothing.
    good = machine(times=True)
    for bad in ("version = 9", "nonsense", 'version = 1\n[process.web]\nrun = "a\\nb"', "version = 1",
                'version = 1\n[process."a-b"]\nrun = "x"', 'version = 1\n[static]\nroot = "../.."',
                'version = 1\n[task.x]\nrun = "x"\nschedule = "sometimes"', None,
                'version = 1\n[process.a]\nrun = "x"\nuser = "root"',
                'version = 1\n[process.a]\nrun = "x"\n[health]\npath = "/"',
                *(f'version = 1\npersist = {paths}\n[process.a]\nrun = "x"' for paths in (
                    '["../x"]', '["/etc"]', '["a", "a/b"]', '["a", "a"]', '[".git"]', '"a"', '["a//b"]'))):
        commit(manifest=bad)
        tool("deploy", "blog", "--ref", "main", code=1)
    assert machine(times=True) == good
    commit()

    # A file that belongs to someone else is never overwritten.
    foreign = Path("/etc/systemd/system/app-blog-extra.service")
    foreign.write_text("[Service]\nExecStart=/bin/true\n")
    commit(manifest=MANIFEST + '[process.extra]\nrun = "sleep infinity"\n')
    tool("deploy", "blog", "--ref", "main", code=1)
    assert foreign.read_text().startswith("[Service]")
    assert serves("hello|200")
    tool("status")
    foreign.unlink()
    tool("deploy", "blog", "--ref", "main")

    # An nginx failure restores the previous file, and the other app keeps working.
    broken = Path("/etc/nginx/sites-enabled/broken")
    broken.write_text("nonsense;\n")
    site = Path("/etc/nginx/sites-enabled/rak-blog.conf")
    before = site.read_text()
    tool("set", "blog", "domain=new.test", code=1)
    assert site.read_text() == before and get() == "hello|200"
    broken.unlink()
    tool("apply", "blog")
    tool("set", "blog", "domain=blog.test")

    # A refused certificate is an error, not a success. Nothing is asked again when it cannot help.
    def attempts():
        return shell("grep -c 'certonly.*three.test' /var/log/fake-certbot.log")
    Path("/var/lib/certbot-fails").write_text("Certbot failed to authenticate some domains")
    assert "run: rak apply three" in tool("create", "three", *base, "--domain", "three.test", code=1)
    assert attempts() == "1"
    Path("/var/lib/certbot-fails").write_text("simulated 404")
    tool("apply", "three", code=1)
    assert attempts() == "3", "another problem deserves one more attempt, not more"
    tool("status", "three", code=1)
    assert serves("|503", app="three", scheme="http")
    Path("/var/lib/certbot-fails").unlink()
    Path("/var/lib/certbot-fails-once").touch()
    tool("apply")
    assert attempts() == "5"
    tool("status")

    # Two commands never run together.
    holder = subprocess.Popen(["flock", "/run/rak/engine.lock", "sleep", "3"])
    time.sleep(0.5)
    assert "another" in tool("stop", "blog", code=1)
    holder.wait()


def isolation():
    # The administrator's own account has the same name as the tool.
    shell("useradd -m rak; echo mine > /home/rak/file; chmod 755 /home/rak")
    deployed()
    tool("create", "my-app", "--repo", "/root/git/my-app", "--domain", "my-app.test", "--memory", "100M")
    release("my-app", MANIFEST)
    tool("create", "my", "--repo", "/root/git/my", "--domain", "my.test", "--memory", "64M")
    release("my", 'version = 1\n[static]\nroot = "."\n', **{".hidden": "secret"})
    settled("apply")
    Path("/srv/apps/my-app/data/private").write_text("x")
    denied = ("PermissionError|200", "FileNotFoundError|200")
    assert get("/read/srv/apps") == "['blog']|200", get("/read/srv/apps")
    for path in ("/read/srv/apps/my-app/data/private", "/read/etc/rak/apps", "/read/root", "/read/etc/shadow"):
        assert get(path) in denied, f"{path}: {get(path)}"
    for path in ("/write/srv/apps/blog/releases/x", "/write/etc/x", "/write/var/lib/rak/x", "/write/srv/x"):
        assert get(path) in ("OSError|200", *denied), f"{path}: {get(path)}"
    assert get("/write/srv/apps/blog/data/x") == "written|200"
    Path("/tmp/outside").touch()
    assert "outside" not in get("/read/tmp")
    # Limits apply to the app they name, not to the one whose name starts the same.
    limit = shell("systemctl show -P MemoryMax rak-my_app.slice rak-my.slice").split()
    assert limit == [str(100 << 20), str(64 << 20)], limit
    assert "app-my_app" not in shell("systemctl show -P Slice app-my-app-web") and \
        shell("systemctl show -P Slice app-my-app-web") == "rak-my_app.slice"
    tool("set", "my-app", "memory=120M")
    group = shell("systemctl show -P ControlGroup rak-my_app.slice")
    real = shell(f"cat /sys/fs/cgroup/memory{group}/memory.limit_in_bytes /sys/fs/cgroup{group}/memory.max 2>/dev/null")
    assert real == str(120 << 20), f"limit really applied: {real!r}"
    assert shell("systemctl show -P MemorySwapMax rak-my_app.slice") == "0", "swap would extend the limit"
    # Static sites
    assert serves("static page|200", app="my")
    assert "|404" in get("/.hidden", app="my")
    os.symlink("/etc/passwd", "/root/git/my/leak")
    commit("my", 'version = 1\n[static]\nroot = "."\n')
    assert "links outside" in tool("deploy", "my", "--ref", "main", code=1)
    tool("status")
    # "remove my" leaves "my-app" alone.
    tool("remove", "my", "--purge", "--yes")
    tool("status")
    assert serves("hello|200", app="my-app")
    assert get("/read/home/rak/file") in denied
    tool("remove", "my-app", "--purge", "--yes")
    assert shell("stat -c %U /home/rak; cat /home/rak/file; id -un rak") == "rak\nmine\nrak"


def before_reboot():
    deployed()
    tool("create", "off", "--repo", "/root/git/off", "--domain", "off.test")
    release("off")
    tool("stop", "off")


def after_reboot():
    tool("status")
    settled("apply")
    assert serves("hello|200")
    assert shell("systemctl is-active app-off-web") == "inactive"


BUILD = MANIFEST + """
[build]
run = "sh build.sh"
"""


def deployment():
    """Build, switch, refuse a bad release, go back."""
    commit(manifest='persist = ["data", "var/files"]\n' + BUILD, version="1", **{
        "data/.gitkeep": "",
        "build.sh": "set -e; id -un; ls /srv/apps/blog /srv/apps/blog/data /etc/rak 2>&1 || true; env; echo built > built\n"
                    "ln -s /etc/shadow link; cp /bin/true tool; chmod 4777 tool || chmod 777 tool; touch private; chmod 600 private\n"})
    tool(*CREATE)
    Path("/etc/rak/apps/blog.env").write_text("SECRET_KEY=hunter2\n")
    tool("apply")
    first = tool("deploy", "blog", "--ref", "main").split()[-2]
    again = machine(times=True)
    assert "already deployed" in tool("deploy", "blog", "--ref", "main")
    assert machine(times=True) == again
    settled("apply")
    log = Path("/var/lib/rak/apps/blog/build.log").read_text()
    assert "app-blog" in log and "hunter2" not in log and "PermissionError" not in log, log
    assert log.count("denied") + log.count("cannot access") == 2, f"the build saw the data or the settings:\n{log}"
    home = Path("/srv/apps/blog/releases") / first
    assert get("/version") == "1|200"
    assert shell(f"stat -c '%U %a' {home}/tool {home}/private {home}/server.py") == "root 755\nroot 644\nroot 644"
    assert shell("stat -c %a /etc/shadow") != "644"

    # Data written in the code directory survives the next releases.
    assert get(f"/write{home}/data/base") == "written|200", get(f"/write{home}/data/base")
    assert get(f"/write{home}/var/files/one") == "written|200"
    assert get(f"/write{home}/version") == "OSError|200"
    second = release(manifest='persist = ["data", "var/files"]\n' + BUILD, version="2")
    assert serves("2|200", path="/version")
    assert get(f"/read/srv/apps/blog/releases/{second}/data/base") == "x|200"

    # Identical files are stored once, and stay when the other release goes.
    assert os.stat(home / "server.py").st_ino == os.stat(f"/srv/apps/blog/releases/{second}/server.py").st_ino
    assert os.stat(home / "tool").st_ino == os.stat(f"/srv/apps/blog/releases/{second}/tool").st_ino
    assert os.stat(home / "version").st_ino != os.stat(f"/srv/apps/blog/releases/{second}/version").st_ino

    # Refused releases leave the running one alone, or put it back.
    process = shell("systemctl show -P MainPID app-blog-web")
    commit(version="3", **{"build.sh": "echo something went wrong; exit 3"})
    commit(manifest=BUILD, version="3", **{"build.sh": "echo something went wrong; exit 3"})
    assert "something went wrong" in tool("deploy", "blog", "--ref", "main", code=1)
    commit(manifest=BUILD, **{"build.sh": "python3 -c 'x = bytearray(400 << 20)'"})
    tool("set", "blog", "build_memory=64M")
    assert "build_memory" in tool("deploy", "blog", "--ref", "main", code=1)
    commit(manifest='persist = ["data"]\n' + MANIFEST, **{"data/seed": "x"})
    assert "must not contain" in tool("deploy", "blog", "--ref", "main", code=1)
    shell("rm /root/git/blog/data/seed")
    assert process == shell("systemctl show -P MainPID app-blog-web"), "a failed build restarted the app"
    for broken in (dict(broken="yes"), dict(broken=None, **{"server.py": "import nothing"}),
                   dict(manifest=MANIFEST.replace("exec sleep infinity", "sleep 1; exit 1"))):
        commit(**broken)
        output = tool("deploy", "blog", "--ref", "main", code=1)
        assert "refused" in output, output
        assert "import nothing" not in broken.get("server.py", "") or "No module named 'nothing'" in output, output
        assert serves("2|200", path="/version")
        tool("status")
        settled("apply")
    assert get(f"/read/srv/apps/blog/releases/{second}/data/base") == "x|200"

    # An interrupted build stops, whatever interrupted it.
    shell("rm -f /root/git/blog/broken")
    commit(manifest=BUILD, version="3", **{"build.sh": "sleep 60", "server.py": SERVER})
    for interruption in (signal.SIGINT, signal.SIGKILL):
        command = subprocess.Popen([TOOL, "deploy", "blog", "--ref", "main"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            time.sleep(0.1)
            if shell("systemctl is-active rak-build-blog") == "activating":
                break
        assert "another rak command" in tool("status", code=1)
        command.send_signal(interruption)
        command.wait()
        if interruption == signal.SIGINT:
            assert shell("systemctl is-active rak-build-blog") != "activating"
        tool("apply")
        assert shell("systemctl is-active rak-build-blog") != "activating"
        settled("apply")
        assert serves("2|200", path="/version")

    # Going back, and forward again.
    third = release(version="4", broken=None)
    fourth = release(version="5")
    assert sorted(os.listdir("/srv/apps/blog/releases")) == sorted([third, fourth]), "two releases must be kept"
    tool("rollback", "blog")
    assert serves("4|200", path="/version")
    settled("apply")
    tool("rollback", "blog")
    assert serves("5|200", path="/version")
    tool("deploy", "blog", "--ref", third)
    assert serves("4|200", path="/version")
    tool("deploy", "blog", "--ref", "nowhere", code=1)

    # A stopped app stays stopped, and its new release is checked when it starts.
    tool("stop", "blog")
    release(version="6", broken="yes")
    tool("status")
    assert "refused" in tool("start", "blog", code=1)
    assert serves("4|200", path="/version")
    tool("status")

    key = tool("key", "blog")
    assert key.startswith("ssh-ed25519 ") and key == tool("key", "blog")
    assert shell("stat -c '%U %a' /etc/rak/apps/blog.key") == "root 600"
    tool("remove", "blog", "--yes")
    assert shell("cat /srv/removed/blog-*/data/data/base") == "x"
    assert not Path("/etc/rak/apps/blog.key").exists()


def without_timer():
    """Only the command under test may update: the timer still runs, but its service does nothing."""
    shell("mkdir -p /run/systemd/system/rak-update.service.d; "
          "printf '[Unit]\\nConditionPathExists=/nowhere\\n' > /run/systemd/system/rak-update.service.d/off.conf")


def update(code=0):
    return tool("update", code=code)


def versions():
    """Deploy the highest version of the branch, whatever the order of the tags."""
    commit(version="0")
    tool(*CREATE)
    assert "--ref main" in tool("deploy", "blog", code=1), "without a tag, the way out must be given"
    tag("v1.9.0", version="1.9")
    ten = tag("1.10.0", version="1.10")
    tag("v1.2.0", version="1.2")
    for other in ("v2.0.0-rc.1", "v2", "v01.20.0", "release-3.0.0", "v3.0.0.0"):
        tag(other, version=other)
    assert "nothing" in tool("plan")
    assert f"1.10.0 ({ten}) deployed" in tool("deploy", "blog")
    assert serves("1.10|200", path="/version")
    assert f"release 1.10.0 ({ten})" in tool("status")
    assert "already deployed" in tool("deploy", "blog")
    # A pre-release or a branch is deployed only when named.
    assert "v2.0.0-rc.1 (" in tool("deploy", "blog", "--ref", "v2.0.0-rc.1")
    tool("deploy", "blog")
    main = tool("deploy", "blog", "--ref", "main").split()[-2]
    assert "more recent than 1.10.0" in tool("deploy", "blog", code=1), "going back must be explicit"
    assert "back to 1.10.0" in tool("rollback", "blog")
    tool("deploy", "blog", "--ref", "main")
    # An annotated tag on the commit in service gives it a name, without a restart.
    process = shell("systemctl show -P MainPID app-blog-web")
    shell("cd /root/git/blog && git -c user.name=t -c user.email=t@t tag -a v2.0.0 -m two main")
    assert f"v2.0.0 ({main}) is already deployed" in tool("deploy", "blog")
    assert f"v2.0.0 ({main})" in tool("status")
    assert process == shell("systemctl show -P MainPID app-blog-web")
    settled("apply")


def auto_update():
    """New versions are deployed. After a refusal or a rollback, only a higher one is."""
    without_timer()
    deployed()
    tool("create", "two", "--repo", "/root/git/two", "--domain", "two.test", "--auto-update")
    tag("v1.0.0", app="two")
    assert "nothing" in update(), "the first deployment must be manual"
    tag("v1.0.0", version="1")
    assert "nothing" in update(), "an app that did not ask for updates was updated"
    assert shell("systemctl is-enabled rak-update.timer; systemctl is-active rak-update.timer") == "enabled\nactive"
    tool("remove", "two", "--purge", "--yes")
    assert not shell("ls /etc/systemd/system | grep rak-update")
    tool("set", "blog", "auto_update=true")
    settled("apply")
    update()
    assert serves("1|200", path="/version")

    commit(version="untagged")
    settled("update")
    tag("v1.2.0", version="1.2")
    assert "v1.2.0" in update()
    assert serves("1.2|200", path="/version")
    settled("update")
    settled("apply")
    # Lower versions, pre-releases and moved tags change nothing.
    tag("v1.1.9", version="1.1.9")
    tag("v2.0.0-rc.1", version="rc")
    shell("git -C /root/git/blog tag -f v1.2.0 main")
    settled("update")
    assert "release v1.2.0 (" in tool("status") and "above v1.2.0" in tool("status")

    # A tag outside the branch waits until it is merged.
    shell("git -C /root/git/blog checkout -q -b feature")
    tag("v1.3.0", version="1.3")
    shell("git -C /root/git/blog checkout -q main")
    update()
    settled("update")
    assert serves("1.2|200", path="/version")
    assert "v1.3.0 is ignored: it is not on main" in tool("status")
    shell("git -C /root/git/blog merge -q --ff-only feature")
    update()
    assert serves("1.3|200", path="/version")
    assert "ignored" not in tool("status")

    tag("v1.4.0", version="1.4", broken="yes")
    assert "refused" in update(code=1)
    assert serves("1.3|200", path="/version")
    settled("update")
    assert "last deployment failed: v1.4.0" in tool("status") and "release v1.3.0" in tool("status")
    tag("v1.4.1", manifest="nonsense", broken=None)
    update(code=1)
    settled("update")
    # Several versions at once: only the highest is deployed.
    tag("v1.5.0", version="1.5")
    tag("v1.6.0", version="1.6")
    assert "v1.5.0" not in update()
    assert serves("1.6|200", path="/version")
    assert "failed" not in tool("status")

    assert "back to v1.3.0" in tool("rollback", "blog")
    settled("update")
    assert serves("1.3|200", path="/version")
    assert "above v1.6.0" in tool("status")
    tag("v1.5.9", version="1.5.9")
    settled("update")
    # A higher version may be an older commit: the tag decides.
    shell("git -C /root/git/blog tag v1.7.0 v1.5.0")
    update()
    assert serves("1.5|200", path="/version")
    tool("deploy", "blog", "--ref", "v1.3.0")
    settled("update")
    assert serves("1.3|200", path="/version")

    # An unreachable repository is reported, then forgotten.
    shell("mv /root/git/blog /root/git/away")
    update(code=1)
    assert "search for updates failed" in tool("status")
    shell("mv /root/git/away /root/git/blog")
    update()
    assert "failed" not in tool("status")

    tool("stop", "blog")
    tag("v1.8.0", version="1.8")
    assert "nothing" in update()
    holder = subprocess.Popen(["flock", "/run/rak/engine.lock", "sleep", "2"])
    time.sleep(0.5)
    Path("/etc/rak/apps/blog.toml").write_text(Path("/etc/rak/apps/blog.toml").read_text().replace("stopped", "running"))
    assert "next pass" in tool("update")
    holder.wait()
    tool("start", "blog")
    update()
    assert serves("1.8|200", path="/version")


def first_tags():
    """Automatic updates start from what is deployed, not from the tags that it already contains."""
    without_timer()
    tag("v0.9.0", version="0.9")
    tool(*CREATE, "--auto-update")
    current = release(version="now")
    # State written by the version of rak that followed every commit.
    state = Path("/var/lib/rak/apps/blog")
    (state / "release.json").write_text(f'{{"current": "{current}", "previous": "", "trial": false, "older": ""}}\n')
    (state / "attempt.json").write_text('{"commit": "abc", "error": ""}\n')
    (state / "followed.json").unlink(missing_ok=True)
    shell(f"git --git-dir {state}/repo.git tag -d v0.9.0")
    settled("apply")
    update()
    assert serves("now|200", path="/version"), "an older version replaced the current release"
    process = shell("systemctl show -P MainPID app-blog-web")
    shell("git -C /root/git/blog tag v1.0.0 main")
    update()
    assert f"release v1.0.0 ({current})" in tool("status")
    assert process == shell("systemctl show -P MainPID app-blog-web")
    settled("update")
    tag("v1.0.1", version="next")
    update()
    assert serves("next|200", path="/version")
    settled("update")


def update_timer():
    """The real timer, without help."""
    deployed()
    tool("set", "blog", "auto_update=true")
    tag("v7.0.0", version="7")
    for _ in range(200):
        if get("/version") == "7|200":
            break
        time.sleep(1)
    assert serves("7|200", path="/version"), shell("systemctl list-timers --all; journalctl -u rak-update -n 20")
    # The app answers before the update has finished checking it.
    shell("while systemctl is-active rak-update | grep -q activating; do sleep 0.2; done")
    settled("apply")
    # Stopping the updates also stops the build in progress, and it is tried again later.
    tag("v8.0.0", manifest=BUILD, version="8", **{"build.sh": "sleep 60"})
    shell("systemctl start --no-block rak-update")
    for _ in range(50):
        time.sleep(0.1)
        if shell("systemctl is-active rak-build-blog") == "activating":
            break
    else:
        raise AssertionError("no build: " + shell("journalctl -u rak-update -n 20"))
    shell("systemctl stop rak-update")
    assert shell("systemctl is-active rak-build-blog") != "activating"
    tool("set", "blog", "auto_update=false")
    assert not shell("ls /etc/systemd/system | grep rak-update")
    assert serves("7|200", path="/version")
    settled("apply")


def refused_then_rollback():
    """A refused release takes nothing away: the two releases before it stay."""
    commit(version="1")
    tool(*CREATE)
    first = tool("deploy", "blog", "--ref", "main").split()[-2]
    second = release(version="2")
    commit(version="3", broken="yes")
    output = tool("deploy", "blog", "--ref", "main", code=1)
    assert "refused" in output and f"delete the release {first}" not in output, output
    assert sorted(os.listdir("/srv/apps/blog/releases")) == sorted([first, second])
    settled("apply")
    tool("rollback", "blog")
    assert serves("1|200", path="/version")
    settled("apply")
    # Also when the refused release is the one of a rollback.
    tool("stop", "blog")
    fourth = release(version="4", broken=None)
    release(version="5", broken="yes")
    tool("start", "blog", code=1)
    assert serves("1|200", path="/version"), "a release that was never checked is no fallback"
    release(version="6", broken=None)
    assert fourth not in os.listdir("/srv/apps/blog/releases")
    assert len(os.listdir("/srv/apps/blog/releases")) == 2

    # Nothing stays after a failed build and a removal, not even rotated logs.
    commit(manifest=BUILD, **{"build.sh": "exit 1"})
    tool("deploy", "blog", "--ref", "main", code=1)
    assert "rak-build" not in shell("systemctl list-units --all --failed")
    get()
    shell("cp /var/log/nginx/blog.access.log /var/log/nginx/blog.access.log.1; touch /var/log/nginx/blogger.access.log")
    tool("remove", "blog", "--yes")
    assert not leftovers(), leftovers()
    assert Path("/var/log/nginx/blogger.access.log").exists()


def existing_data():
    """The procedure of the README, from the data of another installation."""
    shell("mkdir -p /old/data/var/files; echo base > /old/data/base; echo wal > /old/data/base-wal; "
          "echo one > /old/data/var/files/one; chmod -R go-rwx /old")
    commit(manifest='persist = ["var/files"]\n' + MANIFEST)
    tool(*CREATE)
    assert shell("stat -c '%U %a' /srv/apps/blog/data; ls -A /srv/apps/blog/data") == "app-blog 700"
    shell("cp -R /old/data/. /srv/apps/blog/data/; chown -R app-blog:app-blog /srv/apps/blog/data")
    settled("apply")
    name = tool("deploy", "blog", "--ref", "main").split()[-2]
    data, code = "/srv/apps/blog/data", f"/srv/apps/blog/releases/{name}"
    assert get(f"/read{data}/base") == "base\n|200" and get(f"/read{data}/base-wal") == "wal\n|200"
    assert get(f"/read{code}/var/files/one") == "one\n|200"
    assert get(f"/write{data}/base") == "written|200" and get(f"/write{code}/var/files/one") == "written|200"


def uploads():
    deployed()
    shell("head -c 210000000 /dev/zero > /var/tmp/large")

    def send():
        return shell("curl -sk -o /dev/null -w '%{http_code}' --resolve blog.test:443:127.0.0.1 "
                     "--data-binary @/var/tmp/large https://blog.test/")
    assert send() == "413"
    tool("set", "blog", "max_upload=lots", code=1)
    tool("set", "blog", "max_upload=250M")
    settled("apply")
    time.sleep(1)
    assert send() == "200"


def run_command():
    """One command, with the same rights as the app."""
    tool(*CREATE)
    assert "no release" in tool("run", "blog", "--", "id", code=1)
    release()
    Path("/etc/rak/apps/blog.env").write_text("MESSAGE='a secret'\n")
    tool("apply")
    process = shell("systemctl show -P InvocationID app-blog-web")
    assert "no command" in tool("run", "blog", code=1)
    assert tool("run", "blog", "id", "-un") == "app-blog\n"
    assert tool("run", "blog", "--", "sh", "-c", 'echo "$MESSAGE $PORT $DATA_DIR"; ls /srv/apps') == \
        "a secret 3000 /srv/apps/blog/data\nblog\n"
    words = ["$HOME", "100%", "%n", 'a "b" c', "it's", "\\n", "${PORT}", "$$", "", "--pty"]
    assert tool("run", "blog", "--", "python3", "-c", "import sys; print(sys.argv[1:])", *words) == f"{words}\n"
    assert tool("run", "blog", "--", "cat", "rak.toml") == MANIFEST
    for forbidden in ("cat /etc/rak/apps/blog.env", "touch new", "touch /etc/x", "ls /root", "ls /var/lib/rak/apps/blog/repo.git/x"):
        assert subprocess.run([TOOL, "run", "blog", "--", *forbidden.split()], capture_output=True).returncode, forbidden
    tool("run", "blog", "--", "sh", "-c", "exit 7", code=7)
    tool("run", "blog", "--", "no-such-command", code=127)
    assert shell(f"echo input | {TOOL} run blog -- sh -c 'cat > $DATA_DIR/in'; stat -c %U /srv/apps/blog/data/in") == "app-blog"
    assert Path("/srv/apps/blog/data/in").read_text() == "input\n"
    assert "a terminal" in shell(f"script -qec \"{TOOL} run blog -- sh -c 'test -t 0 && echo a terminal'\" /dev/null")
    assert shell("systemctl show -P InvocationID app-blog-web") == process, "the app was restarted"
    settled("apply")

    # Nothing else happens in the meantime, and an interrupted command stops.
    for interruption in (signal.SIGINT, signal.SIGKILL):
        command = subprocess.Popen([TOOL, "run", "blog", "--", "sleep", "60"], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            time.sleep(0.1)
            if shell("systemctl is-active rak-run-blog") == "active":
                break
        assert shell("systemctl show -P Slice rak-run-blog") == "rak-blog.slice"
        assert "another rak command" in tool("stop", "blog", code=1)
        command.send_signal(interruption)
        command.wait()
        if interruption == signal.SIGINT:
            assert shell("systemctl is-active rak-run-blog") == "inactive"
        tool("run", "blog", "--", "true")
        settled("apply")

    tool("stop", "blog")
    assert tool("run", "blog", "--", "echo", "still works") == "still works\n"
    settled("apply")


def publish(name, change=lambda text: text, announced=None):
    """What the release workflow does, from the tool under test."""
    release = Path(f"/root/releases/download/{name}")
    release.mkdir(parents=True, exist_ok=True)
    (release / "rak").write_bytes(b"#!/usr/bin/python3 -I\n")
    with zipfile.ZipFile("/root/original") as source, zipfile.ZipFile(release / "rak", "a") as target:
        for item in source.namelist():
            text = source.read(item).decode()
            if item == "rak/__init__.py":
                text = text.replace('"dev"', f'"{announced or name}"')
            target.writestr(item, change(text))
    latest = Path("/root/releases/latest/download")
    latest.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256((release / "rak").read_bytes()).hexdigest()
    (latest / "rak.json").write_text(json.dumps({"version": name, "sha256": digest}))


def upgrade():
    """Replace the tool, refuse a bad file, go back, be interrupted."""
    def run(*arguments, code=0, kill=0):
        result = subprocess.run([sys.executable, "-c", KILLER, str(kill), "upgrade", *arguments],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        assert result.returncode == code, f"{arguments}: exit {result.returncode}\n{result.stdout}"
        return result.stdout

    def current():
        return shell(f"{TOOL} --version")
    shell(f"cp {TOOL} /root/original; chmod 755 {TOOL}")
    assert "cannot download" in run(code=1)
    assert "no earlier version" in run("--back", code=1)
    deployed()
    before = machine(times=True)
    publish("v1.0.0")
    assert "dev replaced by v1.0.0" in run() and current() == "v1.0.0"
    assert "last version" in run()
    assert shell(f"stat -c '%U %a' {TOOL}") == "root 755"
    settled("apply")

    # Nothing is replaced by a damaged file, one that does not start, lies, or does not know the apps.
    publish("v1.1.0")
    with open("/root/releases/download/v1.1.0/rak", "ab") as file:
        file.write(b"x")
    assert "damaged" in run(code=1)
    publish("v1.1.0", lambda text: "import nothing")
    assert "does not work" in run(code=1)
    publish("v1.1.0")
    broken = Path("/root/releases/download/v1.1.0/rak").read_bytes().partition(b"\n")[2]
    Path("/root/releases/download/v1.1.0/rak").write_bytes(broken)
    Path("/root/releases/latest/download/rak.json").write_text(
        json.dumps({"version": "v1.1.0", "sha256": hashlib.sha256(broken).hexdigest()}))
    assert "does not work" in run(code=1)
    publish("v1.1.0", announced="v9.0.0")
    assert "does not work" in run(code=1)
    publish("v1.1.0", lambda text: text.replace('    memory: str = "512M"\n', ""))
    assert "does not understand" in run(code=1)
    Path("/root/releases/latest/download/rak.json").write_text('{"version": "../x", "sha256": ""}')
    assert "not valid" in run(code=1)
    assert current() == "v1.0.0" and shell("ls /var/lib/rak/tool") == "rak-dev\nrak-v1.0.0"
    tool("apply")

    # The difference made by a new version is shown, not applied.
    publish("v1.10.0", lambda text: text.replace("{config.max_upload}", "99M"))
    output = run()
    assert "write /etc/nginx/sites-enabled/rak-blog.conf" in output and current() == "v1.10.0", (current(), output)
    assert "replaced by v1.0.0" in run("--back") and current() == "v1.0.0"
    settled("apply")
    assert "replaced by dev" in run("--back") and current() == "dev"
    publish("v1.0.0")
    run()
    publish("v0.9.0")
    assert "last version" in run() and current() == "v1.0.0"

    # At any moment, the tool in place works, and repeating the command completes it.
    publish("v2.0.0")
    for arguments, end in ((), "v2.0.0"), (("--back",), "v1.10.0"):
        saved = shell(f"{TOOL} --version")
        copy = Path(TOOL).read_bytes()
        for point in itertools.count(1):
            result = subprocess.run([sys.executable, "-c", KILLER, str(point), "upgrade", *arguments],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if result.returncode != -signal.SIGKILL:
                break
            assert current() == saved, result.stdout
        assert point > 2 and current() == end, (point, result.stdout)
        assert copy == Path(f"/var/lib/rak/tool/rak-{saved}").read_bytes()
    # Records written by a later version are still understood.
    state = Path("/var/lib/rak/apps/blog/release.json")
    state.write_text(json.dumps(json.loads(state.read_text()) | {"future": 1}))
    tool("apply")
    assert '"future"' in state.read_text()
    tool("status")
    tool("rollback", "blog", code=1)
    assert before.count("app-blog-web") == machine(times=True).count("app-blog-web")


def small_disk():
    """No build when the disk could fill up."""
    shell("mkdir -p /srv; mount -t tmpfs -o size=800M tmpfs /srv")
    commit()
    tool(*CREATE)
    assert "not enough disk space" in tool("deploy", "blog", "--ref", "main", code=1)
    tool("status")
    shell("mount -o remount,size=1200M /srv")
    tool("deploy", "blog", "--ref", "main")
    assert serves("hello|200")


def first_deployment_fails():
    commit(broken="yes")
    tool(*CREATE)
    tool("deploy", "blog", "--ref", "main", code=1)
    assert serves("|503")
    tool("status")
    release(broken=None)
    assert serves("hello|200")


def interrupt(name, prepare, command, finish):
    """Kill the command before each of its changes, then check that repeating it completes the work."""
    # "2/3" runs every third interruption, from the second one.
    first, step = map(int, sys.argv[2].split("/")) if len(sys.argv) > 2 else (1, 1)
    prepare()
    tool(*command)
    finish()
    expected = machine()
    count = 0
    for point in itertools.count(first, step):
        reset()
        prepare()
        killed = tool(*command, kill=point)
        if killed is None:
            break
        count += 1
        where = killed.splitlines()[-1]
        try:
            tool(*command)
            finish()
            found = machine()
            assert found == expected, "\n".join(sorted(set(found.splitlines()) ^ set(expected.splitlines())))
            if name != "remove":
                settled("apply", "blog")
        except AssertionError as error:
            raise AssertionError(f"{name}, {where}: {error}") from None
    assert count > 2, count
    print(f"  {name}: {count} interruptions")


def nothing():
    pass


def interrupt_create():
    interrupt("create", nothing, CREATE, nothing)


def interrupt_first():
    def prepare():
        commit(manifest='persist = ["files"]\n' + BUILD, **{"build.sh": "echo built > built"})
        tool(*CREATE)
    interrupt("first deployment", prepare, ("deploy", "blog", "--ref", "main"), lambda: get())


def prepare_deploy():
    commit(manifest='persist = ["files"]\n' + BUILD, version="1", **{"build.sh": "echo built > built"})
    tool(*CREATE)
    tool("deploy", "blog", "--ref", "main")
    Path("/srv/apps/blog/data/files/base").write_text("precious")
    commit(manifest='persist = ["files"]\n' + BUILD.replace("process.worker", "process.other"), version="2")


def interrupt_deploy():
    def finish():
        assert serves("2|200", path="/version")
        assert Path("/srv/apps/blog/data/files/base").read_text() == "precious"
    interrupt("deploy", prepare_deploy, ("deploy", "blog", "--ref", "main"), finish)


def interrupt_update():
    without_timer()

    def prepare():
        tag("v1.0.0", version="1")
        tool(*CREATE, "--auto-update")
        tool("deploy", "blog")
        tag("v2.0.0", version="2")
    interrupt("update", prepare, ("update",), lambda: get())


def interrupt_auto_on():
    without_timer()
    interrupt("auto_update on", deployed, ("set", "blog", "auto_update=true"), nothing)


def interrupt_auto_off():
    def prepare():
        deployed()
        tool("set", "blog", "auto_update=true")
    without_timer()
    interrupt("auto_update off", prepare, ("set", "blog", "auto_update=false"), nothing)


def interrupt_refused():
    """Killed at any point while refusing a release, the app ends on the previous one."""
    first, step = map(int, sys.argv[2].split("/"))
    count = 0
    for point in itertools.count(first, step):
        reset()
        prepare_deploy()
        tool("deploy", "blog", "--ref", "main")
        kept = os.listdir("/srv/apps/blog/releases")
        assert len(kept) == 2
        commit(manifest=BUILD.replace("process.worker", "process.other"), version="3", broken="yes")
        result = subprocess.run([sys.executable, "-c", KILLER, str(point), "deploy", "blog", "--ref", "main"],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if result.returncode != -signal.SIGKILL:
            assert result.returncode == 1, result.stdout
            break
        count += 1
        where = result.stdout.splitlines()[-1]
        # Fails if the new release is still on trial, succeeds if it was already put aside.
        subprocess.run([TOOL, "apply", "blog"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tool("status")
        settled("apply", "blog")
        assert serves("2|200", path="/version"), where
        assert sorted(os.listdir("/srv/apps/blog/releases")) == sorted(kept), where
        assert Path("/srv/apps/blog/data/files/base").read_text() == "precious"
    assert count > 2
    print(f"  refused: {count} interruptions")


def interrupt_stop():
    interrupt("stop", deployed, ("stop", "blog"), nothing)


def interrupt_domain():
    interrupt("domain", deployed, ("set", "blog", "domain=new.test"), nothing)


def interrupt_remove():
    interrupt("remove", deployed, ("remove", "blog", "--purge", "--yes"), nothing)


def interrupt_archive():
    def prepare():
        shell("rm -rf /srv/removed")
        deployed()

    def finish():
        # The archive is named after the time of the removal.
        shell("mv /srv/removed/blog-* /srv/removed/blog")
    interrupt("remove", prepare, ("remove", "blog", "--yes"), finish)


if __name__ == "__main__":
    start = time.time()
    try:
        globals()[sys.argv[1]]()
    except AssertionError as problem:
        traceback.print_exc()
        sys.exit(f"FAIL {sys.argv[1]}: {problem}")
    print(f"PASS {' '.join(sys.argv[1:])} ({time.time() - start:.0f} s)")
