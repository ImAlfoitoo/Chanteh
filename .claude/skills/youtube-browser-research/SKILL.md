---
name: youtube-browser-research
description: Watch and inspect YouTube tutorials and web docs via the user's browser plus zero-key local youtube-transcript-api and yt-dlp scripts inside Chanteh.
---

# YouTube & Browser Research

- Fast transcript/chapters: `.\venv\Scripts\python.exe -B .agent\skills\youtube-browser-research\scripts\yt_inspect.py transcript|info <url>` or `chanteh-research` MCP server.
- Visual playback/frames/UI demos: delegate to `browser` subagent (`Model: "flash"`) and verify against `BROWSER_HOST_FACTS`.
- Never bypass CAPTCHAs or fabricate unavailable captions; keep all outputs strictly inside `C:\Projects\Chanteh`.
