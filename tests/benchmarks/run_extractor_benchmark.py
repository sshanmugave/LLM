import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import fitz

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import INPUT_DIR, OUTPUT_DIR
from app.pipeline.extractors import (
    EasyOCRExtractor,
    LocalVLMExtractor,
    PaddleOCRExtractor,
    RapidOCRExtractor,
    TesseractExtractor,
    TextLayerExtractor,
)


def _token_similarity(predicted: str, expected: str) -> float:
    pred_tokens = set(predicted.lower().split())
    exp_tokens = set(expected.lower().split())
    if not exp_tokens:
        return 1.0 if not pred_tokens else 0.0
    return len(pred_tokens & exp_tokens) / len(pred_tokens | exp_tokens)


def _table_cell_accuracy(pred_tables: List[List[List[str]]], exp_tables: List[List[List[str]]]) -> float:
    exp_cells = [c.strip().lower() for t in exp_tables for r in t for c in r if str(c).strip()]
    if not exp_cells:
        return 1.0 if not pred_tables else 0.0
    pred_cells = {c.strip().lower() for t in pred_tables for r in t for c in r if str(c).strip()}
    matched = sum(1 for c in exp_cells if c in pred_cells)
    return matched / len(exp_cells)


def run_benchmark(
    pdf_paths: Optional[List[Path]] = None,
    ground_truth_path: Optional[Path] = None,
    output_path: Optional[Path] = None,
    max_pages_per_pdf: int = 2,
) -> Path:
    if pdf_paths is None:
        pdf_paths = sorted(INPUT_DIR.glob("*.pdf"))

    ground_truth: Dict[str, Any] = {}
    if ground_truth_path and ground_truth_path.exists():
        ground_truth = json.loads(ground_truth_path.read_text(encoding="utf-8"))

    all_engines = [
        TextLayerExtractor(),
        RapidOCRExtractor(),
        PaddleOCRExtractor(),
        EasyOCRExtractor(),
        TesseractExtractor(),
        LocalVLMExtractor(),
    ]

    available_engines = [e for e in all_engines if e.is_available()]
    skipped_engines = [e.name for e in all_engines if not e.is_available()]

    rows: List[Dict[str, Any]] = []
    for engine in available_engines:
        total_time = 0.0
        pages_tested = 0
        confs: List[float] = []
        text_accs: List[float] = []
        table_accs: List[float] = []
        chars_total = 0

        for pdf_path in pdf_paths:
            try:
                doc = fitz.open(str(pdf_path))
            except Exception:
                continue
            with doc:
                for pno in range(min(max_pages_per_pdf, len(doc))):
                    page = doc[pno]
                    t0 = time.perf_counter()
                    res = engine.extract(page)
                    total_time += time.perf_counter() - t0
                    pages_tested += 1
                    confs.append(res.confidence)
                    chars_total += len(res.text.strip())

                    gt_key = f"{pdf_path.name}:{pno + 1}"
                    if gt_key in ground_truth:
                        gt = ground_truth[gt_key]
                        if "text" in gt:
                            text_accs.append(_token_similarity(res.text, gt["text"]))
                        if "tables" in gt:
                            table_accs.append(_table_cell_accuracy(res.tables, gt["tables"]))

        sec_per_page = total_time / max(pages_tested, 1)
        avg_conf = sum(confs) / max(len(confs), 1)
        text_acc_str = f"{(sum(text_accs) / len(text_accs)) * 100:.1f}%" if text_accs else f"N/A (yield={chars_total} chars)"
        table_acc_str = f"{(sum(table_accs) / len(table_accs)) * 100:.1f}%" if table_accs else "N/A (no GT)"

        rows.append({
            "engine": engine.name,
            "pages": pages_tested,
            "text_accuracy": text_acc_str,
            "table_accuracy": table_acc_str,
            "sec_per_page": round(sec_per_page, 3),
            "avg_confidence": round(avg_conf, 3),
        })

    out_file = output_path or (OUTPUT_DIR / "benchmark_report.md")
    out_file.parent.mkdir(parents=True, exist_ok=True)

    lines = [
        "# Extraction Engine Benchmark Report",
        "",
        f"- **PDFs Evaluated**: {', '.join(p.name for p in pdf_paths) if pdf_paths else 'None'}",
        f"- **Available Engines**: {', '.join(e.name for e in available_engines)}",
        f"- **Skipped (Not Installed / Offline)**: {', '.join(skipped_engines) if skipped_engines else 'None'}",
        "",
        "| Engine | Pages | Text Accuracy | Table Cell Accuracy | Sec / Page | Avg Confidence |",
        "|---|---:|---|---|---:|---:|",
    ]
    for r in rows:
        lines.append(
            f"| `{r['engine']}` | {r['pages']} | {r['text_accuracy']} | {r['table_accuracy']} | {r['sec_per_page']:.3f}s | {r['avg_confidence']:.3f} |"
        )
    lines.append("")
    out_file.write_text("\n".join(lines), encoding="utf-8")
    return out_file


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Benchmark pluggable PDF extraction engines.")
    parser.add_argument("--ground-truth", type=Path, default=None, help="Optional ground-truth JSON file")
    parser.add_argument("--max-pages", type=int, default=1, help="Pages per PDF to benchmark")
    args = parser.parse_args()
    report_path = run_benchmark(ground_truth_path=args.ground_truth, max_pages_per_pdf=args.max_pages)
    print(f"Benchmark report written to: {report_path}")
