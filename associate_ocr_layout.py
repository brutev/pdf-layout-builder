#!/usr/bin/env python3
"""Associate saved full-page OCR lines with detector regions without running OCR."""

import argparse
import hashlib
import json
import time
from pathlib import Path
from statistics import median

import pymupdf

from layout_roi import load_layout_pages, validate_layout_page


SCHEMA = "pdf-layout-builder/ocr-layout-association/v1"


def area(box):
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


def intersection(a, b):
    return max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(
        0, min(a[3], b[3]) - max(a[1], b[1]))


def center_inside(inner, outer):
    return (outer[0] <= (inner[0] + inner[2]) / 2 <= outer[2] and
            outer[1] <= (inner[1] + inner[3]) / 2 <= outer[3])


def union(boxes):
    return [min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes)]


def region_hierarchy(regions):
    """Record the smallest containing table for each cell and text region."""
    tables = [r for r in regions if r["type"] == "table"]
    cells = [r for r in regions if r["type"] == "cell"]
    result = {r["id"]: {"id": r["id"], "type": r["type"],
                         "bbox_pixel": r["bbox_pixel"], "parent_region_id": None,
                         "child_region_ids": [], "ocr_line_ids": []}
              for r in regions}
    for item in cells + [r for r in regions if r["type"] == "text"]:
        parents = cells if item["type"] == "text" else tables
        eligible = [r for r in parents if r["id"] != item["id"] and
                    center_inside(item["bbox_pixel"], r["bbox_pixel"]) and
                    intersection(item["bbox_pixel"], r["bbox_pixel"]) >=
                    .8 * area(item["bbox_pixel"])]
        if eligible:
            parent = min(eligible, key=lambda r: area(r["bbox_pixel"]))
            result[item["id"]]["parent_region_id"] = parent["id"]
            result[parent["id"]]["child_region_ids"].append(item["id"])
    # Text not in a cell may still be inside a table.
    for item in regions:
        if item["type"] != "text" or result[item["id"]]["parent_region_id"]:
            continue
        eligible = [r for r in tables if center_inside(item["bbox_pixel"], r["bbox_pixel"])
                    and intersection(item["bbox_pixel"], r["bbox_pixel"]) >=
                    .8 * area(item["bbox_pixel"])]
        if eligible:
            parent = min(eligible, key=lambda r: area(r["bbox_pixel"]))
            result[item["id"]]["parent_region_id"] = parent["id"]
            result[parent["id"]]["child_region_ids"].append(item["id"])
    return result


def candidates_for_line(line_box, regions):
    candidates = []
    line_area = area(line_box)
    if not line_area:
        return candidates
    for region in regions:
        if region["type"] == "drawing":
            continue
        box = region["bbox_pixel"]
        overlap = intersection(line_box, box)
        if not overlap:
            continue
        region_area = area(box)
        coverage_line = overlap / line_area
        coverage_region = overlap / region_area
        contained = center_inside(line_box, box)
        if not (contained or coverage_line >= .12 or coverage_region >= .45):
            continue
        iou = overlap / (line_area + region_area - overlap)
        # Text fragments are valid evidence even when each covers little of a line.
        kind_bonus = {"text": .08, "cell": .05, "table": .02}[region["type"]]
        score = min(1.0, .42 * coverage_line + .24 * coverage_region +
                    .20 * contained + .06 * iou + kind_bonus)
        candidates.append({"region_id": region["id"], "region_type": region["type"],
                           "score": round(score, 4), "line_coverage": round(coverage_line, 4),
                           "region_coverage": round(coverage_region, 4),
                           "iou": round(iou, 4),
                           "method": "center_and_overlap" if contained else "overlap"})
    return sorted(candidates, key=lambda c: (-c["score"],
                   {"cell": 0, "text": 1, "table": 2}[c["region_type"]], c["region_id"]))


def assign_line(line, regions, hierarchy, line_id, page_no, typical_line_height=None):
    box = line["bbox_pixel"]
    candidates = candidates_for_line(box, regions)
    result = {"ocr_line_id": line_id, "page": page_no, "text": line["text"],
              "confidence": line["confidence"], "bbox_pixel": box,
              "source": "rapidocr_full_page", "candidates": candidates[:8],
              "association": None}
    if line["confidence"] < .45 or not candidates:
        result["unassigned_reason"] = "low_ocr_confidence" if line["confidence"] < .45 else "no_spatial_candidate"
        return result
    if typical_line_height and box[3] - box[1] > 2.2 * typical_line_height:
        specific_coverage = max((c["line_coverage"] for c in candidates
                                 if c["region_type"] in {"text", "cell"}), default=0)
        if specific_coverage < .7 and len(candidates) >= 3:
            result["unassigned_reason"] = "mixed_overlay_or_merged_line"
            return result
    # Distinct ruled cells provide reliable evidence of a column crossing.
    if not any(c["line_coverage"] >= .75 and c["region_type"] == "cell"
               for c in candidates):
        relevant = [c for c in candidates if c["line_coverage"] >= .2 and
                    c["region_type"] == "cell"]
        boxes = {r["id"]: r["bbox_pixel"] for r in regions}
        for index, left in enumerate(relevant):
            for right in relevant[index + 1:]:
                a, b = boxes[left["region_id"]], boxes[right["region_id"]]
                gap = max(a[0], b[0]) - min(a[2], b[2])
                if gap > 1.5 * (box[3] - box[1]):
                    result["unassigned_reason"] = "column_crossing"
                    return result
    # Prefer a containing cell over its enclosing table. Preserve the table as parent.
    best = candidates[0]
    cells = [c for c in candidates if c["region_type"] == "cell" and
             c["score"] >= .38 and c["line_coverage"] >= .45]
    if cells and best["region_type"] == "table":
        best = cells[0]
    elif cells and best["region_type"] == "text" and best["line_coverage"] < .7:
        full_cell = next((c for c in cells if c["line_coverage"] >= .9), None)
        if full_cell:
            best = full_cell
    if best["score"] < .32:
        result["unassigned_reason"] = "weak_spatial_match"
        return result
    region_id = best["region_id"]
    boxes_by_id = {r["id"]: r["bbox_pixel"] for r in regions}
    matched = [region_id]
    for candidate in candidates:
        rid = candidate["region_id"]
        if rid == region_id or candidate["region_type"] != "text" or candidate["region_coverage"] < .65:
            continue
        if not center_inside(boxes_by_id[rid], box):
            continue
        if best["region_type"] == "cell" and hierarchy[rid]["parent_region_id"] != region_id:
            continue
        matched.append(rid)
    ancestors = []
    parent_id = hierarchy[region_id]["parent_region_id"]
    while parent_id and parent_id not in ancestors:
        ancestors.append(parent_id)
        parent_id = hierarchy[parent_id]["parent_region_id"]
    result["association"] = {"primary_region_id": region_id,
                             "primary_region_type": best["region_type"],
                             "matched_region_ids": matched,
                             "score": best["score"], "method": best["method"],
                             "ancestor_region_ids": ancestors,
                             "parent_cell_id": next((rid for rid in ancestors if hierarchy[rid]["type"] == "cell"), None),
                             "parent_table_id": next((rid for rid in ancestors if hierarchy[rid]["type"] == "table"), None)}
    return result


def docling_evidence(archive, page_no, width, height):
    document = archive.get("document", {})
    page = document.get("pages", {}).get(str(page_no), {})
    size = page.get("size", {})
    if not size.get("width") or not size.get("height"):
        return []
    evidence = []
    def add(ref, text, box):
        x0, x1 = box["l"] * width / size["width"], box["r"] * width / size["width"]
        if box.get("coord_origin") == "BOTTOMLEFT":
            y0, y1 = ((size["height"] - box["t"]) * height / size["height"],
                      (size["height"] - box["b"]) * height / size["height"])
        else:
            y0, y1 = box["t"] * height / size["height"], box["b"] * height / size["height"]
        evidence.append({"source": "docling", "source_ref": ref, "text": text,
                         "bbox_pixel": [round(min(x0, x1), 2), round(min(y0, y1), 2),
                                        round(max(x0, x1), 2), round(max(y0, y1), 2)]})
    for index, item in enumerate(document.get("texts", [])):
        for prov in item.get("prov", []):
            if prov.get("page_no") != page_no or "bbox" not in prov:
                continue
            add(item.get("self_ref", f"#/texts/{index}"), item.get("text", ""), prov["bbox"])
    for table_index, table in enumerate(document.get("tables", [])):
        if not any(prov.get("page_no") == page_no for prov in table.get("prov", [])):
            continue
        for cell_index, cell in enumerate(table.get("data", {}).get("table_cells", [])):
            if cell.get("bbox") and cell.get("text"):
                add(f"#/tables/{table_index}/data/table_cells/{cell_index}",
                    cell["text"], cell["bbox"])
    return evidence


def native_evidence(archive, page_no, source_page, dpi):
    if source_page is None:
        return []
    pages = archive.get("native_pdf_text", [])
    entry = next((p for p in pages if p.get("page") == page_no), None)
    if not entry:
        return []
    result = []
    for index, word in enumerate(entry.get("words", [])):
        displayed = pymupdf.Rect(word["bbox_pdf"]) * source_page.rotation_matrix
        box = [round(value * dpi / 72, 2) for value in displayed]
        result.append({"source": "native_pdf", "source_ref": f"page_{page_no}/word_{index}",
                       "text": word["text"], "bbox_pixel": box})
    return result


def make_blocks(lines, hierarchy, page_no):
    by_region = {}
    for line in lines:
        association = line["association"]
        key = association["primary_region_id"] if association else None
        by_region.setdefault(key if key else line["ocr_line_id"], []).append(line)
    blocks = []
    for line_group in by_region.values():
        ordered = sorted(line_group, key=lambda l: (l["bbox_pixel"][1], l["bbox_pixel"][0]))
        association = ordered[0]["association"]
        region_id = association["primary_region_id"] if association else None
        kind = hierarchy[region_id]["type"] if region_id else "unassigned"
        boxes = [line["bbox_pixel"] for line in ordered]
        block_regions = list(dict.fromkeys(
            [rid for line in ordered if line["association"]
             for rid in [*line["association"]["matched_region_ids"],
                         *line["association"]["ancestor_region_ids"]]]))
        blocks.append({"page": page_no, "block_type": kind,
                       "layout_region_ids": block_regions,
                       "text": "\n".join(line["text"] for line in ordered),
                       "ocr_line_ids": [line["ocr_line_id"] for line in ordered],
                       "confidence": round(sum(line["confidence"] for line in ordered) / len(ordered), 4),
                       "bbox_pixel": union(boxes),
                       "parent_cell_id": association["parent_cell_id"] if association else None,
                       "parent_table_id": association["parent_table_id"] if association else None,
                       "docling_refs": [], "native_pdf_refs": []})
    blocks.sort(key=lambda b: (b["bbox_pixel"][1], b["bbox_pixel"][0]))
    for index, block in enumerate(blocks, 1):
        block["block_id"] = f"block_{index:04d}"
    return blocks


def associate_page(layout, ocr_page, archive, source_page=None):
    started = time.perf_counter()
    page_no = layout["page"]
    hierarchy = region_hierarchy(layout["regions"])
    heights = [line["bbox_pixel"][3] - line["bbox_pixel"][1]
               for line in ocr_page["full_page_lines"] if area(line["bbox_pixel"]) > 0]
    typical_height = median(heights) if heights else None
    lines = [assign_line(line, layout["regions"], hierarchy,
                         f"p{page_no:03d}_ocr_{index:04d}", page_no, typical_height)
             for index, line in enumerate(ocr_page["full_page_lines"], 1)]
    for line in lines:
        association = line["association"]
        if association:
            for rid in association["matched_region_ids"]:
                hierarchy[rid]["ocr_line_ids"].append(line["ocr_line_id"])
    blocks = make_blocks(lines, hierarchy, page_no)
    docling = docling_evidence(archive, page_no, layout["width_px"], layout["height_px"])
    native = native_evidence(archive, page_no, source_page, layout["dpi"])
    for block in blocks:
        for evidence, key in ((docling, "docling_refs"), (native, "native_pdf_refs")):
            block[key] = [item["source_ref"] for item in evidence if
                          intersection(block["bbox_pixel"], item["bbox_pixel"]) >=
                          .5 * min(area(block["bbox_pixel"]), area(item["bbox_pixel"]))]
    assigned = sum(line["association"] is not None for line in lines)
    return {"page": page_no, "width_px": layout["width_px"], "height_px": layout["height_px"],
            "dpi": layout["dpi"], "page_rotation": layout["page_rotation"],
            "regions": list(hierarchy.values()), "ocr_lines": lines, "blocks": blocks,
            "source_evidence": {"docling": docling, "native_pdf": native},
            "statistics": {"ocr_lines": len(lines), "associated_lines": assigned,
                           "unassigned_lines": len(lines) - assigned,
                           "association_seconds": round(time.perf_counter() - started, 4)}}


def associate_archive(archive, layouts, source=None):
    started = time.perf_counter()
    ocr = archive["rapidocr_layers"]
    if len(layouts) != len(ocr["pages"]):
        raise ValueError("layout and OCR page counts differ")
    if source:
        digest = hashlib.sha256(Path(source).read_bytes()).hexdigest()
        doc = pymupdf.open(source)
        if doc.page_count != len(layouts):
            doc.close()
            raise ValueError("source and layout page counts differ")
    else:
        digest = layouts[0].get("source_sha256")
        doc = None
    try:
        pages = []
        for index, (layout, ocr_page) in enumerate(zip(layouts, ocr["pages"]), 1):
            if not ocr_page.get("full_page_ocr_enabled", True):
                raise ValueError(f"full-page OCR is disabled on page {index}")
            validate_layout_page(layout, index, ocr_page["width_px"], ocr_page["height_px"],
                                 ocr["dpi"], doc[index - 1].rotation if doc else layout["page_rotation"],
                                 digest)
            pages.append(associate_page(layout, ocr_page, archive, doc[index - 1] if doc else None))
    finally:
        if doc:
            doc.close()
    return {"schema": SCHEMA, "source_sha256": digest,
            "coordinate_space": "rendered_display_pixels", "dpi": ocr["dpi"],
            "pages": pages, "statistics": {"association_seconds": round(time.perf_counter() - started, 4),
                "ocr_lines": sum(p["statistics"]["ocr_lines"] for p in pages),
                "associated_lines": sum(p["statistics"]["associated_lines"] for p in pages),
                "unassigned_lines": sum(p["statistics"]["unassigned_lines"] for p in pages)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ocr", required=True, type=Path, help="Enhanced JSON with full-page RapidOCR")
    parser.add_argument("--layout", required=True, type=Path, help="Layout sidecar or sidecar directory")
    parser.add_argument("--source", type=Path, help="Original source for hash, rotation and native PDF words")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    archive = json.loads(args.ocr.read_text(encoding="utf-8"))
    result = associate_archive(archive, load_layout_pages(args.layout), args.source)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Associated {result['statistics']['associated_lines']}/{result['statistics']['ocr_lines']} "
          f"OCR lines in {result['statistics']['association_seconds']:.4f}s; saved {args.output}")


if __name__ == "__main__":
    main()
