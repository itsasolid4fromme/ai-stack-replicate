"""Call the CAD MCP server through Open WebUI's own code path (connection from the DB, header templating,
MCPClient, process_tool_result's MCP branch logic) without a login token.

docker cp owui_harness.py open-webui:/tmp/ && docker exec -w /app/backend -e PYTHONPATH=/app/backend \
    -e WEBUI_SECRET_KEY=harness-unused open-webui python3 /tmp/owui_harness.py MODEL [MODEL ...]
"""
import asyncio
import sys
from types import SimpleNamespace

from open_webui.models.config import Config
from open_webui.utils.mcp.client import MCPClient
from open_webui.utils.tools import build_tool_server_headers


async def main(models):
    conns = await Config.get("tool_server.connections", [])
    conn = next(c for c in conns if (c.get("info") or {}).get("id") == "cad")
    user = SimpleNamespace(id="owui-harness", name="harness", email="harness@example.invalid", role="admin")
    req = SimpleNamespace(cookies={}, state=SimpleNamespace(), headers={})
    ok = True
    for model in models:
        meta = {"model_id": model, "chat_id": "owui-harness-chat"}
        headers, _ = await build_tool_server_headers(conn, req, user, server_id="cad", metadata=meta)
        client = MCPClient(server_name="cad")
        await client.connect(conn["url"], headers=headers)
        try:
            specs = await client.list_tool_specs()
            res = await client.call_tool("render_model", {"code": "cube([20,10,5]);", "name": "owui harness"})
            follow = await client.call_tool("render_views", {"view": "top"})   # chat-scoped default model
        finally:
            await client.disconnect()
        kinds = [r["type"] for r in res]
        text = next((r["text"] for r in res if r["type"] == "text"), "")
        ftext = next((r["text"] for r in follow if r["type"] == "text"), "")
        print(f"{model}: {len(specs)} tools, instructions={bool(client.instructions)}, result={kinds}, "
              f"follow-up={[r['type'] for r in follow]}")
        print("   ", text.splitlines()[0])
        print("   ", ftext.splitlines()[0])
        ok &= "Rendered OK" in text and "20 × 10 × 5 mm" in text and "View 'top'" in ftext
    print("OK" if ok else "FAILED")


asyncio.run(main(sys.argv[1:]))
