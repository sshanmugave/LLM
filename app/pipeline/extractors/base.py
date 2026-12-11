from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, List
import fitz


@dataclass
class PageResult:
    """Standardized extraction output returned by all pluggable page extractors."""
    text: str
    tables: List[List[List[str]]] = field(default_factory=list)
    confidence: float = 0.0
    method: str = "unknown"
    warnings: List[str] = field(default_factory=list)


def render_page_png_bytes(page: fitz.Page, dpi: int = 150) -> bytes:
    """Shared helper to render a PyMuPDF page into PNG bytes for OCR/VLM engines."""
    zoom = dpi / 72.0
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
    return pix.tobytes("png")


def detect_gpu_available() -> bool:
    """Gracefully checks whether a CUDA GPU is available without failing if torch is absent."""
    try:
        import torch
        return bool(torch.cuda.is_available())
    except Exception:
        return False


class BaseExtractor(ABC):
    """Base interface for pluggable per-page extraction engines."""

    name: str = "base"

    @abstractmethod
    def is_available(self) -> bool:
        """Returns True if the underlying engine/binary/service is ready."""

    @abstractmethod
    def supports(self, page: Any) -> bool:
        """Returns True if this extractor can process the given page object."""

    @abstractmethod
    def extract(self, page: Any) -> PageResult:
        """Extracts text and tables from a page and returns a PageResult."""
