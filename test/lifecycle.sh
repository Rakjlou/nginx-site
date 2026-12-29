#!/usr/bin/env bash
# Isolated command-level tests: real Git/jq, fake sudo/systemd/nginx.
set -euo pipefail
SCRIPT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)/nginx-site
WORK=$(mktemp -d)
trap '[[ -n "$WORK" && -d "$WORK" ]] && rm -rf -- "$WORK"' EXIT
mkdir -p "$WORK/bin" "$WORK/projects/demo/site/deploy" "$WORK/projects/demo/config"
export TEST_WORK="$WORK" TEST_SCRIPT="$SCRIPT" TEST_TRACE="$WORK/trace"
export PATH="$WORK/bin:$PATH"

cat > "$WORK/bin/sudo" <<'EOF'
#!/usr/bin/env bash
set -e
printf 'SUDO %s\n' "$*" >> "$TEST_TRACE"
if [[ "$1" == -u ]]; then shift 2; fi
if [[ "${1:-}" == -H ]]; then shift; fi
exec "$@"
EOF
cat > "$WORK/bin/systemctl" <<'EOF'
#!/usr/bin/env bash
if [[ "$1" == show ]]; then
  # Read-only: "show -p <property> --value -- <unit>"
  case "$3:$6" in
    FragmentPath:ssh.service) echo /usr/lib/systemd/system/ssh.service ;;
    LoadState:cron.service) echo loaded ;;
    LoadState:*) echo not-found ;;
    FragmentPath:*.mount) echo /run/systemd/generator/x.mount ;;
    Where:inside.mount) echo "$TEST_WORK/projects/demo/data" ;;
    Where:*) echo /srv ;;
  esac
  exit 0
fi
printf 'SYSTEMCTL %s\n' "$*" >> "$TEST_TRACE"
case "$1" in
  is-active) [[ "${TEST_ACTIVE:-false}" == true ]] ;;
  start) [[ "${TEST_FAIL_START:-false}" != true ]] ;;
  status) [[ "${TEST_FAIL_STATUS:-false}" != true ]] ;;
  *) exit 0 ;;
esac
EOF
cat > "$WORK/bin/nginx" <<'EOF'
#!/usr/bin/env bash
printf 'NGINX %s\n' "$*" >> "$TEST_TRACE"
[[ "${TEST_FAIL_NGINX:-false}" != true ]]
EOF
cat > "$WORK/bin/journalctl" <<'EOF'
#!/usr/bin/env bash
printf 'JOURNAL %s\n' "$*" >> "$TEST_TRACE"
EOF
chmod +x "$WORK/bin/"*
cat > "$WORK/driver" <<'EOF'
set -euo pipefail
source "$TEST_SCRIPT"
PROJECTS_DIR="$TEST_WORK/projects"
REGISTRY_DIR="$TEST_WORK/registry"
LOCK_DIR="$TEST_WORK/lock"
is_managed_project() { validate_project_name "$1" && [[ -d "$PROJECTS_DIR/$1" ]]; }
cmd_app "$@"
EOF

SITE="$WORK/projects/demo/site"
cat > "$SITE/deploy/manage.sh" <<'EOF'
set -euo pipefail
printf 'HOOK %s %s\n' "$1" "$NGINX_SITE_PROJECT" >> "$TEST_TRACE"
[[ "${TEST_FAIL_HOOK:-}" != "$1" ]]
EOF
cat > "$WORK/manifest" <<'EOF'
{"version":1,"script":"deploy/manage.sh","hooks":{"install":"root","update":"root","check":"project","status":"project"},"units":["demo.service","demo-worker.service","demo-cleanup.timer"]}
EOF
cp "$WORK/manifest" "$SITE/nginx-site.json"
COUNT=0
invoke() {
    local expected="$1" name="$2" code
    shift 2
    : > "$TEST_TRACE"
    set +e
    "$@" > "$WORK/output" 2>&1
    code=$?
    set -e
    if { [[ "$expected" == ok && "$code" != 0 ]]; } || { [[ "$expected" == fail && "$code" == 0 ]]; }; then
        printf 'FAIL: %s (exit %s)\n' "$name" "$code"
        cat "$WORK/output" "$TEST_TRACE"
        exit 1
    fi
    COUNT=$((COUNT + 1))
    printf 'PASS: %s\n' "$name"
}
assert_trace() { grep -Fq -- "$1" "$TEST_TRACE" || { cat "$TEST_TRACE"; exit 1; }; }
reject_trace() { if grep -Fq -- "$1" "$TEST_TRACE"; then cat "$TEST_TRACE"; exit 1; fi; }

invoke ok 'install runs the root recipe and reloads systemd' bash "$WORK/driver" install demo
assert_trace 'HOOK install demo'
assert_trace 'SYSTEMCTL daemon-reload'
reject_trace 'SYSTEMCTL start'
invoke fail 'install refuses a running application before invoking its recipe' env TEST_ACTIVE=true bash "$WORK/driver" install demo
reject_trace 'HOOK install'
invoke ok 'dry run does not execute hooks or service changes' bash "$WORK/driver" install demo --dry-run
[[ ! -s "$TEST_TRACE" ]]
exec {test_lock}>"$WORK/lock/demo.lock"
flock -n "$test_lock"
invoke fail 'concurrent management commands are rejected' bash "$WORK/driver" install demo
[[ ! -s "$TEST_TRACE" ]]
flock -u "$test_lock"
exec {test_lock}>&-
invoke ok 'start manages every declared service and checks as the project user' bash "$WORK/driver" start demo
assert_trace 'SYSTEMCTL start demo.service demo-worker.service demo-cleanup.timer'
assert_trace 'SUDO -u demo -H env'
assert_trace 'HOOK check demo'
invoke fail 'failed health check stops the whole app' env TEST_FAIL_HOOK=check bash "$WORK/driver" start demo
assert_trace 'SYSTEMCTL stop demo.service demo-worker.service demo-cleanup.timer'
invoke fail 'failed start stops partially started units' env TEST_FAIL_START=true bash "$WORK/driver" start demo
assert_trace 'SYSTEMCTL stop demo.service demo-worker.service demo-cleanup.timer'
invoke fail 'nginx failure prevents service start' env TEST_FAIL_NGINX=true bash "$WORK/driver" start demo
reject_trace 'SYSTEMCTL start'
invoke fail 'status preserves failures' env TEST_FAIL_STATUS=true bash "$WORK/driver" status demo
assert_trace 'HOOK status demo'
invoke ok 'logs include the service triggered by a timer' bash "$WORK/driver" logs demo --follow
assert_trace '-u demo-cleanup.service'
assert_trace '--follow'

for filter in '.version=2' '.hooks.install="nobody"' '.script="../outside.sh"' '.units=["demo.service;reboot"]' '.units=["demo.service","demo.service"]'; do
    jq "$filter" "$WORK/manifest" > "$SITE/nginx-site.json"
    invoke fail "reject invalid manifest: $filter" bash "$WORK/driver" install demo
    [[ ! -s "$TEST_TRACE" ]]
done

# Units a repository must not control
mkdir -p "$WORK/projects/other" "$WORK/registry"
printf 'shared-worker.service\n' > "$WORK/registry/other"
for unit in ssh.service other.service shared-worker.service outside.mount; do
    jq --arg unit "$unit" '.units=[$unit]' "$WORK/manifest" > "$SITE/nginx-site.json"
    invoke fail "reject a unit the project does not own: $unit" bash "$WORK/driver" stop demo
    [[ ! -s "$TEST_TRACE" ]]
done
jq '.units=["inside.mount"]' "$WORK/manifest" > "$SITE/nginx-site.json"
invoke ok 'accept a volume mounted inside the project home' bash "$WORK/driver" stop demo
cat "$WORK/manifest" "$WORK/manifest" > "$SITE/nginx-site.json"
invoke fail 'reject multiple JSON documents' bash "$WORK/driver" install demo
[[ ! -s "$TEST_TRACE" ]]
cp "$WORK/manifest" "$SITE/nginx-site.json"
invoke fail 'reject project traversal' bash "$WORK/driver" install ../demo
printf 'exit 0\n' > "$WORK/outside.sh"
ln -s "$WORK/outside.sh" "$SITE/deploy/escape.sh"
jq '.script="deploy/escape.sh"' "$WORK/manifest" > "$SITE/nginx-site.json"
invoke fail 'reject a hook symlink escaping the repository' bash "$WORK/driver" install demo
[[ ! -s "$TEST_TRACE" ]]
rm "$SITE/deploy/escape.sh"
cp "$WORK/manifest" "$SITE/nginx-site.json"

# Provisioning dry runs exercise the public create arguments without touching /home.
printf 'FAKE-PRIVATE-KEY-CONTENT\n' > "$WORK/key"
printf 'verified-host-key\n' > "$WORK/known_hosts"
cat > "$WORK/create-driver" <<'EOF'
set -euo pipefail
source "$TEST_SCRIPT"
MAIN_DOMAIN=example.test
project_exists() { return 1; }
cmd_create_app --repo "${TEST_CREATE_REPO:-git@github.com:owner/newapp.git}" --start 'node app.js' --port 3000 --dry-run "$@"
EOF
invoke ok 'private create dry run accepts a dedicated identity and known hosts' bash "$WORK/create-driver" --identity "$WORK/key" --known-hosts "$WORK/known_hosts"
[[ ! -s "$TEST_TRACE" ]]
grep -Fq 'server_name newapp.example.test;' "$WORK/output"
if grep -q 'FAKE-PRIVATE-KEY-CONTENT' "$WORK/output"; then exit 1; fi
invoke fail 'missing verified host file is rejected before provisioning' bash "$WORK/create-driver" --identity "$WORK/key" --known-hosts "$WORK/missing"
[[ ! -s "$TEST_TRACE" ]]
invoke fail 'application repository name must also be a valid subdomain' env TEST_CREATE_REPO=git@github.com:owner/bad_name.git bash "$WORK/create-driver"
[[ ! -s "$TEST_TRACE" ]]
invoke fail 'application name must not replace a system unit' env TEST_CREATE_REPO=git@github.com:owner/cron.git bash "$WORK/create-driver"
grep -Fq 'cron.service already exists' "$WORK/output"
cat > "$WORK/static-create-driver" <<'EOF'
set -euo pipefail
source "$TEST_SCRIPT"
MAIN_DOMAIN=example.test
project_exists() { return 1; }
cmd_create_static --repo "${TEST_CREATE_REPO:-https://github.com/owner/newstatic.git}" --dry-run "$@"
EOF
invoke ok 'static create derives the subdomain from its repository' bash "$WORK/static-create-driver"
[[ ! -s "$TEST_TRACE" ]]
grep -Fq 'server_name newstatic.example.test;' "$WORK/output"
invoke fail 'static repository name must also be a valid subdomain' env TEST_CREATE_REPO=https://github.com/owner/bad_name.git bash "$WORK/static-create-driver"
[[ ! -s "$TEST_TRACE" ]]
cat > "$WORK/legacy-driver" <<'EOF'
set -euo pipefail
source "$TEST_SCRIPT"
SYSTEMD_DIR="$TEST_WORK/no-services"
is_managed_project() { return 0; }
cmd_start legacy
EOF
invoke ok 'legacy static sites retain their start workflow' bash "$WORK/legacy-driver"
assert_trace 'NGINX -t'
reject_trace 'HOOK '

# Real local Git history exercises ordering, failed fetches and fast-forward rules.
git init --bare --initial-branch=main "$WORK/remote" >/dev/null
git -C "$SITE" init --initial-branch=main >/dev/null
git -C "$SITE" config user.name Test
git -C "$SITE" config user.email test@example.invalid
git -C "$SITE" add .
git -C "$SITE" commit -m initial >/dev/null
git -C "$SITE" remote add origin "$WORK/remote"
git -C "$SITE" push -u origin main >/dev/null 2>&1
git clone "$WORK/remote" "$WORK/publisher" >/dev/null 2>&1
git -C "$WORK/publisher" config user.name Test
git -C "$WORK/publisher" config user.email test@example.invalid
printf 'new version\n' > "$WORK/publisher/version.txt"
git -C "$WORK/publisher" add .
git -C "$WORK/publisher" commit -m update >/dev/null
git -C "$WORK/publisher" push >/dev/null 2>&1
invoke ok 'update fetches and fast-forwards, then restarts an active app' env TEST_ACTIVE=true bash "$WORK/driver" update demo
[[ -f "$SITE/version.txt" ]]
assert_trace 'HOOK update demo'
assert_trace 'SYSTEMCTL start demo.service demo-worker.service demo-cleanup.timer'
invoke ok 'update preserves a stopped app' bash "$WORK/driver" update demo
reject_trace 'SYSTEMCTL start'
printf 'local modification\n' >> "$SITE/version.txt"
invoke fail 'dirty checkout is rejected before stopping services' bash "$WORK/driver" update demo
reject_trace 'SYSTEMCTL stop'
git -C "$SITE" restore version.txt
invoke fail 'failed update recipe leaves services stopped' env TEST_ACTIVE=true TEST_FAIL_HOOK=update bash "$WORK/driver" update demo
assert_trace 'SYSTEMCTL stop demo.service demo-worker.service demo-cleanup.timer'
reject_trace 'SYSTEMCTL start'
git -C "$SITE" remote set-url origin "$WORK/does-not-exist"
invoke fail 'failed fetch leaves running services untouched' bash "$WORK/driver" update demo
reject_trace 'SYSTEMCTL stop'
git -C "$SITE" remote set-url origin "$WORK/remote"
jq '.units=["demo.service","demo-new.service","demo-cleanup.timer"] | .hooks.update="project"' "$WORK/manifest" > "$WORK/publisher/nginx-site.json"
git -C "$WORK/publisher" add .
git -C "$WORK/publisher" commit -m 'change units' >/dev/null
git -C "$WORK/publisher" push >/dev/null 2>&1
invoke ok 'update reloads the new contract and disables removed units' env TEST_ACTIVE=true bash "$WORK/driver" update demo
assert_trace 'SYSTEMCTL disable demo-worker.service'
assert_trace 'SYSTEMCTL start demo.service demo-new.service demo-cleanup.timer'
printf 'local commit\n' > "$SITE/local.txt"
git -C "$SITE" add .
git -C "$SITE" commit -m 'local history' >/dev/null
invoke fail 'non-fast-forward update is rejected before stopping services' bash "$WORK/driver" update demo
reject_trace 'SYSTEMCTL stop'
printf '%s tests passed\n' "$COUNT"
