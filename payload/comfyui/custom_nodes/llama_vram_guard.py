"""llama_vram_guard: free VRAM held by llama.cpp before ComfyUI runs a job.

ubusrv has one RTX 4080 SUPER shared by the llama.cpp router (:8081) and ComfyUI (:8188).
Whenever a prompt is queued (from the ComfyUI UI or Open WebUI) and less than NEED_MIB of VRAM
is available to ComfyUI, models the router has *loaded* are unloaded one at a time until enough
is free. Sleeping/unloaded models hold ~no VRAM and are left alone, as are CPU-only presets
(--device none). Unloaded models reload on their next request.
Env overrides: LLAMA_VRAM_GUARD_MIB (default 12288), LLAMA_ROUTER_URL (default http://127.0.0.1:8081).
"""
import json
import logging
import os
import time
import urllib.request

import torch
from server import PromptServer

LLAMA_URL = os.environ.get("LLAMA_ROUTER_URL", "http://127.0.0.1:8081").rstrip("/")
NEED_MIB = int(os.environ.get("LLAMA_VRAM_GUARD_MIB", "12288"))
log = logging.getLogger("llama_vram_guard")


def _available_mib():
    free, _total = torch.cuda.mem_get_info(0)
    return (free + torch.cuda.memory_reserved(0)) // 2**20  # ComfyUI's own cache counts as available


def _call(path, body=None, timeout=10):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(LLAMA_URL + path, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _gpu_models_loaded():
    out = []
    for m in _call("/models").get("data", []):
        status = m.get("status") or {}
        if status.get("value") not in ("loaded", "loading"):
            continue
        args = status.get("args") or []
        if any(a in ("--device", "-dev") and i + 1 < len(args) and args[i + 1] == "none" for i, a in enumerate(args)):
            continue  # CPU-only preset
        out.append(m["id"])
    return out


def free_llama_vram(json_data):
    try:
        avail = _available_mib()
        if avail >= NEED_MIB:
            return json_data
        for model in _gpu_models_loaded():
            logging.info("[llama_vram_guard] %d MiB available < %d needed: unloading llama.cpp model %s", avail, NEED_MIB, model)
            try:
                _call("/models/unload", {"model": model})
            except Exception as e:
                logging.warning("[llama_vram_guard] unload %s failed: %s", model, e)
                continue
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and model in _gpu_models_loaded():
                time.sleep(0.25)
            for _ in range(20):  # give the driver a moment to release the memory
                if _available_mib() > avail + 512:
                    break
                time.sleep(0.25)
            avail = _available_mib()
            if avail >= NEED_MIB:
                break
        logging.info("[llama_vram_guard] %d MiB available for this job", avail)
    except Exception as e:
        logging.warning("[llama_vram_guard] skipped: %s", e)
    return json_data


PromptServer.instance.add_on_prompt_handler(free_llama_vram)
NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
