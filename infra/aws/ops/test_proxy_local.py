"""Isolated Nginx integration test. Local test certificate, no published ports."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from render import render


def main():
    env = {"UPSTREAM_IP": "10.0.0.1"}
    http = render("proxy-http", env).replace("10.0.0.1:443", "127.0.0.1:9443")
    http = http.replace("/var/log/nginx/vip-timing.log", "/tmp/vip-timing.log")
    proxy = render("proxy", env).replace("10.0.0.1", "localhost")
    proxy = proxy.replace("/etc/nginx/vip-onprem.crt", "/test/local.crt")
    old = proxy.replace("https://vip_onprem;", "https://127.0.0.1:9443;")
    check_idle = "--check-idle" in sys.argv
    if check_idle:
        pool = http[http.index("upstream vip_onprem"):http.index("map $uri")]
        http += pool.replace("vip_onprem", "vip_previous").replace("120s;", "30s;")
        old = proxy.replace("https://vip_onprem;", "https://vip_previous;")
    config = """
worker_processes 1;
events {}
http {
    map $host $vip_host { default localhost; }
    """ + http + """
    server {
        listen 9443 ssl;
        ssl_certificate /test/local.crt;
        ssl_certificate_key /test/local.key;
        default_type text/css;
        add_header X-Test-Connection $connection;
        add_header X-Vip-App-Ms 3.5;
        add_header Cache-Control "max-age=60, public";
        location / { return 200 "css"; }
        location /static/cookie.css {
            add_header Cache-Control "max-age=60, public";
            add_header Set-Cookie "example=1";
            return 200 "css";
        }
        location /static/accounts/ {
            add_header Cache-Control "max-age=315360000, public, immutable";
            return 200 "css";
        }
        location /static/accounts/login.000000000000.css {
            add_header Cache-Control "max-age=315360000, public, immutable";
            add_header Set-Cookie "example=1";
            return 200 "css";
        }
        location /static/private.css { add_header Cache-Control private; return 200 "css"; }
        location /static/doc.css { default_type text/html; return 200 "html"; }
        location /static/error.css { return 404; }
        location /static/logo.svg { default_type image/svg+xml; return 200 "svg"; }
    }
    server { listen 8081;
    """ + old + """
    }
    server { listen 8082;
    """ + proxy + """
    }
}
"""
    script = r"""
set -eu
nginx -t -c /test/nginx.conf
nginx -c /test/nginx.conf
probe() {
  for port in "$@"; do
    curl -fsS -D - -o /dev/null -w 'elapsed=%{time_total}\n' http://127.0.0.1:$port/login/ |
      grep -Ei '^X-Test-Connection|^elapsed='
  done
}
if [ "$1" = idle ]; then
  probe 8081 8082
  sleep 34
  probe 8081 8082
else
  probe 8081 8081 8081 8081 8081 8081 8082 8082 8082 8082 8082 8082
fi
for path in /static/accounts/login.123456abcdef.css /static/accounts/login.000000000000.css /static/accounts/login.zzzzzzzzzzzz.css /static/accounts/login.css /login/ /static/cookie.css /static/private.css /static/doc.css /static/error.css /static/a.css /static/logo.svg; do
  h=$(curl -sS -D - -o /dev/null http://127.0.0.1:8082$path)
  if echo "$h" | grep -qi '^X-Vip-App-Ms'; then exit 1; fi
  case "$path" in
    /static/accounts/login.123456abcdef.css) expected='public, max-age=31536000, immutable';;
    /static/a.css|/static/logo.svg) expected='public, max-age=60, s-maxage=300';;
    *) expected='private, no-store';;
  esac
  echo "$path"
  echo "$h" | grep -i "^Cache-Control: $expected"
done
curl -fsS -D - -o /dev/null -X POST http://127.0.0.1:8082/static/a.css | grep -i '^Cache-Control: private, no-store'
grep -q '"app_ms":"3.5"' /tmp/vip-timing.log
"""
    with TemporaryDirectory() as tmp:
        Path(tmp, "nginx.conf").write_text(config)
        subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-x509",
                        "-days", "1", "-subj", "/CN=localhost", "-keyout", "local.key",
                        "-out", "local.crt"], cwd=tmp, check=True, stderr=subprocess.DEVNULL)
        result = subprocess.run(["docker", "run", "--rm", "--network", "none",
                                 "--volume", tmp + ":/test:ro", "--entrypoint", "sh",
                                 "nginx:1.27-alpine", "-c", script, "test",
                                 "idle" if check_idle else "reuse"], stdout=subprocess.PIPE, text=True)
        print(result.stdout)
        result.check_returncode()
        ids = [line.split()[-1] for line in result.stdout.splitlines()
               if line.lower().startswith("x-test-connection:")]
        if check_idle:
            if len(ids) != 4 or ids[0] == ids[2] or ids[1] != ids[3]:
                raise AssertionError("Unexpected connection state after 34 seconds")
        elif len(ids) != 12 or len(set(ids[:6])) != 6 or len(set(ids[6:])) != 1:
            raise AssertionError("Unexpected upstream reuse")


if __name__ == "__main__":
    main()
