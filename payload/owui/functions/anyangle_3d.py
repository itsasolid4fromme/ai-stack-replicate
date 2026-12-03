"""
title: 3D Angle (TripoSplat + Qwen-Image 2.1 AnyAngle)
author: ubusrv homelab
version: 1.0.0
description: Attach an image and say where the camera should go ("from behind", "45 degrees left and a bit above", "turnaround"). TripoSplat turns the image into a 3D Gaussian splat, the splat is rendered from that camera, and Qwen-Image 2.1 with the AnyAngle LoRA redraws your image from the new angle, keeping its style. Based on the zuanfilm/3D_Model_Multiview_Qwen_i21 ComfyUI workflow and lilylilith/QI_2.1_AnyAngle.
"""
import asyncio
import base64
import hashlib
import io
import json
import math
import random
import re
import time
import uuid

import aiohttp
from pydantic import BaseModel, Field

PROMPT = "Change the camera angle from <image2> to <image1>."
TURBO_SIGMAS = "1.0, 0.978453, 0.95418, 0.926626, 0.89508, 0.845148, 0.704534, 0.414568, 0"
VARIANTS = {
    # LoRA card: strength 1, CFG 3, >= 20 steps on the full model for best quality.
    "full": {"name": "3D Angle", "unet": "qwen_image_2.1_int8_convrot.safetensors", "steps": 20, "cfg": 3.0},
    # Card: a turbo model is fine for speed, with a slight quality hit.
    "turbo": {"name": "3D Angle Turbo", "unet": "qwen_image_2.1_turbo_int8_convrot.safetensors", "steps": 8, "cfg": 1.0},
}
# Camera convention (measured on ubusrv 2026-11-18): CreateCameraInfo orbit yaw 90 = the original/front view,
# yaw 0 = camera on the viewer's left, 180 = viewer's right, -90 = behind; pitch > 0 = above, looking down.
# User-facing azimuth: 0 = front, + = camera moves to the viewer's RIGHT  ->  yaw = 90 + azimuth.
TURNAROUND = [(45.0, 0.0, "¾ right"), (90.0, 0.0, "right side"), (180.0, 0.0, "back"), (-90.0, 0.0, "left side")]

HELP = ("**Attach an image** and say where the camera should go, for example:\n\n"
        "- `from behind` · `left side` · `three-quarter right` · `30 degrees left`\n"
        "- `from above` · `bird's eye view` · `low angle` · `20 degrees up`\n"
        "- several at once: `from the left, from behind and from above` (up to 4)\n"
        "- `turnaround` for a 4-view sheet (¾ right, right, back, left)\n"
        "- add `close-up` / `wide`, `remove background` / `keep background`, `turntable` for a 360° MP4 of the 3D model\n\n"
        "Left/right is where the camera moves as seen in your picture. Follow-ups like \"now from the left\" reuse the last image you attached.")


# ---------------------------------------------------------------- request parsing
def _num(s):
    try:
        return float(s)
    except Exception:
        return None


def parse_view(seg):
    """Camera hints in one text fragment -> (azimuth or None, elevation or None), or None if it names no camera."""
    t = " " + seg.lower().replace("°", " deg ").replace("’", "'") + " "
    az = el = None
    side = None
    if re.search(r"\bleft\b", t):
        side = -1
    if re.search(r"\bright\b", t):
        side = 1 if side is None else side  # "left" wins if both appear in one fragment
    # explicit numbers
    m = re.search(r"(?:azimuth|yaw|rotate|turn|orbit)\s*(?:by|of|to)?\s*(-?\d+(?:\.\d+)?)", t) or \
        re.search(r"(-?\d+(?:\.\d+)?)\s*(?:deg\w*)?\s*(?:to\s+the\s+|towards?\s+the\s+)?(?:left|right)\b", t)
    if m:
        v = _num(m.group(1))
        if v is not None:
            az = abs(v) * (side if side else (1 if v >= 0 else -1))
    m = re.search(r"(?:elevation|pitch|tilt)\s*(?:by|of|to)?\s*(-?\d+(?:\.\d+)?)", t) or \
        re.search(r"(-?\d+(?:\.\d+)?)\s*(?:deg\w*)?\s*(up|above|higher|down|below|lower)\b", t)
    if m:
        v = _num(m.group(1))
        if v is not None:
            if m.lastindex and m.lastindex >= 2 and m.group(2) in ("down", "below", "lower"):
                v = -abs(v)
            el = v
    # keywords
    if az is None:
        if re.search(r"\b(back|behind|rear|backside)\b", t):
            az = 180.0
        elif side and re.search(r"\b(slightly|a bit|a little|a touch|bit)\b", t):
            az = 20.0 * side
        elif side and re.search(r"(three[- ]quarter|3/4|¾|diagonal|45)", t):
            az = 45.0 * side
        elif side and re.search(r"\b(side|profile|from the (left|right)|(left|right) side)\b", t):
            az = 90.0 * side
        elif side:
            az = 45.0 * side
        elif re.search(r"\b(front|frontal|head[- ]on|straight on)\b", t):
            az = 0.0
    if el is None:
        if re.search(r"(top[- ]down|overhead|bird'?s?[- ]?eye|straight down|from the top)", t):
            el = 70.0
        elif re.search(r"\b(slightly|a bit|a little)\b.{0,12}\b(above|higher|up|high)\b", t):
            el = 15.0
        elif re.search(r"(from above|high[- ]angle|looking down|\babove\b|elevated)", t):
            el = 35.0
        elif re.search(r"\b(slightly|a bit|a little)\b.{0,12}\b(below|lower|low)\b", t):
            el = -10.0
        elif re.search(r"(low[- ]angle|from below|worm'?s?[- ]?eye|looking up|\bbelow\b|ground level)", t):
            el = -20.0
        elif re.search(r"eye[- ]level", t):
            el = 0.0
    if az is None and el is None:
        return None
    return az, el


def finish_view(az, el):
    az = 0.0 if az is None else az
    el = 0.0 if el is None else el
    az = ((az + 180.0) % 360.0) - 180.0 if abs(az) != 180.0 else 180.0
    el = max(-30.0, min(75.0, el))
    return az, el, describe(az, el)


def describe(az, el):
    a = abs(az)
    if a < 8:
        h = "front"
    elif a >= 160:
        h = "back"
    else:
        h = f"{a:.0f}° {'right' if az > 0 else 'left'}"
    if abs(el) < 5:
        v = "eye level"
    else:
        v = f"{abs(el):.0f}° {'above' if el > 0 else 'below'}"
    return f"{h}, {v}"


def parse_request(text, max_views=4):
    t = (text or "").lower()
    views = []
    if re.search(r"(turn-?around|multi-?view|all (sides|angles)|every angle|character sheet|model sheet|\b(4|four) views)", t):
        views = [(az, el, lab) for az, el, lab in TURNAROUND]
    else:
        parts = [p for p in (parse_view(s) for s in re.split(r",|;|\band\b|\bthen\b|\balso\b|\+|\n", t)) if p]
        # "three-quarter right, slightly above" / "20 degrees up and 45 right": one horizontal-only and one
        # height-only part describe a single camera. Three or more parts are separate views.
        if len(parts) == 2 and (parts[0][0] is None) != (parts[1][0] is None) and (parts[0][1] is None) != (parts[1][1] is None):
            parts = [(parts[0][0] if parts[0][0] is not None else parts[1][0],
                      parts[0][1] if parts[0][1] is not None else parts[1][1])]
        for az, el in parts:
            v = finish_view(az, el)
            if v not in views:
                views.append(v)
    views = views[:max_views]
    distance = 1.5
    if re.search(r"(close-?up|closer|zoom(ed)? in|tight shot|\bclose\b)", t):
        distance = 1.15
    elif re.search(r"(wide shot|\bwide\b|further|farther|zoom(ed)? out|far away|pull back)", t):
        distance = 2.0
    m = re.search(r"distance\s*(\d+(?:\.\d+)?)", t)
    if m:
        distance = max(0.6, min(4.0, float(m.group(1))))
    remove_bg = None
    if re.search(r"(keep (the )?background|with (the )?background|whole scene)", t):
        remove_bg = False
    elif re.search(r"(remove (the )?background|no background|without (the )?background|isolate|cut ?out|subject only)", t):
        remove_bg = True
    turntable = bool(re.search(r"(turntable|\b360\b|spin|orbit video|rotating video)", t))
    return views, distance, remove_bg, turntable


# ---------------------------------------------------------------- workflow
def build_workflow(image_name, views, distance, render_w, render_h, resolution, seed, variant, remove_bg,
                   turntable_frames=0, show_guide=False, prefix="anyangle"):
    v = VARIANTS[variant]
    wf = {
        "load": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        # stage 1: TripoSplat (image -> Gaussian splat); settings from the zuanfilm V2 workflow
        "dino": {"class_type": "CLIPVisionLoader", "inputs": {"clip_name": "dino_v3_vit_h.safetensors"}},
        "fvae": {"class_type": "VAELoader", "inputs": {"vae_name": "triposplat_flux2-vae.safetensors"}},
        "svae": {"class_type": "VAELoader", "inputs": {"vae_name": "triposplat_vae_decoder_fp16.safetensors"}},
        "tunet": {"class_type": "UNETLoader", "inputs": {"unet_name": "triposplat_fp16.safetensors", "weight_dtype": "default"}},
        "prep": {"class_type": "TripoSplatPreprocessImage", "inputs": {"image": ["load", 0], "mask": ["mask", 0], "erode_radius": 1, "size": 1024}},
        "tcond": {"class_type": "TripoSplatConditioning", "inputs": {"clip_vision": ["dino", 0], "vae": ["fvae", 0], "image": ["prep", 0]}},
        "tks": {"class_type": "KSampler", "inputs": {"model": ["tunet", 0], "positive": ["tcond", 0], "negative": ["tcond", 1],
                "latent_image": ["tcond", 2], "seed": 46, "steps": 20, "cfg": 3.0, "sampler_name": "dpmpp_2m", "scheduler": "simple", "denoise": 1.0}},
        "splat": {"class_type": "VAEDecodeTripoSplat", "inputs": {"samples": ["tks", 0], "vae": ["svae", 0], "num_gaussians": 262144, "seed": 20527559296910}},
        # stage 2 shared: Qwen-Image 2.1 + AnyAngle LoRA
        "qunet": {"class_type": "UNETLoader", "inputs": {"unet_name": v["unet"], "weight_dtype": "default"}},
        "lora": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["qunet", 0], "lora_name": "QI2.1_AnyAngle.safetensors", "strength_model": 1.0}},
        "cache": {"class_type": "QwenImage21Cache", "inputs": {"model": ["lora", 0], "device": "auto", "dtype": "default"}},
        "qclip": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_8b_int8_convrot.safetensors", "type": "qwen_image", "device": "default"}},
        "qvae": {"class_type": "VAELoader", "inputs": {"vae_name": "qwen_image_2.1_vae_bf16.safetensors"}},
    }
    if remove_bg:
        wf["bgm"] = {"class_type": "LoadBackgroundRemovalModel", "inputs": {"bg_removal_name": "birefnet.safetensors"}}
        wf["mask"] = {"class_type": "RemoveBackground", "inputs": {"bg_removal_model": ["bgm", 0], "image": ["load", 0]}}
    else:  # whole frame is the subject (an opaque image's inverted alpha is all ones)
        wf["mask"] = {"class_type": "InvertMask", "inputs": {"mask": ["load", 1]}}
    if variant == "turbo":
        wf["sig"] = {"class_type": "ManualSigmas", "inputs": {"sigmas": TURBO_SIGMAS}}
        wf["ksel"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}}
    for i, (az, el, _lab) in enumerate(views):
        yaw = 90.0 + az
        yaw = ((yaw + 180.0) % 360.0) - 180.0
        s = f"_{i}"
        wf["cam" + s] = {"class_type": "CreateCameraInfo", "inputs": {"mode": "orbit", "mode.yaw": round(yaw, 1), "mode.pitch": round(el, 1),
                         "mode.distance": float(distance), "target_x": 0.0, "target_y": 0.0, "target_z": 0.0, "roll": 0.0, "fov": 50.0,
                         "zoom": 1.0, "camera_type": "perspective"}}
        wf["render" + s] = {"class_type": "RenderSplat", "inputs": {"splat": ["splat", 0], "camera_info": ["cam" + s, 0], "width": render_w,
                            "height": render_h, "frames": 1, "splat_scale": 1.0, "sharpen": 2.0, "headlight_shading": 0.0,
                            "opacity_threshold": 0.0, "render_style": "color", "background": "#848484"}}
        wf["enc" + s] = {"class_type": "TextEncodeQwenImage21", "inputs": {"clip": ["qclip", 0], "vae": ["qvae", 0], "prompt": PROMPT,
                         "negative_prompt": "", "resolution": int(resolution), "images.image_1": ["load", 0], "images.image_2": ["render" + s, 0]}}
        if variant == "turbo":
            wf["noise" + s] = {"class_type": "RandomNoise", "inputs": {"noise_seed": int(seed) + i}}
            wf["guider" + s] = {"class_type": "CFGGuider", "inputs": {"model": ["cache", 0], "positive": ["enc" + s, 0], "negative": ["enc" + s, 1], "cfg": v["cfg"]}}
            wf["sample" + s] = {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["noise" + s, 0], "guider": ["guider" + s, 0],
                                "sampler": ["ksel", 0], "sigmas": ["sig", 0], "latent_image": ["enc" + s, 2]}}
        else:
            wf["sample" + s] = {"class_type": "KSampler", "inputs": {"model": ["cache", 0], "positive": ["enc" + s, 0], "negative": ["enc" + s, 1],
                                "latent_image": ["enc" + s, 2], "seed": int(seed) + i, "steps": v["steps"], "cfg": v["cfg"],
                                "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}}
        wf["dec" + s] = {"class_type": "VAEDecode", "inputs": {"samples": ["sample" + s, 0], "vae": ["qvae", 0]}}
        wf["save" + s] = {"class_type": "SaveImage", "inputs": {"images": ["dec" + s, 0], "filename_prefix": f"{prefix}/view"}}
        if show_guide:
            wf["guide" + s] = {"class_type": "SaveImage", "inputs": {"images": ["render" + s, 0], "filename_prefix": f"{prefix}/guide"}}
    if turntable_frames and turntable_frames > 1:
        wf["tcam"] = {"class_type": "CreateCameraInfo", "inputs": {"mode": "orbit", "mode.yaw": 90.0, "mode.pitch": 15.0, "mode.distance": float(distance),
                      "target_x": 0.0, "target_y": 0.0, "target_z": 0.0, "roll": 0.0, "fov": 50.0, "zoom": 1.0, "camera_type": "perspective"}}
        wf["trender"] = {"class_type": "RenderSplat", "inputs": {"splat": ["splat", 0], "camera_info": ["tcam", 0], "width": 640, "height": 640,
                         "frames": int(turntable_frames), "splat_scale": 1.0, "sharpen": 2.0, "headlight_shading": 0.0, "opacity_threshold": 0.0,
                         "render_style": "color", "background": "#848484"}}
        wf["tvid"] = {"class_type": "CreateVideo", "inputs": {"images": ["trender", 0], "fps": 24.0}}
        wf["tsave"] = {"class_type": "SaveVideo", "inputs": {"video": ["tvid", 0], "filename_prefix": f"{prefix}/turntable", "format": "mp4", "format.codec": "h264"}}
    return wf


class Pipe:
    class Valves(BaseModel):
        COMFYUI_URL: str = Field(default="http://127.0.0.1:8188")
        LLAMA_URL: str = Field(default="http://127.0.0.1:8081")
        UNLOAD_LLMS: bool = Field(default=True, description="Unload chat models from the llama.cpp router first, so ComfyUI gets the 4080's VRAM")
        MAX_VIEWS: int = Field(default=4, description="Most camera angles rendered in one message")
        TURNTABLE_FRAMES: int = Field(default=72, description="Frames in the optional 360° turntable MP4 (24 fps)")
        TIMEOUT_S: int = Field(default=1500)

    class UserValves(BaseModel):
        MEGAPIXELS: float = Field(default=1.0, description="Output size in megapixels (aspect ratio follows your image)")
        SHOW_GUIDE: bool = Field(default=False, description="Also show the rough 3D render used as the camera guide for each view")

    def __init__(self):
        self.type = "manifold"
        self.name = "🧊 "
        self.valves = self.Valves()

    def pipes(self):
        return [{"id": k, "name": v["name"]} for k, v in VARIANTS.items()]

    # ---------- helpers ----------
    @staticmethod
    def _text(content):
        if isinstance(content, list):
            return " ".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text").strip()
        return (content or "").strip()

    @staticmethod
    def _images_in(message):
        out = []
        c = message.get("content")
        if isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and p.get("type") in ("image_url", "input_image"):
                    u = p.get("image_url")
                    out.append(u.get("url") if isinstance(u, dict) else u)
        for f in message.get("files") or []:
            if isinstance(f, dict) and f.get("type") == "image" and f.get("url"):
                out.append(f["url"])
        for u in message.get("images") or []:
            out.append(u if isinstance(u, str) and u.startswith("data:") else f"data:image/png;base64,{u}")
        return [u for u in out if u]

    async def _load_image(self, url, user):
        if url.startswith("data:"):
            return base64.b64decode(url.split(",", 1)[1])
        try:  # file id / URL: let Open WebUI resolve it with its own access checks
            from open_webui.utils.files import get_image_base64_from_url
            b = await get_image_base64_from_url(url, user=user)
            if b:
                return base64.b64decode(b.split(",", 1)[1])
        except Exception:
            pass
        return None

    @staticmethod
    def _task_reply(task, prompt):
        words = re.sub(r"\s+", " ", prompt).strip().split(" ")
        short = " ".join(words[:6]) + ("..." if len(words) > 6 else "")
        if task == "title_generation":
            return json.dumps({"title": f"🧊 {short}" if short else "🧊 3D Angle"})
        if task == "tags_generation":
            return json.dumps({"tags": ["Image"]})
        if task == "follow_up_generation":
            return json.dumps({"follow_ups": []})
        if task == "query_generation":
            return json.dumps({"queries": []})
        if task == "image_prompt_generation":
            return json.dumps({"prompt": prompt})
        if task == "emoji_generation":
            return "🧊"
        return ""

    async def _status(self, emitter, text, done=False):
        if emitter:
            await emitter({"type": "status", "data": {"description": text, "done": done}})

    async def _unload_llms(self, session):
        names = []
        try:
            async with session.get(f"{self.valves.LLAMA_URL}/models", timeout=aiohttp.ClientTimeout(total=10)) as r:
                data = await r.json()
            for m in data.get("data", []):
                if (m.get("status") or {}).get("value") in ("loaded", "loading"):
                    async with session.post(f"{self.valves.LLAMA_URL}/models/unload", json={"model": m["id"]},
                                            timeout=aiohttp.ClientTimeout(total=30)) as r:
                        await r.read()
                    names.append(m["id"])
        except Exception:
            pass
        if names:
            await asyncio.sleep(2)
        return names

    # ---------- main ----------
    async def pipe(self, body: dict, __user__: dict = None, __request__=None, __metadata__: dict = None,
                   __event_emitter__=None, __task__=None):
        messages = body.get("messages") or []
        users = [m for m in messages if m.get("role") == "user"]
        text = self._text(users[-1].get("content")) if users else ""
        if __task__:
            return self._task_reply(str(__task__), text)
        variant = body.get("model", "").split(".", 1)[-1]
        if variant not in VARIANTS:
            variant = "full"
        vname = VARIANTS[variant]["name"]
        uv = (__user__ or {}).get("valves")
        mp = max(0.25, min(2.0, float(getattr(uv, "MEGAPIXELS", 1.0) if uv else 1.0)))
        show_guide = bool(getattr(uv, "SHOW_GUIDE", False)) if uv else False
        meta = __metadata__ or {}

        user_obj = None
        try:
            from open_webui.models.users import Users
            user_obj = await Users.get_user_by_id(__user__["id"])
        except Exception:
            pass
        img_bytes, img_src = None, None
        for i, m in enumerate(reversed(users)):  # newest user image wins; follow-ups reuse an earlier one
            urls = self._images_in(m)
            if urls:
                img_bytes = await self._load_image(urls[-1], user_obj)
                img_src = "this message" if i == 0 else "an earlier message"
                if img_bytes:
                    break
        if not img_bytes:
            return HELP

        views, distance, remove_bg, turntable = parse_request(text, max(1, int(self.valves.MAX_VIEWS)))
        guessed = not views
        if guessed:
            views = [(45.0, 10.0, describe(45.0, 10.0))]
        auto_bg = remove_bg is None
        if auto_bg:  # the back of a scene is a wall; isolating the subject gives far better rear views
            remove_bg = any(abs(az) >= 120 for az, _, _ in views)

        from PIL import Image
        im = Image.open(io.BytesIO(img_bytes))
        im = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
        if im.width * im.height > 4_200_000:
            k = math.sqrt(4_000_000 / (im.width * im.height))
            im = im.resize((int(im.width * k), int(im.height * k)), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        png = buf.getvalue()
        ratio = im.width / im.height
        px = mp * 1024 * 1024
        rw = max(256, int(round(math.sqrt(px * ratio) / 32)) * 32)
        rh = max(256, int(round(math.sqrt(px / ratio) / 32)) * 32)
        resolution = max(512, int(round(math.sqrt(px) / 32)) * 32)
        seed = random.randint(1, 2**40)
        t_start = time.time()

        C = self.valves.COMFYUI_URL
        async with aiohttp.ClientSession() as session:
            if self.valves.UNLOAD_LLMS:
                await self._status(__event_emitter__, "Freeing the GPU...")
                await self._unload_llms(session)
            # content-addressed name: the same image -> ComfyUI reuses its cached 3D model on follow-ups
            name = f"anyangle_{hashlib.sha1(png).hexdigest()[:16]}.png"
            form = aiohttp.FormData()
            form.add_field("image", png, filename=name, content_type="image/png")
            form.add_field("overwrite", "true")
            async with session.post(f"{C}/upload/image", data=form) as r:
                if r.status != 200:
                    return f"Could not upload the image to ComfyUI: {(await r.text())[:500]}"
                up = await r.json()
            img_name = (up.get("subfolder") + "/" if up.get("subfolder") else "") + up["name"]
            frames = int(self.valves.TURNTABLE_FRAMES) if turntable else 0
            wf = build_workflow(img_name, views, distance, rw, rh, resolution, seed, variant, remove_bg, frames, show_guide)
            n = len(views)
            label = f"{n} view{'s' if n > 1 else ''}"
            await self._status(__event_emitter__, f"{vname}: building the 3D model, then {label}...")
            async with session.post(f"{C}/prompt", json={"prompt": wf, "client_id": str(uuid.uuid4())}) as r:
                if r.status != 200:
                    await self._status(__event_emitter__, "ComfyUI rejected the workflow", True)
                    return f"ComfyUI rejected the workflow:\n```\n{(await r.text())[:1500]}\n```"
                pid = (await r.json())["prompt_id"]
            t0, last = time.time(), 0
            while True:
                await asyncio.sleep(1)
                async with session.get(f"{C}/history/{pid}") as r:
                    hist = await r.json()
                st = hist.get(pid, {}).get("status", {})
                if st.get("completed") or st.get("status_str") in ("success", "error"):
                    break
                el = int(time.time() - t0)
                if el - last >= 10:
                    last = el
                    await self._status(__event_emitter__, f"{vname}: rendering {label}... {el}s")
                if el > self.valves.TIMEOUT_S:
                    await self._status(__event_emitter__, "Timed out", True)
                    return f"ComfyUI did not finish within {self.valves.TIMEOUT_S}s (prompt id {pid})."
            if st.get("status_str") == "error":
                err = next((m[1] for m in st.get("messages", []) if m[0] == "execution_error"), {})
                await self._status(__event_emitter__, "Failed", True)
                return f"ComfyUI error in node {err.get('node_type')}: {err.get('exception_message', 'unknown error')}"

            outs = hist[pid].get("outputs", {})

            async def fetch(it):
                params = {"filename": it["filename"], "subfolder": it.get("subfolder", ""), "type": it.get("type", "output")}
                async with session.get(f"{C}/view", params=params) as r:
                    return await r.read()

            views_png, guides_png, video = [], [], None
            for i in range(n):
                for it in outs.get(f"save_{i}", {}).get("images", []):
                    views_png.append(await fetch(it))
                for it in outs.get(f"guide_{i}", {}).get("images", []):
                    guides_png.append(await fetch(it))
            for key, items in outs.get("tsave", {}).items():
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict) and it.get("filename", "").endswith(".mp4"):
                            video = await fetch(it)

        if not views_png:
            await self._status(__event_emitter__, "No image produced", True)
            return "The workflow finished without producing an image."

        from open_webui.routers.images import upload_image

        desc = "; ".join(lab for _, _, lab in views)
        files = []
        for data in views_png + guides_png:
            _, f = await upload_image(__request__, data, "image/png",
                                      {"chat_id": meta.get("chat_id"), "message_id": meta.get("message_id"),
                                       "prompt": f"{vname}: {desc}"}, user_obj)
            files.append({"type": "image", **f})
        vid_md = ""
        if video:
            _, vf = await upload_image(__request__, video, "video/mp4",
                                       {"chat_id": meta.get("chat_id"), "message_id": meta.get("message_id"),
                                        "prompt": f"{vname}: turntable"}, user_obj)
            vid_md = f"<video>{vf['url']}</video>\n\n"
        secs = time.time() - t_start
        took = f"{secs / 60:.1f} min" if secs >= 120 else f"{secs:.0f}s"
        await self._status(__event_emitter__, f"Done in {took}", True)
        if __event_emitter__ and meta.get("chat_id") and meta.get("message_id"):
            await __event_emitter__({"type": "files", "data": {"files": files}})
            pics = ""
        else:
            pics = "\n".join(f"![view]({f['url']})" for f in files) + "\n\n"

        lines = [f"{i + 1}. {lab}" for i, (_, _, lab) in enumerate(views)]
        notes = []
        if guessed:
            notes.append("No camera direction found in your message, so I used ¾ right, slightly above. Say e.g. \"from behind\" or \"30 degrees left\".")
        if remove_bg:
            notes.append("Background removed for the 3D model" + (" (automatic for rear views; say \"keep background\" to turn off)." if auto_bg else "."))
        if show_guide:
            notes.append(f"The last {len(guides_png)} image(s) are the rough 3D renders used as camera guides.")
        return (f"{pics}{vid_md}**{vname}** · {rw}x{rh} · seed {seed} · {took} · image from {img_src}\n\n"
                + "\n".join(lines)
                + ("\n\n" + "\n".join(f"- {x}" for x in notes) if notes else "")
                + f"\n\n<details>\n<summary>How to ask</summary>\n\n{HELP}\n\n</details>")
