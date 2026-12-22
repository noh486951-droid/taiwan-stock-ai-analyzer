"""盤整盤部位減半 — v13.9.0

依據（2026-12）：多頭盤勝率 56.9%（72 筆）vs 盤整盤 28.6%（14 筆），z=1.94，自 9 月起方向一致。
"""
import pytest


def _snap(price=100.0):
    return {'price': price, 'ai': {'verdict': 'Bullish', 'confidence': 85,
                                   'suggestion_structured': {'target_price': 110, 'stop_loss': 95}},
            'data': {'name': 'X', 'technical': {}}}


def _pf():
    return {'cash': 1_000_000, 'positions': {}, 'history': []}


SETTINGS = {'max_positions': 10, 'per_position_cap': 100_000, 'enable_macro_defense': False,
            'enable_atr_entry_stop': False}


@pytest.fixture
def regime(engine, monkeypatch):
    def set_(r):
        monkeypatch.setattr(engine, 'get_market_regime', lambda: {'regime': r})
    return set_


def _open(engine, settings=SETTINGS, side='right'):
    pf = _pf()
    engine._open_position('X.TW', _snap(), pf, dict(settings), entry_side=side)
    return pf['positions']['X.TW']


class TestRangeSizing:
    def test_多頭盤正常部位(self, engine, regime):
        regime('bull')
        pos = _open(engine)
        # 每筆上限 = min(100,000, 現金/槽位 × 0.95 緩衝) = 95,000 → 950 股
        assert pos['shares'] == 950
        assert pos['range_size_factor'] == 1.0

    def test_盤整盤部位減半(self, engine, regime):
        regime('range')
        pos = _open(engine)
        assert pos['shares'] == 475          # 950 的一半
        assert pos['range_size_factor'] == 0.5

    def test_空頭盤不受此規則影響(self, engine, regime):
        regime('bear')
        assert _open(engine)['range_size_factor'] == 1.0

    def test_比例可由設定調整(self, engine, regime):
        regime('range')
        pos = _open(engine, {**SETTINGS, 'range_size_factor': 0.3})
        assert pos['shares'] == 285          # 950 × 0.3

    def test_與左側交易減半疊加(self, engine, regime):
        regime('range')
        pos = _open(engine, side='left')
        assert pos['shares'] == 237          # 950 × 0.5（左側）× 0.5（盤整），無條件捨去

    def test_AI機器人預設開啟(self, engine):
        assert engine._ai_bot_default_portfolio()['settings']['range_size_factor'] == 0.5
