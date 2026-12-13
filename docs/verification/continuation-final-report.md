Chanteh continuation verification — 2026-12-11

The final edited source passed the entire parallel Windows Python 3.12 suite, and Docker Compose rebuilt and restarted the Linux Python 3.12.16 / aiogram 3.34.0 bot. Existing uncommitted work was preserved. Tests and smoke checks use temporary databases; no test writes target `database/chanteh.db`. Mahdi's browser, Wi-Fi, Device Manager and Windscribe were not accessed or changed.

The five original limitations are handled as follows:

| Limitation | Implemented behavior | Remaining upstream condition |
| --- | --- | --- |
| Binance regional restriction | No Binance requests in active crypto quote/history code. OKX/KuCoin race first, with CoinGecko/Kraken fallbacks. USDT retains a real market quote. | Binance still returns HTTP 451 in diagnostics; it is not a runtime dependency. |
| Film2Serial TLS certificate | Excluded from default portals; adapter retained for diagnostics or explicit configuration. | Live container probe confirms an expired certificate. TLS validation was not disabled. |
| HexDownload bot verification | Excluded from default portals; healthy Persian sources and Kitsu remain active. | `hexdownload.co` redirects to `hexdl.com` and serves a 990-byte Bot Verification page with HTTP 200. |
| Wikipedia restrictions | Six-hour positive caches, 90-second miss caches, 1.5-second metadata deadline, request cancellation cleanup, honest provider diagnostics and existing metadata/translation fallback. | The provider alternates between usable responses and HTTP 403. Cached/fallback metadata avoids requiring it for a title card. |
| Movie/episode larger than delivery cap | Probe real media signatures and exact HTTP bytes; explicitly offer one matching 480p/720p file under the cap when found, otherwise one verified direct-download card with exact bytes and quality. Episode, censorship and audio are preserved. Unverifiable sources return a retry card. | Actual public source availability and network deadlines still apply. No fallback offer marks an item watched. |

Additional live-discovered fixes: Kitsu requires `Accept: application/vnd.api+json`; AniPlus search uses `s`, not `q`; anime titles must actually match the title/year filter; gated portals are excluded before the remaining source race; request timeouts no longer suppress other endpoints on the host; empty fast mirror searches are not cached across enrichment; measured sizes replace the portal's old text label as well as its numeric estimate.

The final invariant audit output is:

```text
[chanteh_audit] files=89 callbacks=218 hollow=0 paid=0 style_err=0 temp_stray=0 time=1449.9ms
[PASS] All Chanteh v1 invariants & hygiene checks passed.
```

The final full-suite command was `venv\Scripts\python.exe -m pytest tests -n 2 --dist loadfile -q`. Exact result:

```text
338 passed, 1 warning in 114.19s (0:01:54)
PYTEST_EXIT_CODE=0
```

The warning is a third-party `fitz` API deprecation in the office round-trip test. There were zero test failures or skips in this run. The suite includes the real installed CPU model/media tests and continuation regression cases. The full text is in `continuation-pytest-final.txt`.

`docker compose up -d --build` completed with exit code 0. Final image: `sha256:cbd28f7f883082e682b3b3aa07eec0cfacec9217f04fc219bceef267ceb0888c`. SHA-256 comparisons are recorded separately for each deployment; `continuation-deployed-code-verified.json` corresponds to this last image and the local tested crypto service, movie service, movie handler and corrected live-audit script.

An earlier health capture after the previous rebuild returned:

```text
NAMES         STATUS                    PORTS
chanteh-bot   Up 53 seconds (healthy)   127.0.0.1:7860->7860/tcp
{"running": true, "health": "healthy", "restarts": 0}
HEALTH_HTTP_STATUS=200
{"status": "ok", "service": "chanteh-hub", "db": "sqlite", "ui_preview_mode": false, "uvloop": true, "orjson": true, "queue": {"active": 0, "waiting": 0, "limit": 2}}
```

The bot logged `Start polling` and `Run polling for bot @ChantehTools_bot`. Startup had no ERROR/CRITICAL/traceback entries, but did have upstream movie-provider timeout warnings. The exact captured startup logs are retained in `continuation-docker-initial-tail50.txt`; they are not represented as clean upstream availability.

The last image was inspected separately while the live checks were running:

```text
NAMES         STATUS                   PORTS
chanteh-bot   Up 5 minutes (healthy)   127.0.0.1:7860->7860/tcp
{"running": true, "health": "healthy", "restarts": 0, "healthcheck_failing_streak": 0}
HTTP 200
{"status": "ok", "service": "chanteh-hub", "db": "sqlite", "ui_preview_mode": false, "uvloop": true, "orjson": true, "queue": {"active": 0, "waiting": 0, "limit": 2}}
```

The health request took 62.995 ms. Resource measurement during live checks: 1.924 GiB of 7.758 GiB RAM, with 4 CPUs / 8 GB configured. `continuation-container-verified.json` records zero ERROR/CRITICAL/traceback log entries. `continuation-docker-tail50.txt` retains the upstream timeout warnings, including startup cold connections. Runtime hygiene verified exactly one polling process (`pid=1`, `main.py`), queue concurrency 2, 19 modules and only `.gitkeep` in the actual configured temp directory. The in-container invariant audit also passed:

```text
[chanteh_audit] files=89 callbacks=218 hollow=0 paid=0 style_err=0 temp_stray=0 time=839.0ms
[PASS] All Chanteh v1 invariants & hygiene checks passed.
```

All 19 entry handlers were exercised in the container with isolated database storage and a captured local Telegram transport. Checks verified Persian purpose/output instructions, neutral inline actions, callback binding/byte limits and Back/Home navigation. This is not evidence of authenticated Telegram user clicks or real Telegram uploads.

Earlier failures are retained in `pytest-full.txt`, `phase3-live.json`, `continuation-targeted-first.txt`, `continuation-pytest-second-full.txt`, `continuation-live.json` and `continuation-live-console.txt`. The first full continuation live audit recorded 27 passes and three failures. A separate fresh-connection fallback-card probe timed out and correctly returned the unavailable-link card; its failure is preserved in `continuation-real-fallback-card-first-failure.txt`. These are historical measurements, not replaced with fabricated successes.

Another full live run (`continuation-live-final.json`) recorded 27 passes and three failures: an interrupted public speech-sample download (`311296 of 1152693 bytes`), unavailable uncensored Interstellar media, and an incorrect audit assertion rejecting anime films returned by Kitsu. That run successfully downloaded the YouTube sample (533,916 bytes), so its earlier sign-in failure is an intermittent platform restriction. The audit assertion was corrected; speech-sample downloads now have one explicit recorded retry. An additional independent cold movie-card probe failed at `No censored media sources` and is preserved in `continuation-real-fallback-card-final.json`. The normal full audit did verify censored files and the direct-link decision. A small file under the delivery cap was not found for this actual Interstellar sample; smaller-file offers are covered by isolated HTTP/regression tests.

Scope of module verification:

| Active module | Verified behavior / observed limitation |
| --- | --- |
| `downloader` | Direct download passes. A real YouTube video downloaded in one run; another run received the sign-in/bot challenge. Other social networks were not individually smoke-tested. |
| `file_fetcher` | Exact-version lookup, real 7-Zip and Mindustry downloads, exact sizes, computed SHA-256 and local virus scans pass. The tested older GitHub files lack a publisher checksum; computed hashes are not presented as publisher verification. iOS availability is limited to whatever publishers actually provide. |
| `converter` | Real image-to-PDF conversion passes; the full suite covers further conversions. |
| `archiver` | Real archive creation/extraction and byte restoration pass. |
| `quality` | Actual hub-to-image handler/state routing passes with captured transport. |
| `music_finder` | Live text song search passes. Audio fingerprint accuracy across arbitrary songs was not claimed by this smoke test. |
| `qrcode_tool` | Real QR generation and decode pass. |
| `voice_to_text` | Local CPU inference succeeds on spoken English and returns empty text for generated non-speech. An independent run's sample HTTP transfer was truncated before inference. |
| `translator` | Live English-to-Persian translation passes. |
| `link_maker` | Create/resolve a bot deep link passes with an isolated database. |
| `web_optimizer` | Actual image optimization passes. |
| `image_quality` | Real installed compact image enhancement passes. Optional `GFPGANv1.4.onnx` is absent; the suite tests the available compact face path. |
| `video_quality` | Real video conversion/upscale passes. |
| `audio_quality` | Real audio enhancement passes without its fallback path. |
| `noise_cancelling` | Actual installed CPU denoiser produces a real output file. |
| `crypto` | Live keyless quote, chart/history and metals pass; Binance is unused by module code. An independent Kraken BTC/USD fallback also passes. |
| `support` | Ticket creation passes with isolated persistence; no admin test messages were sent. |
| `movies` | Search, trending and censored binary verification/direct fallback pass. Kitsu returns real anime series and films. Checked uncensored Interstellar portals expose metadata without public media files. Cold connections can miss the deadline and return a retry card. |
| `tracker` | Live RSS fetch/parser passes; the public Telegram channel endpoint responds. No production tracker subscriptions were created. |
