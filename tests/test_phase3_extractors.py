import json
from pathlib import Path
import fitz

from app.database import init_db, get_connection
from app.pipeline.extractors import (
    BaseExtractor,
    EasyOCRExtractor,
    LocalVLMExtractor,
    PaddleOCRExtractor,
    PageExtractionRouter,
    PageResult,
    TesseractExtractor,
    TextLayerExtractor,
)
from app.pipeline.sheet_processor import process_document_sheets
from tests.benchmarks.run_extractor_benchmark import run_benchmark


class _MockLowConfOCR(BaseExtractor):
    name = "mock_low_ocr"
    called = False

    def is_available(self) -> bool:
        return True

    def supports(self, page) -> bool:
        return True

    def extract(self, page) -> PageResult:
        self.called = True
        return PageResult(text="blurry", tables=[], confidence=0.32, method=self.name)


class _MockHighConfVLM(BaseExtractor):
    name = "mock_vlm"
    called = False

    def is_available(self) -> bool:
        return True

    def supports(self, page) -> bool:
        return True

    def extract(self, page) -> PageResult:
        self.called = True
        return PageResult(
            text="SECTION 3-3 DECK WIDTH 15050mm",
            tables=[[["Item", "Value"], ["Width", "15050"]]],
            confidence=0.88,
            method=self.name,
        )


def test_optional_engines_degrade_gracefully_and_vlm_enforces_localhost():
    """Missing OCR/VLM engines never crash and non-localhost VLM URLs are blocked."""
    init_db()
    for cls in (TesseractExtractor, PaddleOCRExtractor, EasyOCRExtractor):
        eng = cls()
        avail = eng.is_available()
        assert isinstance(avail, bool)

    remote_vlm = LocalVLMExtractor(base_url="https://api.example.com:11434")
    assert remote_vlm.is_available() is False

    offline_vlm = LocalVLMExtractor(base_url="http://127.0.0.1:59999")
    assert offline_vlm.is_available() is False


def test_router_selects_text_layer_for_rich_page_and_fallbacks_for_sparse_page(tmp_path: Path):
    init_db()
    pdf_path = tmp_path / "routing_test.pdf"
    doc = fitz.open()
    p_rich = doc.new_page()
    p_rich.insert_text(
        (72, 72),
        "GENERAL ARRANGEMENT DRAWING\n"
        "THIS PAGE HAS AMPLE VECTOR TEXT FOR BASELINE TEXT LAYER EXTRACTION.\n"
        "PIER SHAFT WIDTH 5000mm, DECK SLAB THICKNESS 300mm, SCALE 1:100.",
    )
    p_sparse = doc.new_page()  # blank / raster-only simulation
    doc.save(str(pdf_path))
    doc.close()

    mock_ocr = _MockLowConfOCR()
    mock_vlm = _MockHighConfVLM()
    router = PageExtractionRouter(ocr_extractors=[mock_ocr], vlm_extractor=mock_vlm)

    with fitz.open(str(pdf_path)) as doc:
        res_rich = router.extract_page(doc[0], filename="routing_test.pdf", page_number=1)
        assert res_rich.method == "text_layer"
        assert res_rich.confidence >= 0.65
        assert mock_ocr.called is False

        res_sparse = router.extract_page(doc[1], filename="routing_test.pdf", page_number=2)
        assert mock_ocr.called is True
        assert mock_vlm.called is True
        assert res_sparse.method == "mock_vlm"
        assert res_sparse.confidence == 0.88


def test_router_sends_low_confidence_pages_to_flag_reviews(tmp_path: Path):
    init_db()
    conn = get_connection()
    with conn:
        conn.execute("DELETE FROM flag_reviews WHERE record_id = 'lowconf_test.pdf::p1'")
    conn.close()

    pdf_path = tmp_path / "lowconf_test.pdf"
    doc = fitz.open()
    doc.new_page()  # blank page
    doc.save(str(pdf_path))
    doc.close()

    mock_ocr = _MockLowConfOCR()
    offline_vlm = LocalVLMExtractor(base_url="http://127.0.0.1:59999")
    router = PageExtractionRouter(ocr_extractors=[mock_ocr], vlm_extractor=offline_vlm)

    with fitz.open(str(pdf_path)) as doc:
        res = router.extract_page(doc[0], filename="lowconf_test.pdf", page_number=1)
        assert res.confidence < 0.65

    conn = get_connection()
    row = conn.execute(
        "SELECT flag_reason, status FROM flag_reviews WHERE record_id = 'lowconf_test.pdf::p1'"
    ).fetchone()
    conn.close()
    assert row is not None
    assert "Low Extraction Confidence" in row["flag_reason"]
    assert row["status"] == "OPEN"


def test_sheet_processor_records_method_and_confidence(tmp_path: Path):
    init_db()
    pdf_path = tmp_path / "method_track.pdf"
    doc = fitz.open()
    p = doc.new_page()
    p.insert_text(
        (72, 72),
        "GENERAL ARRANGEMENT DRAWING\nSHEET 01 OF 01\nPIER CAP 13600mm\nSCALE 1:100\nFOUNDATION LAYOUT & COORDINATE SCHEDULE",
    )
    doc.save(str(pdf_path))
    doc.close()

    process_document_sheets(pdf_path)

    conn = get_connection()
    row = conn.execute(
        "SELECT extraction_method, extraction_confidence FROM page_processing_records WHERE filename = 'method_track.pdf' AND page_number = 1"
    ).fetchone()
    conn.close()
    assert row is not None
    assert row["extraction_method"] == "text_layer"
    assert row["extraction_confidence"] is not None and row["extraction_confidence"] > 0.5


def test_extractor_benchmark_generates_markdown_report(tmp_path: Path):
    pdf_path = tmp_path / "bench_sample.pdf"
    doc = fitz.open()
    p = doc.new_page()
    p.insert_text((72, 72), "SECTION 1-1 DECK WIDTH 15050mm SLAB 300mm")
    doc.save(str(pdf_path))
    doc.close()

    gt_path = tmp_path / "gt.json"
    gt_path.write_text(
        json.dumps({"bench_sample.pdf:1": {"text": "SECTION 1-1 DECK WIDTH 15050mm SLAB 300mm"}}),
        encoding="utf-8",
    )
    out_md = tmp_path / "benchmark_report.md"

    result_path = run_benchmark(pdf_paths=[pdf_path], ground_truth_path=gt_path, output_path=out_md, max_pages_per_pdf=1)
    assert result_path.exists()
    content = result_path.read_text(encoding="utf-8")
    assert "Extraction Engine Benchmark Report" in content
    assert "`text_layer`" in content
    assert "100.0%" in content
