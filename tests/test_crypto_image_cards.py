"""Image data semantics: period changes never masquerade as 24h, absent data stays absent."""
from types import SimpleNamespace
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from modules.crypto import chart_renderer as images, handler, service


def test_history_badge_keeps_actual_24h_when_period_trend_is_opposite(tmp_path, monkeypatch):
    seen = []
    original = images._badge
    def badge(draw, x, y, value, **kwargs):
        seen.append(value)
        return original(draw, x, y, value, **kwargs)
    monkeypatch.setattr(images, "_badge", badge)
    path = images.render_coin_history_chart_image("BTC", [100, 120, 115], "fixture", tmp_path / "card.png", change_24h=-2.5)
    assert seen == [-2.5]
    with Image.open(path) as image:
        assert image.size == (480, 920) and image.mode == "RGB"


def test_history_rejects_nonfinite_or_missing_data_and_handles_flat_quotes(tmp_path, monkeypatch):
    for points in ([], [100], [float("nan"), float("inf"), 0, -5, 100]):
        with pytest.raises(ValueError, match="insufficient_history_points"):
            images.render_coin_history_chart_image("BTC", points, "fixture", tmp_path / "invalid.png")
    values = []
    monkeypatch.setattr(images, "_badge", lambda draw, x, y, value, **kwargs: values.append(value))
    path = images.render_coin_history_chart_image("BTC", [100, 100, 100], "fixture", tmp_path / "flat.png")
    assert path.exists() and values == [None]
    assert images._fmt_usd_compact(1e-12) != "$0"


def test_quote_card_never_invents_sparkline_or_toman_rate(tmp_path, monkeypatch):
    calls = []
    original = images._text
    def text(draw, xy, value, size, **kwargs):
        calls.append(value)
        return original(draw, xy, value, size, **kwargs)
    monkeypatch.setattr(images, "_text", text)
    q = service.CoinQuote("BTC", "بیت‌کوین", 100, change_24h=None, source="fixture")
    images.render_coin_quote_image(q, tmp_path / "quote.png")
    assert "نرخ تومان در دسترس نیست" in calls and "تاریخچه در دسترس نیست" in calls
    assert "24h  —" in calls


def test_persian_thousands_groups_keep_numeric_order_in_rtl_images():
    value = images._fmt_toman_fa(13_796_729_710)
    assert "۱۳٬۷۹۶٬۷۲۹٬۷۱۰" in images._bidi_visual(value)
    assert "۳۴۵٬۶۷۸" in images._bidi_visual("۳۴۵٬۶۷۸ تومان")


@pytest.mark.asyncio
async def test_unavailable_history_does_not_stop_quote_photo(tmp_path, monkeypatch):
    q = service.CoinQuote("BTC", "بیت‌کوین", 100, source="fixture")
    monkeypatch.setattr(service, "fetch_coin_history", AsyncMock(side_effect=RuntimeError("provider unavailable")))
    monkeypatch.setattr(handler, "new_workdir", lambda uid: tmp_path)
    monkeypatch.setattr(handler, "cleanup", lambda path: None)
    monkeypatch.setattr(handler, "send_path", AsyncMock())
    message = SimpleNamespace(answer=AsyncMock())
    await handler._send_coin_quote_with_image(message, 1, q)
    assert handler.send_path.await_count == 1 and message.answer.await_count == 0


@pytest.mark.asyncio
async def test_lightweight_crypto_chart_remains_available_in_preview(tmp_path, monkeypatch):
    from core import config
    monkeypatch.setattr(config, "settings", replace(config.settings, ui_preview_mode=True))
    monkeypatch.setattr(handler, "new_workdir", lambda uid: tmp_path)
    monkeypatch.setattr(handler, "cleanup", lambda path: None)
    monkeypatch.setattr(service, "get_quote", AsyncMock(return_value=service.CoinQuote("BTC", "بیت‌کوین", 110, source="OKX")))
    monkeypatch.setattr(service, "fetch_coin_history", AsyncMock(return_value=([100, 105, 110], "OKX")))
    monkeypatch.setattr(handler, "send_path", AsyncMock())
    message = SimpleNamespace(answer=AsyncMock(return_value=SimpleNamespace(delete=AsyncMock())))
    await handler.cb_coin_chart(SimpleNamespace(data="cr:chart:BTC", answer=AsyncMock(),
                                              from_user=SimpleNamespace(id=1), message=message))
    assert handler.send_path.await_count == 1
    assert (tmp_path / "btc_7d.png").is_file()
