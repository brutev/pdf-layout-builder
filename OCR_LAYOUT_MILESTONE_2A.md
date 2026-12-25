# Milestone 2A — OCR to layout association

## Architecture

The normal upload path now runs `draw_layers.py`, `extract_data.py`, and one full-page RapidOCR pass at the layout DPI. `associate_ocr_layout.py` reads the saved OCR and per-page layout sidecars, validates source hash, dimensions, DPI, page count, and rotation, then matches boxes. It does not render a page or invoke RapidOCR. Crop OCR remains available through the existing CLI for recovery and is skipped by the normal app path. The association stage runs before classification; the review snapshot loads its JSON for visual debugging.

Docling text and table-cell text are converted from Docling page coordinates into displayed page pixels. Native PDF words, when present, are mapped through the source page rotation matrix. They remain separate source evidence and never overwrite OCR text.

## Output schema

`associated.json` uses `pdf-layout-builder/ocr-layout-association/v1`. Each page contains `regions`, `ocr_lines`, `blocks`, `source_evidence`, and `statistics`. Every original OCR line retains its text, confidence, page, and bounding box, plus up to eight scored candidates. An accepted association has one primary region, any matched text fragments, ancestor region IDs, a method, and a score. Unassigned lines retain candidates and a reason. Each OCR line is placed in exactly one block; blocks carry layout IDs, table/cell ancestry, text, confidence, bounding box, OCR line IDs, and Docling/native source references. Block types describe detector structure (`text`, `cell`, `table`, `unassigned`) rather than guessing semantic fields.

Example from the reviewed invoice:

```json
{
  "ocr_line_id": "p001_ocr_0017",
  "page": 1,
  "text": "Description of",
  "confidence": 0.9998,
  "bbox_pixel": [74.0, 494.0, 232.0, 527.0],
  "association": {
    "primary_region_id": "1-40",
    "primary_region_type": "cell",
    "matched_region_ids": ["1-40", "1-129", "1-128"],
    "score": 0.7451,
    "method": "center_and_overlap",
    "ancestor_region_ids": ["1-2"],
    "parent_cell_id": null,
    "parent_table_id": "1-2"
  }
}
```

The corresponding block combines `Description of` and `Goods/Services` in cell `1-40` with both OCR line IDs. A real unassigned example is the policy watermark line `p001_ocr_0032`: its tall box mixes watermark and form text, so the engine records `mixed_overlay_or_merged_line` and preserves its candidate regions for review. Synthetic tests also cover no spatial candidate, low OCR confidence, and a line crossing two ruled columns.

## Matching decisions

Candidates are scored from OCR-line coverage, layout-region coverage, center containment, IoU, and region type. Drawings cannot claim text. Ruled cells that cover nearly a full OCR line take priority over a small text fragment inside the cell. Text fragments covered by the same line remain linked by their original IDs. Cell/table ancestors are kept separately. A line can remain unassigned for low OCR confidence, no candidate, a weak score, a cross-cell column span, or a tall mixed overlay. Candidate scores are geometric matching scores, not probabilities.

## Evaluation

Three source pages were manually reviewed with OCR and candidate boxes overlaid: a tax invoice, a high-resolution motor policy, and the low-resolution policy used in Milestone 1A. The [ground-truth annotations](tests/fixtures/association_ground_truth.json) contain 45 OCR lines, including 15 lines reviewed after the matching rule was set. The [evaluation output](audits/association_m2a_results.json) reports:

| Measure | Result |
| --- | ---: |
| Association precision on reviewed lines | 44/44 = 100% |
| Association recall on reviewed assignable lines | 44/44 = 100% |
| Held-out reviewed precision / recall | 15/15 / 15/15 |
| Reviewed table-cell primary matches | 20/20 = 100% |
| Reviewed cross-column cell errors | 0 |
| All OCR lines associated | 331/332 = 99.7% |
| All OCR lines unassigned | 1/332 = 0.3% |
| Duplicate OCR line IDs in reconstructed blocks | 0 |

The reviewed set is small and selected to cover key match types; these figures are not a production accuracy estimate. The 15 later-reviewed lines provide a separate spot check, not an independent document set. Full-page OCR CER/WER remain the recognition metrics reported in Milestone 1A and are not mixed into association precision/recall. Several long OCR lines touch multiple tiny detector regions, and matching one primary ID cannot prove all word-level associations are correct.

The association stage itself took 0.0153 s for 64 invoice lines, 0.0466 s for 149 high-resolution policy lines, and 0.0250 s for 119 low-resolution policy lines. These measurements exclude existing OCR, Docling, and sidecar detection time. The normal app's optional crop-OCR cost is removed; full-page OCR remains the primary recognition path.

## Visual debugging and files

The review UI can show layout text, table, cell, drawing, OCR, ambiguous candidates, and unassigned OCR boxes. Selecting a layout region highlights all linked OCR lines, including lines linked through a child region; selecting an OCR line shows candidate scores and parent hierarchy. The association JSON is linked from the details panel. The current viewer snapshot displays page 1; the engine and JSON cover all pages.

Implementation: `associate_ocr_layout.py`, `enhance_rapidocr.py`, `app.py`, `build_viewer_data.py`, `viewer.js`, `index.html`, and `viewer.css`. Reproducible evaluation: `evaluate_associations.py`, the fixture above, and `audits/association_m2a_results.json`. The README documents the CLI flow. All 30 unit tests pass. JavaScript syntax and `git diff --check` pass. A generated invoice viewer snapshot was built from the association JSON; automatic approval rejected Safari access for visual inspection, so browser rendering remains unverified in this environment.

## Known limits

- The review UI displays the first page even when the association JSON has multiple pages.
- Fine-grained reading order inside complex tables still follows box position and may need column-specific ordering.
- Full-page OCR can merge a watermark with form text; the tall mixed-box rule catches the reviewed example but needs validation on more documents.
- Source evidence links are spatial references, not proof that Docling or native text agrees character for character with OCR.
- The evaluation includes no real digital PDF; native word rotation mapping is covered by a synthetic test.
