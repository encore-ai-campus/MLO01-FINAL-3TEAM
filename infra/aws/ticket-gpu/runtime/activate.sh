#!/bin/bash
# Run as root with the verified bundle path and the registered Tailscale IPv4.
set -euo pipefail
umask 077
cd "${1:?bundle path}"
ip=${2:?tailnet IP}
test "$ip" = "$(tailscale ip -4)"
[[ "$ip" =~ ^100\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
sha256sum --quiet -c weights.sha256
dest=/opt/vip-ticket
install -d -m 0750 -g vip-ticket /etc/vip-ticket
install -m 0644 ticket_gpu.py encoder.py weights.sha256 "$dest/"
for part in models voc_models; do
    install -d -m 0750 -g vip-ticket "$dest/$part"
    cp -R "$part/." "$dest/$part/"
    chown -R root:vip-ticket "$dest/$part"
    chmod -R u=rwX,g=rX,o= "$dest/$part"
done
install -m 0644 vip-ticket.service /etc/systemd/system/
cd /etc/vip-ticket
if [[ ! -f tls.key && ! -f tls.crt ]]; then
    openssl req -x509 -newkey rsa:3072 -nodes -days 90 -subj /CN=vip-gpu-02 \
        -addext "subjectAltName=IP:$ip" -addext 'extendedKeyUsage=serverAuth' \
        -keyout tls.key -out tls.crt
fi
openssl x509 -in tls.crt -checkip "$ip" -noout | grep -Fq 'does match'
if [[ ! -f token ]]; then openssl rand -hex 32 > token; fi
printf 'VIP_TICKET_GPU_IP=%s\n' "$ip" >address
chown root:vip-ticket tls.key tls.crt token
chmod 0640 tls.key tls.crt token
systemctl daemon-reload
systemctl enable vip-ticket.service
systemctl restart vip-ticket.service
