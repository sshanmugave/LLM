import io
from typing import Any
from app.database import log_event
from app.pipeline.extractors.base import BaseExtractor, PageResult, detect_gpu_available, render_page_png_bytes


class PaddleOCRExtractor(BaseExtractor):
    """Optional PaddleOCR adapter; detects GPU/CPU and degrades gracefully if not installed."""

    name = "paddle_ocr"

    def __init__(self) -> None:
        self._checked = False
        self._available = False
        self._ocr = None

    def is_available(self) -> bool:
        if self._checked:
            return self._available
        self._checked = True
        try:
            from paddleocr import PaddleOCR
            use_gpu = detect_gpu_available()
            if not use_gpu:
                log_event("INFO", "EXTRACTORS", "No CUDA GPU detected; initializing PaddleOCR on CPU.")
            self._ocr = PaddleOCR(use_angle_cls=True, lang="en", use_gpu=use_gpu, show_log=False)
            self._available = True
        except Exception as e:
            log_event("INFO", "EXTRACTORS", f"PaddleOCR unavailable (skipped gracefully): {e}")
            self._available = False
        return self._available

    def supports(self, page: Any) -> bool:
        return self.is_available() and hasattr(page, "get_pixmap")

    def extract(self, page: Any) -> PageResult:
        if not self.is_available():
            return PageResult(text="", confidence=0.0, method=self.name, warnings=["PaddleOCR not installed"])

        import numpy as np
        from PIL import Image
        png_bytes = render_page_png_bytes(page, dpi=180)
        img = np.array(Image.open(io.BytesIO(png_bytes)))
        result = self._ocr.ocr(img, cls=True) or []

        lines = []
        confs = []
        for block in result:
            for line in block or []:
                if len(line) >= 2 and isinstance(line[1], (list, tuple)):
                    lines.append(str(line[1][0]))
                    confs.append(float(line[1][1]))
        avg_conf = (sum(confs) / len(confs)) if confs else 0.0
        return PageResult(
            text="\n".join(lines),
            tables=[],
            confidence=round(avg_conf, 3),
            method=self.name,
        )
