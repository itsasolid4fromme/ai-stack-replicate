"""Drive a real llama-router model through the CAD MCP tools the way Open WebUI does (native tool calling).

docker run --rm --network host --env-file /opt/cad-mcp/.env -v /opt/cad-mcp/tests:/tests:ro cad-mcp:1.0.0 \
    /venv/bin/python /tests/agent_loop.py MODEL "prompt" [vision]
"""
import asyncio
import json
import os
import sys
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

MCP_URL = f"http://127.0.0.1:{os.environ.get('CAD_PORT', '8770')}/mcp"
LLM_URL = "http://127.0.0.1:8081/v1/chat/completions"
TOKEN = os.environ["CAD_MCP_TOKEN"]


async def main(model: str, prompt: str, vision: bool):
    headers = {"Authorization": f"Bearer {TOKEN}", "X-OWUI-Model": model, "X-OWUI-Chat": f"agent-{int(time.time())}"}
    async with streamablehttp_client(MCP_URL, headers=headers) as (r, w, _):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            tools = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                       "parameters": t.inputSchema}} for t in (await s.list_tools()).tools]
            messages = [{"role": "system", "content": f'MCP server "cad" instructions:\n{init.instructions}'},
                        {"role": "user", "content": prompt}]
            t_start = time.time()
            async with httpx.AsyncClient(timeout=900) as http:
                for step in range(8):
                    t0 = time.time()
                    resp = await http.post(LLM_URL, json={"model": model, "messages": messages, "tools": tools})
                    resp.raise_for_status()
                    msg = resp.json()["choices"][0]["message"]
                    calls = msg.get("tool_calls") or []
                    print(f"--- step {step + 1} ({time.time() - t0:.0f}s) tool_calls={[c['function']['name'] for c in calls]}")
                    messages.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
                    if not calls:
                        print("FINAL ANSWER:\n" + (msg.get("content") or "")[:3000])
                        break
                    images = []
                    for c in calls:
                        args = json.loads(c["function"]["arguments"] or "{}")
                        shown = {k: (v if k != "code" else f"<{len(v)} chars>") for k, v in args.items()}
                        print(f"    call {c['function']['name']}({json.dumps(shown)[:300]})")
                        if "code" in args:
                            print("    code:\n      " + args["code"].replace("\n", "\n      "))
                        res = await s.call_tool(c["function"]["name"], args)
                        text = "\n".join(x.text for x in res.content if x.type == "text")
                        images += [f"data:{x.mimeType};base64,{x.data}" for x in res.content if x.type == "image"]
                        print("    result: " + text[:700].replace("\n", "\n            "))
                        messages.append({"role": "tool", "tool_call_id": c["id"], "content": text})
                    if images and vision:   # what Open WebUI does with tool images for chat-completions providers
                        messages.append({"role": "user", "content": [{"type": "image_url", "image_url": {"url": u}} for u in images]})
            print(f"=== total {time.time() - t_start:.0f}s")


asyncio.run(main(sys.argv[1], sys.argv[2], len(sys.argv) > 3 and sys.argv[3] == "vision"))
