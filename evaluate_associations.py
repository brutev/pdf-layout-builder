#!/usr/bin/env python3
"""Score reviewed OCR-to-layout links separately from OCR text accuracy."""

import argparse
import json
from pathlib import Path


def evaluate(ground_truth, documents):
    rows = []
    summaries = []
    for page in ground_truth["pages"]:
        result = documents[page["name"]]
        all_lines = {line["ocr_line_id"]: line for part in result["pages"]
                     for line in part["ocr_lines"]}
        for sample in page["samples"]:
            line = all_lines[sample["ocr_line_id"]]
            actual = line["association"]["primary_region_id"] if line["association"] else None
            rows.append({"document": page["name"], "ocr_line_id": sample["ocr_line_id"],
                         "expected_region_id": sample["expected_region_id"],
                         "actual_region_id": actual,
                         "expected_type": sample["expected_type"],
                         "review_set": sample.get("review_set", "development"),
                         "actual_type": line["association"]["primary_region_type"] if line["association"] else None,
                         "correct": actual == sample["expected_region_id"]})
        ids = [line_id for part in result["pages"] for block in part["blocks"]
               for line_id in block["ocr_line_ids"]]
        stats = result["statistics"]
        summaries.append({"document": page["name"], "ocr_lines": stats["ocr_lines"],
                          "associated_lines": stats["associated_lines"],
                          "unassigned_lines": stats["unassigned_lines"],
                          "duplicate_reconstructed_line_ids": len(ids) - len(set(ids)),
                          "association_seconds": stats["association_seconds"]})
    expected = [row for row in rows if row["expected_region_id"] is not None]
    predicted = [row for row in rows if row["actual_region_id"] is not None]
    correct = [row for row in rows if row["correct"] and row["expected_region_id"] is not None]
    expected_cells = [row for row in rows if row["expected_type"] == "cell"]
    holdout = [row for row in rows if row["review_set"] == "holdout"]
    holdout_expected = [row for row in holdout if row["expected_region_id"] is not None]
    holdout_predicted = [row for row in holdout if row["actual_region_id"] is not None]
    holdout_correct = [row for row in holdout if row["correct"] and row["expected_region_id"] is not None]
    return {"reviewed_pages": len(ground_truth["pages"]),
            "reviewed_ocr_lines": len(rows),
            "association_precision": len(correct) / len(predicted) if predicted else None,
            "association_recall": len(correct) / len(expected) if expected else None,
            "reviewed_cell_accuracy": sum(row["correct"] for row in expected_cells) / len(expected_cells) if expected_cells else None,
            "holdout_reviewed_lines": len(holdout),
            "holdout_precision": len(holdout_correct) / len(holdout_predicted) if holdout_predicted else None,
            "holdout_recall": len(holdout_correct) / len(holdout_expected) if holdout_expected else None,
            "column_crossing_errors_in_reviewed_cells": sum(row["actual_type"] == "cell" and
                                                         row["actual_region_id"] != row["expected_region_id"]
                                                         for row in expected_cells),
            "all_lines": summaries, "reviewed_examples": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ground-truth", required=True, type=Path)
    parser.add_argument("--result", action="append", required=True,
                        help="Repeat name=/path/to/associated.json")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    truth = json.loads(args.ground_truth.read_text(encoding="utf-8"))
    docs = {}
    for spec in args.result:
        name, path = spec.split("=", 1)
        docs[name] = json.loads(Path(path).read_text(encoding="utf-8"))
    report = evaluate(truth, docs)
    encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    else:
        print(encoded, end="")


if __name__ == "__main__":
    main()
