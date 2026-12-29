"""Keep loopback as the default. Internal mode uses a dedicated per-service CA."""
import os
import re
import ssl


def internal_url():
    ns = os.environ["DISCORD_MCP_NAMESPACE"]
    if not re.fullmatch(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", ns):
        raise ValueError("invalid MCP service namespace")
    return f"https://discord-forms-mcp.{ns}.svc:18767/mcp"


def form_url():
    return internal_url() if "DISCORD_MCP_NAMESPACE" in os.environ else "http://127.0.0.1:18767/mcp"


def verification(endpoint):
    if "DISCORD_MCP_NAMESPACE" not in os.environ or endpoint != internal_url():
        return True
    ctx = ssl.create_default_context(cafile="/tls/ca.crt")
    ctx.load_cert_chain("/tls/tls.crt", "/tls/tls.key")
    return ctx


async def serve(server):
    if "DISCORD_MCP_NAMESPACE" not in os.environ:
        return await server.run_streamable_http_async(
            host="127.0.0.1", port=18767, stateless_http=True, json_response=False)

    import uvicorn
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    from urllib.parse import urlsplit

    host = urlsplit(internal_url()).hostname
    app = server.streamable_http_app(host=host, stateless_http=True, json_response=False)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[host])
    config = uvicorn.Config(app, host="0.0.0.0", port=18767, access_log=False,
                            ssl_certfile="/tls/tls.crt", ssl_keyfile="/tls/tls.key",
                            ssl_ca_certs="/tls/ca.crt", ssl_cert_reqs=ssl.CERT_REQUIRED)
    await uvicorn.Server(config).serve()
