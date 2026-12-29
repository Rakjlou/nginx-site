"""End-to-end scenarios. Runs as root inside the disposable machine only."""

import itertools
import os
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path

TOOL = "/usr/local/bin/rak"
# Runs the tool, and kills it right before its Nth change.
KILLER = f"""
import os, signal, sys
sys.path.insert(0, {TOOL!r})
from rak import cli, system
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
        else: body = os.environ.get("MESSAGE", "hello")
        self.send_response(200); self.end_headers(); self.wfile.write(body.encode())
    def log_message(self, *args): pass
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
'''
MANIFEST = """version = 1
[process.web]
run = "exec python3 server.py"
http = true
[process.worker]
run = "echo \\"$HOME 100%\\" > $DATA_DIR/worker; exec sleep infinity"
[task.clean]
run = "date > $DATA_DIR/cleaned"
schedule = "daily"
"""
CREATE = ("create", "blog", "--repo", "https://example.com/blog.git", "--domain", "blog.test")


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
    assert machine(times=True) == before, f"{arguments} touched the machine again"


def release(app="blog", manifest=MANIFEST):
    """Stand-in for a deployment, which is not part of the engine."""
    target = Path(f"/srv/apps/{app}/releases/one")
    target.mkdir(exist_ok=True)
    target.chmod(0o755)
    (target / "server.py").write_text(SERVER)
    (target / "index.html").write_text("static page")
    (target / ".git").mkdir(exist_ok=True)
    (target / ".git/config").write_text("secret")
    current = Path(f"/srv/apps/{app}/current")
    if not current.is_symlink():
        current.symlink_to("releases/one")
    Path(f"/var/lib/rak/apps/{app}/manifest.toml").write_text(manifest)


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
            if path.name in ("worker", "cleaned"):
                continue
            info = path.lstat()
            line = f"{path} {info.st_uid} {info.st_mode:o}"
            if times and not path.is_dir():
                line += f" {info.st_mtime_ns}"
            if path.is_file() and "rak" in str(path) or path.name.startswith("app-") and path.is_file():
                # The revision depends on the date of the secrets file.
                line += " " + "".join(part for part in path.read_text().splitlines(True) if "ExecStartPre" not in part)
            if path.name != "nginx-loaded" or times:
                lines.append(line)
    lines.append(shell("getent passwd | grep app- | cut -d: -f1,6,7"))
    lines.append(shell("systemctl list-units --all --plain --no-legend 'app-*' 'rak-*' | awk '{print $1, $3}' | sort"))
    if times:
        lines.append(shell("systemctl show -p MainPID,InvocationID 'app-*'"))
    return "\n".join(lines)


def reset():
    tool("remove", "blog", "--purge", "--yes")


def deployed():
    tool(*CREATE)
    release()
    tool("apply", "blog")


# Scenarios ---------------------------------------------------------------------


def lifecycle():
    tool(*CREATE)
    settled(*CREATE)
    assert serves("|503"), "an app without a release must answer 503"
    release()
    tool("status", code=1)
    tool("apply")
    settled("apply")
    settled("start", "blog")
    tool("status")
    assert serves("hello|200")
    assert "|301" in get(scheme="http")
    assert Path("/srv/apps/blog/data/worker").read_text() == "/srv/apps/blog/data 100%\n"
    shell("systemctl start app-blog-clean.service")
    assert Path("/srv/apps/blog/data/cleaned").exists()

    # Only what changed is restarted, and new secrets restart the processes.
    before = shell("systemctl show -P InvocationID app-blog-worker")
    release(manifest=MANIFEST.replace("exec python3", "exec  python3"))
    tool("apply")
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
    tool("apply")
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

    # A bad manifest or secrets file changes nothing.
    good = machine(times=True)
    manifest = Path("/var/lib/rak/apps/blog/manifest.toml")
    text, info = manifest.read_text(), manifest.stat()
    for bad in ("version = 9", "nonsense", 'version = 1\n[process.web]\nrun = "a\\nb"', "version = 1",
                'version = 1\n[process."a-b"]\nrun = "x"', 'version = 1\n[static]\nroot = "../.."',
                'version = 1\n[task.x]\nrun = "x"\nschedule = "sometimes"',
                'version = 1\n[process.a]\nrun = "x"\nuser = "root"'):
        manifest.write_text(bad)
        tool("apply", "blog", code=1)
    manifest.write_text(text)
    os.utime(manifest, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert machine(times=True) == good

    # A file that belongs to someone else is never overwritten.
    foreign = Path("/etc/systemd/system/app-blog-extra.service")
    foreign.write_text("[Service]\nExecStart=/bin/true\n")
    release(manifest=MANIFEST + '[process.extra]\nrun = "sleep infinity"\n')
    tool("apply", "blog", code=1)
    assert foreign.read_text().startswith("[Service]")
    foreign.unlink()
    tool("apply", "blog")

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

    # A refused certificate is an error, not a success, and is retried.
    Path("/var/lib/certbot-fails").touch()
    tool("create", "three", *base, "--domain", "three.test", code=1)
    tool("status", "three", code=1)
    assert serves("|503", app="three", scheme="http")
    Path("/var/lib/certbot-fails").unlink()
    tool("apply")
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
    tool("create", "my-app", "--repo", "https://example.com/x.git", "--domain", "my-app.test", "--memory", "100M")
    release("my-app", MANIFEST)
    tool("create", "my", "--repo", "https://example.com/x.git", "--domain", "my.test", "--memory", "64M")
    release("my", 'version = 1\n[static]\nroot = "."\n')
    tool("apply")
    settled("apply")
    Path("/srv/apps/my-app/data/private").write_text("x")
    denied = ("PermissionError|200", "FileNotFoundError|200")
    assert get("/read/srv/apps") == "['blog']|200", get("/read/srv/apps")
    for path in ("/read/srv/apps/my-app/data/private", "/read/etc/rak/apps", "/read/root", "/read/etc/shadow"):
        assert get(path) in denied, f"{path}: {get(path)}"
    for path in ("/write/srv/apps/blog/current/x", "/write/etc/x", "/write/var/lib/rak/x", "/write/srv/x"):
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
    # Static sites
    assert serves("static page|200", app="my")
    assert "|404" in get("/.git/config", app="my")
    os.symlink("/etc/passwd", "/srv/apps/my/releases/one/leak")
    os.lchown("/srv/apps/my/releases/one/leak", 65534, 65534)
    assert "root:" not in get("/leak", app="my")
    # "remove my" leaves "my-app" alone.
    tool("remove", "my", "--purge", "--yes")
    tool("status")
    assert serves("hello|200", app="my-app")
    assert get("/read/home/rak/file") in denied
    tool("remove", "my-app", "--purge", "--yes")
    assert shell("stat -c %U /home/rak; cat /home/rak/file; id -un rak") == "rak\nmine\nrak"


def before_reboot():
    deployed()
    tool("create", "off", "--repo", "https://example.com/x.git", "--domain", "off.test")
    release("off")
    tool("apply")
    tool("stop", "off")


def after_reboot():
    tool("status")
    settled("apply")
    assert serves("hello|200")
    assert shell("systemctl is-active app-off-web") == "inactive"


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


def interrupt_apply():
    def prepare():
        tool(*CREATE)
        release()
    interrupt("first apply", prepare, ("apply", "blog"), lambda: get())


def interrupt_update():
    def prepare():
        deployed()
        release(manifest=MANIFEST.replace("process.worker", "process.other").replace("exec python3", "exec  python3"))
    interrupt("update", prepare, ("apply", "blog"), lambda: get())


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
