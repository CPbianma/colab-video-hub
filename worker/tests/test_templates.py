import ast
import copy
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from worker.models_catalog import (
    CATALOG,
    FP4,
    INT8,
    WEIGHTS,
    clip_for,
    destination,
    files_for,
    template,
    url,
)
from worker.workflow_builder import build_workflow, validate_workflow

ROOT = Path(__file__).resolve().parents[2]


def nodes(g, kind):
    return [v["inputs"] for v in g.values() if v["class_type"] == kind]


class TemplateTests(unittest.TestCase):
    def test_all_variants(self):
        for key, m in CATALOG.items():
            validate_workflow(template(key))
            for turbo in [False, True] if m.turbo_steps else [False]:
                for encoder in (INT8, FP4):
                    for image in (
                        [None, "frame.jpg"]
                        if "5b" in key
                        else ["frame.jpg" if key.endswith("-i2v") else None]
                    ):
                        with self.subTest(
                            key=key, turbo=turbo, encoder=encoder, image=image
                        ):
                            h3 = key.startswith("minimax")
                            job = dict(
                                model=key,
                                prompt='a "quoted" } scene',
                                seed=77,
                                width=640,
                                height=384,
                                duration=5,
                                fps=m.fps,
                                turbo=turbo,
                                negative_prompt="" if h3 else "bad",
                            )
                            g = build_workflow(job, image, encoder)
                            self.assertEqual(
                                len(nodes(g, "LoadImage")), int(bool(image))
                            )
                            self.assertEqual(nodes(g, "SaveVideo")[0]["format"], "mp4")
                            self.assertEqual(nodes(g, "CreateVideo")[0]["fps"], m.fps)
                            self.assertEqual(
                                bool(nodes(g, "LoraLoaderModelOnly")), turbo
                            )
                            self.assertFalse(nodes(g, "ComfySwitchNode"))
                            self.assertEqual(
                                {
                                    v
                                    for n in g.values()
                                    for v in n["inputs"].values()
                                    if isinstance(v, str) and v.endswith(".safetensors")
                                },
                                set(files_for(key, encoder, turbo)),
                            )
                            if h3:
                                p = nodes(g, "MiniMaxH3ImageToVideo")[0]
                                self.assertEqual(p["length"], 124)
                                self.assertEqual(p["prompt"], job["prompt"])
                                self.assertEqual(
                                    nodes(g, "CLIPLoader")[0]["clip_name"], encoder
                                )
                                self.assertEqual(
                                    nodes(g, "BasicScheduler")[0]["steps"],
                                    8 if turbo else 20,
                                )
                                self.assertEqual(
                                    nodes(g, "RandomNoise")[0]["noise_seed"], 77
                                )
                                self.assertIn("audio", nodes(g, "CreateVideo")[0])
                                if image:
                                    self.assertEqual(
                                        g[p["width"][0]]["class_type"], "GetImageSize"
                                    )
                                    self.assertEqual(
                                        g[p["first_frame"][0]]["class_type"],
                                        "LoadImage",
                                    )
                                    self.assertAlmostEqual(
                                        nodes(g, "ImageScaleToTotalPixels")[0][
                                            "megapixels"
                                        ],
                                        640 * 384 / 1024**2,
                                    )
                            else:
                                self.assertEqual(
                                    {v["text"] for v in nodes(g, "CLIPTextEncode")},
                                    {"bad", job["prompt"]},
                                )
                                kind = (
                                    "Wan22ImageToVideoLatent"
                                    if "5b" in key
                                    else "WanImageToVideo"
                                    if image
                                    else "EmptyHunyuanLatentVideo"
                                )
                                p = nodes(g, kind)[0]
                                self.assertEqual(("start_image" in p), bool(image))
                                self.assertEqual(
                                    (p["width"], p["height"], p["length"]),
                                    (640, 384, 5 * m.fps + 1),
                                )
                                if "5b" in key:
                                    self.assertEqual(
                                        nodes(g, "KSampler")[0]["seed"], 77
                                    )
                                else:
                                    a, b = sorted(
                                        nodes(g, "KSamplerAdvanced"),
                                        key=lambda n: n["start_at_step"],
                                    )
                                    steps = 4 if turbo else 20
                                    self.assertEqual(
                                        (
                                            a["noise_seed"],
                                            a["end_at_step"],
                                            b["start_at_step"],
                                            b["end_at_step"],
                                        ),
                                        (77, steps // 2, steps // 2, steps),
                                    )
                                    self.assertEqual(a["cfg"], 1 if turbo else 3.5)
                                    self.assertEqual(
                                        g[a["positive"][0]]["class_type"],
                                        "WanImageToVideo"
                                        if image
                                        else "CLIPTextEncode",
                                    )

    def test_links_and_cycles(self):
        for key in CATALOG:
            for ref in (["unknown", 0], ["92", -1], ["92", 999]):
                g = template(key)
                nodes(g, "SaveVideo")[0]["video"] = ref
                with self.assertRaises(ValueError):
                    validate_workflow(g)
        with self.assertRaisesRegex(ValueError, "cycle"):
            validate_workflow(
                {"a": {"class_type": "PlugIn", "inputs": {"x": ["a", 0]}}}, custom=True
            )

    def test_custom_and_validation(self):
        job = {
            "model": "custom-comfyui",
            "seed": 25,
            "workflow": {
                "1": {
                    "class_type": "CustomNode",
                    "inputs": {"image": "{{input_image}}", "seed": "{{seed}}"},
                }
            },
        }
        original = copy.deepcopy(job)
        self.assertEqual(
            build_workflow(job, "img.jpg")["1"]["inputs"],
            dict(image="img.jpg", seed=25),
        )
        self.assertEqual(job, original)
        for j in (
            job,
            dict(model="wan22-14b-i2v", prompt="test"),
            dict(model="minimax-h3-t2v", fps=16, prompt="test"),
            dict(model="wan22-5b-ti2v", prompt="test", width=301),
            dict(model="../a"),
        ):
            with self.assertRaises(ValueError):
                build_workflow(j)

    def test_hardware_and_pins(self):
        self.assertEqual(clip_for(8.9, "auto"), INT8)
        self.assertEqual(clip_for(8.0, "auto"), INT8)
        self.assertEqual(clip_for(10, "auto"), FP4)
        self.assertEqual(clip_for(8.9, "nvfp4"), FP4)
        self.assertEqual(len(WEIGHTS), 18)
        for name, meta in WEIGHTS.items():
            self.assertRegex(meta["sha256"], r"^[a-f0-9]{64}$")
            self.assertGreater(meta["size"], 0)
            self.assertTrue(url(name).endswith("/" + name))
            self.assertIn(
                destination(".", name).parent.name,
                ("text_encoders", "diffusion_models", "loras", "vae"),
            )

    def test_notebook_and_json(self):
        for fp in ROOT.rglob("*.json"):
            if not any(x.startswith(".") for x in fp.relative_to(ROOT).parts):
                json.loads(fp.read_bytes())
        nb = json.loads((ROOT / "colab/colab_video_worker.ipynb").read_bytes())
        self.assertEqual(
            [c["cell_type"] for c in nb["cells"]], ["markdown", "code", "code"]
        )
        for c in nb["cells"][1:]:
            ast.parse("".join(c["source"]))
            self.assertFalse(c["outputs"])

    @patch.dict(os.environ)
    def test_notebook_secrets(self):
        nb = json.loads((ROOT / "colab/colab_video_worker.ipynb").read_bytes())
        cell = compile("".join(nb["cells"][2]["source"]), "worker-cell", "exec")
        secrets = {
            "HUB_URL": "https://hub.example",
            "WORKER_TOKEN": " test ",
            "ACCOUNT_LABEL": "acc1",
        }
        os.environ.pop("HF_TOKEN", None)
        colab = Mock()
        colab.userdata.get.side_effect = secrets.__getitem__
        started = []
        with (
            patch.dict(sys.modules, {"google.colab": colab}),
            patch(
                "worker.worker_agent.main",
                side_effect=lambda **kw: started.append((kw, os.getenv("HF_TOKEN"))),
            ),
        ):
            for key in list(secrets):
                saved = secrets.pop(key)
                for missing in (True, False):
                    if not missing:
                        secrets[key] = "  "
                    with self.assertRaisesRegex(
                        ValueError, key + ".*左侧钥匙.*访问开关"
                    ):
                        exec(cell, {"DEBUG_TUNNEL": False})
                secrets[key] = saved
            self.assertEqual(started, [])
            exec(cell, {"DEBUG_TUNNEL": False})
            self.assertEqual(
                started[0],
                (
                    {"url": "https://hub.example", "token": "test", "label": "acc1"},
                    None,
                ),
            )
            secrets["HF_TOKEN"] = " optional "
            exec(cell, {"DEBUG_TUNNEL": False})
            self.assertEqual(started[1][1], "optional")
            self.assertNotIn("HF_TOKEN", os.environ)
