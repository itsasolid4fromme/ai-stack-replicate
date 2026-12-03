"""CAD MCP server: OpenSCAD modelling for Open WebUI (and any other MCP client).

Streamable HTTP MCP endpoint at /mcp (bearer token), plus plain HTTP routes for
the generated files (/files/<id>/<file>) and a three.js viewer (/view/<id>).
Model ids are random 48-bit hex strings, so the file links work as capability URLs.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import signal
import struct
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import numpy as np
import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ImageContent, TextContent, ToolAnnotations
from PIL import Image, ImageDraw, ImageFont
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response

VERSION = "1.0.0"

# --------------------------------------------------------------------------- config

def _env_list(name: str) -> set[str]:
    return {x.strip() for x in os.environ.get(name, "").split(",") if x.strip()}


DATA_DIR = Path(os.environ.get("CAD_DATA_DIR", "/data"))
MODELS_DIR = DATA_DIR / "models"
APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
REF_DIR = APP_DIR / "reference"

TOKEN = os.environ.get("CAD_MCP_TOKEN", "")
HOST = os.environ.get("CAD_HOST", "0.0.0.0")
PORT = int(os.environ.get("CAD_PORT", "8770"))
PUBLIC_URL = os.environ.get("CAD_PUBLIC_URL", f"http://localhost:{PORT}").rstrip("/")
OPENSCAD = os.environ.get("CAD_OPENSCAD", "/usr/local/bin/openscad")
RENDER_TIMEOUT = int(os.environ.get("CAD_RENDER_TIMEOUT", "200"))   # geometry pass, seconds
STEP_TIMEOUT = int(os.environ.get("CAD_STEP_TIMEOUT", "90"))        # each preview / export pass
MAX_CONCURRENT = int(os.environ.get("CAD_MAX_CONCURRENT", "2"))
KEEP_DAYS = int(os.environ.get("CAD_KEEP_DAYS", "90"))
MAX_CODE = int(os.environ.get("CAD_MAX_CODE_BYTES", "262144"))
COLORSCHEME = os.environ.get("CAD_COLORSCHEME", "Tomorrow")
LLAMA_MODELS_URL = os.environ.get("CAD_LLAMA_MODELS_URL", "http://127.0.0.1:8081/models")
IMAGE_MODE = os.environ.get("CAD_IMAGE_MODE", "auto").lower()       # auto | always | never
VISION_MODELS = _env_list("CAD_VISION_MODELS")                       # force image results
TEXT_MODELS = _env_list("CAD_TEXT_MODELS")                           # force link-only results
PLA_DENSITY = 1.24  # g/cm3

log = logging.getLogger("cad-mcp")
logging.basicConfig(level=os.environ.get("CAD_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")

ID_RE = re.compile(r"^[0-9a-f]{12}$")
FILE_RE = re.compile(r"^[a-z0-9_]+\.(stl|3mf|obj|off|amf|wrl|svg|dxf|pdf|png|scad|json)$")
VAR_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_]*$")

FORMATS_3D = ("stl", "3mf", "obj", "off", "amf", "wrl")
FORMATS_2D = ("svg", "dxf", "pdf")
MIME = {
    "stl": "model/stl", "3mf": "model/3mf", "obj": "model/obj", "off": "text/plain", "amf": "application/xml",
    "wrl": "model/vrml", "svg": "image/svg+xml", "dxf": "image/vnd.dxf", "pdf": "application/pdf",
    "png": "image/png", "scad": "text/plain; charset=utf-8", "json": "application/json",
}

# name: (gimbal rotation x,y,z for --camera, projection)
VIEWS = {
    "iso": ((55, 0, 25), "p"),
    "front": ((90, 0, 0), "o"),
    "back": ((90, 0, 180), "o"),
    "left": ((90, 0, 270), "o"),
    "right": ((90, 0, 90), "o"),
    "top": ((0, 0, 0), "o"),
    "bottom": ((180, 0, 0), "o"),
}
SHEET_VIEWS = ("iso", "front", "right", "top")

_render_sem = asyncio.Semaphore(MAX_CONCURRENT)
_index: dict[str, dict] = {}          # model id -> meta
_router_cache: dict[str, Any] = {"at": 0.0, "caps": {}}

# --------------------------------------------------------------------------- helpers


def _font(size: int) -> ImageFont.ImageFont:
    for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            continue
    return ImageFont.load_default()


def new_id() -> str:
    while True:
        mid = secrets.token_hex(6)
        if mid not in _index and not (MODELS_DIR / mid).exists():
            return mid


def slugify(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", name or "").strip("-").lower()
    return s[:40] or "model"


def strip_fences(code: str) -> str:
    code = code.strip()
    m = re.match(r"^```[A-Za-z0-9_+-]*\s*\n(.*?)\n?```\s*$", code, re.S)
    return m.group(1) if m else code


def scad_literal(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            raise ValueError("numbers must be finite")
        return repr(v)
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(scad_literal(x) for x in v) + "]"
    if v is None:
        return "undef"
    raise ValueError(f"unsupported value type {type(v).__name__}")


def parse_overrides(parameters: Any) -> dict[str, Any]:
    if parameters in (None, "", {}):
        return {}
    if isinstance(parameters, str):
        try:
            parameters = json.loads(parameters)
        except json.JSONDecodeError as e:
            raise ValueError(f"parameters must be a JSON object like {{\"width\": 40}} ({e})")
    if not isinstance(parameters, dict):
        raise ValueError('parameters must be an object like {"width": 40, "lid": true}')
    out = {}
    for k, v in parameters.items():
        if not VAR_RE.match(str(k)):
            raise ValueError(f"invalid variable name {k!r}")
        scad_literal(v)  # validate
        out[str(k)] = v
    return out


def define_args(overrides: dict[str, Any]) -> list[str]:
    args = []
    for k, v in overrides.items():
        args += ["-D", f"{k}={scad_literal(v)}"]
    return args


def clean_messages(text: str, max_lines: int = 40) -> dict[str, list[str]]:
    """Split OpenSCAD stderr into errors / warnings / echo lines, without container paths."""
    out: dict[str, list[str]] = {"errors": [], "warnings": [], "echo": []}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        line = re.sub(r"in file [^,]*?/(model|preview|export)\.scad, ", "", line)
        line = re.sub(r"in file (model|preview|export)\.scad, ", "", line)
        line = line.replace("/work/", "").replace(str(MODELS_DIR) + "/", "")
        if line.startswith("ECHO:"):
            bucket = "echo"
        elif line.startswith(("ERROR:", "Parser error", "Can't parse", "Current top level object is empty")):
            bucket = "errors"
        elif line.startswith(("WARNING:", "DEPRECATED:", "TRACE:")):
            bucket = "warnings"
        else:
            continue
        if len(out[bucket]) < max_lines and line not in out[bucket]:
            out[bucket].append(line)
    return out


async def run_openscad(args: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8",
           "OPENSCADPATH": os.environ.get("OPENSCADPATH", "/usr/local/share/openscad/libraries")}
    proc = await asyncio.create_subprocess_exec(
        OPENSCAD, *args, cwd=str(cwd), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        return -999, f"ERROR: timed out after {timeout} s"
    return proc.returncode, out.decode("utf-8", "replace")


def stl_stats(path: Path) -> dict[str, Any]:
    """Volume (mm3), surface area (mm2) and separate pieces of a binary STL."""
    data = path.read_bytes()
    if len(data) < 84:
        return {}
    n = struct.unpack_from("<I", data, 80)[0]
    if len(data) < 84 + 50 * n or n == 0:
        return {}
    rec = np.frombuffer(data, dtype=np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]), count=n, offset=84)
    v = rec["v"].astype(np.float64)
    a, b, c = v[:, 0], v[:, 1], v[:, 2]
    tri_vol = np.einsum("ij,ij->i", a, np.cross(b, c)) / 6.0
    out: dict[str, Any] = {"volume_mm3": abs(float(tri_vol.sum())),
                           "area_mm2": float(np.linalg.norm(np.cross(b - a, c - a), axis=1).sum() / 2.0)}
    try:
        from scipy.sparse import coo_matrix
        from scipy.sparse.csgraph import connected_components

        _, inv = np.unique(rec["v"].reshape(-1, 3), axis=0, return_inverse=True)
        tri = inv.reshape(-1, 3)
        rows = np.concatenate([tri[:, 0], tri[:, 1]])
        cols = np.concatenate([tri[:, 1], tri[:, 2]])
        nv = int(inv.max()) + 1
        ncomp, labels = connected_components(coo_matrix((np.ones(len(rows), dtype=np.int8), (rows, cols)), shape=(nv, nv)),
                                             directed=False)
        shell_vol = np.bincount(labels[tri[:, 0]], weights=tri_vol, minlength=ncomp)
        sign = 1.0 if tri_vol.sum() >= 0 else -1.0
        solids = sorted((float(x) * sign for x in shell_vol if x * sign > 1e-3), reverse=True)
        out["pieces"] = len(solids)
        out["piece_volumes_mm3"] = [round(s, 1) for s in solids[:8]]
        out["voids"] = int(sum(1 for x in shell_vol if x * sign < -1e-3))
    except Exception as e:  # noqa: BLE001
        log.warning("piece analysis failed: %s", e)
    return out


CUT_FACE_COLOR = "#9DCB51"   # OpenSCAD paints faces cut by an uncolored cutter with this placeholder colour


def clean_3mf(src: Path, dst: Path) -> int:
    """Make OpenSCAD's 3MF slicer-friendly: drop the placeholder cut-face colour (those faces revert to the
    object's default material) and, if no user colours remain, strip materials entirely.
    Returns the number of user colours kept."""
    import zipfile

    with zipfile.ZipFile(src) as zin:
        entries = {n: zin.read(n) for n in zin.namelist()}
    name = next((n for n in entries if n.lower().endswith("3dmodel.model")), None)
    if name is None:
        shutil.copy(src, dst)
        return 0
    x = entries[name].decode("utf-8")
    bases = re.findall(r'<base\s+name="[^"]*"\s+displaycolor="(#[0-9A-Fa-f]{6,8})"\s*/>', x)
    cut = next((i for i, c in enumerate(bases) if c[:7].upper() == CUT_FACE_COLOR), None)
    if cut is not None and cut > 0:
        def fix_tri(m: re.Match) -> str:
            t = m.group(0)
            ps = re.findall(r'\sp([123])="(\d+)"', t)
            if ps and all(int(v) == cut for _, v in ps):
                return re.sub(r'\s(pid|p[123])="\d+"', "", t)      # fall back to the object default
            return re.sub(r'(\sp[123]=")(\d+)"', lambda q: f'{q.group(1)}{int(q.group(2)) - (int(q.group(2)) > cut)}"', t)
        x = re.sub(r"<triangle\s[^>]*>", fix_tri, x)
        i = -1

        def drop_base(m: re.Match) -> str:
            nonlocal i
            i += 1
            return "" if i == cut else m.group(0)
        x = re.sub(r'\s*<base\s+name="[^"]*"\s+displaycolor="#[0-9A-Fa-f]{6,8}"\s*/>', drop_base, x)
        bases.pop(cut)
    user_colours = len(bases) - 1 if bases else 0
    if bases and user_colours == 0:   # only the default material left: plain single-material file
        x = re.sub(r"\s*<basematerials\b.*?</basematerials>", "", x, flags=re.S)
        x = re.sub(r'(<object\s[^>]*?)\s+pid="\d+"\s+pindex="\d+"', r"\1", x)
        x = re.sub(r"<triangle\s[^>]*>", lambda m: re.sub(r'\s(pid|p[123])="\d+"', "", m.group(0)), x)
    entries[name] = x.encode("utf-8")
    tmp = dst.with_suffix(".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for n, data in entries.items():
            zout.writestr(n, data)
    tmp.replace(dst)
    return user_colours


def camera_arg(rot: tuple[float, float, float]) -> str:
    return "--camera=0,0,0,%g,%g,%g,100" % rot


def view_from_angles(azimuth: float, elevation: float) -> tuple[float, float, float]:
    """azimuth 0 = from the front (-Y), 90 = from the right (+X); elevation 90 = from above."""
    elevation = max(-90.0, min(90.0, elevation))
    return (90.0 - elevation, 0.0, azimuth % 360.0)


def fmt_mm(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".")


# --------------------------------------------------------------------------- storage


def model_dir(mid: str) -> Path:
    return MODELS_DIR / mid


def save_meta(meta: dict) -> None:
    p = model_dir(meta["id"]) / "meta.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, indent=1))
    tmp.replace(p)
    _index[meta["id"]] = meta


def load_index() -> None:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    for d in MODELS_DIR.iterdir():
        if d.is_dir() and ID_RE.match(d.name) and (d / "meta.json").exists():
            try:
                _index[d.name] = json.loads((d / "meta.json").read_text())
            except Exception:  # noqa: BLE001
                log.warning("bad meta in %s", d)
        elif d.is_dir() and d.name.startswith("tmp-"):
            shutil.rmtree(d, ignore_errors=True)
    log.info("loaded %d models", len(_index))


def purge_old() -> int:
    if KEEP_DAYS <= 0:
        return 0
    cutoff = time.time() - KEEP_DAYS * 86400
    gone = 0
    for mid, meta in list(_index.items()):
        if meta.get("created", 0) < cutoff:
            shutil.rmtree(model_dir(mid), ignore_errors=True)
            _index.pop(mid, None)
            gone += 1
    if gone:
        log.info("purged %d models older than %d days", gone, KEEP_DAYS)
    return gone


def links(mid: str) -> dict[str, str]:
    meta = _index[mid]
    base = f"{PUBLIC_URL}/files/{mid}"
    out = {"viewer": f"{PUBLIC_URL}/view/{mid}", "preview": f"{base}/preview.png"}
    for f in meta.get("files", []):
        ext = f.rsplit(".", 1)[-1]
        if ext in FORMATS_3D or ext in FORMATS_2D or ext == "scad":
            out[ext] = f"{base}/{f}"
    return out


# --------------------------------------------------------------------------- request context


def _headers(ctx: Context | None) -> dict[str, str]:
    try:
        req = ctx.request_context.request if ctx else None
        if req is None:
            return {}
        # Open WebUI URL-quotes custom header values after template substitution
        return {k.lower(): (unquote(v) if k.lower().startswith("x-owui-") else v) for k, v in req.headers.items()}
    except Exception:  # noqa: BLE001
        return {}


def _chat_id(h: dict[str, str]) -> str:
    return h.get("x-owui-chat", "").strip()[:80]


async def _router_caps() -> dict[str, list[str]]:
    now = time.time()
    if now - _router_cache["at"] < 120 and _router_cache["caps"]:
        return _router_cache["caps"]
    caps: dict[str, list[str]] = {}
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(LLAMA_MODELS_URL)
            r.raise_for_status()
            for m in r.json().get("data", []):
                mods = (m.get("architecture") or {}).get("input_modalities") or ["text"]
                for name in [m.get("id"), *(m.get("aliases") or [])]:
                    if name:
                        caps[name] = mods
    except Exception as e:  # noqa: BLE001
        log.warning("could not read model capabilities from %s: %s", LLAMA_MODELS_URL, e)
    _router_cache.update(at=now, caps=caps)
    return caps


async def wants_image(h: dict[str, str]) -> bool:
    forced = h.get("x-cad-images", "").strip().lower()
    if forced:
        return forced in ("1", "on", "true", "yes")
    if IMAGE_MODE == "always":
        return True
    if IMAGE_MODE == "never":
        return False
    model = h.get("x-owui-model", "").strip()
    if not model or model.startswith("{{"):
        return True                 # not called through Open WebUI: MCP clients accept images
    if model in VISION_MODELS:
        return True
    if model in TEXT_MODELS:
        return False
    caps = await _router_caps()
    return "image" in caps.get(model, [])  # unknown model: links only (an image would break a text-only model)


def resolve_id(model_id: str, h: dict[str, str]) -> str:
    mid = (model_id or "").strip().lower()
    if mid:
        if not ID_RE.match(mid) or mid not in _index:
            raise ValueError(f"unknown model_id {model_id!r}. Use list_models to see the ids.")
        return mid
    chat = _chat_id(h)
    pool = [m for m in _index.values() if not chat or m.get("chat_id") == chat]
    if not pool:
        raise ValueError("no model yet in this chat - call render_model first")
    return max(pool, key=lambda m: m.get("created", 0))["id"]


# --------------------------------------------------------------------------- rendering


async def render_png(src: Path, out: Path, cwd: Path, rot, proj: str, size=(600, 450),
                     defines: list[str] | None = None, edges: bool = False) -> str | None:
    args = ["-o", str(out), f"--imgsize={size[0]},{size[1]}", camera_arg(rot), "--viewall", "--autocenter",
            f"--projection={proj}", f"--colorscheme={COLORSCHEME}", "--render=true"]
    if edges:
        args.append("--view=edges")
    args += (defines or []) + [str(src)]
    rc, out_text = await run_openscad(args, cwd, STEP_TIMEOUT)
    if rc != 0 or not out.exists():
        return out_text[-500:] or f"exit {rc}"
    return None


def compose_sheet(paths: list[tuple[str, Path]], title: str, cols: int = 2) -> bytes:
    tiles = [(label, Image.open(p).convert("RGB")) for label, p in paths if p.exists()]
    if not tiles:
        raise RuntimeError("no preview tiles rendered")
    w, h = tiles[0][1].size
    rows = (len(tiles) + cols - 1) // cols
    cols = min(cols, len(tiles))
    head = 34
    sheet = Image.new("RGB", (w * cols, h * rows + head), (255, 255, 255))
    d = ImageDraw.Draw(sheet)
    d.text((10, 7), title, fill=(30, 30, 30), font=_font(17))
    f = _font(15)
    for i, (label, im) in enumerate(tiles):
        x, y = (i % cols) * w, head + (i // cols) * h
        sheet.paste(im, (x, y))
        d.rectangle([x, y, x + w - 1, y + h - 1], outline=(210, 210, 210))
        d.text((x + 8, y + 6), label, fill=(90, 90, 90), font=f)
    buf = io.BytesIO()
    sheet.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def dims_title(meta: dict) -> str:
    size = meta.get("bbox", {}).get("size") or []
    dims = " × ".join(fmt_mm(s) for s in size) + " mm" if size else ""
    return f"{meta.get('name') or 'model'}  —  {dims}  —  {meta['id']}"


async def build_previews(mid: str, views: list[str], out_name: str = "preview.png",
                         custom: tuple[float, float, float] | None = None, edges: bool = False) -> Path:
    """Render views of a stored model into one PNG (one view = one big image)."""
    meta = _index[mid]
    d = model_dir(mid)
    work = d / f"tmp-{secrets.token_hex(3)}"
    work.mkdir()
    try:
        if meta["dims"] == 3:
            (work / "preview.scad").write_text('import("../model.3mf");\n')
            src, defines = work / "preview.scad", []
        else:
            src, defines = d / "model.scad", define_args(meta.get("overrides", {}))
        single = len(views) == 1
        size = (1000, 750) if single else (600, 450)
        jobs, tiles = [], []
        for v in views:
            if v == "custom" and custom is not None:
                rot, proj, label = custom, "p", "custom"
            else:
                (rot, proj), label = VIEWS[v], v
            p = work / f"{label}.png"
            tiles.append((label, p))
            jobs.append(render_png(src, p, work, rot, proj, size, defines, edges))
        errs = [e for e in await asyncio.gather(*jobs) if e]
        if errs and len(errs) == len(jobs):
            raise RuntimeError("preview render failed: " + errs[0])
        png = compose_sheet(tiles, dims_title(meta), cols=1 if single else 2)
        out = d / out_name
        out.write_bytes(png)
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def build_model(code: str, name: str, overrides: dict[str, Any], h: dict[str, str],
                      parent: str | None = None) -> tuple[dict | None, dict]:
    """Render code into a new stored model. Returns (meta or None, messages)."""
    code = strip_fences(code)
    if not code.strip():
        return None, {"errors": ["ERROR: the code is empty"], "warnings": [], "echo": []}
    if len(code.encode()) > MAX_CODE:
        return None, {"errors": [f"ERROR: code is larger than {MAX_CODE} bytes"], "warnings": [], "echo": []}

    mid = new_id()
    work = MODELS_DIR / f"tmp-{mid}"
    work.mkdir(parents=True)
    try:
        (work / "model.scad").write_text(code if code.endswith("\n") else code + "\n")
        defines = define_args(overrides)
        t0 = time.monotonic()
        async with _render_sem:
            rc, out = await run_openscad(
                ["-o", "render.3mf", "--summary", "all", "--summary-file", "summary.json", *defines, "model.scad"],
                work, RENDER_TIMEOUT)
            dims = 3
            if "not a 3D object" in out:
                dims = 2
                rc, out = await run_openscad(
                    ["-o", "model.svg", "--summary", "all", "--summary-file", "summary.json", *defines, "model.scad"],
                    work, RENDER_TIMEOUT)
            msgs = clean_messages(out)
            main_file = work / ("render.3mf" if dims == 3 else "model.svg")
            if rc != 0 or not main_file.exists():
                if not msgs["errors"]:
                    tail = [ln for ln in out.strip().splitlines()[-6:] if ln.strip()]
                    msgs["errors"] = tail or [f"ERROR: openscad exited with {rc}"]
                return None, msgs
            render_ms = int((time.monotonic() - t0) * 1000)

            # customizer parameters (parse only, cheap)
            params: list = []
            prc, _ = await run_openscad(["-o", "params.json", "--export-format=param", "model.scad"], work, 30)
            if prc == 0 and (work / "params.json").exists():
                try:
                    params = json.loads((work / "params.json").read_text()).get("parameters", [])
                except Exception:  # noqa: BLE001
                    params = []
                (work / "params.json").unlink(missing_ok=True)

            summary = {}
            try:
                summary = json.loads((work / "summary.json").read_text())
            except Exception:  # noqa: BLE001
                pass
            (work / "summary.json").unlink(missing_ok=True)
            geo = summary.get("geometry", {})

            files = ["model.scad"]
            stats: dict[str, float] = {}
            colours = 0
            if dims == 3:
                try:
                    colours = clean_3mf(work / "render.3mf", work / "model.3mf")
                except Exception as e:  # noqa: BLE001
                    log.warning("3mf clean-up failed (%s), keeping OpenSCAD's file", e)
                    shutil.copy(work / "render.3mf", work / "model.3mf")
                (work / "render.3mf").unlink(missing_ok=True)
                (work / "export.scad").write_text('import("model.3mf");\n')
                erc, eout = await run_openscad(["-o", "model.stl", "--export-format=binstl", "export.scad"], work, STEP_TIMEOUT)
                files.append("model.3mf")
                if erc == 0 and (work / "model.stl").exists():
                    files.append("model.stl")
                    stats = stl_stats(work / "model.stl")
                (work / "export.scad").unlink(missing_ok=True)
            else:
                files.append("model.svg")
                drc, _ = await run_openscad(["-o", "model.dxf", *defines, "model.scad"], work, STEP_TIMEOUT)
                if drc == 0 and (work / "model.dxf").exists():
                    files.append("model.dxf")

        meta = {
            "id": mid, "name": (name or "").strip()[:80] or "model", "created": time.time(),
            "chat_id": _chat_id(h), "llm": h.get("x-owui-model", "")[:120], "parent": parent,
            "overrides": overrides, "dims": dims,
            "bbox": geo.get("bounding_box", {}), "facets": geo.get("facets"), "vertices": geo.get("vertices"),
            "contours": geo.get("contours"), "manifold": geo.get("simple"),
            "render_ms": render_ms, "params": params, "files": files, "colours": colours, **stats,
            "warnings": msgs["warnings"], "echo": msgs["echo"],
        }
        (work / "meta.json").write_text(json.dumps(meta, indent=1))
        work.rename(model_dir(mid))
        _index[mid] = meta
    finally:
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)

    try:
        await build_previews(mid, list(SHEET_VIEWS) if meta["dims"] == 3 else ["top"])
        meta["files"].append("preview.png")
        save_meta(meta)
    except Exception as e:  # noqa: BLE001
        log.warning("preview failed for %s: %s", mid, e)
        meta["warnings"].append(f"(preview image failed: {e})")
    return meta, msgs


# --------------------------------------------------------------------------- result text


def _num(v: Any) -> Any:
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        return [_num(x) for x in v]
    return v


def describe_params(meta: dict, limit: int = 25) -> str:
    ov = meta.get("overrides") or {}
    plist = [p for p in meta.get("params", []) if not str(p.get("name", "")).startswith("$")]
    parts = []
    for p in plist[:limit]:
        name = p.get("name")
        val = _num(ov.get(name, p.get("initial")))
        s = f"{name}={json.dumps(val, ensure_ascii=False)}"
        if "min" in p and "max" in p:
            s += f" [{fmt_mm(p['min'])}:{fmt_mm(p['max'])}]"
        elif p.get("options"):
            s += " {" + ",".join(str(_num(o.get("value"))) for o in p["options"][:8]) + "}"
        parts.append(s)
    extra = len(plist) - limit
    if extra > 0:
        parts.append(f"... +{extra} more")
    return ", ".join(parts)


def summary_text(meta: dict, header: str) -> str:
    mid = meta["id"]
    bb = meta.get("bbox") or {}
    lines = [f"{header} - model_id {mid} (\"{meta.get('name')}\")"]
    if bb.get("size"):
        axes = "X × Y × Z" if meta["dims"] == 3 else "X × Y"
        lines.append(f"Size: {' × '.join(fmt_mm(s) for s in bb['size'])} mm ({axes}); "
                     f"min {[round(v, 2) for v in bb.get('min', [])]}, max {[round(v, 2) for v in bb.get('max', [])]}")
    if meta["dims"] == 3:
        mf = meta.get("manifold")
        ok = "manifold/watertight" if mf else ("NOT manifold - check for zero-thickness or touching faces" if mf is False else "manifold: unknown")
        lines.append(f"Mesh: {meta.get('facets') or '?'} facets, {ok}")
        pieces = meta.get("pieces")
        if pieces and pieces > 1:
            vols = ", ".join(f"{v / 1000:.2f}" for v in meta.get("piece_volumes_mm3", []))
            lines.append(f"WARNING: the model is {pieces} separate pieces that do not touch (volumes {vols} cm³). "
                         "That is fine for parts meant to be printed separately (e.g. box + lid); if this should be "
                         "ONE part, the pieces must overlap - check the translate() offsets and look at the preview.")
        elif pieces == 1:
            lines.append("One solid piece" + (f" with {meta['voids']} closed internal cavity(ies)" if meta.get("voids") else "") + ".")
        if meta.get("colours"):
            lines.append(f"Colours: the 3MF keeps {meta['colours']} colour(s) from color() for multi-colour printing.")
        if meta.get("volume_mm3"):
            v = meta["volume_mm3"]
            lines.append(f"Volume {v / 1000:.2f} cm³ (≈ {v / 1000 * PLA_DENSITY:.0f} g PLA solid), surface {meta.get('area_mm2', 0) / 100:.1f} cm²")
        if bb.get("min") and len(bb["min"]) == 3 and abs(bb["min"][2]) > 0.001:
            lines.append(f"Note: lowest Z is {fmt_mm(bb['min'][2])} mm - the part is not sitting on the build plate (z=0).")
    else:
        lines.append(f"2D shape: {meta.get('contours') or '?'} contours (export as SVG/DXF/PDF for laser/CNC)")
    if any(not str(p.get("name", "")).startswith("$") for p in meta.get("params", [])):
        lines.append("Parameters (change with set_parameters): " + describe_params(meta))
    if meta.get("overrides"):
        lines.append("Overrides in effect: " + json.dumps(meta["overrides"]))
    if meta.get("echo"):
        lines.append("Echo output:\n  " + "\n  ".join(meta["echo"][:20]))
    if meta.get("warnings"):
        lines.append("Warnings:\n  " + "\n  ".join(meta["warnings"][:20]))
    lk = links(mid)
    dl = " · ".join(f"[{k.upper()}]({lk[k]})" for k in ("stl", "3mf", "svg", "dxf", "scad") if k in lk)
    size = " × ".join(fmt_mm(s) for s in bb.get("size", [])) + " mm" if bb.get("size") else ""
    lines.append("Include these links in your reply to the user (copy them exactly, never invent links):")
    lines.append(f"**{meta.get('name')}** - {size} - [Open 3D viewer]({lk['viewer']}) · {dl}")
    return "\n".join(lines)


_TRANSFORMS = ("translate|rotate|scale|mirror|color|union|difference|intersection|hull|minkowski|linear_extrude|"
               "rotate_extrude|render|multmatrix|resize|projection")
_PRIMS = "cube|sphere|cylinder|polyhedron|polygon|text|import|surface"
LINT_RULES = [
    (rf"^\s*[A-Za-z_]\w*\s*=\s*(?:{_TRANSFORMS})\s*\(", None,
     "Shapes are not values in OpenSCAD: `name = translate(...) cube(...)` is invalid. Put reusable geometry in a "
     "module - `module name() { ... }` - and draw it by calling `name();`."),
    (rf"^\s*[A-Za-z_]\w*\s*=\s*(?:{_PRIMS})\s*\(", "BOSL2",
     "Shapes are not values in OpenSCAD: `name = cube(...)` is invalid. Use `module name() { cube(...); }` and call `name();`."),
    (r"\b(?:sin|cos|tan)\s*\([^)]*\bPI\s*/\s*180", None,
     "OpenSCAD trig functions take degrees: write `cos(65)`, not `cos(65 * PI / 180)`."),
    (r"\bpi\b", r"\bpi\s*=", "The constant is `PI` (upper case); trig functions take degrees (`cos(65)`)."),
    (r"\bcenter\s*=\s*\[", None, "`center` only takes true/false. To move a shape use `translate([x, y, z])`."),
    (r"\b(?:True|False|None)\b", None, "Use lower-case `true` / `false` / `undef`."),
    (r"^\s*(?:def\s|import\s+\w|from\s+\w+\s+import|for\s+\w+\s+in\s)", None,
     "This looks like Python. OpenSCAD: `for (i = [0 : n - 1]) { ... }`, `module m() { ... }`, `function f(x) = x * 2;`."),
    (r"^\s*(?:const|var|let)\s+\w+\s*=", None, "No `const`/`var`/`let x =` statements - just `name = value;`."),
    (r"^\s*[A-Za-z_]\w*\s*(?:\+=|-=|\*=|/=|\+\+|--)", None,
     "Variables cannot be changed after assignment (no `+=`, `++`); compute new values under new names."),
    (r"\breturn\b", None, "Functions are single expressions: `function area(r) = PI * r * r;` (no `return`)."),
    (r"[^&|!=<>]\s(?:and|or|not)\s", None, "Logical operators are `&&`, `||` and `!`."),
]


def _code_only(code: str) -> str:
    """Blank out comments and string literals, keeping line numbers."""
    out, i, n = [], 0, len(code)
    while i < n:
        if code.startswith("//", i):
            j = code.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i)); i = j
        elif code.startswith("/*", i):
            j = code.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(re.sub(r"[^\n]", " ", code[i:j])); i = j
        elif code[i] == '"':
            j = i + 1
            while j < n and code[j] != '"' and code[j] != "\n":
                j += 2 if code[j] == "\\" else 1
            j = min(j + 1, n)
            out.append('"' + " " * max(0, j - i - 2) + '"'); i = j
        else:
            out.append(code[i]); i += 1
    return "".join(out)


def lint_hints(code: str) -> list[str]:
    bare = _code_only(code)
    hints = []
    for pattern, unless, hint in LINT_RULES:
        if unless == "BOSL2":
            if "BOSL2" in code:
                continue
        elif unless and re.search(unless, bare):
            continue
        m = re.search(pattern, bare, re.M)
        if m:
            line_no = bare.count("\n", 0, m.start()) + 1
            hints.append(f"{hint} (see line {line_no})")
    return hints


def source_context(code: str, errors: list[str]) -> list[str]:
    """Quote the lines of model.scad that the errors point at."""
    src = code.splitlines()
    out, seen = [], set()
    for e in errors[:3]:
        if " file " in e:          # error inside a library file: line numbers are not ours
            continue
        for m in re.finditer(r"\bline (\d+)", e):
            ln = int(m.group(1))
            for k in (ln - 1, ln):
                if 1 <= k <= len(src) and k not in seen:
                    seen.add(k)
                    out.append(f"  {k:4d} | {src[k - 1].rstrip()[:160]}")
    return out


_failed_hashes: dict[str, str] = {}


def failure_text(msgs: dict, what: str = "Render FAILED", code: str = "", chat: str = "") -> str:
    lines = [f"{what}. Fix the code and call render_model again."]
    if msgs.get("errors"):
        lines.append("Errors:\n  " + "\n  ".join(msgs["errors"][:20]))
    ctx_lines = source_context(code, msgs.get("errors", []) + msgs.get("warnings", [])) if code else []
    if ctx_lines:
        lines.append("Your code at those lines (parser errors often point just after the real mistake):\n" + "\n".join(ctx_lines))
    if msgs.get("warnings"):
        lines.append("Warnings:\n  " + "\n  ".join(msgs["warnings"][:20]))
    if msgs.get("echo"):
        lines.append("Echo:\n  " + "\n  ".join(msgs["echo"][:10]))
    hints = lint_hints(code) if code else []
    if any("unknown module" in w or "unknown function" in w for w in msgs.get("warnings", [])):
        hints.append("An unknown module/function usually means a missing include (`include <BOSL2/std.scad>` "
                     "first) or a misspelt name. Call openscad_reference for the right syntax.")
    if hints:
        lines.append("Likely problems:\n- " + "\n- ".join(hints))
    if code:
        import hashlib
        digest = hashlib.sha1(strip_fences(code).strip().encode()).hexdigest()
        key = chat or "-"
        if _failed_hashes.get(key) == digest:
            lines.append("NOTE: this is exactly the same code that already failed. Change the lines quoted above "
                         "before trying again.")
        _failed_hashes[key] = digest
    return "\n".join(lines)


async def image_result(meta: dict, text: str, h: dict[str, str], png_name: str = "preview.png") -> list:
    p = model_dir(meta["id"]) / png_name
    url = f"{PUBLIC_URL}/files/{meta['id']}/{png_name}"
    if not p.exists():
        return [TextContent(type="text", text=text)]
    if await wants_image(h):
        text += "\nThe preview image is attached and already shown to the user (do not repeat it)."
        return [TextContent(type="text", text=text),
                ImageContent(type="image", data=base64.b64encode(p.read_bytes()).decode(), mimeType="image/png")]
    text += f"\nShow the user the preview by including this markdown line in your reply exactly as written:\n![preview]({url})"
    return [TextContent(type="text", text=text)]


# --------------------------------------------------------------------------- MCP server

INSTRUCTIONS = """\
CAD tools (OpenSCAD 2026 nightly, Manifold engine). Use them whenever the user wants a 3D-printable part, enclosure, \
bracket, model or 2D cut shape.
- Write complete, self-contained OpenSCAD code and call render_model. Units are millimetres, Z is up; place the part \
on the build plate (z >= 0).
- Put every size the user may want to change in a top-level variable with a customizer comment, e.g. \
`width = 40; // [10:100]`, so set_parameters can resize it without rewriting the code.
- Smooth curves: `$fn = 64;` (or `$fa = 2; $fs = 0.4;`).
- OpenSCAD is not Python/JS: shapes are not values (never `x = cube(...)`; write `module x() { cube(...); }` and \
call `x();`), variables cannot be reassigned, trig uses degrees (`cos(65)`), the constant is `PI`, `center` is \
true/false, loops are `for (i = [0 : n - 1]) { ... }`.
- Libraries: BOSL2 - always `include <BOSL2/std.scad>` first, then `include <BOSL2/threading.scad>` for threads or \
`include <BOSL2/screws.scad>` for screws/screw holes - and MCAD. If unsure of syntax, call openscad_reference first.
- If a render fails, read the errors (they quote your lines), fix the code and call render_model again.
- After a render, check the result: size as intended, parts connected (no "separate pieces" warning unless meant), \
nothing below z = 0, and the preview views look right. Fix and re-render before answering if not.
- To change a design: top-level values only -> set_parameters; anything else -> edit the full code and call \
render_model again (each render gets a new model_id).
- After a render, tell the user the size and give the viewer and download links from the tool result. Never invent links.\
"""

mcp = FastMCP(
    "cad",
    instructions=INSTRUCTIONS,
    host=HOST,
    port=PORT,
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

RO = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
RW = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


@mcp.tool(annotations=RW, structured_output=False)
async def render_model(code: str, name: str = "", parameters: dict[str, Any] | None = None,
                       ctx: Context | None = None) -> list:
    """Render OpenSCAD code into a 3D (or 2D) model and show a preview.

    Returns the model_id, size in mm, printability check, customizer parameters, a 4-view preview image
    and links (3D viewer, STL, 3MF; SVG/DXF for 2D designs).

    Args:
        code: Complete OpenSCAD source (millimetres). May include BOSL2 / MCAD.
        name: Short human name for the part, e.g. "phone stand".
        parameters: Optional overrides for top-level variables, e.g. {"width": 60, "lid": false}.
    """
    h = _headers(ctx)
    try:
        overrides = parse_overrides(parameters)
    except ValueError as e:
        return [TextContent(type="text", text=f"Bad parameters: {e}")]
    meta, msgs = await build_model(code, name, overrides, h)
    if meta is None:
        return [TextContent(type="text", text=failure_text(msgs, code=strip_fences(code), chat=_chat_id(h)))]
    return await image_result(meta, summary_text(meta, f"Rendered OK in {meta['render_ms'] / 1000:.2f} s"), h)


@mcp.tool(annotations=RW, structured_output=False)
async def set_parameters(parameters: dict[str, Any], model_id: str = "", ctx: Context | None = None) -> list:
    """Re-render an existing model with new values for its top-level variables (customizer), without rewriting code.

    Args:
        parameters: Variables to change, e.g. {"width": 80, "wall": 2.4, "label": "Tools"}.
        model_id: Model to change. Default: the latest model in this chat.
    """
    h = _headers(ctx)
    try:
        mid = resolve_id(model_id, h)
        new = parse_overrides(parameters)
    except ValueError as e:
        return [TextContent(type="text", text=str(e))]
    if not new:
        return [TextContent(type="text", text='No parameters given. Example: {"width": 80}')]
    old = _index[mid]
    known = {p.get("name") for p in old.get("params", [])}
    unknown = [k for k in new if known and k not in known]
    code = (model_dir(mid) / "model.scad").read_text()
    if unknown and not all(re.search(rf"^\s*{re.escape(k)}\s*=", code, re.M) for k in unknown):
        return [TextContent(type="text", text=f"Unknown parameter(s) {unknown}. This model has: {describe_params(old)}. "
                                              "To change anything else, edit the code and call render_model.")]
    overrides = {**old.get("overrides", {}), **new}
    meta, msgs = await build_model(code, old.get("name", ""), overrides, h, parent=mid)
    if meta is None:
        return [TextContent(type="text", text=failure_text(msgs, "Re-render with the new parameters FAILED"))]
    return await image_result(meta, summary_text(meta, f"Updated {mid} -> new model"), h)


@mcp.tool(annotations=RO, structured_output=False)
async def render_views(model_id: str = "", view: str = "sheet", azimuth: float | None = None,
                       elevation: float | None = None, show_edges: bool = False, ctx: Context | None = None) -> list:
    """Show an existing model from other angles.

    Args:
        model_id: Model to show. Default: the latest model in this chat.
        view: "sheet" (iso + front + right + top), or one of iso, front, back, left, right, top, bottom.
        azimuth: Optional custom camera angle in degrees around Z (0 = front, 90 = right, 180 = back). Overrides view.
        elevation: Optional custom camera height in degrees (0 = level, 90 = from above, negative = from below).
        show_edges: Draw mesh edges.
    """
    h = _headers(ctx)
    try:
        mid = resolve_id(model_id, h)
    except ValueError as e:
        return [TextContent(type="text", text=str(e))]
    meta = _index[mid]
    custom = None
    if azimuth is not None or elevation is not None:
        az, el = float(azimuth or 0.0), float(30.0 if elevation is None else elevation)
        custom = view_from_angles(az, el)
        views = ["custom"]
        label = f"az{int(az) % 360}_el{int(el)}".replace("-", "m")
    elif view == "sheet":
        views, label = (list(SHEET_VIEWS) if meta["dims"] == 3 else ["top"]), "sheet"
    elif view in VIEWS:
        views, label = [view], view
    else:
        return [TextContent(type="text", text=f"Unknown view {view!r}. Use sheet, {', '.join(VIEWS)}, or azimuth/elevation.")]
    if meta["dims"] == 2:
        views, custom = ["top"], None
    name = f"view_{re.sub(r'[^a-z0-9_]', '', label)}{'_edges' if show_edges else ''}.png"
    async with _render_sem:
        try:
            await build_previews(mid, views, name, custom, show_edges)
        except Exception as e:  # noqa: BLE001
            return [TextContent(type="text", text=f"View render failed: {e}")]
    if name not in meta["files"]:
        meta["files"].append(name)
        save_meta(meta)
    return await image_result(meta, f"View '{label}' of model {mid} (\"{meta.get('name')}\").", h, name)


@mcp.tool(annotations=RW, structured_output=False)
async def export_model(format: str, model_id: str = "", ctx: Context | None = None) -> str:
    """Get a download link for a model in another file format.

    Args:
        format: 3D: stl, 3mf, obj, off, amf, wrl. 2D designs: svg, dxf, pdf. Also: scad (source), png (preview).
        model_id: Model to export. Default: the latest model in this chat.
    """
    h = _headers(ctx)
    try:
        mid = resolve_id(model_id, h)
    except ValueError as e:
        return str(e)
    fmt = format.lower().strip().lstrip(".")
    meta = _index[mid]
    d = model_dir(mid)
    if fmt == "png":
        fname = "preview.png"
    elif fmt == "scad":
        fname = "model.scad"
    elif fmt in FORMATS_3D and meta["dims"] == 3 or fmt in FORMATS_2D and meta["dims"] == 2:
        fname = f"model.{fmt}"
    else:
        allowed = FORMATS_3D if meta["dims"] == 3 else FORMATS_2D
        return f"Format {format!r} is not available for this {meta['dims']}D model. Choose one of: {', '.join(allowed)}, scad, png."
    if not (d / fname).exists():
        work = d / f"tmp-{secrets.token_hex(3)}"
        work.mkdir()
        try:
            if meta["dims"] == 3:
                (work / "export.scad").write_text('import("../model.3mf");\n')
                args = ["-o", fname, "export.scad"]
            else:
                shutil.copy(d / "model.scad", work / "model.scad")
                args = ["-o", fname, *define_args(meta.get("overrides", {})), "model.scad"]
            async with _render_sem:
                rc, out = await run_openscad(args, work, STEP_TIMEOUT if meta["dims"] == 3 else RENDER_TIMEOUT)
            if rc != 0 or not (work / fname).exists():
                return f"Export to {fmt} failed: " + "; ".join(clean_messages(out)["errors"] or [out[-300:]])
            (work / fname).replace(d / fname)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        if fname not in meta["files"]:
            meta["files"].append(fname)
            save_meta(meta)
    url = f"{PUBLIC_URL}/files/{mid}/{fname}"
    size = (d / fname).stat().st_size
    return f"{fmt.upper()} of model {mid} (\"{meta.get('name')}\"), {size / 1024:.0f} KB: {url}\nGive the user this link."


@mcp.tool(annotations=RO, structured_output=False)
async def get_model(model_id: str = "", ctx: Context | None = None) -> str:
    """Get the OpenSCAD source code, parameters and details of a model (e.g. to continue editing it).

    Args:
        model_id: Model to fetch. Default: the latest model in this chat.
    """
    h = _headers(ctx)
    try:
        mid = resolve_id(model_id, h)
    except ValueError as e:
        return str(e)
    meta = _index[mid]
    code = (model_dir(mid) / "model.scad").read_text()
    head = summary_text(meta, "Model")
    if meta.get("parent"):
        head += f"\nDerived from model {meta['parent']}."
    return f"{head}\n\nSource code:\n```openscad\n{code}```"


@mcp.tool(annotations=RO, structured_output=False)
async def list_models(limit: int = 10, all_chats: bool = False, ctx: Context | None = None) -> str:
    """List recent models (newest first) with id, name and size.

    Args:
        limit: How many to list (max 50).
        all_chats: true = include models from other chats too.
    """
    h = _headers(ctx)
    chat = _chat_id(h)
    pool = [m for m in _index.values() if all_chats or not chat or m.get("chat_id") == chat]
    pool.sort(key=lambda m: m.get("created", 0), reverse=True)
    if not pool:
        return "No models yet" + ("" if all_chats or not chat else " in this chat (try all_chats=true)") + "."
    rows = []
    for m in pool[: max(1, min(int(limit or 10), 50))]:
        size = " × ".join(fmt_mm(s) for s in (m.get("bbox") or {}).get("size", [])) or "?"
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(m.get("created", 0)))
        rows.append(f"- {m['id']}  {m.get('name')!r}  {size} mm  ({m['dims']}D, {when})  viewer: {PUBLIC_URL}/view/{m['id']}")
    return "\n".join(rows)


REF_TOPICS = {
    "overview": "OpenSCAD language: primitives, transforms, booleans, loops, functions, modules, 2D->3D, customizer comments",
    "bosl2": "BOSL2 essentials: cuboid/cyl/tube with rounding, anchors & attach(), diff()/tag(), copies, paths & sweeps",
    "threads_screws": "Threaded rods, nuts, screws, screw holes, heat-set insert holes (BOSL2)",
    "text_fonts": "text(), fonts available, engraving and embossing labels",
    "printing": "3D-printing design rules: walls, clearances, overhangs, holes, orientation, fillets",
    "examples": "Complete worked examples: parametric box with lid, wall bracket, knob, 2D laser plate",
}


@mcp.tool(annotations=RO, structured_output=False)
async def openscad_reference(topic: str = "overview") -> str:
    """OpenSCAD / BOSL2 syntax reference and design tips. Call it before writing code you are unsure about.

    Args:
        topic: overview, bosl2, threads_screws, text_fonts, printing or examples.
    """
    t = topic.lower().strip().replace("-", "_").replace(" ", "_")
    aliases = {"threads": "threads_screws", "screws": "threads_screws", "text": "text_fonts", "fonts": "text_fonts",
               "print": "printing", "example": "examples", "basics": "overview", "language": "overview"}
    t = aliases.get(t, t)
    f = REF_DIR / f"{t}.md"
    if t not in REF_TOPICS or not f.exists():
        return "Topics:\n" + "\n".join(f"- {k}: {v}" for k, v in REF_TOPICS.items())
    return f.read_text()


# --------------------------------------------------------------------------- HTTP routes


def _safe_model_file(mid: str, fname: str) -> Path | None:
    if not ID_RE.match(mid) or not FILE_RE.match(fname) or fname == "meta.json":
        return None
    p = model_dir(mid) / fname
    return p if p.is_file() else None


@mcp.custom_route("/files/{mid}/{fname}", methods=["GET", "HEAD"], include_in_schema=False)
async def files_route(request: Request) -> Response:
    mid, fname = request.path_params["mid"], request.path_params["fname"]
    p = _safe_model_file(mid, fname)
    if p is None:
        return PlainTextResponse("not found", status_code=404)
    ext = fname.rsplit(".", 1)[-1]
    meta = _index.get(mid, {})
    headers = {"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"}
    if ext in ("png",):
        disp = "inline"
    elif ext == "scad" and request.query_params.get("dl") is None:
        disp = "inline"
    else:
        disp = "attachment"
    dl_name = f"{slugify(meta.get('name', 'model'))}-{mid}.{ext}" if fname.startswith("model.") else f"{slugify(meta.get('name', 'model'))}-{fname}"
    headers["Content-Disposition"] = f'{disp}; filename="{dl_name}"'
    if ext == "svg":
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return FileResponse(p, media_type=MIME.get(ext, "application/octet-stream"), headers=headers)


@mcp.custom_route("/view/{mid}", methods=["GET"], include_in_schema=False)
async def view_route(request: Request) -> Response:
    mid = request.path_params["mid"]
    meta = _index.get(mid) if ID_RE.match(mid) else None
    if meta is None:
        return HTMLResponse("<h3>Model not found (it may have expired).</h3>", status_code=404)
    data = {
        "id": mid, "name": meta.get("name"), "dims": meta["dims"], "bbox": meta.get("bbox"),
        "facets": meta.get("facets"), "manifold": meta.get("manifold"), "volume_mm3": meta.get("volume_mm3"),
        "files": {f.rsplit(".", 1)[-1]: f"/files/{mid}/{f}" for f in meta.get("files", []) if f.startswith("model.")},
        "preview": f"/files/{mid}/preview.png",
        "params": describe_params(meta), "created": meta.get("created"),
    }
    html = (STATIC_DIR / "viewer.html").read_text()
    blob = json.dumps(data).replace("</", "<\\/")
    html = html.replace("/*__DATA__*/null", blob).replace("__TITLE__", (meta.get("name") or "model").replace("<", "&lt;"))
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@mcp.custom_route("/static/{path:path}", methods=["GET"], include_in_schema=False)
async def static_route(request: Request) -> Response:
    rel = request.path_params["path"]
    p = (STATIC_DIR / rel).resolve()
    if not str(p).startswith(str(STATIC_DIR.resolve()) + os.sep) or not p.is_file():
        return PlainTextResponse("not found", status_code=404)
    mt = "text/javascript" if p.suffix == ".js" else None
    return FileResponse(p, media_type=mt, headers={"Cache-Control": "public, max-age=604800"})


@mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
async def health_route(request: Request) -> Response:
    return JSONResponse({"ok": True, "version": VERSION, "models": len(_index)})


@mcp.custom_route("/", methods=["GET"], include_in_schema=False)
async def root_route(request: Request) -> Response:
    return HTMLResponse(f"<h3>CAD MCP server {VERSION}</h3><p>OpenSCAD modelling over MCP. "
                        f"MCP endpoint: <code>/mcp</code> (bearer token).</p>")


# --------------------------------------------------------------------------- app


class BearerAuth:
    """Require the bearer token on /mcp; everything else is public (capability URLs)."""

    def __init__(self, app, token: str):
        self.app, self.token = app, token
        self._janitor_started = False

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan" and not self._janitor_started:
            self._janitor_started = True
            asyncio.get_running_loop().create_task(_janitor())
        if scope["type"] == "http" and scope["path"].rstrip("/").startswith("/mcp"):
            auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
            if not secrets.compare_digest(auth.encode(), f"Bearer {self.token}".encode()):
                await JSONResponse({"error": "unauthorized"}, status_code=401,
                                   headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def _janitor():
    while True:
        await asyncio.sleep(86400)
        purge_old()


def main():
    if len(TOKEN) < 16:
        raise SystemExit("CAD_MCP_TOKEN must be set (16+ characters)")
    load_index()
    purge_old()
    app = mcp.streamable_http_app()
    uvicorn.run(BearerAuth(app, TOKEN), host=HOST, port=PORT, log_level="info",
                proxy_headers=False, server_header=False, timeout_graceful_shutdown=5)


if __name__ == "__main__":
    main()
