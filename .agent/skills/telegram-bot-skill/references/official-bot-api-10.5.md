# Telegram Official Bot API 10.5 Reference (Browser-Verified)

Verified directly in the browser on `https://core.telegram.org/bots`, `/bots/features`, `/bots/api`, and `/bots/tutorial`.

## Recent Bot API Releases Observed
- **Bot API 10.5 (Nov 22, 2026 — Bot Settings):**
  - `setMySettings`: programmatic control of `inline_query_placeholder`, `needs_inline_query_location`, `inline_feedback_share_denominator` (`0|1|10|100|1000`), `can_join_groups`, `can_read_all_group_messages`, `can_connect_to_business`, `can_manage_bots`, `has_topic_sidebar`, `callback_query_mode`.
  - `getMe` returns `BotFullInfo` (includes `active_usernames`, `inline_query_placeholder`, `has_topic_sidebar`).
  - `https://t.me/botinvite/<bot_username>`: bot owners can invite up to 10 users at once to private chats (`WriteAccessAllowed.inviter`).
- **Bot API 10.4 (Nov 9, 2026 — Widgets & More):**
  - HTML Widgets (`Widget`, `sendWidget`, `sendSharedWidget`, `WidgetQuery`, `answerWidgetQuery`, `editMessageWidgetData`, TON wallet cards/transfers).
  - Ephemeral replies to callback queries (`ephemeral_message_parameters.callback_query_id`, 15-second reply window).
  - Secondary usernames (`agent`, `ai`, `app`, `game`) for Telegram Premium owners on up to 2 bots.

## Payments, Telegram Stars & Monetization
- Digital goods & services **must** use **Telegram Stars** (`currency="XTR"`, empty `provider_token`, exactly 1 item in `prices`).
- `sendInvoice` limits: `title` `1–32` chars, `description` `1–255` chars, `payload` `1–128` bytes.
- Subscriptions & refunds: `editUserStarSubscription`, `refundStarPayment`; Paid Media & Subscription Plans supported.
- Paid Broadcasts (`allow_paid_broadcast=True`): up to `1,000 msg/s`, costs `0.1 Stars/msg` above `30 msg/s` (requires `>= 10,000 Stars` balance).

## Streaming, Rich Messages & Mini Apps
- Streaming text drafts: `sendMessageDraft` / `sendRichMessageDraft` (supports `<tg-thinking>` and `MessageGenerationStopped`).
- Rich Messages: Rich Markdown (GFM + HTML tags) or Rich HTML supporting headings, tables, checklists, math, collages, slideshows, and expandable blocks (`<blockquote expandable>`).
- Mini Apps launch points: `MenuButtonWebApp`, `KeyboardButton.web_app`, `InlineKeyboardButton.web_app`, `InlineQueryResultsButton.web_app`, and Main Mini App links (`https://t.me/<bot>/<app>`).

## Date-Time Formatting (`<tg-time>`)
- Format string regex: `r|w?[dD]?[tT]?`
  - `r`: relative time
  - `w`: weekday
  - `d` / `D`: short / long date
  - `t` / `T`: short / long time

## Webhooks & Testing
- Standard Bot API webhooks: HTTPS only, ports `443, 80, 88, 8443`, `max_connections` `1–100`.
- Local Bot API Server webhooks: HTTP allowed, any port, `max_connections` `1–100,000`, `2000 MB` uploads, unlimited downloads.
- Official Test Bot API environment: `/test/METHOD_NAME` (allows HTTP without TLS for safe staging).
- BotFather Status Alerts fire on elevated error rates (~300 req/min, max 1 alert/bot/hour).

## Telegram Serverless (`https://core.telegram.org/bots/serverless` — Verified Oct 6, 2026 / CLI v0.2.0)
- **Runtime:** JavaScript inside isolated V8 sandboxes on Telegram's cloud (`tgcloud/` with `schema.js`, `lib/`, `handlers/`, `endpoints/`, `tgcloud.jsonc`).
- **Hard Constraints:** Zero `npm` runtime packages, zero local filesystem, only `'sdk'` (`sdk/db`, `sdk/api`, `sdk/fetch`) + relative `.js` imports allowed. Not suitable for heavy native media engines (`FFmpeg`, `yt-dlp`, `Whisper`, `ONNX`), ideal for lightweight bots/Mini Apps/webhooks.
- **Built-in SQLite DB:** Drizzle-style DSL (`table`, `select().from().where()`, `.returning()`, `onConflictDoUpdate`). **`PRAGMA foreign_keys` is OFF** (`.references()` / `foreignKey()` fail deployment).
- **Mini App Endpoints:** Static front-end deploys to `https://app<app_id>.tgcloud.ai/`; `endpoints/*.js` validate `ctx.initData` automatically (HTTP `401` on invalid).
- **CLI (`@tgcloud/cli` / `npm create @tgcloud/bot`):** Activate Serverless in `@BotFather` Mini App → `npx tgcloud login` → `status` / `diff` / `run` / `push` / `migrate` (code push and DB migrate are strictly decoupled).
