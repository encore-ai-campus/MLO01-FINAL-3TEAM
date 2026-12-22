#!/bin/bash
# Only for the empty, dedicated DLAMI benchmark host. Bind mounts expire at stop.
set -euo pipefail
mountpoint -q /opt/dlami/nvme
# Abort if Docker cannot list the existing data.
containers=$(docker ps -aq)
images=$(docker images -q)
[[ -z "$containers" && -z "$images" ]] || exit 1
systemctl stop docker.socket docker.service containerd.service
trap 'systemctl start containerd docker' EXIT
for dir in docker containerd; do
  mkdir -p "/opt/dlami/nvme/vip-$dir"
  mount --bind "/opt/dlami/nvme/vip-$dir" "/var/lib/$dir"
done

systemctl start containerd docker
trap - EXIT
