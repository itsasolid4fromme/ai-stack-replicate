"""Install or update an Open WebUI function (pipe/filter/action) from a .py file through Open WebUI's own code path
(replace_imports -> load_function_module_by_id (installs frontmatter requirements) -> Functions.insert/update),
and make sure it is active. Run INSIDE the open-webui container:
  python3 install_owui_function.py FUNCTION_ID "Display Name" /path/to/function.py"""
import asyncio, sqlite3, sys

from open_webui.models.functions import FunctionForm, FunctionMeta, Functions
from open_webui.utils.plugin import load_function_module_by_id, replace_imports


async def main(fid: str, name: str, path: str):
    content = replace_imports(open(path).read())
    _inst, ftype, frontmatter, module = await load_function_module_by_id(fid, content=content)
    meta = FunctionMeta(description=frontmatter.get("description"), manifest=frontmatter)
    form = FunctionForm(id=fid, name=name, content=content, meta=meta)
    existing = await Functions.get_function_by_id(fid)
    if existing is None:
        uid = sqlite3.connect("/app/backend/data/webui.db").execute(
            "select id from user where role='admin' order by created_at limit 1").fetchone()[0]
        f = await Functions.insert_new_function(uid, ftype, form, module=module)
        print("inserted:", f.id if f else None, "type:", ftype)
    else:
        f = await Functions.update_function_by_id(fid, form.model_dump(exclude={"id", "commit_message"}),
                                                  user_id=existing.user_id, module=module)
        print("updated:", f.id if f else None)
    f = await Functions.get_function_by_id(fid)
    if not f.is_active:
        f = await Functions.update_function_by_id(fid, {"is_active": True})
    print(f"active={f.is_active} global={f.is_global} name={f.name!r}")
    if hasattr(_inst, "pipes"):
        p = _inst.pipes()
        print("models:", [f"{fid}.{m['id']} = {getattr(_inst, 'name', '')}{m['name']}" for m in p])


asyncio.run(main(*sys.argv[1:4]))
