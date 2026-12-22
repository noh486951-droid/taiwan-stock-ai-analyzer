"""AI 分析健康檢查 — v13.9.0

迴歸案例：2026-11-06 ~ 12-09 AI 停擺 5 週沒有任何警報。原本的健康檢查只看引擎有沒有在跑，
引擎照跑但沒有 AI 訊號；個股欄位寫「本輪 AI 過載，保留上次分析」，看起來像短暫過載。
"""
from datetime import datetime

import pytest
import pytz

import ai_health_check as ah

TW = pytz.timezone('Asia/Taipei')
ERR = ("分析失敗：404 NOT_FOUND. {'error': {'code': 404, 'message': 'models/gemini-3.1-flash-lite-preview "
       "is not found for API version v1'}}")


def _wa(ok, total):
    good = {'verdict': 'Bullish', 'confidence': 80}
    bad = {'analysis': '本輪 AI 過載，保留上次分析', 'skipped': True}   # 11/13 停擺時的實際內容
    return {'stocks': {f'{i}.TW': {'ai_analysis': good if i < ok else bad} for i in range(total)}}


def _mp(error=False):
    return {'ai_analysis': {'status': 'error', 'summary': ERR} if error
            else {'status': 'success', 'verdict': 'Neutral', 'summary': '台股今日…'}}


def _now(d, h=18):
    return TW.localize(datetime(2026, 11, d, h, 12))


class TestAssess:
    def test_停擺當時的實際資料判定故障(self):
        r = ah.assess(_wa(0, 25), _mp(error=True))
        assert r['broken'] and r['ok'] == 0 and r['total'] == 25
        assert '404' in r['error'], '通知要附上真正的錯誤訊息'

    def test_skipped不算成功(self):
        # 「保留上次分析」其實什麼都沒保留
        assert ah.assess(_wa(0, 25), _mp())['ok'] == 0

    def test_正常(self):
        r = ah.assess(_wa(24, 25), _mp())
        assert not r['broken'] and r['ok'] == 24

    def test_一半以上成功不報警(self):
        assert not ah.assess(_wa(13, 25), _mp())['broken']

    def test_過半失敗就報警(self):
        assert ah.assess(_wa(12, 25), _mp())['broken']

    def test_只有市場脈動失敗也報警(self):
        assert ah.assess(_wa(25, 25), _mp(error=True))['broken']

    def test_沒有資料不誤報(self):
        assert not ah.assess({}, {})['broken']


class TestDecide:
    BAD = ah.assess(_wa(0, 25), _mp(error=True))
    GOOD = ah.assess(_wa(24, 25), _mp())

    def test_首次故障立即通知(self):
        st, act = ah.decide({'status': 'ok', 'last_ok': '2026-11-05 18:12'}, self.BAD, _now(6, 7))
        assert act == 'alert'
        assert st['broken_since'] == '2026-11-06 07:12'
        assert st['last_ok'] == '2026-11-05 18:12'

    def test_同一天不重複通知(self):
        st, _ = ah.decide({'status': 'ok'}, self.BAD, _now(6, 7))
        st2, act = ah.decide(st, self.BAD, _now(6, 18))
        assert act is None and st2['broken_since'] == st['broken_since']

    def test_隔天持續故障再通知一次_並保留起始時間(self):
        st, _ = ah.decide({'status': 'ok'}, self.BAD, _now(6, 7))
        st2, act = ah.decide(st, self.BAD, _now(13, 18))
        assert act == 'alert' and st2['broken_since'] == '2026-11-06 07:12'
        assert '已持續 7 天' in ah.alert_message(st2, _now(13, 18))

    def test_恢復時通知一次(self):
        st, _ = ah.decide({'status': 'ok'}, self.BAD, _now(6, 7))
        st2, act = ah.decide(st, self.GOOD, _now(9, 10))
        assert act == 'recovered' and st2['recovered_from'] == '2026-11-06 07:12'
        _, act3 = ah.decide(st2, self.GOOD, _now(9, 14))
        assert act3 is None

    def test_正常時不通知(self):
        assert ah.decide({}, self.GOOD, _now(6))[1] is None


class TestMessage:
    def test_說明影響與錯誤訊息(self):
        st, _ = ah.decide({'status': 'ok'}, TestDecide.BAD, _now(6, 7))
        msg = ah.alert_message(st, _now(6, 7))
        assert '0/25' in msg and '不會進場' in msg and '404' in msg


class TestMain:
    def test_寫入狀態並推送(self, tmp_path, monkeypatch):
        import json
        monkeypatch.chdir(tmp_path)
        (tmp_path / 'data').mkdir()
        (tmp_path / 'data' / 'watchlist_analysis.json').write_text(json.dumps(_wa(0, 25)), encoding='utf-8')
        (tmp_path / 'data' / 'market_pulse.json').write_text(json.dumps(_mp(True)), encoding='utf-8')
        sent = []

        class FakeND:
            def card_engine_alert(self, message, last_run=None):
                sent.append(message)

            def send_embed(self, **k):
                sent.append(k)
        monkeypatch.setattr(ah, '_nd', FakeND())
        ah.main()
        assert len(sent) == 1 and 'AI 分析失敗' in sent[0]
        state = json.loads((tmp_path / 'data' / '_ai_health.json').read_text(encoding='utf-8'))
        assert state['status'] == 'broken'
