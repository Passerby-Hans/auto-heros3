# -*- coding: utf-8 -*-
"""Vision helpers: screenshot OCR (rapidocr, zh) for UI reading.

2026-12-03: the retired ``rapidocr-onnxruntime`` package declared ``Requires-Python <3.13`` and
was incompatible with this project's Python 3.14 runtime (``uv pip check`` failure).  Migrated to
``rapidocr==3.10.0`` (``Requires-Python >=3.8,<4``); its ``RapidOCR`` returns a
``RapidOCROutput(boxes, txts, scores)`` object instead of the old ``(rows, elapse)`` tuple.
"""
from __future__ import annotations
from functools import lru_cache


@lru_cache(maxsize=1)
def _ocr():
    from rapidocr import RapidOCR
    return RapidOCR()


def _rows(result):
    """Normalise an OCR result to ``(text, x, y, conf)`` top-left tuples."""
    if result is None:
        return []
    boxes = getattr(result, 'boxes', None)
    txts = getattr(result, 'txts', None)
    if boxes is not None and txts is not None:
        scores = getattr(result, 'scores', None) or [None] * len(txts)
        rows = []
        for box, text, score in zip(boxes, txts, scores):
            try:
                x, y = int(box[0][0]), int(box[0][1])
            except (TypeError, IndexError, ValueError):
                continue
            rows.append((str(text), x, y, float(score) if score is not None else 0.0))
        return rows
    # Defensive fallback for callers that still pass the pre-3.0 (rows, elapse) tuple.
    legacy = result[0] if isinstance(result, tuple) and result else None
    return [(str(t), int(b[0][0]), int(b[0][1]), float(c)) for b, t, c in (legacy or [])]


def ocr_image(path_or_array):
    """-> list of (text, x, y, conf) top-left coords."""
    return _rows(_ocr()(path_or_array))


def ocr_screen(hwnd):
    from agent.h3.capture import grab
    import numpy as np
    img = np.asarray(grab(hwnd).convert('RGB'))
    return _rows(_ocr()(img))


def find_text(items, keyword):
    """First OCR hit whose text contains keyword -> (x, y)."""
    for t, x, y, c in items:
        if keyword in t:
            return x, y
    return None


if __name__ == '__main__':
    from agent.h3.capture import h3_hwnds
    hwnd = h3_hwnds()[0][0]
    for t, x, y, c in ocr_screen(hwnd):
        print(f'y={y:3d} x={x:3d} conf={c:.2f}  {t}')
