#!/usr/bin/env bash
# Real accounts, permissions and nginx; fake systemd and certbot.
# Creates and deletes accounts under /home: run as root in a DISPOSABLE
# container only, never on a server.
set -euo pipefail
[[ $EUID -eq 0 && "${NGINX_SITE_DISPOSABLE:-}" == yes ]] || {
    echo "Run as root in a disposable container with NGINX_SITE_DISPOSABLE=yes"; exit 1;
}
SCRIPT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)/nginx-site
WORK=$(mktemp -d)
chmod 755 "$WORK"
cleanup() {
    [[ -f "$WORK/nginx.pid" ]] && kill "$(cat "$WORK/nginx.pid")"
    for name in nstest-static nstest-app nstest-old nstest-human; do
        if id "$name" >/dev/null 2>&1; then userdel "$name"; fi
        rm -rf "/home/$name"
        git config --system --fixed-value --unset-all safe.directory "$WORK/repos/$name/.git" || true
    done
    rm -rf -- "$WORK"
}
trap cleanup EXIT
mkdir -p "$WORK/bin" "$WORK/enabled" "$WORK/units" "$WORK/repos"
export WORK SCRIPT PATH="$WORK/bin:$PATH"
cat > "$WORK/nginx.conf" <<CONF
user www-data;
pid $WORK/nginx.pid;
error_log $WORK/error.log;
events {}
http { include $WORK/enabled/*; }
CONF
printf '#!/bin/bash\nexec /usr/sbin/nginx -c %s "$@"\n' "$WORK/nginx.conf" > "$WORK/bin/nginx"
printf '#!/bin/bash\nif [[ "$1" == show && "$3" == LoadState ]]; then echo not-found; fi\n' > "$WORK/bin/systemctl"
printf '#!/bin/bash\nexit 0\n' > "$WORK/bin/certbot"
chmod +x "$WORK/bin/"*
cat > "$WORK/run" <<'DRIVER'
set -euo pipefail
source "$SCRIPT"
MAIN_DOMAIN=example.test
SITES_ENABLED_DIR="$WORK/enabled" SYSTEMD_DIR="$WORK/units"
REGISTRY_DIR="$WORK/registry" LOCK_DIR="$WORK/lock"
main "$@"
DRIVER
ns() { bash "$WORK/run" "$@" > "$WORK/output" 2>&1; }
COUNT=0
ok() { local name="$1"; shift; "$@" || { echo "FAIL: $name"; cat "$WORK/output"; exit 1; }; COUNT=$((COUNT + 1)); echo "PASS: $name"; }
no() { local name="$1"; shift; if "$@" 2>/dev/null; then echo "FAIL: $name"; cat "$WORK/output"; exit 1; fi; COUNT=$((COUNT + 1)); echo "PASS: $name"; }
as() { sudo -u "$@"; }
http() { curl -s --noproxy '*' -o /dev/null -w '%{http_code}' -H "Host: $1.example.test" "http://127.0.0.1$2"; }
serves() { [[ "$(http "$1" "$2")" == "$3" ]] || { echo "$1$2: $(http "$1" "$2"), expected $3"; return 1; }; }

for name in nstest-static nstest-app nstest-old; do
    git init -q --initial-branch=main "$WORK/repos/$name"
    printf 'hello\n' > "$WORK/repos/$name/index.html"
    printf 'about\n' > "$WORK/repos/$name/about.html"
    git -C "$WORK/repos/$name" add .
    git -C "$WORK/repos/$name" -c user.name=T -c user.email=t@example.invalid commit -qm initial
    # Accounts cloning a repository owned by root need this exception.
    git config --system --add safe.directory "$WORK/repos/$name/.git"
done

# Commands only accept managed projects
useradd -m nstest-human
echo y > "$WORK/yes"
no 'remove refuses an ordinary account' ns remove nstest-human < "$WORK/yes"
no 'remove refuses root' ns remove root < "$WORK/yes"
no 'secure refuses an ordinary account' ns secure nstest-human
ok 'the ordinary account is intact' test -d /home/nstest-human
ln -s /dev/null "$WORK/enabled/nstest-app"
no 'create refuses to replace an existing nginx site' ns create app --repo "$WORK/repos/nstest-app" --start x --port 3950 < "$WORK/yes"
rm "$WORK/enabled/nstest-app"

ok 'create static' ns create static --repo "$WORK/repos/nstest-static" < "$WORK/yes"
ok 'create app' ns create app --repo "$WORK/repos/nstest-app" --start 'x' --port 3950 < "$WORK/yes"
home=/home/nstest-app

# The project cannot influence files that root reads or writes
printf x > "$WORK/x"; chmod 644 "$WORK/x"
for file in nginx.conf .env nginx-site.json; do
    no "app cannot write config/$file" as nstest-app cp "$WORK/x" "$home/config/$file"
    no "app cannot replace config/$file" as nstest-app mv -f "$home/config/$file" "$home/config/moved"
done
no 'app cannot replace config/' as nstest-app mv "$home/config" "$home/config2"
no 'app cannot replace logs/' as nstest-app mv "$home/logs" "$home/logs2"
no 'app cannot plant a log symlink' as nstest-app ln -s /etc/passwd "$home/logs/planted.log"
no 'app cannot add an nginx snippet' as nstest-app touch "$home/config/nginx.d/evil.conf"
ok 'app reads its own .env' as nstest-app grep -q 'PORT=3950' "$home/config/.env"
ok 'app still writes in its home' as nstest-app mkdir "$home/.cache"
ok 'app still writes its own files in config/' as nstest-app touch "$home/config/own.json"
ok 'app still writes in its checkout' as nstest-app touch "$home/site/built"
rm "$home/site/built"
no 'another project cannot read the checkout' as nstest-static cat "$home/site/index.html"
no 'another project cannot read .env' as nstest-static cat "$home/config/.env"

# Ports of stopped applications stay reserved (nothing listens on 3950)
no 'an assigned port is refused' ns create app --repo "$WORK/repos/nstest-old" --start x --port 3950 --dry-run
ok 'the refusal names the port' grep -q 'Port 3950 is already used' "$WORK/output"
ok 'auto-detection skips the assigned port' bash -c 'source "$SCRIPT"; SITES_ENABLED_DIR="$WORK/enabled"; PORT_RANGE_START=3950; [[ "$(find_available_port)" == 3951 ]]'

# A site laid out by nginx-site 1.1
old=/home/nstest-old
useradd -r -m -d "$old" -s /bin/bash nstest-old
mkdir -p "$old/config" "$old/logs"
git clone -q "$WORK/repos/nstest-old" "$old/site"
cat > "$old/config/nginx.conf" <<CONF
server {
    listen 80;
    server_name nstest-old.example.test;

    root $old/site;
    index index.html;

    location / {
        try_files \$uri \$uri/ \$uri.html =404;
    }

    access_log $old/logs/access.log;
    error_log $old/logs/error.log;
}
CONF
chown -R nstest-old:nstest-old "$old"
chmod 755 "$old"
ln -s "$old/config/nginx.conf" "$WORK/enabled/nstest-old"

# Containers without IPv6 cannot bind the generated [::]:80 listener.
[[ -s /proc/net/if_inet6 ]] || sed -i '/listen \[::\]:80;/d' /home/nstest-{static,app}/config/nginx.conf
nginx
ok 'old layout exposes .git' serves nstest-old /.git/config 200
ok 'new static site serves pages' serves nstest-static /about 200
ok 'new static site hides .git' serves nstest-static /.git/config 404
before=$(stat -c '%U:%G %a' "$old" "$old/config" "$old/logs"; cat "$old/config/nginx.conf")
ok 'secure dry run' ns secure nstest-old --dry-run
ok 'secure dry run changes nothing' test "$before" == "$(stat -c '%U:%G %a' "$old" "$old/config" "$old/logs"; cat "$old/config/nginx.conf")"
touch "$old/logs/app.log"
no 'secure refuses when the app writes in logs/' ns secure nstest-old
rm "$old/logs/app.log"
as nstest-old mv "$old/config/nginx.conf" "$old/config/real"
as nstest-old ln -s "$old/config/real" "$old/config/nginx.conf"
no 'secure refuses a symlinked configuration' ns secure nstest-old
as nstest-old mv -f "$old/config/real" "$old/config/nginx.conf"
ok 'secure an existing site' ns secure nstest-old
ok 'secure twice' ns secure nstest-old
ok 'the hidden file rule is added once' test "$(grep -c well-known "$old/config/nginx.conf")" == 1
nginx -s reload; sleep 1
ok 'secured site still serves pages' serves nstest-old / 200
ok 'secured site hides .git' serves nstest-old /.git/config 404
no 'secured project cannot edit nginx.conf' as nstest-old cp "$WORK/x" "$old/config/nginx.conf"
mv "$old/logs/access.log" "$old/logs/access.log.1"
nginx -s reopen; sleep 1
serves nstest-old / 200
ok 'log rotation still works' test -s "$old/logs/access.log"

ok 'remove a managed project' ns remove nstest-app < "$WORK/yes"
no 'its account is gone' id nstest-app
no 'its registry entry is gone' test -e "$WORK/registry/nstest-app"
printf '%s tests passed\n' "$COUNT"
