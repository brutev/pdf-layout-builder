#!/usr/bin/env python3
"""Add layered RapidOCR evidence to an existing Docling JSON extraction."""

import argparse
import hashlib
import json
import re
import time
from html import escape
from importlib.metadata import version
from pathlib import Path
from statistics import median

import cv2
import numpy as np
import pymupdf
from rapidocr import RapidOCR
from rapidocr.utils.typings import EngineType, LangRec

from layout_roi import load_layout_pages, prepare_groups, validate_layout_page


def render_pages(path, dpi):
    if path.suffix.lower() in {".jpg", ".jpeg", ".png"}:
        image = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError(f"cannot read image: {path}")
        yield image
        return
    with pymupdf.open(path) as doc:
        for page in doc:
            pix = page.get_pixmap(matrix=pymupdf.Matrix(dpi / 72, dpi / 72),
                                  colorspace=pymupdf.csRGB, alpha=False)
            rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
            yield cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


def render_layout_pages(path, dpi):
    """Mirror draw_layers.py's PDF conversion and displayed-page rendering."""
    source = pymupdf.open(path)
    if source.is_pdf:
        doc = source
    else:
        pdf_bytes = source.convert_to_pdf()
        source.close()
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    with doc:
        for page in doc:
            pix = page.get_pixmap(matrix=pymupdf.Matrix(dpi / 72, dpi / 72),
                                  colorspace=pymupdf.csRGB, alpha=False)
            rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
            yield cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), page.rotation


def rect_from_docling(bbox, page_size, image_size, pad=6):
    width, height = image_size
    sx = width / page_size["width"]
    sy = height / page_size["height"]
    x0, x1 = bbox["l"] * sx, bbox["r"] * sx
    if bbox.get("coord_origin") == "BOTTOMLEFT":
        y0 = (page_size["height"] - bbox["t"]) * sy
        y1 = (page_size["height"] - bbox["b"]) * sy
    else:
        y0, y1 = bbox["t"] * sy, bbox["b"] * sy
    return clip_rect((x0 - pad, min(y0, y1) - pad,
                      x1 + pad, max(y0, y1) + pad), width, height)


def clip_rect(box, width, height):
    x0, y0, x1, y1 = box
    x0, y0 = max(0, int(x0)), max(0, int(y0))
    x1, y1 = min(width, int(x1)), min(height, int(y1))
    if x1 - x0 < 8 or y1 - y0 < 8:
        return None
    return [x0, y0, x1, y1]


def ocr_lines(ocr, image, offset=(0, 0), scale=1):
    result = ocr(image)
    if result.txts is None:
        return []
    lines = []
    for text, score, box in zip(result.txts, result.scores, result.boxes):
        points = np.asarray(box, dtype=float)
        x0 = float(points[:, 0].min()) / scale + offset[0]
        y0 = float(points[:, 1].min()) / scale + offset[1]
        x1 = float(points[:, 0].max()) / scale + offset[0]
        y1 = float(points[:, 1].max()) / scale + offset[1]
        lines.append({"text": str(text), "confidence": round(float(score), 4),
                      "bbox_pixel": [round(v, 2) for v in (x0, y0, x1, y1)]})
    return lines


def normalize(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def baseline_text(document):
    values = [item.get("text", "") for item in document.get("texts", [])]
    for table in document.get("tables", []):
        values.extend(cell.get("text", "") for cell in
                      table.get("data", {}).get("table_cells", []))
    return {normalize(value) for value in values if value}


def grid_geometry(image):
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    binary = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                   cv2.THRESH_BINARY_INV, 31, 12)
    height, width = gray.shape
    horizontal = cv2.morphologyEx(binary, cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_RECT, (max(40, width // 5), 1)))
    vertical = cv2.morphologyEx(binary, cv2.MORPH_OPEN,
        cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(25, height // 25))))
    ys = np.where(np.count_nonzero(horizontal, axis=1) > width * .28)[0]
    breaks = np.where(np.diff(ys) > 1)[0] + 1
    y_lines = [int(np.median(group)) for group in np.split(ys, breaks) if len(group)]
    return y_lines, vertical


def refine_to_grid_cell(box, y_lines, vertical):
    if box is None:
        return None
    height, width = vertical.shape
    cx = (box[0] + box[2]) / 2
    cy = (box[1] + box[3]) / 2
    above = [y for y in y_lines if y < cy]
    below = [y for y in y_lines if y > cy]
    if not above or not below:
        return box
    top, bottom = above[-1], below[0]
    if not 10 <= bottom - top <= height * .1:
        return box
    y0, y1 = top + 1, bottom - 1
    profile = np.count_nonzero(vertical[y0:y1], axis=0)
    xs = np.where(profile > (y1 - y0) * .7)[0]
    breaks = np.where(np.diff(xs) > 1)[0] + 1
    x_lines = [int(np.median(group)) for group in np.split(xs, breaks) if len(group)]
    left = [x for x in x_lines if x < cx]
    right = [x for x in x_lines if x > cx]
    if not left or not right:
        return box
    return clip_rect((left[-1] + 1, y0, right[0] - 1, y1), width, height) or box


def table_cell_regions(document, page_no, page_size, image_size, grid):
    regions = []
    for table_index, table in enumerate(document.get("tables", [])):
        provenance = table.get("prov", [])
        if not provenance or provenance[0].get("page_no") != page_no:
            continue
        for cell_index, cell in enumerate(table.get("data", {}).get("table_cells", [])):
            bbox = cell.get("bbox")
            if not bbox:
                continue
            box = rect_from_docling(bbox, page_size, image_size)
            if box:
                box = refine_to_grid_cell(box, *grid)
                regions.append({"kind": "table_cell", "bbox_pixel": box,
                                "table_index": table_index, "cell_index": cell_index,
                                "docling_text": cell.get("text", ""),
                                "row": cell.get("start_row_offset_idx"),
                                "column": cell.get("start_col_offset_idx")})
    return regions


def process_region(ocr, image, region):
    x0, y0, x1, y1 = region["bbox_pixel"]
    crop = image[y0:y1, x0:x1]
    upscaled = cv2.resize(crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    return {**region, "upscaled_2x_lines": ocr_lines(ocr, upscaled, (x0, y0), 2)}


def process_layout_groups(ocr, image, layout, crop_dir=None, log=None):
    """OCR each prepared crop once, retaining raw ROI IDs and page coordinates."""
    started = time.perf_counter()
    preparation_started = time.perf_counter()
    groups, tables, skipped = prepare_groups(layout)
    preparation_seconds = time.perf_counter() - preparation_started
    inference_seconds = 0.0
    inference_durations = []
    height, width = image.shape[:2]
    counts = {"raw_regions": len(layout["regions"]), "ocr_ready_groups": len(groups),
              "crops_sent": 0, "empty_or_invalid_crops": 0,
              "invalid_crops": 0, "empty_ocr_crops": 0,
              "ocr_lines": 0, "low_confidence_lines": 0,
              "successful_groups": 0, "low_confidence_groups": 0,
              "skipped_small_crops": 0}
    if crop_dir is not None:
        crop_dir.mkdir(parents=True, exist_ok=True)
    min_width = max(16, round(48 * layout["dpi"] / 200))
    min_height = max(6, round(12 * layout["dpi"] / 200))
    counts["minimum_crop_dimensions"] = [min_width, min_height]
    results = []
    for group in groups:
        x0, y0, x1, y1 = group["bbox_pixel"]
        crop_width, crop_height = x1 - x0, y1 - y0
        result = {**group, "page": layout["page"],
                  "crop_dimensions": [crop_width, crop_height], "ocr_lines": []}
        crop_started = time.perf_counter()
        crop = image[y0:y1, x0:x1]
        if (crop_width <= 0 or crop_height <= 0 or crop.size == 0 or
                crop.shape[:2] != (crop_height, crop_width)):
            result["ocr_status"] = "invalid_crop"
            counts["empty_or_invalid_crops"] += 1
            counts["invalid_crops"] += 1
        elif crop_width < min_width or crop_height < min_height:
            result["ocr_status"] = "skipped_small"
            counts["skipped_small_crops"] += 1
        else:
            if crop_dir is not None:
                filename = f"page-{layout['page']:03d}.{group['group_id']}.png"
                if not cv2.imwrite(str(crop_dir / filename), crop):
                    raise OSError(f"cannot save ROI crop: {crop_dir / filename}")
                result["crop_file"] = filename
            enlarged = cv2.resize(crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            preparation_seconds += time.perf_counter() - crop_started
            inference_started = time.perf_counter()
            lines = ocr_lines(ocr, enlarged, (x0, y0), 2)
            inference_duration = time.perf_counter() - inference_started
            inference_seconds += inference_duration
            inference_durations.append(inference_duration)
            result["ocr_seconds"] = round(inference_duration, 3)
            for line in lines:
                bx = line["bbox_pixel"]
                line["bbox_pixel"] = [max(x0, min(x1, bx[0])), max(y0, min(y1, bx[1])),
                                      max(x0, min(x1, bx[2])), max(y0, min(y1, bx[3]))]
            result["ocr_lines"] = lines
            result["ocr_status"] = ("success" if any(line["confidence"] >= .8 for line in lines)
                                    else "low_confidence" if lines else "empty")
            counts["crops_sent"] += 1
            counts["ocr_lines"] += len(lines)
            counts["low_confidence_lines"] += sum(line["confidence"] < .8 for line in lines)
            counts["successful_groups"] += result["ocr_status"] == "success"
            counts["low_confidence_groups"] += result["ocr_status"] == "low_confidence"
            if not lines:
                counts["empty_or_invalid_crops"] += 1
                counts["empty_ocr_crops"] += 1
        if result["ocr_status"] in {"invalid_crop", "skipped_small"}:
            preparation_seconds += time.perf_counter() - crop_started
        if log:
            log(f"ROI crop page {layout['page']} {group['group_id']} "
                f"({group['region_id']}): {crop_width}x{crop_height}px, "
                f"{result['ocr_status']}, {len(result['ocr_lines'])} OCR lines")
        results.append(result)
    counts["processing_seconds"] = round(time.perf_counter() - started, 3)
    counts["crop_preparation_seconds"] = round(preparation_seconds, 3)
    counts["ocr_inference_seconds"] = round(inference_seconds, 3)
    counts["first_crop_ocr_seconds"] = round(inference_durations[0], 3) if inference_durations else 0.0
    counts["median_crop_ocr_seconds"] = round(median(inference_durations), 3) if inference_durations else 0.0
    counts["max_crop_ocr_seconds"] = round(max(inference_durations), 3) if inference_durations else 0.0
    return {"page": layout["page"], "width_px": width, "height_px": height,
            "dpi": layout["dpi"], "page_rotation": layout["page_rotation"],
            "groups": results, "tables": tables, "skipped_regions": skipped,
            "statistics": counts}


def write_crop_gallery(crop_dir, pages):
    """Write a small local gallery for visual inspection of OCR crop inputs."""
    cards = []
    for page in pages:
        for group in page["groups"]:
            filename = group.get("crop_file")
            if not filename:
                continue
            caption = (f"Page {page['page']} · {group['group_id']} · "
                       f"{', '.join(group['raw_region_ids'])} · "
                       f"{group['crop_dimensions'][0]}×{group['crop_dimensions'][1]} px · "
                       f"{group['ocr_status']} ({len(group['ocr_lines'])} lines)")
            safe_filename = escape(filename, quote=True)
            cards.append(f'<figure><a href="{safe_filename}"><img loading="lazy" '
                         f'src="{safe_filename}" alt="{escape(group["group_id"])}"></a>'
                         f'<figcaption>{escape(caption)}</figcaption></figure>')
    html = (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>ROI crop gallery</title><style>'
        'body{font:14px system-ui;margin:24px;background:#f3f5f8;color:#263445}'
        'h1{font-size:22px}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px}'
        'figure{margin:0;padding:14px;background:white;border:1px solid #dce3ea;border-radius:9px}'
        'img{max-width:100%;height:auto}figcaption{font-size:11px;color:#697b8c;margin-top:10px}'
        '</style><h1>Layout ROI crops</h1><p>Click a crop to inspect it at full size.</p><main>'
        + ''.join(cards) + '</main></html>'
    )
    (crop_dir / 'index.html').write_text(html, encoding='utf-8')


def enhance(source, baseline, output, dpi, backend, extra_rois, table_cells,
            layout_path=None, crop_dir=None, full_page=True, roi_output=None,
            layout_roi_ocr=True):
    total_started = time.perf_counter()
    data = json.loads(baseline.read_text(encoding="utf-8"))
    if "document" not in data:
        raise ValueError("input JSON has no Docling document")
    engine = EngineType.TORCH if backend == "torch" else EngineType.ONNXRUNTIME
    model_started = time.perf_counter()
    ocr = RapidOCR(params={
        "Det.engine_type": engine,
        "Rec.engine_type": engine,
        "Cls.engine_type": engine,
        "Rec.lang_type": LangRec.EN,
        "Global.use_cls": False,
        "Global.log_level": "error",
    })
    model_seconds = time.perf_counter() - model_started
    known = baseline_text(data["document"])
    layout_pages = load_layout_pages(layout_path) if layout_path else None
    source_sha256 = hashlib.sha256(source.read_bytes()).hexdigest() if layout_pages else None
    pages = []
    roi_pages = []
    rendering_seconds = 0.0
    full_page_ocr_seconds = 0.0
    supplemental_ocr_seconds = 0.0
    renderer = (render_layout_pages(source, dpi) if layout_pages else
                ((image, 0) for image in render_pages(source, dpi)))
    page_no = 0
    while True:
        render_started = time.perf_counter()
        try:
            image, rotation = next(renderer)
        except StopIteration:
            break
        rendering_seconds += time.perf_counter() - render_started
        page_no += 1
        height, width = image.shape[:2]
        if layout_pages:
            if page_no > len(layout_pages):
                raise ValueError("source has more pages than layout sidecars")
            layout = layout_pages[page_no - 1]
            validate_layout_page(layout, page_no, width, height, dpi, rotation, source_sha256)
            if layout_roi_ocr:
                roi_page = process_layout_groups(ocr, image, layout, crop_dir, print)
                roi_pages.append(roi_page)
                stats = roi_page["statistics"]
                print(f"Layout ROI page {page_no}: {stats['raw_regions']} raw regions, "
                      f"{stats['ocr_ready_groups']} groups, {stats['crops_sent']} crops, "
                      f"{stats['empty_or_invalid_crops']} empty/invalid, "
                      f"{stats['ocr_lines']} lines, {stats['low_confidence_lines']} low-confidence, "
                      f"{stats['processing_seconds']}s; {width}x{height}px at {dpi} DPI, rotation {rotation}")
        page_size = data["document"].get("pages", {}).get(str(page_no), {}).get(
            "size", {"width": width, "height": height})
        full_started = time.perf_counter()
        full_page_lines = ocr_lines(ocr, image) if full_page else []
        full_page_ocr_seconds += time.perf_counter() - full_started
        regions = []
        footer = clip_rect((0, height * .94, width, height), width, height)
        if footer:
            regions.append({"kind": "footer", "bbox_pixel": footer})
        if table_cells:
            grid = grid_geometry(image)
            regions.extend(table_cell_regions(data["document"], page_no,
                                              page_size, (width, height), grid))
        for spec in extra_rois:
            target_page, coords = spec
            if target_page == page_no:
                box = clip_rect(coords, width, height)
                if box:
                    regions.append({"kind": "custom", "bbox_pixel": box})
        supplemental_started = time.perf_counter()
        processed = [process_region(ocr, image, region) for region in regions]
        supplemental_ocr_seconds += time.perf_counter() - supplemental_started
        new_lines = [line for line in full_page_lines
                     if line["confidence"] >= .8 and len(normalize(line["text"])) >= 3
                     and normalize(line["text"]) not in known]
        pages.append({"page": page_no, "width_px": width, "height_px": height,
                      "full_page_lines": full_page_lines, "new_full_page_lines": new_lines,
                      "full_page_ocr_enabled": full_page,
                      "regions": processed})
        print(f"Page {page_no}: {len(full_page_lines)} full-page OCR lines, "
              f"{len(new_lines)} unmatched, {len(processed)} region passes")
    if layout_pages and layout_roi_ocr and len(roi_pages) != len(layout_pages):
        raise ValueError("source has fewer pages than layout sidecars")
    data["rapidocr_layers"] = {"version": version("rapidocr"), "backend": backend,
                               "dpi": dpi, "pages": pages,
                               "note": "Supplemental OCR evidence; review disagreements before replacing Docling text."}
    profile = {"model_initialization_seconds": round(model_seconds, 3),
               "page_rendering_seconds": round(rendering_seconds, 3),
               "crop_preparation_seconds": round(sum(p["statistics"]["crop_preparation_seconds"] for p in roi_pages), 3),
               "roi_ocr_inference_seconds": round(sum(p["statistics"]["ocr_inference_seconds"] for p in roi_pages), 3),
               "full_page_ocr_inference_seconds": round(full_page_ocr_seconds, 3),
               "supplemental_region_seconds": round(supplemental_ocr_seconds, 3)}
    data["rapidocr_layers"]["profiling"] = profile
    if layout_pages and layout_roi_ocr:
        data["layout_roi_ocr"] = {
            "schema": "pdf-layout-builder/layout-roi-ocr/v1",
            "source_sha256": source_sha256,
            "coordinate_space": "rendered_display_pixels",
            "dpi": dpi, "pages": roi_pages,
            "note": "Grouped layout-crop OCR; each group lists its original detector region IDs."}
        if crop_dir is not None:
            write_crop_gallery(crop_dir, roi_pages)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    serialization_started = time.perf_counter()
    serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    archive_serialization_seconds = time.perf_counter() - serialization_started
    temporary.write_text(serialized,
                         encoding="utf-8")
    temporary.replace(output)
    if layout_pages and layout_roi_ocr:
        roi_output = roi_output or output.with_name(output.stem + ".roi_ocr.json")
        roi_output.parent.mkdir(parents=True, exist_ok=True)
        temporary_roi = roi_output.with_name(roi_output.name + ".tmp")
        serialization_started = time.perf_counter()
        serialized_roi = json.dumps(data["layout_roi_ocr"], ensure_ascii=False, indent=2) + "\n"
        roi_serialization_seconds = time.perf_counter() - serialization_started
        temporary_roi.write_text(serialized_roi,
                                 encoding="utf-8")
        temporary_roi.replace(roi_output)
        print(f"Saved layout ROI OCR {roi_output}")
    else:
        roi_serialization_seconds = 0.0
    profile["json_serialization_seconds"] = round(archive_serialization_seconds + roi_serialization_seconds, 3)
    profile["total_wall_seconds"] = round(time.perf_counter() - total_started, 3)
    print(f"Processing profile: {json.dumps(profile, sort_keys=True)}")
    return profile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="Original PDF or image")
    parser.add_argument("--json", required=True, type=Path, help="Existing Docling JSON")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--dpi", type=int, default=200)
    parser.add_argument("--backend", choices=("torch", "onnxruntime"), default="torch")
    parser.add_argument("--no-table-cells", action="store_true")
    parser.add_argument("--layout", type=Path,
                        help="A draw_layers.py page JSON or directory of sidecars")
    parser.add_argument("--crop-dir", type=Path,
                        help="Save each OCR-ready crop as a PNG for visual review")
    parser.add_argument("--roi-output", type=Path,
                        help="Separate structured ROI OCR JSON (default: <output-stem>.roi_ocr.json)")
    parser.add_argument("--no-full-page", action="store_true",
                        help="Disable the full-page RapidOCR comparison baseline")
    parser.add_argument("--no-layout-roi-ocr", action="store_true",
                        help="Use layout coordinates but skip optional crop OCR")
    parser.add_argument("--roi", action="append", default=[],
                        help="Repeatable page:x0,y0,x1,y1 rectangle in rendered pixels")
    args = parser.parse_args()
    if args.dpi < 72:
        parser.error("--dpi must be at least 72")
    for path in (args.input, args.json):
        if not path.is_file():
            parser.error(f"file does not exist: {path}")
    if args.output.suffix.lower() != ".json":
        parser.error("output must be a .json file")
    if args.output.resolve() == args.json.resolve():
        parser.error("output must differ from the Docling JSON so it stays available for comparison")
    if args.roi_output and not args.layout:
        parser.error("--roi-output requires --layout")
    if args.no_layout_roi_ocr and (args.roi_output or args.crop_dir):
        parser.error("--roi-output and --crop-dir require layout ROI OCR")
    if args.roi_output and args.roi_output.resolve() in (args.json.resolve(), args.output.resolve()):
        parser.error("--roi-output must differ from --json and --output")
    rois = []
    for spec in args.roi:
        try:
            page, coords = spec.split(":", 1)
            numbers = [float(part) for part in coords.split(",")]
            if len(numbers) != 4:
                raise ValueError
            if int(page) < 1:
                raise ValueError
            rois.append((int(page), numbers))
        except ValueError:
            parser.error(f"invalid --roi: {spec}")
    enhance(args.input, args.json, args.output, args.dpi, args.backend,
            rois, not args.no_table_cells, args.layout, args.crop_dir,
            not args.no_full_page, args.roi_output, not args.no_layout_roi_ocr)
    print(f"Saved {args.output}")


if __name__ == "__main__":
    main()
