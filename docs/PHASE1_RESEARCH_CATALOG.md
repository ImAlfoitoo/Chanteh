# Phase 1 Research Catalog — Browser-Verified Repos, Skills, Docs & MCPs

Strict containment: all files, skills, libraries, and MCP servers live strictly inside `C:\Projects\Chanteh`.
Collected gradually across **4 browser research batches** (zero paid APIs, zero fabricated results).

---

## Summary Counts (203 Browser-Verified Items)

| Batch | Category | Verified Items | Host-Verified Origins |
|---|---|---:|---|
| Batch 1 | Official Telegram Bot Documentation (`core.telegram.org`) | 4 | `https://core.telegram.org` |
| Batch 2 | GitHub Repos: aiogram/Telegram Bots (31), Media/Downloaders/Quality/PDF/QR (43), Crypto/Gold/Iranian Market (31) | 105 | `https://github.com` |
| Batch 3 | GitHub Repos: Agent Skills (20), Vision / "Eyes" (17), YouTube Skills & MCPs (18), Official & Top Free MCP Servers (27) | 82 | `https://github.com` |
| Batch 4 | Live YouTube Technical Tutorials (6), Additional Core GitHub Repos (5), Official Docs Website (`ffmpeg.org`) | 12 | `https://www.youtube.com`, `https://github.com`, `https://ffmpeg.org` |
| **Total** | **Gradual Verified Discovery** | **203** | *(see honest friction notes below)* |

### Honest Friction / Block Notes Observed
- `https://github.com/topics/telegram-bot?l=python&o=desc&s=stars` returned **HTTP 404** on GitHub → replaced transparently with GitHub repository search (`topic:telegram-bot language:Python`).
- `https://github.com/topics/crypto-price-bot?o=desc&s=stars` had only **1** public repo → supplemented via `topics/crypto-price-api` and Python repo search.
- `https://docs.aiogram.dev` appeared in `blocked_origins` on one browser step (`BROWSER_HOST_FACTS`), so `aiogram 3.34.0` details were cross-verified directly from `https://github.com/aiogram/aiogram` (host-verified) and local `./venv`.
- One obvious SEO-spam repo under `topics/audio-enhancement` was filtered out.
- YouTube (`https://www.youtube.com/watch?v=n7joFjOBWKw`) loaded cleanly with live video frame rendering, 10 chapters, and full `"Show transcript"` panel (zero CAPTCHA, consent wall, or sign-in gate).

---

## 1. Official Telegram Bot Docs (Batch 1 — 4 Pages)
1. `https://core.telegram.org/bots` — Platform overview, Bot API 10.5 intro, Mini Apps, Payments, Business Mode.
2. `https://core.telegram.org/bots/features` — Keyboards, deep linking, commands, Stars/payments, rich messages, custom emojis, BotFather UX.
3. `https://core.telegram.org/bots/api` — **Bot API 10.5** (Nov 22, 2026: `setMySettings`, `BotFullInfo`, `t.me/botinvite/...`; Bot API 10.4 HTML Widgets & ephemeral replies), exact file/text/caption/callback/rate limits.
4. `https://core.telegram.org/bots/tutorial` — Security, `.env` token hygiene, per-user FSM state, Test Bot API.

→ Synthesized into **`.agent/skills/telegram-bot-skill/SKILL.md`** + **`references/official-bot-api-10.5.md`** and **`.claude/skills/telegram-bot-skill/SKILL.md`**.

---

## 2. GitHub Open-Source Repositories (Batches 2, 3 & 4 — 192 Repos)

### A. Telegram Bots & `aiogram` 3 Ecosystem (31)
`aiogram/aiogram` (`v3.34.0`, Bot API 10.5), `BEDOLAGA-DEV/remnawave-bedolaga-telegram-bot`, `MasterGroosha/aiogram-3-guide`, `Tishka17/aiogram_dialog`, `DaniilDonskoy/Shop-bot`, `donbarbos/telegram-bot-template`, `erfjab/holderbot`, `mahenzon/aiogram-lessons`, `pluresque/awesome-aiogram`, `noXplode/aiogram_calendar`, `MasterGroosha/telegram-feedback-bot`, `MasterGroosha/my-id-bot`, `bomzheg/Shvatka`, `Latand/MedSyncWebApp`, `innightwolfsleep/llm_telegram_bot`, `freqtrade/freqtrade`, `tgbot-collection/YYeTsBot`, `eternnoir/pyTelegramBotAPI`, `nonebot/nonebot2`, `anasty17/mirror-leech-telegram-bot`, `n3d1117/chatgpt-telegram-bot`, `TeamUltroid/Ultroid`, `paulpierre/RasaGPT`, `CodeXBotz/File-Sharing-Bot`, `Rongronggg9/RSS-to-Telegram-Bot`, `whittlem/pycryptobot`, `vasusen-code/SaveRestrictedContentBot`, `aahnik/tgcf`, `artyshko/smd`, `emby-keeper/emby-keeper`, `TeamYukki/YukkiMusicBot`.

### B. Media Downloaders, Quality Enhancement, PDF, QR & Whisper (48)
- **Downloaders (13):** `yt-dlp/yt-dlp` (`2026.11.23`, `curl-cffi 0.17.0`), `JunkFood02/Seal`, `anefzaoui/misterdownloadmanager`, `alexta69/metube`, `tonhowtf/omniget`, `abus-aikorea/voice-pro`, `deniscerri/ytdlnis`, `nexmoe/VidBee`, `aandrew-me/ytDownloader`, `oop7/YTSage`, `amir1376/ab-download-manager` (`v1.11.4`), `JuanBindez/pytubefix` (`11.2.2`), `mikf/gallery-dl` (`v1.32.21`).
- **Super-Resolution & Restoration (8):** `TencentARC/GFPGAN`, `xinntao/Real-ESRGAN`, `sczhou/CodeFormer`, `XPixelGroup/BasicSR`, `PaddlePaddle/PaddleGAN`, `Fanghua-Yu/SUPIR`, `JingyunLiang/SwinIR`, `nagadomi/nunif`.
- **Audio Enhancement & ASR (10):** `omeryusufyagci/fast-music-remover`, `Briclyaz/NLSound`, `shahules786/mayavoz`, `AlLHHH/ALH-Pro`, `madhavmk/Noise2Noise-audio_denoising_without_clean_training_data`, `daly001987/hear-media-tool`, `mohamedsadiqaguenaou/NoMusic`, `matthewmcq/upscalemp3_v2`, `OutOfAmine/ai-voice-studio`, `SYSTRAN/faster-whisper` (`1.2.1`).
- **PDF Compression (8):** `unidoc/unipdf`, `24eme/signaturepdf`, `chinmay-sawant/gopdfsuit`, `OpenToolKit/CompressPDF`, `deminimis/minimalpdfcompress`, `internetarchive/archive-pdf-tools`, `hkdb/Densify`, `hkdb/cpdf`.
- **QR & Barcodes (9):** `x-hw/amazing-qr`, `sdushantha/wifi-password`, `scito/extract_otp_secrets`, `sdushantha/qr-filetransfer`, `heuer/segno`, `Eric-Canas/QReader`, `Edinburgh-Genome-Foundry/blabel`, `Eric-Canas/qrdet`, `zxing-cpp/zxing-cpp`.

### C. Free/Keyless Crypto, Gold, Metals & Iranian Market APIs (31)
- **Nobitex (11):** `sepehr071/iran-crypto-mcp`, `farhadmpr/CryptoNotify`, `nekofar/nobitex-api-php-client`, `nekofar/nobitex-api-dart-client`, `avangardistic/Nobitex-Quant-System`, `nekofar/nobitex-api-openapi-specs`, `mehrdadmb2/ArzPulse`, `jalaljaleh/Nobitex.Net`, `alimogh/Nobitext_`, `heppycat/nobitex`, `alimogh/nobitex-python-wrapper`.
- **TGJU / Iranian Gold & FX (10):** `BlackIQ/tgju-api`, `iran-market/iran-market.github.io`, `sabernoori/tgju-live-prices-api`, `alisadeghiaghili/MultiRateScrapper`, `Fazel94/yfinance-ir`, `amiranmanesh/tgju-api-go`, `karimialireza405/arzman-app`, `mobin-mn/tgju-market-data`, `AmirHosseinMoloudi/tgju-org-exchange-rate-scraper`, `sepehr071/tgju-mcp`.
- **Crypto Price Bots (10):** `hschickdevs/Telegram-Crypto-Alerts`, `ebellocchia/telegram_crypto_price_bot`, `91DarioDev/CryptoTrackerBot`, `alberto-rota/CryptoWallet-TelegramBot`, `LordGhostX/telegram-crypto-tracker`, `nikit0ns/Prices_Of_Cryptocurrency_Bot`, `lytves/crypto-coins-info-bot-v2`, `OpenTekHub/cryptobot`, `bouncei/coingecko-listing-bot`, `amirhosein1324/telegram-varzesh3website-news-bots`.

### D. Agent Skills, Vision ("Eyes"), YouTube & Free Local MCP Servers (82)
- **Agent Skills (20):** `anthropics/skills` (19 official skills incl. `webapp-testing`, `mcp-builder`, `skill-creator`, `pdf`, `docx`), `morluto/rea`, `DietrichGebert/ponytail`, `Leonxlnx/taste-skill`, `addyosmani/agent-skills`, `pbakaus/impeccable`, `paperclipai/paperclip`, `nexu-io/open-design`, `tt-a1i/archify`, `heygen-com/hyperframes`, `career-ops-hq/career-ops`, `ComposioHQ/awesome-claude-skills`, `mvanhorn/last30days-skill`, `blader/humanizer`, `cathrynlavery/diagram-design`, `coreyhaines31/marketingskills`, `emilkowalski/skills`, `hesreallyhim/awesome-claude-code`, `K-Dense-AI/scientific-agent-skills`, `alibaba/open-code-review`.
- **Vision / "Eyes for the Agent" & Skill Hubs (17):** `obra/superpowers`, `Shubhamsaboo/awesome-llm-apps`, `sickn33/agentic-awesome-skills`, `vercel-labs/skills`, `VoltAgent/awesome-agent-skills`, `vercel-labs/agent-skills`, `liangdabiao/Seedance2-Storyboard-Generator`, `JochenYang/luma-mcp`, `988hj7tczd-oss/dsh-computer-use`, `iamr0s/ruto-phone-mcp`, `putervision/vision-memory-mcp`, `JonathanJude/openrouter-image-mcp`, `agentralabs/agentic-vision`, `amitpatole/agent-vision`, `lmtttt/deepseek-vision-mcp`, `kitlau86/agent-vision-mcp`, `hoainho/podium-mcp`.
- **YouTube Transcripts, Skills & MCPs (18):** `jdepoix/youtube-transcript-api`, `Jakeschincariol/youtube-agent-skill`, `joeseesun/qiaomu-anything-to-notebooklm`, `op7418/Youtube-clipper-skill`, `ZeroPointRepo/youtube-skills`, `AgriciDaniel/claude-youtube`, `zarazhangrui/youtube-to-ebook`, `michalparkola/tapestry-skills`, `ndg63276/alexa-youtube`, `dmhacker/alexa-youtube-skill`, `eat-pray-ai/yutu`, `ZubeidHendricks/youtube-mcp-server`, `kimtaeyoon83/mcp-server-youtube-transcript`, `anaisbetts/mcp-youtube`, `jkawamoto/mcp-youtube-transcript`, `anwerj/youtube-uploader-mcp`, `icraft2170/youtube-data-mcp-server`, `pauling-ai/youtube-mcp-server`.
- **Official & Free Local MCP Servers (27):** `modelcontextprotocol/servers`, `microsoft/playwright-mcp`, `browser-use/browser-use`, `google-gemini/gemini-cli`, `D4Vinci/Scrapling`, `koala73/worldmonitor`, `ruvnet/ruflo`, `upstash/context7`, `sansan0/TrendRadar`, `ChromeDevTools/chrome-devtools-mcp`, `DeusData/codebase-memory-mcp`, `bytedance/UI-TARS-desktop`, `DayuanJiang/next-ai-draw-io`, `github/github-mcp-server`, `mksglu/context-mode`, `oraios/serena`, `assafelovic/gpt-researcher`, `modelcontextprotocol/python-sdk`, `czlonkowski/n8n-mcp`, `1Panel-dev/MaxKB`, `xerj-org/xerj`, `Evil0ctal/Douyin_TikTok_Download_API`, `modelscope/FunASR`, `wanshuiyin/Auto-claude-code-research-in-sleep`, `microsoft/mcp-for-beginners`, `MODSetter/SurfSense`, `zhouxiaoka/autoclip`, `budtmo/docker-android`.

---

## 3. Live YouTube Tutorials & Docs Websites (Batch 4 — 7 Items)
- `https://www.youtube.com/watch?v=n7joFjOBWKw` — *Build a Telegram Bot the RIGHT Way (Python Aiogram 3)* (`Almaz | Coding`, `16:50`, 10 chapters, full transcript verified in browser + Python).
- `https://www.youtube.com/watch?v=ySlC9JIRf-0` — *Telegram BOT conception with Aiogram 3 in Python* (`pythonpyro`, `4:17`).
- `https://www.youtube.com/watch?v=5aARIkjY7H8` — *Database and Server Deployment for a Python Telegram Bot - Aiogram 3* (`$ sudo teach IT`, `52:00`).
- `https://www.youtube.com/watch?v=RzaLphz-j1Q` — *Python Telegram Bot from Scratch! | Aiogram Telegram Bot for Beginners* (`$ sudo teach IT`, `46:00`).
- `https://www.youtube.com/watch?v=cNb6WYNvxok` — *Telegram Bot in Python with aiogram 3 [Part 1]* (`Python Hub Studio`, `21:12`).
- `https://www.youtube.com/watch?v=wR5fEIayOdI` — *Creating an AutoREACTION Telegram BOT with Aiogram 3 in PYTHON* (`pythonpyro`, `3:32`).
- `https://ffmpeg.org/documentation.html` — Official FFmpeg CLI/filter/library documentation.

---

## 4. Adopted Inside `C:\Projects\Chanteh` (Zero Paid Keys, Strictly Contained)
1. **Packages installed into `./venv` (`--no-cache-dir`):** `mcp==2.3.0` (`modelcontextprotocol/python-sdk`), `youtube-transcript-api==1.2.5` (`jdepoix/youtube-transcript-api`).
2. **Skills created inside `.agent/skills/` (+ concise mirrors in `.claude/skills/`):**
   - `telegram-bot-skill` (official `core.telegram.org` Bot API 10.5 spec, limits, UX, `CopyTextButton`, button `style`).
   - `agent-vision-eyes` (Accessibility-tree-first browser inspection + `scripts/vision_probe.py` image/OCR/video contact-sheet visual probe).
   - `youtube-browser-research` (YouTube browser viewing + `scripts/yt_inspect.py` zero-key transcript & chapter extractor).
3. **Local MCP Servers configured inside `.agent/plugins/chanteh-mcp-kit/` & `.mcp.json`:**
   - `chanteh-workspace` (`mcp_servers/chanteh_workspace_mcp.py`): jailed workspace file listing/reading, SQLite WAL stats, Telegram Bot API 10.5 limits, bot runtime/PID/log status.
   - `chanteh-research` (`mcp_servers/chanteh_research_mcp.py`): SSRF-guarded public webpage text fetcher, keyless GitHub repo metadata, zero-key YouTube transcript & video info, live crypto/gold/metals snapshot.
