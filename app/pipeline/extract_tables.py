import json
import os
import re
from concurrent.futures import ProcessPoolExecutor
from typing import List, Dict, Any, Tuple, Optional
from pathlib import Path
import pdfplumber

from app.pipeline.normalise import normalise_pier_id, normalise_point_id, normalise_carriageway
from app.pipeline.validate import validate_coordinates
from app.database import get_connection, log_event

TRIAGE_KEYWORDS = ("COORDINATES", "LOOP", "CARRIAGE", "EASTING", "NORTHING", "POINT")

def parse_table_column_words(page, bbox: Tuple[float, float, float, float], carriageway: str, source_pdf: str, page_num: int) -> List[Dict[str, Any]]:
    """
    Parses a 4-column coordinate table column:
    [PIER | POINTS | EASTING (X) | NORTHING (Y)]
    within bounding box bbox = (x0, top, x1, bottom).
    Uses horizontal grid lines in the pier column to group points to piers accurately.
    """
    cropped = page.crop(bbox)
    words = cropped.extract_words()
    if not words:
        return []
        
    # Horizontal grid lines within this column
    h_lines = [
        l for l in page.lines 
        if l['x0'] <= bbox[0] + 35 
        and l['x1'] >= bbox[2] - 35 
        and bbox[1] - 5 <= l['top'] <= bbox[3] + 5
    ]
    h_lines.sort(key=lambda l: l['top'])
    unique_line_tops = []
    for l in h_lines:
        t = l['top']
        if not unique_line_tops or abs(t - unique_line_tops[-1]) > 3:
            unique_line_tops.append(t)

    col_width = bbox[2] - bbox[0]
    # Pier column is the leftmost ~38 points from bbox[0]
    pier_x_max = bbox[0] + 40.0
    
    # Extract pier words located strictly in the pier column
    pier_words = []
    for w in words:
        if w['x0'] <= pier_x_max:
            text = w['text'].strip().upper()
            if re.match(r'^(?:A\d+|P\d+|[1-4][AP]\d+|[1-4]P\d+)$', text):
                pier_words.append(w)
                
    # Group words by vertical row (line)
    lines_by_y = {}
    for w in words:
        if w['top'] > bbox[1] + 20: # skip table header row
            y_cluster = round(w['top'] / 3.5) * 3.5
            lines_by_y.setdefault(y_cluster, []).append(w)
            
    rows = []
    
    for y in sorted(lines_by_y.keys()):
        lw = sorted(lines_by_y[y], key=lambda w: w['x0'])
        line_text = " ".join(w['text'] for w in lw)
        
        # Match point ID (Pxx or Lxx)
        pt_match = re.search(r'\b([PL]\d+)\b', line_text, re.I)
        # Match Easting & Northing numbers
        coords = re.findall(r'\b(38\d{4}(?:\.\d+)?|145\d{4}(?:\.\d+)?)\b', line_text)
        
        if pt_match and len(coords) >= 2:
            raw_pt = pt_match.group(1).upper()
            pt_id = normalise_point_id(raw_pt)
            
            c1 = float(coords[0])
            c2 = float(coords[1])
            easting = min(c1, c2)
            northing = max(c1, c2)
            
            pt_top = lw[0]['top']
            
            # Determine pier for this point
            assigned_pier = ""
            if len(unique_line_tops) >= 2:
                for i in range(len(unique_line_tops) - 1):
                    y_start = unique_line_tops[i]
                    y_end = unique_line_tops[i+1]
                    if y_start - 3 <= pt_top <= y_end + 3:
                        matching_piers = [pw for pw in pier_words if y_start - 5 <= pw['top'] <= y_end + 5]
                        if matching_piers:
                            assigned_pier = matching_piers[0]['text'].strip().upper()
                        break
                        
            if not assigned_pier and pier_words:
                candidates = [pw for pw in pier_words if pw['top'] <= pt_top + 15]
                if candidates:
                    assigned_pier = candidates[-1]['text'].strip().upper()
                else:
                    assigned_pier = pier_words[0]['text'].strip().upper()
                    
            norm_pier = normalise_pier_id(assigned_pier, carriageway)
            is_valid, validation_msg = validate_coordinates(easting, northing)
            
            status = "Verified" if is_valid else "Review Required"
            notes = validation_msg if not is_valid else None
            
            rows.append({
                "point_id": pt_id,
                "pier_id": norm_pier,
                "carriageway": carriageway,
                "easting": easting,
                "northing": northing,
                "source_pdf": source_pdf,
                "source_page": page_num,
                "status": status,
                "notes": notes
            })
            
    return rows

def _extract_tables_single_page(args: Tuple[str, int, Optional[str]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Worker-safe per-page table extractor (no SQLite writes; returns (points, uncertain_rows)).
    """
    filepath_str, page_idx, pre_text = args
    filename = Path(filepath_str).name
    page_num = page_idx + 1
    points: List[Dict[str, Any]] = []
    uncertain_rows: List[Dict[str, Any]] = []

    with pdfplumber.open(filepath_str) as pdf:
        if page_idx >= len(pdf.pages):
            return [], []
        page = pdf.pages[page_idx]
        text = pre_text if pre_text is not None else (page.extract_text() or "")
        upper = text.upper()

        if not any(k in upper for k in ["COORDINATES", "LOOP", "CARRIAGE", "EASTING", "NORTHING", "ELEMENT", "POINT"]):
            return [], []

        # GAD 1 (2) layout (or any 4-page foundation layout drawing)
        if "FOUNDATION LAYOUT" in upper or "GAD 1 (2)" in filename:
            if page_idx == 0:
                boxes = [
                    ((330, 600, 550, 1045), "LHS Carriageway"),
                    ((550, 600, 770, 1045), "LHS Carriageway"),
                    ((770, 600, 990, 1045), "RHS Carriageway"),
                    ((990, 600, 1210, 1045), "RHS Carriageway"),
                ]
                for bbox, cw in boxes:
                    points.extend(parse_table_column_words(page, bbox, cw, filename, page_num))
            elif page_idx == 1:
                boxes = [
                    ((230, 565, 455, 1045), "LHS Carriageway"),
                    ((455, 565, 680, 1045), "LHS Carriageway"),
                    ((680, 565, 905, 1045), "RHS Carriageway"),
                    ((905, 565, 1130, 1045), "RHS Carriageway"),
                ]
                for bbox, cw in boxes:
                    points.extend(parse_table_column_words(page, bbox, cw, filename, page_num))
            elif page_idx == 2:
                boxes = [
                    ((1050, 135, 1350, 850), "Loop-1"),
                    ((1350, 135, 1650, 850), "Loop-2"),
                ]
                for bbox, cw in boxes:
                    points.extend(parse_table_column_words(page, bbox, cw, filename, page_num))
            elif page_idx == 3:
                boxes = [
                    ((1150, 135, 1390, 850), "Loop-3"),
                    ((1390, 135, 1650, 850), "Loop-4"),
                ]
                for bbox, cw in boxes:
                    points.extend(parse_table_column_words(page, bbox, cw, filename, page_num))
        else:
            tables = page.extract_tables()
            for table in tables:
                if not table or len(table) < 2:
                    continue
                header = [str(c).upper() for c in table[0] if c]
                header_str = " ".join(header)
                if "EASTING" in header_str or "NORTHING" in header_str or "POINT" in header_str:
                    cw = normalise_carriageway(header_str)
                    current_pier = ""
                    for row in table[1:]:
                        clean_row = [str(c).strip() if c else "" for c in row]
                        if len(clean_row) >= 4:
                            p_id, pt_id, e_str, n_str = clean_row[:4]
                            if p_id:
                                current_pier = normalise_pier_id(p_id, cw)
                            if pt_id and e_str and n_str:
                                try:
                                    e_val = float(re.sub(r'[^\d.]', '', e_str))
                                    n_val = float(re.sub(r'[^\d.]', '', n_str))
                                    valid, msg = validate_coordinates(e_val, n_val)
                                    points.append({
                                        "point_id": normalise_point_id(pt_id),
                                        "pier_id": current_pier,
                                        "carriageway": cw,
                                        "easting": min(e_val, n_val),
                                        "northing": max(e_val, n_val),
                                        "source_pdf": filename,
                                        "source_page": page_num,
                                        "status": "Verified" if valid else "Review Required",
                                        "notes": msg
                                    })
                                    continue
                                except ValueError:
                                    pass
                        if any(clean_row):
                            uncertain_rows.append({
                                "source_pdf": filename,
                                "source_page": page_num,
                                "record_type": "TABLE_ROW",
                                "raw_data_json": json.dumps(clean_row),
                                "reason": "Unrecognized coordinate row schema; preserved as UNCERTAIN",
                                "status": "UNCERTAIN",
                            })
                else:
                    # Unknown table schema: keep rows raw with status UNCERTAIN rather than dropping
                    for row in table[1:]:
                        clean_row = [str(c).strip() if c else "" for c in row]
                        if any(clean_row):
                            uncertain_rows.append({
                                "source_pdf": filename,
                                "source_page": page_num,
                                "record_type": "UNKNOWN_TABLE_ROW",
                                "raw_data_json": json.dumps({"header": header, "row": clean_row}),
                                "reason": f"Unrecognized table header ({header_str[:60]})",
                                "status": "UNCERTAIN",
                            })
    return points, uncertain_rows


def _store_uncertain_rows(uncertain_rows: List[Dict[str, Any]]) -> None:
    if not uncertain_rows:
        return
    conn = get_connection()
    with conn:
        conn.executemany("""
            INSERT INTO uncertain_records (source_pdf, source_page, record_type, raw_data_json, reason, status)
            VALUES (?, ?, ?, ?, ?, ?)
        """, [
            (r["source_pdf"], r["source_page"], r["record_type"], r["raw_data_json"], r["reason"], r["status"])
            for r in uncertain_rows
        ])
    conn.close()


def extract_tables_from_pdf(filepath: Path, page_texts: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """
    Extracts all coordinate tables from a PDF file using cheap page triage
    and per-page ProcessPoolExecutor parallelism (single-threaded SQLite writes).
    Any unrecognized table rows are retained in uncertain_records with status UNCERTAIN.
    """
    filename = filepath.name
    if "gad 1 (1)" in filename.lower() or "gad_1_1" in filename.lower():
        return []

    filepath_str = str(filepath)

    # Cheap page triage using pre-extracted fitz text layer when available
    candidate_args: List[Tuple[str, int, Optional[str]]] = []
    if page_texts is not None:
        for idx, txt in enumerate(page_texts):
            upper = (txt or "").upper()
            if any(k in upper for k in ("COORDINATES", "LOOP", "CARRIAGE", "EASTING", "NORTHING", "ELEMENT", "POINT")):
                candidate_args.append((filepath_str, idx, txt))
        if not candidate_args:
            log_event("INFO", "EXTRACT", f"Extracted 0 raw corner points from {filename} (triage skipped non-table pages).", filename=filename)
            return []
    else:
        with pdfplumber.open(filepath_str) as pdf:
            for idx in range(len(pdf.pages)):
                candidate_args.append((filepath_str, idx, None))

    all_points: List[Dict[str, Any]] = []
    all_uncertain: List[Dict[str, Any]] = []
    if len(candidate_args) > 1:
        max_workers = min(4, len(candidate_args), os.cpu_count() or 2)
        try:
            with ProcessPoolExecutor(max_workers=max_workers) as pool:
                for page_pts, page_unc in pool.map(_extract_tables_single_page, candidate_args):
                    all_points.extend(page_pts)
                    all_uncertain.extend(page_unc)
        except Exception as e:
            log_event("WARNING", "EXTRACT", f"ProcessPool fallback to sequential for {filename}: {e}", filename=filename)
            for args in candidate_args:
                page_pts, page_unc = _extract_tables_single_page(args)
                all_points.extend(page_pts)
                all_uncertain.extend(page_unc)
    else:
        for args in candidate_args:
            page_pts, page_unc = _extract_tables_single_page(args)
            all_points.extend(page_pts)
            all_uncertain.extend(page_unc)

    _store_uncertain_rows(all_uncertain)
    log_event("INFO", "EXTRACT", f"Extracted {len(all_points)} raw corner points ({len(all_uncertain)} uncertain rows) from {filename}.", filename=filename)
    return all_points
