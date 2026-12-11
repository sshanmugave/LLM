from typing import Any, List, Optional
from app.config import OCR_CONFIDENCE_THRESHOLD, TEXT_YIELD_MIN_CHARS
from app.database import get_connection, log_event
from app.pipeline.extractors.base import BaseExtractor, PageResult
from app.pipeline.extractors.text_layer import TextLayerExtractor
from app.pipeline.extractors.rapid_ocr import RapidOCRExtractor
from app.pipeline.extractors.paddle_ocr import PaddleOCRExtractor
from app.pipeline.extractors.easy_ocr import EasyOCRExtractor
from app.pipeline.extractors.tesseract_ocr import TesseractExtractor
from app.pipeline.extractors.local_vlm import LocalVLMExtractor


def enqueue_low_confidence_flag(filename: str, page_number: int, result: PageResult) -> None:
    """Sends low-confidence extraction results to the Flagged Records queue (flag_reviews)."""
    conn = get_connection()
    rec_id = f"{filename}::p{page_number}"
    reason = f"Low Extraction Confidence ({result.confidence:.2f} via {result.method})"
    orig = f"chars={len(result.text.strip())}, tables={len(result.tables)}, warnings={'; '.join(result.warnings)}"
    with conn:
        conn.execute("""
            INSERT INTO flag_reviews (record_id, record_type, flag_reason, original_value, status)
            VALUES (?, 'Page', ?, ?, 'OPEN')
            ON CONFLICT(record_type, record_id, flag_reason) DO UPDATE SET
                original_value = excluded.original_value
        """, (rec_id, reason, orig))
    conn.close()


class PageExtractionRouter:
    """
    Routes each PDF page through pluggable extraction engines:
    1. Text layer (fast baseline) if text yield and confidence are good.
    2. Installed OCR engines (RapidOCR / PaddleOCR / EasyOCR / Tesseract) when text yield is sparse.
    3. Local VLM (Ollama / llama.cpp) if OCR is unavailable or low-confidence.
    """

    def __init__(
        self,
        text_extractor: Optional[BaseExtractor] = None,
        ocr_extractors: Optional[List[BaseExtractor]] = None,
        vlm_extractor: Optional[BaseExtractor] = None,
        min_text_chars: int = TEXT_YIELD_MIN_CHARS,
        confidence_threshold: float = OCR_CONFIDENCE_THRESHOLD,
    ) -> None:
        self.text_extractor = text_extractor or TextLayerExtractor()
        self.ocr_extractors = ocr_extractors if ocr_extractors is not None else [
            RapidOCRExtractor(),
            PaddleOCRExtractor(),
            EasyOCRExtractor(),
            TesseractExtractor(),
        ]
        self.vlm_extractor = vlm_extractor or LocalVLMExtractor()
        self.min_text_chars = min_text_chars
        self.confidence_threshold = confidence_threshold

    def available_extractors(self) -> List[BaseExtractor]:
        """Returns all currently available extractors on this host."""
        engines: List[BaseExtractor] = []
        if self.text_extractor.is_available():
            engines.append(self.text_extractor)
        for ocr in self.ocr_extractors:
            if ocr.is_available():
                engines.append(ocr)
        if self.vlm_extractor.is_available():
            engines.append(self.vlm_extractor)
        return engines

    def extract_page(
        self,
        page: Any,
        filename: str = "",
        page_number: int = 1,
        flag_low_confidence: bool = True,
    ) -> PageResult:
        best = self.text_extractor.extract(page)

        # Good text-layer yield -> return immediately without paying OCR/VLM cost
        if len(best.text.strip()) >= self.min_text_chars and best.confidence >= self.confidence_threshold:
            return best

        # Fallback 1: Try available OCR engines
        for ocr in self.ocr_extractors:
            if not ocr.supports(page):
                continue
            ocr_res = ocr.extract(page)
            if ocr_res.confidence > best.confidence or len(ocr_res.text.strip()) > len(best.text.strip()):
                best = ocr_res
            if best.confidence >= self.confidence_threshold and len(best.text.strip()) >= self.min_text_chars:
                return best

        # Fallback 2: Try local VLM if still low confidence
        if self.vlm_extractor.supports(page):
            vlm_res = self.vlm_extractor.extract(page)
            if vlm_res.confidence > best.confidence:
                best = vlm_res

        if flag_low_confidence and best.confidence < self.confidence_threshold and filename:
            enqueue_low_confidence_flag(filename, page_number, best)
            log_event(
                "WARNING",
                "EXTRACTORS",
                f"Low confidence ({best.confidence:.2f}) on {filename} p.{page_number} via {best.method}; flagged for review.",
                filename=filename,
                page_number=page_number,
            )

        return best
