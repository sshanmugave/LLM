import io
from typing import Any
from app.database import log_event
from app.pipeline.extractors.base import BaseExtractor, PageResult, detect_gpu_available, render_page_png_bytes


class EasyOCRExtractor(BaseExtractor):
    """Optional EasyOCR adapter; detects GPU/CPU and degrades gracefully if not installed."""

    name = "easy_ocr"

    def __init__(self) -> None:
        self._checked = False
        self._available = False
        self._reader = None

    def is_available(self) -> bool:
        if self._checked:
            return self._available
        self._checked = True
        try:
            import easyocr
            use_gpu = detect_gpu_available()
            if not use_gpu:
                log_event("INFO", "EXTRACTORS", "No CUDA GPU detected; initializing EasyOCR on CPU.")
            self._reader = easyocr.Reader(["en"], gpu=use_gpu, verbose=False)
            self._available = True
        except Exception as e:
            log_event("INFO", "EXTRACTORS", f"EasyOCR unavailable (skipped gracefully): {e}")
            self._available = False
        return self._available

    def supports(self, page: Any) -> bool:
        return self.is_available() and hasattr(page, "get_pixmap")

    def extract(self, page: Any) -> PageResult:
        if not self.is_available():
            return PageResult(text="", confidence=0.0, method=self.name, warnings=["EasyOCR not installed"])

        import numpy as np
        from PIL import Image
        png_bytes = render_page_png_bytes(page, dpi=180)
        img = np.array(Image.open(io.BytesIO(png_bytes)))
        results = self._reader.readtext(img) or []

        lines = [str(r[1]) for r in results if len(r) >= 3]
        confs = [float(r[2]) for r in results if len(r) >= 3]
        avg_conf = (sum(confs) / len(confs)) if confs else 0.0
        return PageResult(
            text="\n".join(lines),
            tables=[],
            confidence=round(avg_conf, 3),
            method=self.name,
        )
