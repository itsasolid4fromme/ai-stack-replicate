"""Install or update an Open WebUI tool from a .py file, using Open WebUI's own create/update code path
(replace_imports -> load_tool_module_by_id (installs frontmatter requirements) -> get_tool_specs -> Tools.insert/update).
Run INSIDE the open-webui container:  python3 install_owui_tool.py TOOL_ID "Display Name" /path/to/tool.py"""
import asyncio, sqlite3, sys

from open_webui.models.tools import ToolForm, ToolMeta, Tools
from open_webui.utils.plugin import load_tool_module_by_id, replace_imports
from open_webui.utils.tools import get_tool_specs


async def main(tool_id: str, name: str, path: str):
    content = replace_imports(open(path).read())
    module, frontmatter, _ = await load_tool_module_by_id(tool_id, content=content)
    specs = get_tool_specs(module)
    meta = ToolMeta(description=frontmatter.get("description"), manifest=frontmatter,
                    has_user_valves=hasattr(module, "UserValves"))
    form = ToolForm(id=tool_id, name=name, content=content, meta=meta, access_grants=[])
    existing = await Tools.get_tool_by_id(tool_id)
    if existing is None:
        uid = sqlite3.connect("/app/backend/data/webui.db").execute(
            "select id from user where role='admin' order by created_at limit 1").fetchone()[0]
        tool = await Tools.insert_new_tool(uid, form, specs, module=module)
        print("inserted:", tool.id if tool else None)
    else:
        form.access_grants = None  # keep existing grants
        updated = {**form.model_dump(exclude={"id", "access_grants"}), "specs": specs}
        tool = await Tools.update_tool_by_id(tool_id, updated, user_id=existing.user_id, module=module)
        print("updated:", tool.id if tool else None)
    print(f"{len(specs)} functions:", ", ".join(s["name"] for s in specs))


asyncio.run(main(*sys.argv[1:4]))
