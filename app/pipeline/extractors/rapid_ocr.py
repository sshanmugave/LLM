from typing import Any
from app.database import log_event
from app.pipeline.extractors.base import BaseExtractor, PageResult, render_page_png_bytes


class RapidOCRExtractor(BaseExtractor):
    """Optional RapidOCR (ONNX Runtime CPU) adapter; degrades gracefully if not installed."""

    name = "rapid_ocr"

    def __init__(self) -> None:
        self._checked = False
        self._available = False
        self._engine = None

    def is_available(self) -> bool:
        if self._checked:
            return self._available
        self._checked = True
        try:
            from rapidocr_onnxruntime import RapidOCR
            self._engine = RapidOCR()
            self._available = True
        except Exception as e:
            log_event("INFO", "EXTRACTORS", f"RapidOCR unavailable (skipped gracefully): {e}")
            self._available = False
        return self._available

    def supports(self, page: Any) -> bool:
        return self.is_available() and hasattr(page, "get_pixmap")

    def extract(self, page: Any) -> PageResult:
        if not self.is_available():
            return PageResult(text="", confidence=0.0, method=self.name, warnings=["RapidOCR not installed"])

        png_bytes = render_page_png_bytes(page, dpi=150)
        result, _ = self._engine(png_bytes)
        if not result:
            return PageResult(text="", tables=[], confidence=0.0, method=self.name)

        lines = [str(item[1]) for item in result if len(item) >= 3]
        confs = [float(item[2]) for item in result if len(item) >= 3]
        avg_conf = (sum(confs) / len(confs)) if confs else 0.0
        return PageResult(
            text="\n".join(lines),
            tables=[],
            confidence=round(avg_conf, 3),
            method=self.name,
        )
