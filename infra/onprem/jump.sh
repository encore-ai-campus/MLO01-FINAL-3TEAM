#!/bin/sh
# Used only with the pinned aliases in the monitoring client's SSH config.
set -eu
config="$(dirname "$0")/observe.ssh"
case "$1" in ''|*[!0-9.]*) exit 2;; esac
[ "$2" = 22 ] || exit 2
for gateway in vip-k3s-01 vip-k3s-02; do
    if /usr/bin/ssh -nT -F "$config" -oClearAllForwardings=yes -oBatchMode=yes \
        -oConnectTimeout=4 -oStrictHostKeyChecking=yes "$gateway" true >/dev/null 2>&1; then
        exec /usr/bin/ssh -T -F "$config" -oBatchMode=yes -oStrictHostKeyChecking=yes \
            -oConnectTimeout=5 -W "$1:$2" "$gateway"
    fi
done
exit 1
