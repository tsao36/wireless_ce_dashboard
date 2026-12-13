from __future__ import annotations

import argparse
import hashlib
import json
import math
import urllib.request
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps


ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "CE_Team_Headshots_Named"
OUTPUT = SOURCE / "2k"
MODEL_DIRECTORY = ROOT / "cache" / "headshot_super_resolution"
MODEL_URL = "https://raw.githubusercontent.com/Saafke/FSRCNN_Tensorflow/master/models/FSRCNN_x{scale}.pb"


def load_model(scale: int):
    MODEL_DIRECTORY.mkdir(parents=True, exist_ok=True)
    model_path = MODEL_DIRECTORY / f"FSRCNN_x{scale}.pb"
    if not model_path.is_file():
        temporary = model_path.with_suffix(".tmp")
        try:
            with urllib.request.urlopen(MODEL_URL.format(scale=scale), timeout=60) as response:
                temporary.write_bytes(response.read())
            temporary.replace(model_path)
        finally:
            temporary.unlink(missing_ok=True)
    model = cv2.dnn_superres.DnnSuperResImpl_create()
    model.readModel(str(model_path))
    model.setModel("fsrcnn", scale)
    return model


def upscale_tiles(image: np.ndarray, model, scale: int) -> np.ndarray:
    height, width = image.shape[:2]
    output = np.empty((height * scale, width * scale, 3), dtype=np.uint8)
    tile_size = 192
    overlap = 16
    for top in range(0, height, tile_size):
        bottom = min(height, top + tile_size)
        for left in range(0, width, tile_size):
            right = min(width, left + tile_size)
            start_y, start_x = max(0, top - overlap), max(0, left - overlap)
            end_y, end_x = min(height, bottom + overlap), min(width, right + overlap)
            enhanced = model.upsample(image[start_y:end_y, start_x:end_x])
            offset_y, offset_x = (top - start_y) * scale, (left - start_x) * scale
            output[top * scale:bottom * scale, left * scale:right * scale] = enhanced[
                offset_y:offset_y + (bottom - top) * scale,
                offset_x:offset_x + (right - left) * scale,
            ]
    return output


def enhance_photo(source: Path, destination: Path, models: dict, size: int) -> dict:
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    with Image.open(source) as opened:
        original = ImageOps.exif_transpose(opened)
        original_size = original.size
        alpha = original.getchannel("A") if "A" in original.getbands() else None
        image = cv2.cvtColor(np.array(original.convert("RGB")), cv2.COLOR_RGB2BGR)
    scales = []
    while max(image.shape[:2]) < size:
        scale = 4 if max(image.shape[:2]) * 2 < size else 2
        if scale not in models:
            models[scale] = load_model(scale)
        image = upscale_tiles(image, models[scale], scale)
        scales.append(scale)
    enhanced = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    longest = max(original_size)
    target = tuple(max(1, math.floor(dimension * size / longest + 0.5)) for dimension in original_size)
    enhanced = enhanced.resize(target, Image.Resampling.LANCZOS)
    if alpha is not None:
        enhanced.putalpha(alpha.resize(target, Image.Resampling.LANCZOS))
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".tmp")
    try:
        enhanced.save(temporary, format="WEBP", quality=95, method=6)
        with Image.open(temporary) as check:
            check.load()
            if check.size != target or max(check.size) != size:
                raise ValueError(f"Incorrect output size for {source.name}")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    if hashlib.sha256(source.read_bytes()).hexdigest() != source_hash:
        raise ValueError(f"Source changed during processing: {source.name}")
    return {
        "source": source.name,
        "source_sha256": source_hash,
        "source_size": list(original_size),
        "output": destination.name,
        "output_size": list(target),
        "neural_scales": scales,
        "method": "FSRCNN" if scales else "Lanczos downsample (source already >= 2K)",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Create 2K engineer headshots without changing originals.")
    parser.add_argument("--photo", help="Process one source filename for a preview.")
    args = parser.parse_args()
    sources = sorted(path for path in SOURCE.iterdir() if path.suffix.lower() in {".png", ".jpg", ".jpeg"})
    if args.photo:
        sources = [path for path in sources if path.name == args.photo]
        if not sources:
            parser.error("Photo not found in the headshot directory.")
    cv2.setNumThreads(4)
    models = {}
    records = []
    for source in sources:
        record = enhance_photo(source, OUTPUT / f"{source.stem}.webp", models, 2048)
        records.append(record)
        print(f"{source.name}: {record['source_size']} -> {record['output_size']}", flush=True)
    if not args.photo:
        (OUTPUT / "manifest.json").write_text(json.dumps({
            "target_long_edge": 2048,
            "model_source": "https://github.com/Saafke/FSRCNN_Tensorflow",
            "note": "Neural detail is estimated, not recovered evidence. Originals are unchanged.",
            "photos": records,
        }, indent=2) + "\n", encoding="utf-8")
    print(f"Generated {len(records)} photo(s).", flush=True)


if __name__ == "__main__":
    main()