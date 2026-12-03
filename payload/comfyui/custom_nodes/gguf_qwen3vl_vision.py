"""gguf_qwen3vl_vision: CLIPLoaderGGUF for Qwen3-VL text encoders, plus the stock vision tower.

Why (ubusrv, 2026-11-15): ComfyUI only recognises a Qwen3-VL-8B text encoder - and so only routes CLIP type
"qwen_image" to the Qwen-Image 2.1 encoder - when the vision tower keys (model.visual.deepstack_merger_list...)
are present. llama.cpp GGUFs of Qwen3-VL carry only the language model; the vision tower lives in a separate
mmproj that ComfyUI-GGUF only maps for Qwen2-VL. So a GGUF encoder such as
AtomicChat/Qwen-Image-2.1-Turbo-Uncensored-GGUF gets detected as plain Qwen3-8B and emits 12288-dim
Flux2-Klein features, which the Qwen-Image 2.1 DiT rejects.

This node loads the GGUF through ComfyUI-GGUF (same ops/patcher as its CLIPLoaderGGUF) and merges in the stock
Qwen3-VL-8B vision tower from a bf16 safetensors file (model.visual.* keys). AtomicChat's abliteration did not
touch the vision tower, so the stock weights are the right ones. Text-to-image never runs the vision tower.
"""
import comfy.sd
import comfy.utils
import folder_paths
import nodes


def _gguf_files():
    # ComfyUI-GGUF registers the text_encoders/clip dirs under the extra key "clip_gguf" with a .gguf filter
    try:
        return sorted(f for f in folder_paths.get_filename_list("clip_gguf") if f.lower().endswith(".gguf"))
    except Exception:
        return []


class CLIPLoaderGGUFQwen3VL:
    @classmethod
    def INPUT_TYPES(s):
        files = sorted(set(folder_paths.get_filename_list("clip")))
        return {
            "required": {
                "clip_name": (_gguf_files(),),
                "vision_name": ([f for f in files if f.lower().endswith(".safetensors")],
                                {"default": "qwen3vl_8b_vision_bf16.safetensors"}),
                "type": (["qwen_image"],),
            }
        }

    RETURN_TYPES = ("CLIP",)
    FUNCTION = "load_clip"
    CATEGORY = "bootleg"
    TITLE = "CLIPLoader (GGUF Qwen3-VL + vision)"

    def load_clip(self, clip_name, vision_name, type="qwen_image"):
        base_cls = nodes.NODE_CLASS_MAPPINGS.get("CLIPLoaderGGUF")
        if base_cls is None:
            raise RuntimeError("ComfyUI-GGUF (CLIPLoaderGGUF) is not installed")
        base = base_cls()
        clip_path = folder_paths.get_full_path_or_raise("clip_gguf", clip_name)
        vision_path = folder_paths.get_full_path_or_raise("clip", vision_name)
        sd = base.load_data([clip_path])[0]
        vis = comfy.utils.load_torch_file(vision_path, safe_load=True)
        vis = {k: v for k, v in vis.items() if k.startswith("model.visual.")}
        if "model.visual.deepstack_merger_list.0.norm.weight" not in vis:
            raise ValueError(f"{vision_name} has no Qwen3-VL vision tower (model.visual.* keys)")
        clash = [k for k in vis if k in sd]
        if clash:
            raise ValueError(f"{clip_name} already contains vision keys, e.g. {clash[0]}; use CLIPLoaderGGUF")
        sd.update(vis)
        clip_type = getattr(comfy.sd.CLIPType, type.upper())
        return (base.load_patcher([clip_path], clip_type, [sd]),)


NODE_CLASS_MAPPINGS = {"CLIPLoaderGGUFQwen3VL": CLIPLoaderGGUFQwen3VL}
NODE_DISPLAY_NAME_MAPPINGS = {"CLIPLoaderGGUFQwen3VL": "CLIPLoader (GGUF Qwen3-VL + vision)"}
