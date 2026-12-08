---
name: youtube-browser-research
description: >-
  Watch, inspect, and extract knowledge from YouTube videos and web documentation using the
  user's browser plus zero-key local transcript/metadata tools (youtube-transcript-api + yt-dlp)
  strictly inside C:\Projects\Chanteh. Use when researching tutorials, technical
  walkthroughs, architecture talks, or web pages without paid APIs.
---

# YouTube Viewing & Browser Research Skill

Synthesized from verified open-source tools (`jdepoix/youtube-transcript-api`, `ZeroPointRepo/youtube-skills`, `michalparkola/tapestry-skills`, `yt-dlp/yt-dlp`) and live browser testing on `youtube.com`.

## 1. Choosing the Right Inspection Mode

| Need | Best Mode | Cost |
|---|---|---|
| Fast transcript + chapters + metadata of a YouTube video | Run `./scripts/yt_inspect.py` (uses `youtube-transcript-api` + `yt-dlp --dump-single-json`) or the `chanteh-research` MCP `youtube_transcript` tool | Free, zero key |
| Visually watching video frames, UI demos, code on screen, or interactive transcript panel | Delegate to the built-in `browser` subagent (`Model: "flash"`) to open `https://www.youtube.com/watch?v=...`, verify frames visually, expand chapters, and click `"Show transcript"` | Free, user's browser |
| Reading JS-rendered docs, GitHub topic pages, or live web apps | Delegate to `browser` subagent (and verify origins against `BROWSER_HOST_FACTS`) | Free, user's browser |

## 2. Local YouTube Transcript & Chapter Inspector (`scripts/yt_inspect.py`)

Strictly inside `C:\Projects\Chanteh` (zero files saved externally):

```powershell
# Fetch clean timestamped transcript (auto-prefers fa/en, falls back to any available language)
.\venv\Scripts\python.exe -B .agent\skills\youtube-browser-research\scripts\yt_inspect.py transcript https://www.youtube.com/watch?v=VIDEO_ID --lang en,fa

# Fetch title, channel, duration, description, and chapters without downloading video bytes
.\venv\Scripts\python.exe -B .agent\skills\youtube-browser-research\scripts\yt_inspect.py info https://www.youtube.com/watch?v=VIDEO_ID
```

## 3. Honest Research & Containment Rules

- Never fabricate transcript text, chapters, or visual frames if captions are disabled or a page is blocked.
- Never attempt to bypass CAPTCHAs, sign-in walls, or bot checks; report any restriction plainly.
- Always keep any downloaded references, notes, or temporary frames strictly inside `C:\Projects\Chanteh` and clean `temp/` after verification.
