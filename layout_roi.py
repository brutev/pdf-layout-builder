"""Validate layout sidecars and group detector regions for crop OCR."""

import json
import math
import re
from pathlib import Path
from statistics import median


SIDECAR_NAME = re.compile(r"^(?P<stem>.+)\.page-(?P<page>\d+)\.json$")


def load_layout_pages(path):
    """Load one sidecar and its siblings, or one unambiguous sidecar directory."""
    path = Path(path)
    if path.is_dir():
        paths = sorted(p for p in path.iterdir() if SIDECAR_NAME.fullmatch(p.name))
        stems = {SIDECAR_NAME.fullmatch(p.name).group("stem") for p in paths}
        if len(stems) != 1:
            raise ValueError("layout directory must contain exactly one sidecar series")
    elif path.is_file():
        match = SIDECAR_NAME.fullmatch(path.name)
        if not match:
            raise ValueError("layout file must be named <stem>.page-001.json")
        paths = sorted(path.parent.glob(f"{match.group('stem')}.page-*.json"))
    else:
        raise ValueError(f"layout sidecar does not exist: {path}")
    pages = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    numbers = [page.get("page") for page in pages]
    if numbers != list(range(1, len(pages) + 1)):
        raise ValueError(f"layout pages must be contiguous from 1, found {numbers}")
    return pages


def validate_layout_page(layout, page_no, width, height, dpi, rotation, source_sha256):
    expected = (page_no, width, height, dpi, rotation, source_sha256)
    actual = tuple(layout.get(key) for key in
                   ("page", "width_px", "height_px", "dpi", "page_rotation", "source_sha256"))
    if actual != expected:
        raise ValueError(
            f"layout page {page_no} metadata mismatch: expected {expected}, found {actual}. "
            "Regenerate sidecars with draw_layers.py using the same input and DPI."
        )
    ids = [r.get("id") for r in layout.get("regions", [])]
    if len(ids) != len(set(ids)) or any(not value for value in ids):
        raise ValueError(f"layout page {page_no} has missing or duplicate region IDs")
    for region in layout.get("regions", []):
        box = region.get("bbox_pixel")
        if not isinstance(box, list) or len(box) != 4 or not all(
            isinstance(v, (int, float)) and math.isfinite(v) for v in box
        ):
            raise ValueError(f"invalid pixel box for region {region['id']}")
        x0, y0, x1, y1 = box
        if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
            raise ValueError(f"out-of-page pixel box for region {region['id']}: {box}")


def clip_box(box, width, height, pad=0):
    """Return an integer crop box, clipped to the actual rendered image."""
    if len(box) != 4 or not all(math.isfinite(v) for v in box):
        return None
    x0 = max(0, math.floor(box[0] - pad))
    y0 = max(0, math.floor(box[1] - pad))
    x1 = min(width, math.ceil(box[2] + pad))
    y1 = min(height, math.ceil(box[3] + pad))
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1, y1]


def contains_center(outer, inner):
    cx = (inner[0] + inner[2]) / 2
    cy = (inner[1] + inner[3]) / 2
    return outer[0] <= cx <= outer[2] and outer[1] <= cy <= outer[3]


def area(box):
    return (box[2] - box[0]) * (box[3] - box[1])


def intersection_area(a, b):
    return max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(
        0, min(a[3], b[3]) - max(a[1], b[1]))


def union_box(regions):
    boxes = [r["bbox_pixel"] for r in regions]
    return [min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes)]


def text_lines(regions, dpi):
    """Group nearby fragments on the same row, then split at column-sized gaps."""
    if not regions:
        return []
    heights = [r["bbox_pixel"][3] - r["bbox_pixel"][1] for r in regions]
    typical = median(heights)
    rows = []
    for region in sorted(regions, key=lambda r: ((r["bbox_pixel"][1] + r["bbox_pixel"][3]) / 2,
                                                  r["bbox_pixel"][0])):
        box = region["bbox_pixel"]
        cy = (box[1] + box[3]) / 2
        h = box[3] - box[1]
        if h > typical * 2.5:
            rows.append({"center": cy, "height": h, "regions": [region], "standalone": True})
            continue
        possible = [row for row in rows if not row.get("standalone") and
                    abs(cy - row["center"]) <= max(3 * dpi / 200, .55 * max(h, row["height"])) and
                    max(0, min(box[3], max(r["bbox_pixel"][3] for r in row["regions"])) -
                        max(box[1], min(r["bbox_pixel"][1] for r in row["regions"]))) >= .3 * min(h, row["height"])]
        if possible:
            row = min(possible, key=lambda item: abs(cy - item["center"]))
            row["regions"].append(region)
            centers = [(r["bbox_pixel"][1] + r["bbox_pixel"][3]) / 2 for r in row["regions"]]
            row["center"] = median(centers)
            row["height"] = median(r["bbox_pixel"][3] - r["bbox_pixel"][1] for r in row["regions"])
        else:
            rows.append({"center": cy, "height": h, "regions": [region]})
    groups = []
    for row in rows:
        ordered = sorted(row["regions"], key=lambda r: r["bbox_pixel"][0])
        if row.get("standalone"):
            groups.append(ordered)
            continue
        gap_limit = max(18 * dpi / 200, 3 * row["height"])
        current = [ordered[0]]
        for region in ordered[1:]:
            gap = region["bbox_pixel"][0] - max(r["bbox_pixel"][2] for r in current)
            if gap > gap_limit:
                groups.append(current)
                current = []
            current.append(region)
        groups.append(current)
    return sorted(groups, key=lambda group: (union_box(group)[1], union_box(group)[0]))


def text_blocks(regions, dpi):
    """Join adjacent lines in one column so tiny fragments gain OCR context."""
    lines = text_lines(regions, dpi)
    blocks = []
    for line in lines:
        box = union_box(line)
        line_height = box[3] - box[1]
        candidates = []
        for block in blocks:
            previous = union_box(block["lines"][-1])
            total = union_box([r for segment in block["lines"] for r in segment])
            gap = box[1] - previous[3]
            overlap = max(0, min(box[2], previous[2]) - max(box[0], previous[0]))
            smaller_width = min(box[2] - box[0], previous[2] - previous[0])
            previous_height = previous[3] - previous[1]
            if (0 <= gap <= max(8 * dpi / 200, .8 * min(line_height, previous_height)) and
                    overlap >= .55 * smaller_width and
                    max(line_height, previous_height) <= 2.2 * min(line_height, previous_height) and
                    box[3] - total[1] <= 75 * dpi / 200 and len(block["lines"]) < 3):
                candidates.append((overlap / smaller_width, block))
        if candidates:
            max(candidates, key=lambda candidate: candidate[0])[1]["lines"].append(line)
        else:
            blocks.append({"lines": [line]})
    return [[r for segment in block["lines"] for r in segment] for block in blocks]


def prepare_groups(layout):
    """Build nonoverlapping OCR groups and table/cell provenance."""
    regions = layout["regions"]
    width, height, dpi = layout["width_px"], layout["height_px"], layout["dpi"]
    detected_tables = [r for r in regions if r["type"] == "table"]
    cells = [r for r in regions if r["type"] == "cell"]
    texts = [r for r in regions if r["type"] == "text"]
    skipped = [{"region_id": r["id"], "reason": "drawing_not_ocr"}
               for r in regions if r["type"] == "drawing"]
    grouped = []
    relationships = []
    used_text = set()
    used_cells = set()
    tables = []
    nested_tables = {}
    for table in sorted(detected_tables, key=lambda r: area(r["bbox_pixel"]), reverse=True):
        parent = next((outer for outer in tables if
                       intersection_area(outer["bbox_pixel"], table["bbox_pixel"]) >=
                       .9 * area(table["bbox_pixel"])), None)
        if parent:
            nested_tables.setdefault(parent["id"], []).append(table)
        else:
            tables.append(table)

    def group(region_type, members, box, parent_table_id=None):
        crop = clip_box(box, width, height, pad=3 * dpi / 200)
        if crop is None:
            return
        grouped.append({"region_id": members[0]["id"], "region_type": region_type,
                        "raw_region_ids": [r["id"] for r in members],
                        "raw_regions": [
                            {key: r[key] for key in
                             ("id", "type", "bbox_pixel", "bbox_pdf", "bbox_normalized")
                             if key in r}
                            for r in members],
                        "bbox_pixel": crop, "parent_table_id": parent_table_id})

    for table in tables:
        table_cells = [r for r in cells if r["id"] not in used_cells and
                       contains_center(table["bbox_pixel"], r["bbox_pixel"])]
        table_text = [r for r in texts if r["id"] not in used_text and
                      contains_center(table["bbox_pixel"], r["bbox_pixel"])]
        eligible = [r for r in table_cells if
                  r["bbox_pixel"][2] - r["bbox_pixel"][0] >= 28 * dpi / 200 and
                  r["bbox_pixel"][3] - r["bbox_pixel"][1] >= 12 * dpi / 200]
        usable = []
        for cell in sorted(eligible, key=lambda r: area(r["bbox_pixel"]), reverse=True):
            if any(intersection_area(cell["bbox_pixel"], kept["bbox_pixel"]) >=
                   .7 * min(area(cell["bbox_pixel"]), area(kept["bbox_pixel"]))
                   for kept in usable):
                skipped.append({"region_id": cell["id"], "reason": "overlapping_cell"})
            else:
                usable.append(cell)
        use_cells = len(usable) >= 2 and sum(area(r["bbox_pixel"]) for r in usable) >= .15 * area(table["bbox_pixel"])
        relationship = {"table_region_id": table["id"],
                        "cell_region_ids": [r["id"] for r in table_cells],
                        "nested_table_region_ids": [r["id"] for r in nested_tables.get(table["id"], [])],
                        "ocr_mode": "cells" if use_cells else "whole_table"}
        relationships.append(relationship)
        used_cells.update(r["id"] for r in table_cells)
        if use_cells:
            for cell in usable:
                child_text = [r for r in table_text if r["id"] not in used_text and
                              contains_center(cell["bbox_pixel"], r["bbox_pixel"])]
                used_text.update(r["id"] for r in child_text)
                group("cell", [cell, *child_text], cell["bbox_pixel"], table["id"])
            residual = [r for r in table_text if r["id"] not in used_text]
            for line in text_blocks(residual, dpi):
                used_text.update(r["id"] for r in line)
                group("text", line, union_box(line), table["id"])
            skipped.extend({"region_id": r["id"], "reason": "cell_too_small"}
                           for r in table_cells if r not in usable and r not in eligible)
            skipped.append({"region_id": table["id"], "reason": "table_represented_by_cells"})
            skipped.extend({"region_id": r["id"], "reason": "nested_table_represented_by_cells"}
                           for r in nested_tables.get(table["id"], []))
        else:
            used_text.update(r["id"] for r in table_text)
            group("table", [table, *nested_tables.get(table["id"], []),
                            *table_cells, *table_text], table["bbox_pixel"])

    for cell in cells:
        if cell["id"] in used_cells:
            continue
        used_cells.add(cell["id"])
        child_text = [r for r in texts if r["id"] not in used_text and
                      contains_center(cell["bbox_pixel"], r["bbox_pixel"])]
        if area(cell["bbox_pixel"]) < (28 * 12) * (dpi / 200) ** 2:
            skipped.append({"region_id": cell["id"], "reason": "cell_too_small"})
            continue
        used_text.update(r["id"] for r in child_text)
        group("cell", [cell, *child_text], cell["bbox_pixel"])

    for line in text_blocks([r for r in texts if r["id"] not in used_text], dpi):
        group("text", line, union_box(line))

    grouped.sort(key=lambda item: (item["bbox_pixel"][1], item["bbox_pixel"][0]))
    for index, item in enumerate(grouped, 1):
        item["group_id"] = f"group_{index:04d}"
    return grouped, relationships, skipped
