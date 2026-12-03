"""Apply the exported Open WebUI setup to a fresh Open WebUI. Run INSIDE the open-webui container, after an admin
account exists (install.sh does this):
  docker exec -w /app/backend -e PYTHONPATH=/app/backend -e WEBUI_SECRET_KEY=installer-process-unused \
      open-webui python3 /tmp/replicate/owui_import.py /tmp/replicate
DIR holds owui_export.json, functions/*.py, tools/*.py and the two installer scripts from the source server.
- functions and tools go in through Open WebUI's own create/update code (install_owui_function.py / install_owui_tool.py,
  which also pip-install their requirements), owned by the first admin
- settings are upserted as exported; custom models (e.g. "Aria") are added if missing, owned by the first admin
- public ("user:*") read grants are added for those models
Restart the container afterwards so cached settings are re-read."""
import json
import sqlite3
import subprocess
import sys
import time
import uuid

D = sys.argv[1]
DB = "/app/backend/data/webui.db"
x = json.load(open(f"{D}/owui_export.json", encoding="utf-8"))
c = sqlite3.connect(DB, timeout=60)
admin = c.execute("select id from user where role = 'admin' order by created_at limit 1").fetchone()
c.close()
if not admin:
    sys.exit("no admin account yet")
admin = admin[0]
now = int(time.time())


def run(*args):
    r = subprocess.run([sys.executable, *args], capture_output=True, text=True)
    out = [ln for ln in (r.stdout + r.stderr).splitlines()
           if ln.strip() and not ln.startswith(("WARNING: Running pip", "[notice]"))]
    print("   " + "\n   ".join(out[-4:]))
    if r.returncode:
        sys.exit(f"failed: {args}")


# 1) Open WebUI's own installers (separate processes that write the DB): no connection of ours may be open meanwhile
for f in x["functions"]:
    print(f"function {f['id']} ({f['name']})")
    run(f"{D}/install_owui_function.py", f["id"], f["name"], f"{D}/functions/{f['id']}.py")
for t in x["tools"]:
    print(f"tool {t['id']} ({t['name']})")
    run(f"{D}/install_owui_tool.py", t["id"], t["name"], f"{D}/tools/{t['id']}.py")

# 2) direct edits, one transaction
db = sqlite3.connect(DB, timeout=60)
for f in x["functions"]:
    db.execute("update function set is_active = ?, is_global = ? where id = ?", (f["is_active"], f["is_global"], f["id"]))
    if f.get("valves"):
        db.execute("update function set valves = ? where id = ?", (f["valves"], f["id"]))
for t in x["tools"]:
    if t.get("valves"):
        db.execute("update tool set valves = ? where id = ?", (t["valves"], t["id"]))

n = 0
for key, value in x["config"].items():
    if db.execute("update config set value = ?, updated_at = ? where key = ?", (value, now, key)).rowcount == 0:
        db.execute("insert into config (key, value, updated_at) values (?, ?, ?)", (key, value, now))
    n += 1
print(f"settings: {n} applied")

cols = {r[1] for r in db.execute("pragma table_info(model)")}
for m in x["models"]:
    if db.execute("select 1 from model where id = ?", (m["id"],)).fetchone():
        print(f"model {m['id']}: already there, left as is")
        continue
    row = {"id": m["id"], "user_id": admin, "base_model_id": m["base_model_id"], "name": m["name"], "params": m["params"],
           "meta": m["meta"], "is_active": m["is_active"], "created_at": now, "updated_at": now}
    row = {k: v for k, v in row.items() if k in cols}
    db.execute(f"insert into model ({', '.join(row)}) values ({', '.join('?' * len(row))})", list(row.values()))
    print(f"model {m['id']} ({m['name']}) added")

gcols = {r[1] for r in db.execute("pragma table_info(access_grant)")}
for g in x["grants"]:
    if db.execute("select 1 from access_grant where resource_type = ? and resource_id = ? and principal_type = ? "
                  "and principal_id = ? and permission = ?", tuple(g.values())).fetchone():
        continue
    row = dict(g, id=str(uuid.uuid4()), created_at=now)
    row = {k: v for k, v in row.items() if k in gcols}
    db.execute(f"insert into access_grant ({', '.join(row)}) values ({', '.join('?' * len(row))})", list(row.values()))
    print(f"grant: everyone can use {g['resource_type']} {g['resource_id']}")
db.commit()
print("done")
