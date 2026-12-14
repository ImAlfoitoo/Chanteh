---
trigger: always_on
---

# Chanteh v1 (@ChantehTools_bot) — Non-Negotiable Architecture & UX Invariants

1. **Zero Paid APIs**: All tools, charts, media pipelines, market feeds, and MCP servers MUST use 100% free, keyless, or local open-source backends (`Pillow`, `NumPy`, `yt-dlp`, `ffmpeg`, `faster-whisper`, `sherpa-onnx`, `onnxruntime`, `deep-translator`, public Binance/CoinGecko/Kraken/TGJU/Nobitex endpoints). Never introduce paid API keys or commercial SaaS endpoints.
2. **Strict Telegram Button Color Rule**: ONLY `🔙 بازگشت` (`style="primary"`) and `🏠 منوی اصلی` (`style="danger"`) in `core/keyboards.py` may carry a button `style`. Every other `KeyboardButton` and `InlineKeyboardButton` MUST keep `style=None`.
3. **Reply vs. Inline Separation & Bounds**:
   - Navigation belongs in `ReplyKeyboardMarkup` (`resize_keyboard=True`, `is_persistent=True`, `input_field_placeholder` 1–64 chars).
   - Contextual presets, actions, pagination callbacks, and `CopyTextButton` belong in neutral `InlineKeyboardMarkup`.
   - Use `utils/bot_ui.py:safe_copy_btn()` for all `CopyTextButton` instances (strict 1–256 char ceiling).
   - Keep all `callback_data` <= 64 UTF-8 bytes and bound to a real handler (`0` hollow callbacks).
4. **BiDi & Glassmorphic Typography**:
   - Use `glass_box()`, `tool_card()`, `step_card()`, and `bidi_safe()` (`U+2066`..`U+2069` LRI/PDI isolates); never nest `<blockquote>` inside `<blockquote>`.
   - `TidyOutgoingMiddleware` enforces clean emoji spacing and anti-emoji-spam globally.
5. **Symbolic `UI_PREVIEW_MODE=1` Guardrails**:
   - When `UI_PREVIEW_MODE=1`, menus, keyboards, light probes, and crypto live cards/charts remain interactive while heavy background jobs (`yt-dlp` downloads, FFmpeg transcoding, Whisper/ONNX inference) return `ui_preview_notice_html()` cleanly.
6. **Live Database & Secret Safety**:
   - NEVER modify, wipe, or run test writes against `database/chanteh.db`. Tests must use `tmp_path` SQLite DBs.
   - NEVER print or log `BOT_TOKEN` or `.env` secrets.
7. **8 GB RAM VPS & Hygiene Limits**:
   - Keep `MAX_CONCURRENT_JOBS=2`, sequential single-session ONNX lifecycle (`utils/model_lifecycle.py`), no heavy plotting bloat (`matplotlib`/`scipy` avoided), and keep `temp/` clean (only `.gitkeep` at rest).
8. **Zero Fabricated Market Data**:
   - Crypto/metals quotes and charts must only render real fetched data points; when feeds fail, return honest Persian errors without synthetic prices.
9. **Beginner-First Everyday Persian UX (Mandatory Across Every Existing & Future Section)**:
   - Every screen, menu, card, button, and error message MUST be written for a completely non-technical everyday user—never for developers.
   - Clicking any section or tool MUST immediately display a simple, crystal-clear Persian explanation of **what this section does**, **exact step-by-step instructions on what to tap or send right now** (with a concrete everyday example wherever text/link input is expected), and **what output the user will receive**.
   - **Zero Developer Jargon on User Screens**: Never expose internal library, algorithm, or database terms (`FTS5`, `SQLite WAL`, `ONNX`, `sherpa-onnx`, `DPDFNet2`, `GTCRN`, `int8`, `Silero VAD`, `EBU R128`, `ClamAV`, `Core Web Vitals`, `oEmbed`, `PyMuPDF`, `HarfBuzz`, `zxing-cpp`, `TVMaze`, `Real-ESRGAN`, `SPAN`, `ESPCN`, `YuNet`, `FFmpeg`, `faster-whisper`, etc.) in user-facing Persian text. Describe the *benefit* ("پاک‌سازی نویز", "افزایش وضوح") instead of the underlying library.
   - **One Clear Next Step**: Every section entry card MUST end with exactly one obvious action ("یک فایل بفرستید", "لینک را ارسال کنید", "یکی از دکمه‌های زیر را انتخاب کنید") and the Reply keyboard must expose Back/Home navigation only.
   - **Zero Multi-Source Clutter**: Never dump a confusing list of multiple raw sources/mirrors in front of the user; automatically pick and present the single best matching source, offering a simple optional `🔄 تغییر منبع` button only when alternatives exist.
    - **Definition of Done for every new/edited screen**: (a) what it does, (b) step-by-step what to do now, (c) one real example, (d) what the user receives, (e) no developer jargon, (f) at most one recommended source/option visible by default.
    - **Progressive disclosure**: Keep the first card short (purpose, input/example, output, next tap); put advanced choices behind clearly named Inline buttons. Never silently drop a filter or substitute a censored/uncensored version. An unavailable choice must say so and offer a concrete next action.
     - **Verification**: Exercise every active section entry handler with an isolated database; verify understandable Persian instructions, neutral actions, valid callbacks, and Back/Home navigation. Measure live performance separately from deterministic tests and report unavailable external feeds honestly.
