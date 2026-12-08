"""Zero-key YouTube transcript & metadata inspector strictly for Chanteh research."""
from __future__ import annotations

import argparse
import json
import re
import sys
from urllib.parse import parse_qs, urlparse


def extract_video_id(url_or_id: str) -> str:
    s = (url_or_id or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    u = urlparse(s)
    if u.netloc.endswith("youtu.be"):
        vid = u.path.strip("/").split("/")[0]
        if vid:
            return vid
    qs = parse_qs(u.query)
    if "v" in qs and qs["v"]:
        return qs["v"][0]
    m = re.search(r"/(?:shorts|embed|live)/([A-Za-z0-9_-]{11})", u.path)
    if m:
        return m.group(1)
    raise ValueError(f"Could not extract YouTube video ID from: {url_or_id}")


def fetch_transcript(url_or_id: str, langs: list[str], max_chars: int = 12000) -> dict:
    from youtube_transcript_api import YouTubeTranscriptApi

    vid = extract_video_id(url_or_id)
    api = YouTubeTranscriptApi()
    tlist = api.list(vid)
    chosen = None
    try:
        chosen = tlist.find_transcript(langs)
    except Exception:
        chosen = next(iter(tlist), None)
    if chosen is None:
        return {"video_id": vid, "available": False, "error": "No transcripts available"}
    snippets = chosen.fetch()
    lines = []
    total = 0
    for sn in snippets:
        start = int(getattr(sn, "start", 0))
        mm, ss = divmod(start, 60)
        text = str(getattr(sn, "text", "")).replace("\n", " ").strip()
        row = f"[{mm:02d}:{ss:02d}] {text}"
        if total + len(row) > max_chars:
            lines.append("... [truncated]")
            break
        lines.append(row)
        total += len(row) + 1
    return {
        "video_id": vid,
        "available": True,
        "language": getattr(chosen, "language", ""),
        "language_code": getattr(chosen, "language_code", ""),
        "is_generated": bool(getattr(chosen, "is_generated", False)),
        "line_count": len(lines),
        "transcript": "\n".join(lines),
    }


def fetch_info(url_or_id: str) -> dict:
    import yt_dlp

    vid = extract_video_id(url_or_id)
    url = f"https://www.youtube.com/watch?v={vid}"
    opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    chapters = [
        {"start": int(c.get("start_time", 0)), "title": c.get("title", "")}
        for c in (info.get("chapters") or [])
    ]
    return {
        "video_id": vid,
        "url": url,
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "duration_seconds": info.get("duration"),
        "upload_date": info.get("upload_date"),
        "view_count": info.get("view_count"),
        "chapters": chapters,
        "description_preview": (info.get("description") or "")[:1200],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Chanteh zero-key YouTube inspector")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_tr = sub.add_parser("transcript")
    p_tr.add_argument("target")
    p_tr.add_argument("--lang", default="en,fa")
    p_tr.add_argument("--max-chars", type=int, default=8000)

    p_in = sub.add_parser("info")
    p_in.add_argument("target")

    args = parser.parse_args()
    if args.cmd == "transcript":
        langs = [x.strip() for x in args.lang.split(",") if x.strip()]
        out = fetch_transcript(args.target, langs, max_chars=args.max_chars)
    else:
        out = fetch_info(args.target)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
