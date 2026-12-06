"""CPU throughput benchmark for footprint segmentation (U-Net / ResNet34, 512x512 RGB tiles).

Weights are random: throughput does not depend on weight values, and no pretrained weights are
downloaded (encoder_weights=None). The model is exported to ONNX and timed with ONNX Runtime
(fp32, and int8 dynamic quantisation). Converts tiles/s to km²/h with the planning formula:
  km²/h = tiles/s × 3600 × efficiency ÷ tiles_per_km²   (25 % overlap; 27.1 tiles/km² at 0.5 m, 75.4 at 0.3 m)
Usage: python bench/unet_cpu.py [--threads N] [--batch 4] [--seconds 30]
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import time
from pathlib import Path

import numpy as np

TILES_PER_KM2 = {"0.5m": 27.1, "0.3m": 75.4}
EFFICIENCY = 0.6  # I/O + post-processing overlap (research D §3.3)
HERE = Path(__file__).resolve().parent


def export(path: Path, encoder: str) -> None:
    import segmentation_models_pytorch as smp
    import torch

    model = smp.Unet(encoder_name=encoder, encoder_weights=None, in_channels=3, classes=3).eval()
    dummy = torch.zeros(1, 3, 512, 512)
    torch.onnx.export(model, dummy, str(path), input_names=["image"], output_names=["logits"],
                      dynamic_axes={"image": {0: "batch"}, "logits": {0: "batch"}}, opset_version=17,
                      dynamo=False)


def quantise(src: Path, dst: Path) -> None:
    from onnxruntime.quantization import QuantType, quantize_dynamic

    quantize_dynamic(str(src), str(dst), weight_type=QuantType.QInt8)


def run(path: Path, threads: int, batch: int, seconds: float) -> float:
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess = ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])
    x = np.random.default_rng(0).random((batch, 3, 512, 512), dtype=np.float32)
    sess.run(None, {"image": x})  # warm-up
    n, t0 = 0, time.perf_counter()
    while time.perf_counter() - t0 < seconds:
        sess.run(None, {"image": x})
        n += batch
    return n / (time.perf_counter() - t0)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--encoder", default="resnet34")
    p.add_argument("--threads", type=int, default=os.cpu_count() or 1)
    p.add_argument("--batch", type=int, default=4)
    p.add_argument("--seconds", type=float, default=30)
    a = p.parse_args()
    fp32 = HERE / f"unet_{a.encoder}.onnx"
    int8 = HERE / f"unet_{a.encoder}.int8.onnx"
    if not fp32.exists():
        export(fp32, a.encoder)
    if not int8.exists():
        quantise(fp32, int8)
    result = {"encoder": a.encoder, "threads": a.threads, "batch": a.batch, "cpu_count": os.cpu_count(),
              "processor": platform.processor() or platform.machine(), "measured": "tiles/s, 512x512 RGB"}
    for name, path in (("fp32", fp32), ("int8", int8)):
        tps = run(path, a.threads, a.batch, a.seconds)
        result[name] = {
            "tiles_per_s": round(tps, 3),
            "km2_per_h": {gsd: round(tps * 3600 * EFFICIENCY / tpk, 1) for gsd, tpk in TILES_PER_KM2.items()},
        }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
