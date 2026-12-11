import fitz
import openpyxl
from pathlib import Path

from app.database import init_db, get_connection
from app.pipeline.extract_cad_sections import (
    discover_section_labels,
    extract_cad_sections_and_boreholes,
)
from app.pipeline.ingest import classify_page_type
from app.pipeline.sheet_processor import detect_engineering_tables_on_page
from app.export.excel_writer import create_excel_export


def test_discover_section_labels_generic_patterns():
    """Generic pattern discovery finds arbitrary Section X-X labels and ignores road package names."""
    sample_text = (
        "FORMATION OF SIX LANE ROAD IN SECTION-3 AND SECTION-III\n"
        "CROSS SECTION 1-1 (TYPICAL)\n"
        "SECTION 2-2 AT RAMP MERGE\n"
        "SECTION 3-3\n"
        "Section 4-4: Pier Cap Detail\n"
        "SECTION-5-5\n"
        "SECTION A-A\n"
        "Section B-B\n"
    )
    labels = discover_section_labels(sample_text)
    assert labels == [
        "Section 1-1",
        "Section 2-2",
        "Section 3-3",
        "Section 4-4",
        "Section 5-5",
        "Section A-A",
        "Section B-B",
    ]


def test_extract_and_export_all_discovered_sections(tmp_path: Path):
    """Regression test: Section 1-1 through 5-5 and A-A are all extracted, stored, and exported."""
    init_db()

    pdf_path = tmp_path / "synthetic_multi_sections.pdf"
    doc = fitz.open()
    for idx, sec in enumerate(["Section 1-1", "Section 2-2", "Section 3-3", "Section 4-4", "Section 5-5", "Section A-A"], start=1):
        page = doc.new_page()
        page.insert_text(
            (72, 72),
            f"STRUCTURAL CROSS SECTION\n{sec}\nDECK WIDTH: 15050\n2.50% CROSSFALL\nSCALE: 1:100\nPage {idx}",
        )
    doc.save(str(pdf_path))
    doc.close()

    res = extract_cad_sections_and_boreholes(pdf_path)
    extracted_names = [s["section_name"] for s in res["sections"]]
    assert extracted_names == [
        "Section 1-1",
        "Section 2-2",
        "Section 3-3",
        "Section 4-4",
        "Section 5-5",
        "Section A-A",
    ]

    conn = get_connection()
    db_names = [r[0] for r in conn.execute("SELECT section_name FROM deck_sections ORDER BY id").fetchall()]
    conn.close()
    assert db_names == extracted_names

    excel_path = create_excel_export("Test_Section_Discovery.xlsx")
    wb = openpyxl.load_workbook(excel_path)
    ws = wb["Superstructure_3D_Deck"]
    exported_names = [ws.cell(row=r, column=1).value for r in range(2, ws.max_row + 1)]
    assert exported_names == extracted_names


def test_ingest_and_sheet_processor_recognize_arbitrary_sections(tmp_path: Path):
    """ingest.classify_page_type and sheet_processor.detect_tables_on_page recognize Section 4-4."""
    assert classify_page_type("STRUCTURAL DETAIL SECTION 4-4") == "section_drawing"

    pdf_path = tmp_path / "sec44.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "SECTION 4-4\nTYPICAL DECK DETAIL")
    tables = detect_engineering_tables_on_page(page, 1, "sec44.pdf")
    doc.close()

    assert any(t["table_type"] == "STRUCTURAL_DIMENSIONS" and "Section 4-4" in t["table_name"] for t in tables)
