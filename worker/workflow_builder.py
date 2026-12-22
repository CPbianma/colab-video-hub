"""Build API prompts by assigning typed widget values, never substituting JSON text."""

import copy
import math

from .models_catalog import CATALOG, FP4, INT8, WEIGHTS, template

SLOTS = {
    "LoadImage": 2,
    "WanImageToVideo": 3,
    "GetImageSize": 3,
    "MiniMaxH3ImageToVideo": 2,
    "SamplerCustomAdvanced": 2,
    "ComfyMathExpression": 2,
    "SaveVideo": 0,
}
REQUIRED = {
    "CLIPLoader": "clip_name type",
    "CLIPTextEncode": "text clip",
    "VAELoader": "vae_name",
    "UNETLoader": "unet_name weight_dtype",
    "WanImageToVideo": "positive negative vae width height length batch_size start_image",
    "Wan22ImageToVideoLatent": "vae width height length batch_size",
    "EmptyHunyuanLatentVideo": "width height length batch_size",
    "MiniMaxH3ImageToVideo": "clip vae prompt width height length",
    "VAEDecode": "samples vae",
    "VAEDecodeAudio": "samples vae",
    "LoadImage": "image",
    "ImageScaleToTotalPixels": "image upscale_method megapixels resolution_steps",
    "GetImageSize": "image",
    "KSamplerAdvanced": "add_noise noise_seed steps cfg sampler_name scheduler start_at_step end_at_step return_with_leftover_noise model positive negative latent_image",
    "KSampler": "seed steps cfg sampler_name scheduler denoise model positive negative latent_image",
    "LoraLoaderModelOnly": "model lora_name strength_model",
    "ModelSamplingSD3": "model shift",
    "CreateVideo": "images fps",
    "SaveVideo": "video filename_prefix format",
    "BasicGuider": "model conditioning",
    "RandomNoise": "noise_seed",
    "BasicScheduler": "model scheduler steps denoise",
    "KSamplerSelect": "sampler_name",
    "SamplerCustomAdvanced": "noise guider sampler sigmas latent_image",
    "ComfySwitchNode": "switch on_false on_true",
    "PrimitiveInt": "value",
    "PrimitiveFloat": "value",
    "PrimitiveBoolean": "value",
    "ComfyMathExpression": "expression values.a",
}


def validate_workflow(graph, custom=False):
    if not isinstance(graph, dict) or not graph:
        raise ValueError("Expected ComfyUI API prompt object")
    seen = set()
    stack = set()

    def visit(key):
        if key in stack:
            raise ValueError(f"cycle at {key}")
        if key in seen:
            return
        stack.add(key)
        n = graph[key]
        if (
            not isinstance(key, str)
            or not key
            or not isinstance(n, dict)
            or not isinstance(n.get("class_type"), str)
            or not n["class_type"]
            or not isinstance(n.get("inputs"), dict)
        ):
            raise ValueError(f"invalid node: {key}")
        kind, p = n["class_type"], n["inputs"]
        if not custom:
            if kind not in REQUIRED or not set(REQUIRED[kind].split()) <= p.keys():
                raise ValueError(f"incomplete or unknown node: {kind}")
            for k in ("clip_name", "unet_name", "lora_name", "vae_name"):
                if k in p and p[k] not in WEIGHTS:
                    raise ValueError(f"unlisted file: {p[k]}")
        for field, ref in p.items():
            if not isinstance(ref, list):
                continue
            if custom and not (
                len(ref) == 2 and isinstance(ref[0], str) and type(ref[1]) is int
            ):
                continue
            if (
                len(ref) != 2
                or not isinstance(ref[0], str)
                or ref[0] not in graph
                or type(ref[1]) is not int
                or ref[1] < 0
            ):
                raise ValueError(f"invalid link {key}.{field} -> {ref}")
            visit(ref[0])
            if not custom and ref[1] >= SLOTS.get(graph[ref[0]]["class_type"], 1):
                raise ValueError(f"invalid output slot: {ref}")
        stack.remove(key)
        seen.add(key)

    for key in graph:
        visit(key)
    if not custom and sum(n["class_type"] == "SaveVideo" for n in graph.values()) != 1:
        raise ValueError("expected exactly one SaveVideo")
    return graph


def _prune(graph):
    # Resolve UI switches before submitting. Comfy validates even the inactive
    # LoRA filenames on some versions, so don't leave them in standard mode.
    out = {}

    def follow(ref):
        if not isinstance(ref, list):
            return ref
        key = ref[0]
        n = graph[key]
        kind, p = n["class_type"], n["inputs"]
        if kind.startswith("Primitive"):
            return p["value"]
        if kind == "ComfySwitchNode":
            return follow(p["on_true" if follow(p["switch"]) else "on_false"])
        if key not in out:
            out[key] = {
                "class_type": kind,
                "inputs": {k: follow(v) for k, v in p.items()},
            }
        return ref

    follow([next(k for k, v in graph.items() if v["class_type"] == "SaveVideo"), 0])
    return out


def build_workflow(job, input_image=None, clip_name=INT8):
    key = job["model"]
    seed = job.get("seed", 0)
    if type(seed) is not int or not 0 <= seed < 2**53:
        raise ValueError("invalid seed")
    if input_image is not None and (
        not input_image
        or "/" in input_image
        or "\\" in input_image
        or input_image in (".", "..")
    ):
        raise ValueError("unsafe ComfyUI filename")
    if key == "custom-comfyui":
        graph = validate_workflow(copy.deepcopy(job.get("workflow")), custom=True)
        for n in graph.values():
            for field, value in n["inputs"].items():
                if value == "{{input_image}}":
                    if not input_image:
                        raise ValueError("missing input image")
                    n["inputs"][field] = input_image
                elif value == "{{seed}}":
                    n["inputs"][field] = seed
        return graph
    graph = validate_workflow(template(key))
    preset = CATALOG[key]
    prompt = job.get("prompt", "")
    negative = job.get("negative_prompt", "")
    w, h = job.get("width", 832), job.get("height", 480)
    fps, duration = job.get("fps", preset.fps), job.get("duration", 5)
    turbo = job.get("turbo", bool(preset.turbo_steps))
    h3 = key.startswith("minimax")
    if (
        not isinstance(prompt, str)
        or not prompt.strip()
        or not isinstance(negative, str)
    ):
        raise ValueError("invalid prompt")
    if not all(type(x) is int and 128 <= x <= 2048 and x % 32 == 0 for x in (w, h)):
        raise ValueError("dimensions must be multiples of 32 within 128..2048")
    if (
        type(fps) is not int
        or not 8 <= fps <= 30
        or type(duration) not in (int, float)
        or not 1 <= duration <= 15
    ):
        raise ValueError("invalid duration or fps")
    if type(turbo) is not bool or turbo and not preset.turbo_steps:
        raise ValueError("unsupported turbo mode")
    if h3 and (fps != 24 or negative or clip_name not in (INT8, FP4)):
        raise ValueError("H3 needs 24 fps, a supported encoder and no negative prompt")
    if key.endswith("-i2v") and not input_image or key.endswith("-t2v") and input_image:
        raise ValueError("image incompatible with preset")
    frames = round(duration * 24)
    length = (
        frames + (5 - frames) % 17 if h3 else 4 * math.floor(duration * fps / 4) + 1
    )
    for node_id, n in graph.items():
        kind, p = n["class_type"], n["inputs"]
        if kind == "PrimitiveBoolean":
            p["value"] = turbo
        elif kind in (
            "EmptyHunyuanLatentVideo",
            "WanImageToVideo",
            "Wan22ImageToVideoLatent",
        ):
            p.update(width=w, height=h, length=length)
            if not input_image:
                p.pop("start_image", None)
        elif kind == "LoadImage":
            p["image"] = input_image
        elif kind == "ImageScaleToTotalPixels":
            p["megapixels"] = w * h / 1024**2
        elif kind == "MiniMaxH3ImageToVideo":
            p.update(prompt=prompt, length=length)
            if not input_image:
                p.update(width=w, height=h)
        elif kind == "CLIPLoader" and h3:
            p["clip_name"] = clip_name
        elif kind == "CLIPTextEncode":
            positive = any(
                v["inputs"].get("positive") == [node_id, 0] for v in graph.values()
            )
            p["text"] = prompt if positive else negative
        elif kind == "KSampler":
            p["seed"] = seed
        elif (
            kind == "RandomNoise"
            or kind == "KSamplerAdvanced"
            and p["add_noise"] == "enable"
        ):
            p["noise_seed"] = seed
        elif kind == "CreateVideo":
            p["fps"] = fps
    return validate_workflow(_prune(graph))
