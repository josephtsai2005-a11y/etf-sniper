"""
ai_virtual_trader.py
AI模擬倉 —— 「主動出擊版」持倉模擬器（2026-12-24新增）

設計背景：
  使用者提出的原始需求：「做一個股票投資器，在推薦的名單裡面，先挑1-2支股票，然後
  開始投資，每次根據你的分析（技術分析和市場資訊等等）來進行投資，不一定要每天都
  投資，但只要有訊號出現，你會主動告知，然後由我來進行買賣，然後看看收益狀況如何」。

  研究後發現 position_manager.py（「我的持倉」／「持倉監控」頁面）已經把「決策輔助」
  這一半做得很完整：進場規則篩選（get_entry_candidates）、出場四重條件
  （evaluate_open_positions）、損益總表／月淨收入（get_closed_trades /
  get_monthly_net_income）都已經存在、也已經在正式使用（真實持倉）。

  但position_manager.py刻意設計成「決策輔助」而非「自動」：進場需要使用者手動登記
  買進、出場只會「建議」而不會自動執行。這是對的設計——那是真錢。
  這個模組不一樣：這是「虛擬／模擬」倉位，目的是讓使用者觀察系統自己選股、自己判斷
  進出場的邏輯「說得通不通」，不涉及真實下單，所以在這裡刻意做成更「主動」：
    1. 系統自己從「多方驗證名單」挑出幾檔候選（重用position_manager.get_entry_candidates
       的篩選規則），列出理由，推播LINE通知使用者去Streamlit頁面「AI模擬倉」挑選
       （使用者2026-12-24確認：從多方驗證名單開始，但提供幾項選擇讓使用者自己選，
       不是系統自己完全自動決定買哪一檔）
    2. 使用者選定後，系統「虛擬」記錄進場（進場價=當天收盤價，固定1張1000股的虛擬
       張數，方便損益金額算出來有感，不代表使用者實際要準備這麼多資金）
    3. 之後每天系統自動評估出場條件（沿用position_manager同一套四重條件：停損/停利/
       訊號轉弱/技術面提早轉弱），只要觸發就「自動」虛擬出場（不像真倉需要使用者按
       確認鈕——這裡是模擬，不是真錢，自動執行才能真正做到「主動出擊」且不漏接訊號），
       並推播LINE說明觸發了哪些原因
    4. 出場後空出來的名額，當次執行就會立刻重新挑選候選、推播新一批選項
       （使用者2026-12-24確認：出場後自動補新標的）

  LINE推播：使用者2026-12-24明確選擇「開啟LINE推播」，重用main.py既有的
  send_line_notify()（LINE_NOTIFY_TOKEN已存在的基礎設施，過去只用在①警告訊息
  ②AI報告前300字 ③每日聰明錢Top5，這是第一次用在「你實際的虛擬部位觸發訊號」這種
  專屬事件上）。

  跟position_manager.py的關係：刻意完全獨立（不同Sheet、不同函式），不共用也不修改
  position_manager.py本身的任何程式碼或資料——使用者原話是「複製一個版本」，這裡
  是真的另外開一個資料表、另一套邏輯，真倉（我的持倉）完全不受影響、風險為零。
  唯一重用的是position_manager.get_entry_candidates()（純函式，只讀取傳入的
  DataFrame做篩選排序，不碰任何Sheet，重用它不會對position_manager.py的既有行為
  有任何影響）。
"""
import logging
import time
from datetime import datetime

import pandas as pd
import pytz
import gspread

log = logging.getLogger(__name__)
TW_TZ = pytz.timezone("Asia/Taipei")

# ── Sheet定義 ──────────────────────────────────────────────
SHEET_SIM_POSITIONS = "AI模擬倉"
SHEET_SIM_CANDIDATES = "AI模擬倉候選"

SIM_POSITION_COLS = [
    "股票代號", "股票名稱", "進場日期", "進場價", "虛擬股數", "進場理由",
    "自訂停損%", "自訂停利%", "狀態", "出場日期", "出場價", "出場原因", "最後檢查日期",
]
SIM_CANDIDATE_COLS = [
    "股票代號", "股票名稱", "綜合評分", "買超轉換率%", "收盤價",
    "技術面提早轉強", "進場理由", "產生日期", "狀態",
]

STATUS_OPEN = "持有中"
STATUS_CLOSED = "已出場"
CANDIDATE_PENDING = "待選"
CANDIDATE_CHOSEN = "已選擇"
CANDIDATE_EXPIRED = "已過期"

# ── 模擬參數 ──────────────────────────────────────────────
# 同時最多追蹤幾檔虛擬部位（使用者2026-12-24確認：1-2檔，出場後自動補新標的）
MAX_VIRTUAL_POSITIONS = 2
# 每次候選要列出幾檔讓使用者挑（不是每個空位各挑一檔，是同一批列出來，
# 使用者自己從裡面選1-2檔——使用者原話：「提供幾項股票選擇，讓我選擇」）
CANDIDATE_POOL_SIZE = 5
# 虛擬張數固定1張（1000股），只是為了讓損益金額看起來有感、方便跟真倉的習慣對照，
# 不代表使用者實際要準備這麼多資金（這整個模組都是虛擬模擬，不牽涉真實下單）
SIM_SHARES_PER_TRADE = 1000

# 出場參數：沿用position_manager.py同樣的預設值（同一套規則邏輯，獨立的一份常數，
# 避免這個模組跟position_manager.py之間有任何import依賴）
DEFAULT_STOP_LOSS_PCT = 10.0
DEFAULT_TAKE_PROFIT_PCT = 25.0
SIGNAL_WEAKEN_SCORE_DROP = 2.0
TECH_WEAKEN_KD_SIGNALS = {"🔴 死亡交叉", "🍂 醞釀死亡交叉"}
TECH_WEAKEN_MACD_SIGNALS = {"🔴 死亡交叉", "🍂 多方動能趨緩"}

TRANSACTION_TAX_RATE = 0.003  # 證券交易稅0.3%，跟position_manager.py一致


def _with_retry(func, retries: int = 3, base_delay: float = 2.0):
    """Google Sheets API 429重試包裝器（跟position_manager.py同款邏輯，獨立一份避免import依賴）"""
    last_error = None
    for attempt in range(retries + 1):
        try:
            return func()
        except gspread.exceptions.APIError as e:
            last_error = e
            is_rate_limit = "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e) or "Quota exceeded" in str(e)
            if is_rate_limit and attempt < retries:
                wait = base_delay * (attempt + 1)
                log.warning(f"Google Sheets API頻率限制，{wait}秒後重試（第{attempt+1}次）: {e}")
                time.sleep(wait)
                continue
            raise
    raise last_error


# ── 虛擬倉位讀寫 ──────────────────────────────────────────────

def _load_sim_positions(ss) -> pd.DataFrame:
    try:
        ws = _with_retry(lambda: ss.worksheet(SHEET_SIM_POSITIONS))
        vals = _with_retry(lambda: ws.get_all_values())
        if len(vals) < 2:
            return pd.DataFrame(columns=SIM_POSITION_COLS)
        df = pd.DataFrame(vals[1:], columns=vals[0])
        for c in SIM_POSITION_COLS:
            if c not in df.columns:
                df[c] = ""
        return df
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame(columns=SIM_POSITION_COLS)
    except Exception as e:
        log.warning(f"讀取AI模擬倉失敗: {e}")
        return pd.DataFrame(columns=SIM_POSITION_COLS)


def _write_sim_positions(ss, df: pd.DataFrame):
    def _do_write():
        header = df.columns.tolist()
        rows = df.fillna("").astype(str).values.tolist()
        existing = [ws.title for ws in ss.worksheets()]
        if SHEET_SIM_POSITIONS not in existing:
            ws = ss.add_worksheet(title=SHEET_SIM_POSITIONS, rows=500, cols=15)
        else:
            ws = ss.worksheet(SHEET_SIM_POSITIONS)
        ws.clear()
        ws.append_row(header)
        if rows:
            ws.append_rows(rows, value_input_option="USER_ENTERED")

    try:
        _with_retry(_do_write)
    except Exception as e:
        log.warning(f"寫入AI模擬倉失敗: {e}")


# ── 候選讀寫 ──────────────────────────────────────────────

def _load_candidates(ss) -> pd.DataFrame:
    try:
        ws = _with_retry(lambda: ss.worksheet(SHEET_SIM_CANDIDATES))
        vals = _with_retry(lambda: ws.get_all_values())
        if len(vals) < 2:
            return pd.DataFrame(columns=SIM_CANDIDATE_COLS)
        df = pd.DataFrame(vals[1:], columns=vals[0])
        for c in SIM_CANDIDATE_COLS:
            if c not in df.columns:
                df[c] = ""
        return df
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame(columns=SIM_CANDIDATE_COLS)
    except Exception as e:
        log.warning(f"讀取AI模擬倉候選失敗: {e}")
        return pd.DataFrame(columns=SIM_CANDIDATE_COLS)


def _write_candidates(ss, df: pd.DataFrame):
    def _do_write():
        header = df.columns.tolist()
        rows = df.fillna("").astype(str).values.tolist()
        existing = [ws.title for ws in ss.worksheets()]
        if SHEET_SIM_CANDIDATES not in existing:
            ws = ss.add_worksheet(title=SHEET_SIM_CANDIDATES, rows=200, cols=10)
        else:
            ws = ss.worksheet(SHEET_SIM_CANDIDATES)
        ws.clear()
        ws.append_row(header)
        if rows:
            ws.append_rows(rows, value_input_option="USER_ENTERED")

    try:
        _with_retry(_do_write)
    except Exception as e:
        log.warning(f"寫入AI模擬倉候選失敗: {e}")


# ── ① 候選產生 ──────────────────────────────────────────────

def _build_entry_reason(row) -> str:
    """把篩選用的欄位組成一句人看得懂的進場理由，供LINE推播與畫面顯示"""
    parts = []
    score = pd.to_numeric(row.get("綜合評分"), errors="coerce")
    if pd.notna(score):
        parts.append(f"評分{score}分")
    conv = pd.to_numeric(row.get("買超轉換率%"), errors="coerce")
    if pd.notna(conv):
        parts.append(f"買超轉換率{conv}%")
    held = row.get("持有ETF數")
    if held not in (None, "", "nan"):
        parts.append(f"{held}檔ETF同時持有")
    tech = row.get("技術面提早轉強")
    if tech:
        parts.append(f"技術面：{tech}")
    low_pct = row.get("距離60日低點漲幅%")
    if low_pct not in (None, "", "nan"):
        parts.append(f"距60日低點+{low_pct}%")
    return "、".join(parts) if parts else "符合多方驗證名單進場篩選條件"


def generate_candidates(ss, cross_df: pd.DataFrame, pool_size: int = CANDIDATE_POOL_SIZE,
                         max_positions: int = MAX_VIRTUAL_POSITIONS) -> pd.DataFrame:
    """
    從「多方驗證名單」挑出候選名單，寫入「AI模擬倉候選」供使用者在Streamlit頁面挑選。

    只有在「還有空位」且「目前沒有尚未處理的候選」時才會產生新一批——避免使用者
    還沒決定上一批要選哪一檔，系統就又洗掉重新產生一批不一樣的候選，使用者會無所適從。
    使用者想要「換一批」可以在畫面上按按鈕呼叫 reject_all_candidates() 清空候選，
    下次執行就會重新產生。

    回傳：這次新產生的候選DataFrame（空表代表這次沒有產生新候選，可能是名額已滿，
    或是還有未處理的候選在等使用者決定）
    """
    from position_manager import get_entry_candidates, ENTRY_MAX_PRICE

    positions_df = _load_sim_positions(ss)
    held_codes = set()
    if not positions_df.empty:
        held_codes = set(
            positions_df[positions_df["狀態"] == STATUS_OPEN]["股票代號"].astype(str).str.strip()
        )

    candidates_df = _load_candidates(ss)
    pending = pd.DataFrame()
    if not candidates_df.empty:
        pending = candidates_df[candidates_df["狀態"] == CANDIDATE_PENDING]

    open_slots = max_positions - len(held_codes)
    if open_slots <= 0:
        log.info("AI模擬倉：目前虛擬部位已滿，暫不產生新候選")
        return pd.DataFrame()
    if not pending.empty:
        log.info(f"AI模擬倉：目前還有{len(pending)}檔候選尚未決定，暫不覆蓋，等使用者選擇或換一批")
        return pd.DataFrame()

    if cross_df is None or cross_df.empty:
        return pd.DataFrame()

    pool = cross_df[~cross_df["股票代號"].astype(str).str.strip().isin(held_codes)].copy()
    picked = get_entry_candidates(pool, max_positions=pool_size, max_price=ENTRY_MAX_PRICE)
    if picked.empty:
        log.info("AI模擬倉：今天沒有符合進場規則的候選")
        return pd.DataFrame()

    today_str = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    rows = []
    for _, r in picked.iterrows():
        rows.append({
            "股票代號": str(r.get("股票代號", "")).strip(),
            "股票名稱": r.get("股票名稱", ""),
            "綜合評分": r.get("綜合評分", ""),
            "買超轉換率%": r.get("買超轉換率%", ""),
            "收盤價": r.get("收盤價", ""),
            "技術面提早轉強": r.get("技術面提早轉強", ""),
            "進場理由": _build_entry_reason(r),
            "產生日期": today_str,
            "狀態": CANDIDATE_PENDING,
        })
    new_candidates = pd.DataFrame(rows)
    _write_candidates(ss, new_candidates)
    log.info(f"AI模擬倉：產生{len(new_candidates)}檔新候選（目前空位{open_slots}）")
    return new_candidates


def format_candidates_for_line(candidates_df: pd.DataFrame) -> str:
    """把候選名單格式化成LINE推播文字"""
    if candidates_df.empty:
        return ""
    lines = ["\n🤖 AI模擬倉 —— 新候選名單\n"]
    for _, r in candidates_df.iterrows():
        lines.append(f"・{r['股票代號']} {r['股票名稱']}｜{r['進場理由']}")
    lines.append("\n請到「AI模擬倉」頁面挑選要進場的標的")
    return "\n".join(lines)


def reject_all_candidates(ss):
    """使用者按「換一批」：把目前所有待選候選標記為已過期，下次執行會重新產生"""
    df = _load_candidates(ss)
    if df.empty:
        return
    df.loc[df["狀態"] == CANDIDATE_PENDING, "狀態"] = CANDIDATE_EXPIRED
    _write_candidates(ss, df)


# ── ② 使用者確認進場 ──────────────────────────────────────────────

def confirm_entry(ss, code: str, shares: float = SIM_SHARES_PER_TRADE,
                   stop_loss_pct: float = DEFAULT_STOP_LOSS_PCT,
                   take_profit_pct: float = DEFAULT_TAKE_PROFIT_PCT) -> str:
    """
    使用者在Streamlit頁面點選某檔候選進場：
      1. 用候選紀錄裡當時的收盤價當進場價、進場理由直接沿用候選產生時寫好的理由
      2. 寫入一筆新的「持有中」虛擬倉位
      3. 這一批候選裡其餘還沒被選的，標記為已過期（空位邏輯下一輪執行時會重新評估、
         重新產生，不留著舊的候選跟新狀態混在一起）

    回傳：成功時回傳進場價等摘要文字，失敗（例如候選已經不存在）回傳錯誤訊息
    """
    code = str(code).strip()
    candidates_df = _load_candidates(ss)
    match = candidates_df[
        (candidates_df["股票代號"].astype(str).str.strip() == code) &
        (candidates_df["狀態"] == CANDIDATE_PENDING)
    ]
    if match.empty:
        return f"⚠️ 找不到{code}的待選候選紀錄，可能已經被處理過，請重新整理頁面"

    cand = match.iloc[0]
    entry_price = pd.to_numeric(cand.get("收盤價"), errors="coerce")
    if pd.isna(entry_price) or entry_price <= 0:
        return f"⚠️ {code}的候選紀錄缺少有效收盤價，無法記錄進場"

    today_str = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    positions_df = _load_sim_positions(ss)
    new_row = {
        "股票代號": code,
        "股票名稱": cand.get("股票名稱", ""),
        "進場日期": today_str,
        "進場價": round(float(entry_price), 2),
        "虛擬股數": shares,
        "進場理由": cand.get("進場理由", ""),
        "自訂停損%": stop_loss_pct,
        "自訂停利%": take_profit_pct,
        "狀態": STATUS_OPEN,
        "出場日期": "",
        "出場價": "",
        "出場原因": "",
        "最後檢查日期": today_str,
    }
    combined = (
        pd.concat([positions_df, pd.DataFrame([new_row])], ignore_index=True)
        if not positions_df.empty else pd.DataFrame([new_row])
    )
    _write_sim_positions(ss, combined)

    # 這一批候選其餘未選的標記已過期，避免跟下一輪新產生的候選混在一起
    candidates_df.loc[candidates_df["狀態"] == CANDIDATE_PENDING, "狀態"] = CANDIDATE_EXPIRED
    _write_candidates(ss, candidates_df)

    log.info(f"AI模擬倉：虛擬進場 {code} {new_row['股票名稱']} @ {new_row['進場價']}")
    return f"已虛擬進場：{code} {new_row['股票名稱']}，進場價{new_row['進場價']}（{shares}股）"


# ── ③ 出場評估（自動執行，不是建議）──────────────────────────────────────────────

def evaluate_and_autoexit(ss, cross_df: pd.DataFrame) -> list:
    """
    每天比對最新資料，評估所有「持有中」虛擬部位是否觸發出場條件（沿用
    position_manager.py同一套四重條件：停損/停利/訊號轉弱/技術面提早轉弱），
    差別是這裡「觸發就自動執行虛擬出場」，不是只標記建議——因為這是模擬，不是真錢，
    自動執行才能做到使用者要的「主動出擊」且不漏接訊號。

    回傳：這次執行有虛擬出場的清單（每筆是dict，含股票代號/股票名稱/報酬率/損益/
    出場原因），用來組LINE推播文字；沒有任何出場就回傳空list
    """
    df = _load_sim_positions(ss)
    if df.empty:
        return []

    open_positions = df[df["狀態"] == STATUS_OPEN].copy()
    if open_positions.empty:
        return []

    today_str = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    latest_by_code = {}
    if cross_df is not None and not cross_df.empty and "股票代號" in cross_df.columns:
        for _, r in cross_df.iterrows():
            latest_by_code[str(r["股票代號"]).strip()] = r

    exited = []
    for idx, pos in open_positions.iterrows():
        code = str(pos["股票代號"]).strip()
        entry_price = pd.to_numeric(pos.get("進場價"), errors="coerce")
        shares = pd.to_numeric(pos.get("虛擬股數"), errors="coerce")
        stop_loss_pct = pd.to_numeric(pos.get("自訂停損%"), errors="coerce")
        stop_loss_pct = stop_loss_pct if pd.notna(stop_loss_pct) else DEFAULT_STOP_LOSS_PCT
        take_profit_pct = pd.to_numeric(pos.get("自訂停利%"), errors="coerce")
        take_profit_pct = take_profit_pct if pd.notna(take_profit_pct) else DEFAULT_TAKE_PROFIT_PCT

        latest = latest_by_code.get(code)
        df.at[idx, "最後檢查日期"] = today_str
        if latest is None or pd.isna(entry_price):
            continue

        current_price = pd.to_numeric(latest.get("收盤價"), errors="coerce")
        current_total = pd.to_numeric(latest.get("三大合計"), errors="coerce")

        if pd.isna(current_price):
            continue

        reasons = []
        ret_pct = round((current_price - entry_price) / entry_price * 100, 2)

        if ret_pct <= -stop_loss_pct:
            reasons.append(f"🔴 觸及停損（報酬{ret_pct}% <= -{stop_loss_pct}%）")
        if ret_pct >= take_profit_pct:
            reasons.append(f"🟢 觸及停利（報酬{ret_pct}% >= +{take_profit_pct}%）")
        # 訊號轉弱：虛擬倉沒有另外存「進場評分」，這裡只用法人轉賣/技術面轉弱判斷
        # （不含position_manager.py裡「評分較進場時下降」那條子規則）
        if pd.notna(current_total) and current_total < 0:
            reasons.append(f"🟡 法人轉為淨賣超（三大合計{current_total}張）")

        kd_signal = str(latest.get("KD訊號", ""))
        macd_signal = str(latest.get("MACD訊號", ""))
        divergence = str(latest.get("背離警示", ""))
        if kd_signal in TECH_WEAKEN_KD_SIGNALS:
            reasons.append(f"🟠 技術面轉弱（KD：{kd_signal}）")
        if macd_signal in TECH_WEAKEN_MACD_SIGNALS:
            reasons.append(f"🟠 技術面轉弱（MACD：{macd_signal}）")
        if divergence:
            reasons.append(f"🟠 {divergence}")

        current_support = pd.to_numeric(latest.get("支撐價"), errors="coerce")
        if pd.notna(current_support) and current_price < current_support:
            reasons.append(f"🟠 技術面轉弱（跌破近期支撐 {current_support}）")

        candle_pattern = str(latest.get("K線型態", ""))
        if any(p in candle_pattern for p in ("上吊線", "看跌吞噬", "烏雲蓋頂", "昏星", "黑三鴉")):
            reasons.append(f"🟠 技術面轉弱（{candle_pattern}）")

        if not reasons:
            continue

        shares_val = float(shares) if pd.notna(shares) else SIM_SHARES_PER_TRADE
        pnl = round((current_price - entry_price) * shares_val, 0)
        tax = round(current_price * shares_val * TRANSACTION_TAX_RATE, 0)
        net_pnl = pnl - tax

        df.at[idx, "狀態"] = STATUS_CLOSED
        df.at[idx, "出場日期"] = today_str
        df.at[idx, "出場價"] = round(float(current_price), 2)
        df.at[idx, "出場原因"] = "; ".join(reasons)

        exited.append({
            "股票代號": code,
            "股票名稱": pos.get("股票名稱", ""),
            "進場價": entry_price,
            "出場價": round(float(current_price), 2),
            "報酬率%": ret_pct,
            "淨損益": net_pnl,
            "出場原因": reasons,
        })
        log.info(f"AI模擬倉：虛擬出場 {code}（{'; '.join(reasons)}）")

    _write_sim_positions(ss, df)
    return exited


def format_exits_for_line(exited: list) -> str:
    """把這次自動出場的清單格式化成LINE推播文字"""
    if not exited:
        return ""
    lines = ["\n🤖 AI模擬倉 —— 虛擬出場通知\n"]
    for e in exited:
        lines.append(
            f"・{e['股票代號']} {e['股票名稱']}｜{e['進場價']}→{e['出場價']}"
            f"（{e['報酬率%']:+.2f}%，淨損益{e['淨損益']:+,.0f}元）"
        )
        for r in e["出場原因"]:
            lines.append(f"   {r}")
    return "\n".join(lines)


# ── ④ 損益統計（跟position_manager.py的對應函式邏輯一致，獨立套用在AI模擬倉）──────

def get_closed_trades(ss) -> pd.DataFrame:
    df = _load_sim_positions(ss)
    if df.empty:
        return pd.DataFrame()
    closed = df[df["狀態"] == STATUS_CLOSED].copy()
    if closed.empty:
        return pd.DataFrame()
    closed["進場價"] = pd.to_numeric(closed["進場價"], errors="coerce")
    closed["出場價"] = pd.to_numeric(closed["出場價"], errors="coerce")
    closed["虛擬股數"] = pd.to_numeric(closed.get("虛擬股數"), errors="coerce")
    closed["實際報酬率%"] = ((closed["出場價"] - closed["進場價"]) / closed["進場價"] * 100).round(2)
    closed["損益金額"] = ((closed["出場價"] - closed["進場價"]) * closed["虛擬股數"]).round(0)
    closed["交易稅"] = (closed["出場價"] * closed["虛擬股數"] * TRANSACTION_TAX_RATE).round(0)
    closed["淨損益"] = closed["損益金額"] - closed["交易稅"]
    return closed


def get_monthly_net_income(ss) -> pd.DataFrame:
    closed = get_closed_trades(ss)
    if closed.empty:
        return pd.DataFrame()
    closed = closed.copy()
    closed["年月"] = closed["出場日期"].astype(str).str[:7]
    monthly = closed.groupby("年月").agg(
        交易筆數=("股票代號", "count"),
        淨損益=("淨損益", "sum"),
    ).reset_index()
    monthly["淨損益"] = monthly["淨損益"].round(0)
    return monthly.sort_values("年月", ascending=False).reset_index(drop=True)


def evaluate_open_positions_preview(ss, cross_df: pd.DataFrame) -> pd.DataFrame:
    """
    唯讀預覽：給Streamlit頁面即時顯示「目前持有中的虛擬部位，距離出場條件還有多遠」，
    不會寫入/不會真的觸發出場（真正的出場判斷＋自動執行是main.py每天跑的
    evaluate_and_autoexit()，這裡只是讓使用者平常打開頁面也能看到目前報酬率/評分等
    資訊，不用等到隔天cron job才看得到最新狀況）
    """
    df = _load_sim_positions(ss)
    if df.empty:
        return pd.DataFrame()
    open_positions = df[df["狀態"] == STATUS_OPEN].copy()
    if open_positions.empty:
        return pd.DataFrame()

    latest_by_code = {}
    if cross_df is not None and not cross_df.empty and "股票代號" in cross_df.columns:
        for _, r in cross_df.iterrows():
            latest_by_code[str(r["股票代號"]).strip()] = r

    results = []
    for _, pos in open_positions.iterrows():
        code = str(pos["股票代號"]).strip()
        entry_price = pd.to_numeric(pos.get("進場價"), errors="coerce")
        latest = latest_by_code.get(code)
        current_price = pd.to_numeric(latest.get("收盤價"), errors="coerce") if latest is not None else None
        ret_pct = None
        if latest is not None and pd.notna(current_price) and pd.notna(entry_price) and entry_price:
            ret_pct = round((current_price - entry_price) / entry_price * 100, 2)
        results.append({
            "股票代號": code,
            "股票名稱": pos.get("股票名稱", ""),
            "進場日期": pos.get("進場日期", ""),
            "進場價": entry_price,
            "目前收盤價": current_price,
            "目前報酬率%": ret_pct,
            "進場理由": pos.get("進場理由", ""),
            "目前評分": latest.get("綜合評分") if latest is not None else None,
            "法人訊號": latest.get("法人訊號") if latest is not None else None,
            "KD訊號": latest.get("KD訊號") if latest is not None else None,
            "MACD訊號": latest.get("MACD訊號") if latest is not None else None,
        })
    return pd.DataFrame(results)