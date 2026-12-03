"""End-to-end tests for the CAD MCP server (run in a throwaway cad-mcp container with --network host).

docker run --rm --network host --env-file /opt/cad-mcp/.env -v /opt/cad-mcp/tests:/tests:ro \
    -v /opt/cad-mcp/app/reference:/ref:ro cad-mcp:1.0.0 /venv/bin/python /tests/test_mcp.py
"""
import asyncio
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

PORT = os.environ.get("CAD_PORT", "8770")
URL = os.environ.get("CAD_TEST_URL", f"http://127.0.0.1:{PORT}/mcp")
BASE = URL.rsplit("/mcp", 1)[0]
TOKEN = os.environ["CAD_MCP_TOKEN"]
REF = Path(os.environ.get("CAD_TEST_REF", "/app/reference"))
VISION_MODEL = os.environ.get("CAD_TEST_VISION_MODEL", "qwythos-9b-mythos")
TEXT_MODEL = os.environ.get("CAD_TEST_TEXT_MODEL", "qwen3-coder-30b-abliterated")

passed, failed = 0, []


def check(name, cond, detail=""):
    global passed
    if cond:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed.append(name)
        print(f"  FAIL {name}  {detail[:600]}")


async def call(tool, args, headers=None):
    h = {"Authorization": f"Bearer {TOKEN}", **(headers or {})}
    async with streamablehttp_client(URL, headers=h) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool(tool, args)
    text = "\n".join(c.text for c in res.content if c.type == "text")
    images = [c for c in res.content if c.type == "image"]
    return res, text, images


def http(path, token=None):
    req = urllib.request.Request(BASE + path, headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def model_id(text):
    m = re.search(r"model_id ([0-9a-f]{12})", text) or re.search(r"model ([0-9a-f]{12})", text)
    return m.group(1) if m else None


BOX = """/* [Size] */
width = 40; // [10:100]
depth = 30;
height = 20;
wall = 2; // [1:0.2:5]
lid = false;
$fn = 48;
difference() {
  cube([width, depth, height]);
  translate([wall, wall, wall]) cube([width - 2*wall, depth - 2*wall, height]);
}
echo(str("inner volume = ", (width-2*wall)*(depth-2*wall)*(height-wall)));
"""


async def main():
    chat = f"test-chat-{int(time.time())}"
    owui_text = {"X-OWUI-Model": TEXT_MODEL, "X-OWUI-Chat": chat}
    owui_vision = {"X-OWUI-Model": VISION_MODEL, "X-OWUI-Chat": chat}

    print("== protocol")
    h = {"Authorization": f"Bearer {TOKEN}"}
    async with streamablehttp_client(URL, headers=h) as (r, w, _):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            tools = (await s.list_tools()).tools
    names = sorted(t.name for t in tools)
    check("tool list", names == sorted(["render_model", "set_parameters", "render_views", "export_model", "get_model",
                                         "list_models", "openscad_reference"]), str(names))
    check("ctx hidden from schemas", all("ctx" not in json.dumps(t.inputSchema) for t in tools))
    check("instructions sent", bool(init.instructions) and "OpenSCAD" in init.instructions)
    st, _, _ = http("/mcp")
    check("mcp without token -> 401", st == 401, str(st))
    st, _, _ = http("/mcp", token="wrong-token-wrong-token")
    check("mcp with bad token -> 401", st == 401, str(st))

    print("== render (text-only model through OWUI headers)")
    t0 = time.time()
    res, text, imgs = await call("render_model", {"code": BOX, "name": "Test box"}, owui_text)
    mid = model_id(text)
    check("render ok", mid is not None and "Rendered OK" in text, text)
    check("no image for text model", not imgs)
    check("markdown preview for text model", f"![preview]({BASE}/files/{mid}/preview.png)" in text
          or "![preview](" in text, text)
    check("size reported", "40 × 30 × 20 mm" in text, text)
    check("manifold reported", "manifold/watertight" in text, text)
    check("echo captured", "inner volume = 16848" in text, text)
    check("$fn not listed as a parameter", "$fn" not in text, text)
    check("params listed", "width=40 [10:100]" in text and "wall=2 [1:5]" in text, text)
    print(f"       ({time.time() - t0:.1f} s)")
    st, body, hd = http(f"/files/{mid}/preview.png")
    check("preview png served", st == 200 and body[:4] == b"\x89PNG", str(st))
    st, body, hd = http(f"/files/{mid}/model.stl")
    check("stl served as attachment", st == 200 and "attachment" in hd.get("content-disposition", "") and len(body) > 84)
    st, body, _ = http(f"/view/{mid}")
    check("viewer page", st == 200 and mid.encode() in body and b"ThreeMFLoader" in body, str(st))
    for p in ("/static/three/build/three.module.js", "/static/three/build/three.core.js",
              "/static/three/examples/jsm/loaders/3MFLoader.js", "/static/three/examples/jsm/libs/fflate.module.js",
              "/static/three/examples/jsm/controls/OrbitControls.js", "/static/three/examples/jsm/loaders/STLLoader.js",
              "/static/three/examples/jsm/utils/BufferGeometryUtils.js"):
        st, _, _ = http(p)
        check(f"static {p.rsplit('/', 1)[-1]}", st == 200, str(st))
    st, _, _ = http("/static/../server.py")
    check("static traversal blocked", st == 404, str(st))
    st, _, _ = http(f"/files/{mid}/meta.json")
    check("meta.json not served", st == 404, str(st))

    print("== vision model gets the image")
    res, text, imgs = await call("render_views", {"view": "iso"}, owui_vision)
    check("render_views defaults to the chat's last model", model_id(text) == mid, text)
    check("image for vision model", len(imgs) == 1 and imgs[0].mimeType == "image/png", text)

    print("== no OWUI headers (plain MCP client) gets the image")
    res, text, imgs = await call("render_views", {"model_id": mid, "azimuth": 200, "elevation": -20})
    check("custom angle view", len(imgs) == 1 and "az200_elm20" in text, text)

    print("== set_parameters")
    res, text, imgs = await call("set_parameters", {"parameters": {"width": 80, "lid": True}}, owui_text)
    mid2 = re.search(r"-> new model - model_id ([0-9a-f]{12})", text)
    mid2 = mid2.group(1) if mid2 else model_id(text.split("\n", 1)[0].split("->")[-1])
    check("re-rendered with new width", "80 × 30 × 20 mm" in text and mid2 and mid2 != mid, text)
    res, text, _ = await call("set_parameters", {"parameters": "{\"depth\": 45}"}, owui_text)
    check("parameters as JSON string", "80 × 45 × 20 mm" in text, text)
    res, text, _ = await call("set_parameters", {"parameters": {"nonsense": 3}}, owui_text)
    check("unknown parameter rejected", "Unknown parameter" in text, text)

    print("== export / get / list")
    res, text, _ = await call("export_model", {"format": "obj"}, owui_text)
    url = re.search(r"(http\S+model\.obj)", text)
    check("export obj", url is not None, text)
    if url:
        st, body, _ = http(url.group(1)[url.group(1).index("/files/"):])
        check("obj downloadable", st == 200 and b"v " in body[:2000], str(st))
    res, text, _ = await call("export_model", {"format": "svg"}, owui_text)
    check("2D format refused for 3D model", "not available" in text, text)
    res, text, _ = await call("get_model", {}, owui_text)
    check("get_model returns code", "```openscad" in text and "difference()" in text, text)
    res, text, _ = await call("list_models", {"limit": 5}, owui_text)
    check("list_models shows chat models", text.count("viewer:") >= 3, text)
    res, text, _ = await call("list_models", {}, {"X-OWUI-Chat": "some-other-chat"})
    check("list_models scoped to chat", "No models yet in this chat" in text, text)

    print("== errors")
    res, text, _ = await call("render_model", {"code": "cube(5);\ntranslate([1,2,3] cube(4);\n"}, owui_text)
    check("syntax error reported with line", "FAILED" in text and "line 2" in text, text)
    res, text, _ = await call("render_model", {"code": "cuboid([10,10,10], rounding=2);"}, owui_text)
    check("missing include hint", "FAILED" in text and "include <BOSL2/std.scad>" in text, text)
    res, text, _ = await call("render_model", {"code": "```openscad\ncube(3);\n```"}, owui_text)
    check("code fences stripped", "Rendered OK" in text, text)
    res, text, _ = await call("render_model", {"code": "difference(){cube(1); cube(3, center=true);}"}, owui_text)
    check("empty geometry is an error", "FAILED" in text, text)
    res, text, _ = await call("render_model", {"code": "translate([0,0,-5]) cube(10);"}, owui_text)
    check("not-on-plate note", "not sitting on the build plate" in text, text)
    res, text, _ = await call("render_views", {"model_id": "zzz"}, owui_text)
    check("bad id message", "unknown model_id" in text, text)
    pyish = ("width = 80;\n$fn = 64;\ninclude <BOSL2/std.scad>;\nback_angle = 65;\n"
             "back_height = 50 * cos(back_angle * pi / 180);\n"
             "back_piece = rotate([back_angle, 0, 0])\n    cube([width, 10, back_height]);\n"
             "difference() { cube([width, 20, 50], center=[0,0,25]); back_piece; }\n")
    res, text, _ = await call("render_model", {"code": pyish}, owui_text)
    check("source line quoted", "| back_piece = rotate" in text, text)
    check("shapes-are-not-values hint", "Shapes are not values" in text and "line 6" in text, text)
    check("pi / degrees hint", "trig functions take degrees" in text, text)
    check("center hint", "`center` only takes true/false" in text, text)
    check("no repeat note on first failure", "exactly the same code" not in text, text)
    res, text, _ = await call("render_model", {"code": pyish}, owui_text)
    check("repeat failure noticed", "exactly the same code" in text, text)
    res, text, _ = await call("render_model", {"code": '// and or not in a comment\nlabel = "x or y";\ncube(5);'}, owui_text)
    check("no false lint on comments/strings", "Rendered OK" in text, text)

    print("== piece analysis + reply links")
    res, text, _ = await call("render_model", {"code": BOX, "name": "Test box"}, owui_text)
    check("one solid piece", "One solid piece." in text, text)
    check("reply line with real links", re.search(r"\*\*Test box\*\* - 40 × 30 × 20 mm - \[Open 3D viewer\]\(http\S+/view/[0-9a-f]{12}\) · \[STL\]", text) is not None, text)
    res, text, _ = await call("render_model", {"code": "cube(10); translate([30,0,0]) cube(5); translate([0,40,0]) sphere(3,$fn=24);"}, owui_text)
    check("separate pieces warned", "3 separate pieces" in text and "1.00" in text, text)
    res, text, _ = await call("render_model", {"code": "difference(){ sphere(20,$fn=48); sphere(15,$fn=48); }"}, owui_text)
    check("internal cavity reported", "One solid piece with 1 closed internal cavity" in text, text)
    res, text, _ = await call("render_model", {"code": "cube(10); translate([10,0,0]) cube(10);"}, owui_text)
    check("touching cubes = one piece", "One solid piece." in text, text)

    print("== 3MF is slicer-friendly")
    import io
    import zipfile

    def model_xml(mid_):
        st_, body_, _ = http(f"/files/{mid_}/model.3mf")
        z = zipfile.ZipFile(io.BytesIO(body_))
        return z.read(next(n for n in z.namelist() if n.endswith("3dmodel.model"))).decode()

    res, text, _ = await call("render_model", {"code": "difference(){cube(20); translate([10,10,-1]) cylinder(h=22,r=5,$fn=32);}"}, owui_text)
    x = model_xml(model_id(text))
    check("uncolored model: 3MF has no materials", "basematerials" not in x and "p1=" not in x and x.count("<triangle") > 50,
          x[:400])
    res, text, _ = await call("render_model", {"code": 'color("red") cube(10); translate([12,0,0]) difference(){ cube(10); translate([5,5,-1]) cylinder(h=12,r=3,$fn=8);}'}, owui_text)
    x = model_xml(model_id(text))
    bases = [c.upper() for c in re.findall(r'displaycolor="(#[0-9A-Fa-f]{6})', x)]
    check("mixed model: default + red only, cut colour gone", bases == ["#F9D72C", "#FF0000"] and "1 colour" in text, f"{bases} {text}")
    tris = re.findall(r"<triangle [^>]*>", x)
    check("mixed model: all p1 refs valid", all(int(p) < len(bases) for t in tris for p in re.findall(r'p1="(\d+)"', t)))
    res, text, _ = await call("render_model", {"code": 'difference(){ color("blue") cube(10); color("red") translate([5,5,-1]) cylinder(h=12,r=3,$fn=8);}'}, owui_text)
    x = model_xml(model_id(text))
    check("coloured cutter keeps its colour", sorted([c.upper() for c in re.findall(r'displaycolor="(#[0-9A-Fa-f]{6})', x)]) == ["#0000FF", "#F9D72C", "#FF0000"], x[:600])

    print("== 2D design")
    res, text, imgs = await call("render_model", {"code": "difference(){square([60,40]); translate([30,20]) circle(d=10,$fn=48);}",
                                                  "name": "plate 2d"}, owui_vision)
    m2d = model_id(text)
    check("2D render", "2D shape" in text and "SVG" in text and "DXF" in text and len(imgs) == 1, text)
    res, text, _ = await call("export_model", {"format": "pdf", "model_id": m2d}, owui_vision)
    check("2D pdf export", "model.pdf" in text, text)

    print("== reference")
    res, text, _ = await call("openscad_reference", {"topic": "nope"})
    check("reference topics list", "bosl2" in text and "threads_screws" in text, text)
    res, text, _ = await call("openscad_reference", {"topic": "screws"})
    check("reference alias", "screw_hole" in text, text)

    print("== reference code blocks render (BOSL2 names valid)")
    blocks = []
    for f in ("examples.md", "threads_screws.md", "text_fonts.md", "bosl2.md"):
        for i, b in enumerate(re.findall(r"```openscad\n(.*?)```", (REF / f).read_text(), re.S)):
            blocks.append((f"{f}#{i + 1}", b))
    for label, b in blocks:   # every ```openscad block must work exactly as written (models copy them)
        t0 = time.time()
        res, text, _ = await call("render_model", {"code": b, "name": label}, {"X-CAD-Images": "0", "X-OWUI-Chat": chat + "-ref"})
        bad = [ln for ln in text.splitlines() if "unknown module" in ln or "unknown function" in ln or "ERROR" in ln]
        check(f"{label} ({time.time() - t0:.1f}s)", "Rendered OK" in text and not bad, text if not bad else "\n".join(bad))

    print(f"\n{passed} passed, {len(failed)} failed")
    if failed:
        print("FAILED:", ", ".join(failed))
        sys.exit(1)


asyncio.run(main())
