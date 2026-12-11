from pathlib import Path
import openpyxl
from fastapi.testclient import TestClient

from app.main import app
from app.config import INPUT_DIR, MAX_UPLOAD_MB, MAX_UPLOAD_BYTES
from app.database import init_db, get_connection
from app.export.excel_writer import create_excel_export
from app.pipeline.orchestrator import _format_eta, _update_progress, pipeline_progress
import time

client = TestClient(app)


def test_upload_exact_200mb_passes_and_200mb_plus_1_rejected():
    """
    Phase 1A:
    - Exactly 200 MB passes the upload size check (HTTP 200)
    - 200 MB + 1 byte is rejected with HTTP 413 and logged to processing_logs
    - Zero-byte file is rejected/failed
    """
    init_db()
    assert MAX_UPLOAD_MB == 200
    assert MAX_UPLOAD_BYTES == 200 * 1024 * 1024

    exact_name = "test_exact_200mb.json"
    over_name = "test_over_200mb.json"
    zero_name = "test_zero_byte.pdf"

    try:
        # 1. Exactly 200 MB valid JSON (starts with "{}" + spaces)
        exact_payload = b"{}" + b" " * (MAX_UPLOAD_BYTES - 2)
        assert len(exact_payload) == MAX_UPLOAD_BYTES
        resp_ok = client.post(
            "/api/upload/files",
            files=[("files", (exact_name, exact_payload, "application/json"))],
        )
        assert resp_ok.status_code == 200
        body_ok = resp_ok.json()
        assert any(u["filename"] == exact_name for u in body_ok.get("uploaded", []))
        del exact_payload

        # 2. 200 MB + 1 byte -> HTTP 413 + logged to processing_logs
        over_payload = b"{}" + b" " * (MAX_UPLOAD_BYTES - 1)
        assert len(over_payload) == MAX_UPLOAD_BYTES + 1
        resp_413 = client.post(
            "/api/upload/files",
            files=[("files", (over_name, over_payload, "application/json"))],
        )
        assert resp_413.status_code == 413
        assert "200 MB" in resp_413.json()["detail"]
        del over_payload

        conn = get_connection()
        log_row = conn.execute(
            "SELECT message FROM processing_logs WHERE category = 'VALIDATION' AND filename = ? ORDER BY id DESC LIMIT 1",
            (over_name,),
        ).fetchone()
        conn.close()
        assert log_row is not None
        assert "200 MB" in log_row["message"]

        # 3. Zero-byte file -> flagged/rejected (not uploaded as valid)
        resp_zero = client.post(
            "/api/upload/files",
            files=[("files", (zero_name, b"", "application/pdf"))],
        )
        assert resp_zero.status_code == 200
        zero_body = resp_zero.json()
        assert len(zero_body.get("uploaded", [])) == 0
        assert len(zero_body.get("failed", [])) == 1
    finally:
        for fn in (exact_name, over_name, zero_name):
            (INPUT_DIR / fn).unlink(missing_ok=True)
        conn = get_connection()
        with conn:
            conn.execute("DELETE FROM documents WHERE filename IN (?, ?, ?)", (exact_name, over_name, zero_name))
        conn.close()


def test_pipeline_progress_and_eta_fields():
    """Phase 1B: Progress tracker exposes stage, items_done/total, elapsed, and ETA formatting."""
    assert _format_eta(125) == "about 2 min 5 s remaining"
    assert _format_eta(42) == "about 42 s remaining"

    start = time.monotonic() - 2.0
    _update_progress(
        start_time=start,
        stage="Table & Drawing Extraction",
        message="Extracting test.pdf",
        items_done=5,
        items_total=15,
        ema_rate=None,
        current_file="test.pdf",
        current_page=5,
    )
    resp = client.get("/api/pipeline/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["stage"] == "Table & Drawing Extraction"
    assert data["items_done"] == 5
    assert data["items_total"] == 15
    assert data["elapsed_seconds"] >= 1.5
    assert data["eta_seconds"] is not None and data["eta_seconds"] > 0
    assert "remaining" in data["eta_display"]


def test_review_flags_api_and_excel_export_audit_trail():
    """Phase 1C: Flagged records API lists, updates, resolves, and exports Review Notes preserving original values."""
    init_db()
    conn = get_connection()
    with conn:
        conn.execute("DELETE FROM flag_reviews")
        conn.execute("DELETE FROM piers WHERE pier_id = 'P99'")
        conn.execute("DELETE FROM corner_points WHERE point_id = 'PT999'")
        conn.execute("""
            INSERT INTO piers (
                carriageway, pier_id, point_range, centre_easting, centre_northing,
                pier_width, pier_height, status, notes, sequence_order
            ) VALUES ('RHS Carriageway', 'P99', 'PT999', 385999.0, 1452400.0, 4800.0, 2400.0,
                      'Review Required', 'Coordinate conflict detected across sources', 99)
        """)
        conn.execute("""
            INSERT INTO corner_points (
                point_id, pier_id, carriageway, easting, northing, source_pdf, source_page, status, notes
            ) VALUES ('PT999', 'P99', 'RHS Carriageway', 385999.123, 1452400.456, 'test.pdf', 1,
                      'Review Required', 'Coordinate conflict > 0.05m')
        """)
    conn.close()

    # 1. GET /api/review/flags
    res_list = client.get("/api/review/flags")
    assert res_list.status_code == 200
    flags = res_list.json()["flags"]
    pier_flag = next((f for f in flags if f["record_type"] == "Pier" and f["record_id"] == "RHS Carriageway::P99"), None)
    pt_flag = next((f for f in flags if f["record_type"] == "CornerPoint" and f["record_id"] == "RHS Carriageway::PT999"), None)
    assert pier_flag is not None
    assert pt_flag is not None
    assert pier_flag["status"] == "OPEN"
    assert "Discrepancy" in pier_flag["flag_reason"]

    # 2. POST /api/review/flags/{id}
    res_upd = client.post(
        f"/api/review/flags/{pier_flag['id']}",
        json={
            "user_description": "Confirmed against Sheet 03; shaft width is 5000mm",
            "corrected_value": "5000.0",
            "status": "RESOLVED",
        },
    )
    assert res_upd.status_code == 200
    updated_flag = res_upd.json()["flag"]
    assert updated_flag["status"] == "RESOLVED"
    assert updated_flag["corrected_value"] == "5000.0"

    # 3. Export Excel and verify Review Notes + Corrected Override + preserved original value
    excel_path = create_excel_export("Test_Phase1_Review.xlsx")
    wb = openpyxl.load_workbook(excel_path)
    ws_piers = wb["3D_Pier_Master_Catalog"]
    headers = [ws_piers.cell(row=1, column=c).value for c in range(1, ws_piers.max_column + 1)]
    assert "Review Notes" in headers
    assert "Corrected Override" in headers

    notes_col = headers.index("Review Notes") + 1
    override_col = headers.index("Corrected Override") + 1
    width_col = headers.index("Pier Shaft Width (mm)") + 1

    p99_row = None
    for r in range(2, ws_piers.max_row + 1):
        if ws_piers.cell(row=r, column=2).value == "P99":
            p99_row = r
            break
    assert p99_row is not None
    assert "Confirmed against Sheet 03" in str(ws_piers.cell(row=p99_row, column=notes_col).value)
    assert ws_piers.cell(row=p99_row, column=override_col).value == "5000.0"
    # Original value in pier_shaft_width/pier_width remains intact (not overwritten)
    assert ws_piers.cell(row=p99_row, column=width_col).value is None

    ws_pts = wb["3D_Footing_Polygons"]
    pt_headers = [ws_pts.cell(row=1, column=c).value for c in range(1, ws_pts.max_column + 1)]
    assert "Review Notes" in pt_headers
    assert "Corrected Override" in pt_headers
