#!/bin/bash
set -euo pipefail
umask 022
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
if ! id vip-ticket >/dev/null 2>&1; then useradd --system -M --home-dir /opt/vip-ticket -s /usr/sbin/nologin vip-ticket; fi
install -d -m 0755 /opt/vip-ticket
python3 -m venv /opt/vip-ticket/venv || { apt-get -qq update; apt-get -y -qq install python3-venv; python3 -m venv /opt/vip-ticket/venv; }
pip=/opt/vip-ticket/venv/bin/pip
"$pip" install --no-cache-dir --index-url https://download.pytorch.org/whl/cu126 torch==2.9.1
"$pip" install --no-cache-dir transformers==4.57.3 sentence-transformers==5.1.2
"$pip" check
/opt/vip-ticket/venv/bin/python -c 'import torch; assert torch.cuda.is_available(); print(torch.cuda.get_device_name(),torch.cuda.get_arch_list());print(torch.ones(1,device="cuda").sum().item())'
