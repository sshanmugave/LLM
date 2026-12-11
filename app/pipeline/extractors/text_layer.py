from typing import Any, List
import fitz
from app.pipeline.extractors.base import BaseExtractor, PageResult


class TextLayerExtractor(BaseExtractor):
    """Baseline extractor using PyMuPDF text layer and optional pdfplumber table detection."""

    name = "text_layer"

    def is_available(self) -> bool:
        return True

    def supports(self, page: Any) -> bool:
        return isinstance(page, fitz.Page) or hasattr(page, "get_text")

    def extract(self, page: Any) -> PageResult:
        text = page.get_text() or ""
        stripped = text.strip()
        tables: List[List[List[str]]] = []

        # Attempt PyMuPDF built-in table finder if available
        if hasattr(page, "find_tables"):
            try:
                tf = page.find_tables()
                for t in getattr(tf, "tables", []) or []:
                    extracted = t.extract()
                    if extracted:
                        tables.append([[str(c or "").strip() for c in row] for row in extracted])
            except Exception:
                pass

        # Estimate confidence from text yield and printable character ratio
        if not stripped:
            conf = 0.05
        else:
            printable = sum(1 for ch in stripped if ch.isprintable() and not ch.isspace())
            ratio = printable / max(len(stripped), 1)
            length_score = min(1.0, len(stripped) / 250.0)
            conf = round(max(0.15, min(0.98, 0.35 + 0.45 * length_score + 0.18 * ratio)), 3)

        return PageResult(
            text=text,
            tables=tables,
            confidence=conf,
            method=self.name,
        )
