import io
from typing import Any
from app.database import log_event
from app.pipeline.extractors.base import BaseExtractor, PageResult, render_page_png_bytes


class TesseractExtractor(BaseExtractor):
    """Optional Tesseract OCR adapter; degrades gracefully if pytesseract or tesseract binary is absent."""

    name = "tesseract_ocr"

    def __init__(self) -> None:
        self._checked = False
        self._available = False
        self._pytesseract = None

    def is_available(self) -> bool:
        if self._checked:
            return self._available
        self._checked = True
        try:
            import pytesseract
            pytesseract.get_tesseract_version()
            self._pytesseract = pytesseract
            self._available = True
        except Exception as e:
            log_event("INFO", "EXTRACTORS", f"Tesseract OCR unavailable (skipped gracefully): {e}")
            self._available = False
        return self._available

    def supports(self, page: Any) -> bool:
        return self.is_available() and hasattr(page, "get_pixmap")

    def extract(self, page: Any) -> PageResult:
        if not self.is_available():
            return PageResult(text="", confidence=0.0, method=self.name, warnings=["Tesseract OCR not installed"])

        from PIL import Image
        png_bytes = render_page_png_bytes(page, dpi=200)
        img = Image.open(io.BytesIO(png_bytes))
        data = self._pytesseract.image_to_data(img, output_type=self._pytesseract.Output.DICT)
        words = [w for w in data.get("text", []) if w and w.strip()]
        confs = [float(c) for c in data.get("conf", []) if str(c).lstrip("-").isdigit() and int(c) >= 0]
        avg_conf = (sum(confs) / len(confs) / 100.0) if confs else 0.0
        text = " ".join(words)
        return PageResult(
            text=text,
            tables=[],
            confidence=round(avg_conf, 3),
            method=self.name,
        )
