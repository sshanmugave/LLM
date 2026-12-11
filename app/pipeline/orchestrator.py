import os
import time
from pathlib import Path
from typing import Dict, Any, List, Optional
import fitz
from app.config import INPUT_DIR
from app.database import init_db, get_connection, log_event, archive_current_run
from app.pipeline.ingest import ingest_pdf_file
from app.pipeline.extract_tables import extract_tables_from_pdf
from app.pipeline.extract_text import extract_project_notes_and_scps
from app.pipeline.merge import merge_and_store_pipeline_data

from app.pipeline.extract_cad_sections import extract_cad_sections_and_boreholes
from app.pipeline.ai_engine import run_ai_insight_generation
from app.pipeline.compute import recompute_coordinates_for_all_piers
from app.pipeline.file_validator import validate_document, log_document_validation

# Global in-memory progress tracker
pipeline_progress: Dict[str, Any] = {
    "status": "idle",
    "current_stage": "idle",
    "stage": "idle",
    "progress_percent": 0,
    "message": "Ready to process",
    "total_files": 0,
    "processed_files": 0,
    "items_done": 0,
    "items_total": 0,
    "current_file": None,
    "current_page": None,
    "elapsed_seconds": 0.0,
    "eta_seconds": None,
    "eta_display": "",
    "total_duration_seconds": None,
    "results_summary": {}
}


def _format_eta(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0:
        return ""
    secs = int(round(seconds))
    mins, rem = divmod(secs, 60)
    if mins > 0:
        return f"about {mins} min {rem} s remaining"
    return f"about {rem} s remaining"


def _update_progress(
    *,
    start_time: float,
    stage: str,
    message: str,
    items_done: int,
    items_total: int,
    ema_rate: Optional[float],
    current_file: Optional[str] = None,
    current_page: Optional[int] = None,
    percent_override: Optional[int] = None,
) -> Optional[float]:
    elapsed = max(time.monotonic() - start_time, 0.01)
    pct = percent_override if percent_override is not None else (
        min(99, int(round(100.0 * items_done / max(items_total, 1))))
    )

    new_ema = ema_rate
    eta_sec: Optional[float] = None
    if items_done > 0 and items_total > items_done:
        inst_rate = items_done / elapsed
        new_ema = inst_rate if ema_rate is None else (0.4 * inst_rate + 0.6 * ema_rate)
        if new_ema > 0:
            eta_sec = (items_total - items_done) / new_ema

    pipeline_progress.update({
        "current_stage": stage,
        "stage": stage,
        "message": message,
        "progress_percent": pct,
        "items_done": items_done,
        "items_total": items_total,
        "current_file": current_file,
        "current_page": current_page,
        "elapsed_seconds": round(elapsed, 1),
        "eta_seconds": round(eta_sec, 1) if eta_sec is not None else None,
        "eta_display": _format_eta(eta_sec),
    })
    return new_ema

def run_full_extraction_pipeline() -> Dict[str, Any]:
    """
    Executes the complete 3D-ready extraction pipeline.
    """
    global pipeline_progress
    init_db()
    start_time = time.monotonic()
    ema_rate: Optional[float] = None

    pipeline_progress.update({
        "status": "running",
        "current_stage": "Scanning Input Directory",
        "stage": "Scanning Input Directory",
        "progress_percent": 2,
        "message": "Scanning files...",
        "items_done": 0,
        "items_total": 1,
        "current_file": None,
        "current_page": None,
        "elapsed_seconds": 0.0,
        "eta_seconds": None,
        "eta_display": "",
        "total_duration_seconds": None,
    })

    all_files = [INPUT_DIR / f for f in os.listdir(INPUT_DIR) if f.lower().endswith(".pdf")]
    if not all_files:
        parent_dir = INPUT_DIR.parent
        all_files = [parent_dir / f for f in os.listdir(parent_dir) if f.lower().endswith(".pdf")]

    pdf_files = [f for f in all_files if "gad" in f.name.lower()]
    if not pdf_files:
        pdf_files = all_files  # fallback if naming differs

    # Pre-processing file integrity and security validation (US-LLM-005..007)
    valid_pdf_files: List[Path] = []
    file_page_counts: Dict[str, int] = {}
    for f in pdf_files:
        val_res = validate_document(f)
        log_document_validation(val_res, f.name)
        if not val_res.is_valid:
            log_event("WARNING", "PIPELINE", f"Skipping invalid/corrupted/password-protected file '{f.name}' ({val_res.error_message})", filename=f.name)
        else:
            valid_pdf_files.append(f)
            try:
                with fitz.open(str(f)) as d:
                    file_page_counts[f.name] = max(len(d), 1)
            except Exception:
                file_page_counts[f.name] = 1

    if not valid_pdf_files:
        pipeline_progress["status"] = "error"
        pipeline_progress["message"] = "No valid, accessible drawings found to process."
        pipeline_progress["elapsed_seconds"] = round(time.monotonic() - start_time, 1)
        return {"error": "No valid PDFs found"}

    pdf_files = valid_pdf_files
    total_pages = sum(file_page_counts.values())
    # Weight total work items by page count across ingestion + extraction + 4 post-extraction stages
    items_total = (total_pages * 2) + 4
    items_done = 0

    pipeline_progress["total_files"] = len(pdf_files)
    pipeline_progress["processed_files"] = 0

    log_event("INFO", "PIPELINE", f"Starting 3D extraction pipeline on {len(pdf_files)} verified drawing files ({total_pages} pages).")

    # 1. Ingestion & Page Rendering
    ema_rate = _update_progress(
        start_time=start_time,
        stage="Ingestion & Image Rendering",
        message="Ingesting drawings and rendering page views...",
        items_done=items_done,
        items_total=items_total,
        ema_rate=ema_rate,
        current_file=pdf_files[0].name,
    )

    for idx, pdf_path in enumerate(pdf_files):
        ingest_pdf_file(pdf_path)
        pages_in_file = file_page_counts.get(pdf_path.name, 1)
        items_done += pages_in_file
        pipeline_progress["processed_files"] = idx + 1
        ema_rate = _update_progress(
            start_time=start_time,
            stage="Ingestion & Image Rendering",
            message=f"Ingested {pdf_path.name} ({pages_in_file} pages)",
            items_done=items_done,
            items_total=items_total,
            ema_rate=ema_rate,
            current_file=pdf_path.name,
            current_page=pages_in_file,
        )

    # 2. Table & Text Extraction
    ema_rate = _update_progress(
        start_time=start_time,
        stage="Table & Drawing Extraction",
        message="Extracting coordinate schedules and annotations...",
        items_done=items_done,
        items_total=items_total,
        ema_rate=ema_rate,
        current_file=pdf_files[0].name,
    )

    all_raw_points = []
    excluded_piers = []

    for pdf_path in pdf_files:
        pts = extract_tables_from_pdf(pdf_path)
        all_raw_points.extend(pts)

        notes_data = extract_project_notes_and_scps(pdf_path)
        excluded_piers.extend(notes_data.get("excluded_piers", []))

        pages_in_file = file_page_counts.get(pdf_path.name, 1)
        items_done += pages_in_file
        ema_rate = _update_progress(
            start_time=start_time,
            stage="Table & Drawing Extraction",
            message=f"Extracted tables & notes from {pdf_path.name}",
            items_done=items_done,
            items_total=items_total,
            ema_rate=ema_rate,
            current_file=pdf_path.name,
            current_page=pages_in_file,
        )

    # 3. Cross-Page & Cross-PDF Merging & Validation
    ema_rate = _update_progress(
        start_time=start_time,
        stage="Merging & Footing Coordinate Assembly",
        message="Merging points across pages and detecting conflicts...",
        items_done=items_done,
        items_total=items_total,
        ema_rate=ema_rate,
    )
    merge_results = merge_and_store_pipeline_data(all_raw_points, excluded_piers=list(set(excluded_piers)))
    items_done += 1

    # 4. CAD Cross-Section & Geotechnical Extraction
    ema_rate = _update_progress(
        start_time=start_time,
        stage="Structural Section & Geotechnical Extraction",
        message="Extracting cross-sections and geotechnical logs...",
        items_done=items_done,
        items_total=items_total,
        ema_rate=ema_rate,
    )
    for pdf_path in pdf_files:
        if "gad 1 (1)" in pdf_path.name.lower() or "gad_1_1" in pdf_path.name.lower():
            extract_cad_sections_and_boreholes(pdf_path)
    items_done += 1

    # 5. Compute 3D Geometry, Footing Bounding Boxes & Skew Angles
    ema_rate = _update_progress(
        start_time=start_time,
        stage="3D Geometric Modeling & Alignment",
        message="Computing 3D insertion coordinates, footing polygons, and skew angles...",
        items_done=items_done,
        items_total=items_total,
        ema_rate=ema_rate,
    )
    recompute_coordinates_for_all_piers()
    items_done += 1

    # 6. AI Drawing Insights & Executive Brief Generation
    ema_rate = _update_progress(
        start_time=start_time,
        stage="AI Executive Synthesis",
        message="Generating 3D conversion brief and engineering insights...",
        items_done=items_done,
        items_total=items_total,
        ema_rate=ema_rate,
    )
    run_ai_insight_generation(merge_results)
    items_done += 1

    # Automatically archive this run into run_history
    archived_id = archive_current_run(f"Pipeline Run ({merge_results.get('total_piers', 0)} Piers, {merge_results.get('total_points', 0)} Points)")

    total_duration = round(time.monotonic() - start_time, 2)
    pipeline_progress.update({
        "current_stage": "Complete",
        "stage": "Complete",
        "progress_percent": 100,
        "status": "completed",
        "items_done": items_total,
        "items_total": items_total,
        "current_file": None,
        "current_page": None,
        "elapsed_seconds": total_duration,
        "eta_seconds": 0.0,
        "eta_display": f"Completed in {total_duration:.1f}s",
        "total_duration_seconds": total_duration,
        "archived_run_id": archived_id,
        "message": f"Extraction complete: {merge_results['total_piers']} piers, {merge_results['total_points']} corner points, 3D dimensions, and AI brief ready.",
        "results_summary": merge_results,
    })

    log_event("INFO", "PIPELINE", f"3D Extraction pipeline finished in {total_duration:.2f}s: {merge_results['total_piers']} piers across sections.")
    return merge_results

def get_pipeline_status() -> Dict[str, Any]:
    global pipeline_progress
    return pipeline_progress
