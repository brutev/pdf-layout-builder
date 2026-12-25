# Milestone 2B: semantic section classification

## Architecture and files

`associated.json` → `classify_sections.py` → `section_classified.json` → `build_viewer_data.py` → review UI. Each associated block is classified once. Its original text, OCR line IDs, layout region IDs, parent cell/table IDs, and Docling/native PDF references remain in the output. The YAML file supplies the six section names and field IDs. Field-oriented aliases maintained in code, nearby block geometry, and homogeneous table headings supply structural evidence. The cached NLI RoBERTa model reviews unresolved, meaningful text. Weak evidence remains unknown; ties can be ambiguous. NLI scores are relative evidence, not probabilities.

New files: `classify_sections.py`, `evaluate_sections.py`, `tests/test_classify_sections.py`, and `tests/fixtures/section_ground_truth.json`. Updated: `app.py` (pipeline and review asset), `build_viewer_data.py` (section data), `index.html`, `viewer.js`, `viewer.css` (section list and OCR highlighting), `requirements.txt` (explicit PyYAML), and `README.md` (CLI usage). Existing OCR, association, document classification, and artifacts remain available. No commit was made.

CLI: `.venv/bin/python classify_sections.py --input associated.json --output section_classified.json`. Optional `--config`, `--model`, `--no-model`, and `--allow-model-download`. The default uses the locally cached model; unavailable model files trigger structural/keyword fallback.

## Output example

From the Policy A sample:

```json
{
  "block_id": "block_0030",
  "text": "[redacted: private source document]",
  "ocr_line_ids": ["p001_ocr_0033"],
  "layout_region_ids": ["1-355", "1-76", "1-1"],
  "section_classification": {
    "primary_section": "Insured",
    "secondary_sections": [],
    "status": "classified",
    "model_score": null,
    "classification_method": "structural_context"
  }
}
```

The full record also contains page coordinates, OCR confidence, parent references, and a classification evidence object.

## Evaluation

Ground truth: 122 manually selected blocks from two real motor policies with different scanned layouts. This is a small, selected sample, not a production accuracy estimate. `evaluate_sections.py` compares primary section labels and Unknown/ambiguous abstention; it does not measure OCR text accuracy. Nominee is absent in both policies, so its metrics are undefined. An unrelated tax invoice was also checked as a negative control: all 50 blocks stayed unknown in the rule fallback.

Machine-readable evaluation output: `audits/section_m2b_results.json`.

| Section | Support | Precision | Recall | F1 |
| --- | ---: | ---: | ---: | ---: |
| Insurer | 2 | 1.000 | 1.000 | 1.000 |
| Policy | 22 | 0.941 | 0.727 | 0.821 |
| Insured | 3 | 1.000 | 1.000 | 1.000 |
| Vehicle | 25 | 1.000 | 0.960 | 0.980 |
| Premium / IDV | 27 | 1.000 | 0.741 | 0.851 |
| Nominee | 0 | N/A | N/A | N/A |

Micro precision **0.985**, micro recall **0.823** over the five represented positive sections. Unknown/abstention accuracy **0.977** (42 of 43 ground-truth Unknown blocks remained Unknown).

Confusion matrix, rows = manual labels and columns = output labels:

| Manual | Insurer | Policy | Insured | Vehicle | Premium / IDV | Unknown |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Insurer | 2 | 0 | 0 | 0 | 0 | 0 |
| Policy | 0 | 16 | 0 | 0 | 0 | 6 |
| Insured | 0 | 0 | 3 | 0 | 0 | 0 |
| Vehicle | 0 | 0 | 0 | 24 | 0 | 1 |
| Premium / IDV | 0 | 0 | 0 | 0 | 20 | 7 |
| Unknown | 0 | 1 | 0 | 0 | 0 | 42 |

There were no Ambiguous predictions in this real sample. For an explicit mixed label, the unit test verifies ambiguous abstention.

## Processing logs and latency

| Policy | Blocks | Classified | Unknown | RoBERTa calls | Model load | Classification | Model inference |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Policy A | 129 | 53 | 76 | 14 | 2.619 s | 1.339 s | 1.322 s |
| Policy B | 105 | 28 | 77 | 22 | 2.624 s | 2.151 s | 2.136 s |

The classification stage uses saved boxes and OCR text; it does not rerun RapidOCR. With `--no-model`, classification took 0.015 s and 0.013 s for these pages. In this sample, RoBERTa made no additional section assignments because unresolved snippets did not clear the conservative score and margin thresholds; it retained its scores as evidence for review.

## Verification and limitations

`.venv/bin/python -m unittest discover -s tests -q`: **36 passed**. `node --check viewer.js` and Python compile checks passed. A real policy snapshot was built with `--sections` and contained 129 classified blocks linked to 149 association OCR lines. Original OCR provenance and block count were preserved.

Most misses are unlabeled values, especially date/coverage strings and fragmented premium-table labels on the low-resolution policy. Spatial context is deliberately conservative, so some legitimate blocks abstain. OCR errors in headings limit alias matching. The viewer remains focused on the first page even though the classifier processes every page. A larger labeled set, including policies with a nominee section and more table styles, is needed before tuning thresholds or claiming general accuracy.
