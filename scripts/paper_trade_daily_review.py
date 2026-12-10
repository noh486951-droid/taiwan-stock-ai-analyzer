"""
v10.9 虛擬投資盤後 AI Review（每日 18:00 執行一次）

設計重點（見 docs/paper_trade_daily_review.md）：
  - 只對「已啟用 enable_ai_review=true」的 user 執行
  - 每個持倉丟一次 Gemini，要求回 JSON: {action, new_stop_loss, new_target_price, confidence, reason}
  - 硬性防呆：
      · confidence < 70 不採納
      · stop_loss 只能往上（trailing）
      · new_stop 不能超過現價 ×0.99（太緊）
      · new_stop 不能高於最近 3 日低點 ×0.98（給波動空間）
      · new_target 必須 ≥ 現價 ×1.02
      · new_target 不能超過 entry ×2.5
      · 最小持有日前不調整
  - 每次調整寫入 position['adjustments'] 陣列供 UI 顯示與審計
  - 不碰出場邏輯：AI 只能建議調整停損/目標，真正出場仍由盤中引擎的 6 硬規則判斷
"""
import os
import sys
import json
import time
from datetime import datetime, timedelta

# v11.10: Discord 推送（保護式 import）
try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import notify_discord as _nd
except Exception:
    _nd = None

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

import pytz
import requests

# 重用 stock_names 做中文對照
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from stock_names import cn_name
except Exception:
    def cn_name(sym, fallback=None):
        return fallback or sym

tw_tz = pytz.timezone('Asia/Taipei')
now = datetime.now(tw_tz)


def _review_session_date(dt):
    """這次盤後檢討對應的交易日。

    v13.5.0：排程是 18:00，但 GitHub 常延遲到 22:00~隔天 02:00 才跑。
    原本用執行當下的日期 → 週四的檢討在週五凌晨跑，被當成週五（還發出週報）；
    週五的檢討若拖到週六，被週末判斷整個略過。08:00 前執行一律視為前一天的檢討。
    """
    return (dt - timedelta(days=1)).date() if dt.hour < 8 else dt.date()


review_date = _review_session_date(now)
today_str = review_date.isoformat()

WORKER_URL = os.environ.get('WORKER_URL', 'https://tw-stock-ai-proxy.noh486951-e8a.workers.dev')
ENGINE_SECRET = os.environ.get('PAPER_TRADE_ENGINE_SECRET', '')

# Gemini keys（盤後 review 壓力小，用 secondary 為主，其他 fallback）
KEY_CHAIN = [
    os.environ.get('GOOGLE_API_KEY2'),
    os.environ.get('GOOGLE_API_KEY3'),
    os.environ.get('GOOGLE_API_KEY'),
]
KEY_CHAIN = [k for k in KEY_CHAIN if k]
# v13.8.0：正式版優先（預覽版隨時可能下架）
MODEL_CHAIN = ['gemini-3.1-flash-lite', 'gemini-3.1-flash-lite-preview', 'gemini-2.5-flash']

print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] Paper Trade Daily Review starting...", flush=True)

if not ENGINE_SECRET:
    print("  ⚠️ PAPER_TRADE_ENGINE_SECRET not set — skipping.", flush=True)
    sys.exit(0)
if not KEY_CHAIN:
    print("  ⚠️ 無任何 Gemini key — skipping.", flush=True)
    sys.exit(0)
FORCE = os.environ.get('FORCE_DAILY_REVIEW', '').strip() in ('1', 'true', 'yes')
if review_date.weekday() >= 5 and not FORCE:
    print(f"  ⏰ Weekend ({review_date.strftime('%A')} {today_str}), skipping. (set FORCE_DAILY_REVIEW=1 to bypass)", flush=True)
    sys.exit(0)


# ============================================================
# 工具
# ============================================================

def _load_json(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        print(f"  ⚠️ load {path} failed: {e}", flush=True)
        return None


def _safe_json_loads(text):
    import re
    if not isinstance(text, str):
        return None
    s = text.strip()
    if s.startswith('```'):
        s = s.split('\n', 1)[1] if '\n' in s else s
        if s.rstrip().endswith('```'):
            s = s.rstrip()[:-3]
    try:
        return json.loads(s)
    except Exception:
        pass
    m = re.search(r'\{.*\}', s, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            return None
    return None


def call_gemini(prompt, max_attempts_per_key=1):
    """跑 key×model 矩陣，回傳解析後的 JSON dict 或 None"""
    for model in MODEL_CHAIN:
        for key in KEY_CHAIN:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
            body = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.3,
                    "maxOutputTokens": 600,
                    "responseMimeType": "application/json",
                },
            }
            try:
                r = requests.post(url, json=body, timeout=30)
                if r.status_code in (429, 503):
                    print(f"    ⚠️ {model} key={key[:6]} {r.status_code}, 換下一把", flush=True)
                    time.sleep(2)
                    continue
                r.raise_for_status()
                data = r.json()
                text = data.get('candidates', [{}])[0].get('content', {}).get('parts', [{}])[0].get('text', '')
                parsed = _safe_json_loads(text)
                if parsed:
                    return parsed
                print(f"    ⚠️ {model} JSON 解析失敗，原文: {text[:200]}", flush=True)
            except Exception as e:
                print(f"    ⚠️ {model} key={key[:6]} 錯誤: {e}", flush=True)
    return None


def get_all_users():
    url = f"{WORKER_URL}/api/paper-trade/all-users"
    try:
        r = requests.get(url, headers={'X-Engine-Secret': ENGINE_SECRET}, timeout=15)
        r.raise_for_status()
        return r.json().get('users', [])
    except Exception as e:
        print(f"  ⚠️ Fetch users failed: {e}", flush=True)
        return []


def get_portfolio(uid):
    url = f"{WORKER_URL}/api/paper-trade?uid={uid}&engine=1"
    headers = {"X-Engine": "1", "X-Engine-Secret": ENGINE_SECRET}
    try:
        r = requests.get(url, headers=headers, timeout=15)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print(f"  ⚠️ Get portfolio {uid} failed: {e}", flush=True)
        return None


def save_portfolio(uid, portfolio):
    url = f"{WORKER_URL}/api/paper-trade"
    body = {
        "uid": uid,
        "engine": True,
        "engine_secret": ENGINE_SECRET,
        "positions": portfolio.get('positions'),
        "last_review_status": portfolio.get('last_review_status'),
        # v12.7.1：_record_daily_snapshot 有寫進 portfolio dict，但這裡漏送 → KV 永遠沒快照
        "daily_snapshots": portfolio.get('daily_snapshots'),
    }
    try:
        r = requests.post(url, json=body, timeout=15)
        r.raise_for_status()
        return True
    except Exception as e:
        print(f"  ⚠️ Save portfolio {uid} failed: {e}", flush=True)
        return False


# ============================================================
# 決策邏輯
# ============================================================

def _recent_3d_low(stock_data):
    """從 watchlist 資料中找最近 3 天收盤低點，作為停損下限保護"""
    if not stock_data:
        return None
    hist = stock_data.get('history') or stock_data.get('price_history') or []
    lows = []
    for bar in hist[-3:] if isinstance(hist, list) else []:
        v = bar.get('low') if isinstance(bar, dict) else None
        if isinstance(v, (int, float)) and v > 0:
            lows.append(v)
    if lows:
        return min(lows)
    # fallback：用現價 ×0.95 粗估
    price = stock_data.get('price')
    if isinstance(price, (int, float)):
        return price * 0.95
    return None


def _trading_days_held(entry_date):
    from datetime import date, timedelta
    try:
        a = datetime.strptime(entry_date[:10], '%Y-%m-%d').date()
    except Exception:
        return 0
    today = review_date
    n, d = 0, a
    while d < today:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def build_review_prompt(sym, pos, stock_data):
    """組出給 Gemini 的 prompt — 強調「真實操盤手」語氣 + 結構化 JSON 回傳"""
    ai = (stock_data or {}).get('ai_analysis') or {}
    tech = (stock_data or {}).get('technical') or {}
    inst = (stock_data or {}).get('institutional') or {}
    news_sent = (stock_data or {}).get('news_sentiment') or {}
    price = (stock_data or {}).get('price')
    change_pct = (stock_data or {}).get('change_pct')
    held = _trading_days_held(pos.get('entry_date', today_str))
    pnl_pct = None
    if price and pos.get('entry_price'):
        pnl_pct = round((price - pos['entry_price']) / pos['entry_price'] * 100, 2)
    name = cn_name(sym, pos.get('name') or sym)

    context = {
        "symbol": sym,
        "name": name,
        "entry_date": pos.get('entry_date'),
        "entry_price": pos.get('entry_price'),
        "held_trading_days": held,
        "current_price": price,
        "today_change_pct": change_pct,
        "unrealized_pnl_pct": pnl_pct,
        "current_stop_loss": pos.get('stop_loss'),
        "current_target_price": pos.get('target_price'),
        "entry_verdict": pos.get('entry_verdict'),
        "entry_confidence": pos.get('entry_confidence'),
        "today_ai_verdict": ai.get('verdict'),
        "today_ai_confidence": ai.get('confidence'),
        "today_ai_summary": (ai.get('summary') or '')[:200],
        "technical": {
            "RSI": tech.get('RSI'), "MA5": tech.get('MA5'), "MA20": tech.get('MA20'),
            "MACD_hist": tech.get('MACD_hist'),
        },
        "institutional_today": {
            "foreign_today": (inst.get('foreign') or {}).get('today'),
            "trust_today": (inst.get('trust') or {}).get('today'),
            "dealer_today": (inst.get('dealer') or {}).get('today'),
        } if inst else None,
        "news_sentiment": news_sent.get('verdict') if news_sent else None,
        "existing_adjustments_count": len(pos.get('adjustments', [])),
    }

    return f"""你是一位真實的台股操盤手，正在盤後（18:00）檢討自己今天持倉的交易紀律。
這一檔是你自己進場的，停損/目標是你自己當初設的，現在請根據今日最新收盤資料決定：
  1. 停損要不要上拉（trailing stop，只能往上不能往下）
  2. 目標價要不要調整（可上可下，但要有邏輯）

【今日這檔持倉的完整資料】
{json.dumps(context, ensure_ascii=False, indent=2)}

【你必須回傳的 JSON 格式（不要用 markdown 包，不要多餘文字）】
{{
  "action": "hold" | "tighten_stop" | "raise_target" | "both",
  "new_stop_loss": <number 或 null>,     // 若不動就填 null
  "new_target_price": <number 或 null>,  // 若不動就填 null
  "confidence": <0-100 整數>,            // 對這個建議的信心度
  "reason": "<100 字內中文說明>"
}}

【決策原則】
- 如果股價已獲利 ≥5%：強烈考慮把停損上拉到成本價附近（保本）
- 如果股價已獲利 ≥10%：停損上拉到成本 +3~5%，鎖住部分利潤
- 如果法人今日大買（外資+投信 > 0）：可考慮上修目標價
- 如果 RSI > 80 且出現爆量：可上修目標並拉緊停損
- 如果訊號轉中性/偏空但尚未翻黑：建議 hold，讓引擎盤中規則處理
- 若整體沒有明確變化：action=hold，兩個數字都 null，confidence 可以低

只回 JSON，不要說任何其他話。
"""


def apply_guardrails(pos, proposal, current_price, recent_3d_low):
    """對 AI 建議套硬性防呆，回傳實際套用的變更列表 [(field, old, new, reason)]"""
    entry = pos.get('entry_price')
    cur_stop = pos.get('stop_loss')
    cur_target = pos.get('target_price')
    conf = proposal.get('confidence') or 0

    if conf < 70:
        return [], f"AI 信心度 {conf} 不足 70，不採納"

    applied = []
    new_stop = proposal.get('new_stop_loss')
    if isinstance(new_stop, (int, float)) and new_stop > 0 and cur_stop:
        reason_reject = None
        if new_stop < cur_stop:
            reason_reject = f"違反 trailing（新停損 {new_stop} < 舊停損 {cur_stop}）"
        elif current_price and new_stop > current_price * 0.99:
            reason_reject = f"太緊（新停損 {new_stop} > 現價 {current_price} × 0.99）"
        elif recent_3d_low and new_stop > recent_3d_low * 0.98:
            reason_reject = f"高於最近 3 日低點 × 0.98 ({round(recent_3d_low*0.98,2)})，易被洗掉"
        else:
            applied.append(('stop_loss', cur_stop, round(new_stop, 2), '✓ 通過'))
        if reason_reject:
            applied.append(('stop_loss', cur_stop, None, f"✗ 拒絕：{reason_reject}"))

    new_target = proposal.get('new_target_price')
    if isinstance(new_target, (int, float)) and new_target > 0 and cur_target and entry:
        reason_reject = None
        if current_price and new_target < current_price * 1.02:
            reason_reject = f"新目標 {new_target} < 現價 × 1.02，無上漲空間"
        elif new_target > entry * 2.5:
            reason_reject = f"新目標 {new_target} > 成本 × 2.5 ({round(entry*2.5,2)})，畫大餅"
        else:
            applied.append(('target_price', cur_target, round(new_target, 2), '✓ 通過'))
        if reason_reject:
            applied.append(('target_price', cur_target, None, f"✗ 拒絕：{reason_reject}"))

    return applied, None


def review_position(uid, sym, pos, watchlist_analysis, min_hold_days):
    stocks = (watchlist_analysis or {}).get('stocks') or {}
    sd = stocks.get(sym)
    if not sd:
        return {'status': 'no_data', 'sym': sym}

    held = _trading_days_held(pos.get('entry_date', today_str))
    if held < min_hold_days:
        return {'status': 'too_young', 'sym': sym, 'held': held}

    prompt = build_review_prompt(sym, pos, sd)
    proposal = call_gemini(prompt)
    if not proposal:
        return {'status': 'ai_failed', 'sym': sym}

    current_price = sd.get('price')
    recent_low = _recent_3d_low(sd)
    applied, reject_msg = apply_guardrails(pos, proposal, current_price, recent_low)

    # 真正套用通過的那些（非 ✗）
    changes_made = []
    for field, old, new, note in applied:
        if new is not None and note.startswith('✓'):
            pos[field] = new
            changes_made.append({'field': field, 'old': old, 'new': new})

    if changes_made:
        # 寫入 adjustments 歷史
        pos.setdefault('adjustments', []).append({
            'ts': now.strftime('%Y-%m-%d %H:%M:%S'),
            'source': 'daily_ai_review',
            'changes': changes_made,
            'ai_confidence': proposal.get('confidence'),
            'ai_reason': proposal.get('reason', ''),
        })
        # 標記此 position 是否曾被 AI 調整（讓出場時能寫 mode=adjusted）
        pos['ai_adjusted'] = True
        # v11.10：推 Discord（AI 調整通知）
        if _nd and _nd.should_notify_uid(uid):
            try:
                _nd.card_ai_adjust(
                    sym=sym,
                    name=pos.get('name') or sym,
                    changes=changes_made,
                    ai_reason=proposal.get('reason', ''),
                    confidence=proposal.get('confidence'),
                )
            except Exception as e:
                print(f"  ⚠️ Discord AI adjust push failed: {e}", flush=True)

    return {
        'status': 'ok',
        'sym': sym,
        'action': proposal.get('action'),
        'confidence': proposal.get('confidence'),
        'reason': proposal.get('reason', '')[:100],
        'guardrail_log': applied,
        'changes_applied': len(changes_made),
        'reject_msg': reject_msg,
    }


# ============================================================
# 主流程
# ============================================================

# ============================================================
# v11.6：失敗交易模式讀回（Post-mortem）
# ============================================================

def _rule_based_postmortem(history: list) -> dict:
    """純規則的失敗模式統計，無需 AI（避免空跑）。
    回傳 {
      total_loss, total_win, winrate,
      worst_reason, worst_regime,
      reason_breakdown: {reason: {count, avg_pnl}},
      regime_breakdown, hold_days_breakdown,
      verdicts_breakdown, signal_strength_breakdown,
      summary_zh
    }
    """
    if not history:
        return {"total": 0, "summary_zh": "尚無已平倉交易"}
    losses = [t for t in history if (t.get('pnl') or 0) < 0]
    wins = [t for t in history if (t.get('pnl') or 0) > 0]
    flat = [t for t in history if (t.get('pnl') or 0) == 0]
    n = len(history)
    winrate = round(len(wins) / n * 100, 1) if n else 0

    def _bucket(items, key, value_fn=None):
        agg = {}
        for t in items:
            k = key(t)
            if k is None:
                continue
            d = agg.setdefault(k, {"count": 0, "pnl_sum": 0.0})
            d["count"] += 1
            d["pnl_sum"] += t.get('pnl') or 0
        return {
            k: {"count": v["count"],
                "avg_pnl": round(v["pnl_sum"] / v["count"], 0)}
            for k, v in agg.items()
        }

    reason_breakdown = _bucket(losses, lambda t: t.get('exit_reason'))
    regime_breakdown = _bucket(losses, lambda t: t.get('entry_market_regime'))
    verdicts = _bucket(losses, lambda t: t.get('entry_verdict'))
    strength = _bucket(losses, lambda t: t.get('signal_strength'))

    # 持有天數分桶
    def _hold_bucket(t):
        h = t.get('hold_days') or 0
        if h <= 1: return "1 日內"
        if h <= 3: return "2-3 日"
        if h <= 7: return "4-7 日"
        return "8+ 日"
    hold_breakdown = _bucket(losses, _hold_bucket)

    # 找最痛的原因 / 盤勢
    worst_reason = max(reason_breakdown.items(),
                       key=lambda x: x[1]["count"], default=(None, None))[0]
    worst_regime = max(regime_breakdown.items(),
                       key=lambda x: x[1]["count"], default=(None, None))[0]

    bits = []
    if losses:
        avg_loss = sum(t.get('pnl') or 0 for t in losses) / len(losses)
        bits.append(f"已平倉 {n} 筆，勝率 {winrate}%（贏 {len(wins)} / 輸 {len(losses)}），平均虧損 {avg_loss:+.0f} 元")
    if worst_reason:
        c = reason_breakdown[worst_reason]["count"]
        bits.append(f"最常見虧損出場：{worst_reason}（{c} 次）")
    if worst_regime and worst_regime != 'unknown':
        c = regime_breakdown[worst_regime]["count"]
        bits.append(f"虧損集中在「{worst_regime}」盤勢（{c} 次）")
    summary_zh = "；".join(bits) if bits else "尚無顯著模式"

    return {
        "total": n,
        "wins": len(wins),
        "losses": len(losses),
        "flat": len(flat),
        "winrate_pct": winrate,
        "worst_exit_reason": worst_reason,
        "worst_regime": worst_regime,
        "reason_breakdown": reason_breakdown,
        "regime_breakdown": regime_breakdown,
        "verdicts_breakdown": verdicts,
        "signal_strength_breakdown": strength,
        "hold_days_breakdown": hold_breakdown,
        "summary_zh": summary_zh,
    }


def _ai_postmortem_summary(stats: dict, recent_losses: list) -> dict:
    """送到 Gemini 寫一段散戶可讀的反省 + 改進建議。
    失敗時回 None；只是輔助。
    """
    if not stats or stats.get('total', 0) < 5:
        return None  # 樣本不夠就不浪費 AI quota
    try:
        # 精簡只送虧損列表
        losses_brief = []
        for t in (recent_losses or [])[-15:]:
            losses_brief.append({
                "sym": t.get('sym'),
                "name": t.get('name'),
                "entry_price": t.get('entry_price'),
                "exit_price": t.get('exit_price'),
                "pnl_pct": t.get('pnl_pct'),
                "hold_days": t.get('hold_days'),
                "exit_reason": t.get('exit_reason'),
                "entry_verdict": t.get('entry_verdict'),
                "entry_confidence": t.get('entry_confidence'),
                "signal_strength": t.get('signal_strength'),
                "entry_market_regime": t.get('entry_market_regime'),
            })
        prompt = f"""
你是一位資深交易檢討教練。以下是某虛擬投資組合的歷史交易統計與最近虧損明細。
請用「客觀、可執行」的口吻，找出 2-4 個共同的失敗模式，並給出具體的改進規則。

統計摘要（規則式）：
{json.dumps(stats, ensure_ascii=False, indent=2)}

最近虧損明細（最多 15 筆）：
{json.dumps(losses_brief, ensure_ascii=False, indent=2)}

請以 JSON 回覆：
{{
  "patterns": [  // 2-4 條
    {{
      "pattern": "失敗模式（一句話，繁中）",
      "evidence": "支持證據（具體引用統計）",
      "fix_rule": "可執行的改進規則（例：『盤整盤勢時提高 confidence_threshold 到 85』）"
    }}
  ],
  "top_advice": "1 句最重要的調整建議（繁中）"
}}
        """
        return call_gemini(prompt)
    except Exception as e:
        print(f"  ⚠️ AI postmortem failed: {e}", flush=True)
        return None


def run_postmortem(portfolio: dict) -> dict | None:
    history = portfolio.get('history') or []
    if len(history) < 3:
        return None
    stats = _rule_based_postmortem(history)
    losses = [t for t in history if (t.get('pnl') or 0) < 0]
    ai_part = _ai_postmortem_summary(stats, losses)
    return {
        "ts": now.strftime('%Y-%m-%d %H:%M:%S'),
        "stats": stats,
        "ai_review": ai_part or {},
    }


def process_user(uid, watchlist_analysis):
    portfolio = get_portfolio(uid)
    if not portfolio:
        return
    settings = portfolio.get('settings') or {}

    # v13.5.0：同一交易日只檢討一次。CF Worker 18:10 與 GH 排程兩邊都會觸發，
    #   沒擋的話 Discord 每日總結會推兩次。
    #   日期放在 last_review_status 裡：save_portfolio 與 Worker 都是欄位白名單，
    #   新增頂層欄位會被默默丟掉。
    if (portfolio.get('last_review_status') or {}).get('review_date') == today_str and not FORCE:
        print(f"  ℹ️ [{uid}] {today_str} 已檢討過，略過", flush=True)
        return

    # v11.12 #E：先記今日 snapshot（不論有沒有 Discord 都要記）
    try:
        _record_daily_snapshot(portfolio, watchlist_analysis)
    except Exception as e:
        print(f"  ⚠️ snapshot failed: {e}", flush=True)

    # 推送前先存檔標記 —— 後面有幾條路徑不一定會存，當機重跑也不能重複推
    portfolio['last_review_status'] = {**(portfolio.get('last_review_status') or {}),
                                       'review_date': today_str}
    save_portfolio(uid, portfolio)

    # v11.11.5：Discord 每日總結 / 週報無條件先推（與 AI Review 開關無關）
    if _nd and _nd.should_notify_uid(uid):
        try:
            _push_daily_summary_to_discord(uid, portfolio, watchlist_analysis)
            print(f"  📲 [{uid}] daily summary pushed to Discord", flush=True)
        except Exception as e:
            print(f"  ⚠️ Discord daily summary failed: {e}", flush=True)
        # v11.12 E：附帶 PNG 走勢圖
        try:
            png = _generate_charts_png(portfolio, watchlist_analysis)
            if png:
                _nd.send_with_png(
                    title=f"📈 {today_str} 帳戶視覺化",
                    description="總資產走勢 / 月勝率 / 持倉分布",
                    color=0x8B5CF6,
                    png_bytes=png,
                    png_name=f"chart_{today_str.replace('-', '')}.png",
                    msg_type='daily_summary',
                )
                print(f"  📊 [{uid}] PNG chart pushed", flush=True)
        except Exception as e:
            print(f"  ⚠️ PNG chart push failed: {e}", flush=True)
        if review_date.weekday() == 4:
            try:
                _push_weekly_summary_to_discord(uid, portfolio)
                print(f"  📲 [{uid}] weekly summary pushed to Discord", flush=True)
            except Exception as e:
                print(f"  ⚠️ Discord weekly summary failed: {e}", flush=True)

    if not settings.get('enable_ai_review', False):
        print(f"  ℹ️ [{uid}] enable_ai_review=off, 已推總結但不跑 AI Review", flush=True)
        # 還是跑 post-mortem（純規則，不耗 API）
        try:
            pm = run_postmortem(portfolio)
            if pm:
                portfolio['post_mortem'] = pm
                save_portfolio(uid, portfolio)
        except Exception as e:
            print(f"  ⚠️ [{uid}] post-mortem failed: {e}", flush=True)
        return

    positions = portfolio.get('positions') or {}
    # v11.6：即使無持倉，仍跑 post-mortem 統計
    if not positions:
        print(f"  ℹ️ [{uid}] no positions; running post-mortem only", flush=True)
        try:
            pm = run_postmortem(portfolio)
            if pm:
                portfolio['post_mortem'] = pm
                save_portfolio(uid, portfolio)
                print(f"  📊 [{uid}] post-mortem: {pm['stats'].get('summary_zh', '-')}", flush=True)
        except Exception as e:
            print(f"  ⚠️ [{uid}] post-mortem failed: {e}", flush=True)
        return

    min_hold = settings.get('min_hold_trading_days', 3)
    reviews = []
    for sym in list(positions.keys()):
        result = review_position(uid, sym, positions[sym], watchlist_analysis, min_hold)
        reviews.append(result)
        status = result.get('status')
        name = cn_name(sym, positions[sym].get('name') or sym)
        if status == 'ok':
            print(f"  [{uid}] {name} ({sym}): action={result['action']} conf={result['confidence']} "
                  f"applied={result['changes_applied']} | {result['reason']}", flush=True)
            for (field, old, new, note) in result.get('guardrail_log', []):
                print(f"      {field}: {old} → {new}  {note}", flush=True)
        else:
            print(f"  · [{uid}] {name} ({sym}): {status}", flush=True)
        time.sleep(1.5)  # 節流：避開 Gemini 免費 QPS

    # v11.6：失敗模式讀回（每日盤後跑一次，無倉也跑）
    try:
        pm = run_postmortem(portfolio)
        if pm:
            portfolio['post_mortem'] = pm
            print(f"  📊 [{uid}] post-mortem: {pm['stats'].get('summary_zh', '-')}", flush=True)
    except Exception as e:
        print(f"  ⚠️ [{uid}] post-mortem failed: {e}", flush=True)

    portfolio['last_review_status'] = {
        'review_date': today_str,   # v13.5.0：防重複推送的依據，覆寫時不可漏掉
        'timestamp': now.strftime('%Y-%m-%d %H:%M:%S'),
        'reviewed': len(reviews),
        'applied_count': sum(1 for r in reviews if r.get('changes_applied', 0) > 0),
        'summary': [
            {
                'sym': r.get('sym'),
                'action': r.get('action'),
                'changes': r.get('changes_applied', 0),
                'reason': r.get('reason', '')[:60],
            }
            for r in reviews if r.get('status') == 'ok'
        ],
    }
    save_portfolio(uid, portfolio)
    # v11.11.5：Discord 推送已在 process_user 開頭執行（不受 enable_ai_review 影響）


def _record_daily_snapshot(portfolio, wa):
    """v11.12 E：每日 snapshot，用於 PNG 走勢圖"""
    try:
        cash = portfolio.get('cash', 0)
        positions = portfolio.get('positions') or {}
        stocks = (wa or {}).get('stocks', {})
        positions_value = 0
        for sym, p in positions.items():
            cur = (stocks.get(sym, {}).get('price')) or p.get('entry_price') or 0
            positions_value += cur * (p.get('shares') or 0)
        total = cash + positions_value
        history = portfolio.get('history') or []
        wins = sum(1 for t in history if (t.get('pnl') or 0) > 0)
        win_rate = wins / len(history) * 100 if history else 0
        snapshot = {
            'date': today_str,
            'total_assets': round(total, 0),
            'cash': round(cash, 0),
            'positions_value': round(positions_value, 0),
            'positions_count': len(positions),
            'total_trades': len(history),
            'wins': wins,
            'win_rate': round(win_rate, 1),
        }
        snaps = portfolio.setdefault('daily_snapshots', [])
        # 避免今日重複
        snaps = [s for s in snaps if s.get('date') != snapshot['date']]
        snaps.append(snapshot)
        # 保留近 365 天
        snaps.sort(key=lambda x: x['date'])
        portfolio['daily_snapshots'] = snaps[-365:]
    except Exception as e:
        print(f"  ⚠️ snapshot failed: {e}", flush=True)


def _generate_charts_png(portfolio, wa) -> bytes | None:
    """v11.12 E：用 matplotlib 畫帳戶曲線 + 持倉圓餅 + 月勝率柱狀
    回傳 PNG bytes，失敗回 None
    """
    try:
        import io
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        import matplotlib.font_manager as fm

        # v11.12.1：強制找到 CJK 字型，否則中文顯示為 □
        cjk_font = None
        # 1. 先試 Linux 上 fonts-noto-cjk 的標準路徑
        candidate_paths = [
            '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
            '/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc',
            '/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc',
        ]
        for p in candidate_paths:
            if os.path.exists(p):
                # 強制把字型加進 matplotlib
                fm.fontManager.addfont(p)
                cjk_font = fm.FontProperties(fname=p).get_name()
                print(f"  🅰️  載入 CJK 字型: {p} → {cjk_font}", flush=True)
                break

        # 2. fallback：掃 fontManager 找名字含 CJK / Noto / JhengHei 的
        if not cjk_font:
            for f in fm.fontManager.ttflist:
                nm = f.name
                if any(k in nm for k in ('CJK', 'Noto Sans CJK', 'Microsoft JhengHei',
                                           'PingFang', 'Source Han', 'Arial Unicode')):
                    cjk_font = nm
                    print(f"  🅰️  抓到 CJK 字型: {cjk_font}", flush=True)
                    break

        if cjk_font:
            plt.rcParams['font.sans-serif'] = [cjk_font, 'DejaVu Sans']
            plt.rcParams['font.family'] = 'sans-serif'
        else:
            print(f"  ⚠️ 找不到 CJK 字型，中文會顯示為方框", flush=True)
        plt.rcParams['axes.unicode_minus'] = False

        snaps = portfolio.get('daily_snapshots') or []
        history = portfolio.get('history') or []
        positions = portfolio.get('positions') or {}
        stocks = (wa or {}).get('stocks', {})
        init_capital = (portfolio.get('settings') or {}).get('initial_capital', 1_000_000)

        fig = plt.figure(figsize=(14, 9), dpi=110)
        fig.patch.set_facecolor('#0a0a0a')

        # (1) 帳戶總資產曲線（左上 + 跨上半）
        ax1 = plt.subplot2grid((2, 2), (0, 0), colspan=2)
        if len(snaps) >= 2:
            dates = [s['date'][5:] for s in snaps]
            totals = [s['total_assets'] for s in snaps]
            ax1.plot(dates, totals, color='#4f9cff', linewidth=2.2, marker='o', markersize=4)
            ax1.axhline(init_capital, color='#888', linestyle='--', linewidth=1, alpha=0.5, label=f'初始 ${init_capital:,.0f}')
            ax1.fill_between(range(len(dates)), totals, init_capital,
                              where=[t >= init_capital for t in totals], alpha=0.2, color='#ef4444', label='獲利區')
            ax1.fill_between(range(len(dates)), totals, init_capital,
                              where=[t < init_capital for t in totals], alpha=0.2, color='#22c55e', label='虧損區')
            ax1.set_title('💰 總資產走勢', color='#e4e4e7', fontsize=14, pad=12)
            ax1.set_facecolor('#0f0f0f')
            ax1.tick_params(colors='#aaa', labelsize=9)
            ax1.legend(loc='upper left', facecolor='#1a1a1a', edgecolor='none', labelcolor='#aaa')
            for sp in ax1.spines.values():
                sp.set_color('#333')
            if len(dates) > 14:
                step = max(1, len(dates) // 10)
                ax1.set_xticks(range(0, len(dates), step))
                ax1.set_xticklabels([dates[i] for i in range(0, len(dates), step)], rotation=30, ha='right')
        else:
            ax1.text(0.5, 0.5, '快照資料不足（需要至少 2 天）',
                     ha='center', va='center', color='#888', transform=ax1.transAxes, fontsize=12)
            ax1.set_facecolor('#0f0f0f')

        # (2) 月勝率柱狀（左下）
        ax2 = plt.subplot2grid((2, 2), (1, 0))
        from collections import defaultdict
        monthly = defaultdict(lambda: {'win': 0, 'total': 0})
        for t in history:
            ed = (t.get('exit_date') or '')[:7]
            if not ed:
                continue
            monthly[ed]['total'] += 1
            if (t.get('pnl') or 0) > 0:
                monthly[ed]['win'] += 1
        if monthly:
            months = sorted(monthly.keys())[-6:]   # 近 6 個月
            rates = [monthly[m]['win'] / monthly[m]['total'] * 100 for m in months]
            colors = ['#ef4444' if r >= 50 else '#22c55e' for r in rates]   # 台股紅綠
            ax2.bar(months, rates, color=colors, edgecolor='#444')
            ax2.axhline(50, color='#888', linestyle='--', linewidth=0.8, alpha=0.5)
            ax2.set_title('📊 月勝率（近 6 月）', color='#e4e4e7', fontsize=12)
            ax2.set_ylim(0, 100)
            ax2.set_ylabel('勝率 %', color='#aaa')
            ax2.set_facecolor('#0f0f0f')
            ax2.tick_params(colors='#aaa', labelsize=9)
            for i, (m, r) in enumerate(zip(months, rates)):
                ax2.text(i, r + 2, f'{r:.0f}%', ha='center', color='#e4e4e7', fontsize=9)
            for sp in ax2.spines.values():
                sp.set_color('#333')
        else:
            ax2.text(0.5, 0.5, '尚無交易', ha='center', va='center', color='#888',
                     transform=ax2.transAxes, fontsize=11)
            ax2.set_facecolor('#0f0f0f')

        # (3) 持倉圓餅（右下）
        ax3 = plt.subplot2grid((2, 2), (1, 1))
        if positions:
            labels = []
            sizes = []
            for sym, p in positions.items():
                cur = (stocks.get(sym, {}).get('price')) or p.get('entry_price') or 0
                mv = cur * (p.get('shares') or 0)
                if mv > 0:
                    # v11.12.1：用中文股名（從 stock_names）
                    zh = cn_name(sym, p.get('name')) or sym.replace('.TW', '').replace('.TWO', '')
                    labels.append(zh)
                    sizes.append(mv)
            if sizes:
                colors_pie = ['#4f9cff', '#6f5dff', '#ef4444', '#22c55e', '#fbbf24', '#a855f7', '#10b981', '#f59e0b']
                ax3.pie(sizes, labels=labels, autopct='%1.1f%%',
                         colors=colors_pie[:len(sizes)],
                         textprops={'color': '#e4e4e7', 'fontsize': 9},
                         wedgeprops={'edgecolor': '#0a0a0a', 'linewidth': 2})
                ax3.set_title('🎫 持倉組合', color='#e4e4e7', fontsize=12)
        else:
            ax3.text(0.5, 0.5, '無持倉', ha='center', va='center', color='#888',
                     transform=ax3.transAxes, fontsize=11)
            ax3.set_facecolor('#0f0f0f')

        plt.tight_layout()
        buf = io.BytesIO()
        plt.savefig(buf, format='png', facecolor='#0a0a0a', edgecolor='none')
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        print(f"  ⚠️ chart png failed: {e}", flush=True)
        return None


def _push_daily_summary_to_discord(uid, portfolio, wa):
    """每日盤後推總結卡片"""
    settings = portfolio.get('settings') or {}
    init_capital = settings.get('initial_capital', 1_000_000)
    cash = portfolio.get('cash', 0)
    positions = portfolio.get('positions') or {}
    history = portfolio.get('history') or []

    # 1. 持倉市值 + 浮動損益
    stocks = (wa or {}).get('stocks', {})
    pos_list = []
    positions_value = 0
    for sym, pos in positions.items():
        cur_price = stocks.get(sym, {}).get('price') or pos.get('entry_price')
        mv = cur_price * pos.get('shares', 0)
        cost = pos.get('entry_cost') or 0
        pnl = mv - cost
        pnl_pct = pnl / cost * 100 if cost else 0
        positions_value += mv
        pos_list.append({
            'sym': sym, 'name': pos.get('name') or sym,
            'pnl': pnl, 'pnl_pct': pnl_pct,
        })
    pos_list.sort(key=lambda x: -x['pnl_pct'])
    total_assets = cash + positions_value

    # 2. 今日已實現損益（出場日 = 今日）
    today_realized = sum(t.get('pnl') or 0 for t in history if t.get('exit_date') == today_str)
    today_realized_pct = today_realized / init_capital * 100 if init_capital else 0

    # 3. 累積勝率
    win = sum(1 for t in history if (t.get('pnl') or 0) > 0)
    loss = sum(1 for t in history if (t.get('pnl') or 0) < 0)

    # 4. 隔日大事（macro）
    tomorrow_macro = []
    try:
        if os.path.exists('data/macro_calendar.json'):
            with open('data/macro_calendar.json', 'r', encoding='utf-8') as f:
                mc = json.load(f) or {}
            from datetime import date as _date, timedelta as _td
            tomorrow = (review_date + _td(days=1)).isoformat()
            for e in (mc.get('next_7_days') or []):
                if e.get('date') == tomorrow and e.get('importance') in ('high', 'medium'):
                    tomorrow_macro.append(e)
    except Exception:
        pass

    _nd.card_daily_summary(
        date_str=today_str,
        total_assets=total_assets,
        init_capital=init_capital,
        cash=cash,
        positions_value=positions_value,
        today_pnl=today_realized,
        today_pnl_pct=today_realized_pct,
        win_trades=win, loss_trades=loss, total_trades=win + loss,
        positions=pos_list,
        tomorrow_macro=tomorrow_macro,
    )


def _push_weekly_summary_to_discord(uid, portfolio):
    """週五盤後推當週交易回顧"""
    history = portfolio.get('history') or []
    today = review_date
    # 本週週一日期
    week_start = today - timedelta(days=today.weekday())
    week_start_str = week_start.isoformat()
    week_trades = [t for t in history
                   if (t.get('exit_date') or '') >= week_start_str
                   and (t.get('exit_date') or '') <= today.isoformat()]
    if not week_trades:
        return  # 本週無交易就不推
    win = sum(1 for t in week_trades if (t.get('pnl') or 0) > 0)
    loss = sum(1 for t in week_trades if (t.get('pnl') or 0) < 0)
    total_pnl = sum(t.get('pnl') or 0 for t in week_trades)
    week_label = f"{week_start_str} ~ {today.isoformat()}"
    _nd.card_weekly_summary(
        week_label=week_label,
        trades_this_week=week_trades,
        win_count=win,
        loss_count=loss,
        total_pnl=total_pnl,
    )


def main():
    wa = _load_json('data/watchlist_analysis.json')
    if not wa:
        print("  ⚠️ 無 watchlist_analysis.json", flush=True)
        return
    users = get_all_users()
    if not users:
        print("  ℹ️ 無 paper_trade 使用者", flush=True)
        return
    print(f"  👥 檢查 {len(users)} 個使用者", flush=True)
    for uid in users:
        try:
            process_user(uid, wa)
        except Exception as e:
            print(f"  ❌ user {uid} failed: {e}", flush=True)
        time.sleep(1)
    print(f"[{now.strftime('%H:%M:%S')}] Daily Review done.", flush=True)


if __name__ == '__main__':
    main()
