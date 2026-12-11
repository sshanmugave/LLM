# Extraction Engine Benchmark Report

- **PDFs Evaluated**: GAD 1 (1) 1.pdf, GAD 1 (2) 1.pdf, MCW P&P 1.pdf
- **Available Engines**: text_layer, rapid_ocr
- **Skipped (Not Installed / Offline)**: paddle_ocr, easy_ocr, tesseract_ocr, local_vlm

| Engine | Pages | Text Accuracy | Table Cell Accuracy | Sec / Page | Avg Confidence |
|---|---:|---|---|---:|---:|
| `text_layer` | 3 | N/A (yield=19091 chars) | N/A (no GT) | 18.294s | 0.949 |
| `rapid_ocr` | 3 | N/A (yield=13900 chars) | N/A (no GT) | 29.575s | 0.920 |
