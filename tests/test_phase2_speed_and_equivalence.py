import hashlib
import json
from app.database import init_db, get_connection
from app.pipeline.orchestrator import run_full_extraction_pipeline, get_pipeline_status


def _snapshot_db_hash() -> tuple:
    conn = get_connection()
    piers = [
        dict(r)
        for r in conn.execute(
            "SELECT carriageway, pier_id, point_range, centre_easting, centre_northing, "
            "latitude, longitude, skew_angle_deg, status FROM piers ORDER BY carriageway, sequence_order, pier_id"
        ).fetchall()
    ]
    pts = [
        dict(r)
        for r in conn.execute(
            "SELECT carriageway, pier_id, point_id, easting, northing, source_pdf, source_page, status "
            "FROM corner_points ORDER BY carriageway, pier_id, point_id"
        ).fetchall()
    ]
    secs = [
        dict(r)
        for r in conn.execute(
            "SELECT section_name, carriageway_deck_width, cross_slope_pct FROM deck_sections ORDER BY section_name"
        ).fetchall()
    ]
    bhs = [
        dict(r)
        for r in conn.execute(
            "SELECT borehole_id, depth_from, depth_to, spt_n_value FROM borehole_logs ORDER BY borehole_id, depth_from"
        ).fetchall()
    ]
    conn.close()
    digest = hashlib.sha256(
        json.dumps({"piers": piers, "pts": pts, "secs": secs, "bhs": bhs}, sort_keys=True).encode()
    ).hexdigest()
    return len(piers), len(pts), len(secs), len(bhs), digest


def test_phase2_cold_and_warm_pipeline_identical_output():
    """
    Phase 2: Proves that per-page ProcessPoolExecutor parallelism, single-open fitz handles,
    batched SQLite inserts, and hash+version caching produce identical output to baseline
    while populating per-stage timings.
    """
    init_db()
    conn = get_connection()
    with conn:
        conn.execute("DELETE FROM pipeline_cache")
    conn.close()

    # 1. Cold-cache run
    res_cold = run_full_extraction_pipeline()
    st_cold = get_pipeline_status()
    assert "error" not in res_cold
    assert len(st_cold["stage_timings"]) >= 8
    cold_counts_and_hash = _snapshot_db_hash()
    assert cold_counts_and_hash == (
        56,
        483,
        2,
        44,
        "b317406381c421ca0df903706656c3c499729fcc8b8ba7942d2debb761c1ec6c",
    )

    # 2. Warm-cache run
    res_warm = run_full_extraction_pipeline()
    st_warm = get_pipeline_status()
    assert "error" not in res_warm
    warm_counts_and_hash = _snapshot_db_hash()
    assert warm_counts_and_hash == cold_counts_and_hash
    assert st_warm["total_duration_seconds"] < st_cold["total_duration_seconds"]
