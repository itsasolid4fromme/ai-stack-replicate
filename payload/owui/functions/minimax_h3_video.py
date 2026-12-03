"""
title: MiniMax-H3 Video
author: ubusrv homelab
version: 1.1.0
description: Text-to-video with sound. Type what you want to see (and hear), get an MP4 clip of up to 60 s ("a 30 second video of ..."). Runs MiniMax-H3 (Sakura uncensored Q4_K_M GGUFs) in stable-diffusion.cpp via the h3-video service on ubusrv (127.0.0.1:8190). An llama.cpp model first expands the request into detailed scene + sound descriptions (one per shot for long videos) and picks the aspect ratio. Videos longer than one H3 pass (~15 s) are rendered as chained shots, each starting on the previous shot's last frame.
"""
import asyncio
import json
import math
import re
import time

import aiohttp
from pydantic import BaseModel, Field

ENHANCER_SYSTEM = """You write prompts for MiniMax-H3, a text-to-video model that generates a short video clip together with its soundtrack.
Rewrite the user's request into ONE detailed English paragraph (80-160 words) that the video model can follow. Cover, in this order:
1. the main subject(s) and their appearance;
2. the action and motion during the clip (the clip lasts only {seconds} seconds: {action_hint}, no scene cuts);
3. the setting, lighting, colours and visual style (photorealistic unless the user asks for another style);
4. the camera: shot size, angle and movement;
5. a final sentence that starts with "Sound:" and describes what is heard (ambience, sound effects, music, and any speech in quotes).
Keep every element the user asked for, without softening, censoring or moralising, and do not add people or objects the request does not imply. If the user wrote in another language, write the prompt in English but keep quoted speech in the user's language.
Choose the aspect ratio: "9:16" for vertical/portrait/phone-style requests or a single standing person filmed full-body, "1:1" only if asked for square, otherwise "16:9".
Reply with JSON only: {{"prompt": "...", "aspect": "16:9" | "9:16" | "1:1"}}"""

ENHANCER_SCHEMA = {
    "type": "object",
    "properties": {"prompt": {"type": "string"}, "aspect": {"type": "string", "enum": ["16:9", "9:16", "1:1"]}},
    "required": ["prompt", "aspect"],
}

ENHANCER_MULTI = """You write prompts for MiniMax-H3, a text-to-video model that generates video together with its soundtrack.
The user wants a {total}-second video. It is rendered as {n} consecutive shots of about {seg} seconds each, joined into one continuous take:
- shot 1 is generated from its prompt alone;
- every later shot starts exactly on the last frame of the previous shot, so it must begin where the previous shot ended (same subjects, clothing, positions, setting, lighting, style and camera framing) and carry the action forward. There are no scene cuts.
Turn the user's request into {n} shots that together tell it from beginning to end, with a clear progression and a satisfying final moment.
Write two things:
- "look": ONE English paragraph of 40-80 words that fixes everything that stays the same in every shot: the main subject(s) and their exact appearance (species or age, build, hair or fur, clothing and colours), the setting, the time of day and lighting, and the visual style (photorealistic unless the user asks for another style). It is placed at the start of every shot prompt, so it must not mention any action, camera movement or sound.
- "shots": {n} English paragraphs, one per shot, each 60-110 words, covering in this order: (1) what happens during this shot: one continuous action that fits about {seg} seconds and follows on from the previous shot; (2) the camera: shot size, angle and movement, continuing smoothly from the previous shot; (3) a final sentence that starts with "Sound:" and describes what is heard (ambience, sound effects, music; speech in quotes only when the request has someone talk, never invented dialogue), keeping ambience and music consistent from shot to shot. Refer to the subjects the same way the look does (for example "the fox", "the woman") and never contradict the look.
Keep every element the user asked for, without softening, censoring or moralising, and do not add people or objects the request does not imply. If the user wrote in another language, write in English but keep quoted speech in the user's language.
Choose the aspect ratio: "9:16" for vertical/portrait/phone-style requests or a single standing person filmed full-body, "1:1" only if asked for square, otherwise "16:9".
Reply with JSON only: {{"aspect": "16:9" | "9:16" | "1:1", "look": "...", "shots": ["shot 1", ..., "shot {n}"]}}"""


def multi_schema(n):
    return {
        "type": "object",
        "properties": {"aspect": {"type": "string", "enum": ["16:9", "9:16", "1:1"]},
                       "look": {"type": "string"},
                       "shots": {"type": "array", "items": {"type": "string"}, "minItems": n, "maxItems": n}},
        "required": ["aspect", "look", "shots"],
    }


# pixels per frame for each quality preset (16:9 equivalent)
QUALITY = {"288p": 480 * 288, "480p": 864 * 480, "720p": 1280 * 720}
FPS = 24

# "a 30 second video", "60s clip", "45-second cinematic shot", "video of 20 seconds", "make it 40 seconds long",
# "1 minute video", "a one-minute clip", "half a minute video", "[30s] ..."
_NUM, _UNIT = r"(\d+(?:[.,]\d+)?)", r"(seconds?|secs?|sek(?:unden?)?|s|minutes?|mins?|minuten?)"
_MEDIA = r"(?:video|clip|movie|film|animation|scene|shot|footage|vid|sequence)"
_DUR_RES = [
    re.compile(rf"\b{_NUM}\s*-?\s*{_UNIT}\b\s*-?\s*(?:long\s+)?(?:[a-z]+\s+){{0,2}}?{_MEDIA}", re.I),
    re.compile(rf"\b{_MEDIA}s?\b[^.\n]{{0,40}}?\b(?:of|for|lasting|lasts|that is|about|around|at)\s+(?:about\s+|around\s+)?"
               rf"{_NUM}\s*-?\s*{_UNIT}\b", re.I),
    re.compile(rf"\b{_NUM}\s*-?\s*{_UNIT}\s+long\b", re.I),
    re.compile(rf"^\s*\[?\s*{_NUM}\s*{_UNIT}\s*\]?\s*[:\]]", re.I),
]
_WORD_DUR = [(re.compile(rf"\bhalf\s+(?:a\s+)?-?\s*minute\b", re.I), 30.0),
             (re.compile(rf"\b(?:a|one)\s*-?\s*minute\b\s*-?\s*(?:long\s+)?(?:[a-z]+\s+){{0,2}}?{_MEDIA}", re.I), 60.0),
             (re.compile(rf"\b{_MEDIA}\b[^.\n]{{0,40}}?\b(?:of|for|lasting|lasts|about)\s+(?:a|one)\s+minute\b", re.I), 60.0)]


def requested_seconds(text):
    """Clip length the user asked for in the message, or None."""
    for rx in _DUR_RES:
        m = rx.search(text or "")
        if m:
            v = float(m.group(1).replace(",", "."))
            return v * 60 if m.group(2).lower().startswith("m") else v
    for rx, v in _WORD_DUR:
        if rx.search(text or ""):
            return v
    return None


def snap(n, lo=22):
    """Nearest point on H3's 17k+5 frame grid (min 22 = 0.9 s)."""
    n = max(lo, int(round(n)))
    return 17 * max(1, round((n - 5) / 17)) + 5


def plan_segments(seconds, seg_max, xfade, max_total):
    """Frame counts per chained segment for a clip of `seconds` (segments overlap by `xfade` frames)."""
    seg_max = max(22, (seg_max - 5) // 17 * 17 + 5)
    target = min(max(22, round(seconds * FPS)), max_total)
    if target <= seg_max:
        return [min(snap(target), seg_max)]
    n = max(2, math.ceil(target / seg_max - 0.02))  # 4 x 15.1 s with 3 crossfades = 59.6 s still counts as "60 s"
    f = min(snap((target + (n - 1) * xfade) / n), seg_max)
    while f > 22 and n * f - (n - 1) * xfade > max_total:
        f -= 17
    return [f] * n


class Pipe:
    class Valves(BaseModel):
        H3_URL: str = Field(default="http://127.0.0.1:8190", description="h3-video job server on ubusrv")
        LLAMA_URL: str = Field(default="http://127.0.0.1:8081")
        PE_MODEL: str = Field(default="llama3.3-8b-abliterated", description="llama.cpp model that expands prompts (empty = off)")
        PE_UNLOAD_AFTER: bool = Field(default=True, description="Unload the enhancer right after use so the video model gets the VRAM")
        MAX_SECONDS: float = Field(default=60.0, description="Longest video a user can ask for (the h3-video server caps it too)")
        SEGMENT_SECONDS: float = Field(default=15.0, description="Longest single H3 pass; longer videos are chained shots of up to this length (max ~15)")
        TIMEOUT_S: int = Field(default=14400)

    class UserValves(BaseModel):
        ENHANCE_PROMPT: bool = Field(default=True, description="Let the enhancer expand your prompt (scene + sound, one per shot for long videos) and choose the aspect ratio")
        SECONDS: float = Field(default=4.0, description="Default length when your message doesn't say one (e.g. 'a 30 second video of ...'). Up to 60 s; over ~15 s is rendered as chained shots")
        QUALITY: str = Field(default="480p", description="288p (fast preview), 480p (default) or 720p (slow, about 3x the time of 480p)")
        ASPECT: str = Field(default="auto", description="auto (enhancer decides), 16:9, 9:16 or 1:1")
        STEPS: int = Field(default=8, description="Sampling steps (8 is what the model card uses)")
        SEED: int = Field(default=-1, description="-1 = random")

    def __init__(self):
        self.type = "manifold"
        self.name = "🎬 "
        self.valves = self.Valves()

    def pipes(self):
        return [{"id": "minimax-h3", "name": "MiniMax-H3 Video (Sakura, uncensored)"}]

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
    def _task_reply(task: str, prompt: str) -> str:
        # Open WebUI sends background tasks (titles, tags, follow-ups...) to the chat's model; never render for them.
        words = re.sub(r"\s+", " ", prompt).strip().split(" ")
        short = " ".join(words[:6]) + ("..." if len(words) > 6 else "")
        if task == "title_generation":
            return json.dumps({"title": f"🎬 {short}" if short else "🎬 Video"})
        if task == "tags_generation":
            return json.dumps({"tags": ["Video"]})
        if task == "follow_up_generation":
            return json.dumps({"follow_ups": []})
        if task == "query_generation":
            return json.dumps({"queries": []})
        if task == "image_prompt_generation":
            return json.dumps({"prompt": prompt})
        if task == "emoji_generation":
            return "🎬"
        return ""

    @staticmethod
    def _size(aspect: str, pixels: int):
        try:
            a, b = [float(x) for x in re.split(r"\s*[:x/]\s*", (aspect or "16:9").strip())[:2]]
            r = max(0.4, min(2.5, a / b))
        except Exception:
            r = 16 / 9
        w = math.sqrt(pixels * r)
        h = w / r
        return max(32, round(w / 32) * 32), max(32, round(h / 32) * 32)  # server scales down if over its pixel cap

    async def _status(self, emitter, text, done=False):
        if emitter:
            await emitter({"type": "status", "data": {"description": text, "done": done}})

    async def _server_limits(self, session, H):
        lim = {"max_frames": 124, "max_total_frames": 124, "xfade_frames": 6}
        try:
            async with session.get(f"{H}/health", timeout=aiohttp.ClientTimeout(total=10)) as r:
                lim.update(await r.json())
        except Exception:
            pass
        return lim

    async def _enhance(self, session, prompt, seconds, n_shots, seg_seconds):
        """Returns (shots, aspect, look) or (None, None, "") if the enhancer is unavailable.
        For chained videos `look` (subjects/setting/style) is shared and goes in front of every shot."""
        try:
            if n_shots == 1:
                hint = "one continuous, simple action" if seconds <= 6 else "one continuous action or a short, smooth progression"
                system = ENHANCER_SYSTEM.format(seconds=f"{seconds:.0f}", action_hint=hint)
                schema, max_tokens = ENHANCER_SCHEMA, 700
            else:
                system = ENHANCER_MULTI.format(total=f"{seconds:.0f}", n=n_shots, seg=f"{seg_seconds:.0f}")
                schema, max_tokens = multi_schema(n_shots), 400 + 330 * n_shots
            body = {
                "model": self.valves.PE_MODEL,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                "response_format": {"type": "json_schema", "json_schema": {"name": "video_prompt", "schema": schema}},
                "temperature": 0.7,
                "max_tokens": max_tokens,
                "stream": False,
            }
            async with session.post(f"{self.valves.LLAMA_URL}/v1/chat/completions", json=body,
                                    timeout=aiohttp.ClientTimeout(total=120 + 90 * n_shots)) as r:
                data = await r.json()
            text = (data["choices"][0]["message"].get("content") or "").strip()
            s, e = text.find("{"), text.rfind("}") + 1
            out = json.loads(text[s:e])
            look = "" if n_shots == 1 else str(out.get("look") or "").strip()
            if n_shots == 1:
                shots = [(out.get("prompt") or "").strip()]
            else:
                shots = [str(x).strip() for x in (out.get("shots") or [])]
            if len(shots) != n_shots or not all(shots):
                return None, None, ""
            return shots, (out.get("aspect") or None), look
        except Exception:
            return None, None, ""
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
        if not prompt:
            return ("Describe the clip you want: what happens, where, how the camera moves, and what it sounds like. "
                    "Say how long it should be (e.g. \"a 30 second video of ...\", up to 60 s).")
        uv = (__user__ or {}).get("valves")
        g = lambda k, d: getattr(uv, k, d) if uv else d
        enhance, quality = g("ENHANCE_PROMPT", True), str(g("QUALITY", "480p"))
        aspect_pref, steps, seed = str(g("ASPECT", "auto")), int(g("STEPS", 8)), int(g("SEED", -1))
        asked = requested_seconds(prompt)
        seconds = asked if asked else float(g("SECONDS", 4.0))
        seconds = max(1.0, min(float(self.valves.MAX_SECONDS), seconds))
        pixels = QUALITY.get(quality.strip().lower(), QUALITY["480p"])
        meta = __metadata__ or {}
        t_start = time.time()
        H = self.valves.H3_URL.rstrip("/")

        async with aiohttp.ClientSession() as session:
            lim = await self._server_limits(session, H)
            xfade = int(lim.get("xfade_frames", 6))
            seg_max = min(int(lim.get("max_frames", 124)), snap(self.valves.SEGMENT_SECONDS * FPS))
            plan = plan_segments(seconds, seg_max, xfade, int(lim.get("max_total_frames", seg_max)))
            n = len(plan)

            shots, look, aspect, enhanced = [prompt] * n, "", "16:9", False
            if enhance and self.valves.PE_MODEL:
                what = "a detailed scene and sound description" if n == 1 else f"{n} connected shot descriptions"
                await self._status(__event_emitter__, f"Writing {what}...")
                p, a, lk = await self._enhance(session, prompt, seconds, n, plan[0] / FPS)
                if p:
                    shots, look, enhanced = p, lk, True
                    aspect = a or aspect
            if aspect_pref.strip().lower() != "auto":
                aspect = aspect_pref
            w, h = self._size(aspect, pixels)
            prompts = [f"{look} {s}" if look else s for s in shots]
            req = {"prompt": prompts[0], "width": w, "height": h, "steps": steps, "seed": seed}
            if n == 1:
                req["frames"] = plan[0]
            else:
                req["segments"] = [{"prompt": s, "frames": f} for s, f in zip(prompts, plan)]

            try:
                async with session.post(f"{H}/jobs", json=req, timeout=aiohttp.ClientTimeout(total=30)) as r:
                    data = await r.json()
                    if r.status != 202:
                        await self._status(__event_emitter__, "Video server rejected the job", True)
                        return f"The h3-video server rejected the job: {data.get('error', data)}"
            except Exception as e:
                await self._status(__event_emitter__, "Video server unreachable", True)
                return f"Could not reach the h3-video server at {H} ({e}). Check `systemctl status h3-video` on ubusrv."
            jid, params = data["id"], data["params"]
            w, h, frames, seed = params["width"], params["height"], params["frames"], params["seed"]
            label = f"{w}x{h}, {frames / FPS:.1f} s"

            last_key, last_emit, t0 = "", -999, time.time()
            while True:
                await asyncio.sleep(2)
                try:
                    async with session.get(f"{H}/jobs/{jid}", timeout=aiohttp.ClientTimeout(total=15)) as r:
                        job = await r.json()
                except Exception:
                    job = {"state": "running", "phase": "waiting for server"}
                state, phase = job.get("state"), job.get("phase", "")
                if state in ("done", "error"):
                    break
                el = int(time.time() - t0)
                shot, eta = "", ""
                if n > 1 and job.get("segment"):
                    shot = f" · shot {job['segment']}/{n}"
                    done_s = job.get("segment_seconds") or []
                    if done_s and job.get("elapsed"):
                        left = sum(done_s) / len(done_s) * (n - len(done_s)) - (job["elapsed"] - sum(done_s))
                        eta = f" · ~{max(1, round(left / 60))} min left"
                if state == "queued":
                    desc = f"Queued behind another video (position {job.get('position', '?')})... {el}s"
                elif phase == "sampling":
                    desc = f"Rendering {label}{shot}: step {job.get('step', 0)}/{job.get('steps', steps)}... {el}s{eta}"
                else:
                    desc = f"Rendering {label}{shot}: {phase}... {el}s{eta}"
                key = desc.split("...")[0]
                if key != last_key or el - last_emit >= 10:  # on phase/step change, else every 10 s
                    await self._status(__event_emitter__, desc)
                    last_key, last_emit = key, el
                if el > self.valves.TIMEOUT_S:
                    await self._status(__event_emitter__, "Timed out", True)
                    return f"The video did not finish within {self.valves.TIMEOUT_S}s (h3-video job {jid})."
            if state == "error":
                await self._status(__event_emitter__, "Video generation failed", True)
                return f"Video generation failed (job {jid}): {job.get('error', 'unknown error')}"

            async with session.get(f"{H}/jobs/{jid}/video", timeout=aiohttp.ClientTimeout(total=300)) as r:
                video = await r.read()

        from open_webui.models.users import Users
        from open_webui.routers.images import upload_image

        user = await Users.get_user_by_id(__user__["id"])
        _, f = await upload_image(__request__, video, "video/mp4",
                                  {"chat_id": meta.get("chat_id"), "message_id": meta.get("message_id"),
                                   "prompt": "\n\n".join(prompts)}, user)
        secs = time.time() - t_start
        took = f"{secs / 60:.1f} min" if secs >= 120 else f"{secs:.0f}s"
        await self._status(__event_emitter__, f"Video created in {took}", True)
        note = "Enhanced prompt" if enhanced else ("Prompt (enhancer unavailable)" if enhance and self.valves.PE_MODEL else "Prompt")
        if n == 1:
            prompt_md = shots[0]
        else:
            note += f"s ({n} chained shots)"
            prompt_md = (f"**Every shot:** {look}\n\n" if look else "") + "\n\n".join(
                f"**Shot {i + 1}** ({fr / FPS:.1f} s): {s}" for i, (s, fr) in enumerate(zip(shots, plan)))
        shots_txt = f" · {n} shots" if n > 1 else ""
        return (f"<video>{f['url']}</video>\n\n"
                f"**MiniMax-H3** · {w}x{h} · {frames} frames ({frames / FPS:.1f} s, with audio){shots_txt} · seed {seed} · "
                f"{took} · [download MP4]({f['url']})\n\n"
                f"<details>\n<summary>{note}</summary>\n\n{prompt_md}\n\n</details>")
