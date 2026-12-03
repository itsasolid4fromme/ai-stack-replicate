#!/usr/bin/env python3
"""h3-video: tiny job server that renders MiniMax-H3 text-to-audio-video clips with stable-diffusion.cpp.

ubusrv (one RTX 4080 SUPER, 30 GiB RAM) shares the GPU between the llama.cpp router (:8081), ComfyUI (:8188)
and this service. Jobs run one at a time. Before each sd-cli run, ComfyUI is told to free its models and the
router's GPU-resident models are unloaded. Then sd-cli runs (CUDA; encoder streamed from disk,
denoiser+VAEs kept in RAM) and the MJPEG/PCM AVI is converted to H.264/AAC MP4 for browsers.

Long videos (up to ~60 s) are chained: H3 renders at most ~15 s per pass, so a job may carry a list of
segments. Segment 1 is text-to-video; every later segment is image-to-video (--init-img) from the last frame
of the previous one, and the segments are joined with a short video+audio crossfade (H3_XFADE_FRAMES).

API (127.0.0.1 only, no auth; Open WebUI's "MiniMax-H3 Video" pipe is the client):
  POST /jobs               {"prompt", "width"?, "height"?, "frames"?, "steps"?, "seed"?, "cfg"?,
                            "segments"?: [{"prompt"?, "frames"?}, ...]}            -> 202 {"id", "position", "params"}
  GET  /jobs/<id>          state/phase/progress JSON (segment, segments, segment_seconds for chained jobs)
  GET  /jobs/<id>/video    the MP4 (when state == "done")
  GET  /health
Config: /etc/default/h3-video (see the systemd unit).
"""
import json
import os
import queue
import random
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

E = os.environ.get
HOST, PORT = E("H3_HOST", "127.0.0.1"), int(E("H3_PORT", "8190"))
SD_CLI = E("H3_SD_CLI", "/opt/sdcpp/current/sd-cli")
MD = E("H3_MODEL_DIR", "/opt/sdcpp/models/minimax-h3")
DIFFUSION = E("H3_DIFFUSION", f"{MD}/Sakura-MiniMax-H3-FL2VA-Pruned-Q4_K_M-11.71GiB.gguf")
LLM = E("H3_LLM", f"{MD}/Sakura-MiniMax-H3-TextEncoder-Uncensored-Q4_K_M-14.05GiB.gguf")
VAE = E("H3_VAE", f"{MD}/minimax_h3_video_vae_fp16.safetensors")
AUDIO_VAE = E("H3_AUDIO_VAE", f"{MD}/minimax_h3_audio_vae_fp32.safetensors")
EXTRA_ARGS = E("H3_EXTRA_ARGS", "--offload-to-cpu --params-backend te=disk --max-vram -1").split()
JOBS_DIR = E("H3_JOBS_DIR", "/var/lib/h3-video/jobs")
JOB_TTL_H = float(E("H3_JOB_TTL_HOURS", "24"))
JOB_TIMEOUT_S = int(E("H3_JOB_TIMEOUT_S", "1800"))         # per sd-cli run (one segment)
MAX_PIXELS = int(E("H3_MAX_PIXELS", str(864 * 480)))      # per frame
MAX_FRAMES = int(E("H3_MAX_FRAMES", "124"))                # per segment, 17k+5 grid (362 = 15.1 s, H3's native max)
MAX_TOTAL_FRAMES = int(E("H3_MAX_TOTAL_FRAMES", "1448"))   # whole chained video after crossfades (~60 s)
MAX_SEGMENTS = int(E("H3_MAX_SEGMENTS", "12"))
XFADE_FRAMES = max(1, int(E("H3_XFADE_FRAMES", "6")))    # overlap between chained segments (6 = 0.25 s)
MAX_STEPS = int(E("H3_MAX_STEPS", "30"))
LLAMA_URL = E("H3_LLAMA_URL", "http://127.0.0.1:8081").rstrip("/")
COMFY_URL = E("H3_COMFY_URL", "http://127.0.0.1:8188").rstrip("/")
FPS = 24  # MiniMax-H3 always runs at 24 fps

jobs: dict = {}
jobs_lock = threading.Lock()
work: "queue.Queue[str]" = queue.Queue()


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def _http_json(url, body=None, timeout=10):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


def _gpu_free_mib():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout
        return int(out.strip().splitlines()[0])
    except Exception:
        return -1


def _llama_gpu_models():
    out = []
    for m in _http_json(f"{LLAMA_URL}/models").get("data", []):
        st = m.get("status") or {}
        if st.get("value") not in ("loaded", "loading"):
            continue
        args = st.get("args") or []
        if any(a in ("--device", "-dev") and i + 1 < len(args) and args[i + 1] == "none" for i, a in enumerate(args)):
            continue  # CPU-only preset holds no VRAM
        out.append(m["id"])
    return out


def free_vram(job):
    """Wait for a running ComfyUI job, ask ComfyUI to drop its models, unload llama.cpp GPU models."""
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        try:
            q = _http_json(f"{COMFY_URL}/queue")
            if not q.get("queue_running"):
                break
            job["phase"] = "waiting for ComfyUI"
        except Exception:
            break
        time.sleep(3)
    job["phase"] = "freeing VRAM"
    try:
        _http_json(f"{COMFY_URL}/free", {"unload_models": True, "free_memory": True})
    except Exception as e:
        log(f"comfyui /free skipped: {e}")
    try:
        for model in _llama_gpu_models():
            log(f"unloading llama.cpp model {model}")
            try:
                _http_json(f"{LLAMA_URL}/models/unload", {"model": model}, timeout=20)
            except Exception as e:
                log(f"unload {model} failed: {e}")
        t0 = time.monotonic()
        while time.monotonic() - t0 < 20 and _llama_gpu_models():
            time.sleep(0.5)
    except Exception as e:
        log(f"llama.cpp unload skipped: {e}")
    time.sleep(1.5)  # let the driver release memory
    job.setdefault("gpu_free_mib_at_start", _gpu_free_mib())


def align(v, m):
    return max(m, (int(v) + m - 1) // m * m)


def align_frames(n):
    n = max(5, int(n))
    k = (n - 5 + 16) // 17
    return 17 * k + 5


def seg_frames(v):
    f = align_frames(v)
    while f > MAX_FRAMES and f > 5:
        f -= 17
    return f


def output_frames(segs):
    return sum(s["frames"] for s in segs) - XFADE_FRAMES * (len(segs) - 1)


def validate(body):
    prompt = str(body.get("prompt") or "").strip()
    raw_segs = body.get("segments")
    if raw_segs is not None:
        if not isinstance(raw_segs, list) or not 1 <= len(raw_segs) <= MAX_SEGMENTS:
            raise ValueError(f"segments must be a list of 1..{MAX_SEGMENTS} items")
        segs = []
        for s in raw_segs:
            s = s if isinstance(s, dict) else {"prompt": str(s)}
            sp = str(s.get("prompt") or "").strip() or prompt
            if not sp:
                raise ValueError("every segment needs a prompt (or give a top-level prompt)")
            segs.append({"prompt": sp, "frames": seg_frames(s.get("frames", body.get("frames", MAX_FRAMES)))})
        if len(segs) > 1 and min(s["frames"] for s in segs) <= XFADE_FRAMES:
            raise ValueError(f"chained segments must be longer than the {XFADE_FRAMES}-frame crossfade")
        prompt = prompt or segs[0]["prompt"]
    else:
        if not prompt:
            raise ValueError("prompt is required")
        segs = [{"prompt": prompt, "frames": seg_frames(body.get("frames", 22))}]
    total = output_frames(segs)
    if total > MAX_TOTAL_FRAMES:
        raise ValueError(f"{total} output frames ({total / FPS:.1f} s) exceeds the {MAX_TOTAL_FRAMES}-frame "
                         f"({MAX_TOTAL_FRAMES / FPS:.1f} s) limit")
    w, h = align(body.get("width", 480), 32), align(body.get("height", 288), 32)
    if w * h > MAX_PIXELS:  # scale down, keep aspect
        s = (MAX_PIXELS / (w * h)) ** 0.5
        w, h = max(32, int(w * s) // 32 * 32), max(32, int(h * s) // 32 * 32)
    steps = max(1, min(MAX_STEPS, int(body.get("steps", 8))))
    seed = int(body.get("seed", -1))
    if seed < 0:
        seed = random.randint(0, 2**31 - 1 - MAX_SEGMENTS)
    cfg = float(body.get("cfg", 1.0))
    return {"prompt": prompt, "width": w, "height": h, "frames": total, "steps": steps, "seed": seed, "cfg": cfg,
            "segments": segs, "xfade_frames": XFADE_FRAMES if len(segs) > 1 else 0}


# sampler bars end in "s/it" or "it/s"; tensor-loading bars ("8/8 - 1.90GB/s") must not match
PROGRESS_RE = re.compile(r"\|\s*(\d+)/(\d+)\s+-\s+[\d.]+\s*(?:s/it|it/s)")


def run_sd(job, d, p, idx, seg, init_img):
    """One sd-cli pass. Returns the AVI path."""
    n = len(p["segments"])
    tag = "" if n == 1 else f"-seg{idx + 1:02d}"
    avi, logf = os.path.join(d, f"out{tag}.avi"), os.path.join(d, f"sd-cli{tag}.log")
    seed = p["seed"] + idx
    cmd = [SD_CLI, "-M", "vid_gen", "--diffusion-model", DIFFUSION, "--llm", LLM, "--vae", VAE,
           "--audio-vae", AUDIO_VAE, "-p", seg["prompt"], "--cfg-scale", str(p["cfg"]), "--steps", str(p["steps"]),
           "-W", str(p["width"]), "-H", str(p["height"]), "--video-frames", str(seg["frames"]), "--fps", str(FPS),
           "--rng", "cpu", "-s", str(seed), "--compression-quality", "95", "-o", avi, *EXTRA_ARGS]
    if init_img:
        cmd += ["--init-img", init_img]
    job.update(segment=idx + 1, step=0, phase="loading models")
    log(f"job {job['id']}: segment {idx + 1}/{n} {p['width']}x{p['height']} {seg['frames']}f {p['steps']} steps "
        f"seed {seed}{' from last frame' if init_img else ''}")
    with open(logf, "wb") as lf:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=d)
        job["pid"] = proc.pid
        sampling, buf, tail = False, b"", []
        t0 = time.monotonic()
        while True:
            chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
            if not chunk:
                break
            lf.write(chunk)
            lf.flush()
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for raw in parts:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                tail = (tail + [line])[-40:]
                if not sampling and job["phase"] == "loading models" and ("sampling using" in line or "qwen3vl" in line):
                    job["phase"] = "encoding prompt"
                if "get_learned_condition completed" in line:
                    sampling = True
                    job["phase"] = "sampling"
                elif sampling and job["phase"] == "sampling":
                    m = PROGRESS_RE.search(line)
                    if m and int(m.group(2)) == p["steps"]:
                        job["step"] = int(m.group(1))
                if "generating latent video completed" in line:
                    job["phase"] = "decoding"
            if time.monotonic() - t0 > JOB_TIMEOUT_S:
                proc.kill()
                raise RuntimeError(f"sd-cli exceeded {JOB_TIMEOUT_S}s on segment {idx + 1} and was killed")
        rc = proc.wait()
    job["log_tail"] = tail[-15:]
    if rc != 0 or not os.path.exists(avi):
        errs = [l for l in tail if "[E]" in l or "ERROR" in l or "rror" in l]
        where = f" (segment {idx + 1}/{n})" if n > 1 else ""
        raise RuntimeError(f"sd-cli exit code {rc}{where}: " + (" | ".join(errs[-3:]) or (tail[-1] if tail else "no output")))
    return avi


def last_frame(avi, png):
    # MJPEG is all-intra, so seeking to the last second is exact; -update 1 keeps overwriting -> the final frame
    r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-sseof", "-1", "-i", avi, "-an",
                        "-update", "1", png], capture_output=True, text=True, timeout=120)
    if r.returncode != 0 or not os.path.exists(png):
        raise RuntimeError("could not extract the last frame: " + r.stderr[-300:])
    return png


def encode_mp4(avis, segs, mp4):
    enc = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", "-preset", "medium", "-c:a", "aac", "-b:a", "192k",
           "-movflags", "+faststart", mp4]
    if len(avis) == 1:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", avis[0], *enc]
    else:
        # Segment k+1 starts on segment k's last frame: blend the seam with an XFADE_FRAMES overlap on both tracks.
        # Each track is first normalised to exactly frames/24 s, so video and audio stay in sync across seams.
        x = XFADE_FRAMES / FPS
        fl, lens = [], [s["frames"] / FPS for s in segs]
        for i, L in enumerate(lens):
            fl.append(f"[{i}:v]settb=AVTB,setpts=PTS-STARTPTS,fps={FPS},format=yuv420p[v{i}]")
            fl.append(f"[{i}:a]aresample=async=1,asetpts=PTS-STARTPTS,atrim=0:{L:.6f},apad=whole_dur={L:.6f}[a{i}]")
        vprev, aprev, acc = "v0", "a0", lens[0]
        for i in range(1, len(lens)):
            vo, ao = (f"vx{i}", f"ax{i}") if i < len(lens) - 1 else ("vout", "aout")
            fl.append(f"[{vprev}][v{i}]xfade=transition=fade:duration={x:.6f}:offset={acc - x:.6f}[{vo}]")
            fl.append(f"[{aprev}][a{i}]acrossfade=d={x:.6f}:c1=tri:c2=tri[{ao}]")
            vprev, aprev, acc = vo, ao, acc + lens[i] - x
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
        for a in avis:
            cmd += ["-i", a]
        cmd += ["-filter_complex", ";".join(fl), "-map", "[vout]", "-map", "[aout]", *enc]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg failed: " + r.stderr[-500:])


def run_job(jid):
    job = jobs[jid]
    d = os.path.join(JOBS_DIR, jid)
    p = job["params"]
    segs = p["segments"]
    job.update(state="running", started=time.time(), segment=0, segments=len(segs), segment_seconds=[])
    try:
        avis, init = [], None
        for i, seg in enumerate(segs):
            t_seg = time.time()
            free_vram(job)
            avi = run_sd(job, d, p, i, seg, init)
            avis.append(avi)
            if i < len(segs) - 1:
                job["phase"] = "extracting last frame"
                init = last_frame(avi, os.path.join(d, f"last-seg{i + 1:02d}.png"))
            job["segment_seconds"] = job["segment_seconds"] + [round(time.time() - t_seg, 1)]
        job["phase"] = "encoding mp4" if len(avis) == 1 else "joining segments"
        mp4 = os.path.join(d, "out.mp4")
        encode_mp4(avis, segs, mp4)
        for a in avis:
            os.remove(a)
        job.update(state="done", phase="done", seconds=round(time.time() - job["started"], 1),
                   duration_s=round(p["frames"] / FPS, 2), size_bytes=os.path.getsize(mp4))
        log(f"job {jid}: done in {job['seconds']}s ({len(segs)} segment(s), {job['duration_s']} s of video)")
    except Exception as e:
        job.update(state="error", phase="error", error=str(e), seconds=round(time.time() - job["started"], 1))
        log(f"job {jid}: ERROR {e}")
    finally:
        job.pop("pid", None)
        job["finished"] = time.time()
        with open(os.path.join(d, "job.json"), "w") as fh:
            json.dump(job, fh, indent=1)


def cleanup():
    cutoff = time.time() - JOB_TTL_H * 3600
    for name in os.listdir(JOBS_DIR):
        path = os.path.join(JOBS_DIR, name)
        try:
            if os.path.getmtime(path) < cutoff and jobs.get(name, {}).get("state") not in ("queued", "running"):
                shutil.rmtree(path, ignore_errors=True)
                with jobs_lock:
                    jobs.pop(name, None)
        except FileNotFoundError:
            pass


def worker():
    while True:
        jid = work.get()
        try:
            run_job(jid)
        finally:
            work.task_done()


def public(job):
    out = dict(job)  # C-level copy: safe while the worker updates the job
    out.pop("pid", None)
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "h3-video/1.1"

    def log_message(self, fmt, *args):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parts = [x for x in self.path.split("?")[0].split("/") if x]
        if parts == ["health"]:
            busy = any(j["state"] == "running" for j in jobs.values())
            return self._json(200, {"ok": True, "busy": busy, "queued": work.qsize(),
                                    "sd_cli": os.path.realpath(SD_CLI), "max_pixels": MAX_PIXELS, "max_frames": MAX_FRAMES,
                                    "max_total_frames": MAX_TOTAL_FRAMES, "max_segments": MAX_SEGMENTS,
                                    "xfade_frames": XFADE_FRAMES})
        if len(parts) >= 2 and parts[0] == "jobs":
            job = jobs.get(parts[1])
            if not job:
                return self._json(404, {"error": "no such job"})
            if len(parts) == 2:
                out = public(job)
                if job["state"] == "queued":
                    out["position"] = list(jid for jid, j in jobs.items() if j["state"] == "queued").index(parts[1]) + 1
                if job.get("started") and job["state"] == "running":
                    out["elapsed"] = round(time.time() - job["started"], 1)
                return self._json(200, out)
            if len(parts) == 3 and parts[2] == "video":
                path = os.path.join(JOBS_DIR, parts[1], "out.mp4")
                if job["state"] != "done" or not os.path.exists(path):
                    return self._json(409, {"error": f"job is {job['state']}"})
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(os.path.getsize(path)))
                self.end_headers()
                with open(path, "rb") as fh:
                    shutil.copyfileobj(fh, self.wfile)
                return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?")[0].rstrip("/") != "/jobs":
            return self._json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            params = validate(json.loads(self.rfile.read(n) or b"{}"))
        except Exception as e:
            return self._json(400, {"error": str(e)})
        cleanup()
        jid = uuid.uuid4().hex[:16]
        os.makedirs(os.path.join(JOBS_DIR, jid))
        with jobs_lock:
            jobs[jid] = {"id": jid, "state": "queued", "phase": "queued", "params": params, "created": time.time(),
                         "step": 0, "steps": params["steps"], "segment": 0, "segments": len(params["segments"])}
        work.put(jid)
        self._json(202, {"id": jid, "position": work.qsize(), "params": params})


def main():
    os.makedirs(JOBS_DIR, exist_ok=True)
    for f in (SD_CLI, DIFFUSION, LLM, VAE, AUDIO_VAE):
        if not os.path.exists(f):
            log(f"WARNING: missing {f}")
    threading.Thread(target=worker, daemon=True).start()
    log(f"h3-video listening on {HOST}:{PORT} (sd-cli {os.path.realpath(SD_CLI)}, {MAX_FRAMES} frames/segment, "
        f"{MAX_TOTAL_FRAMES} frames total)")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
