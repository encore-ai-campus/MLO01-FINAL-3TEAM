"""LAN endpoints published by the Mac demo release."""

HOST = "192.168.0.16"
WEB_PORT = 8000
GRAFANA_PORT = 13000
WEB_URL = f"http://{HOST}:{WEB_PORT}"
GRAFANA_URL = f"http://{HOST}:{GRAFANA_PORT}"


def configure_web(service):
    service["ports"] = [f"{HOST}:{WEB_PORT}:8000"]
    env = service.setdefault("environment", {})
    current_hosts = env.get("DJANGO_ALLOWED_HOSTS") or "localhost,127.0.0.1,[::1]"
    hosts = [host.strip() for host in current_hosts.split(",") if host.strip()]
    # The Docker health check calls 127.0.0.1 inside the container.
    env["DJANGO_ALLOWED_HOSTS"] = ",".join(dict.fromkeys([*hosts, HOST, "127.0.0.1"]))
    env["VOC_GRAFANA_URL"] = GRAFANA_URL


def configure_grafana(service):
    service["ports"] = [f"{HOST}:{GRAFANA_PORT}:3000"]
    service.setdefault("environment", {})["GF_SERVER_ROOT_URL"] = GRAFANA_URL + "/"
