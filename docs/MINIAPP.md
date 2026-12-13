# Crypto & Market Mini App

Only the market section is enabled. It shares `main.start_health_server` and the existing port 7860 with `/health`. No extra web process, paid API, frontend build, database migration or API credential is needed.

- Local preview: http://127.0.0.1:7860/miniapp
- Quotes: `/api/market`
- Timestamped chart points: `/api/market/history?symbol=BTC&days=7&source=OKX` (`days`: 1, 7 or 30; symbols: the 34 curated coins). A changed source returns `source_changed` so the page can refresh both prices and chart together.

## Free Telegram HTTPS setup

Telegram requires public HTTPS for Mini App buttons. A blank, malformed, local or HTTP `MINI_APP_URL` produces a neutral help button and working chat price/conversion actions. It never becomes a `WebAppInfo` button. In group chats a valid URL is a normal link, since Telegram restricts inline Web Apps to private chats.

1. Confirm the bot container is running: `docker compose up -d chanteh`.
2. From the project folder run `python scripts/miniapp_tunnel.py --run`. If `cloudflared` is installed, the helper uses it. Otherwise it discovers `chanteh-bot`'s Compose network and runs the official free `cloudflare/cloudflared` image on that network, forwarding to `http://chanteh-bot:7860`. No account or domain is required. Keep this terminal open.
3. Copy the **actual** `https://....trycloudflare.com` URL from the tunnel output. In a second terminal run `python scripts/miniapp_tunnel.py --set-url "https://YOUR-ACTUAL-TUNNEL.trycloudflare.com/miniapp"`. The helper changes only `MINI_APP_URL` in `.env`.
4. Run `docker compose up -d --no-deps --force-recreate chanteh` to reload `.env`. Reopen `ارز دیجیتال` in a private bot chat, then tap `بازار و حسابگر`. Previously sent menus keep their old buttons.

The quick tunnel URL is temporary and changes when restarted. The Docker tunnel connects by container name on the Compose network, so it can remain running while `chanteh-bot` is recreated to reload `.env`. A stable self-hosted HTTPS hostname can be used in the same setting later. Quick tunnels expose the existing read-only HTTP listener, including `/health`.

## Data and timestamps

`modules/crypto/market.py` owns a per-server 45-second quote cache, a 90-second history cache and a five-minute sentiment cache. Simultaneous requests share one refresh; browser cancellation does not cancel the shared job. Failed quotes are retained for at most 15 minutes with `stale: true` and their original timestamps. Total failure returns HTTP 200 with `status: unavailable` and empty data, never invented prices. Invalid history requests return 400.

- USD cash, 18K gold per gram and Emami coin: public TGJU primary and secondary mirrors; publisher IRR values are divided by ten for Toman. A market closure or delayed publication retains the actual older timestamp. Source update time and HTTP fetch time are separate fields.
- USDT/Toman: Nobitex public orderbook, then Wallex (whose quote has no publisher timestamp; the UI explicitly labels its fetch time).
- Crypto/USD: one shared snapshot for bot chat, images, calculator and Mini App. OKX is primary, then the whole snapshot falls back to Kraken or CoinGecko only on failure. Missing listings stay missing; prices from exchanges are never merged. OKX USDT pairs use the fetched USDT/USD quote. No assumed $1 peg. Crypto/IRR uses crypto/USD divided by USDT/USD, multiplied by USDT/Toman and then ten.
- Fear & Greed: Alternative.me, with its own published timestamp. Overall direction describes only the displayed non-stale coins with available 24h changes.
- Charts stay on the active price exchange. OKX USD history multiplies each USDT close by the USDT/USD candle at the same timestamp; missing peg candles stay missing. A chart outage is shown explicitly. Chart.js 4.4.9 is served locally under MIT; sparklines use the same history endpoint. No synthetic observations are drawn.
- The instant calculator uses the loaded snapshot with no request on each keystroke; coin-to-coin works without an Iranian rate. Cash USD and USDT remain separate; USD/Toman and gold/Tether use their actual local rates. The bot exposes the same calculation through `حسابگر فوری` and natural text.
- Chat conversion summaries use that same snapshot as well. Expired local quotes do not prevent coin-to-coin calculations, and expired optional equivalents are omitted. Every displayed equivalent retains the timestamps of the rates used for it.
- Chat chart refreshes fetch the price first and pin the history to its exchange. A source change produces a retry message. When only history is available, the last candle is labeled as a chart point and no USDT/Toman quote is silently treated as a USD/Toman rate. Quote publication and retrieval timestamps remain separate.

The browser calls only this server for market data. Vazirmatn is served locally with its OFL license. The optional Telegram SDK comes from `telegram.org`; the app also works in a normal browser. No Telegram identity or sensitive action is accepted by these public endpoints.

Pillow image rendering uses the same two-slot queue in normal and preview mode; lightweight crypto cards and charts remain available when heavy media jobs are paused.

## Modules and verification

`miniapp/routes.py` serves the shared shell and registers the market API; `miniapp/static/app.js` explicitly registers just the market view. `miniapp/static/market/` contains cards, calculator and Chart.js view. The shared palette is green, light green, yellow, lemon yellow, pomegranate red and sky blue, also used by Pillow chat cards. Add future sections through these registries, keeping their service logic separate.

```powershell
docker exec chanteh-bot python scripts/chanteh_audit.py
venv\Scripts\python.exe -m pytest tests/test_miniapp_market.py tests/test_crypto_ui.py tests/test_health_endpoint.py -q
venv\Scripts\python.exe -m pytest tests/test_market_consistency.py -q
docker exec chanteh-bot python scripts/verify_miniapp.py
```

The last command checks real local HTTP responses and current public feeds without sending Telegram messages or touching the production database. It fails if HTML, static assets, all four everyday quotes, top-coin USD/IRR prices or BTC chart data are missing. Old published dates are reported as such, not represented as current prices.

`test_market_consistency.py` also runs the actual browser calculator under Node when available, comparing cash, gold and crypto conversions with the Python backend under partial outages. Node is optional and is not a bot runtime dependency.

`node scripts/verify_market_ui.cjs` uses a separately installed Playwright and an isolated headless Chromium profile. It checks real prices, exact TGJU times, instant conversions without market requests on typing, Chart.js keyboard navigation, CSP/JavaScript errors and horizontal overflow at 320, 390 and 1280 pixels, and saves screenshots in `docs/verification/task3-final/`. `NODE_PATH` and `PLAYWRIGHT_BROWSERS_PATH` can point to temporary installations; it never opens a personal browser profile.
