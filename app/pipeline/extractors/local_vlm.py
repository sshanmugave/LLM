import base64
import json
from typing import Any, Optional
from urllib.parse import urlparse
import requests

from app.config import VLM_BASE_URL, VLM_MODEL, VLM_PROVIDER
from app.database import log_event
from app.pipeline.extractors.base import BaseExtractor, PageResult, render_page_png_bytes


def _is_localhost_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


class LocalVLMExtractor(BaseExtractor):
    """
    Local-only Vision Language Model adapter (Ollama or llama.cpp).
    Strictly enforces localhost-only endpoints so no drawing data ever leaves the machine.
    """

    name = "local_vlm"

    def __init__(
        self,
        provider: str = VLM_PROVIDER,
        base_url: str = VLM_BASE_URL,
        model: str = VLM_MODEL,
    ) -> None:
        self.provider = provider
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._checked = False
        self._available = False

    def is_available(self) -> bool:
        if self._checked:
            return self._available
        self._checked = True

        if not _is_localhost_url(self.base_url):
            log_event("WARNING", "EXTRACTORS", f"LocalVLM blocked non-localhost URL: {self.base_url}")
            self._available = False
            return False

        try:
            probe_url = f"{self.base_url}/api/tags" if self.provider == "ollama" else f"{self.base_url}/v1/models"
            resp = requests.get(probe_url, timeout=0.6)
            if resp.status_code == 200:
                if self.provider == "ollama":
                    models = [m.get("name", "") for m in resp.json().get("models", [])]
                    if any(self.model.split(":")[0] in m for m in models):
                        self._available = True
                        return True
                    log_event("INFO", "EXTRACTORS", f"Ollama running, but VLM model '{self.model}' not pulled; skipping VLM.")
                else:
                    self._available = True
                    return True
        except Exception as e:
            log_event("INFO", "EXTRACTORS", f"Local VLM ({self.provider} @ {self.base_url}) not running (skipped gracefully): {e}")

        self._available = False
        return False

    def supports(self, page: Any) -> bool:
        return self.is_available() and hasattr(page, "get_pixmap")

    def extract(self, page: Any) -> PageResult:
        if not self.is_available():
            return PageResult(text="", confidence=0.0, method=self.name, warnings=["Local VLM unavailable"])

        png_bytes = render_page_png_bytes(page, dpi=150)
        b64 = base64.b64encode(png_bytes).decode("ascii")
        prompt = (
            "Extract all engineering text, section labels (e.g. Section 1-1), dimensions, "
            "and table rows visible on this CAD drawing page. Return JSON with keys 'text' and 'tables'."
        )

        try:
            if self.provider == "ollama":
                resp = requests.post(
                    f"{self.base_url}/api/generate",
                    json={"model": self.model, "prompt": prompt, "images": [b64], "stream": False},
                    timeout=30.0,
                )
                raw = resp.json().get("response", "") if resp.status_code == 200 else ""
            else:
                resp = requests.post(
                    f"{self.base_url}/v1/chat/completions",
                    json={
                        "model": self.model,
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": prompt},
                                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                                ],
                            }
                        ],
                    },
                    timeout=30.0,
                )
                choices = resp.json().get("choices", []) if resp.status_code == 200 else []
                raw = choices[0]["message"]["content"] if choices else ""

            parsed_tables = []
            extracted_text = raw
            try:
                obj = json.loads(raw)
                extracted_text = obj.get("text", raw)
                parsed_tables = obj.get("tables", [])
            except Exception:
                pass

            conf = 0.78 if extracted_text.strip() else 0.1
            return PageResult(
                text=extracted_text,
                tables=parsed_tables,
                confidence=conf,
                method=f"{self.name}:{self.model}",
            )
        except Exception as e:
            log_event("WARNING", "EXTRACTORS", f"Local VLM extraction error: {e}")
            return PageResult(text="", confidence=0.0, method=self.name, warnings=[str(e)])
