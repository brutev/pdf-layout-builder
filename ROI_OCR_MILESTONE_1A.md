# ROI OCR quality audit — Milestone 1A

## Scope and method

The sample is a private scan that is not included in this repository: a 387 × 516 pixel scanned insurance policy page. Both OCR paths used the same PyMuPDF display render (807 × 1075 pixels at 200 DPI), Torch RapidOCR configuration, and one process/model instance. The original Docling JSON, full-page OCR, ROI OCR, custom ROI support, classification, and review interface remain available.

Ground truth consists of 17 headings and labels transcribed by viewing the source page. It excludes policy numbers, names, and fine print that cannot be read reliably at the source resolution. [The fixture](tests/fixtures/policy_page1_ground_truth.json) contains the text and page-pixel boxes. [The evaluation script](audit_roi_quality.py) selects OCR lines whose box centers fall inside each reference box; same-row lines are read left to right. CER and WER use lowercased ASCII words with punctuation removed. An empty prediction counts as deletion of the entire reference. Coverage means reference snippets with any OCR text. High-confidence accuracy is conditional on an OCR prediction with confidence ≥ 0.8 and must be read with its denominator.

Reproduce the comparison after a run that enables both OCR paths:

```sh
.venv/bin/python enhance_rapidocr.py \
  --input document.jpeg \
  --json new_policy_data.json \
  --output /tmp/pdf-layout-roi-eval/audit/enhanced-audit.json \
  --layout /tmp/pdf-layout-roi-eval/layout.page-001.json \
  --roi-output /tmp/pdf-layout-roi-eval/audit/roi-audit.json \
  --dpi 200 --backend torch --no-table-cells
.venv/bin/python audit_roi_quality.py \
  --enhanced /tmp/pdf-layout-roi-eval/audit/enhanced-audit.json \
  --ground-truth tests/fixtures/policy_page1_ground_truth.json
```

## Crop outcomes

The detector produced 266 raw regions: 262 text regions, 3 cells, and 1 table. All 266 IDs occur exactly once among 85 OCR-ready groups. The table is represented by one whole-table OCR group with its three cell IDs retained as children; no separate cell crop duplicates the table OCR.

| Mutually exclusive result | Groups |
| --- | ---: |
| Recognized at least one line with confidence ≥ 0.8 | 15 |
| Recognized text, but all lines below 0.8 | 15 |
| OCR returned no lines | 39 |
| Valid crop skipped for being too small | 16 |
| Invalid crop | 0 |

RapidOCR received 69 crops. Visual inspection of all 39 empty crops found **37 with visible text or text fragments, 1 QR code (`group_0026`), 1 barcode (`group_0084`), and 0 blank/whitespace crops**. Many of the text crops also include a border line. The 16 small skipped crops are chiefly isolated glyphs or very short fragments; they are valid boxes, so they are no longer counted as invalid.

Representative crops in the saved [crop gallery](/tmp/pdf-layout-roi-eval/final-crops/index.html):

| Group | Observation |
| --- | --- |
| `group_0002` | Insurer name recognized correctly in two lines; original IDs retained. |
| `group_0004` | Document title and policy type both recognized correctly. |
| `group_0027` | Whole-table crop captures agent details but produces many character errors in small print. |
| `group_0034` | Clearly visible “Particulars of Insured Vehicle” heading; OCR returned empty. |
| `group_0036` | Engine/chassis labels visible but fragmented; OCR returned empty. |
| `group_0049` | “Limitations as to use” is visible; OCR returned empty. |
| `group_0060` / `group_0061` | Overlapping text crops in the lower paragraph both return noisy text, causing duplicate evidence. |

## Grouping quality

There are 17 pairs of group crop boxes with more than 50% overlap relative to the smaller box. Ten pairs completely contain the smaller box, and both crops were sent to OCR in 11 of the overlapping pairs. This is redundant work and can duplicate text. `group_0022` spans x=141–739 across the two address/contact columns and combines unrelated rows; its raw ROI IDs remain intact, but the OCR context is poor. `group_0028` joins period, collection, and premium rows. `group_0051` contains smaller groups `group_0053`–`group_0056`, and `group_0060` overlaps `group_0061`. Several empty groups contain incomplete labels or values whose neighboring text was placed in another group.

The cause is visible in the grouping rules: horizontal joining allows gaps up to three line heights, and vertical joining accepts a narrow line nested inside a much wider line based solely on overlap with the smaller width. The current detector does not explicitly encode column gutters. A safe next grouping change should first infer column separators from page-wide whitespace and table boundaries, then disallow a vertical merge when line widths or centers differ sharply. Nested/overlapping raw text regions should be assigned to one parent crop or a deliberate child crop, with the source IDs and parent-child relation recorded. These changes need the same ground-truth check before replacing the present grouping.

## Matched OCR comparison

| Metric on 17 reviewed snippets | Full page | ROI crops |
| --- | ---: | ---: |
| Text coverage | 17/17 | 8/17 |
| Character error rate | 13.8% | 51.4% |
| Word error rate | 45.8% | 67.8% |
| High-confidence snippets | 9 | 3 |
| CER among high-confidence snippets | 6.6% | 0.0% |
| WER among high-confidence snippets | 28.6% | 0.0% |
| Exact high-confidence snippets | 3/9 | 3/3 |

The perfect high-confidence ROI subset consists of the three large headings; it does not indicate better overall ROI quality. Full-page OCR is materially better on the smaller headings and labels. These are sample-specific measurements, not general accuracy estimates. Raw OCR line counts were not used as an accuracy metric. The [machine-readable comparison](audits/roi_milestone_1a_quality.json) retains each reference and prediction.

## Performance

One matched run with both OCR paths enabled took **84.953 s**:

| Stage | Seconds |
| --- | ---: |
| RapidOCR constructor | 0.008 |
| Page rendering | 0.014 |
| ROI group/crop preparation | 0.021 |
| ROI OCR inference (69 calls) | 79.551 |
| Full-page OCR inference (1 call) | 4.321 |
| Existing footer supplemental pass | 1.025 |
| JSON serialization | 0.003 |

The constructor timing does not prove that all model loading is eager; the first ROI call took 1.339 s in a separate ROI-only profiling run, versus a 1.014 s median and 2.690 s maximum crop call. ROI inference is the bottleneck. Optimizing crop slicing or JSON output would not materially help. Removing duplicate OCR calls may help, but only after checking that the parent crop already captures the child's text; size alone is insufficient evidence to suppress a crop.

## Changes and limits

`enhance_rapidocr.py` now distinguishes small skipped crops from invalid crops, labels groups with text but no ≥0.8 line as `low_confidence`, and records model/render/crop/OCR/serialization timing plus first/median/max crop inference timing. The grouping algorithm, crop padding, OCR confidence threshold, and full-page baseline were not altered because this audit does not establish a safe accuracy-improving replacement. `audit_roi_quality.py` and the reviewed fixture make the comparison reproducible. Twenty regression tests pass.

The source image is low resolution, and the 17 references are mostly headings and labels. Fine print and numeric fields need a higher-resolution document for reliable ground truth. The next milestone should improve column-aware grouping and overlap hierarchy on several manually transcribed pages, then rerun the same CER/WER/coverage evaluation before promoting ROI text into extraction.
