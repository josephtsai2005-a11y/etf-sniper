"""
weekly_review.py（2026-12-12新增）
「每週回顧」功能：把本週（這週五 vs 上週五）的ETF持股淨變化，重新套用既有的
diff_analyzer.compute_daily_diff()／compute_fund_flow()／aggregate_stock_diff()／
sector_flow_analyzer.compute_etf_sector_flow()這整條已經上線驗證過的管線，只是把
比對的兩個日期從「今天vs昨天」換成「這週最後一個交易日 vs 上週最後一個交易日」，
算出的就是一週的淨變化，不需要另外寫一套跨天加總邏輯。

跟每日「今日訊號」「ETF產業資金流」的差異：這裡用的是「盤後原始數據庫」裡本來就有
的逐日持股快照（main.py每天都會追加、從未清除），只是改變比對的兩個時間點，不是
另一套資料來源。

2026-12-12討論決定的範圍（詳見claude/feature_20261212_weekly_review.md）：v1只做
「籌碼面」——ETF產業資金流一週淨變化＋連續加碼天數排行——都是100%真實持股變動數據。

2026-12-13補充：v1上線前使用者提出一個重要的點——某些週的產業資金流變化，根因其實
是一次性的總經/地緣政治事件（不可預測的特殊衝擊），不是基金經理人主動選股輪動，
如果週回顧沒有先講清楚這個脈絡，容易把「事件造成的反應」誤讀成「資金輪動訊號」。
找到一個不需要新增AI呼叫、也不是「AI摘要AI文字」的做法：ai_analyzer.py的「總經/
地緣政治風險評估」段落（### 🌐 總經/地緣政治風險評估）設計上只有在當天AI判斷新聞
裡有「真正重大」的事件才會出現，平常完全不存在——這個段落本身就已經是當天即時、
經過篩選的紀錄，不是需要二次詮釋的雜訊。這裡直接把本週（週一到週五）每一天「每日
AI總結」裡有出現這段的內容原封不動列出來，當作「本週總經重點時間軸」，放在籌碼面
資料之前，讓使用者先看到這週有沒有特殊事件，再看籌碼變化，才不會脫離脈絡解讀。
"""
import pandas as pd
import logging
import re
from datetime import datetime, timedelta

from diff_analyzer import compute_daily_diff, compute_fund_flow, aggregate_stock_diff
from sector_flow_analyzer import load_industry_map, compute_etf_sector_flow

log = logging.getLogger(__name__)

SHEET_RAW = "盤後原始數據庫"
SHEET_STRENGTH_HISTORY = "ETF力道歷史"
SHEET_WEEKLY_REVIEW = "每週回顧"
SHEET_DAILY_REPORT = "每日AI總結"
MACRO_SECTION_HEADER = "### 🌐 總經/地緣政治風險評估"


def _normalize_date(d) -> str:
    return str(d).replace("-", "").replace("/", "").strip()


def _load_raw_history_all_dates(ss) -> pd.DataFrame:
    """讀取「盤後原始數據庫」整張表（不像diff_analyzer.load_history_from_sheets()
    只取最近N天，這裡需要看到完整的日期清單，才能找出「上週同一個交易日」）。"""
    try:
        ws = ss.worksheet(SHEET_RAW)
        all_values = ws.get_all_values()
        if not all_values or len(all_values) < 2:
            return pd.DataFrame()
        headers = all_values[0]
        df = pd.DataFrame(all_values[1:], columns=headers)
        df = df[df.apply(lambda r: r.astype(str).str.strip().ne("").any(), axis=1)]
        return df
    except Exception as e:
        log.error(f"讀取「{SHEET_RAW}」失敗: {e}")
        return pd.DataFrame()


def find_week_boundary_dates(ss, this_date: str, max_gap_days: int = 4) -> tuple:
    """
    找出「這次週回顧要比對的兩個交易日」：this_date（本次執行日，預期是本週五）、
    跟往回算最接近7天前的那個實際交易日（上週同一個交易日，通常也是上週五，但遇到
    假日會自動退回最近的交易日，不用假設剛好差5個交易日）。

    回傳 (this_date_normalized, last_week_date) ——任一邊找不到資料，或最接近的
    交易日跟「7天前」差距超過max_gap_days天（代表資料缺口太大，例如系統中斷超過
    一週），都回傳 (this_date_normalized, None)，呼叫端看到None要跳過本次週回顧，
    不能硬湊一個不相關的交易日出來比較。
    """
    raw = _load_raw_history_all_dates(ss)
    if raw.empty:
        return (this_date, None)

    date_col = next((c for c in raw.columns if "日期" in c or "抓取" in c), None)
    if not date_col:
        return (this_date, None)

    this_norm = _normalize_date(this_date)
    all_dates = sorted(set(_normalize_date(d) for d in raw[date_col].unique() if str(d).strip()))
    if this_norm not in all_dates:
        log.warning(f"「{SHEET_RAW}」裡找不到本次執行日 {this_norm} 的資料，無法產生本週回顧")
        return (this_norm, None)

    this_dt = datetime.strptime(this_norm, "%Y%m%d")
    target_dt = this_dt - timedelta(days=7)

    earlier_dates = [d for d in all_dates if d < this_norm]
    if not earlier_dates:
        log.info(f"「{SHEET_RAW}」裡沒有早於 {this_norm} 的資料，可能是第一週，暫無法比較")
        return (this_norm, None)

    def days_diff(d):
        return abs((datetime.strptime(d, "%Y%m%d") - target_dt).days)

    last_week_date = min(earlier_dates, key=days_diff)

    if days_diff(last_week_date) > max_gap_days:
        log.warning(
            f"最接近上週同一天的交易日（{last_week_date}）跟目標日期差了"
            f"{days_diff(last_week_date)}天，差距過大，跳過本次週回顧"
        )
        return (this_norm, None)

    return (this_norm, last_week_date)


def get_trading_dates_in_range(ss, start_date_exclusive: str, end_date_inclusive: str) -> list:
    """
    用「盤後原始數據庫」的日期清單（系統本來就追蹤的交易日曆），找出
    (start_date_exclusive, end_date_inclusive] 之間實際有交易的日期——給萃取
    「本週總經重點」用，確保掃到的是這一整週（例如週一到週五）五天，而不是只有
    兩個比較基準日（上週五、這週五）。任何一邊的日期沒資料時，退回只看
    end_date_inclusive這一天，不中斷整個週回顧流程。
    """
    raw = _load_raw_history_all_dates(ss)
    if raw.empty:
        return [end_date_inclusive]
    date_col = next((c for c in raw.columns if "日期" in c or "抓取" in c), None)
    if not date_col:
        return [end_date_inclusive]
    all_dates = sorted(set(_normalize_date(d) for d in raw[date_col].unique() if str(d).strip()))
    in_range = [d for d in all_dates if start_date_exclusive < d <= end_date_inclusive]
    return in_range or [end_date_inclusive]


def _load_daily_report_rows(ss) -> pd.DataFrame:
    try:
        ws = ss.worksheet(SHEET_DAILY_REPORT)
        all_vals = ws.get_all_values()
        if len(all_vals) < 2:
            return pd.DataFrame()
        headers = all_vals[0]
        return pd.DataFrame(all_vals[1:], columns=headers)
    except Exception as e:
        log.warning(f"讀取「{SHEET_DAILY_REPORT}」失敗，本次無法產生總經重點時間軸: {e}")
        return pd.DataFrame()


def extract_weekly_macro_highlights(ss, trading_dates: list) -> list:
    """
    從「每日AI總結」裡，把trading_dates清單裡每一天的AI報告拿出來，擷取
    「### 🌐 總經/地緣政治風險評估」這個章節——這個段落只有在當天AI判斷「真正重大」
    的總經/地緣政治事件才會出現（見ai_analyzer.py的analyze_macro_geopolitical_
    impact()），平常日子這個段落完全不存在，不是空白。

    刻意不重新呼叫AI摘要——這裡原封不動列出「當天就已經產生、當天context最新鮮」的
    判斷內容，不是事後再找AI回頭重新詮釋、二次失真。沒被列出的交易日，代表那天沒有
    被判定為重大事件，不是遺漏或抓取失敗。

    回傳 [(日期, 段落內容), ...]，依日期排序，只包含真的有抓到內容的交易日。
    """
    df = _load_daily_report_rows(ss)
    if df.empty or "日期" not in df.columns:
        return []

    df = df.copy()
    df["日期"] = df["日期"].apply(_normalize_date)
    pattern = re.compile(
        re.escape(MACRO_SECTION_HEADER) + r"\s*\n+(.*?)(?=\n### |\Z)",
        re.DOTALL,
    )

    results = []
    for d in sorted(set(trading_dates)):
        rows = df[df["日期"] == d]
        if rows.empty:
            continue
        row = rows.iloc[-1]  # 同一天理論上只有一筆，保險起見取最後寫入的那一筆
        p1 = row.get("AI分析報告（上）", row.get("AI分析報告", ""))
        p2 = row.get("AI分析報告（下）", "")
        full_text = f"{p1}{p2}"
        m = pattern.search(full_text)
        if m:
            section_text = m.group(1).strip()
            if section_text:
                results.append((d, section_text))
    return results


def compute_weekly_stock_diff(ss, this_date: str, last_week_date: str) -> pd.DataFrame:
    """
    重複利用diff_analyzer.compute_daily_diff()／compute_fund_flow()／
    aggregate_stock_diff()這條既有管線——只餵進這週五跟上週五兩天的原始持股快照
    （不是全部歷史），這樣compute_daily_diff()內建的「挑最近的其他日期當作比較
    基準」邏輯，自動就會把上週五當成比較基準，不用改它的程式碼。

    收盤價來源：price_fetcher.fetch_bulk_daily_quote(trade_date=this_date)，直接
    跟TWSE查詢「這週五」那天的全市場收盤價——不能沿用main.py每日核心流程裡的
    smart_df（那是RUN_MODE=core當下才有的記憶體內資料，這裡是獨立排程的新Cloud
    Run Job，拿不到），改成現查歷史某一天的收盤行情。fetch_bulk_daily_quote()
    這支函式目前還沒在正式環境驗證過格式（price_fetcher.py原本的docstring就有
    這個已知警語），如果這裡失敗，資金動向欄位會留空，不影響張數/訊號數這些
    不需要價格的欄位。
    """
    raw = _load_raw_history_all_dates(ss)
    if raw.empty:
        return pd.DataFrame()

    date_col = next((c for c in raw.columns if "日期" in c or "抓取" in c), None)
    if not date_col:
        return pd.DataFrame()

    raw = raw.copy()
    raw[date_col] = raw[date_col].apply(_normalize_date)
    two_days = raw[raw[date_col].isin([this_date, last_week_date])].copy()
    if two_days.empty:
        return pd.DataFrame()

    today_df = two_days[two_days[date_col] == this_date].copy()
    diff_df = compute_daily_diff(today_df, two_days, this_date)
    if diff_df.empty:
        return pd.DataFrame()

    try:
        from price_fetcher import fetch_bulk_daily_quote
        price_ref = fetch_bulk_daily_quote(trade_date=this_date)
        if not price_ref.empty and "收盤價" in price_ref.columns:
            diff_df = compute_fund_flow(diff_df, price_ref[["股票代號", "收盤價"]])
        else:
            log.warning(f"查無{this_date}全市場收盤價，本次週回顧的「資金動向」欄位將留空")
    except Exception as e:
        log.warning(f"查詢{this_date}收盤價失敗，本次週回顧的「資金動向」欄位將留空: {e}")

    return aggregate_stock_diff(diff_df)


def compute_weekly_sector_flow(ss, weekly_stock_diff: pd.DataFrame) -> pd.DataFrame:
    """重複利用sector_flow_analyzer.compute_etf_sector_flow()，直接餵進週彙總的
    stock_diff，不需要另外寫一套產業彙總邏輯。"""
    if weekly_stock_diff is None or weekly_stock_diff.empty:
        return pd.DataFrame()
    industry_map = load_industry_map(ss)
    return compute_etf_sector_flow(weekly_stock_diff, industry_map)


def get_weekly_streak_leaders(ss, lookback_trading_days: int = 5) -> pd.DataFrame:
    """
    從「ETF力道歷史」（逐日累加的個股層級彙總，main.py每天寫入）裡，找出最近
    lookback_trading_days個交易日「總變動張數」都 > 0（持續加碼）或都 < 0
    （持續減碼）的股票——這是本週每一天都沒有反向操作的標的，用來當「下週觀察
    重點」的候選名單。跟main.py裡既有的_add_consecutive_days()／diff_analyzer.
    compute_consecutive_accumulation()是同樣的「連續天數」概念，但這裡直接針對
    「這一週」固定長度（預設5個交易日＝一週）判斷，不是看目前連續到幾天。
    """
    try:
        ws = ss.worksheet(SHEET_STRENGTH_HISTORY)
        all_vals = ws.get_all_values()
    except Exception as e:
        log.warning(f"讀取「{SHEET_STRENGTH_HISTORY}」失敗，本次無法產生連續加碼排行: {e}")
        return pd.DataFrame()

    if len(all_vals) < 2:
        return pd.DataFrame()

    headers = all_vals[0]
    hist_df = pd.DataFrame(all_vals[1:], columns=headers)
    if "總變動張數" not in hist_df.columns or "股票代號" not in hist_df.columns:
        return pd.DataFrame()

    hist_df["總變動張數"] = pd.to_numeric(hist_df["總變動張數"], errors="coerce").fillna(0)

    results = []
    for code, sub in hist_df.groupby("股票代號"):
        sub = sub.sort_values("日期").tail(lookback_trading_days)
        if len(sub) < lookback_trading_days:
            continue  # 資料不足一週（例如剛開始追蹤的股票），不列入排行
        if (sub["總變動張數"] > 0).all():
            direction = "🔺 連續加碼"
        elif (sub["總變動張數"] < 0).all():
            direction = "🔻 連續減碼"
        else:
            continue
        name = sub["股票名稱"].iloc[-1] if "股票名稱" in sub.columns else ""
        results.append({
            "股票代號": code,
            "股票名稱": name,
            "方向": direction,
            f"近{lookback_trading_days}個交易日累計張數": round(sub["總變動張數"].sum(), 1),
        })

    if not results:
        return pd.DataFrame()

    out = pd.DataFrame(results)
    sort_col = f"近{lookback_trading_days}個交易日累計張數"
    out["_abs"] = out[sort_col].abs()
    out = out.sort_values("_abs", ascending=False).drop(columns="_abs").reset_index(drop=True)
    out.insert(0, "排名", range(1, len(out) + 1))
    return out


def build_weekly_review_text(
    this_date: str, last_week_date: str,
    weekly_sector_df: pd.DataFrame, weekly_streak_df: pd.DataFrame,
    macro_highlights: list = None,
    top_n: int = 5,
) -> str:
    """
    純資料格式化，不呼叫AI、零額外成本——理念跟ai_analyzer.build_etf_sector_flow_
    section()一致：這份週回顧呈現的是真實持股變動彙總後的結果，不是AI的推論文字，
    不需要也不應該讓AI在這裡自由發揮。

    2026-12-13新增：macro_highlights（來自extract_weekly_macro_highlights()）放在
    最前面——先讓使用者看到這週有沒有被AI判定為「真正重大」的總經/地緣政治事件，
    再看籌碼面資料，避免把事件造成的一次性反應誤讀成資金輪動訊號。
    """
    lines = [f"# 📅 每週回顧（{last_week_date} → {this_date}）", ""]

    if macro_highlights:
        lines.append("## 📰 本週總經/地緣政治重大事件")
        lines.append("")
        lines.append("以下原文列出本週（週一至週五）每日AI報告裡，當天就被判定為「真正")
        lines.append("重大」的總經/地緣政治事件段落——不是事後摘要，是當天即時產生的判斷；")
        lines.append("沒有列出的交易日代表當天沒有被判定為重大事件，不是遺漏。解讀下面的")
        lines.append("籌碼面資料時，建議先對照這裡，排除「單純因為特殊事件造成的一次性")
        lines.append("反應」，避免誤判成資金輪動訊號：")
        lines.append("")
        for d, text in macro_highlights:
            lines.append(f"**{d}：**")
            lines.append(text)
            lines.append("")
    else:
        lines.append("## 📰 本週總經/地緣政治重大事件")
        lines.append("（本週每一天都沒有被AI判定為真正重大的總經/地緣政治事件）")
        lines.append("")

    lines.append(
        "本回顧籌碼面涵蓋範圍：目前追蹤的主動式ETF持股變動，不含美股——美股目前沒有"
        "逐日留存的結構化數字可以彙總，為了不混入沒那麼紮實的AI摘要，這次刻意先不做，"
        "是刻意的範圍限制，不是疏漏。"
    )
    lines.append("")

    df = pd.DataFrame()
    if weekly_sector_df is not None and not weekly_sector_df.empty:
        df = weekly_sector_df[weekly_sector_df["產業類別"] != "⚠️ 未分類"].copy()

    if not df.empty:
        sort_col = "總資金動向" if "總資金動向" in df.columns else "淨訊號"
        top_in = df.sort_values(sort_col, ascending=False).head(top_n)
        top_out = df.sort_values(sort_col, ascending=True).head(top_n)

        lines.append("## 🏭 本週ETF產業資金流（一週淨變化）")
        lines.append("")
        lines.append("**本週加碼力道最強的產業：**")
        for _, row in top_in.iterrows():
            lines.append(
                f"- {row['產業類別']}：淨訊號{row.get('淨訊號','')}"
                f"（加碼{row.get('加碼ETF數合計','')}／減碼{row.get('減碼ETF數合計','')}），"
                f"淨資金動向 {row.get('總資金動向','—')} 千萬"
            )
        lines.append("")
        lines.append("**本週減碼力道最強的產業：**")
        for _, row in top_out.iterrows():
            lines.append(
                f"- {row['產業類別']}：淨訊號{row.get('淨訊號','')}"
                f"（加碼{row.get('加碼ETF數合計','')}／減碼{row.get('減碼ETF數合計','')}），"
                f"淨資金動向 {row.get('總資金動向','—')} 千萬"
            )
        lines.append("")
    else:
        lines.append("## 🏭 本週ETF產業資金流")
        lines.append("（本次無足夠資料可彙總，可能是上週同期資料缺失或剛開始追蹤）")
        lines.append("")

    if weekly_streak_df is not None and not weekly_streak_df.empty:
        lines.append("## 🔁 本週整週持續加碼／減碼名單（下週觀察重點候選）")
        lines.append("")
        lines.append("以下股票整個星期（近5個交易日）每天都維持同一個方向，沒有反向操作，"
                      "可留意下週是否延續：")
        lines.append("")
        for _, row in weekly_streak_df.head(10).iterrows():
            lines.append(f"- {row['股票代號']} {row.get('股票名稱','')}：{row['方向']}")
        lines.append("")
    else:
        lines.append("## 🔁 本週整週持續加碼／減碼名單")
        lines.append("（本次沒有整週方向一致、沒有反向操作的標的）")
        lines.append("")

    return "\n".join(lines)


def write_weekly_review_to_sheets(ss, review_text: str, this_date: str, last_week_date: str, retries: int = 2) -> bool:
    """寫入「每週回顧」Sheet，append_row、不覆寫——比照ai_analyzer.
    write_ai_report_to_sheets()的作法，讓每一次週回顧都留存下來，之後也能回頭
    比較「上一次週回顧」怎麼說的。"""
    import time as _t

    def _do_write():
        existing = [w.title for w in ss.worksheets()]
        if SHEET_WEEKLY_REVIEW not in existing:
            ws = ss.add_worksheet(title=SHEET_WEEKLY_REVIEW, rows=500, cols=5)
            ws.append_row(["本週最後交易日", "上週比較基準日", "產生時間", "週回顧內容"])
        else:
            ws = ss.worksheet(SHEET_WEEKLY_REVIEW)
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        ws.append_row([this_date, last_week_date, now, review_text])

    last_error = None
    for attempt in range(retries + 1):
        try:
            _t.sleep(2)
            _do_write()
            log.info(f"每週回顧寫入完成（{last_week_date} → {this_date}）")
            return True
        except Exception as e:
            last_error = e
            if attempt < retries:
                wait = 10 * (attempt + 1)
                log.warning(f"每週回顧寫入失敗，{wait}秒後重試: {e}")
                _t.sleep(wait)
                continue
            log.error(f"每週回顧寫入失敗（已重試{retries}次，放棄）: {e}")
            return False
    return False


def run_weekly_review(ss, this_date: str) -> bool:
    """main.py的RUN_MODE=="weekly_review"進入點，串起上面所有步驟。任何一步失敗
    都記log並安全返回False，不丟例外——呼叫端（main.py）包在try/except裡，但這裡
    自己先防一層，讓「資料不足、本次跳過」(找不到上週比較基準)跟「真的執行出錯」
    在log裡看得出差異。"""
    this_norm, last_week_date = find_week_boundary_dates(ss, this_date)
    if not last_week_date:
        log.info("本次無法找到合適的上週比較基準，跳過本次週回顧")
        return False

    log.info(f"每週回顧：比對 {last_week_date} → {this_norm}")
    weekly_stock_diff = compute_weekly_stock_diff(ss, this_norm, last_week_date)
    if weekly_stock_diff.empty:
        log.info("本次兩個比較日之間沒有任何持股變動，跳過本次週回顧")
        return False

    weekly_sector_df = compute_weekly_sector_flow(ss, weekly_stock_diff)
    weekly_streak_df = get_weekly_streak_leaders(ss)

    trading_dates = get_trading_dates_in_range(ss, last_week_date, this_norm)
    macro_highlights = extract_weekly_macro_highlights(ss, trading_dates)

    review_text = build_weekly_review_text(
        this_norm, last_week_date, weekly_sector_df, weekly_streak_df, macro_highlights
    )
    return write_weekly_review_to_sheets(ss, review_text, this_norm, last_week_date)