"""Convert the five downloaded Comfy-Org workflow_templates files offline."""

import hashlib
import json
import sys
from pathlib import Path

SOURCES = {
    "wan22-14b-t2v": "benchmarks_video_wan2_2_14B_t2v.json",
    "wan22-14b-i2v": "templates_video_wan2_2_14B_i2v.json",
    "wan22-5b-ti2v": "templates_video_wan2_2_5B_ti2v.json",
    "minimax-h3-t2v": "benchmarks_video_minimax_h3_t2v.json",
    "minimax-h3-i2v": "templates_video_minimax_h3_i2v.json",
}

# Widget order in these particular UI exports. '-' is a frontend-only control.
WIDGETS = {
    "UNETLoader": "unet_name weight_dtype",
    "CLIPLoader": "clip_name type device",
    "VAELoader": "vae_name",
    "LoadImage": "image -",
    "SaveVideo": "filename_prefix format codec",
    "CLIPTextEncode": "text",
    "ModelSamplingSD3": "shift",
    "CreateVideo": "fps bit_depth",
    "KSamplerAdvanced": "add_noise noise_seed - steps cfg sampler_name scheduler start_at_step end_at_step return_with_leftover_noise",
    "KSampler": "seed - steps cfg sampler_name scheduler denoise",
    "WanImageToVideo": "width height length batch_size",
    "Wan22ImageToVideoLatent": "width height length batch_size",
    "MiniMaxH3ImageToVideo": "prompt width height length",
    "BasicScheduler": "scheduler steps denoise",
    "RandomNoise": "noise_seed -",
    "KSamplerSelect": "sampler_name",
    "LoraLoaderModelOnly": "lora_name strength_model",
    "ComfySwitchNode": "switch",
    "PrimitiveBoolean": "value",
    "PrimitiveFloat": "value",
    "PrimitiveInt": "value -",
    "ComfyMathExpression": "expression",
    "ImageScaleToTotalPixels": "upscale_method megapixels resolution_steps",
}


def flatten(doc):
    if "nodes" not in doc:
        return {
            k: {"class_type": n["class_type"], "inputs": n["inputs"]}
            for k, n in doc.items()
        }
    result = {}
    graphs = [doc] + doc.get("definitions", {}).get("subgraphs", [])
    for graph in graphs:
        links = {}
        for edge in graph["links"]:
            if isinstance(edge, dict):
                idx, node, slot = edge["id"], edge["origin_id"], edge["origin_slot"]
            else:
                idx, node, slot = edge[:3]
            if node >= 0:
                links[idx] = [str(node), slot]
        for n in graph["nodes"]:
            kind, key = n["type"], str(n["id"])
            if kind in ("MarkdownNote", "ResolutionSelector") or kind in {
                g["id"] for g in graphs[1:]
            }:
                continue
            assert key not in result
            fields = {
                k: v
                for k, v in zip(
                    WIDGETS.get(kind, "").split(), n.get("widgets_values") or []
                )
                if k != "-"
            }
            for port in n.get("inputs", []):
                if port.get("link") in links:
                    fields[port["name"]] = links[port["link"]]
            result[key] = {"class_type": kind, "inputs": fields}
    return result


def convert(name, doc):
    graph = flatten(doc)

    def edit(node, **fields):
        graph[str(node)]["inputs"].update(fields)

    if name == "wan22-14b-i2v":
        edit(98, start_image=["97", 0])
        edit(108, video=["94", 0])
    elif name == "minimax-h3-i2v":
        # The original auxiliary scale/size branch is disconnected. Activate
        # it to preserve the input aspect ratio at the requested pixel budget.
        edit(119, image=["114", 0])
        edit(104, first_frame=["114", 0], width=["120", 0], height=["120", 1])
        edit(92, video=["91", 0])
        edit(125, value=8)
    elif name == "minimax-h3-t2v":
        del graph["115"]
        edit("140:131", width=832, height=480)
    for n in graph.values():
        kind, p = n["class_type"], n["inputs"]
        if kind == "CLIPTextEncode":
            p["text"] = ""
        if kind == "MiniMaxH3ImageToVideo":
            p["prompt"] = ""
        if kind == "LoadImage":
            p["image"] = "{{input_image}}"
        if kind == "SaveVideo":
            p.update(
                {
                    "filename_prefix": "video/hub",
                    "format": "mp4",
                    "codec": "h264",
                    "format.codec": "h264",
                }
            )
        if kind == "PrimitiveBoolean":
            p["value"] = True
        if kind in ("KSamplerAdvanced", "RandomNoise"):
            p["noise_seed"] = 0
        if kind == "KSampler":
            p["seed"] = 0
    return graph


def main(source):
    target = Path(__file__).resolve().parents[1] / "worker" / "templates"
    target.mkdir(parents=True, exist_ok=True)
    checksums = {}
    for name, file in SOURCES.items():
        raw = (source / file).read_bytes()
        checksums[file] = hashlib.sha256(raw).hexdigest()
        graph = convert(name, json.loads(raw))
        (target / (name + ".json")).write_text(
            json.dumps(graph, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
    (target / "sources.sha256").write_text(
        "".join(f"{s}  {f}\n" for f, s in checksums.items()),
        encoding="utf-8",
        newline="\n",
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
