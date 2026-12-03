"""
title: ComfyUI Image Models
author: ubusrv homelab
version: 1.1.0
description: Each ComfyUI workflow in WORKFLOW_DIR appears as a model ("🎨 ..."). Type what you want, get an image. Before rendering, the Qwen-Image 2.1 prompt enhancer (Heretic, running in llama.cpp) rewrites the request into a detailed prompt and picks the aspect ratio. Specs with an "edit" workflow also edit an image attached to the latest message (the instruction is used as typed).
"""
import asyncio
import base64
import copy
import hashlib
import io
import json
import math
import os
import random
import re
import time
import uuid

import aiohttp
from pydantic import BaseModel, Field


class Pipe:
    class Valves(BaseModel):
        COMFYUI_URL: str = Field(default="http://127.0.0.1:8188")
        LLAMA_URL: str = Field(default="http://127.0.0.1:8081")
        WORKFLOW_DIR: str = Field(default="/app/backend/data/comfyui-workflows")
        PE_MODEL: str = Field(default="qwen-image-pe-heretic", description="llama.cpp model that rewrites prompts (empty = off)")
        PE_UNLOAD_AFTER: bool = Field(default=True, description="Unload the enhancer right after use so ComfyUI gets the VRAM")
        TIMEOUT_S: int = Field(default=900)

    class UserValves(BaseModel):
        ENHANCE_PROMPT: bool = Field(default=True, description="Let the prompt enhancer rewrite your prompt and choose the aspect ratio")
        MEGAPIXELS: float = Field(default=1.0, description="Output size in megapixels (1.0 = 1024x1024 for square)")

    def __init__(self):
        self.type = "manifold"
        self.name = "🎨 "
        self.valves = self.Valves()

    # ---------- model list ----------
    def _specs(self) -> dict:
        specs = {}
        try:
            for f in sorted(os.listdir(self.valves.WORKFLOW_DIR)):
                if f.endswith(".json"):
                    try:
                        with open(os.path.join(self.valves.WORKFLOW_DIR, f)) as fh:
                            specs[f[:-5]] = json.load(fh)
                    except Exception:
                        pass
        except FileNotFoundError:
            pass
        return specs

    def pipes(self):
        return [{"id": k, "name": v.get("name", k)} for k, v in self._specs().items()]

    # ---------- helpers ----------
    @staticmethod
    def _last_user_text(messages) -> str:
        for m in reversed(messages or []):
            if m.get("role") == "user":
                c = m.get("content", "")
                if isinstance(c, list):
                    c = " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
                return (c or "").strip()
        return ""

    @staticmethod
    def _images_in(message) -> list:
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

    @staticmethod
    async def _load_image(url, user):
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
    def _png_for_edit(data: bytes) -> bytes:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        if im.width * im.height > 4_200_000:  # the workflow rescales anyway; keep the upload small
            k = math.sqrt(4_000_000 / (im.width * im.height))
            im = im.resize((int(im.width * k), int(im.height * k)), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()

    @staticmethod
    def _task_reply(task: str, prompt: str) -> str:
        # Open WebUI sends background tasks (titles, tags, follow-ups...) to the chat's model.
        # Answer them directly so they never trigger a render.
        words = re.sub(r"\s+", " ", prompt).strip().split(" ")
        short = " ".join(words[:6]) + ("..." if len(words) > 6 else "")
        if task == "title_generation":
            return json.dumps({"title": f"🎨 {short}" if short else "🎨 Image"})
        if task == "tags_generation":
            return json.dumps({"tags": ["Image"]})
        if task == "follow_up_generation":
            return json.dumps({"follow_ups": []})
        if task == "query_generation":
            return json.dumps({"queries": []})
        if task == "image_prompt_generation":
            return json.dumps({"prompt": prompt})
        if task == "emoji_generation":
            return "🎨"
        return ""

    @staticmethod
    def _size(ratio: str, megapixels: float, mult: int):
        try:
            a, b = [float(x) for x in re.split(r"\s*[:x/]\s*", (ratio or "1:1").strip())[:2]]
            r = max(0.25, min(4.0, a / b))
        except Exception:
            r = 1.0
        px = max(0.25, min(4.0, megapixels)) * 1024 * 1024
        w = math.sqrt(px * r)
        h = w / r
        return max(mult, int(round(w / mult)) * mult), max(mult, int(round(h / mult)) * mult)

    async def _status(self, emitter, text, done=False):
        if emitter:
            await emitter({"type": "status", "data": {"description": text, "done": done}})

    async def _enhance(self, session, prompt):
        """Returns (rewritten_prompt, wh_ratio), or (None, None) if the enhancer is unavailable."""
        path = os.path.join(self.valves.WORKFLOW_DIR, "pe_t2i_system_prompt.txt")
        try:
            with open(path) as fh:
                system = fh.read()
            body = {
                "model": self.valves.PE_MODEL,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                "chat_template_kwargs": {"enable_thinking": False},
                "max_tokens": 1500,
                "stream": False,
            }
            async with session.post(f"{self.valves.LLAMA_URL}/v1/chat/completions", json=body,
                                    timeout=aiohttp.ClientTimeout(total=240)) as r:
                data = await r.json()
            text = (data["choices"][0]["message"].get("content") or "").strip()
            s, e = text.find("{"), text.rfind("}") + 1
            out = json.loads(text[s:e])
            rp = (out.get("rewritten_prompt") or "").strip()
            return (rp or None), (out.get("wh_ratio") or None)
        except Exception:
            return None, None
        finally:
            if self.valves.PE_UNLOAD_AFTER:
                try:
                    async with session.post(f"{self.valves.LLAMA_URL}/models/unload", json={"model": self.valves.PE_MODEL},
                                            timeout=aiohttp.ClientTimeout(total=20)) as r:
                        await r.read()
                except Exception:
                    pass

    # ---------- main ----------
    async def pipe(self, body: dict, __user__: dict = None, __request__=None, __metadata__: dict = None,
                   __event_emitter__=None, __task__=None):
        prompt = self._last_user_text(body.get("messages"))
        if __task__:
            return self._task_reply(str(__task__), prompt)
        key = body.get("model", "").split(".", 1)[-1]
        spec = self._specs().get(key)
        if not spec:
            return f"No workflow named '{key}' in {self.valves.WORKFLOW_DIR}."
        edit = spec.get("edit")
        users = [m for m in body.get("messages") or [] if m.get("role") == "user"]
        img_urls = self._images_in(users[-1]) if (edit and users) else []
        if not prompt:
            return "Tell me how to change the image." if img_urls else "Describe the image you want."
        uv = (__user__ or {}).get("valves")
        enhance = getattr(uv, "ENHANCE_PROMPT", True) if uv else True
        mp = getattr(uv, "MEGAPIXELS", spec.get("megapixels", 1.0)) if uv else spec.get("megapixels", 1.0)
        name = spec.get("name", key)
        meta = __metadata__ or {}
        t_start = time.time()

        from open_webui.models.users import Users
        user = await Users.get_user_by_id(__user__["id"])
        img_png = None
        if img_urls:
            raw = await self._load_image(img_urls[-1], user)
            if not raw:
                return "I couldn't read the attached image. Try attaching it again."
            try:
                img_png = self._png_for_edit(raw)
            except Exception as e:
                return f"I couldn't open the attached image ({e})."

        async with aiohttp.ClientSession() as session:
            C = self.valves.COMFYUI_URL
            final_prompt, ratio, enhanced = prompt, spec.get("default_ratio", "1:1"), False
            seed = random.randint(1, 2**48)
            if img_png:
                # Edit: the instruction goes in as typed (the enhancer writes t2i scene prompts, not edits).
                form = aiohttp.FormData()
                form.add_field("image", img_png, filename=f"owui_edit_{hashlib.sha1(img_png).hexdigest()[:16]}.png",
                               content_type="image/png")
                form.add_field("overwrite", "true")
                async with session.post(f"{C}/upload/image", data=form) as r:
                    if r.status != 200:
                        return f"Could not upload the image to ComfyUI: {(await r.text())[:500]}"
                    up = await r.json()
                img_name = (up.get("subfolder") + "/" if up.get("subfolder") else "") + up["name"]
                wf = copy.deepcopy(edit["workflow"])
                values = {"prompt": final_prompt, "seed": seed, "image": img_name,
                          "megapixels": max(0.25, min(4.0, float(mp)))}
                for field, targets in edit.get("inputs", {}).items():
                    for node_id, inp in targets:
                        wf[node_id]["inputs"][inp] = values[field]
                size_txt = f"~{values['megapixels']:g} MP"
                await self._status(__event_emitter__, f"Editing with {name}...")
            else:
                if enhance and self.valves.PE_MODEL:
                    await self._status(__event_emitter__, "Enhancing prompt...")
                    rp, rr = await self._enhance(session, prompt)
                    if rp:
                        final_prompt, enhanced = rp, True
                        ratio = rr or ratio
                w, h = self._size(ratio, mp, int(spec.get("multiple", 64)))
                wf = copy.deepcopy(spec["workflow"])
                values = {"prompt": final_prompt, "width": w, "height": h, "seed": seed}
                for field, targets in spec.get("inputs", {}).items():
                    for node_id, inp in targets:
                        wf[node_id]["inputs"][inp] = values[field]
                size_txt = f"{w}x{h}"
                await self._status(__event_emitter__, f"Rendering with {name} ({w}x{h})...")
            verb = "Editing" if img_png else "Rendering"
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
                    await self._status(__event_emitter__, f"{verb} with {name} ({size_txt})... {el}s")
                if el > self.valves.TIMEOUT_S:
                    await self._status(__event_emitter__, "Timed out", True)
                    return f"ComfyUI did not finish within {self.valves.TIMEOUT_S}s (prompt id {pid})."
            if st.get("status_str") == "error":
                err = next((m[1] for m in st.get("messages", []) if m[0] == "execution_error"), {})
                await self._status(__event_emitter__, "Image generation failed", True)
                return f"ComfyUI error in node {err.get('node_type')}: {err.get('exception_message', 'unknown error')}"

            images = []
            for node_id, out in hist[pid].get("outputs", {}).items():
                for im in out.get("images", []):
                    params = {"filename": im["filename"], "subfolder": im.get("subfolder", ""), "type": im.get("type", "output")}
                    async with session.get(f"{C}/view", params=params) as r:
                        images.append(await r.read())

        if not images:
            await self._status(__event_emitter__, "No image produced", True)
            return "The workflow finished without producing an image."

        from open_webui.routers.images import upload_image

        if img_png:  # report the real output size
            try:
                from PIL import Image
                with Image.open(io.BytesIO(images[0])) as im:
                    size_txt = f"{im.width}x{im.height}"
            except Exception:
                pass
        files = []
        for data in images:
            _, f = await upload_image(__request__, data, "image/png",
                                      {"chat_id": meta.get("chat_id"), "message_id": meta.get("message_id"),
                                       "prompt": final_prompt}, user)
            files.append({"type": "image", **f})
        secs = time.time() - t_start
        await self._status(__event_emitter__, f"Image created in {secs:.0f}s", True)
        if __event_emitter__ and meta.get("chat_id") and meta.get("message_id"):
            # In a chat window: attach like Open WebUI's own image generation does.
            await __event_emitter__({"type": "files", "data": {"files": files}})
            pics = ""
        else:
            pics = "\n".join(f"![image]({f['url']})" for f in files) + "\n\n"
        if img_png:
            note = "Edit instruction"
        else:
            note = "Enhanced prompt" if enhanced else ("Prompt (enhancer unavailable)" if enhance and self.valves.PE_MODEL else "Prompt")
        tip = "\n\n_Attach an image to your message to edit it with this model._" if (edit and not img_png) else ""
        return (f"{pics}**{name}** · {'edit · ' if img_png else ''}{size_txt} · seed {seed} · {secs:.0f}s\n\n"
                f"<details>\n<summary>{note}</summary>\n\n{final_prompt}\n\n</details>{tip}")
