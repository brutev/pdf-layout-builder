#!/usr/bin/env python3
"""Classify associated document blocks into insurance-policy sections."""

import argparse
from difflib import SequenceMatcher
import json
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

import yaml

from classify_document import DEFAULT_MODEL


SCHEMA = "pdf-layout-builder/section-classification/v1"
SECTION_NAMES = ("Insurer", "Policy", "Insured", "Vehicle", "Premium / IDV", "Nominee")

# These phrases represent the configured fields and common schedule headings.
ALIASES = {
    "Insurer": (r"\binsurance company\b", r"\binsurer\b", r"\birdai registration\b",
                r"\blombard\b", r"\boriental insurance company\b"),
    "Policy": (r"\bpolicy (?:no|number|issued|issue|type|schedule)\b", r"\bpolicy\s*(?:uin|no)\b",
               r"\bcertificate cum policy\b", r"\bperiod of insurance\b", r"\bproduct code\b",
               r"\btenure\b", r"\buin\b", r"\blimit\w* as to use\b",
               r"\bperiod at inaurance\b", r"\blinitalions as to use\b", r"\blimit of liabityt\b"),
    "Insured": (r"\binsured (?:name|address|person)\b", r"\bname of (?:the )?insured\b",
                r"\baddress of (?:the )?insured\b"),
    "Vehicle": (r"\bregistration (?:mark|number|no)\b", r"\bengine (?:no|number)\b",
                r"\bchassis (?:no|number)\b", r"\brto location\b", r"\bmake\b",
                r"\bmodel\b", r"\bvariant\b", r"\btype of body\b", r"\bvehicle\b",
                r"\bhyp\w{4,} (?:with|company)\b", r"\bseat(?:ing)? cap", r"\bmfg\b",
                r"\bpartic\w* of \w+ vehic\w*", r"\bregist\w* (?:mark|number|mars)",
                r"\bengl?ne no", r"\bchiss\w* no", r"\btype o\w? bod\w*", r"\btype or ody\b"),
    "Premium / IDV": (r"\bpremium\b", r"\bidv\b", r"\binsured.?s declared value\b",
                      r"\bschedule of premium\b", r"\btotal value\b", r"\bgst\b",
                      r"\bown damage\b", r"\btax payable\b", r"\bdeclared value\b",
                      r"\bpremi\w*\b", r"\btotal val\w*\b", r"\btotal yate\b", r"\bstamp duty\b"),
    "Nominee": (r"\bnominee\b", r"\bnomination\b", r"\brelationship (?:with|to)\b",
                r"\bappointee\b"),
}
HEADINGS = {
    "Insurer": (r"\binsurer details\b", r"\binsurance company\b"),
    "Policy": (r"\bpolicy schedule\b", r"\bpolicy details\b", r"\bcertificate cum policy schedule\b"),
    "Insured": (r"\binsured details\b",),
    "Vehicle": (r"\bpartic\w* of \w+ vehic\w*", r"\bvehicle details\b"),
    "Premium / IDV": (r"\bschedule of premium\b", r"\b\w+.?s declared value\b",
                      r"\bpremium details\b"),
    "Nominee": (r"\bnominee details\b", r"\bnomination details\b"),
}
BOILERPLATE = re.compile(r"watermark|pdfelement|wondershare|www\.|https?://|file://|policy bazaar|log on to|page\s+\d+\s+(?:of|at)\s+\d+", re.I)
MODEL_LABELS = {
    "Insurer": "the insurance company and its registration",
    "Policy": "the policy number, type, coverage period or issue date",
    "Insured": "the insured person's name or address",
    "Vehicle": "the insured vehicle and its registration, engine or chassis",
    "Premium / IDV": "the vehicle value, premium, tax or payment amount",
    "Nominee": "the nominee and their relationship to the insured person",
}


def load_sections(path):
    config = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(config, dict) or config.get("document_type") != "insurance_policy":
        raise ValueError("section config must describe an insurance_policy")
    sections = config.get("sections", [])
    names = tuple(item.get("name") for item in sections)
    if names != SECTION_NAMES or any(not item.get("fields") for item in sections):
        raise ValueError(f"section config must contain exactly {SECTION_NAMES}")
    fields = {item["name"]: [field["field"] for field in item["fields"]] for item in sections}
    return fields


def normalize(text):
    return re.sub(r"\s+", " ", text.casefold()).strip()


def lexical_evidence(text):
    value = normalize(text)
    long_prose = len(value.split()) > 12
    scores = defaultdict(float)
    hits = defaultdict(list)
    for section, patterns in ALIASES.items():
        for pattern in patterns:
            if re.search(pattern, value):
                if long_prose:
                    continue
                scores[section] += 1.0
                hits[section].append(pattern)
    if "Insurer" in scores and re.search(r"\birdai registration\b", value):
        scores["Insurer"] += 2
        scores["Vehicle"] = 0
    if len(value.split()) <= 8 and re.search(r"\bpolic\w*\b", value) and not any(
        section in scores for section in ("Insurer", "Vehicle", "Premium / IDV", "Nominee")):
        scores["Policy"] += .7
    if len(value.split()) <= 8 and re.search(r"\b(?:gross|omoss|net)\b.*\bpremi\w*\b", value):
        scores["Premium / IDV"] += .7
    heading = None
    for section, patterns in HEADINGS.items():
        if not long_prose and any(re.search(pattern, value) for pattern in patterns):
            scores[section] += 2.0
            heading = section
    # Specific terms outrank broad mentions of vehicle or policy.
    if "Premium / IDV" in scores and re.search(r"\bidv\b|declared value|\bpremium\b", value):
        scores["Vehicle"] *= .35
    if "Insured" in scores and "Premium / IDV" in scores and "declared value" in value:
        scores["Insured"] *= .2
    return dict(scores), dict(hits), heading


def context_allowed(block):
    text = block["text"]
    value = normalize(text)
    words = value.split()
    if len(words) > (7 if re.search(r"\d", text) else 4) or not words or words[0] in {"for", "your", "our", "any", "the"}:
        return False
    if not (text.isupper() or re.search(r"\d", text) or block.get("parent_table_id")):
        return False
    return not re.search(r"\b(?:code|name|address|invoice|contact|branch|category|number|no|details|area|aree|deductibles|accessor)\b", value)


def classify_by_scores(scores, method, hits=None, heading_id=None):
    ranked = sorted(((name, score) for name, score in scores.items() if score > 0),
                    key=lambda item: (-item[1], item[0]))
    if not ranked:
        return {"primary_section": None, "secondary_sections": [], "status": "unknown",
                "model_score": None, "classification_method": "abstain_no_evidence",
                "evidence": {"keyword_hits": hits or {}, "heading_block_id": heading_id}}
    top, value = ranked[0]
    next_score = ranked[1][1] if len(ranked) > 1 else 0
    if value < .55:
        status, primary, secondary = "unknown", None, []
    elif value - next_score < .45 and next_score >= .55:
        status, primary, secondary = "ambiguous", None, [name for name, _ in ranked[:2]]
    else:
        status, primary = "classified", top
        secondary = [name for name, score in ranked[1:] if score >= .75 and score >= value * .55][:1]
    return {"primary_section": primary, "secondary_sections": secondary,
            "status": status, "model_score": None,
            "classification_method": method if status == "classified" else "abstain_ambiguous" if status == "ambiguous" else "abstain_weak_evidence",
            "evidence": {"keyword_hits": hits or {}, "heading_block_id": heading_id,
                         "section_scores": {name: round(score, 3) for name, score in ranked}}}


def same_column(a, b):
    left = max(a[0], b[0])
    right = min(a[2], b[2])
    return right > left and (right - left) >= .3 * min(a[2] - a[0], b[2] - b[0])


def context_scores(block, blocks, direct, index):
    scores = {}
    heading_id = None
    box = block["bbox_pixel"]
    center_y = (box[1] + box[3]) / 2
    # Neighboring labels on the same row are useful for value-only blocks.
    for other in blocks[max(0, index - 12):index]:
        section = direct[other["block_id"]]["primary_section"]
        if not section or other["block_id"] == block["block_id"]:
            continue
        other_box = other["bbox_pixel"]
        other_y = (other_box[1] + other_box[3]) / 2
        if abs(center_y - other_y) <= max(16, .6 * max(box[3] - box[1], other_box[3] - other_box[1])):
            same_table = block.get("parent_table_id") and block.get("parent_table_id") == other.get("parent_table_id")
            if other_box[2] <= box[0] and box[0] - other_box[2] <= (400 if same_table else 180):
                scores[section] = max(scores.get(section, 0), .9)
                heading_id = other["block_id"]
    # A nearby explicit heading can label the following rows in its column.
    for other in reversed(blocks[max(0, index - 20):index]):
        info = direct[other["block_id"]]
        section = info["primary_section"]
        if not section or not (info.get("is_heading") or
                               len(other["text"].split()) <= 4 and info["classification_method"] in {"keyword_alias", "heading"}):
            continue
        other_box = other["bbox_pixel"]
        gap = box[1] - other_box[3]
        if 0 <= gap <= 90 and same_column(box, other_box):
            value = (.7 if info.get("is_heading") else .65) * (1 - gap / 180)
            if value > scores.get(section, 0):
                scores[section], heading_id = value, other["block_id"]
            break
    return scores, heading_id


def run_model(classifier, text, names):
    labels = [MODEL_LABELS[name] for name in names]
    result = classifier(text, candidate_labels=labels,
                        hypothesis_template="This insurance document passage concerns {}.",
                        multi_label=True)
    mapped = {name: float(result["scores"][result["labels"].index(MODEL_LABELS[name])])
              for name in names}
    return mapped


def classify_page(page, classifier=None, model_id=DEFAULT_MODEL):
    blocks = page["blocks"]
    docling_by_ref = {item["source_ref"]: item["text"]
                      for item in page.get("source_evidence", {}).get("docling", [])}
    direct = {}
    for block in blocks:
        text = block["text"]
        if block["block_type"] == "unassigned" or BOILERPLATE.search(text):
            decision = classify_by_scores({}, "abstain")
            decision["classification_method"] = "abstain_unassigned_or_boilerplate"
        elif block["confidence"] < .45 or len(re.sub(r"\W", "", text)) < 3:
            decision = classify_by_scores({}, "abstain")
            decision["classification_method"] = "abstain_short_or_low_confidence"
        else:
            scores, hits, heading = lexical_evidence(text)
            docling_ref = None
            if not scores:
                for ref in block.get("docling_refs", []):
                    alternate = docling_by_ref.get(ref, "")
                    if not alternate or len(alternate) > max(180, len(text) * 2):
                        continue
                    similarity = SequenceMatcher(None, normalize(text), normalize(alternate)).ratio()
                    if similarity < .55:
                        continue
                    candidate_scores, candidate_hits, candidate_heading = lexical_evidence(alternate)
                    if candidate_scores:
                        scores, hits, heading = candidate_scores, candidate_hits, candidate_heading
                        docling_ref = ref
                        break
            decision = classify_by_scores(scores, "heading" if heading else
                                          "docling_corroborated" if docling_ref else "keyword_alias", hits)
            if docling_ref:
                decision["evidence"]["docling_ref"] = docling_ref
            decision["is_heading"] = bool(heading)
        direct[block["block_id"]] = decision
    output = []
    model_seconds = 0.0
    model_calls = 0
    for index, block in enumerate(blocks):
        initial = direct[block["block_id"]]
        decision = {key: value for key, value in initial.items() if key != "is_heading"}
        if (decision["status"] in {"unknown", "ambiguous"} and context_allowed(block) and
                decision["classification_method"] not in {"abstain_unassigned_or_boilerplate", "abstain_short_or_low_confidence"}):
            nearby, heading_id = context_scores(block, blocks, direct, index)
            scores = dict(decision["evidence"].get("section_scores", {}))
            for section, value in nearby.items():
                scores[section] = scores.get(section, 0) + value
            decision = classify_by_scores(scores, "structural_context", decision["evidence"].get("keyword_hits"), heading_id)
        # The semantic model resolves only meaningful blocks left ambiguous by structure.
        if (classifier and decision["status"] in {"unknown", "ambiguous"} and
                decision["classification_method"] not in {"abstain_unassigned_or_boilerplate", "abstain_short_or_low_confidence"} and
                3 <= len(block["text"].split()) <= 12 and block["confidence"] >= .55 and
                any(character.isalpha() for character in block["text"])):
            has_structure = bool(decision["evidence"].get("section_scores"))
            names = list(dict.fromkeys([*decision["evidence"].get("section_scores", {}).keys(), *SECTION_NAMES]))
            started = time.perf_counter()
            try:
                model_scores = run_model(classifier, block["text"], names)
            except (ValueError, KeyError, RuntimeError):
                model_scores = None
            model_seconds += time.perf_counter() - started
            model_calls += 1
            if model_scores:
                ranked = sorted(model_scores.items(), key=lambda item: item[1], reverse=True)
                top, score = ranked[0]
                margin = score - ranked[1][1]
                decision["evidence"]["model_scores"] = {k: round(v, 4) for k, v in model_scores.items()}
                decision["model_score"] = round(score, 4)
                if score >= (.65 if has_structure else .90) and margin >= (.18 if has_structure else .35):
                    decision.update(primary_section=top, secondary_sections=[], status="classified",
                                    classification_method="roberta_with_context" if has_structure else "roberta_semantic")
                elif has_structure and score >= .55 and ranked[1][1] >= .55:
                    decision.update(primary_section=None, secondary_sections=[top, ranked[1][0]],
                                    status="ambiguous", classification_method="abstain_model_ambiguous")
        output.append({**block, "section_classification": decision,
                       "evidence": {"ocr_line_ids": block["ocr_line_ids"],
                                    "layout_region_ids": block["layout_region_ids"],
                                    "parent_cell_id": block.get("parent_cell_id"),
                                    "parent_table_id": block.get("parent_table_id"),
                                    "docling_refs": block.get("docling_refs", []),
                                    "native_pdf_refs": block.get("native_pdf_refs", [])}})
    # A homogeneous table with an explicit heading can lend its label to value-only cells.
    table_members = defaultdict(list)
    for block in output:
        if block.get("parent_table_id"):
            table_members[block["parent_table_id"]].append(block)
    for table_id, members in table_members.items():
        headings = [b for b in members if direct[b["block_id"]].get("is_heading") and
                    b["section_classification"]["primary_section"]]
        labels = {b["section_classification"]["primary_section"] for b in members
                  if b["section_classification"]["primary_section"]}
        if len({b["section_classification"]["primary_section"] for b in headings}) != 1 or len(labels) != 1:
            continue
        section = next(iter(labels))
        for block in members:
            decision = block["section_classification"]
            if decision["status"] == "unknown" and decision["classification_method"] == "abstain_no_evidence" and block["confidence"] >= .55:
                decision.update(primary_section=section, status="classified", classification_method="table_heading_inheritance")
                decision["evidence"]["heading_block_id"] = headings[0]["block_id"]
                decision["evidence"]["parent_table_id"] = table_id
    return output, model_calls, model_seconds


def classify_archive(associated, config_path, classifier=None, model_id=DEFAULT_MODEL,
                     model_status="available"):
    started = time.perf_counter()
    fields = load_sections(config_path)
    pages = []
    calls = 0
    model_seconds = 0.0
    for page in associated["pages"]:
        classified, count, duration = classify_page(page, classifier, model_id)
        calls += count
        model_seconds += duration
        pages.append({"page": page["page"], "width_px": page["width_px"],
                      "height_px": page["height_px"], "blocks": classified,
                      "regions": page["regions"]})
    counts = Counter(block["section_classification"]["status"] for page in pages for block in page["blocks"])
    return {"schema": SCHEMA, "source_sha256": associated.get("source_sha256"),
            "source_association_schema": associated.get("schema"),
            "sections": [{"name": name, "fields": fields[name]} for name in SECTION_NAMES],
            "model": {"id": model_id, "status": model_status,
                      "note": "Zero-shot NLI scores are relative model evidence, not calibrated probabilities."},
            "pages": pages,
            "statistics": {"blocks": sum(len(page["blocks"]) for page in pages),
                           "classified": counts["classified"], "ambiguous": counts["ambiguous"],
                           "unknown": counts["unknown"], "model_calls": calls,
                           "model_inference_seconds": round(model_seconds, 3),
                           "classification_seconds": round(time.perf_counter() - started, 3)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="associated.json")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("insurance_policy_questions.yaml"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--no-model", action="store_true", help="Use structural and lexical rules only")
    parser.add_argument("--allow-model-download", action="store_true")
    args = parser.parse_args()
    associated = json.loads(args.input.read_text(encoding="utf-8"))
    model_started = time.perf_counter()
    classifier = None
    model_status = "disabled" if args.no_model else "available"
    if not args.no_model:
        try:
            from transformers import pipeline
            classifier = pipeline("zero-shot-classification", model=args.model, device="cpu",
                                  local_files_only=not args.allow_model_download)
        except (ImportError, OSError, ValueError, TypeError) as error:
            model_status = "unavailable"
            print(f"RoBERTa unavailable; using structural and keyword evidence: {error}")
    initialization_seconds = time.perf_counter() - model_started
    result = classify_archive(associated, args.config, classifier, args.model, model_status)
    result["statistics"]["model_initialization_seconds"] = round(initialization_seconds, 3)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    stats = result["statistics"]
    print(f"Section classification: {stats['classified']} classified, {stats['ambiguous']} ambiguous, "
          f"{stats['unknown']} unknown; {stats['model_calls']} model calls; "
          f"initialization {stats['model_initialization_seconds']}s, classification {stats['classification_seconds']}s; "
          f"saved {args.output}")


if __name__ == "__main__":
    main()
