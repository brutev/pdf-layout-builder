#!/usr/bin/env python3
"""Compare matched full-page and layout ROI OCR against reviewed page snippets."""

import argparse
import json
import re
from pathlib import Path


def words(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def edit_distance(a, b):
    previous = list(range(len(b) + 1))
    for index, left in enumerate(a, 1):
        current = [index]
        for offset, right in enumerate(b, 1):
            current.append(min(current[-1] + 1, previous[offset] + 1,
                               previous[offset - 1] + (left != right)))
        previous = current
    return previous[-1]


def lines_in_box(lines, box):
    x0, y0, x1, y1 = box
    selected = [line for line in lines if
                x0 <= (line["bbox_pixel"][0] + line["bbox_pixel"][2]) / 2 <= x1 and
                y0 <= (line["bbox_pixel"][1] + line["bbox_pixel"][3]) / 2 <= y1]
    # Small y differences on the same printed row should not reverse reading order.
    return sorted(selected, key=lambda line: (
        round((line["bbox_pixel"][1] + line["bbox_pixel"][3]) / 24),
        line["bbox_pixel"][0]))


def evaluate(samples, lines):
    rows = []
    for sample in samples:
        selected = lines_in_box(lines, sample["bbox_pixel"])
        prediction = " ".join(line["text"] for line in selected)
        confident = " ".join(line["text"] for line in selected
                             if line["confidence"] >= .8)
        reference_words = words(sample["text"])
        predicted_words = words(prediction)
        reference_chars = " ".join(reference_words)
        predicted_chars = " ".join(predicted_words)
        rows.append({"id": sample["id"], "ground_truth": sample["text"],
                     "prediction": prediction, "high_confidence_prediction": confident,
                     "confidence": [line["confidence"] for line in selected],
                     "character_errors": edit_distance(reference_chars, predicted_chars),
                     "reference_characters": len(reference_chars),
                     "word_errors": edit_distance(reference_words, predicted_words),
                     "reference_words": len(reference_words)})
    chars = sum(row["reference_characters"] for row in rows)
    terms = sum(row["reference_words"] for row in rows)
    high_rows = [row for row in rows if row["high_confidence_prediction"]]
    high_chars = sum(len(" ".join(words(row["ground_truth"]))) for row in high_rows)
    high_terms = sum(len(words(row["ground_truth"])) for row in high_rows)
    high_char_errors = sum(edit_distance(" ".join(words(row["ground_truth"])),
                                         " ".join(words(row["high_confidence_prediction"])))
                           for row in high_rows)
    high_word_errors = sum(edit_distance(words(row["ground_truth"]),
                                         words(row["high_confidence_prediction"]))
                           for row in high_rows)
    return {"snippets": len(rows),
            "covered_snippets": sum(bool(row["prediction"]) for row in rows),
            "character_error_rate": sum(row["character_errors"] for row in rows) / chars,
            "word_error_rate": sum(row["word_errors"] for row in rows) / terms,
            "high_confidence_snippets": len(high_rows),
            "high_confidence_character_error_rate": high_char_errors / high_chars if high_chars else None,
            "high_confidence_word_error_rate": high_word_errors / high_terms if high_terms else None,
            "high_confidence_exact_matches": sum(words(row["ground_truth"]) ==
                                                  words(row["high_confidence_prediction"])
                                                  for row in high_rows),
            "rows": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enhanced", type=Path, required=True)
    parser.add_argument("--ground-truth", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    archive = json.loads(args.enhanced.read_text(encoding="utf-8"))
    truth = json.loads(args.ground_truth.read_text(encoding="utf-8"))
    baseline = archive["rapidocr_layers"]["pages"][0]
    roi = archive["layout_roi_ocr"]["pages"][0]
    if not baseline["full_page_ocr_enabled"]:
        parser.error("the enhanced archive must include the full-page OCR baseline")
    if (baseline["width_px"], baseline["height_px"]) != (roi["width_px"], roi["height_px"]):
        parser.error("full-page and ROI render dimensions differ")
    if archive["rapidocr_layers"]["dpi"] != archive["layout_roi_ocr"]["dpi"]:
        parser.error("full-page and ROI DPI differ")
    roi_lines = [line for group in roi["groups"] for line in group["ocr_lines"]]
    report = {"source": truth["source"], "normalization": "lowercase ASCII words; punctuation removed",
              "high_confidence_threshold": .8,
              "full_page": evaluate(truth["samples"], baseline["full_page_lines"]),
              "roi": evaluate(truth["samples"], roi_lines)}
    encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    else:
        print(encoded, end="")


if __name__ == "__main__":
    main()
