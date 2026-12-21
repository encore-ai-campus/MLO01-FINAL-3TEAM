"""Offline live scrape via a private network namespace shared by three disposable containers."""
import json
import subprocess
import tempfile
import time
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import patch

from monitoring import exporter


def verify(db):
    def docker(*args):
        return subprocess.check_output(["docker",*args],text=True,timeout=35).strip()

    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        root=Path(temp)
        def start(*args):
            cid=docker("run","--rm","--pull=never","-d",*args)
            stack.callback(docker,"stop","-t","2",cid)
            return cid

        (root/"prom.yml").write_text("""global:
  scrape_interval: 1s
scrape_configs:
  - job_name: agent
    fallback_scrape_protocol: PrometheusText0.0.4
    static_configs:
      - targets: ['127.0.0.1:8080']
""")
        (root/"sources.yaml").write_text("""apiVersion: 1
datasources:
  - name: Synthetic
    uid: voc-prometheus
    type: prometheus
    url: http://127.0.0.1:9090
""")
        (root/"boards.yaml").write_text("""apiVersion: 1
providers:
  - name: synthetic
    type: file
    options:
      path: /boards
""")
        board=Path("monitoring/grafana/dashboards/pipeline.json").resolve()
        host=start("--network","none","-v",f"{temp}:/data:ro","python:3.12-slim","python","-m",
                   "http.server","8080","--bind","127.0.0.1","--directory","/data")
        net="container:"+host
        start("--network",net,"-v",f"{root}/prom.yml:/etc/prometheus/prometheus.yml:ro",
              "prom/prometheus:v3.5.1","--config.file=/etc/prometheus/prometheus.yml",
              "--web.listen-address=127.0.0.1:9090")
        start("--network",net,"-v",f"{root}/sources.yaml:/etc/grafana/provisioning/datasources/test.yaml:ro",
              "-v",f"{root}/boards.yaml:/etc/grafana/provisioning/dashboards/test.yaml:ro",
              "-v",f"{board}:/boards/pipeline.json:ro","-e","GF_AUTH_ANONYMOUS_ENABLED=true",
              "-e","GF_ANALYTICS_REPORTING_ENABLED=false","-e","GF_PLUGINS_PREINSTALL_DISABLED=true",
              "-e","GF_SERVER_HTTP_ADDR=127.0.0.1","grafana/grafana:12.3.2")
        def get(path):
            code="""import sys,urllib.request
try: print(urllib.request.urlopen('http://127.0.0.1:'+sys.argv[1],timeout=3).read().decode())
except OSError: print('{}')"""
            return json.loads(docker("exec",host,"python","-c",code,path))
        for i in range(35):
            rows=[]
            with patch.object(exporter,"capture_connection",return_value=nullcontext(db)):
                assert exporter.agent_metrics(rows)
            (root/"tmp").write_text("\n".join(rows)+"\n")
            (root/"tmp").replace(root/"metrics")
            time.sleep(1)
            dashboard=get("3000/api/dashboards/uid/voc-pipeline").get("dashboard")
            if not dashboard:
                continue
            panels=[p for row in dashboard["panels"] for p in row.get("panels",[])
                    if "Agent Operations" in p.get("title","")]
            assert len(panels)>=13
            query="api/v1/query?query=voc_agent_deliveries"
            actual=dict(db.execute("SELECT delivery_status,count(*) FROM ticket_message WHERE sender_type='agent' GROUP BY 1"))
            def values(url):
                return {r["metric"]["kind"]:float(r["value"][1]) for r in
                        get(url+query).get("data",{}).get("result",[])}
            if actual and values("9090/")==actual==values("3000/api/datasources/proxy/uid/voc-prometheus/"):
                print("OK live Prometheus Grafana",len(panels),actual,flush=True)
                return
        raise AssertionError("dashboard or live delivery count mismatch")
