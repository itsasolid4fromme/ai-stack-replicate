# CAD MCP server (OpenSCAD) — ubusrv

An MCP server that lets a chat model design 3D-printable parts with OpenSCAD. Built for Open WebUI, and works
with any other MCP client.

- **Engine:** OpenSCAD 2026.11.23 nightly with the Manifold backend (most parts render in under a second).
- **Libraries:** BOSL2 @1351a9f7 and MCAD @bd0a7ba3.
- **Outputs:** headless PNG previews, a three.js viewer page, and STL / 3MF / OBJ / OFF / AMF / WRL. 2D designs export as SVG / DXF / PDF.

| | |
|---|---|
| Container | `cad-mcp` (docker compose in `/opt/cad-mcp`, host network, read-only rootfs, 8 GB / 8 CPU cap, uid 10770) |
| MCP endpoint | `http://ubusrv.ho.me:8770/mcp` (streamable HTTP, `Authorization: Bearer $CAD_MCP_TOKEN` from `.env`) |
| Files / viewer | `http://ubusrv.ho.me:8770/files/<id>/...`, `/view/<id>`. Public on the LAN, protected only by the random 48-bit model id. |
| Data | `/opt/cad-mcp/data/models/<id>/`, purged after `CAD_KEEP_DAYS` (90) |
| Open WebUI | Tool server `cad` ("CAD (OpenSCAD)") in `tool_server.connections`, admin-only |

## Tools
| Tool | What it does |
|---|---|
| `render_model(code, name, parameters)` | Renders the code. Returns the size, a manifold check, a separate-pieces warning, volume/weight, customizer parameters, a 4-view preview and links |
| `set_parameters(parameters, model_id?)` | Re-renders with new values for the top-level variables (customizer `-D` overrides) |
| `render_views(model_id?, view, azimuth, elevation, show_edges)` | Draws other angles (`sheet`, iso/front/back/left/right/top/bottom, or a custom camera) |
| `export_model(format, model_id?)` | Gives a download link for any supported format |
| `get_model(model_id?)` | Returns the source plus details, to continue editing in a new chat |
| `list_models(limit, all_chats)` | Lists recent models (scoped to the current chat) |
| `openscad_reference(topic)` | overview, bosl2, threads_screws, text_fonts, printing, examples. Every snippet in these renders as written (checked by the tests) |

`model_id` defaults to the latest model in the current chat. Open WebUI sends the chat id in the `X-OWUI-Chat` header.

## Open WebUI integration details
- **Connection headers:** the connection passes `X-OWUI-Model: {{MODEL_ID}}` and `X-OWUI-Chat: {{CHAT_ID}}`.
- **Preview images:** whether the preview goes back as an MCP *image* depends on the calling model.
  - **Vision models:** the llama router reports `input_modalities` with "image". The image is shown in the chat and the model sees it.
  - **Text-only models:** the tool returns text only, including a `![preview](http://ubusrv.ho.me:8770/...)` line for the model to copy. Open WebUI would otherwise send the image to the model, and llama.cpp rejects images for models without an mmproj.
- **Overrides:** `CAD_VISION_MODELS` / `CAD_TEXT_MODELS` (comma lists) in `.env`, or `CAD_IMAGE_MODE=always|never`.
- **Mixed content:** that markdown preview is a plain-HTTP LAN URL. It will not load on an HTTPS page (https://chatter.net) or from outside the LAN. Download links work on the LAN. Vision-model previews work everywhere.
- **Server instructions:** the MCP server's instructions (OpenSCAD rules) are injected into the system prompt by Open WebUI.
- **3MF colours:** 3MF downloads are made slicer-friendly. OpenSCAD's placeholder colour on cut faces is removed, and uncoloured models get no materials. Colours set with `color()` are kept for multi-colour printing.
- **Failure feedback:** failed renders quote the offending source lines and add hints for common Python/JS-isms (e.g. `x = cube()`, `pi`, `center=[..]`, `+=`). A repeated identical failure is flagged.

## Use in Open WebUI
Turn on **CAD (OpenSCAD)** in a chat's tool menu, or tick it under Workspace → Models → (model) → Tools to make it default. Native function calling is the default in this OWUI.

Tested models:
- `qwen3-coder-30b-abliterated` follows the tool contract best (reply with preview and links).
- `qwythos-9b-mythos` (vision) iterates using the previews, but designs crude geometry.

Bigger models design better.

To let non-admin users use it: `sudo python3 /opt/cad-mcp/owui_register.py --public`.

## Maintenance
```sh
cd /opt/cad-mcp
docker compose up -d --build          # rebuild / restart (image cad-mcp:1.0.0)
docker logs -f cad-mcp
sudo python3 owui_register.py         # (re)write the OWUI connection from .env (e.g. after changing the token)
sudo python3 owui_register.py --remove
# end-to-end tests (80 checks, ~1 min):
docker run --rm --network host --env-file .env -v /opt/cad-mcp/tests:/tests:ro cad-mcp:1.0.0 /venv/bin/python -W ignore /tests/test_mcp.py
# drive a real router model through the tools (like OWUI does):
docker run --rm --network host --env-file .env -v /opt/cad-mcp/tests:/tests:ro cad-mcp:1.0.0 /venv/bin/python -W ignore /tests/agent_loop.py MODEL "prompt" [vision]
```
- **Change the token:** put a new `CAD_MCP_TOKEN` in `.env`, then `docker compose up -d` and `sudo python3 owui_register.py`.
- **Updating pins:** OpenSCAD is pinned by image digest in the Dockerfile; BOSL2, MCAD and three.js are pinned by commit, version and sha512. Bump them there, rebuild, and run the tests.
- **Other MCP clients (Cline, Continue, Claude):** use URL `http://ubusrv.ho.me:8770/mcp` with header `Authorization: Bearer <token>`. Add `X-CAD-Images: off` for text-only models.
- **Backup:** OWUI DB before registration is at `/var/lib/docker/volumes/open-webui/_data/webui.db.bak-20261126-pre-cad-mcp`.
