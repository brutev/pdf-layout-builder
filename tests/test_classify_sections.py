"""Section decisions operate on reconstructed blocks and preserve their evidence."""

import unittest
from pathlib import Path

from classify_sections import classify_archive, classify_page, run_model


CONFIG = Path(__file__).resolve().parents[1] / "insurance_policy_questions.yaml"


def block(number, text, y=0, confidence=.95, table=None, kind="text"):
    return {"page": 1, "block_id": f"block_{number:04d}", "block_type": kind,
            "layout_region_ids": [f"1-{number}"], "ocr_line_ids": [f"p001_ocr_{number:04d}"],
            "text": text, "confidence": confidence, "bbox_pixel": [10, y, 250, y + 20],
            "parent_table_id": table, "parent_cell_id": None, "docling_refs": [], "native_pdf_refs": []}


def page(blocks, number=1):
    return {"page": number, "width_px": 500, "height_px": 800, "blocks": blocks,
            "regions": [], "source_evidence": {"docling": [], "native_pdf": []}}


class SectionTests(unittest.TestCase):
    def decide(self, blocks):
        return classify_page(page(blocks))[0]

    def test_configured_section_assignments(self):
        labels = ["IRDAI Registration Number", "Policy Number: ABC", "Insured Name",
                  "Engine Number", "Net Premium", "Nominee Relationship"]
        got = self.decide([block(i, text, i * 40) for i, text in enumerate(labels, 1)])
        self.assertEqual([b["section_classification"]["primary_section"] for b in got],
                         ["Insurer", "Policy", "Insured", "Vehicle", "Premium / IDV", "Nominee"])

    def test_ambiguous_unknown_short_low_confidence_and_watermark(self):
        got = self.decide([block(1, "Policy Number Vehicle Registration"), block(2, "random reference", 40),
                           block(3, "AB", 80), block(4, "Engine Number", 120, .2),
                           block(5, "Wondershare PDFelement", 160)])
        self.assertEqual([b["section_classification"]["status"] for b in got],
                         ["ambiguous", "unknown", "unknown", "unknown", "unknown"])

    def test_table_inheritance_and_provenance(self):
        got = self.decide([block(1, "SCHEDULE OF PREMIUM", 0, table="1-table", kind="cell"),
                           block(2, "1234.00", 200, table="1-table", kind="cell")])
        self.assertEqual(got[1]["section_classification"]["primary_section"], "Premium / IDV")
        self.assertEqual(got[1]["section_classification"]["classification_method"], "table_heading_inheritance")
        self.assertEqual(got[1]["evidence"]["ocr_line_ids"], ["p001_ocr_0002"])
        self.assertEqual(got[1]["evidence"]["parent_table_id"], "1-table")
        self.assertEqual(got[1]["text"], "1234.00")

    def test_multi_page_and_missing_sections(self):
        archive = {"schema": "association-test", "pages": [page([block(1, "Policy No")]),
                    page([block(2, "Engine Number")], 2)]}
        result = classify_archive(archive, CONFIG, model_status="unavailable")
        self.assertEqual(len(result["pages"]), 2)
        self.assertEqual(result["model"]["status"], "unavailable")
        self.assertEqual(result["pages"][1]["blocks"][0]["section_classification"]["primary_section"], "Vehicle")
        self.assertEqual(len(result["sections"]), 6)

    def test_model_interface_preserves_relative_scores(self):
        class FakeClassifier:
            def __call__(self, text, candidate_labels, **kwargs):
                return {"labels": list(reversed(candidate_labels)),
                        "scores": [i / 10 for i in reversed(range(len(candidate_labels)))]}
        result = run_model(FakeClassifier(), "policy context", ["Policy", "Vehicle"])
        self.assertEqual(result, {"Policy": 0.0, "Vehicle": 0.1})

    def test_semantic_model_can_classify_unlabeled_block(self):
        class FakeClassifier:
            def __call__(self, text, candidate_labels, **kwargs):
                return {"labels": candidate_labels,
                        "scores": [.96 if "nominee" in label else .1 for label in candidate_labels]}
        got, calls, _ = classify_page(page([block(1, "Person receiving the benefit")]), FakeClassifier())
        self.assertEqual(calls, 1)
        decision = got[0]["section_classification"]
        self.assertEqual(decision["primary_section"], "Nominee")
        self.assertEqual(decision["classification_method"], "roberta_semantic")
        self.assertEqual(decision["model_score"], .96)


if __name__ == "__main__":
    unittest.main()
