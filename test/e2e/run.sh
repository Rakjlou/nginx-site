#!/bin/bash
# Test the tool on disposable Debian 12 machines (Docker). Usage: run.sh [scenario...]
set -euo pipefail
cd "$(dirname "$0")/../.."
image=rak-e2e
scenarios=("$@")
[[ $# -gt 0 ]] || scenarios=(lifecycle refusals isolation reboot interrupt_create interrupt_apply
    interrupt_update interrupt_stop interrupt_domain interrupt_remove:{1,2}/2 interrupt_archive:{1,2}/2)
sh build.sh >/dev/null
docker build -q -t "$image" test/e2e >/dev/null

machine() {
    local name="$image-$$-$RANDOM$RANDOM" scenario="$1" code=0
    docker run -d --name "$name" --privileged --cgroupns=private --tmpfs /run --tmpfs /tmp \
        -v "$PWD/dist/rak:/usr/local/bin/rak:ro" -v "$PWD/test/e2e/suite.py:/suite.py:ro" "$image" >/dev/null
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
for scenario in "${scenarios[@]}"; do machine "$scenario" & jobs+=($!); done
failed=0
for job in "${jobs[@]}"; do wait "$job" || failed=1; done
exit "$failed"
