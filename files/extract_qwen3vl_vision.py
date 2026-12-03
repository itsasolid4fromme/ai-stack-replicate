"""Make text_encoders/qwen3vl_8b_vision_bf16.safetensors (used by the custom node CLIPLoaderGGUFQwen3VL) from
Comfy-Org's qwen3vl_8b_int8_convrot.safetensors: its 351 unquantized model.visual.* tensors, saved on their own.
Byte-identical to ubusrv's copy (checked 2026-12-03). Run with ComfyUI's venv python:
  /opt/comfyui/venv/bin/python -I extract_qwen3vl_vision.py SRC.safetensors OUT.safetensors"""
import sys

from safetensors import safe_open
from safetensors.torch import save_file

src, out = sys.argv[1], sys.argv[2]
with safe_open(src, "pt") as f:
    tensors = {k: f.get_tensor(k) for k in f.keys() if k.startswith("model.visual.")}
if "model.visual.deepstack_merger_list.0.norm.weight" not in tensors:
    sys.exit(f"{src} has no Qwen3-VL vision tower")
save_file(tensors, out, metadata={"source": "Comfy-Org/Qwen-Image-2.1 text_encoders/qwen3vl_8b_int8_convrot.safetensors "
                                            "(unquantized vision tower)"})
print(f"wrote {out}: {len(tensors)} tensors")
