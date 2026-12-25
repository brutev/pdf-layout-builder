#!/usr/bin/env python3
"""Evaluate section labels against manually reviewed block IDs on real pages."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from classify_sections import SECTION_NAMES


def evaluate(truth, outputs):
    labels = [*SECTION_NAMES, "Unknown", "Ambiguous"]
    matrix = {label: Counter() for label in labels}
    cases = []
    for name, entry in truth["documents"].items():
        archive = outputs[name]
        blocks = {b["block_id"]: b for page in archive["pages"] for b in page["blocks"]}
        for expected, numbers in entry["labels"].items():
            for number in numbers:
                block_id = f"block_{number:04d}"
                block = blocks[block_id]
                decision = block["section_classification"]
                predicted = decision["primary_section"] or decision["status"].title()
                matrix[expected][predicted] += 1
                cases.append({"document": name, "block_id": block_id, "expected": expected,
                              "predicted": predicted, "text": block["text"]})
    by_section = {}
    for section in SECTION_NAMES:
        tp = matrix[section][section]
        support = sum(matrix[section].values())
        predicted = sum(matrix[label][section] for label in labels)
        precision = tp / predicted if predicted else None
        recall = tp / support if support else None
        f1 = 2 * precision * recall / (precision + recall) if precision is not None and recall is not None and precision + recall else None
        by_section[section] = {"support": support, "precision": precision, "recall": recall, "f1": f1}
    true_positive = sum(matrix[s][s] for s in SECTION_NAMES)
    predicted_positive = sum(matrix[l][s] for l in labels for s in SECTION_NAMES)
    actual_positive = sum(matrix[s].total() for s in SECTION_NAMES)
    unknown_support = matrix["Unknown"].total()
    latency = {name: data["statistics"] for name, data in outputs.items()}
    return {"sample_size": len(cases), "per_section": by_section,
            "micro_precision": true_positive / predicted_positive if predicted_positive else None,
            "micro_recall": true_positive / actual_positive if actual_positive else None,
            "unknown_abstention_accuracy": matrix["Unknown"]["Unknown"] / unknown_support if unknown_support else None,
            "confusion_matrix": {s: {p: matrix[s][p] for p in labels} for s in labels},
            "latency": latency, "errors": [case for case in cases if case["expected"] != case["predicted"]]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--truth", type=Path, default=Path(__file__).parent / "tests/fixtures/section_ground_truth.json")
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--small", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = evaluate(json.loads(args.truth.read_text()),
                      {name: json.loads(path.read_text()) for name, path in (("policy", args.policy), ("small", args.small))})
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(f"Evaluated {result['sample_size']} manually labeled blocks; micro precision "
          f"{result['micro_precision']:.3f}, micro recall {result['micro_recall']:.3f}, "
          f"unknown abstention accuracy {result['unknown_abstention_accuracy']:.3f}; saved {args.output}")


if __name__ == "__main__":
    main()
