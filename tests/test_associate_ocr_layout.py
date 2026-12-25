import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import pymupdf

from associate_ocr_layout import (assign_line, associate_archive, associate_page,
                                  docling_evidence, native_evidence, region_hierarchy)


def region(region_id, kind, box):
    return {"id": region_id, "type": kind, "bbox_pixel": box}


def layout(regions, page=1, width=200, height=120, rotation=0, digest="a" * 64):
    return {"page": page, "regions": regions, "width_px": width, "height_px": height,
            "dpi": 200, "page_rotation": rotation, "source_sha256": digest}


def ocr_line(text, box, confidence=.9):
    return {"text": text, "bbox_pixel": box, "confidence": confidence}


def archive(pages):
    return {"rapidocr_layers": {"dpi": 200, "pages": pages},
            "document": {"texts": [], "pages": {}}, "native_pdf_text": []}


class AssociationTests(unittest.TestCase):
    def test_exact_containment_and_original_provenance(self):
        regions = [region("1-1", "text", [10, 10, 100, 30])]
        result = associate_page(layout(regions), {"full_page_lines": [ocr_line("Policy No", [15, 12, 90, 28])]}, archive([]))
        line = result["ocr_lines"][0]
        self.assertEqual(line["association"]["primary_region_id"], "1-1")
        self.assertEqual(line["association"]["method"], "center_and_overlap")
        self.assertEqual(line["text"], "Policy No")
        self.assertEqual(line["confidence"], .9)
        self.assertEqual(line["bbox_pixel"], [15, 12, 90, 28])
        self.assertEqual(result["blocks"][0]["ocr_line_ids"], [line["ocr_line_id"]])

    def test_partial_overlap_has_candidate_and_match(self):
        regions = [region("1-1", "text", [20, 10, 80, 30])]
        line = assign_line(ocr_line("Partial", [0, 10, 35, 30]), regions,
                           region_hierarchy(regions), "p001_ocr_0001", 1)
        self.assertEqual(line["association"]["primary_region_id"], "1-1")
        self.assertEqual(line["association"]["method"], "overlap")

    def test_nested_table_cell_and_text_hierarchy(self):
        regions = [region("1-1", "table", [0, 0, 190, 100]),
                   region("1-2", "cell", [5, 10, 90, 50]),
                   region("1-3", "text", [10, 18, 80, 30])]
        result = associate_page(layout(regions), {"full_page_lines": [ocr_line("Name", [10, 18, 80, 30])]}, archive([]))
        line = result["ocr_lines"][0]
        self.assertEqual(line["association"]["primary_region_id"], "1-3")
        self.assertEqual(line["association"]["ancestor_region_ids"], ["1-2", "1-1"])
        self.assertEqual(result["blocks"][0]["layout_region_ids"], ["1-3", "1-2", "1-1"])

    def test_overlapping_text_keeps_multiple_candidates_but_one_assignment(self):
        regions = [region("1-1", "text", [10, 10, 100, 30]),
                   region("1-2", "text", [12, 11, 98, 29])]
        page = associate_page(layout(regions), {"full_page_lines": [ocr_line("Invoice", [15, 12, 90, 28])]}, archive([]))
        self.assertEqual(len(page["ocr_lines"][0]["candidates"]), 2)
        self.assertEqual(len({line_id for r in page["regions"] for line_id in r["ocr_line_ids"]}), 1)
        self.assertEqual(sum(len(b["ocr_line_ids"]) for b in page["blocks"]), 1)

    def test_line_crossing_two_ruled_columns_is_unassigned(self):
        regions = [region("1-1", "cell", [0, 0, 80, 50]),
                   region("1-2", "cell", [120, 0, 200, 50])]
        line = assign_line(ocr_line("left right", [10, 10, 190, 30]), regions,
                           region_hierarchy(regions), "p001_ocr_0001", 1)
        self.assertIsNone(line["association"])
        self.assertEqual(line["unassigned_reason"], "column_crossing")

    def test_tall_mixed_overlay_preserves_candidates_without_forcing_match(self):
        regions = [region("1-1", "cell", [20, 20, 170, 60]),
                   region("1-2", "text", [25, 25, 65, 55]),
                   region("1-3", "text", [90, 25, 145, 55])]
        line = assign_line(ocr_line("watermark and form text", [0, 0, 190, 80]),
                           regions, region_hierarchy(regions), "p001_ocr_0001", 1, 20)
        self.assertIsNone(line["association"])
        self.assertEqual(line["unassigned_reason"], "mixed_overlay_or_merged_line")
        self.assertGreaterEqual(len(line["candidates"]), 3)

    def test_no_match_and_low_confidence_remain_unassigned(self):
        regions = [region("1-1", "text", [10, 10, 100, 30])]
        hierarchy = region_hierarchy(regions)
        far = assign_line(ocr_line("far", [120, 60, 160, 80]), regions, hierarchy, "a", 1)
        weak = assign_line(ocr_line("weak", [15, 12, 90, 28], .2), regions, hierarchy, "b", 1)
        self.assertEqual(far["unassigned_reason"], "no_spatial_candidate")
        self.assertEqual(weak["unassigned_reason"], "low_ocr_confidence")

    def test_docling_text_and_table_cell_coordinates(self):
        data = {"document": {"pages": {"1": {"size": {"width": 100, "height": 50}}},
                             "texts": [{"self_ref": "#/texts/0", "text": "Top",
                                        "prov": [{"page_no": 1, "bbox": {"l": 10, "r": 30,
                                           "t": 45, "b": 40, "coord_origin": "BOTTOMLEFT"}}]}],
                             "tables": [{"prov": [{"page_no": 1}], "data": {"table_cells": [
                                 {"text": "Cell", "bbox": {"l": 40, "r": 60, "t": 20,
                                                              "b": 30, "coord_origin": "TOPLEFT"}}]}}]}}
        evidence = docling_evidence(data, 1, 200, 100)
        self.assertEqual(evidence[0]["bbox_pixel"], [20, 10, 60, 20])
        self.assertEqual(evidence[1]["bbox_pixel"], [80, 40, 120, 60])
        self.assertEqual(evidence[1]["source_ref"], "#/tables/0/data/table_cells/0")

    def test_native_pdf_words_map_through_page_rotation(self):
        pdf = pymupdf.open()
        page = pdf.new_page(width=72, height=144)
        page.set_rotation(90)
        data = {"native_pdf_text": [{"page": 1, "words": [
            {"text": "WORD", "bbox_pdf": [10, 20, 30, 30]}]}]}
        evidence = native_evidence(data, 1, page, 72)
        expected = list(pymupdf.Rect(10, 20, 30, 30) * page.rotation_matrix)
        self.assertEqual(evidence[0]["bbox_pixel"], expected)
        pdf.close()

    def test_multi_page_rotation_and_source_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.pdf"
            pdf = pymupdf.open()
            pdf.new_page(width=72, height=144)
            second = pdf.new_page(width=72, height=144)
            second.set_rotation(90)
            pdf.save(source)
            pdf.close()
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            pages = [layout([region("1-1", "text", [10, 10, 100, 30])],
                            width=200, height=400, digest=digest),
                     layout([region("2-1", "text", [10, 10, 100, 30])],
                            page=2, width=400, height=200, rotation=90, digest=digest)]
            data = archive([{"page": 1, "width_px": 200, "height_px": 400,
                             "full_page_ocr_enabled": True,
                             "full_page_lines": [ocr_line("one", [15, 12, 90, 28])]},
                            {"page": 2, "width_px": 400, "height_px": 200,
                             "full_page_ocr_enabled": True,
                             "full_page_lines": [ocr_line("two", [15, 12, 90, 28])]}])
            result = associate_archive(data, pages, source)
            self.assertEqual(result["statistics"]["associated_lines"], 2)
            self.assertEqual(result["pages"][1]["page_rotation"], 90)
            self.assertNotEqual(result["pages"][0]["ocr_lines"][0]["ocr_line_id"],
                                result["pages"][1]["ocr_lines"][0]["ocr_line_id"])
            pages[1]["page_rotation"] = 0
            with self.assertRaisesRegex(ValueError, "metadata mismatch"):
                associate_archive(data, pages, source)


if __name__ == "__main__":
    unittest.main()
