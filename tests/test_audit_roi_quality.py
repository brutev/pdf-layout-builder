import unittest

from audit_roi_quality import edit_distance, evaluate, lines_in_box


class AuditQualityTests(unittest.TestCase):
    def test_edit_distance_handles_character_and_word_errors(self):
        self.assertEqual(edit_distance("policy", "polcy"), 1)
        self.assertEqual(edit_distance(["policy", "number"], ["policy"]), 1)

    def test_same_row_uses_left_to_right_order(self):
        lines = [
            {"text": "Limited", "confidence": .99, "bbox_pixel": [60, 8, 100, 25]},
            {"text": "Insurance", "confidence": .99, "bbox_pixel": [5, 9, 55, 24]},
        ]
        self.assertEqual([line["text"] for line in lines_in_box(lines, [0, 0, 110, 30])],
                         ["Insurance", "Limited"])

    def test_coverage_and_high_confidence_denominator(self):
        samples = [{"id": "a", "bbox_pixel": [0, 0, 90, 20], "text": "Policy Number"},
                   {"id": "b", "bbox_pixel": [0, 30, 90, 50], "text": "Vehicle"}]
        lines = [{"text": "Policy Number", "confidence": .9,
                  "bbox_pixel": [2, 2, 80, 18]}]
        result = evaluate(samples, lines)
        self.assertEqual(result["covered_snippets"], 1)
        self.assertEqual(result["high_confidence_snippets"], 1)
        self.assertEqual(result["high_confidence_exact_matches"], 1)
        self.assertEqual(result["word_error_rate"], 1 / 3)


if __name__ == "__main__":
    unittest.main()
