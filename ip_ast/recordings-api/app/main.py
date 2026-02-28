from __future__ import annotations

import os
import re
import wave
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse, JSONResponse

app = FastAPI(title="Recordings API", version="1.0")

RECORDINGS_DIR = Path(os.getenv("RECORDINGS_DIR", "/recordings")).resolve()

# Пример имени файла:
# call-182131-1771179691.6-1001-to-1002.wav
FILENAME_RE = re.compile(
    r"^call-(?P<hms>\d{6})-(?P<epoch>\d+(?:\.\d+)?)-(?P<src>.+?)-to-(?P<dst>.+?)\.wav$"
)

def _safe_resolve(rel_id: str) -> Path:
    # rel_id вида: 2026/02/15/call-....wav
    rel = Path(rel_id)
    if rel.is_absolute():
        raise HTTPException(400, "Absolute paths are not allowed")

    # запрет '..'
    if ".." in rel.parts:
        raise HTTPException(400, "Invalid path")

    p = (RECORDINGS_DIR / rel).resolve()
    if not str(p).startswith(str(RECORDINGS_DIR) + os.sep) and p != RECORDINGS_DIR:
        raise HTTPException(400, "Invalid path")

    if not p.exists() or not p.is_file():
        raise HTTPException(404, "Recording not found")

    # только wav
    if p.suffix.lower() != ".wav":
        raise HTTPException(400, "Only .wav is supported")

    return p

def _wav_duration_sec(p: Path) -> Optional[float]:
    try:
        with wave.open(str(p), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate <= 0:
                return None
            return frames / float(rate)
    except Exception:
        return None

def _parse_meta(rel_path: Path) -> Dict[str, Any]:
    # rel_path: 2026/02/15/call-...wav
    d: Dict[str, Any] = {
        "id": rel_path.as_posix(),
        "date_path": None,
        "ts": None,
        "from": None,
        "to": None,
        "size": None,
        "duration_sec": None,
        "filename": rel_path.name,
    }

    parts = rel_path.parts
    if len(parts) >= 4:
        # YYYY/MM/DD/filename
        yyyy, mm, dd = parts[-4], parts[-3], parts[-2]
        d["date_path"] = f"{yyyy}-{mm}-{dd}"

    m = FILENAME_RE.match(rel_path.name)
    if m and d["date_path"]:
        hms = m.group("hms")  # HHMMSS
        src = m.group("src")
        dst = m.group("dst")
        d["from"] = src
        d["to"] = dst
        try:
            ts = datetime.strptime(f'{d["date_path"]} {hms}', "%Y-%m-%d %H%M%S")
            d["ts"] = ts.isoformat()
        except Exception:
            pass

    return d

def _iter_recordings(base: Path) -> List[Path]:
    if not base.exists():
        return []
    return sorted([p for p in base.rglob("*.wav") if p.is_file()])

@app.get("/health")
def health():
    return {"ok": True, "recordings_dir": str(RECORDINGS_DIR)}

@app.get("/api/recordings")
def list_recordings(
    q: Optional[str] = Query(default=None, description="Substring filter (id/from/to/filename)"),
    date_from: Optional[str] = Query(default=None, description="YYYY-MM-DD (inclusive)"),
    date_to: Optional[str] = Query(default=None, description="YYYY-MM-DD (inclusive)"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    files = _iter_recordings(RECORDINGS_DIR)

    # фильтр по дате (по папкам YYYY/MM/DD)
    def in_date_range(rel: Path) -> bool:
        if not (date_from or date_to):
            return True
        parts = rel.parts
        if len(parts) < 4:
            return False
        yyyy, mm, dd = parts[-4], parts[-3], parts[-2]
        try:
            d = datetime.strptime(f"{yyyy}-{mm}-{dd}", "%Y-%m-%d").date()
        except Exception:
            return False
        if date_from:
            df = datetime.strptime(date_from, "%Y-%m-%d").date()
            if d < df:
                return False
        if date_to:
            dt = datetime.strptime(date_to, "%Y-%m-%d").date()
            if d > dt:
                return False
        return True

    items: List[Dict[str, Any]] = []
    for p in files:
        rel = p.relative_to(RECORDINGS_DIR)
        if not in_date_range(rel):
            continue

        meta = _parse_meta(rel)
        # q фильтр
        if q:
            qq = q.lower()
            hay = " ".join([
                meta.get("id") or "",
                meta.get("filename") or "",
                meta.get("from") or "",
                meta.get("to") or "",
                meta.get("ts") or "",
            ]).lower()
            if qq not in hay:
                continue

        meta["size"] = p.stat().st_size
        meta["duration_sec"] = _wav_duration_sec(p)
        items.append(meta)

    # сортировка: новые сверху (по ts если есть, иначе по mtime)
    def sort_key(x: Dict[str, Any]) -> Tuple[int, float]:
        if x.get("ts"):
            try:
                dt = datetime.fromisoformat(x["ts"])
                return (0, dt.timestamp())
            except Exception:
                pass
        # fallback
        try:
            rel = Path(x["id"])
            fp = (RECORDINGS_DIR / rel)
            return (1, fp.stat().st_mtime)
        except Exception:
            return (2, 0.0)

    items.sort(key=sort_key, reverse=True)

    total = len(items)
    items = items[offset: offset + limit]

    return {"items": items, "total": total, "limit": limit, "offset": offset}

def _parse_range(range_header: str, file_size: int) -> Optional[Tuple[int, int]]:
    # "bytes=start-end"
    m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
    if not m:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if start_s == "" and end_s == "":
        return None

    if start_s == "":
        # suffix bytes: last N bytes
        length = int(end_s)
        if length <= 0:
            return None
        start = max(0, file_size - length)
        end = file_size - 1
        return (start, end)

    start = int(start_s)
    if end_s == "":
        end = file_size - 1
    else:
        end = int(end_s)

    if start < 0 or end < start:
        return None
    if start >= file_size:
        return None
    end = min(end, file_size - 1)
    return (start, end)

def _file_stream(path: Path, start: int, end: int, chunk_size: int = 1024 * 256):
    with path.open("rb") as f:
        f.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            chunk = f.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk

@app.get("/api/recordings/{rec_id:path}/stream")
async def stream_recording(rec_id: str, request: Request):
    p = _safe_resolve(rec_id)
    size = p.stat().st_size
    range_header = request.headers.get("range")

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": "audio/wav",
    }

    if range_header:
        r = _parse_range(range_header, size)
        if not r:
            # некорректный Range
            return JSONResponse(status_code=416, content={"detail": "Invalid Range"})
        start, end = r
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(end - start + 1)
        return StreamingResponse(
            _file_stream(p, start, end),
            status_code=206,
            headers=headers,
        )

    headers["Content-Length"] = str(size)
    return StreamingResponse(_file_stream(p, 0, size - 1), headers=headers)

@app.get("/api/recordings/{rec_id:path}/download")
def download_recording(rec_id: str):
    p = _safe_resolve(rec_id)
    size = p.stat().st_size
    headers = {
        "Content-Type": "audio/wav",
        "Content-Disposition": f'attachment; filename="{p.name}"',
        "Content-Length": str(size),
    }
    return StreamingResponse(_file_stream(p, 0, size - 1), headers=headers)
