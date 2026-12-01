"""ClipPulse — Direct & Batch Short-Video Link Resolver Backend.

Provides:
  - GET  /api/health         : Health check
  - POST /api/resolve        : Resolve 1–20 TikTok / Douyin / direct MP4 URLs (short links auto-expanded)
  - GET  /api/media/{token}  : Token-scoped CORS video streaming proxy (no open SSRF)
  - GET  /                   : Serves built index.html when present (all-in-one deployment)
"""
from __future__ import annotations

import asyncio
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

APP_ROOT = Path(__file__).resolve().parent.parent
INDEX_HTML = APP_ROOT / "index.html"

app = FastAPI(title="ClipPulse Resolver", version="2.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

TOKEN_TTL_SEC = 900
MAX_BATCH = 20
MAX_MEDIA_BYTES = 120 * 1024 * 1024  # 120 MB safety cap

# token -> {"url": str, "headers": dict[str, str], "exp": float, "filename": str}
MEDIA_TOKENS: dict[str, dict[str, Any]] = {}

URL_RE = re.compile(r"https?://[^\s<>\"'，。！、）)】]+", re.I)
DIRECT_VIDEO_RE = re.compile(r"\.(mp4|mov|webm|m4v)(\?|$)", re.I)
TIKTOK_HOST_RE = re.compile(r"(^|\.)tiktok\.com$", re.I)
DOUYIN_HOST_RE = re.compile(r"(^|\.)(douyin|iesdouyin)\.com$", re.I)


class ResolveRequest(BaseModel):
    urls: list[str] = Field(..., min_length=1, max_length=MAX_BATCH)


def _prune_tokens() -> None:
    now = time.time()
    expired = [k for k, v in MEDIA_TOKENS.items() if v["exp"] < now]
    for k in expired:
        MEDIA_TOKENS.pop(k, None)


def _register_media(video_url: str, headers: dict[str, str] | None, filename: str) -> str:
    _prune_tokens()
    token = secrets.token_urlsafe(18)
    MEDIA_TOKENS[token] = {
        "url": video_url,
        "headers": headers or {},
        "filename": filename,
        "exp": time.time() + TOKEN_TTL_SEC,
    }
    return token


def _extract_first_url(raw: str) -> str | None:
    m = URL_RE.search(raw or "")
    if not m:
        return None
    return m.group(0).rstrip("/.,;!?")


def _detect_platform(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if TIKTOK_HOST_RE.search(host):
        return "tiktok"
    if DOUYIN_HOST_RE.search(host):
        return "douyin"
    if DIRECT_VIDEO_RE.search(url):
        return "direct"
    return "other"


def _resolve_with_ytdlp(url: str) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 18,
        "format": "best[ext=mp4][vcodec!=none][acodec!=none]/best[ext=mp4]/best",
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
        },
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise RuntimeError("未获取到视频信息")
    if "entries" in info and info["entries"]:
        info = info["entries"][0]

    stream_url = info.get("url")
    req_headers = dict(info.get("http_headers") or {})
    if not stream_url and info.get("formats"):
        mp4s = [
            f for f in info["formats"]
            if f.get("url") and f.get("ext") == "mp4" and f.get("vcodec") not in (None, "none")
        ]
        chosen = mp4s[-1] if mp4s else info["formats"][-1]
        stream_url = chosen.get("url")
        req_headers.update(chosen.get("http_headers") or {})

    if not stream_url:
        raise RuntimeError("未能提取到可播放的视频流地址")

    return {
        "video_url": stream_url,
        "headers": req_headers,
        "title": (info.get("description") or info.get("title") or "").strip()[:400],
        "author": (info.get("uploader") or info.get("creator") or "").strip()[:80],
        "duration": info.get("duration"),
        "width": info.get("width"),
        "height": info.get("height"),
        "id": str(info.get("id") or ""),
        "webpage_url": info.get("webpage_url") or url,
    }


async def _resolve_tiktok_fallback(url: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        r = await client.post("https://www.tikwm.com/api/", data={"url": url, "hd": 1})
        r.raise_for_status()
        data = r.json()
        if data.get("code") != 0 or not data.get("data"):
            raise RuntimeError(data.get("msg") or "TikTok 解析未返回视频流")
        d = data["data"]
        play = d.get("hdplay") or d.get("play")
        if not play:
            raise RuntimeError("未获取到视频流")
        return {
            "video_url": play,
            "headers": {"User-Agent": "Mozilla/5.0"},
            "title": (d.get("title") or "").strip()[:400],
            "author": ((d.get("author") or {}).get("nickname") or "").strip()[:80],
            "duration": d.get("duration"),
            "width": None,
            "height": None,
            "id": str(d.get("id") or ""),
            "webpage_url": url,
        }


async def _resolve_one(raw_input: str, base_url: str) -> dict[str, Any]:
    url = _extract_first_url(raw_input)
    if not url:
        return {"input": raw_input, "ok": False, "error": "未识别到有效链接"}

    plat = _detect_platform(url)
    try:
        if plat == "direct":
            fname = os.path.basename(urlparse(url).path) or "video.mp4"
            token = _register_media(url, {"User-Agent": "Mozilla/5.0"}, fname)
            return {
                "input": raw_input,
                "ok": True,
                "platform": "direct",
                "id": "",
                "url": url,
                "title": fname,
                "author": "",
                "duration": None,
                "media_url": f"{base_url}/api/media/{token}",
            }

        if plat not in ("tiktok", "douyin"):
            return {"input": raw_input, "ok": False, "error": "暂仅支持 TikTok、抖音链接或 MP4/MOV 直链"}

        try:
            meta = await asyncio.to_thread(_resolve_with_ytdlp, url)
        except Exception as primary_err:
            if plat == "tiktok":
                meta = await _resolve_tiktok_fallback(url)
            else:
                raise primary_err

        fname = f"{plat}_{meta.get('id') or 'video'}.mp4"
        token = _register_media(meta["video_url"], meta.get("headers"), fname)
        return {
            "input": raw_input,
            "ok": True,
            "platform": plat,
            "id": meta.get("id") or "",
            "url": meta.get("webpage_url") or url,
            "title": meta.get("title") or "",
            "author": meta.get("author") or "",
            "duration": meta.get("duration"),
            "width": meta.get("width"),
            "height": meta.get("height"),
            "media_url": f"{base_url}/api/media/{token}",
        }
    except Exception as exc:
        msg = str(exc).strip().splitlines()[0][:160]
        return {"input": raw_input, "ok": False, "platform": plat, "url": url, "error": msg or "解析失败"}


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "service": "clippulse-resolver", "max_batch": MAX_BATCH}


@app.post("/api/resolve")
async def resolve_links(req: ResolveRequest, request: Request) -> dict[str, Any]:
    base_url = str(request.base_url).rstrip("/")
    sem = asyncio.Semaphore(3)

    async def bounded(raw: str) -> dict[str, Any]:
        async with sem:
            return await _resolve_one(raw, base_url)

    results = await asyncio.gather(*(bounded(u) for u in req.urls[:MAX_BATCH]))
    ok_count = sum(1 for r in results if r.get("ok"))
    return {"total": len(results), "ok_count": ok_count, "items": results}


@app.get("/api/media/{token}")
async def proxy_media(token: str):
    _prune_tokens()
    entry = MEDIA_TOKENS.get(token)
    if not entry:
        raise HTTPException(status_code=404, detail="视频临时链接已过期，请重新解析")

    upstream_url = entry["url"]
    headers = dict(entry.get("headers") or {})
    headers.setdefault(
        "User-Agent",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    )

    client = httpx.AsyncClient(timeout=45.0, follow_redirects=True)
    req = client.build_request("GET", upstream_url, headers=headers)
    resp = await client.send(req, stream=True)
    if resp.status_code >= 400:
        await resp.aclose()
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"拉取视频流失败（HTTP {resp.status_code}）")

    content_type = resp.headers.get("content-type") or "video/mp4"
    if "octet-stream" in content_type:
        content_type = "video/mp4"

    async def gen():
        total = 0
        try:
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                total += len(chunk)
                if total > MAX_MEDIA_BYTES:
                    break
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    out_headers = {
        "Cache-Control": "no-store",
        "Content-Disposition": f'inline; filename="{entry["filename"]}"',
    }
    if resp.headers.get("content-length"):
        out_headers["Content-Length"] = resp.headers["content-length"]

    return StreamingResponse(gen(), media_type=content_type, headers=out_headers)


@app.get("/")
async def serve_index():
    if INDEX_HTML.exists():
        return FileResponse(INDEX_HTML, media_type="text/html; charset=utf-8")
    return {"ok": True, "message": "ClipPulse Resolver API is running. Use POST /api/resolve."}
