from __future__ import annotations

"""Optional, analysis-only adapter for PaddleOCR PP-DocLayoutV3.

This module deliberately does not participate in the production tag-writing
pipeline. It renders PDF pages, obtains layout/read-order proposals, maps model
coordinates back to native PDF points, and writes a benchmark report.

PaddleOCR is imported lazily so the base application remains lightweight and
continues to work without the optional model runtime installed.
"""

import hashlib
import importlib.metadata
import json
import math
import time
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Mapping

import fitz
from PIL import Image, ImageDraw, ImageFont

MODEL_NAME = "PP-DocLayoutV3"
DEFAULT_DPI = 150


class PPDocLayoutV3Unavailable(RuntimeError):
    """Raised when the optional PaddleOCR runtime is not installed/configured."""


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def get_runtime_versions() -> dict[str, str | None]:
    versions: dict[str, str | None] = {}
    for distribution, key in (
        ("paddleocr", "paddleocr"),
        ("paddlex", "paddlex"),
        ("paddlepaddle", "paddlepaddle"),
        ("paddlepaddle-gpu", "paddlepaddle_gpu"),
    ):
        try:
            versions[key] = importlib.metadata.version(distribution)
        except importlib.metadata.PackageNotFoundError:
            versions[key] = None
    return versions


def create_layout_model(device: str = "gpu:0", engine: str | None = "paddle_static") -> Any:
    """Create the official PaddleOCR LayoutDetection wrapper lazily."""
    try:
        from paddleocr import LayoutDetection
    except Exception as exc:  # optional dependency may be absent or incomplete
        raise PPDocLayoutV3Unavailable(
            "PP-DocLayoutV3 runtime is not installed in this Python environment. "
            "Install the Phase 2 layout dependencies and a compatible PaddlePaddle runtime; "
            "see docs/PHASE_2_1_PPDOC_LAYOUT_V3.md."
        ) from exc

    kwargs: dict[str, Any] = {"model_name": MODEL_NAME}
    if device:
        kwargs["device"] = device
    if engine:
        kwargs["engine"] = engine
    try:
        return LayoutDetection(**kwargs)
    except Exception as exc:
        raise PPDocLayoutV3Unavailable(
            f"Could not initialize {MODEL_NAME} with device={device!r}, engine={engine!r}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc


def _unwrap_result(result: Any) -> dict[str, Any]:
    """Normalize PaddleOCR/PaddleX result wrappers into a plain dictionary."""
    payload: Any = result
    if not isinstance(payload, Mapping):
        payload = getattr(result, "json", None)
        if callable(payload):
            payload = payload()
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ValueError("PP-DocLayoutV3 returned a non-JSON result string.") from exc
    if not isinstance(payload, Mapping):
        raise ValueError(
            "Unrecognized PP-DocLayoutV3 result. Expected a mapping or a result object with a .json mapping."
        )
    payload = dict(payload)
    nested = payload.get("res")
    if isinstance(nested, Mapping):
        payload = dict(nested)
    return payload


def normalize_boxes(result: Any) -> list[dict[str, Any]]:
    """Extract detections while preserving model order and original attributes."""
    payload = _unwrap_result(result)
    boxes = payload.get("boxes")
    if boxes is None:
        boxes = payload.get("layout_results")
    if not isinstance(boxes, list):
        raise ValueError("PP-DocLayoutV3 result did not contain a 'boxes' list.")

    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(boxes):
        if not isinstance(item, Mapping):
            continue
        coordinate = item.get("coordinate") or item.get("bbox")
        if not isinstance(coordinate, (list, tuple)) or len(coordinate) != 4:
            continue
        try:
            x0, y0, x1, y1 = (float(value) for value in coordinate)
            score = float(item.get("score", 0.0))
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in (x0, y0, x1, y1, score)):
            continue
        if x1 <= x0 or y1 <= y0:
            continue

        polygon = item.get("polygon_points") or item.get("polygon") or []
        polygon_points: list[list[float]] = []
        if isinstance(polygon, (list, tuple)):
            for point in polygon:
                if isinstance(point, (list, tuple)) and len(point) >= 2:
                    try:
                        px, py = float(point[0]), float(point[1])
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(px) and math.isfinite(py):
                        polygon_points.append([px, py])

        order_value = item.get("order", item.get("read_order"))
        try:
            order = int(order_value) if order_value is not None else None
        except (TypeError, ValueError):
            order = None

        normalized.append({
            "region_id": str(item.get("id", index)),
            "class_id": item.get("cls_id", item.get("category_id")),
            "label": str(item.get("label", item.get("category", "unknown"))),
            "score": score,
            "order": order,
            "bbox_pixels": [x0, y0, x1, y1],
            "polygon_pixels": polygon_points,
        })
    return normalized


def _to_unrotated_pdf_point(
    x_pixels: float,
    y_pixels: float,
    page: fitz.Page,
    pixmap: fitz.Pixmap,
) -> tuple[float, float]:
    """Map rendered pixel coordinates back to PyMuPDF's unrotated page points."""
    display_rect = page.rect
    x_points = x_pixels * (display_rect.width / float(pixmap.width))
    y_points = y_pixels * (display_rect.height / float(pixmap.height))
    point = fitz.Point(x_points, y_points)
    if page.rotation:
        point = point * page.derotation_matrix
    return (float(point.x), float(point.y))


def _map_region_to_pdf(region: dict[str, Any], page: fitz.Page, pixmap: fitz.Pixmap) -> dict[str, Any]:
    x0, y0, x1, y1 = region["bbox_pixels"]
    polygon = region.get("polygon_pixels") or [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
    pdf_polygon = [
        list(_to_unrotated_pdf_point(point[0], point[1], page, pixmap))
        for point in polygon
    ]
    xs = [point[0] for point in pdf_polygon]
    ys = [point[1] for point in pdf_polygon]
    pdf_rect = fitz.Rect(min(xs), min(ys), max(xs), max(ys))
    page_rect = page.rect * page.derotation_matrix if page.rotation else page.rect
    pdf_rect = pdf_rect & page_rect
    return {
        **region,
        "bbox_pdf_points": [round(value, 3) for value in (pdf_rect.x0, pdf_rect.y0, pdf_rect.x1, pdf_rect.y1)],
        "polygon_pdf_points": [[round(x, 3), round(y, 3)] for x, y in pdf_polygon],
    }


def _native_page_summary(page: fitz.Page) -> dict[str, int]:
    page_dict = page.get_text("dict", sort=True)
    text_blocks = [block for block in page_dict.get("blocks", []) if block.get("type") == 0]
    line_count = sum(len(block.get("lines", [])) for block in text_blocks)
    char_count = sum(
        len(str(span.get("text", "")))
        for block in text_blocks
        for line in block.get("lines", [])
        for span in line.get("spans", [])
    )
    try:
        drawing_count = len(page.get_drawings())
    except Exception:
        drawing_count = 0
    return {
        "native_text_blocks": len(text_blocks),
        "native_text_lines": line_count,
        "native_text_characters": char_count,
        "native_drawing_objects": drawing_count,
    }


def _count_native_lines_inside(regions: list[dict[str, Any]], page: fitz.Page) -> None:
    """Add a geometry agreement diagnostic; this is not an accuracy score."""
    lines: list[fitz.Rect] = []
    page_dict = page.get_text("dict", sort=True)
    for block in page_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            bbox = line.get("bbox")
            if bbox and len(bbox) == 4:
                lines.append(fitz.Rect(bbox))
    for region in regions:
        bbox = fitz.Rect(region["bbox_pdf_points"])
        region["native_text_lines_centered"] = sum(
            1
            for line in lines
            if bbox.contains(fitz.Point((line.x0 + line.x1) / 2.0, (line.y0 + line.y1) / 2.0))
        )


def _draw_overlay(source_image: Path, regions: list[dict[str, Any]], destination: Path) -> None:
    image = Image.open(source_image).convert("RGB")
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("arial.ttf", 16)
    except OSError:
        font = ImageFont.load_default()

    for region in regions:
        points = region.get("polygon_pixels") or []
        if len(points) < 3:
            x0, y0, x1, y1 = region["bbox_pixels"]
            points = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
        xy = [(float(point[0]), float(point[1])) for point in points]
        draw.line(xy + [xy[0]], fill=(0, 170, 80), width=3)
        order = region.get("order")
        order_text = f"#{order}" if order is not None else "#?"
        title = f"{order_text} {region['label']} {region['score']:.2f}"
        x0, y0 = region["bbox_pixels"][:2]
        text_box = draw.textbbox((x0, y0), title, font=font)
        draw.rectangle(text_box, fill=(0, 90, 45))
        draw.text((x0, y0), title, fill=(255, 255, 255), font=font)

    destination.parent.mkdir(parents=True, exist_ok=True)
    image.save(destination, format="PNG", optimize=True)


def _prediction_items(model: Any, image_path: Path, threshold: float | None = None) -> list[Any]:
    predict_kwargs: dict[str, Any] = {"input": str(image_path), "batch_size": 1, "layout_nms": True}
    if threshold is not None:
        predict_kwargs["threshold"] = threshold
    predictions = model.predict(**predict_kwargs)
    if predictions is None:
        return []
    if isinstance(predictions, (dict,)):
        return [predictions]
    if isinstance(predictions, (list, tuple)):
        return list(predictions)
    try:
        return list(predictions)
    except TypeError:
        return [predictions]


def analyze_pdf_layout(
    pdf_path: str | Path,
    output_dir: str | Path,
    *,
    dpi: int = DEFAULT_DPI,
    max_pages: int | None = None,
    device: str = "gpu:0",
    engine: str | None = "paddle_static",
    threshold: float | None = None,
    save_overlays: bool = True,
    model: Any | None = None,
) -> dict[str, Any]:
    """Benchmark PP-DocLayoutV3 on each PDF page without writing/modifying PDFs.

    `model` is injectable so the coordinate mapping and benchmark path can be
    tested without installing the optional PaddleOCR runtime.
    """
    source = Path(pdf_path).expanduser().resolve()
    destination = Path(output_dir).expanduser().resolve()
    if not source.is_file() or source.suffix.casefold() != ".pdf":
        raise ValueError("pdf_path must point to an existing PDF file.")
    if dpi < 36 or dpi > 600:
        raise ValueError("dpi must be between 36 and 600.")
    if max_pages is not None and max_pages < 1:
        raise ValueError("max_pages must be at least 1 when provided.")
    if threshold is not None and not (0.0 <= threshold <= 1.0):
        raise ValueError("threshold must be between 0 and 1.")

    destination.mkdir(parents=True, exist_ok=True)
    render_dir = destination / "rendered_pages"
    overlay_dir = destination / "layout_overlays"
    render_dir.mkdir(parents=True, exist_ok=True)
    if save_overlays:
        overlay_dir.mkdir(parents=True, exist_ok=True)

    model_load_started = time.perf_counter()
    active_model = model if model is not None else create_layout_model(device=device, engine=engine)
    model_load_ms = (time.perf_counter() - model_load_started) * 1000.0 if model is None else 0.0
    started = time.perf_counter()
    page_reports: list[dict[str, Any]] = []
    all_labels: Counter[str] = Counter()
    total_regions = 0
    inference_total_ms = 0.0
    render_total_ms = 0.0

    with fitz.open(source) as document:
        if document.is_encrypted:
            raise ValueError("Encrypted PDFs are not supported by this benchmark. Upload an unlocked PDF.")
        page_total = len(document)
        page_limit = min(page_total, max_pages) if max_pages is not None else page_total
        for page_index in range(page_limit):
            page = document[page_index]
            page_number = page_index + 1
            render_started = time.perf_counter()
            scale = dpi / 72.0
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False, colorspace=fitz.csRGB)
            render_ms = (time.perf_counter() - render_started) * 1000.0
            render_total_ms += render_ms
            image_path = render_dir / f"page_{page_number:04d}.png"
            pixmap.save(str(image_path))

            inference_started = time.perf_counter()
            prediction_results = _prediction_items(active_model, image_path, threshold=threshold)
            inference_ms = (time.perf_counter() - inference_started) * 1000.0
            inference_total_ms += inference_ms
            if not prediction_results:
                raw_regions: list[dict[str, Any]] = []
            else:
                raw_regions = normalize_boxes(prediction_results[0])

            mapped_regions = [_map_region_to_pdf(region, page, pixmap) for region in raw_regions]
            mapped_regions.sort(
                key=lambda region: (
                    region["order"] is None,
                    region["order"] if region["order"] is not None else 10**9,
                    region["bbox_pdf_points"][1],
                    region["bbox_pdf_points"][0],
                )
            )
            _count_native_lines_inside(mapped_regions, page)
            label_counts = Counter(region["label"] for region in mapped_regions)
            all_labels.update(label_counts)
            total_regions += len(mapped_regions)

            overlay_name = None
            if save_overlays:
                overlay_path = overlay_dir / f"page_{page_number:04d}_layout.png"
                _draw_overlay(image_path, mapped_regions, overlay_path)
                overlay_name = str(overlay_path.relative_to(destination))

            page_report = {
                "page_number": page_number,
                "page_width_pt": round(float(page.rect.width), 3),
                "page_height_pt": round(float(page.rect.height), 3),
                "page_rotation": int(page.rotation),
                "render_width_px": int(pixmap.width),
                "render_height_px": int(pixmap.height),
                "render_dpi": int(dpi),
                "render_ms": round(render_ms, 3),
                "inference_ms": round(inference_ms, 3),
                "native_pdf_evidence": _native_page_summary(page),
                "detected_region_count": len(mapped_regions),
                "reading_order_available": bool(mapped_regions) and all(
                    region["order"] is not None for region in mapped_regions
                ),
                "reading_order_indices_unique": (
                    len([region["order"] for region in mapped_regions if region["order"] is not None])
                    == len(set(region["order"] for region in mapped_regions if region["order"] is not None))
                ),
                "reading_order_indices_contiguous": (
                    sorted(region["order"] for region in mapped_regions if region["order"] is not None)
                    == list(range(len(mapped_regions)))
                ) if mapped_regions and all(region["order"] is not None for region in mapped_regions) else False,
                "label_counts": dict(label_counts),
                "regions": mapped_regions,
                "overlay": overlay_name,
            }
            page_reports.append(page_report)

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    inference_seconds = inference_total_ms / 1000.0
    processed = len(page_reports)
    report = {
        "application": "Automatic PDF Tagging",
        "phase": "2.1",
        "version": "0.6.18-phase2.1-experimental",
        "mode": "analysis_only_no_pdf_writes",
        "model": MODEL_NAME,
        "framework": "PaddleOCR LayoutDetection",
        "device_requested": device,
        "engine_requested": engine or "default",
        "threshold_requested": threshold,
        "runtime_versions": get_runtime_versions(),
        "input_pdf": source.name,
        "input_sha256": _file_sha256(source),
        "input_page_count": page_total,
        "processed_page_count": processed,
        "dpi": dpi,
        "total_detected_regions": total_regions,
        "label_counts": dict(all_labels),
        "timings": {
            "model_load_ms": round(model_load_ms, 3),
            "render_total_ms": round(render_total_ms, 3),
            "inference_total_ms": round(inference_total_ms, 3),
            "total_elapsed_ms": round(elapsed_ms, 3),
            "average_inference_ms_per_page": round(inference_total_ms / processed, 3) if processed else None,
            "average_end_to_end_ms_per_page": round(elapsed_ms / processed, 3) if processed else None,
            "inference_pages_per_second": round(processed / inference_seconds, 3) if inference_seconds > 0 else None,
        },
        "limitations": [
            "This is a layout-analysis benchmark, not a tagging run.",
            "Model reading-order indices are preserved as predictions; they do not directly create PDF StructElems or MCIDs.",
            "Native PDF text and drawing evidence is reported for comparison but is not merged with model regions in this phase.",
            "No model accuracy score is reported because this PDF has not yet been manually annotated as ground truth.",
        ],
        "pages": page_reports,
    }
    report_path = destination / "pp_doclayoutv3_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    report["report_path"] = str(report_path)
    return report
