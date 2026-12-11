import fitz
import openpyxl
from pathlib import Path
from fastapi.testclient import TestClient

from app.main import app
from app.database import init_db, get_connection
from app.profiles.loader import auto_select_profile, load_profile, set_active_profile_setting
from app.pipeline.extract_text import extract_project_notes_and_scps
from app.pipeline.extract_cad_sections import extract_cad_sections_and_boreholes
from app.pipeline.extract_tables import extract_tables_from_pdf
from app.export.excel_writer import create_excel_export

client = TestClient(app)


def test_auto_select_profile_and_generic_fallback():
    """auto_select_profile selects 'flyover' for viaduct text and falls back to 'generic' for unknown text."""
    flyover_prof = auto_select_profile("GENERAL ARRANGEMENT FOR FLYOVER VIADUCT CARRIAGEWAY PIER")
    assert flyover_prof["name"] == "flyover"

    generic_prof = auto_select_profile("SOME UNKNOWN MECHANICAL BRACKET DRAWING")
    assert generic_prof["name"] == "generic"


def test_profile_api_list_and_override():
    """GET /api/governance/profiles and POST /api/governance/profile support UI override."""
    init_db()
    res_list = client.get("/api/governance/profiles")
    assert res_list.status_code == 200
    names = [p["name"] for p in res_list.json()["profiles"]]
    assert "flyover" in names
    assert "generic" in names

    try:
        res_set = client.post("/api/governance/profile", json={"profile": "generic"})
        assert res_set.status_code == 200
        assert res_set.json()["active"] == "generic"

        res_auto = client.post("/api/governance/profile", json={"profile": "auto"})
        assert res_auto.status_code == 200
        assert res_auto.json()["active"] == "auto"
    finally:
        set_active_profile_setting("flyover")


def test_synthetic_box_culvert_drawing_with_custom_yaml_profile_no_code_changes(tmp_path: Path):
    """
    Phase 4 End-to-End Test:
    Runs a completely different drawing type (Box Culvert) using ONLY a new YAML profile
    and zero code changes, verifying extraction, UNCERTAIN retention, and schema-driven Excel export.
    """
    init_db()
    conn = get_connection()
    with conn:
        conn.execute("DELETE FROM uncertain_records WHERE source_pdf = 'box_culvert.pdf'")
    conn.close()

    # 1. Define a brand-new domain profile purely in YAML
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "culvert.yaml").write_text(
        """
name: culvert
display_name: "Box Culvert & Wingwall"
match_keywords:
  - "BOX CULVERT"
  - "WINGWALL"
  - "BARREL"
patterns:
  element_id: '\\b(C\\d+)\\b'
  excluded_element_note: 'CULVERT\\s+NUMBER\\s+([^\\n\\r]+?)\\s+NOT\\s+USED'
export_schema:
  mode: "schema_driven"
  sheets:
    - title: "Culvert_Sections"
      source_table: "deck_sections"
      header_color: "134E5E"
      columns:
        - { header: "Section Cut", field: "section_name" }
        - { header: "Description", field: "description" }
        - { header: "Width (mm)", field: "carriageway_deck_width", format: "#,##0" }
    - title: "Uncertain_Raw_Records"
      source_table: "uncertain_records"
      header_color: "92400E"
      columns:
        - { header: "Source PDF", field: "source_pdf" }
        - { header: "Record Type", field: "record_type" }
        - { header: "Raw JSON", field: "raw_data_json" }
        - { header: "Status", field: "status" }
""",
        encoding="utf-8",
    )

    # 2. Build a synthetic Box Culvert PDF with a table (unrecognized schema) and section cut
    pdf_path = tmp_path / "box_culvert.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text(
        (72, 72),
        "BOX CULVERT GENERAL ARRANGEMENT & WINGWALL\n"
        "CULVERT NUMBER C3 NOT USED\n"
        "SECTION W-W\n"
        "DECK WIDTH 6500\n"
        "COORDINATES & ELEMENT SCHEDULE\n",
    )
    # Draw a 2x3 grid table with unknown headers so pdfplumber extracts it as an UNKNOWN_TABLE_ROW
    x0, y0, col_w, row_h = 72, 180, 120, 24
    for r in range(3):
        for c in range(3):
            rect = fitz.Rect(x0 + c * col_w, y0 + r * row_h, x0 + (c + 1) * col_w, y0 + (r + 1) * row_h)
            page.draw_rect(rect)
    headers = ["Material", "Grade", "Zone"]
    values = ["Concrete", "M35", "Barrel"]
    for c, h in enumerate(headers):
        page.insert_text((x0 + c * col_w + 6, y0 + 16), h)
    for c, v in enumerate(values):
        page.insert_text((x0 + c * col_w + 6, y0 + row_h + 16), v)
    doc.save(str(pdf_path))
    doc.close()

    # 3. Auto-select profile from custom YAML dir
    selected = auto_select_profile(
        "BOX CULVERT GENERAL ARRANGEMENT & WINGWALL",
        filename="box_culvert.pdf",
        profiles_dir=profiles_dir,
    )
    assert selected["name"] == "culvert"

    # 4. Run extraction with selected profile
    notes_res = extract_project_notes_and_scps(pdf_path, profile=selected)
    assert "C3" in notes_res["excluded_piers"]

    sec_res = extract_cad_sections_and_boreholes(pdf_path)
    assert any(s["section_name"] == "Section W-W" for s in sec_res["sections"])

    extract_tables_from_pdf(pdf_path)
    conn = get_connection()
    unc_rows = conn.execute(
        "SELECT record_type, status, raw_data_json FROM uncertain_records WHERE source_pdf = 'box_culvert.pdf'"
    ).fetchall()
    conn.close()
    assert len(unc_rows) >= 1
    assert all(r["status"] == "UNCERTAIN" for r in unc_rows)

    # 5. Schema-driven Excel export using ONLY culvert.yaml
    excel_path = create_excel_export("Test_Phase4_Culvert.xlsx", profile=selected)
    wb = openpyxl.load_workbook(excel_path)
    assert wb.sheetnames == ["Culvert_Sections", "Uncertain_Raw_Records"]
    ws_sec = wb["Culvert_Sections"]
    assert ws_sec.cell(row=1, column=1).value == "Section Cut"
    assert ws_sec.cell(row=2, column=1).value == "Section W-W"
    ws_unc = wb["Uncertain_Raw_Records"]
    assert ws_unc.cell(row=1, column=4).value == "Status"
    assert ws_unc.cell(row=2, column=4).value == "UNCERTAIN"
