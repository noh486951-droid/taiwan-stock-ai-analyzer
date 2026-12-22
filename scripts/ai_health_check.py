"""
AI 分析健康檢查 — v13.9.0

問題：2026-11-06 ~ 12-09 AI 分析全面停擺約 5 週（google-genai 3.x 改預設 API 版本 → 404），
      完全沒有警報。原有的 engine_health_check 只看「引擎有沒有在跑」—— 引擎每天照跑，
      只是沒有 AI 訊號可用，所以一直顯示正常。個股欄位還寫著「本輪 AI 過載，保留上次分析」，
      看起來像短暫過載，實際上什麼都沒保留。

判斷（ai_analyzer 跑完後執行）：
  - 個股 AI 成功率 < 50%，或
  - 市場脈動 ai_analysis.status == 'error'
  → 視為故障。故障時每天推一次 Discord 健康頻道（附停擺天數與真正的錯誤訊息），恢復時推一次。

狀態存在 data/_ai_health.json（由 main.yml 的 commit 步驟一併提交）。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

import pytz

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import notify_discord as _nd
except Exception:
    _nd = None

TW = pytz.timezone('Asia/Taipei')
STATE_PATH = 'data/_ai_health.json'
MIN_OK_RATIO = 0.5


def _load(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def assess(watchlist_analysis, market_pulse):
    """回傳 {'broken': bool, 'ok': int, 'total': int, 'reason': str, 'error': str}"""
    stocks = (watchlist_analysis or {}).get('stocks') or {}
    total = len(stocks)
    ok = sum(1 for s in stocks.values()
             if (s.get('ai_analysis') or {}).get('verdict')
             and not (s.get('ai_analysis') or {}).get('skipped'))
    mp_ai = (market_pulse or {}).get('ai_analysis') or {}
    mp_error = mp_ai.get('status') == 'error'
    reasons = []
    if total and ok / total < MIN_OK_RATIO:
        reasons.append(f'個股 AI 只成功 {ok}/{total} 檔')
    if mp_error:
        reasons.append('市場脈動分析失敗')
    err = ''
    if mp_error:
        err = str(mp_ai.get('summary') or '')
    return {'broken': bool(reasons), 'ok': ok, 'total': total,
            'reason': '、'.join(reasons), 'error': err[:400]}


def decide(prev, result, now):
    """依前次狀態決定要推什麼。回傳 (新狀態, 通知種類 'alert'|'recovered'|None)"""
    prev = prev or {}
    today = now.strftime('%Y-%m-%d')
    stamp = now.strftime('%Y-%m-%d %H:%M')
    if result['broken']:
        since = prev.get('broken_since') if prev.get('status') == 'broken' else stamp
        state = {'status': 'broken', 'broken_since': since,
                 'last_alert_date': prev.get('last_alert_date'),
                 'last_ok': prev.get('last_ok'),
                 'last_checked': stamp, 'last_result': result}
        if prev.get('last_alert_date') != today or prev.get('status') != 'broken':
            state['last_alert_date'] = today
            return state, 'alert'
        return state, None
    state = {'status': 'ok', 'last_checked': stamp, 'last_ok': stamp, 'last_result': result}
    if prev.get('status') == 'broken':
        state['recovered_from'] = prev.get('broken_since')
        return state, 'recovered'
    return state, None


def _days_since(since, now):
    try:
        d0 = TW.localize(datetime.strptime(since, '%Y-%m-%d %H:%M'))
        return max(0, (now.date() - d0.date()).days)
    except Exception:
        return 0


def alert_message(state, now):
    r = state['last_result']
    days = _days_since(state['broken_since'], now)
    head = f"⚠️ AI 分析失敗：{r['reason']}。"
    dur = (f"自 {state['broken_since']} 起已持續 {days} 天。" if days
           else f"自 {state['broken_since']} 起。")
    impact = '期間沒有 AI 看多訊號，虛擬交易不會進場，影子紀錄也不會累積。'
    err = f"\n\n錯誤訊息：{r['error']}" if r.get('error') else ''
    return head + dur + impact + err


def main():
    now = datetime.now(TW)
    print(f"=== AI Health Check — {now.strftime('%Y-%m-%d %H:%M:%S')} ===", flush=True)
    result = assess(_load('data/watchlist_analysis.json', {}), _load('data/market_pulse.json', {}))
    print(f"  個股 {result['ok']}/{result['total']}，故障={result['broken']} {result['reason']}", flush=True)
    state, action = decide(_load(STATE_PATH, {}), result, now)
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    if not action or _nd is None:
        return
    try:
        if action == 'alert':
            _nd.card_engine_alert(alert_message(state, now), last_run=(state.get('last_ok') or '—'))
            print('  🚨 已推送 AI 故障通知', flush=True)
        else:
            _nd.send_embed(title='✅ AI 分析已恢復',
                           description=f"故障自 {state.get('recovered_from')} 起，現已恢復"
                                       f"（個股 {result['ok']}/{result['total']}）。",
                           color=0x16A34A, msg_type='engine_alert')
            print('  ✅ 已推送恢復通知', flush=True)
    except Exception as e:
        print(f"  ⚠️ Discord 推送失敗: {e}", flush=True)


if __name__ == '__main__':
    main()
