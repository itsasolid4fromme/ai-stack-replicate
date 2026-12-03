#!/usr/bin/env python3
"""Add / update / remove the CAD MCP server in Open WebUI's tool-server connections.

Open WebUI 0.12 reads `tool_server.connections` from its DB on every request, so no restart is needed.
Run as root on ubusrv:   sudo python3 /opt/cad-mcp/owui_register.py [--remove] [--public]
  --public   also let non-admin users (e.g. Hannah) use it (default: admins only)
"""
import json
import sqlite3
import sys
import time

DB = "/var/lib/docker/volumes/open-webui/_data/webui.db"
ENV = "/opt/cad-mcp/.env"
KEY = "tool_server.connections"
SERVER_ID = "cad"


def read_env() -> dict:
    out = {}
    with open(ENV) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k] = v
    return out


def main() -> None:
    remove = "--remove" in sys.argv
    public = "--public" in sys.argv
    env = read_env()
    entry = {
        "url": f"http://127.0.0.1:{env.get('CAD_PORT', '8770')}/mcp",
        "path": "",
        "type": "mcp",
        "auth_type": "bearer",
        "headers": {"X-OWUI-Model": "{{MODEL_ID}}", "X-OWUI-Chat": "{{CHAT_ID}}"},
        "key": env["CAD_MCP_TOKEN"],
        "config": {
            "enable": True,
            "function_name_filter_list": "",
            "access_grants": [{"principal_type": "user", "principal_id": "*", "permission": "read"}] if public else [],
        },
        "info": {
            "id": SERVER_ID,
            "name": "CAD (OpenSCAD)",
            "description": "Design 3D-printable parts with OpenSCAD: render with preview, tweak parameters, "
                           "export STL / 3MF / SVG / DXF.",
        },
        "spec_type": "url",
        "spec": "",
    }
    con = sqlite3.connect(DB, timeout=30)
    row = con.execute("select value from config where key = ?", (KEY,)).fetchone()
    conns = json.loads(row[0]) if row and row[0] else []
    before = len(conns)
    conns = [c for c in conns if (c.get("info") or {}).get("id") != SERVER_ID]
    replaced = before != len(conns)
    if not remove:
        conns.append(entry)
    now = int(time.time())
    if row:
        con.execute("update config set value = ?, updated_at = ? where key = ?", (json.dumps(conns), now, KEY))
    else:
        con.execute("insert into config (key, value, updated_at) values (?, ?, ?)", (KEY, json.dumps(conns), now))
    con.commit()
    con.close()
    action = "removed" if remove else ("updated" if replaced else "added")
    print(f"{action} '{SERVER_ID}'. Connections now: " + ", ".join(
        f"{(c.get('info') or {}).get('id')} ({c.get('type')} {c.get('url')})" for c in conns))


if __name__ == "__main__":
    main()
