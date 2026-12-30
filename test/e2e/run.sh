#!/bin/bash
# Test the tool on disposable Debian 12 machines (Docker). Usage: run.sh [scenario...]
set -euo pipefail
cd "$(dirname "$0")/../.."
image=rak-e2e
# Most of the time is spent waiting for systemd.
parallel=${PARALLEL:-$(($(nproc) * 2))}
trap 'docker ps -aq --filter "name=^$image-$$-" | xargs -r docker rm -f >/dev/null' EXIT
scenarios=("$@")
[[ $# -gt 0 ]] || scenarios=(lifecycle refusals isolation deployment first_deployment_fails small_disk reboot versions auto_update first_tags update_timer refused_then_rollback existing_data uploads run_command upgrade
    interrupt_create interrupt_stop:{1,2}/2 interrupt_domain:{1,2}/2 interrupt_remove:{1,2,3}/3
    interrupt_archive:{1,2,3}/3 interrupt_first:{1,2,3}/3 interrupt_deploy:{1,2,3,4}/4 interrupt_refused:{1,2,3,4}/4
    interrupt_update:{1,2}/2 interrupt_auto_{on,off})
sh build.sh >/dev/null
docker build -q -t "$image" test/e2e >/dev/null

machine() {
    local name="$image-$$-$RANDOM$RANDOM" scenario="$1" code=0
    docker run -d --name "$name" --privileged --cgroupns=private --tmpfs /run --tmpfs /tmp \
        -v "$PWD/test/e2e/suite.py:/suite.py:ro" "$image" >/dev/null
    # A copy, since "rak upgrade" replaces it.
    docker cp -q dist/rak "$name:/usr/local/bin/rak"
    ready "$name"
    if [[ "$scenario" == reboot ]]; then
        docker exec "$name" python3 /suite.py before_reboot && docker restart -t 20 "$name" >/dev/null \
            && ready "$name" && docker exec "$name" python3 /suite.py after_reboot || code=1
    else
        docker exec "$name" python3 /suite.py ${scenario/:/ } || code=1
    fi
    docker rm -f "$name" >/dev/null
    return "$code"
}
ready() {
    for _ in $(seq 100); do
        if docker exec "$1" systemctl is-active -q multi-user.target 2>/dev/null; then return 0; fi
        sleep 0.2
    done
    echo "the machine did not start" >&2; return 1
}

jobs=()
for scenario in "${scenarios[@]}"; do
    while (($(jobs -rp | wc -l) >= parallel)); do sleep 0.2; done
    machine "$scenario" & jobs+=($!)
done
failed=0
for job in "${jobs[@]}"; do wait "$job" || failed=1; done
exit "$failed"
