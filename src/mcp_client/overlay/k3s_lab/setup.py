"""Generate a disposable lab inside the lab419 runner Pod. Do not use with a team cluster."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

import psycopg

from collector.capture_owner import bindings
from collector.events import COMPANY, TEAM_DISCORD_CHANNEL as PARENT, TEAM_DISCORD_GUILD as GUILD, make_event
from collector.mcp_source import configured_source
from collector.mcp_tls import internal_url
from collector.spool import CaptureStore
from infra.registry.mcp_delivery import CHANNELS, IMAGE as REPOSITORY, discord_service, render

NS = "lab419"
HERE = Path(__file__).parent
SRC = HERE.parent
DSN = "postgresql://postgres:local419@postgres/voc_queue"
IMAGE = "ticketz419:mcp"
items = []


def metadata(name):
    return dict(name=name, namespace=NS)


def config(name, data, secret=False):
    obj = dict(apiVersion="v1", kind="Secret" if secret else "ConfigMap", metadata=metadata(name))
    obj["stringData" if secret else "data"] = data
    items.append(obj)


def certificates():
    with tempfile.TemporaryDirectory() as folder:
        def openssl(*args):
            subprocess.run(["openssl", *args], cwd=folder, check=True, stderr=subprocess.DEVNULL)
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=lab",
                "-keyout", "ca.key", "-out", "ca.crt")
        for name, purpose in [("discord", "serverAuth"), ("mcp-client-discord", "clientAuth")]:
            host = "discord-forms-mcp.lab419.svc" if name == "discord" else name
            openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN="+host,
                    "-keyout", "tls.key", "-out", "req")
            Path(folder, "ext").write_text(f"subjectAltName=DNS:{host}\nextendedKeyUsage={purpose}\n")
            openssl("x509", "-req", "-in", "req", "-CA", "ca.crt", "-CAkey", "ca.key",
                    "-CAcreateserial", "-days", "1", "-extfile", "ext", "-out", "tls.crt")
            config(name+"-tls", {file: Path(folder, file).read_text() for file in
                                 ("ca.crt", "tls.key", "tls.crt")}, True)


def fixture(mode):
    return dict(image=IMAGE, imagePullPolicy="Never", command=["python", "/lab/fixture.py", mode],
                env=[dict(name="PYTHONPATH", value="/app/src")],
                volumeMounts=[dict(name="lab", mountPath="/lab")])


def prepare(db):
    os.environ["DISCORD_MCP_NAMESPACE"] = NS
    db.execute("""CREATE TABLE lab_load(size int CHECK(size BETWEEN 0 AND 500), fault text);
                  INSERT INTO lab_load VALUES(0, '');
                  CREATE ROLE fixture LOGIN PASSWORD 'lab419';
                  GRANT SELECT ON lab_load TO fixture""")
    db.execute((SRC.parent/"infra/registry/capture_transfer.sql").read_text())
    domain, = db.execute("INSERT INTO public.domain(name) VALUES ('lab') RETURNING domain_id").fetchone()
    company, = db.execute("""INSERT INTO public.company(name,email_domain,domain_id)
                           VALUES ('lab','test.invalid',%s) RETURNING company_id""", (domain,)).fetchone()
    for kind, connection, room in [("discord", GUILD, PARENT), ("gmail", "help@example.invalid", ""),
                                   ("mcp", "direct-notion-voc", "voc-collection")]:
        channel, = db.execute("""INSERT INTO public.channel(company_id,name,type)
                                 VALUES (%s,%s,%s) RETURNING channel_id""", (company, kind, kind)).fetchone()
        db.execute("""INSERT INTO voc.ticket_source_connection VALUES (%s,%s,%s,%s,%s,%s,'2020-01-01')""",
                   (COMPANY, kind, connection, room, company, channel))
    config("lab", {"fixture.py": (HERE/"fixture.py").read_text()})
    certificates()
    items.extend(discord_service(NS, {"app": "discord"}))
    lab = dict(name="lab", configMap=dict(name="lab"))
    bot = fixture("bot")
    bot.update(name="bot")
    bot["env"].extend([dict(name="DISCORD_MCP_NAMESPACE", value=NS), dict(name="DATABASE_URL", value=DSN)])
    bot["volumeMounts"].append(dict(name="tls", mountPath="/tls"))
    items.append(dict(apiVersion="v1", kind="Pod", metadata=dict(metadata("discord"), labels={"app": "discord"}),
                      spec=dict(automountServiceAccountToken=False, containers=[bot],
                                volumes=[lab, dict(name="tls", secret=dict(secretName="discord-tls"))])))
    for channel in CHANNELS:
        name = "mcp-client-"+channel
        role = "lab_"+channel
        db.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'lab419'")
        db.execute(f"GRANT USAGE ON SCHEMA voc TO {role}")
        db.execute(f"GRANT SELECT ON voc.capture_owner TO {role}")
        db.execute(f"GRANT SELECT,INSERT,UPDATE ON voc.mcp_stream TO {role}")
        db.execute(f"GRANT SELECT,INSERT ON voc.capture_outbox,voc.capture_issue TO {role}")
        db.execute(f"GRANT SELECT,INSERT,UPDATE ON voc.collector_checkpoint,voc.collection_audit TO {role}")
        if channel == "notion":
            db.execute("GRANT SELECT,INSERT,UPDATE ON voc.notion_form_contact TO lab_notion")
        if channel == "discord":
            db.execute(f"GRANT SELECT,UPDATE ON voc.discord_form_intake TO {role}")
            db.execute("""GRANT SELECT(event_id,source_company_id,source_channel_type,source_connection_id,
                          source_message_id,context_json) ON voc.bronze_message TO lab_discord;
                          GRANT SELECT(ticket_id,source_event_id,agent_state),UPDATE(ticket_id)
                          ON public.ticket TO lab_discord;
                          GRANT SELECT(event_id),INSERT ON voc.agent_receipt TO lab_discord""")
        if channel == "gmail":
            db.execute(f"GRANT SELECT ON voc.bronze_message TO {role}")
            db.execute(f"GRANT SELECT ON voc.notion_gmail_thread TO {role}")
        config(name+"-db", {"url": f"postgresql://{role}:lab419@postgres/voc_queue"}, True)
        stem = "discord-forms" if channel == "discord" else channel
        row, = json.loads((SRC/f"mcp-{stem}.example.json").read_text())
        row.update(company=COMPANY, poll_seconds=4)
        if channel == "discord":
            row["endpoint"] = internal_url()
        elif channel == "gmail":
            row.update(gmail_label="VOC", gmail_legacy_mailbox="help@example.invalid")
        else:
            row["arguments"]["data"]["view_url"] = "https://www.notion.so/"+"a"*32+"?v="+"b"*32
        source = configured_source(row)
        policy = {f"{COMPANY}/{source.connection}/{source.stream}":
                  dict(history="include", version="v1", enabled=True, generation=1)}
        os.environ["MCP_CHANNEL"] = channel
        lease = bindings([source], policy)[source.scope]
        db.execute("INSERT INTO voc.capture_owner VALUES (%s,1,'mcp',%s)", (lease.key, lease.approved))
        config(name+"-v1", {"mcp-sources.json": json.dumps([row]), "policy.json": json.dumps(policy)})
        dep, network = render(channel, REPOSITORY+"@sha256:"+"a"*64, {"podSelector": {"matchLabels": {"run": "postgres"}}},
                              namespace=NS, active=True)
        spec = dep["spec"]["template"]["spec"]
        spec.pop("imagePullSecrets")
        spec["volumes"].append(lab)
        worker, = spec["containers"]
        worker.pop("args")
        client = fixture("client")
        worker["env"].extend(client.pop("env"))
        worker["volumeMounts"].extend(client.pop("volumeMounts"))
        worker.update(client)
        if channel != "discord":
            spec["volumes"][-2] = dict(name="oauth", emptyDir={})
            spec["containers"].append(dict(name="vendor", **fixture("vendor")))
            network["spec"]["egress"].pop()
        if channel == "notion":
            worker["env"].append(dict(name="MCP_HEARTBEAT_SECONDS", value="3"))
        items.extend([network, dep])


def seed():
    event = make_event("discord", GUILD, "10000", "discord_history",
                       dict(id="10000", channel_id="100", guild_id=GUILD, author={"bot": True, "id": "9"},
                            timestamp="2026-12-01T00:00:00Z", content="", attachments=[{"id": "123"}]),
                       channel_id="100", channel_name="test", is_thread=True, form_parent=PARENT,
                       form_root="10000", form_requester="2002", form_requester_name="tester",
                       form_title="attachment", attachment_only=True)
    CaptureStore(Path("/tmp"), DSN).register_form(event)


if __name__ == "__main__":
    with psycopg.connect(DSN) as db:
        prepare(db)
    seed()
    Path("/tmp/lab419.json").write_text(json.dumps(dict(apiVersion="v1", kind="List", items=items)))
