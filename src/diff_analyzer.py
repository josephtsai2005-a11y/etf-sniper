"""
diff_analyzer.py
每日差異比對：今日 vs 昨日持股
產出：新增/加碼/減碼/清倉 + 變動張數 + 資金動向

2026-09-04 修正（期貨合約誤入「ETF連續加碼追蹤」）：
使用者發現「ETF連續加碼追蹤」頁面出現「202609 臺股期貨」這種期貨合約，被系統當成一般
個股處理，算出「連續加碼4天、累計加碼0.2張、最新持股0.7張」這種沒有意義的結果——期貨
合約的「持股數」欄位單位其實是「口」不是「股」，直接／1000換算成「張」完全對不上，才會
出現0.2/0.7這種畸零小數。price_fetcher.py早就有_looks_like_futures_or_invalid()專門
過濾這類非個股代號（6碼、以20開頭、高機率是期貨合約到期年月），但這個判斷式只用在股價
抓取那一條路徑，compute_consecutive_accumulation()是直接讀「盤後原始數據庫」逐日持股
明細做連續天數分析，沒有套用同一層過濾，讓期貨合約（部分主動式ETF會用台指期做曝險/避險，
本來就會出現在原始持股清單裡）混進個股分析裡。修法：直接複用price_fetcher.py的判斷式，
在compute_consecutive_accumulation()分組計算前先過濾掉，避免兩處邏輯不同步。

2026-09-04 修正（股票分割誤判為大幅加碼）：
使用者指出緯穎股票分割「一股換三股」時，ETF對它的「持股數」也會跟著等比例變成3倍——這是
股本基準不連續造成的假訊號，不是ETF真的加碼。原本compute_daily_diff()／
compute_consecutive_accumulation()都只看「今日持股數 vs 昨日/前一天持股數」誰大誰小，
會把分割當天誤判成「大幅加碼」，變動張數/累計加碼張數也會是沒有意義的巨大假數字。
修法：兩處都新增偵測——單日持股數比例變化超過±50%時視為疑似股票分割/減資，
compute_daily_diff()改標「🔀 疑似股票分割/減資（非真實加減碼）」並在aggregate_
stock_diff()裡排除，不算進加碼/減碼統計；compute_consecutive_accumulation()則只保留
「最後一次疑似分割之後」的資料再判斷連續加碼天數，避免分割前後的持股數被混在一起比較。
這個±50%門檻抓不到分割比例很小的情況（例如1股換1.2股），這是已知限制。
"""
import pandas as pd
import numpy as np
import logging
from datetime import datetime
from typing import Optional
from price_fetcher import _looks_like_futures_or_invalid

log = logging.getLogger(__name__)


def load_history_from_sheets(ss, days: int = 2) -> pd.DataFrame:
    """從 Google Sheets 盤後原始數據庫讀取最近兩天資料"""
    try:
        ws = ss.worksheet("盤後原始數據庫")
        all_values = ws.get_all_values()
        if not all_values or len(all_values) < 2:
            return pd.DataFrame()

        headers = all_values[0]
        data = all_values[1:]
        df = pd.DataFrame(data, columns=headers)
        df = df[df.apply(lambda r: r.astype(str).str.strip().ne("").any(), axis=1)]

        # 找日期欄
        date_col = next((c for c in df.columns if "日期" in c or "抓取" in c), None)
        if not date_col:
            return df

        df[date_col] = df[date_col].astype(str).str.replace("-","")
        dates = sorted(df[date_col].unique())[-days:]
        return df[df[date_col].isin(dates)].copy()

    except Exception as e:
        log.error(f"讀取歷史資料失敗: {e}")
        return pd.DataFrame()


def compute_daily_diff(
    today_df: pd.DataFrame,
    history_df: pd.DataFrame,
    today_date: str,
) -> pd.DataFrame:
    """
    比對今日 vs 昨日持股，計算：
    - 狀態：新增/加碼/減碼/清倉/持平
    - 變動張數（股數差異 / 1000）
    - 變動幅度%
    - 資金動向（變動張數 × 收盤價）
    """
    if today_df.empty or history_df.empty:
        log.warning("今日或昨日資料為空，無法比對")
        return pd.DataFrame()

    # 找日期欄
    date_col = next((c for c in history_df.columns if "日期" in c or "抓取" in c), None)
    if not date_col:
        log.warning("找不到日期欄")
        return pd.DataFrame()

    # 統一日期格式（去除分隔符，統一為 YYYYMMDD）
    def normalize_date(d):
        return str(d).replace("-", "").replace("/", "").strip()

    history_df = history_df.copy()
    history_df[date_col] = history_df[date_col].apply(normalize_date)
    today_norm = normalize_date(today_date)

    dates = sorted(history_df[date_col].unique())
    if len(dates) < 1:
        return pd.DataFrame()

    # 找昨日（排除今日）
    other_dates = [d for d in dates if d != today_norm]
    yesterday_date = other_dates[-1] if other_dates else None

    if not yesterday_date:
        log.warning("無昨日資料可比對")
        return pd.DataFrame()

    # 用 normalize 後的格式過濾
    today_date = today_norm

    yesterday_df = history_df[history_df[date_col] == yesterday_date].copy()
    log.info(f"比對日期：今日={today_date} vs 昨日={yesterday_date}")

    # 標準化欄位
    code_col  = "股票代號"
    name_col  = "股票名稱"
    etf_col   = "ETF代碼"
    share_col = "持股數"
    weight_col = "權重%"

    for df in [today_df, yesterday_df]:
        df[code_col] = df[code_col].astype(str).str.strip()
        df[etf_col] = df[etf_col].astype(str).str.strip()
        if share_col in df.columns:
            df[share_col] = pd.to_numeric(
                df[share_col].astype(str).str.replace(",", ""), errors="coerce"
            ).fillna(0)
        if weight_col in df.columns:
            df[weight_col] = pd.to_numeric(df[weight_col], errors="coerce").fillna(0)

    # 依「股票代號 + ETF代碼」聚合（同一股票可被多檔ETF持有）
    def agg(df):
        return df.groupby([code_col, etf_col]).agg(
            股票名稱=(name_col, "first") if name_col in df.columns else (code_col, "first"),
            持股數=(share_col, "sum") if share_col in df.columns else (code_col, "count"),
            權重=(weight_col, "mean") if weight_col in df.columns else (code_col, "count"),
        ).reset_index()

    today_agg     = agg(today_df)
    yesterday_agg = agg(yesterday_df)

    # 合併比對
    merged = today_agg.merge(
        yesterday_agg[[code_col, etf_col, "持股數", "權重"]],
        on=[code_col, etf_col],
        how="outer",
        suffixes=("_今", "_昨"),
    )
    merged = merged.fillna(0)

    # 計算變動
    merged["變動股數"] = merged["持股數_今"] - merged["持股數_昨"]
    merged["變動張數"] = (merged["變動股數"] / 1000).round(1)
    merged["權重變動%"] = (merged["權重_今"] - merged["權重_昨"]).round(2)

    # 判斷狀態
    #
    # 2026-09-04修正（股票分割誤判為大幅加碼）：使用者指出緯穎股票分割「一股換三股」時，
    # ETF對它的「持股數」欄位也會跟著等比例變成3倍——這是股本基準不連續造成的假訊號，
    # 不是ETF真的買了兩倍的股票。原本這裡只看「今日持股數 vs 昨日持股數」誰大誰小，
    # 沒有排除這種情況，分割當天會被誤判成「🔺 加碼」，且變動張數（真實股數差）會是一個
    # 巨大的假數字，往下游流進aggregate_stock_diff()的「總變動張數」「資金動向」加總，
    # 汙染統計。修法：偵測到單日持股數比例變化超過±50%（正常ETF單日調節不會有這麼誇張
    # 的比例，但真正的股票分割/減資，比例通常是2倍、3倍這種整數倍，遠超過50%），改標
    # 「🔀 疑似股票分割/減資（非真實加減碼）」，不算進加碼/減碼——這個門檻抓不到分割
    # 比例很小的情況（例如1股換1.2股），這種情況目前還是會被當成正常加碼，是已知限制。
    def get_status(row):
        today_shares   = row["持股數_今"]
        yesterday_shares = row["持股數_昨"]
        if yesterday_shares == 0 and today_shares > 0:
            return "🆕 新增"
        elif today_shares == 0 and yesterday_shares > 0:
            return "🗑️ 清倉"
        elif yesterday_shares > 0 and (today_shares / yesterday_shares >= 1.5
                                        or today_shares / yesterday_shares <= 0.67):
            return "🔀 疑似股票分割/減資（非真實加減碼）"
        elif today_shares > yesterday_shares:
            return "🔺 加碼"
        elif today_shares < yesterday_shares:
            return "🔻 減碼"
        else:
            return "➖ 持平"

    merged["狀態"] = merged.apply(get_status, axis=1)

    # 加入股票名稱（從今日或昨日取）
    name_map = {}
    for df in [today_df, yesterday_df]:
        if name_col in df.columns:
            for _, r in df[[code_col, name_col]].drop_duplicates().iterrows():
                name_map[r[code_col]] = r[name_col]
    merged["股票名稱"] = merged[code_col].map(name_map).fillna(merged.get("股票名稱", ""))

    # 加入比對日期
    merged["今日"]   = today_date
    merged["昨日"]   = yesterday_date

    # 只保留有變動的（排除持平）
    changed = merged[merged["狀態"] != "➖ 持平"].copy()

    log.info(
        f"差異比對完成：新增={( changed['狀態']=='🆕 新增').sum()} "
        f"加碼={(changed['狀態']=='🔺 加碼').sum()} "
        f"減碼={(changed['狀態']=='🔻 減碼').sum()} "
        f"清倉={(changed['狀態']=='🗑️ 清倉').sum()}"
    )
    return changed.sort_values("狀態").reset_index(drop=True)


def compute_fund_flow(diff_df: pd.DataFrame, price_df: pd.DataFrame) -> pd.DataFrame:
    """
    計算資金動向：變動張數 × 收盤價
    price_df：含「股票代號」和「收盤價」
    """
    if diff_df.empty or price_df.empty:
        return diff_df

    price_df = price_df[["股票代號", "收盤價"]].drop_duplicates("股票代號")
    price_df["股票代號"] = price_df["股票代號"].astype(str).str.strip()

    merged = diff_df.merge(price_df, on="股票代號", how="left")
    merged["收盤價"] = pd.to_numeric(merged["收盤價"], errors="coerce")
    merged["資金動向(千萬)"] = (
        merged["變動張數"] * merged["收盤價"] * 1000 / 10000000
    ).round(2)

    return merged


def aggregate_stock_diff(diff_df: pd.DataFrame) -> pd.DataFrame:
    """
    跨ETF聚合：把同一股票在不同ETF的變動合併
    產出：每檔股票的總變動張數、加碼ETF數、減碼ETF數
    """
    if diff_df.empty:
        return pd.DataFrame()

    # 2026-09-04修正：排除「疑似股票分割/減資」的列，避免這類非真實加減碼的巨大股數
    # 跳動污染「總變動張數」「資金動向」等加總指標——「持股異動明細」原始表格仍會保留
    # 這一列讓使用者看到（見compute_daily_diff()的get_status()），但這裡的跨ETF聚合
    # 統計不該把它算進「加碼/減碼」，這裡直接濾掉，不進入下面任何一個加總欄位。
    diff_df = diff_df[diff_df["狀態"] != "🔀 疑似股票分割/減資（非真實加減碼）"].copy()
    if diff_df.empty:
        return pd.DataFrame()

    code_col = "股票代號"

    # 計算各欄位是否存在
    has_amount  = "資金動向(千萬)" in diff_df.columns
    has_price   = "收盤價" in diff_df.columns
    has_weight  = "權重變動%" in diff_df.columns

    agg_dict = {
        "股票名稱":  ("股票名稱", "first"),
        "加碼ETF數": ("狀態", lambda x: (x == "🔺 加碼").sum()),
        "減碼ETF數": ("狀態", lambda x: (x == "🔻 減碼").sum()),
        "新增ETF數": ("狀態", lambda x: (x == "🆕 新增").sum()),
        "清倉ETF數": ("狀態", lambda x: (x == "🗑️ 清倉").sum()),
        "總變動張數": ("變動張數", "sum"),
    }
    if has_amount:
        agg_dict["總資金動向"] = ("資金動向(千萬)", "sum")
    if has_price:
        agg_dict["收盤價"] = ("收盤價", "first")
    if has_weight:
        agg_dict["平均權重變動%"] = ("權重變動%", "mean")

    agg = diff_df.groupby(code_col).agg(**agg_dict).reset_index()

    # 主要狀態標籤
    def main_status(row):
        if row["新增ETF數"] > 0 and row["加碼ETF數"] == 0 and row["減碼ETF數"] == 0:
            return "🆕 新增"
        elif row["清倉ETF數"] > 0 and row["加碼ETF數"] == 0 and row["減碼ETF數"] == 0:
            return "🗑️ 清倉"
        elif row["加碼ETF數"] > row["減碼ETF數"]:
            return "🔺 加碼"
        elif row["減碼ETF數"] > row["加碼ETF數"]:
            return "🔻 減碼"
        else:
            return "🔀 混合"

    agg["主要狀態"] = agg.apply(main_status, axis=1)

    # 排序：加碼 → 新增 → 混合 → 減碼 → 清倉
    order = {"🔺 加碼": 0, "🆕 新增": 1, "🔀 混合": 2, "🔻 減碼": 3, "🗑️ 清倉": 4}
    agg["排序"] = agg["主要狀態"].map(order).fillna(5)
    sort_col = "平均權重變動%" if "平均權重變動%" in agg.columns else "總資金動向" if "總資金動向" in agg.columns else "總變動張數"
    agg = agg.sort_values(
        ["排序", sort_col],
        ascending=[True, False]
    ).drop("排序", axis=1).reset_index(drop=True)
    agg.insert(0, "排名", range(1, len(agg) + 1))

    log.info(f"跨ETF聚合完成：{len(agg)} 檔有變動")
    return agg


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    log.info("diff_analyzer 模組載入成功，等待資料...")
    log.info("使用方式：從 main.py 呼叫，需要今日 + 昨日兩天資料")


def _compute_consecutive_streak(
    ss, lookback_days: int, min_streak: int, direction: str
) -> pd.DataFrame:
    """
    籌碼面轉折訊號的共用核心：追蹤「哪一檔ETF」連續好幾個交易日持續加碼／減碼「同一檔股票」
    比單看「今天vs昨天」更有說服力——單日加碼/減碼可能只是正常調節，
    但同一家ETF連續3天以上都在同一方向操作同一檔股票，代表這是有意識的、持續性的動作

    資料來源：「盤後原始數據庫」逐日逐ETF持股紀錄（跟compute_daily_diff同一份資料，
    只是這裡多抓lookback_days天、逐日比對，而不是只比對最近一天）

    direction: "up"（連續加碼/持股數上升）或 "down"（連續減碼/持股數下降）
    lookback_days: 往回看幾個交易日（預設15天，足夠抓到2-3週的連續趨勢）
    min_streak: 至少要連續加碼/減碼幾天才算數（預設3天，避免把偶發的1-2天波動也算進來）

    回傳：股票代號、股票名稱、ETF代碼、連續交易日數、累計變動張數（加碼為正、減碼為負）、
    最新持股數

    2026-09-04修正：加入_looks_like_futures_or_invalid()過濾，排除期貨合約等非個股代號
    （詳見檔案開頭說明），避免這類持股被當成一般個股算出沒有意義的連續加碼統計。
    2026-09-10：原本只有「連續加碼」方向，抽出這個共用函式加上direction參數，讓
    compute_consecutive_accumulation()／compute_consecutive_distribution()共用同一套
    「讀歷史資料、過濾期貨代號、偵測股票分割、逐(股票,ETF)組合算連續天數」邏輯，避免
    以後兩份幾乎一樣的程式碼各自維護、改一邊忘了改另一邊。
    """
    assert direction in ("up", "down"), f"direction必須是'up'或'down'，實際={direction!r}"
    action_label = "加碼" if direction == "up" else "減碼"

    history_df = load_history_from_sheets(ss, days=lookback_days)
    if history_df.empty:
        log.warning(f"連續{action_label}追蹤：無歷史資料可分析")
        return pd.DataFrame()

    code_col, name_col, etf_col, share_col = "股票代號", "股票名稱", "ETF代碼", "持股數"
    date_col = next((c for c in history_df.columns if "日期" in c or "抓取" in c), None)
    if not date_col:
        log.warning(f"連續{action_label}追蹤：找不到日期欄")
        return pd.DataFrame()

    df = history_df.copy()
    df[code_col] = df[code_col].astype(str).str.strip()
    df[etf_col] = df[etf_col].astype(str).str.strip()
    df[share_col] = pd.to_numeric(df[share_col].astype(str).str.replace(",", ""), errors="coerce").fillna(0)
    df[date_col] = df[date_col].astype(str).str.replace("-", "")

    # 2026-09-04修正（期貨合約誤入連續加碼追蹤）：見檔案開頭說明。這裡直接複用
    # price_fetcher.py的_looks_like_futures_or_invalid()判斷式，避免兩處邏輯不同步。
    before_filter = df[code_col].nunique()
    df = df[~df[code_col].apply(_looks_like_futures_or_invalid)].copy()
    after_filter = df[code_col].nunique()
    if before_filter != after_filter:
        log.info(f"連續{action_label}追蹤：過濾 {before_filter - after_filter} 檔疑似期貨/非個股代號，不列入分析")

    # 每個(股票,ETF)組合，依日期排序後的持股數序列
    df = df.sort_values(date_col)
    dates_available = sorted(df[date_col].unique())
    if len(dates_available) < min_streak + 1:
        log.info(f"連續{action_label}追蹤：目前只累積{len(dates_available)}個交易日資料，"
                  f"需要至少{min_streak + 1}天才能判斷連續趨勢，暫無結果")
        return pd.DataFrame()

    # 2026-11-02新增：某檔股票如果被ETF完全出清，原始持股頁面爬蟲只列「目前持有」的
    # 股票，出清後該股票會整列從當天清單消失，不會寫一筆「持股數=0」的紀錄。如果只用
    # df.groupby([code_col, etf_col])拿到的列組時間序列，會看不到「消失」這個狀態，
    # 導致連續減碼天數卡在消失前一天、最新持股數停留在舊數字，誤以為資料沒更新，
    # 其實是已經出清（這是比10/28、10/30那兩次ETF代碼正規化更深一層的缺口：這裡不是
    # 比對key對不上，是資料列本身在歸零那天就不存在）。修法：用「這檔ETF本身有抓到
    # 資料的所有日期」當完整時間軸，這檔股票若在其中某天沒出現，補上持股數=0，讓
    # 「出清」被正確視為一次真正的歸零事件。只在「這檔ETF當天有其他資料」時才補0，
    # 跟「整檔ETF當天抓取失敗」（完全沒有任何資料）區分開來，不會誤判。
    etf_dates_map = df.groupby(etf_col)[date_col].apply(lambda s: sorted(s.unique())).to_dict()

    records = []
    for (code, etf), grp in df.groupby([code_col, etf_col]):
        grp = grp.sort_values(date_col)

        etf_dates = etf_dates_map.get(etf, [])
        existing_dates = set(grp[date_col])
        missing_dates = [d for d in etf_dates if d not in existing_dates]
        if missing_dates:
            fill_rows = pd.DataFrame({
                date_col: missing_dates,
                share_col: 0,
                name_col: grp[name_col].iloc[-1] if name_col in grp.columns and not grp.empty else "",
            })
            grp = pd.concat([grp, fill_rows], ignore_index=True).sort_values(date_col)

        # 2026-09-04修正（股票分割誤判為連續加碼）：股票分割/減資會讓ETF持股數等比例
        # 跳動（例如一股換三股，持股數變成3倍），這不是真的加碼，是股本基準不連續造成
        # 的假訊號。跟price_fetcher.py對付除權息的做法一致：偵測到單日持股數比例變化
        # 超過±50%時，只保留「最後一次疑似分割之後」的資料，避免分割前後的持股數被
        # 誤判成連續加碼/減碼、或把分割當天的巨大假增量算進累計變動張數。這個判斷式不分
        # 方向（分割可能讓比例暴增或暴減），對「up」「down」兩種方向都適用。
        # 2026-11-02更新：排除v==0的情況不觸發分割偵測——上面新增的「出清補0」會製造
        # 持股數從正值掉到0的列，這是真實的「完全出清」事件，不是股票分割/減資造成的
        # 基準跳動，不應該被這個保護機制誤判、反而把真正的出清訊號當成雜訊濾掉。
        shares_series_raw = grp[share_col].tolist()
        split_pos = None
        prev_v = None
        for i, v in enumerate(shares_series_raw):
            if prev_v is not None and prev_v > 0 and v > 0:
                ratio = v / prev_v
                if ratio >= 1.5 or ratio <= 0.67:
                    split_pos = i
            prev_v = v
        if split_pos is not None:
            grp = grp.iloc[split_pos:]

        if len(grp) < min_streak + 1:
            continue

        shares_series = grp[share_col].tolist()
        name = grp[name_col].iloc[-1] if name_col in grp.columns else ""

        # 從最新一天往回數，計算連續加碼/減碼的天數（只要方向反轉就中斷計算）
        streak = 0
        for i in range(len(shares_series) - 1, 0, -1):
            if direction == "up" and shares_series[i] > shares_series[i - 1]:
                streak += 1
            elif direction == "down" and shares_series[i] < shares_series[i - 1]:
                streak += 1
            else:
                break

        if streak >= min_streak:
            total_change = shares_series[-1] - shares_series[-1 - streak]
            days_col = f"連續{action_label}交易日數"
            change_col = f"累計{action_label}張數"
            records.append({
                "股票代號": code,
                "股票名稱": name,
                "ETF代碼": etf,
                days_col: streak,
                # 加碼方向本來就是正值；減碼方向的total_change理論上是負值，這裡統一取絕對值
                # 顯示「減了幾張」，比顯示負數更直覺（正負號已經由欄位名稱「累計減碼張數」表達）。
                change_col: round(abs(total_change) / 1000, 1),
                "最新持股數(張)": round(shares_series[-1] / 1000, 1),
            })

    result = pd.DataFrame(records)
    if not result.empty:
        days_col = f"連續{action_label}交易日數"
        result = result.sort_values(days_col, ascending=False).reset_index(drop=True)
        log.info(f"連續{action_label}追蹤：找到 {len(result)} 組(股票,ETF)持續{action_label}{min_streak}天以上")
    else:
        log.info(f"連續{action_label}追蹤：目前沒有任何組合連續{action_label}達{min_streak}天以上")

    return result


def compute_consecutive_accumulation(ss, lookback_days: int = 15, min_streak: int = 3) -> pd.DataFrame:
    """
    籌碼面轉折訊號：追蹤「哪一檔ETF」連續好幾個交易日持續加碼「同一檔股票」
    比單看「今天vs昨天」更有說服力——單日加碼可能只是正常調節，
    但同一家ETF連續3天以上都在加碼同一檔股票，代表這是有意識的、持續性的布局動作

    回傳欄位：股票代號、股票名稱、ETF代碼、連續加碼交易日數、累計加碼張數、最新持股數(張)
    （欄位名稱維持修正前完全不變，避免main.py/app.py既有的呼叫端跟著要改）

    2026-09-10：實作已抽到共用的_compute_consecutive_streak()，這裡只是direction="up"
    的薄包裝，行為與修正前完全一致。
    """
    return _compute_consecutive_streak(ss, lookback_days, min_streak, direction="up")


def compute_consecutive_distribution(ss, lookback_days: int = 15, min_streak: int = 3) -> pd.DataFrame:
    """
    2026-09-10新增：compute_consecutive_accumulation()的鏡像版——追蹤「哪一檔ETF」連續好幾個
    交易日持續「減碼／出貨」同一檔股票。使用者的原話：目前只追蹤持續買超，沒有對稱的持續賣超
    警示，同樣的邏輯只看持股數連續下降即可。

    回傳欄位：股票代號、股票名稱、ETF代碼、連續減碼交易日數、累計減碼張數（正值，代表減少的
    張數）、最新持股數(張)
    """
    return _compute_consecutive_streak(ss, lookback_days, min_streak, direction="down")



def compute_first_holding_dates(ss, max_lookback_days: int = 200) -> pd.DataFrame:
    """
    題材ETF布局追蹤：對每一組目前仍持有中的(股票代號, ETF代碼)，往回找「連續不中斷持有」
    的起始日——不像_compute_consecutive_streak()只看漲跌方向，這裡只要持股數>0就算持有中，
    中間有加碼、減碼都不影響，只要沒有變成0（或完全消失）就算連續。

    用途：找出「哪一檔ETF、布局了哪個題材裡的哪一檔股票、布局了多久/從哪天開始」——比單純的
    今日訊號更能看出是不是有意識的長期卡位動作，用於題材總覽的「ETF布局明細」。

    資料來源：「盤後原始數據庫」（跟_compute_consecutive_streak同一份資料）。
    max_lookback_days預設200個交易日（這個專案資料庫從2026-06下旬開始累積，200天涵蓋
    得到目前所有歷史，且get_all_values()本來就會抓回整張表，不會因為lookback_days加大
    而多耗Sheets API額度）。

    回傳欄位：股票代號、股票名稱、ETF代碼、布局天數、首次布局日期、資料不足（bool，True代表
    這組合從資料庫最早一天就已經持有，無法判斷真正起始日，布局天數只是「資料庫涵蓋範圍內的
    下限」，不是真正天數）。

    沿用期貨代號過濾（_looks_like_futures_or_invalid()）跟股票分割保護（±50%單日跳動視為
    分割，從分割後重新起算），跟_compute_consecutive_streak()同一套判斷邏輯。
    """
    history_df = load_history_from_sheets(ss, days=max_lookback_days)
    if history_df.empty:
        log.warning("題材ETF布局追蹤：無歷史資料可分析")
        return pd.DataFrame()

    code_col, name_col, etf_col, share_col = "股票代號", "股票名稱", "ETF代碼", "持股數"
    date_col = next((c for c in history_df.columns if "日期" in c or "抓取" in c), None)
    if not date_col:
        log.warning("題材ETF布局追蹤：找不到日期欄")
        return pd.DataFrame()

    history_df = history_df.copy()
    history_df[code_col] = history_df[code_col].astype(str).str.strip()
    history_df[share_col] = pd.to_numeric(
        history_df[share_col].astype(str).str.replace(",", ""), errors="coerce"
    ).fillna(0)

    codes_all = history_df[code_col].unique().tolist()
    valid_codes = {c for c in codes_all if not _looks_like_futures_or_invalid(c)}
    history_df = history_df[history_df[code_col].isin(valid_codes)]

    dates_sorted = sorted(history_df[date_col].unique())
    if not dates_sorted:
        return pd.DataFrame()
    latest_date = dates_sorted[-1]

    records = []
    grouped = history_df.groupby([code_col, etf_col])
    for (code, etf), g in grouped:
        g = g.sort_values(date_col)
        latest_row = g[g[date_col] == latest_date]
        if latest_row.empty or float(latest_row[share_col].iloc[0]) <= 0:
            continue  # 已出清/今天沒有持有，不算「目前布局中」

        shares_series = g[share_col].tolist()
        dates_series = g[date_col].tolist()

        # 股票分割保護：單日比例變化超過±50%視為分割/減資，只從分割後重新起算
        split_idx = 0
        for i in range(1, len(shares_series)):
            prev, curr = shares_series[i - 1], shares_series[i]
            if prev > 0 and abs(curr - prev) / prev > 0.5:
                split_idx = i

        # 從最新一天往回找，只要持股數>0就算連續持有，直到遇到0或回到split_idx為止
        streak = 1
        for i in range(len(shares_series) - 2, split_idx - 1, -1):
            if shares_series[i] > 0:
                streak += 1
            else:
                break

        start_idx = len(shares_series) - streak
        data_insufficient = (start_idx == 0)  # 回推到資料庫最早一天仍是持有中，真正起始日可能更早

        records.append({
            "股票代號": code,
            "股票名稱": g[name_col].iloc[-1] if name_col in g.columns else "",
            "ETF代碼": etf,
            "布局天數": streak,
            "首次布局日期": dates_series[start_idx],
            "資料不足": data_insufficient,
        })

    result = pd.DataFrame(records)
    if not result.empty:
        result = result.sort_values("布局天數", ascending=False).reset_index(drop=True)
        log.info(f"題材ETF布局追蹤：找到 {len(result)} 組(股票,ETF)目前持有中的組合")
    return result

def find_first_entry_dates(ss, candidate_codes: list, max_lookback_days: int = 400) -> pd.DataFrame:
    """
    題材缺口分析用（2026-12-23新增，一次性診斷工具，非常態排程）：對一組候選股票代號，
    從「盤後原始數據庫」全歷史裡找出每檔股票「第一次」被任何一支追蹤中ETF持有（持股數>0）
    的日期，不限於目前是否還持有——跟上面的compute_first_holding_dates()不同，那支只回傳
    「目前仍持有中」的組合（已出清的會被排除），這裡要回答的是「這檔股票有沒有被買過、
    最早哪一天」，即使之後已經出清也要算進來，才能完整回答「ETF什麼時候第一次進場」。

    背景：使用者想知道「資安」這類目前完全沒有關鍵字覆蓋（STOCK_KEYWORD_MAP／SEED_THEMES
    都沒有）的題材，有沒有被追蹤中的ETF實際買進過、第一次是哪一天——因為沒有關鍵字覆蓋，
    新聞比對系統（新聞歷史庫／新聞×籌碼交叉）完全看不到這些股票，但ETF實際持股資料不受
    這個限制，可以繞過關鍵字系統直接從原始持股快照回答。拿到日期之後，才能進一步比對
    當時有沒有相關新聞報導，補上「ETF籌碼面比新聞更早/更晚發現」的缺口分析。

    回傳欄位：
      股票代號、股票名稱、首次出現日期、首次持有ETF代碼、目前是否仍持有、
      歷史上曾持有ETF數（去重）、資料涵蓋起始日（提醒：若首次出現日期剛好等於這個值，
      代表可能在資料庫開始累積之前就已經持有，真正起始日可能更早，誠實標示為下限而非
      確切值）。candidate_codes裡查無任何持股紀錄的股票代號，也會回傳一列（首次出現
      日期留空），明確標示「這檔股票在資料涵蓋範圍內從未被追蹤中的ETF持有過」。
    """
    history_df = load_history_from_sheets(ss, days=max_lookback_days)
    if history_df.empty:
        log.warning("缺口分析：無歷史資料可分析")
        return pd.DataFrame()

    code_col, name_col, etf_col, share_col = "股票代號", "股票名稱", "ETF代碼", "持股數"
    date_col = next((c for c in history_df.columns if "日期" in c or "抓取" in c), None)
    if not date_col:
        log.warning("缺口分析：找不到日期欄")
        return pd.DataFrame()

    history_df = history_df.copy()
    history_df[code_col] = history_df[code_col].astype(str).str.strip()
    history_df[share_col] = pd.to_numeric(
        history_df[share_col].astype(str).str.replace(",", ""), errors="coerce"
    ).fillna(0)

    all_dates_sorted = sorted(history_df[date_col].unique())
    data_coverage_start = all_dates_sorted[0] if all_dates_sorted else None
    latest_date = all_dates_sorted[-1] if all_dates_sorted else None

    candidate_set = {str(c).strip() for c in candidate_codes}
    df = history_df[history_df[code_col].isin(candidate_set)]

    found_codes = set(df[code_col].unique()) if not df.empty else set()
    records = []

    for code in candidate_set:
        if code not in found_codes:
            records.append({
                "股票代號": code,
                "股票名稱": "",
                "首次出現日期": None,
                "首次持有ETF代碼": "",
                "目前是否仍持有": False,
                "歷史上曾持有ETF數": 0,
                "資料涵蓋起始日": data_coverage_start,
            })
            continue

        g = df[df[code_col] == code]
        held = g[g[share_col] > 0]
        if held.empty:
            records.append({
                "股票代號": code,
                "股票名稱": g[name_col].iloc[0] if name_col in g.columns else "",
                "首次出現日期": None,
                "首次持有ETF代碼": "",
                "目前是否仍持有": False,
                "歷史上曾持有ETF數": 0,
                "資料涵蓋起始日": data_coverage_start,
            })
            continue

        held_sorted = held.sort_values(date_col)
        first_row = held_sorted.iloc[0]
        latest_held = held[held[date_col] == latest_date] if latest_date else pd.DataFrame()

        records.append({
            "股票代號": code,
            "股票名稱": first_row.get(name_col, ""),
            "首次出現日期": first_row[date_col],
            "首次持有ETF代碼": first_row.get(etf_col, ""),
            "目前是否仍持有": not latest_held.empty,
            "歷史上曾持有ETF數": held[etf_col].nunique() if etf_col in held.columns else None,
            "資料涵蓋起始日": data_coverage_start,
        })

    result = pd.DataFrame(records)
    if not result.empty:
        result = result.sort_values("首次出現日期", na_position="last").reset_index(drop=True)
        log.info(f"缺口分析：{len(result)} 檔候選股票，{len(found_codes)} 檔曾被追蹤中ETF持有過")
    return result


# 「近N天新增ETF數」用的時間窗（2026-12-24新增）：沿用這個專案裡其他地方已經有的
# 「60個交易日『同一波』」門檻慣例（見claude/feature_20261029_first_listing_date.md），
# 只是這裡用日曆天數不是交易日（原因見下面函式docstring），數字刻意跟既有慣例一致，
# 不是另外發明一個新數字。
RECENT_ENTRY_WINDOW_DAYS = 60


def compute_multi_etf_entry_summary(holding_df: pd.DataFrame, today_date_str: str = None) -> pd.DataFrame:
    """
    個股ETF進場彙總（2026-12-24新增，12-24再修正）：把compute_first_holding_dates()算出的
    「每一組(股票代號, ETF代碼) 目前仍持有中」明細，依股票代號聚合成「這檔股票目前被幾支
    ETF持有、各自什麼時候第一次進場、進場時間點是不是集中在一起」的彙總表。

    背景：alert_signals.py::detect_keyword_coverage_gap()（新進場缺口訊號）上線後，
    使用者發現同一檔股票（例如智易3596）會在不同天重複觸發這個訊號——原因是那個訊號
    只看「今天 vs 昨天」，同一檔股票被不同ETF先後第一次買進時，每次都會各自觸發一次
    「新增」。使用者接著指出，這其實不是bug要壓掉，而是正好是他想追蹤的訊號本身：
    「我希望透過這個機制，可以發現多位基金經理人買進的時候，這樣方便我追蹤」「如果
    時間點都很近，可能可以買進？」——也就是說，多支ETF在短期內先後進場同一檔股票，
    可能代表法人對這檔股票有共同的看法，這個「收斂」本身就是值得呈現的資訊。

    2026-12-24第一版曾經加「最早進場日期／最新進場日期／進場相距天數」（全歷史最早vs
    最新進場相距幾天），使用者指出這個算法對「聰明錢集中度提升」分頁不準：那個分頁本來
    就會包含「已經持有很久、今天只是加碼」的股票，如果某檔股票已經被5支ETF持有超過
    一年、最近才第6支加入，算全歷史最早→最新的「相距天數」會被舊資料拉大，看不出「最近
    這一波」是不是真的集中。改成「近RECENT_ENTRY_WINDOW_DAYS天內新增幾支ETF」——只數
    「首次布局日期」落在最近這個時間窗內的ETF，不被舊部位污染，才是真正回答「最近是不是
    有多位基金經理人一起跟進」。

    同時確認了另一個疑慮：compute_first_holding_dates()預設只回溯200天，如果某ETF早於
    回溯範圍就已經持有，它的「首次布局日期」會卡在回溯邊界、變成不可靠的「資料不足」
    下限值，不是真正的首次進場日。使用者指出「新進場缺口」分頁討論的本來就是剛出現的
    新股票，不應該存在這種200天以前的舊資料——這個推論對「觸發訊號的那一支ETF」是對的
    （定義上它是今天才從0變成>0，不可能卡到200天前的邊界），但「個股ETF進場彙總」是
    依股票代號聚合「所有」持有這檔股票的ETF，不只是觸發訊號的那一支——如果同一檔股票
    「另外」還有一支ETF早就持有超過200天（跟這次的新進場缺口無關的舊部位），那一支的
    日期就有可能卡到回溯邊界、並不可靠。為了不讓這種情況誤導判斷，這裡把
    compute_first_holding_dates()本來就有算的「資料不足」欄位帶進「進場序列」，在對應
    ETF後面加註「⚠️超過200天」，提醒使用者那一支的日期是200天回溯範圍的下限值、實際
    可能更早，不要把它算進「集中度」的判斷依據。

    today_date_str：用來界定「近N天」的基準日（YYYYMMDD），呼叫端應傳入當次執行的
    交易日（main.py的TRADE_DATE）。不傳時退回用資料裡最新一筆「首次布局日期」當基準，
    僅供離線測試使用，正式排程應該明確傳入。

    這裡仍然刻意不做「超過N支ETF就判定為訊號」的硬門檻篩選或評分——維持
    alert_signals.py既有的誠實原則（見build_screenshot_worthy_list()的決策說明：
    不無中生有一個「綜合分數」），只把既有資料攤開成好讀的彙總欄位，讓使用者自己判斷。

    回傳欄位：股票代號、股票名稱、持有ETF數、進場序列（依首次布局日期由早到晚排序，
    格式「ETF代碼(日期)」，資料不足的ETF額外加註「⚠️超過200天」）、
    近{RECENT_ENTRY_WINDOW_DAYS}天新增ETF數（只數「首次布局日期」落在today_date_str
    往回RECENT_ENTRY_WINDOW_DAYS天內的ETF，不含資料不足的——下限值不準，不該被算進
    「最近集中」的判斷）。

    這個函式本身是純DataFrame輸入輸出，不接觸Google Sheets（呼叫端負責準備holding_df、
    決定要不要寫入Sheets），跟alert_signals.py的detect_*系列同一套設計原則。
    """
    if holding_df is None or holding_df.empty:
        return pd.DataFrame()

    needed_cols = {"股票代號", "股票名稱", "ETF代碼", "首次布局日期"}
    if not needed_cols.issubset(holding_df.columns):
        return pd.DataFrame()

    df = holding_df.copy()
    df["股票代號"] = df["股票代號"].astype(str).str.strip()
    df["ETF代碼"] = df["ETF代碼"].astype(str).str.strip()
    has_insufficient_col = "資料不足" in df.columns

    def _parse(d):
        d = str(d).strip()
        try:
            return datetime.strptime(d, "%Y%m%d")
        except ValueError:
            return None

    df["_進場日期"] = df["首次布局日期"].apply(_parse)

    today_dt = _parse(today_date_str) if today_date_str else None
    if today_dt is None:
        parsed_dates = df["_進場日期"].dropna()
        today_dt = parsed_dates.max() if not parsed_dates.empty else None
    window_start = (today_dt - pd.Timedelta(days=RECENT_ENTRY_WINDOW_DAYS)) if today_dt is not None else None

    records = []
    for code, g in df.groupby("股票代號"):
        g = g.dropna(subset=["_進場日期"]).sort_values("_進場日期")
        if g.empty:
            continue  # 日期格式無法解析，跳過這檔股票，不影響其他股票正常彙總

        def _fmt_entry(r):
            label = f"{r['ETF代碼']}({r['首次布局日期']})"
            if has_insufficient_col and bool(r.get("資料不足")):
                # 2026-12-24使用者指出「⚠️資料不足」這個標籤看不出具體原因，改成直接講
                # 清楚「超過200天」——跟compute_first_holding_dates()預設的
                # max_lookback_days=200一致，白話文告訴使用者「這支ETF的進場日期是
                # 200天回溯範圍的下限值，實際持有可能更早」，不用再去查「資料不足」
                # 這個內部欄位名稱代表什麼意思。
                label += "⚠️超過200天"
            return label

        seq = "、".join(_fmt_entry(r) for _, r in g.iterrows())

        if window_start is not None:
            if has_insufficient_col:
                recent_mask = (g["_進場日期"] >= window_start) & (~g["資料不足"].fillna(False).astype(bool))
            else:
                recent_mask = g["_進場日期"] >= window_start
            recent_count = int(recent_mask.sum())
        else:
            recent_count = None  # 沒有可用的基準日，無法判斷近期窗口，誠實回傳None而非亂猜

        records.append({
            "股票代號": code,
            "股票名稱": g["股票名稱"].iloc[0] if "股票名稱" in g.columns else "",
            "持有ETF數": len(g),
            "進場序列": seq,
            f"近{RECENT_ENTRY_WINDOW_DAYS}天新增ETF數": recent_count,
        })

    result = pd.DataFrame(records)
    if not result.empty:
        result = result.sort_values(
            ["持有ETF數"], ascending=[False]
        ).reset_index(drop=True)
        log.info(f"個股ETF進場彙總：{len(result)} 檔股票（目前至少1支追蹤中ETF持有）")
    return result


def write_stock_etf_entry_summary_to_sheets(ss, df: pd.DataFrame, trade_date: str):
    """寫入「個股ETF進場彙總」到Sheets（含重試保護，清空+標題+寫入模式，比照
    topic_analyzer.py::write_topic_etf_detail_to_sheets()同樣的寫法）。"""
    from retry_utils import retry_sheets_write

    SHEET = "個股ETF進場彙總"
    existing = [ws.title for ws in ss.worksheets()]
    if SHEET not in existing:
        ss.add_worksheet(title=SHEET, rows=2000, cols=10)
    ws = ss.worksheet(SHEET)

    all_rows = [[f"個股ETF進場彙總 {trade_date}"]]
    if not df.empty:
        all_rows.append(df.columns.tolist())
        all_rows.extend(df.fillna("").values.tolist())

    def _do_write():
        ws.clear()
        ws.append_rows(all_rows, value_input_option="USER_ENTERED")

    retry_sheets_write(_do_write, retries=2, label="個股ETF進場彙總寫入")
    log.info(f"個股ETF進場彙總寫入完成：{len(df)} 筆")