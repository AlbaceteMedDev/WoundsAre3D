"""SAM ViT-B inference handler for the SageMaker Hugging Face PyTorch (CPU) container.

Request  (application/json):
    {"image": <base64 JPEG/PNG>, "points": [[x, y], ...], "labels": [1, ...],
     "multimask_output": true}
    Point coordinates are in pixels of the submitted image.
Response (application/json):
    {"masks": [<base64 PNG, 0/255, same size as the input image>, ...],
     "scores": [<predicted IoU>, ...], "size": [w, h], "seconds": t,
     "cached": bool, "encodeSeconds": t, "decodeSeconds": t, "threads": n}

The image encoder (ViT-B) is ~97% of the cost of a call. The pipeline prompts the
same image twice (centre prompt, then a located prompt with negatives), so the
image embedding is cached in-process, keyed by the image bytes; a repeat call on
the same image only runs the prompt encoder + mask decoder. The endpoint runs one
model-server worker, so consecutive calls on a warm container share the cache; a
call routed to another container just recomputes (same result, slower).
"""

import base64
import hashlib
import io
import json
import os
import time
from collections import OrderedDict

import numpy as np
import torch
from PIL import Image
from transformers import SamModel, SamProcessor

CACHE_SIZE = 4


def _cpu_quota():
    """vCPUs actually granted to the container. os.cpu_count() reports the host's
    cores, which oversubscribes threads on a quota-limited serverless container."""
    try:
        q, p = open("/sys/fs/cgroup/cpu.max").read().split()[:2]          # cgroup v2
        if q != "max":
            return max(1, int(round(int(q) / int(p))))
    except Exception:
        pass
    try:
        q = int(open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read())       # cgroup v1
        p = int(open("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read())
        if q > 0:
            return max(1, int(round(q / p)))
    except Exception:
        pass
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except Exception:
        return max(1, os.cpu_count() or 1)


THREADS = int(os.environ.get("SAM_THREADS", "0")) or _cpu_quota()
torch.set_num_threads(THREADS)
_cache = OrderedDict()


def model_fn(model_dir, context=None):
    model = SamModel.from_pretrained(model_dir, torch_dtype=torch.float32).eval()
    processor = SamProcessor.from_pretrained(model_dir)
    return {"model": model, "processor": processor}


def _png(mask):
    buf = io.BytesIO()
    Image.fromarray(mask.astype(np.uint8) * 255).save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def transform_fn(model, input_data, content_type, accept, context=None):
    t0 = time.time()
    if isinstance(input_data, (bytes, bytearray)):
        input_data = input_data.decode("utf-8")
    req = json.loads(input_data)
    raw = base64.b64decode(req["image"])
    image = Image.open(io.BytesIO(raw)).convert("RGB")
    points = req.get("points") or [[image.width / 2, image.height / 2]]
    labels = req.get("labels") or [1] * len(points)
    multimask = bool(req.get("multimask_output", True))

    proc, net = model["processor"], model["model"]
    inputs = proc(image, input_points=[[points]], input_labels=[[labels]], return_tensors="pt")
    key = hashlib.sha1(raw).hexdigest()
    t1 = time.time()
    with torch.inference_mode():
        emb = _cache.get(key)
        cached = emb is not None
        if cached:
            _cache.move_to_end(key)
        else:
            emb = net.get_image_embeddings(inputs["pixel_values"])
            _cache[key] = emb
            while len(_cache) > CACHE_SIZE:
                _cache.popitem(last=False)
        t2 = time.time()
        out = net(image_embeddings=emb, input_points=inputs["input_points"],
                  input_labels=inputs["input_labels"], multimask_output=multimask)
    masks = proc.image_processor.post_process_masks(
        out.pred_masks, inputs["original_sizes"], inputs["reshaped_input_sizes"])[0][0]   # (k, H, W) bool
    scores = out.iou_scores[0, 0].tolist()
    body = {
        "masks": [_png(m.numpy()) for m in masks],
        "scores": [round(float(s), 4) for s in scores],
        "size": [image.width, image.height],
        "seconds": round(time.time() - t0, 2),
        "cached": cached,
        "encodeSeconds": round(t2 - t1, 2),
        "decodeSeconds": round(time.time() - t2, 2),
        "threads": THREADS,
    }
    return json.dumps(body), "application/json"
