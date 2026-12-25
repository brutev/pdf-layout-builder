import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pymupdf

from app import Handler
from draw_layers import process_page
from enhance_rapidocr import enhance, ocr_lines, process_layout_groups, render_layout_pages
from layout_roi import clip_box, load_layout_pages, prepare_groups, validate_layout_page


SOURCE_HASH = "a" * 64


def region(region_id, kind, box):
    return {"id": region_id, "type": kind, "bbox_pixel": box}


def layout(regions, width=200, height=120, page=1, dpi=200, rotation=0,
           source_sha256=SOURCE_HASH):
    return {"page": page, "width_px": width, "height_px": height,
            "dpi": dpi, "page_rotation": rotation,
            "source_sha256": source_sha256, "regions": regions}


class FakeOCR:
    def __call__(self, image):
        height, width = image.shape[:2]
        return SimpleNamespace(txts=["Sample text"], scores=[.97],
                               boxes=[[[2, 2], [width - 2, 2],
                                       [width - 2, height - 2], [2, height - 2]]])


class LayoutROITests(unittest.TestCase):
    def test_bounding_box_clipping(self):
        self.assertEqual(clip_box([-3.5, 2.2, 14.2, 25.9], 20, 20, pad=2),
                         [0, 0, 17, 20])
        self.assertIsNone(clip_box([30, 30, 40, 40], 20, 20))

    def test_crop_dimensions_and_small_region(self):
        page = layout([region("1-1", "text", [10, 10, 14, 13])])
        result = process_layout_groups(FakeOCR(), np.zeros((120, 200, 3), np.uint8), page)
        group = result["groups"][0]
        self.assertEqual(group["crop_dimensions"], [10, 9])
        self.assertEqual(group["ocr_status"], "skipped_small")
        self.assertEqual(result["statistics"]["crops_sent"], 0)
        self.assertEqual(result["statistics"]["invalid_crops"], 0)
        self.assertEqual(result["statistics"]["skipped_small_crops"], 1)

    def test_short_crop_is_skipped_even_when_box_is_valid(self):
        page = layout([region("1-1", "text", [10, 10, 40, 25])])
        result = process_layout_groups(FakeOCR(), np.zeros((120, 200, 3), np.uint8), page)
        self.assertEqual(result["groups"][0]["ocr_status"], "skipped_small")
        self.assertEqual(result["statistics"]["minimum_crop_dimensions"], [48, 12])

    def test_layout_metadata_and_dpi_mismatch(self):
        page = layout([region("1-1", "text", [5, 5, 35, 15])])
        validate_layout_page(page, 1, 200, 120, 200, 0, SOURCE_HASH)
        for values in [(1, 199, 120, 200, 0, SOURCE_HASH),
                       (1, 200, 120, 300, 0, SOURCE_HASH),
                       (1, 200, 120, 200, 90, SOURCE_HASH),
                       (1, 200, 120, 200, 0, "b" * 64)]:
            with self.assertRaisesRegex(ValueError, "metadata mismatch"):
                validate_layout_page(page, *values)

    def test_detector_pixel_boxes_match_rotated_render(self):
        pdf = pymupdf.open()
        page = pdf.new_page(width=72, height=144)
        page.insert_text((10, 30), "POLICY")
        page.set_rotation(90)
        layer = pdf.add_ocg("Layout ROIs")
        mode, regions, dimensions = process_page(page, layer, 200, 400, None)
        self.assertEqual(mode, "digital")
        self.assertEqual(dimensions, (400, 200))
        self.assertTrue(regions)
        for item in regions:
            x0, y0, x1, y1 = item["bbox_pixel"]
            self.assertTrue(0 <= x0 < x1 <= 400 and 0 <= y0 < y1 <= 200)
        pdf.close()

    def test_two_x_ocr_coordinates_map_to_page(self):
        fake = SimpleNamespace(txts=["Policy number"], scores=[.91],
                               boxes=[[[4, 6], [44, 6], [44, 26], [4, 26]]])
        lines = ocr_lines(lambda _: fake, np.zeros((40, 60, 3), np.uint8),
                          offset=(100, 200), scale=2)
        self.assertEqual(lines[0]["bbox_pixel"], [102, 203, 122, 213])

    def test_horizontal_grouping_preserves_columns_and_ids(self):
        page = layout([region("1-1", "text", [5, 10, 25, 18]),
                       region("1-2", "text", [29, 10, 60, 18]),
                       region("1-3", "text", [120, 10, 165, 18]),
                       region("1-4", "text", [5, 40, 45, 48])])
        groups, _, _ = prepare_groups(page)
        self.assertEqual(len(groups), 3)
        self.assertEqual(groups[0]["raw_region_ids"], ["1-1", "1-2"])
        self.assertEqual(groups[1]["raw_region_ids"], ["1-3"])
        self.assertEqual({rid for group in groups for rid in group["raw_region_ids"]},
                         {"1-1", "1-2", "1-3", "1-4"})

    def test_adjacent_lines_merge_within_a_column(self):
        page = layout([region("1-1", "text", [10, 10, 65, 20]),
                       region("1-2", "text", [12, 23, 70, 33]),
                       region("1-3", "text", [120, 23, 180, 33])])
        groups, _, _ = prepare_groups(page)
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0]["raw_region_ids"], ["1-1", "1-2"])
        self.assertEqual(groups[1]["raw_region_ids"], ["1-3"])

    def test_table_and_cell_relationships_avoid_whole_table_duplicate(self):
        page = layout([region("1-1", "table", [10, 30, 190, 100]),
                       region("1-2", "cell", [12, 32, 98, 98]),
                       region("1-3", "cell", [100, 32, 188, 98]),
                       region("1-4", "text", [20, 40, 80, 50]),
                       region("1-5", "text", [110, 40, 170, 50])])
        groups, tables, skipped = prepare_groups(page)
        self.assertEqual([g["region_type"] for g in groups], ["cell", "cell"])
        self.assertEqual(tables[0]["ocr_mode"], "cells")
        self.assertEqual(tables[0]["cell_region_ids"], ["1-2", "1-3"])
        self.assertEqual({rid for g in groups for rid in g["raw_region_ids"]},
                         {"1-2", "1-3", "1-4", "1-5"})
        self.assertEqual(skipped[0]["region_id"], "1-1")

    def test_whole_table_contains_raw_region_ids_once(self):
        page = layout([region("1-1", "table", [10, 30, 190, 100]),
                       region("1-2", "cell", [12, 32, 20, 37]),
                       region("1-3", "text", [25, 42, 80, 50])])
        groups, tables, _ = prepare_groups(page)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["raw_region_ids"], ["1-1", "1-2", "1-3"])
        self.assertEqual(tables[0]["ocr_mode"], "whole_table")

    def test_nested_table_is_not_ocrd_twice(self):
        page = layout([region("1-1", "table", [10, 10, 190, 110]),
                       region("1-2", "table", [20, 20, 180, 100]),
                       region("1-3", "text", [35, 35, 90, 45])])
        groups, tables, _ = prepare_groups(page)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["raw_region_ids"], ["1-1", "1-2", "1-3"])
        self.assertEqual(tables[0]["nested_table_region_ids"], ["1-2"])

    def test_overlapping_cells_do_not_create_duplicate_crops(self):
        page = layout([region("1-1", "table", [10, 20, 190, 110]),
                       region("1-2", "cell", [12, 22, 98, 108]),
                       region("1-3", "cell", [13, 23, 97, 107]),
                       region("1-4", "cell", [100, 22, 188, 108])])
        groups, tables, skipped = prepare_groups(page)
        self.assertEqual(len(groups), 2)
        self.assertEqual(tables[0]["ocr_mode"], "cells")
        self.assertIn("overlapping_cell", [item["reason"] for item in skipped])

    def test_multi_page_loading_and_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf_path = root / "source.pdf"
            pdf = pymupdf.open()
            pdf.new_page(width=72, height=144)
            second = pdf.new_page(width=72, height=144)
            second.set_rotation(90)
            pdf.save(pdf_path)
            pdf.close()
            digest = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
            rendered = list(render_layout_pages(pdf_path, 200))
            self.assertEqual(len(rendered), 2)
            for number, (image, rotation) in enumerate(rendered, 1):
                height, width = image.shape[:2]
                sidecar = layout([], width, height, page=number,
                                 rotation=rotation, source_sha256=digest)
                (root / f"layout.page-{number:03d}.json").write_text(json.dumps(sidecar))
            pages = load_layout_pages(root / "layout.page-001.json")
            self.assertEqual(len(pages), 2)
            self.assertEqual([p["page_rotation"] for p in pages], [0, 90])
            for number, (image, rotation) in enumerate(rendered, 1):
                height, width = image.shape[:2]
                validate_layout_page(pages[number - 1], number, width, height,
                                     200, rotation, digest)

    def test_json_output_integrity_and_page_coordinates(self):
        page = layout([region("1-1", "text", [20, 20, 90, 35])])
        result = process_layout_groups(FakeOCR(), np.zeros((120, 200, 3), np.uint8), page)
        serialized = json.loads(json.dumps(result))
        group = serialized["groups"][0]
        self.assertEqual(group["page"], 1)
        self.assertEqual(group["raw_region_ids"], ["1-1"])
        self.assertEqual(group["ocr_status"], "success")
        self.assertEqual(serialized["statistics"]["crops_sent"], 1)
        x0, y0, x1, y1 = group["ocr_lines"][0]["bbox_pixel"]
        self.assertTrue(0 <= x0 < x1 <= 200 and 0 <= y0 < y1 <= 120)

    def test_low_confidence_group_is_distinct_from_empty(self):
        class WeakOCR(FakeOCR):
            def __call__(self, image):
                value = super().__call__(image)
                value.scores = [.61]
                return value

        page = layout([region("1-1", "text", [20, 20, 90, 35])])
        result = process_layout_groups(WeakOCR(), np.zeros((120, 200, 3), np.uint8), page)
        self.assertEqual(result["groups"][0]["ocr_status"], "low_confidence")
        self.assertEqual(result["statistics"]["low_confidence_groups"], 1)
        self.assertEqual(result["statistics"]["empty_ocr_crops"], 0)

    def test_multi_page_archive_keeps_baseline_keys_and_writes_roi_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf_path = root / "source.pdf"
            pdf = pymupdf.open()
            pdf.new_page(width=72, height=144)
            pdf.new_page(width=72, height=144)
            pdf.save(pdf_path)
            pdf.close()
            digest = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
            rendered = list(render_layout_pages(pdf_path, 200))
            for number, (image, rotation) in enumerate(rendered, 1):
                height, width = image.shape[:2]
                sidecar = layout([region(f"{number}-1", "text", [10, 10, 80, 30])],
                                 width, height, page=number, rotation=rotation,
                                 source_sha256=digest)
                (root / f"layout.page-{number:03d}.json").write_text(json.dumps(sidecar))
            baseline = root / "docling.json"
            baseline.write_text(json.dumps({"document": {
                "texts": [], "tables": [], "pages": {"1": {"size": {"width": 72, "height": 144}},
                                                 "2": {"size": {"width": 72, "height": 144}}}}}))

            class FakeEngine(FakeOCR):
                def __init__(self, params):
                    pass

            output = root / "enhanced.json"
            roi_output = root / "roi.json"
            crop_dir = root / "crops"
            with patch("enhance_rapidocr.RapidOCR", FakeEngine):
                enhance(pdf_path, baseline, output, 200, "torch", [(1, [1, 1, 40, 20])], False,
                        root / "layout.page-001.json", crop_dir, False, roi_output)
            archive = json.loads(output.read_text())
            roi = json.loads(roi_output.read_text())
            self.assertEqual(len(archive["rapidocr_layers"]["pages"]), 2)
            self.assertEqual(archive["rapidocr_layers"]["pages"][0]["full_page_lines"], [])
            self.assertIn("custom", [r["kind"] for r in archive["rapidocr_layers"]["pages"][0]["regions"]])
            self.assertEqual(archive["layout_roi_ocr"], roi)
            self.assertEqual([p["page"] for p in roi["pages"]], [1, 2])
            self.assertEqual(roi["pages"][1]["groups"][0]["raw_region_ids"], ["2-1"])
            self.assertTrue((crop_dir / "index.html").is_file())
            self.assertTrue((crop_dir / roi["pages"][0]["groups"][0]["crop_file"]).is_file())
            normal_output = root / "normal-enhanced.json"
            with patch("enhance_rapidocr.RapidOCR", FakeEngine):
                enhance(pdf_path, baseline, normal_output, 200, "torch", [], False,
                        root / "layout.page-001.json", None, True, None, False)
            normal = json.loads(normal_output.read_text())
            self.assertNotIn("layout_roi_ocr", normal)
            self.assertEqual(len(normal["rapidocr_layers"]["pages"]), 2)
            self.assertTrue(normal["rapidocr_layers"]["pages"][0]["full_page_lines"])

    def test_review_route_exposes_only_named_crop_files(self):
        handler = Handler.__new__(Handler)
        served = []
        handler.serve_file = lambda path: served.append(path)
        handler.send_error = lambda status: served.append(status)
        handler.path = "/reviews/123456abcdef/roi-crops/page-001.group_0001.png"
        handler.do_GET()
        self.assertTrue(str(served[0]).endswith("roi-crops/page-001.group_0001.png"))
        served.clear()
        handler.path = "/reviews/123456abcdef/roi-crops/secret.txt"
        handler.do_GET()
        self.assertEqual(served, [404])


if __name__ == "__main__":
    unittest.main()
