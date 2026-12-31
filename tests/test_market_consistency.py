"""Regression coverage for source switches, quote times and chat/browser arithmetic."""
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.crypto import handler, market, service


@pytest.fixture
def snapshot():
    return {"fetched_at": market.iso_now(), "coins": [
        market.quote(code, code, price, "OKX", currency="USD", price_usd=price,
                     price_toman=price / .98 * 125000)
        for code, price in (("BTC", 98000), ("ETH", 4900), ("TON", 4.9), ("USDT", .98))],
        "everyday": [market.quote(code, code, price, "TGJU", currency="TOMAN",
                                   updated="2026-12-10 12:34:56", tehran=True)
                     for code, price in (("USD", 120000), ("GOLD18", 12000000), ("USDT", 125000))]}


@pytest.mark.asyncio
async def test_chat_preserves_publisher_time_separately_from_retrieval(snapshot, monkeypatch):
    coin = snapshot["coins"][0]
    coin["updated_at"] = "2026-12-10T12:34:56+00:00"
    monkeypatch.setattr(market.shared_feed(), "snapshot", AsyncMock(return_value=snapshot))
    q = await service.get_quote("BTC")
    assert q.updated_at == coin["updated_at"] and q.fetched_at == coin["fetched_at"]
    assert q.updated_at != q.fetched_at
    assert coin["updated_at"] in service.format_quote(q) and coin["fetched_at"] in service.format_quote(q)


@pytest.mark.asyncio
async def test_all_chat_conversion_actions_share_snapshot_and_full_tgju_time(snapshot, monkeypatch):
    feed = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(market.shared_feed(), "snapshot", feed)
    legacy = AsyncMock(side_effect=AssertionError("must not fetch independent conversion rates"))
    monkeypatch.setattr(service, "get_metals_and_gold", legacy)
    monkeypatch.setattr(service, "get_quote", legacy)
    result = await service.convert_to_all_summary(1, "BTC", "بیت‌کوین")
    assert "12,500,000,000 تومان" in result
    assert "1,041.67 گرم طلای ۱۸ عیار" in result
    assert "2026-12-10T12:34:56+03:30" in result
    feed.assert_awaited_once()
    legacy.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_chart_pins_refreshed_exchange_and_rejects_a_switched_source(monkeypatch):
    q = service.CoinQuote("BTC", "بیت‌کوین", 100, source="OKX")
    monkeypatch.setattr(service, "get_quote", AsyncMock(return_value=q))
    history = AsyncMock(return_value=([100, 110], "Kraken"))
    monkeypatch.setattr(service, "fetch_coin_history", history)
    sent = AsyncMock()
    monkeypatch.setattr(handler, "send_path", sent)
    msg = SimpleNamespace(answer=AsyncMock(return_value=SimpleNamespace(delete=AsyncMock())))
    await handler.cb_coin_chart(SimpleNamespace(data="cr:chart:BTC:7:force", answer=AsyncMock(),
                                              from_user=SimpleNamespace(id=1), message=msg))
    service.get_quote.assert_awaited_once_with("BTC", force=True)
    history.assert_awaited_once_with("BTC", days=7, force=True, source="OKX")
    sent.assert_not_awaited()
    assert "دریافت نمودار" in msg.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_history_without_current_quote_never_uses_usdt_as_usd(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "get_quote", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "fetch_coin_history", AsyncMock(return_value=([100, 110], "OKX")))
    local_rate = AsyncMock(side_effect=AssertionError("a USDT rate is not a USD rate"))
    monkeypatch.setattr(service, "fetch_usdt_toman", local_rate)
    monkeypatch.setattr(handler, "new_workdir", lambda uid: tmp_path)
    monkeypatch.setattr(handler, "cleanup", lambda path: None)
    monkeypatch.setattr(handler.chart_renderer, "render_coin_history_chart_image", lambda *a, **k: tmp_path / "chart.png")
    monkeypatch.setattr(handler, "send_path", AsyncMock())
    msg = SimpleNamespace(answer=AsyncMock(return_value=SimpleNamespace(delete=AsyncMock())))
    await handler.cb_coin_chart(SimpleNamespace(data="cr:chart:BTC", answer=AsyncMock(),
                                              from_user=SimpleNamespace(id=2), message=msg))
    caption = handler.send_path.await_args.kwargs["caption"]
    assert "آخرین نقطه نمودار" in caption and "قیمت فعلی" not in caption and "معادل تومانی" not in caption
    local_rate.assert_not_awaited()


def test_coin_ratio_remains_available_without_returning_stale_local_equivalent(snapshot):
    snapshot["everyday"][-1]["stale"] = True
    converted = market.convert_snapshot(snapshot, 2, "BTC", "ETH")
    assert converted["result"] == 40 and converted["toman_value"] is None
    assert market.convert_snapshot(snapshot, 1, "GOLD18", "USDT") is None


def test_extra_equivalents_keep_their_quote_times_and_skip_expired_pegs(snapshot):
    converted = market.convert_snapshot(snapshot, 2, "BTC", "ETH")
    assert converted["toman_value"] == 25_000_000_000
    assert any(q["code"] == "USDT" and q["currency"] == "TOMAN" for q in converted["quotes"])
    snapshot["coins"][-1]["stale"] = True
    local = market.convert_snapshot(snapshot, 96, "USDT", "GOLD18")
    assert local["result"] == 1 and local["usd_value"] is None


def test_overview_displays_actual_tether_price_instead_of_usd_bridge():
    q = service.CoinQuote("BTC", "بیت‌کوین", 98000, source="OKX", toman_per_usd=125000 / .98)
    snap = service.MetalsSnapshot({}, None, 125000, market.iso_now())
    text = service.format_overview([q], snap=snap)
    assert "تتر: 125,000 تومان" in text and "127,551" not in text


def test_browser_and_python_calculators_agree_on_units_and_required_quote_freshness(snapshot, tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is only used for optional browser arithmetic verification")
    static = Path(__file__).resolve().parents[1] / "src/miniapp/static"
    # Explicit .mjs works across Node releases without changing frontend packaging.
    (tmp_path / "ui.mjs").write_text((static / "ui.js").read_text(encoding="utf-8"), encoding="utf-8")
    module = tmp_path / "converter.mjs"
    module.write_text((static / "market/converter.js").read_text(encoding="utf-8").replace("'../ui.js'", "'./ui.mjs'"), encoding="utf-8")
    pairs = [(100, "USD", "TOMAN"), (12000000, "TOMAN", "USD"), (1, "GOLD18", "USDT"),
             (96, "USDT", "GOLD18"), (2, "BTC", "ETH"), (1, "USDT", "ETH")]
    for code in (None, "USDT", "USD"):
        for q in snapshot["coins"]:
            q["stale"] = q["code"] == code
        for q in snapshot["everyday"]:
            q["stale"] = code == "USD" and q["code"] == "USD"
        script = """
          import { readFileSync } from 'node:fs';
          const { convertAmount, parseAmount } = await import(process.argv[1]);
          const { snapshot, pairs } = JSON.parse(readFileSync(0, 'utf8'));
          console.log(JSON.stringify({amount:parseAmount('۱٬۲۳۴٫۵'),
            results:pairs.map(([amount, from, to]) => convertAmount(snapshot, amount, from, to))}));
        """
        result = subprocess.run([node, "--input-type=module", "-e", script, module.as_uri()],
                                input=json.dumps({"snapshot": snapshot, "pairs": pairs}), text=True,
                                encoding="utf-8", capture_output=True, check=True, timeout=10)
        browser = json.loads(result.stdout)
        assert browser["amount"] == 1234.5
        for pair, actual in zip(pairs, browser["results"]):
            expected = market.convert_snapshot(snapshot, *pair)
            if expected is None:
                assert actual["status"] in ("expired", "unavailable")
            else:
                assert actual["status"] == "ok" and actual["result"] == pytest.approx(expected["result"])
