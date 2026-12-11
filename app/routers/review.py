from typing import Optional
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.database import get_connection, log_event

router = APIRouter()


class FlagReviewUpdateRequest(BaseModel):
    user_description: Optional[str] = None
    corrected_value: Optional[str] = None
    status: Optional[str] = None  # OPEN or RESOLVED


def _infer_pier_flag_reason(notes: str, status: str) -> str:
    n_low = (notes or "").lower()
    if "crs" in status.lower() or "crs" in n_low:
        return "CRS Unverified (Assumed Projection)"
    if "conflict" in n_low or "corner points flagged" in n_low:
        return "Coordinate Discrepancy Across Sources"
    if "spread" in n_low or "cluster" in n_low:
        return "Footing Cluster Spread Exceeds Tolerance"
    if "blank" in n_low or "missing" in n_low or "not found" in n_low:
        return "Missing Dimensions / Section Data"
    return "Engineering Verification Required"


def sync_flag_reviews(conn) -> None:
    """
    Synchronizes flagged records from piers, corner_points, conflicts,
    page_processing_records, and document_relationships into flag_reviews
    while preserving existing user descriptions, corrections, and statuses.
    """
    cursor = conn.cursor()
    candidates = []

    # 1. Flagged Piers
    cursor.execute("""
        SELECT carriageway, pier_id, centre_easting, centre_northing,
               pier_width, pier_height, status, notes
        FROM piers
        WHERE status != 'Verified'
    """)
    for r in cursor.fetchall():
        rec_id = f"{r['carriageway']}::{r['pier_id']}"
        reason = _infer_pier_flag_reason(r["notes"], r["status"])
        orig = (
            f"E={r['centre_easting']}, N={r['centre_northing']}, "
            f"W={r['pier_width']}, H={r['pier_height']}, Status={r['status']}"
        )
        candidates.append((rec_id, "Pier", reason, orig))

    # 2. Flagged Corner Points
    cursor.execute("""
        SELECT carriageway, pier_id, point_id, easting, northing, source_pdf, source_page, notes
        FROM corner_points
        WHERE status = 'Review Required'
    """)
    for r in cursor.fetchall():
        rec_id = f"{r['carriageway']}::{r['point_id']}"
        n_low = (r["notes"] or "").lower()
        reason = "Cross-Source Coordinate Conflict" if "conflict" in n_low else "Coordinate Out of Bounds / Swapped"
        orig = f"E={r['easting']}, N={r['northing']} ({r['source_pdf']} p.{r['source_page']})"
        candidates.append((rec_id, "CornerPoint", reason, orig))

    # 3. Unresolved Coordinate Conflicts
    cursor.execute("""
        SELECT id, carriageway, point_id, first_easting, first_northing,
               second_easting, second_northing, difference_m
        FROM conflicts
        WHERE resolved = 0
    """)
    for r in cursor.fetchall():
        rec_id = f"{r['carriageway']}::{r['point_id']}::conflict-{r['id']}"
        reason = f"Coordinate Discrepancy ({r['difference_m']:.3f}m)"
        orig = f"({r['first_easting']}, {r['first_northing']}) vs ({r['second_easting']}, {r['second_northing']})"
        candidates.append((rec_id, "Conflict", reason, orig))

    # 4. Pages Needing Visual / OCR Review
    cursor.execute("""
        SELECT filename, page_number, error_message
        FROM page_processing_records
        WHERE status = 'NEEDS_REVIEW'
    """)
    for r in cursor.fetchall():
        rec_id = f"{r['filename']}::p{r['page_number']}"
        reason = "Low Text Yield / Needs Visual OCR Review"
        orig = r["error_message"] or f"{r['filename']} Page {r['page_number']}"
        candidates.append((rec_id, "Page", reason, orig))

    # 5. Ambiguous Relationships
    cursor.execute("""
        SELECT id, element_id, source_doc, notes
        FROM document_relationships
        WHERE is_ambiguous = 1
    """)
    for r in cursor.fetchall():
        rec_id = r["element_id"] or f"rel-{r['id']}"
        reason = "Ambiguous / Excluded Element Reference"
        orig = f"{r['source_doc']}: {r['notes'] or ''}"
        candidates.append((rec_id, "Relationship", reason, orig))

    with conn:
        for rec_id, rec_type, reason, orig in candidates:
            conn.execute("""
                INSERT INTO flag_reviews (record_id, record_type, flag_reason, original_value, status)
                VALUES (?, ?, ?, ?, 'OPEN')
                ON CONFLICT(record_type, record_id, flag_reason) DO UPDATE SET
                    original_value = excluded.original_value
            """, (rec_id, rec_type, reason, orig))


@router.get("/flags")
def list_flagged_records(status: Optional[str] = None):
    """Returns all flagged records for inspection with reason, original value, and review notes."""
    conn = get_connection()
    sync_flag_reviews(conn)

    query = "SELECT * FROM flag_reviews WHERE 1=1"
    params = []
    if status and status.upper() in ("OPEN", "RESOLVED"):
        query += " AND status = ?"
        params.append(status.upper())
    query += " ORDER BY CASE WHEN status = 'OPEN' THEN 0 ELSE 1 END, id ASC"

    rows = [dict(r) for r in conn.execute(query, params).fetchall()]
    total = len(rows)
    open_count = sum(1 for r in rows if r["status"] == "OPEN")
    resolved_count = sum(1 for r in rows if r["status"] == "RESOLVED")
    conn.close()

    return {
        "flags": rows,
        "summary": {
            "total": total,
            "open": open_count,
            "resolved": resolved_count,
        },
    }


@router.post("/flags/{flag_id}")
def update_flagged_record(flag_id: int, req: FlagReviewUpdateRequest):
    """Saves user description, optional corrected override value, and/or resolves a flagged record."""
    conn = get_connection()
    existing = conn.execute("SELECT * FROM flag_reviews WHERE id = ?", (flag_id,)).fetchone()
    if not existing:
        conn.close()
        raise HTTPException(status_code=404, detail=f"Flagged record #{flag_id} not found")

    new_desc = req.user_description if req.user_description is not None else existing["user_description"]
    new_corr = req.corrected_value if req.corrected_value is not None else existing["corrected_value"]
    new_status = (req.status or existing["status"]).upper()
    if new_status not in ("OPEN", "RESOLVED"):
        conn.close()
        raise HTTPException(status_code=400, detail="status must be 'OPEN' or 'RESOLVED'")

    with conn:
        conn.execute("""
            UPDATE flag_reviews
            SET user_description = ?,
                corrected_value = ?,
                status = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (new_desc, new_corr, new_status, flag_id))

    updated = dict(conn.execute("SELECT * FROM flag_reviews WHERE id = ?", (flag_id,)).fetchone())
    log_event(
        "INFO",
        "REVIEW",
        f"Flag #{flag_id} ({updated['record_type']} {updated['record_id']}) updated to {new_status}: {new_desc or '(no note)'}",
        conn=conn,
    )
    conn.close()
    return {"status": "success", "flag": updated}
