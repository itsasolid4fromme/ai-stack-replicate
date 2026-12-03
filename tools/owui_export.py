#!/usr/bin/env python3
"""Run as root on the SOURCE server (export-payload.sh pipes it over ssh). Prints JSON with the Open WebUI settings
worth replicating: connection / image-generation / UI settings, the pipe functions, the tool, and the custom
model rows (e.g. "Aria"). Read-only. Secrets and per-site things are left out:
  - any setting whose name holds key/token/secret/password and is not empty
  - tool_server.connections (the cad server is registered fresh by install.sh with a new token; the ssh MCP
    server is deliberately not replicated)
  - users, chats, files, knowledge, notes, memories, groups, OAuth/LDAP, webui.url
Access grants are kept only when they are public ("user:*"); grants to specific users/groups can't carry over."""
import json
import re
import sqlite3
import sys

DB = sys.argv[1] if len(sys.argv) > 1 else "/var/lib/docker/volumes/open-webui/_data/webui.db"
PREFIXES = ("ollama.", "openai.", "direct.", "models.", "image_generation.", "images.", "code_execution.",
            "code_interpreter.", "memories.", "task.", "audio.stt.whisper_model")
UI_KEYS = {"ui.enable_signup", "ui.default_user_role", "ui.enable_community_sharing", "ui.enable_message_rating"}
SECRET = re.compile(r"key|token|secret|password", re.I)

db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
config = {}
for key, value in db.execute("select key, value from config"):
    if not (key.startswith(PREFIXES) or key in UI_KEYS):
        continue
    if SECRET.search(key.split(".")[-1]) and value not in ('""', "[]", '[""]', "null", None, "{}"):
        print(f"skipping non-empty secret setting {key}", file=sys.stderr)
        continue
    config[key] = value

functions = [dict(zip(("id", "name", "type", "content", "meta", "valves", "is_active", "is_global"), r))
             for r in db.execute("select id, name, type, content, meta, valves, is_active, is_global from function")]
tools = [dict(zip(("id", "name", "content", "meta", "valves"), r))
         for r in db.execute("select id, name, content, meta, valves from tool")]
models = [dict(zip(("id", "base_model_id", "name", "params", "meta", "is_active"), r))
          for r in db.execute("select id, base_model_id, name, params, meta, is_active from model")]
grants = [dict(zip(("resource_type", "resource_id", "principal_type", "principal_id", "permission"), r))
          for r in db.execute("select resource_type, resource_id, principal_type, principal_id, permission "
                              "from access_grant where principal_type = 'user' and principal_id = '*'")]
model_ids = {m["id"] for m in models}
grants = [g for g in grants if g["resource_type"] != "model" or g["resource_id"] in model_ids]

json.dump({"config": config, "functions": functions, "tools": tools, "models": models, "grants": grants},
          sys.stdout, indent=1, ensure_ascii=False)
print(f"exported {len(config)} settings, {len(functions)} functions, {len(tools)} tools, {len(models)} models, "
      f"{len(grants)} public grants", file=sys.stderr)
