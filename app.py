"""
app.py v2 — ETF 狙擊系統 Streamlit 看板
新增：收盤價、漲跌幅%、站上月線、持股市值 欄位
"""
import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import gspread
from google.oauth2.service_account import Credentials
import os
import re
import sys
from datetime import datetime

# 讓app.py（在repo根目錄）可以import放在src/資料夾裡的模組
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

st.set_page_config(
    page_title="ETF 狙擊系統",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded",
)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

SHEET_SMART  = "聰明錢名單"
SHEET_RAW    = "盤後原始數據庫"
SHEET_DIFF   = "今日訊號"
SHEET_DETAIL = "持股異動明細"
SHEET_SECTOR_FLOW = "ETF產業資金流"
SHEET_TREND  = "題材趨勢"
SHEET_CROSS  = "新聞×籌碼交叉"
SHEET_INST   = "三大法人"
SHEET_MULTI  = "多方驗證名單"
SHEET_RETAIL = "散戶情緒"
SHEET_POS    = "題材位置"
SHEET_FUND   = "基本面資料"

# 2026-09-16新增：「券商分點分析」頁面第一次從app.py（Streamlit Cloud）直接呼叫
# ai_analyzer.py的Claude API（過去都只有main.py這個Cloud Run Job在呼叫）。main.py
# 跑在Cloud Run，ANTHROPIC_API_KEY本來就是一般OS環境變數；但app.py部署在Streamlit
# Cloud，金鑰是放在st.secrets（secrets.toml），不會自動變成os.environ。
# ai_analyzer.call_claude()/call_claude_vision()讀的是os.environ，所以這裡在啟動時
# 把st.secrets的值橋接進os.environ一次，兩邊共用同一套讀取邏輯，不用另外改
# ai_analyzer.py。本機執行（os.environ已經有值）或st.secrets沒設定時都不會出錯。
if not os.environ.get("ANTHROPIC_API_KEY"):
    try:
        _anthropic_key = st.secrets.get("ANTHROPIC_API_KEY", "")
        if _anthropic_key:
            os.environ["ANTHROPIC_API_KEY"] = _anthropic_key
    except Exception:
        pass


@st.cache_resource
def get_client():
    try:
        creds_dict = dict(st.secrets["gcp_service_account"])
        creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    except Exception:
        cred_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "secrets/gcp-sa.json")
        creds = Credentials.from_service_account_file(cred_path, scopes=SCOPES)
    return gspread.authorize(creds)


def get_spreadsheet(retries: int = 3):
    """
    開啟主要試算表（含429頻率限制重試），供各頁面共用。

    2026-09-11新增：修正「母題材審核」頁面按「送出審核結果」出現
    `gspread.exceptions.APIError`、Streamlit Cloud只顯示redacted generic error訊息的問題。
    根本原因是這裡（跟另外4個頁面：題材總覽／回測績效／關鍵字審核／持倉監控）原本各自重複
    貼了同一段`_client.open_by_key(_sid)`，完全沒有任何try/except或重試機制——`load_sheet()`
    跟`load_ai_report_raw()`兩個函式2026-09-04就已經加過429重試（AI報告頁面一直轉圈的那次
    修正），但這個重試邏輯當時只補在那兩個函式裡，沒有回頭統一套用到其他頁面各自重複的
    `open_by_key`呼叫上，導致同樣的429/暫時性錯誤在這5個頁面完全沒有防護，一撞到就整頁
    直接crash，使用者只會看到Streamlit Cloud的redacted generic error，看不到真正原因。

    修法：抽出這個共用函式，套用跟`load_sheet()`同一套「429/RESOURCE_EXHAUSTED/Quota
    exceeded時，重試前遞增等待2/4/6秒（最多3次）」的重試邏輯，取代所有頁面各自重複的
    raw `_client.open_by_key(_sid)`。不加`@st.cache_data`——這裡回傳的是Spreadsheet
    物件本身（給呼叫端接下來做讀取或寫入操作用），不是資料內容，快取物件容易在使用者
    互動之間造成意外的狀態共用，沿用原本「每次進頁面重新開一次」的行為，只補上重試，
    不改變原本的呼叫時機。
    """
    import time as _time_retry

    _client = get_client()
    _sid = st.secrets.get("SPREADSHEET_ID", "") or os.environ.get("SPREADSHEET_ID", "")
    last_err = None
    for attempt in range(retries + 1):
        try:
            return _client.open_by_key(_sid)
        except gspread.exceptions.APIError as e:
            last_err = e
            is_rate_limit = "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e) or "Quota exceeded" in str(e)
            if is_rate_limit and attempt < retries:
                _time_retry.sleep(2 * (attempt + 1))
                continue
            raise
    raise last_err


@st.cache_data(ttl=300)
def load_sheet(sheet_name: str) -> pd.DataFrame:
    import time as _time

    def _fetch_with_retry(retries: int = 3):
        last_err = None
        for attempt in range(retries + 1):
            try:
                client = get_client()
                sid = st.secrets.get("SPREADSHEET_ID", "") or os.environ.get("SPREADSHEET_ID", "")
                ss = client.open_by_key(sid)
                ws = ss.worksheet(sheet_name)
                return ws.get_all_values()
            except gspread.exceptions.APIError as e:
                last_err = e
                is_rate_limit = "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e) or "Quota exceeded" in str(e)
                if is_rate_limit and attempt < retries:
                    _time.sleep(2 * (attempt + 1))
                    continue
                raise
        raise last_err

    try:
        all_values = _fetch_with_retry()

        if not all_values or len(all_values) < 2:
            return pd.DataFrame()

        # 找欄位標題行：擴充關鍵字 + 排除空白列 + 排除過長內容(AI分析文字)
        header_idx = None
        header_keywords = ["排名", "股票代號", "股票名稱", "代號", "題材", "主題", "關鍵字"]
        fallback_idx = None
        for i, row in enumerate(all_values[:8]):
            row_text = " ".join(str(c) for c in row)
            if not row_text.strip():
                continue
            if len(row_text) > 300:
                continue
            non_empty_cols = sum(1 for c in row if str(c).strip())
            if non_empty_cols < 2:  # 標題列通常只有1個非空欄位（例如"XXX 20260812 更新：16:50"這種title列）
                continue
            if any(k in row_text for k in header_keywords):
                header_idx = i
                break
            if fallback_idx is None:
                fallback_idx = i  # 記住第一個「看起來像正常欄位列」的位置，避免關鍵字沒命中時誤判成title列

        if header_idx is None:
            header_idx = fallback_idx if fallback_idx is not None else 0

        headers = all_values[header_idx]
        data_rows = all_values[header_idx + 1:]
        if not data_rows:
            return pd.DataFrame()

        df = pd.DataFrame(data_rows, columns=headers)
        df = df[df.apply(lambda r: r.astype(str).str.strip().ne("").any(), axis=1)]
        return df

    except Exception as e:
        st.error(f"無法載入 {sheet_name}: {e}")
        return pd.DataFrame()


# 2026-09-04修正（AI報告頁面右上角一直轉圈顯示RUNNING）：
# 「每日AI總結」頁面原本自己寫了一個_fetch_ai_report_with_retry()直接讀Google Sheets，
# 沒有像load_sheet()一樣加@st.cache_data——AI報告的內容是大塊文字（拆成「AI分析報告
# （上）／（下）」兩欄，用load_sheet()的表頭偵測邏輯反而容易誤判，所以原本才另外寫一個
# 簡化版讀取函式，但寫的時候漏掉了快取。結果是：每次切換頁面回到這裡、或畫面重新整理，
# 都會重新直接呼叫一次Google Sheets API，如果剛好撞到429頻率限制，內建的重試機制會
# sleep 2/4/6秒（最多3次、合計12秒），這段期間畫面右上角就會一直顯示RUNNING，使用者會
# 覺得這個頁面特別容易卡住。修法：比照load_sheet()加上@st.cache_data(ttl=300)，5分鐘內
# 重複造訪這個頁面不會再重新打Google Sheets——AI報告本來就是一天只更新一次
# （2026-09-03起改成隔日05:00台股開盤前，原本是23:00），
# 5分鐘的快取視窗完全不影響看到最新報告，只是避免同一份內容被重複抓取。
@st.cache_data(ttl=300)
def load_ai_report_raw(retries: int = 3):
    """讀取「每日AI總結」分頁的原始資料（不套用load_sheet()的表頭偵測邏輯，因為這張表
    的資料列包含大塊AI報告文字，用一般的標題列偵測容易誤判；改成直接假設第一列就是
    表頭，對應write_ai_report_to_sheets()固定寫入的格式）"""
    import time as _time2

    last_err = None
    for attempt in range(retries + 1):
        try:
            _client = get_client()
            _sid = st.secrets.get("SPREADSHEET_ID", "") or os.environ.get("SPREADSHEET_ID", "")
            _ss = _client.open_by_key(_sid)
            _ws = _ss.worksheet("每日AI總結")
            return _ws.get_all_values()
        except gspread.exceptions.APIError as e:
            last_err = e
            is_rate_limit = "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e) or "Quota exceeded" in str(e)
            if is_rate_limit and attempt < retries:
                _time2.sleep(2 * (attempt + 1))
                continue
            raise
    raise last_err


# 2026-09-24修正（頁面右上角常常顯示RUNNING）：get_update_time()在每一頁的側邊欄
# 都會被無條件呼叫一次（見下面PAGE_UPDATE_SHEET那段），但這個函式本身完全沒有快取
# ——不管使用者按哪個按鈕、切到哪一頁，只要整份script重跑（Streamlit任何互動都會
# 觸發重跑），就會重新真的打一次Google Sheets API（get_spreadsheet()開試算表＋
# ws.row_values(1)讀第一列）。這是2026-09-04（AI報告頁面RUNNING）、2026-09-11
# （5個頁面open_by_key補429重試）兩次修正都沒處理到的漏網之魚——比那兩次更嚴重，
# 因為這裡是「所有頁面、每一次互動」都會打到，不是特定頁面才會。改成比照
# load_sheet()／load_ai_report_raw()同一套做法，加上@st.cache_data(ttl=300)：
# 這幾張表的「更新時間」本來就是一天只變動2~3次（15:30/21:00/05:00各批次job），
# 5分鐘的快取視窗不影響使用者看到的時間準確度，但能大幅減少每次點擊都重打
# Google Sheets API、進而讓右上角一直顯示RUNNING的情況。
@st.cache_data(ttl=300)
def get_update_time(sheet_name: str) -> str:
    try:
        ss = get_spreadsheet()
        ws = ss.worksheet(sheet_name)
        first_row = ws.row_values(1)
        return first_row[0] if first_row else ""
    except:
        return ""


def enrich_with_name(df, smart_df=None):
    """從聰明錢名單補入股票名稱"""
    if "股票名稱" in df.columns and df["股票名稱"].astype(str).str.strip().ne("").any():
        return df
    if smart_df is None:
        smart_df = load_sheet("聰明錢名單")
    if not smart_df.empty and "股票代號" in smart_df.columns and "股票名稱" in smart_df.columns:
        name_map = smart_df.set_index("股票代號")["股票名稱"].to_dict()
        df["股票名稱"] = df["股票代號"].astype(str).map(name_map).fillna("")
    return df

def num_cols(df: pd.DataFrame, cols: list):
    for c in cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def format_change(val):
    """漲跌幅顏色格式

    2026-09-03修正：原本val是None/NaN時（例如price_fetcher.py偵測到除權息/股票分割，
    刻意把漲跌幅%留空），float(nan)其實不會拋例外（NaN本身就是合法的float），會繼續往下
    执行f"{v:+.2f}%"，印出「— +nan%」這種讓人一頭霧水的假訊息（使用者在「旺矽」這筆資料
    上就看過這個現象）。改成先明確檢查pd.isna()，缺資料時給看得懂的中文說明，不留給使用者猜。
    """
    if val is None or (isinstance(val, float) and pd.isna(val)) or (isinstance(val, str) and val.strip() == ""):
        return "— 無漲跌%資料"
    try:
        v = float(val)
        if pd.isna(v):
            return "— 無漲跌%資料"
        return f"{'🔴' if v > 0 else '🟢' if v < 0 else '—'} {v:+.2f}%"
    except:
        return str(val)


# ── Sidebar ──────────────────────────────────────────────────
# 隱藏分隔線的 radio button
st.markdown("""
<style>
div[data-testid="stRadio"] label:has(p:contains("──")) {
    pointer-events: none;
    opacity: 0.6;
    font-weight: bold;
    font-size: 0.85em;
    color: gray;
}
div[data-testid="stRadio"] label:has(p:contains("──")) div[data-testid="stMarkdownContainer"] {
    display: none;
}
div[data-testid="stRadio"] div:has(label p:contains("──")) input {
    display: none !important;
}
</style>
""", unsafe_allow_html=True)

with st.sidebar:
    st.title("⚡ 狙擊系統")
    st.caption("投信主力追蹤 · 每日盤後更新")
    st.divider()

    st.markdown("#### 15:30 核心資料")
    for p in ["多方驗證名單","今日訊號","聰明錢名單","持股異動明細",
              "ETF連續加碼追蹤","三大法人","基本面資料","ETF 覆蓋分析","個股查詢","原始持股庫"]:
        if st.button(p, key=f"btn_{p}", use_container_width=True):
            st.session_state.selected_page = p
    st.markdown("---")
    st.markdown("#### 21:00 新聞分析")
    for p in ["新聞×籌碼交叉","散戶情緒","題材總覽"]:
        if st.button(p, key=f"btn_{p}", use_container_width=True):
            st.session_state.selected_page = p
    st.markdown("---")
    st.markdown("#### 05:00 AI報告")
    for p in ["每日AI總結"]:
        if st.button(p, key=f"btn_{p}", use_container_width=True):
            st.session_state.selected_page = p
    st.markdown("---")
    st.markdown("#### 週六 每週回顧")
    for p in ["每週回顧"]:
        if st.button(p, key=f"btn_{p}", use_container_width=True):
            st.session_state.selected_page = p
    st.markdown("---")
    st.markdown("#### 回測分析")
    for p in ["回測績效", "關鍵字審核", "母題材審核", "持倉監控"]:
        if st.button(p, key=f"btn_{p}", use_container_width=True):
            st.session_state.selected_page = p
    st.markdown("---")
    st.markdown("#### 主動投資模擬器")
    for p in ["AI模擬倉"]:
        if st.button(p, key=f"btn_{p}", use_container_width=True):
            st.session_state.selected_page = p
    st.markdown("---")
    st.markdown("#### 手動分析工具")
    for p in ["手動籌碼分析", "投資筆記"]:
        if st.button(p, key=f"btn_{p}", use_container_width=True):
            st.session_state.selected_page = p

    if "selected_page" not in st.session_state:
        # 2026-10-06新增：投資筆記獨立成頁面後，使用者可能會把網址存成瀏覽器書籤
        # （例如 ?page=投資筆記），另開分頁直接跳進來同步寫筆記，不用每次都先手動
        # 點側邊欄。只在session第一次啟動時讀一次URL參數，之後使用者點其他側邊欄
        # 按鈕切頁，不會被網址上殘留的舊參數拉回來。
        qp_page = st.query_params.get("page")
        st.session_state.selected_page = qp_page if qp_page else "多方驗證名單"
    page = st.session_state.selected_page

    st.divider()

    if st.button("🔄 重新整理", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

    # 2026-09-07修正：這裡原本不管目前選的是哪一頁，一律固定顯示SHEET_SMART
    # （聰明錢名單）的更新時間。聰明錢名單通常是daily job裡最早、最穩定寫入的一張表，
    # 一旦後面某個階段（例如法人資料抓取）當天失敗，該階段寫入的表（三大法人／
    # 多方驗證名單）會停留在前一交易日，但側邊欄卻仍然顯示聰明錢名單「今天已更新」的
    # 新時間，造成「側邊欄時間是新的，但畫面內容其實是舊的」這種誤導（2026-09-07實測
    # 案例：法人抓取當天失敗，多方驗證名單停留在9/4，側邊欄卻顯示看起來很新的時間，
    # 一開始誤導了問題排查方向）。修法：依目前選取的頁面對應到它實際讀取的主要分頁，
    # 顯示那一頁真正的更新時間；找不到明確對應（例如跨多來源組合出來的頁面，像回測
    # 績效／關鍵字審核／母題材審核）時，維持原本顯示聰明錢名單時間的行為，不臆測。
    PAGE_UPDATE_SHEET = {
        "多方驗證名單":    SHEET_MULTI,
        "三大法人":        SHEET_INST,
        "今日訊號":        SHEET_DIFF,
        "聰明錢名單":      SHEET_SMART,
        "持股異動明細":    SHEET_DETAIL,
        "新聞×籌碼交叉":   SHEET_CROSS,
        "散戶情緒":        SHEET_RETAIL,
        "題材總覽":        "題材總覽",
        "基本面資料":      SHEET_FUND,
        "題材位置":        SHEET_POS,
        "原始持股庫":      SHEET_RAW,
        "ETF連續加碼追蹤": "ETF連續加碼追蹤",
        "每日AI總結":      "每日AI總結",
        "持倉監控":        SHEET_MULTI,
        "AI模擬倉":        SHEET_MULTI,
        "ETF 覆蓋分析":    SHEET_SMART,
    }
    update_time = get_update_time(PAGE_UPDATE_SHEET.get(page, SHEET_SMART))
    if update_time:
        st.caption(f"📅 {update_time}")


# ══════════════════════════════════════════════════════════════
# 頁面：多方驗證名單（最重要的頁面）
# ══════════════════════════════════════════════════════════════
# 分隔線項目不做任何事
if page.startswith("—"):
    st.info("請選擇上方的功能頁面")
    st.stop()

if page == "多方驗證名單":
    st.title("🏆 多方驗證名單")
    st.caption("ETF持股 × 三大法人 × 新聞題材 × 技術面 — 多重確認的高機率標的")

    multi_df = load_sheet(SHEET_MULTI)

    if multi_df.empty:
        st.warning("尚無多方驗證資料（需等今日 16:30 後三大法人資料入庫）")
        st.info("💡 系統每日 15:30 自動執行，16:30 後法人資料加入，產出完整驗證名單")

        # 先顯示聰明錢名單作為替代
        st.subheader("目前可參考：今日聰明錢名單")
        smart_df = load_sheet(SHEET_SMART)
        if not smart_df.empty:
            num_cols(smart_df, ["持有ETF數","平均權重%"])
            cols = ["排名","股票代號","股票名稱","持有ETF數","平均權重%","訊號"]
            avail = [c for c in cols if c in smart_df.columns]
            st.dataframe(smart_df[avail].head(15), use_container_width=True, hide_index=True)
        st.stop()

    num_cols(multi_df, ["持有ETF數","買超法人數","綜合評分","三大合計","收盤價","漲跌幅%",
                         "年增率%","買超轉換率%","法人換手強度%","券資比%","支撐價","壓力價",
                         "距離60日低點漲幅%","ATR%","本波累積上榜天數"])

    # 摘要
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("總標的", f"{len(multi_df)} 檔")
    c2.metric("🔥 三大齊買", f"{(multi_df.get('買超法人數',pd.Series())==3).sum()} 檔")
    c3.metric("⭐ 綜合評分≥7", f"{(pd.to_numeric(multi_df.get('綜合評分',pd.Series()),errors='coerce')>=7).sum()} 檔")
    c4.metric("✅ 多重確認", f"{multi_df.get('多方驗證',pd.Series()).str.count('✅').ge(3).sum()} 檔")

    st.divider()

    # 🔔 每日訊號提醒（2026-09-14新增，2026-12-23新增第5種「新進場缺口」）：
    # 聰明錢集中度提升／融資券異常變化／籌碼矛盾出現解除／技術面共振轉向／新進場缺口
    # 五種訊號都是重用既有欄位做純資料比對，不呼叫AI；跟每日AI報告用同一套邏輯（alert_signals.py），
    # 差別只是這裡用app.py既有的load_sheet()（5分鐘快取），避免額外的Sheets請求造成頻率限制
    try:
        import alert_signals
        from price_fetcher import get_trade_date

        diff_df_alert = load_sheet(SHEET_DIFF)
        history_df_alert = load_sheet(alert_signals.SHEET_CHIP_HISTORY)
        # 2026-09-16新增：「技術面共振轉向」要用的「回測記錄」，沿用app.py既有的
        # load_sheet()（5分鐘快取），跟其他訊號同一套避免額外Sheets請求的做法
        backtest_df_alert = load_sheet("回測記錄")
        # 2026-12-24新增：「個股ETF進場彙總」（main.py每天寫入，見
        # diff_analyzer.py::compute_multi_etf_entry_summary()的決策說明）——用來在下面
        # 「聰明錢集中度提升」「新進場缺口」兩個分頁裡，額外標示「這檔股票目前被幾支ETF
        # 持有、各自何時第一次進場」，讓使用者判斷是不是短期內有多位基金經理人先後跟進。
        entry_summary_df = load_sheet("個股ETF進場彙總")
        alert_summary = alert_signals.build_daily_alert_summary(
            multi_df, diff_df_alert, history_df_alert,
            backtest_df=backtest_df_alert, today_date_str=get_trade_date(),
        )
        up_df = alert_summary.get("concentration_up", pd.DataFrame())
        margin_df_alert = alert_summary.get("margin_abnormal", pd.DataFrame())
        conflict_df_alert = alert_summary.get("chip_conflict_change", pd.DataFrame())
        resonance_df_alert = alert_summary.get("resonance_shift", pd.DataFrame())
        gap_df_alert = alert_summary.get("keyword_coverage_gap", pd.DataFrame())
        total_alerts = (len(up_df) + len(margin_df_alert) + len(conflict_df_alert)
                        + len(resonance_df_alert) + len(gap_df_alert))

        with st.container(border=True):
            st.markdown(f"#### 🔔 今日訊號提醒（共 {total_alerts} 檔觸發）")
            tab1, tab2, tab3, tab4, tab5 = st.tabs([
                f"📈 聰明錢集中度提升（{len(up_df)}）",
                f"💰 融資券異常變化（{len(margin_df_alert)}）",
                f"⚖️ 籌碼矛盾出現/解除（{len(conflict_df_alert)}）",
                f"🔄 技術面共振轉向（{len(resonance_df_alert)}）",
                f"🆕🔍 新進場缺口（{len(gap_df_alert)}）",
            ])
            with tab1:
                if up_df.empty:
                    st.caption("今日無符合標的")
                else:
                    # 2026-10-20新增：合併「多方驗證名單」裡的距離低點漲幅%、持有ETF數，
                    # 判斷這筆新增/加碼訊號是早期還是晚期發現（up_df本身來自「今日訊號」，
                    # 沒有這些欄位，要從同一頁面已經load好的multi_df merge過來）。
                    # 2026-12-24使用者指出「持有ETF數」這裡本來就已經有（fetcher.py算的
                    # 當日ETF持有數，經cross_df流進multi_df），不需要另外從
                    # 「個股ETF進場彙總」重算一次同名欄位，避免兩套獨立計算邏輯算出的
                    # 「持有ETF數」萬一對不上造成混淆，統一只從multi_df這個既有來源取。
                    up_df_display = up_df
                    if "距離60日低點漲幅%" in multi_df.columns:
                        merge_cols = ["股票代號", "距離60日低點漲幅%", "低點回溯提示"]
                        if "持有ETF數" in multi_df.columns:
                            merge_cols.insert(1, "持有ETF數")
                        up_df_display = up_df.merge(
                            multi_df[merge_cols], on="股票代號", how="left",
                        )
                    # 2026-12-24新增，12-24再修正：合併「個股ETF進場彙總」，標示進場序列、
                    # 近60天內新增幾支ETF——這個分頁本來就會混雜「已經持有很久、今天只是
                    # 加碼」的股票，改用「近60天新增ETF數」而不是全歷史最早/最新進場相距
                    # 天數，避免舊部位把「最近是不是集中進場」這個判斷污染掉（見
                    # diff_analyzer.py::compute_multi_etf_entry_summary()的決策說明）
                    if not entry_summary_df.empty and "股票代號" in entry_summary_df.columns:
                        up_df_display = up_df_display.merge(
                            entry_summary_df[["股票代號", "進場序列", "近60天新增ETF數"]],
                            on="股票代號", how="left",
                        )
                    # 2026-12-25新增：「進場序列」原本是用「、」接起來的一整串文字，
                    # ETF數量一多（例如本來就持有很久的股票）整串會太長，st.dataframe
                    # 預設把文字截斷成一行、看不到完整的進場時間點。改成真正的Python
                    # list，搭配下面st.column_config.ListColumn()顯示——Streamlit會把
                    # list欄位畫成一個一個獨立的標籤（chip），欄位夠寬時會自動換行，
                    # 不用再去猜被截斷的那串文字後面是什麼。
                    if "進場序列" in up_df_display.columns:
                        up_df_display["進場序列"] = up_df_display["進場序列"].fillna("").apply(
                            lambda s: s.split("、") if s else []
                        )
                    cols = [c for c in ["排名","股票代號","股票名稱","主要狀態",
                                         "新增ETF數","加碼ETF數","總變動張數",
                                         "持有ETF數","進場序列","近60天新增ETF數",
                                         "距離60日低點漲幅%","低點回溯提示"] if c in up_df_display.columns]
                    st.dataframe(
                        up_df_display[cols].reset_index(drop=True), use_container_width=True, hide_index=True,
                        column_config={
                            "進場序列": st.column_config.ListColumn("進場序列", width="large"),
                        },
                    )
                    # 2026-12-25新增：ListColumn解決了「文字黏成一串看不出分界」的問題，
                    # 但Streamlit的表格元件本身不支援儲存格內自動換行/依內容調整列高
                    # （這是glide-data-grid的已知限制，不是這裡的設定沒調好），ETF數量
                    # 一多（例如持有很久的股票）還是會被表格寬度截斷、要靠下方水平卷軸
                    # 才看得到。這裡額外補一個明細區塊，只列出「可能被截斷」（進場序列
                    # 超過3支ETF）的股票，用純文字條列完整列出，不受表格列高限制。
                    overflow_rows_up = up_df_display[
                        up_df_display["進場序列"].apply(lambda x: isinstance(x, list) and len(x) > 3)
                    ] if "進場序列" in up_df_display.columns else pd.DataFrame()
                    if not overflow_rows_up.empty:
                        with st.expander(f"📋 進場時間點完整明細（ETF數較多、表格裡可能被截斷的{len(overflow_rows_up)}檔）"):
                            for _, r in overflow_rows_up.iterrows():
                                st.markdown(f"**{r['股票代號']} {r['股票名稱']}**（共{len(r['進場序列'])}支ETF）")
                                for entry in r["進場序列"]:
                                    st.markdown(f"- {entry}")
            with tab2:
                if margin_df_alert.empty:
                    st.caption("今日無符合標的")
                else:
                    cols = [c for c in ["排名","股票代號","股票名稱","融資訊號","券資比%"] if c in margin_df_alert.columns]
                    st.dataframe(margin_df_alert[cols].reset_index(drop=True), use_container_width=True, hide_index=True)
            with tab3:
                if conflict_df_alert.empty:
                    st.caption("今日無變化（提醒：至少需累積2天歷史資料才會有比對結果）")
                else:
                    st.dataframe(conflict_df_alert.reset_index(drop=True), use_container_width=True, hide_index=True)
            with tab4:
                if resonance_df_alert.empty:
                    st.caption("今日無變化（提醒：至少需累積2天「回測記錄」資料才會有比對結果）")
                else:
                    st.dataframe(resonance_df_alert.reset_index(drop=True), use_container_width=True, hide_index=True)
            with tab5:
                if gap_df_alert.empty:
                    st.caption("今日無符合標的")
                else:
                    st.caption(
                        "這幾檔今天才第一次被追蹤中ETF買進，但我們的新聞關鍵字系統目前完全"
                        "沒有收錄——可能是還沒被發現的新題材（例如2026-12-23的「資安」案例），"
                        "建議手動查證當下有沒有相關新聞，再決定要不要把關鍵字補進"
                        "news_fetcher.py::STOCK_KEYWORD_MAP。「持有ETF數」「進場序列」如果"
                        "顯示不只1支、且「近60天新增ETF數」也不只1，代表短期內有多位基金"
                        "經理人先後買進同一檔股票，值得特別注意（這也是同一檔股票可能連續"
                        "好幾天出現在這份名單的原因——每多一支ETF跟進就會再觸發一次，不是"
                        "重複/bug）。進場序列裡標示「⚠️超過200天」的ETF，代表它的進場日期是"
                        "回溯範圍（200天）的下限值、實際可能更早持有，不要把這支算進「近期"
                        "集中」的判斷。"
                    )
                    # 2026-12-24新增，12-24再修正：「持有ETF數」從multi_df合併（跟tab1
                    # 同樣的決策說明——這是既有欄位，不重算），「進場序列」「近60天新增
                    # ETF數」從「個股ETF進場彙總」合併
                    gap_df_display = gap_df_alert
                    if "持有ETF數" in multi_df.columns:
                        gap_df_display = gap_df_display.merge(
                            multi_df[["股票代號", "持有ETF數"]], on="股票代號", how="left",
                        )
                    if not entry_summary_df.empty and "股票代號" in entry_summary_df.columns:
                        gap_df_display = gap_df_display.merge(
                            entry_summary_df[["股票代號", "進場序列", "近60天新增ETF數"]],
                            on="股票代號", how="left",
                        )
                    # 2026-12-25新增：同tab1的決策說明——「進場序列」改成list欄位，
                    # 搭配ListColumn顯示，避免ETF數量多時整串文字被截斷看不到
                    if "進場序列" in gap_df_display.columns:
                        gap_df_display["進場序列"] = gap_df_display["進場序列"].fillna("").apply(
                            lambda s: s.split("、") if s else []
                        )
                    cols = [c for c in ["排名","股票代號","股票名稱","主要狀態",
                                         "新增ETF數","總變動張數",
                                         "持有ETF數","進場序列","近60天新增ETF數"] if c in gap_df_display.columns]
                    st.dataframe(
                        gap_df_display[cols].reset_index(drop=True), use_container_width=True, hide_index=True,
                        column_config={
                            "進場序列": st.column_config.ListColumn("進場序列", width="large"),
                        },
                    )
                    # 2026-12-25新增：同tab1的決策說明——表格本身無法自動換行/依內容
                    # 調整列高，ETF數多的股票還是會被截斷，另外補一個純文字明細區塊
                    overflow_rows_gap = gap_df_display[
                        gap_df_display["進場序列"].apply(lambda x: isinstance(x, list) and len(x) > 3)
                    ] if "進場序列" in gap_df_display.columns else pd.DataFrame()
                    if not overflow_rows_gap.empty:
                        with st.expander(f"📋 進場時間點完整明細（ETF數較多、表格裡可能被截斷的{len(overflow_rows_gap)}檔）"):
                            for _, r in overflow_rows_gap.iterrows():
                                st.markdown(f"**{r['股票代號']} {r['股票名稱']}**（共{len(r['進場序列'])}支ETF）")
                                for entry in r["進場序列"]:
                                    st.markdown(f"- {entry}")

        # 🎯 值得截圖看券商分點（2026-09-16新增，2026-12-23納入第5種「新進場缺口」）：
        # 把上面五種訊號打包成「今天的截圖待辦清單」，回答使用者「什麼時候該去找券商
        # 分點」——純粹整理既有訊號，不是新的判斷邏輯，見
        # alert_signals.py::build_screenshot_worthy_list()的決策說明
        screenshot_df = alert_signals.build_screenshot_worthy_list(alert_summary)
        if not screenshot_df.empty:
            with st.container(border=True):
                st.markdown(f"#### 🎯 值得截圖看券商分點（{len(screenshot_df)} 檔）")
                st.caption(
                    "以上五種訊號今天至少命中一種的股票——不是叫你一定要買，是提醒你"
                    "「這幾檔剛好有變化，如果方便的話去手動截圖看看券商分點，交叉驗證"
                    "會比較有時間點意義」，訊號數不代表分數，只代表命中幾種既有指標。"
                )
                for _, r in screenshot_df.iterrows():
                    _s_code, _s_name = str(r.get("股票代號", "")), r.get("股票名稱", "")
                    col_a, col_b = st.columns([5, 1])
                    with col_a:
                        st.markdown(f"**{_s_code} {_s_name}** — {r.get('觸發訊號','')}")
                    with col_b:
                        if st.button("📸 去截圖分析", key=f"jump_bb_{_s_code}"):
                            st.session_state["bb_stock_code"] = _s_code
                            st.session_state["bb_stock_name"] = _s_name
                            st.session_state.selected_page = "手動籌碼分析"
                            st.rerun()
    except Exception as e:
        st.caption(f"⚠️ 訊號提醒載入失敗（不影響下方名單）: {e}")

    # 📸 你上傳過的券商分點分析（2026-09-16新增）：跟上面「🔔今日訊號提醒」同樣是
    # 純資料交集比對——只篩出「今天名單裡」+「你曾經上傳過分析」的交集，不會反過來
    # 影響上面已經算好的綜合評分/排序，純粹是「這幾檔剛好你也手動分析過，一起參考」。
    # 刻意獨立一個try/except，跟上面的訊號提醒互不依賴，其中一個失敗不影響另一個。
    try:
        from broker_branch_analyzer import get_latest_analysis_by_stock, build_entry_exit_checklist

        ss_bb = get_spreadsheet()
        bb_recent = get_latest_analysis_by_stock(ss_bb, multi_df["股票代號"].astype(str).tolist())
        if not bb_recent.empty:
            with st.container(border=True):
                st.markdown(f"#### 📸 你上傳過的籌碼分析（{len(bb_recent)} 檔，僅顯示最近7天內上傳的）")
                st.caption(
                    "這是你自己截圖上傳的手動分析，不是自動涵蓋全部名單，僅供交叉參考。"
                    "下方「進出場條件」是把這檔股票現有的技術面欄位整理成條件清單——"
                    "純資料比對，不是AI預測，只呈現目前條件夠不夠，時間點由你自己判斷"
                )
                for _, r in bb_recent.iterrows():
                    _code = r.get("股票代號", "")
                    with st.expander(f"{_code} {r.get('股票名稱','')}（{r.get('日期','')}上傳）"):
                        st.markdown(r.get("AI分析", ""))

                        # 🎯 進出場條件checklist（2026-09-16新增）：純資料比對，不呼叫AI，
                        # 跟上面AI截圖判讀的分點動向並列顯示，不合成新的AI推論——見
                        # broker_branch_analyzer.py::build_entry_exit_checklist()的決策說明
                        _match = multi_df[multi_df["股票代號"].astype(str) == str(_code)]
                        if not _match.empty:
                            _checklist = build_entry_exit_checklist(_match.iloc[0].to_dict())
                            st.markdown("---")
                            st.markdown(
                                f"**🎯 進出場條件（{_checklist['met_count']}/{_checklist['total_count']} 項成立）**"
                            )
                            _status_icon = {"met": "✅", "unmet": "❌", "unknown": "➖"}
                            for _item in _checklist["items"]:
                                st.caption(
                                    f"{_status_icon.get(_item['status'], '➖')} "
                                    f"{_item['label']}：{_item['detail']}"
                                )
    except Exception as e:
        st.caption(f"⚠️ 券商分點分析載入失敗（不影響上方名單）: {e}")

    st.divider()

    # 篩選
    col1, col2 = st.columns(2)
    with col1:
        min_score = st.slider("最低綜合評分（滿分11）", 0.0, 11.0, 5.0, 0.5)
        min_inst = st.slider("最少買超法人數", 0, 3, 1)

    filtered = multi_df.copy()
    if "綜合評分" in filtered.columns:
        filtered = filtered[pd.to_numeric(filtered["綜合評分"],errors="coerce").fillna(0) >= min_score]
    if "買超法人數" in filtered.columns:
        filtered = filtered[pd.to_numeric(filtered["買超法人數"],errors="coerce").fillna(0) >= min_inst]

    display_cols = ["排名","股票代號","股票名稱","持有ETF數","買超法人數",
                    "法人訊號","綜合評分","多方驗證","年增率%","營收訊號","三大合計",
                    "買超轉換率%","法人換手強度%","融資訊號","券資比%","籌碼矛盾",
                    "KD訊號","MACD訊號","背離警示","量能訊號","支撐價","壓力價","價格位置","K線型態",
                    "距離60日低點漲幅%","低點回溯提示",
                    "首次上榜日期","本波累積上榜天數","上榜資料不足提示",
                    "技術面共振","ATR%","收盤價","漲跌幅%"]
    avail = [c for c in display_cols if c in filtered.columns]

    st.dataframe(
        filtered[avail].reset_index(drop=True),
        use_container_width=True, height=520, hide_index=True,
        column_config={
            "排名":       st.column_config.Column("排名", pinned=True),
            "股票代號":   st.column_config.TextColumn("股票代號", pinned=True),
            "股票名稱":   st.column_config.TextColumn("股票名稱", pinned=True),
            "持有ETF數":  st.column_config.ProgressColumn("ETF持有", min_value=0, max_value=34, format="%d"),
            "買超法人數": st.column_config.ProgressColumn("買超法人", min_value=0, max_value=3, format="%d"),
            "綜合評分":   st.column_config.NumberColumn("綜合評分", format="%.1f ⭐"),
            "三大合計":   st.column_config.NumberColumn("法人合計(張)", format="%.0f"),
            "收盤價":     st.column_config.NumberColumn("收盤價", format="%.1f"),
            "漲跌幅%":    st.column_config.NumberColumn("漲跌幅%", format="%.2f%%"),
            "年增率%":    st.column_config.NumberColumn("月營收年增率", format="%.1f%%"),
            "買超轉換率%": st.column_config.NumberColumn("買超轉換率%", format="%.1f%%"),
            "法人換手強度%": st.column_config.NumberColumn("法人換手強度%", format="%.1f%%"),
            "券資比%":    st.column_config.NumberColumn("券資比%", format="%.2f%%"),
            "ATR%":       st.column_config.NumberColumn("ATR%", format="%.2f%%"),
        }
    )
    # 綜合評分散點圖
    if "綜合評分" in filtered.columns and "持有ETF數" in filtered.columns:
        plot_df = filtered[filtered["綜合評分"].notna() & filtered["持有ETF數"].notna()].copy()
        if not plot_df.empty:
            st.subheader("綜合評分分布")
            fig = px.scatter(
                plot_df,
                x="持有ETF數", y="綜合評分",
                color="法人訊號" if "法人訊號" in plot_df.columns else None,
                text="股票名稱" if "股票名稱" in plot_df.columns else None,
                size_max=20,
                labels={"持有ETF數":"ETF持有數","綜合評分":"綜合評分"},
            )
            fig.update_traces(textposition="top center", textfont_size=10)
            fig.add_hline(y=7, line_dash="dot", line_color="#1D9E75", opacity=0.7,
                          annotation_text="評分7分門檻")
            fig.update_layout(height=400, plot_bgcolor="rgba(0,0,0,0)",
                              paper_bgcolor="rgba(0,0,0,0)")
            st.plotly_chart(fig, use_container_width=True)


# ══════════════════════════════════════════════════════════════
# 頁面：三大法人
# ══════════════════════════════════════════════════════════════
elif page == "三大法人":
    st.title("🏦 三大法人買賣超")
    st.caption("外資 + 投信 + 自營商 每日買賣超彙整")

    inst_df = load_sheet(SHEET_INST)

    if inst_df.empty:
        st.warning("尚無三大法人資料（每日 16:30 後更新）")
        st.stop()

    inst_df = enrich_with_name(inst_df)
    num_cols(inst_df, ["外資買賣超","投信買賣超","自營買賣超","三大合計","買超法人數"])

    # 摘要
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("三大齊買", f"{(inst_df.get('買超法人數',pd.Series())==3).sum()} 檔")
    c2.metric("外資買超", f"{(inst_df.get('外資買賣超',pd.Series())>0).sum()} 檔")
    c3.metric("投信買超", f"{(inst_df.get('投信買賣超',pd.Series())>0).sum()} 檔")
    c4.metric("自營買超", f"{(inst_df.get('自營買賣超',pd.Series())>0).sum()} 檔")

    st.divider()

    # 2026-09-04：加入「⚠️ 法人方向分歧」選項（institutional_fetcher.py的signal_label()
    # 修正後新增的標籤，用於n>=2但三大合計淨額仍是負的情境），不加進來的話這類股票會從
    # 篩選清單裡「整個消失不見」，使用者完全看不到，不只是預設沒被勾選而已。
    signal_filter = st.multiselect("篩選法人訊號",
        ["🔥 三大齊買","⚡ 外資+投信","⚡ 外資主導","⚡ 雙向買超","🌱 投信單買","🌱 外資單買",
         "⚠️ 法人方向分歧（多類買超但合計仍賣超）"],
        default=["🔥 三大齊買","⚡ 外資+投信","⚡ 外資主導"])

    filtered = inst_df.copy()
    if signal_filter and "法人訊號" in filtered.columns:
        filtered = filtered[filtered["法人訊號"].isin(signal_filter)]

    display_cols = ["排名","股票代號","股票名稱","外資買賣超","投信買賣超","自營買賣超","三大合計","買超法人數","法人訊號"]
    avail = [c for c in display_cols if c in filtered.columns]
    st.dataframe(filtered[avail].reset_index(drop=True),
                 use_container_width=True, height=500, hide_index=True,
                 column_config={
                     "外資買賣超": st.column_config.NumberColumn("外資(張)", format="%.0f"),
                     "投信買賣超": st.column_config.NumberColumn("投信(張)", format="%.0f"),
                     "自營買賣超": st.column_config.NumberColumn("自營(張)", format="%.0f"),
                     "三大合計":   st.column_config.NumberColumn("合計(張)", format="%.0f"),
                 })

    # 資金流向長條圖
    if "三大合計" in filtered.columns and not filtered.empty:
        st.subheader("三大法人資金流向")
        top = pd.concat([
            filtered.nlargest(10,"三大合計"),
            filtered.nsmallest(5,"三大合計")
        ]).drop_duplicates()
        top["標籤"] = top["股票代號"].astype(str)
        fig = px.bar(top.sort_values("三大合計"), x="三大合計", y="標籤",
            orientation="h", color="三大合計",
            color_continuous_scale=["#E24B4A","#CCCCCC","#1D9E75"],
            labels={"三大合計":"三大法人合計(張)","標籤":""})
        fig.add_vline(x=0, line_dash="dot", line_color="gray")
        fig.update_layout(height=400, showlegend=False,
            plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)")
        st.plotly_chart(fig, use_container_width=True)


# ══════════════════════════════════════════════════════════════
# 頁面 0：今日訊號
# ══════════════════════════════════════════════════════════════
elif page == "今日訊號":
    st.title("⚡ 今日訊號")
    st.caption("今日 vs 昨日持股變化 — 加碼/減碼/新增/清倉")

    diff_df = load_sheet(SHEET_DIFF)

    if diff_df.empty:
        st.warning("尚無差異比對資料，需要兩天資料才能產出（明天15:30後自動更新）")
        st.info("💡 今日是系統第一天執行，明天盤後即可看到今日vs昨日的完整比對")
        st.stop()

    num_cols(diff_df, ["加碼ETF數","減碼ETF數","新增ETF數","清倉ETF數","總變動張數","ETF力道%",
                        "連續加碼天數","平均權重變動%","總資金動向","收盤價"])

    # 摘要
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("🔺 加碼", f"{diff_df.get('主要狀態', pd.Series()).str.contains('加碼').sum()} 檔")
    c2.metric("🆕 新增", f"{diff_df.get('主要狀態', pd.Series()).str.contains('新增').sum()} 檔")
    c3.metric("🔻 減碼", f"{diff_df.get('主要狀態', pd.Series()).str.contains('減碼').sum()} 檔")
    c4.metric("🗑️ 清倉", f"{diff_df.get('主要狀態', pd.Series()).str.contains('清倉').sum()} 檔")

    st.divider()

    # 篩選器
    status_filter = st.multiselect(
        "篩選狀態",
        ["🔺 加碼", "🆕 新增", "🔻 減碼", "🗑️ 清倉", "🔀 混合"],
        default=["🔺 加碼", "🆕 新增"],
    )

    filtered = diff_df.copy()
    if status_filter and "主要狀態" in filtered.columns:
        filtered = filtered[filtered["主要狀態"].isin(status_filter)]

    # 主表格
    display_cols = ["排名","股票代號","股票名稱","主要狀態",
                "加碼ETF數","減碼ETF數","新增ETF數","清倉ETF數",
                "總變動張數","ETF力道%","連續加碼天數","平均權重變動%","總資金動向","收盤價"]
    available = [c for c in display_cols if c in filtered.columns]

    st.dataframe(
        filtered[available].reset_index(drop=True),
        use_container_width=True,
        height=500,
        hide_index=True,
        column_config={
            "總變動張數":    st.column_config.NumberColumn("淨變動張數(張)", format="%.1f"),
            "ETF力道%":     st.column_config.NumberColumn("ETF力道%", format="%.2f%%"),
            "連續加碼天數":  st.column_config.NumberColumn("連續加碼天數", format="%d 天"),
            "平均權重變動%": st.column_config.NumberColumn("權重變動%", format="%.2f%%"),
            "總資金動向":   st.column_config.NumberColumn("淨資金動向(千萬)", format="%.2f"),
            "收盤價":       st.column_config.NumberColumn("收盤價", format="%.1f"),
            "加碼ETF數":    st.column_config.NumberColumn("加碼ETF", format="%d"),
            "減碼ETF數":    st.column_config.NumberColumn("減碼ETF", format="%d"),
        }
    )

    # 資金動向長條圖
    if "總資金動向" in filtered.columns and "股票名稱" in filtered.columns:
        st.subheader("淨資金動向排行")
        flow = filtered[filtered["總資金動向"].notna()].copy()
        flow["標籤"] = flow["股票代號"].astype(str) + " " + flow["股票名稱"].astype(str)
        flow["顏色"] = flow["總資金動向"].apply(lambda x: "#1D9E75" if x > 0 else "#E24B4A")

        top_flow = pd.concat([
            flow.nlargest(10, "總資金動向"),
            flow.nsmallest(10, "總資金動向")
        ]).drop_duplicates()

        fig = px.bar(
            top_flow.sort_values("總資金動向"),
            x="總資金動向", y="標籤",
            orientation="h",
            color="總資金動向",
            color_continuous_scale=["#E24B4A", "#CCCCCC", "#1D9E75"],
            labels={"總資金動向": "淨資金動向(千萬)", "標籤": ""},
        )
        fig.add_vline(x=0, line_dash="dot", line_color="gray")
        fig.update_layout(
            height=500,
            showlegend=False,
            plot_bgcolor="rgba(0,0,0,0)",
            paper_bgcolor="rgba(0,0,0,0)",
            margin=dict(l=150, r=20, t=20, b=40),
        )
        st.plotly_chart(fig, use_container_width=True)

    # 依產業彙總（2026-11-17新增，「主動式ETF資金輪動」功能第一階段）
    sector_flow_df = load_sheet(SHEET_SECTOR_FLOW)
    if not sector_flow_df.empty:
        st.divider()
        st.subheader("🏭 依產業彙總（主動式ETF持股變動）")
        st.caption("資料來源：追蹤中主動式ETF實際持股加碼/減碼，依官方產業分類彙總——"
                   "真實持股變動，但涵蓋範圍限於目前追蹤ETF有持有的股票；"
                   "「淨資金動向」「淨變動張數」已扣抵同股跨ETF、同產業跨股票的反向變動，"
                   "是淨額，不是雙向成交總量")

        num_cols(sector_flow_df, ["加碼ETF數合計","減碼ETF數合計","淨訊號","總變動張數","總資金動向","涉及股票數"])

        sort_col = "總資金動向" if "總資金動向" in sector_flow_df.columns else "淨訊號"
        chart_df = sector_flow_df[sector_flow_df[sort_col].notna()].copy()

        fig_sector = px.bar(
            chart_df.sort_values(sort_col),
            x=sort_col, y="產業類別",
            orientation="h",
            color=sort_col,
            color_continuous_scale=["#E24B4A", "#CCCCCC", "#1D9E75"],
            labels={sort_col: "淨資金動向(千萬)" if sort_col == "總資金動向" else "淨訊號", "產業類別": ""},
        )
        fig_sector.add_vline(x=0, line_dash="dot", line_color="gray")
        fig_sector.update_layout(
            height=max(300, 30 * len(chart_df)),
            showlegend=False,
            plot_bgcolor="rgba(0,0,0,0)",
            paper_bgcolor="rgba(0,0,0,0)",
            margin=dict(l=150, r=20, t=20, b=40),
        )
        st.plotly_chart(fig_sector, use_container_width=True)

        display_cols = ["排名","產業類別","加碼ETF數合計","減碼ETF數合計","淨訊號","總變動張數","總資金動向","涉及股票數"]
        avail_cols = [c for c in display_cols if c in sector_flow_df.columns]
        st.dataframe(
            sector_flow_df[avail_cols].reset_index(drop=True),
            use_container_width=True, hide_index=True,
            column_config={
                "總資金動向": st.column_config.NumberColumn("淨資金動向(千萬)", format="%.2f"),
                "總變動張數": st.column_config.NumberColumn("淨變動張數(張)", format="%.1f"),
            }
        )

# ══════════════════════════════════════════════════════════════
# 頁面：題材趨勢
# ══════════════════════════════════════════════════════════════
elif page == "題材趨勢":
    st.title("📰 題材趨勢")
    st.caption("關鍵字生命週期追蹤 — 萌芽 / 成長 / 爆發 / 衰退")

    trend_df  = load_sheet(SHEET_TREND)
    news_hist = load_sheet("新聞歷史庫")

    if trend_df.empty:
        st.warning("尚無題材趨勢資料，等待今日 15:30 自動執行後產出")
        st.stop()

    num_cols(trend_df, ["今日篇數","近3日均","近7日均","成長率%","峰值篇數","累計篇數"])

    # ── 從新聞歷史庫建立時序資料 ──────────────────────────────
    timeseries_data = {}
    if not news_hist.empty and "抓取日期" in news_hist.columns and "命中關鍵字" in news_hist.columns:
        rows = []
        for _, r in news_hist.iterrows():
            date = str(r["抓取日期"]).strip()
            kws  = [k.strip() for k in str(r["命中關鍵字"]).split(",") if k.strip()]
            for kw in kws:
                rows.append({"日期": date, "關鍵字": kw})

        if rows:
            df_kw = pd.DataFrame(rows)
            df_kw["日期"] = pd.to_datetime(df_kw["日期"], format="%Y%m%d", errors="coerce")
            df_kw = df_kw.dropna(subset=["日期"])

            pivot = df_kw.groupby(["日期","關鍵字"]).size().unstack(fill_value=0)
            all_dates = pd.date_range(pivot.index.min(), pivot.index.max(), freq="D")
            pivot = pivot.reindex(all_dates, fill_value=0)

            for kw in pivot.columns:
                timeseries_data[kw] = pivot[kw]

    has_timeseries = len(timeseries_data) > 0

    # ── 摘要 ──────────────────────────────────────────────────
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("🔥 爆發中", f"{trend_df['階段'].str.contains('爆發',na=False).sum()} 個")
    c2.metric("⚡ 成長中", f"{trend_df['階段'].str.contains('成長',na=False).sum()} 個")
    c3.metric("🌱 萌芽中", f"{trend_df['階段'].str.contains('萌芽',na=False).sum()} 個")
    c4.metric("📉 衰退中", f"{trend_df['階段'].str.contains('衰退',na=False).sum()} 個")

    if has_timeseries:
        days = len(list(timeseries_data.values())[0])
        st.caption(f"📅 資料累積：{days} 天（7天後趨勢更準確）")
    else:
        st.info("💡 今日為第 1 天，明天 15:30 後折線圖將開始顯示趨勢")

    st.divider()

    # ── 圖一：氣泡圖 ──────────────────────────────────────────
    st.subheader("① 熱度氣泡圖 — 全局一覽")
    st.caption("X軸=今日篇數  Y軸=成長率%  氣泡大小=峰值篇數")

    bubble_df = trend_df[pd.to_numeric(trend_df["今日篇數"], errors="coerce").fillna(0) > 0].copy()
    if bubble_df.empty:
        bubble_df = trend_df.copy()

    stage_colors = {"🔥 爆發":"#E24B4A","⚡ 成長":"#FF8C00","🌱 萌芽":"#1D9E75","📉 衰退":"#888780","💤 沉寂":"#CCCCCC"}
    num_cols(bubble_df, ["今日篇數","成長率%","峰值篇數"])
    bubble_df["峰值篇數"] = bubble_df["峰值篇數"].fillna(1).clip(lower=1)

    fig_bubble = px.scatter(
        bubble_df, x="今日篇數", y="成長率%",
        size="峰值篇數", color="階段", text="關鍵字",
        color_discrete_map={k:v for k,v in stage_colors.items()},
        size_max=60,
        labels={"今日篇數":"今日篇數","成長率%":"7日成長率%"},
    )
    fig_bubble.update_traces(textposition="top center", textfont_size=11)
    fig_bubble.add_hline(y=0, line_dash="dot", line_color="gray", opacity=0.5)
    fig_bubble.update_layout(height=440, plot_bgcolor="rgba(0,0,0,0)",
                              paper_bgcolor="rgba(0,0,0,0)", hovermode="closest")
    st.plotly_chart(fig_bubble, use_container_width=True)

    st.divider()

    # ── 圖二：時序折線圖 ──────────────────────────────────────
    st.subheader("② 關鍵字時序折線圖")

    if has_timeseries:
        all_keywords = list(timeseries_data.keys())
        priority_kws = ["CoWoS","AI伺服器","NVIDIA","Fed","液冷散熱","HBM","台幣匯率"]
        default_kws  = [k for k in priority_kws if k in all_keywords][:4]
        if not default_kws:
            default_kws = all_keywords[:4]

        selected_kws = st.multiselect(
            "選擇追蹤的關鍵字（最多5個）",
            all_keywords, default=default_kws, max_selections=5,
        )

        if selected_kws:
            ts_frames = []
            for kw in selected_kws:
                if kw in timeseries_data:
                    for date, val in timeseries_data[kw].items():
                        ts_frames.append({"日期": date, "關鍵字": kw, "篇數": int(val)})
            if ts_frames:
                ts_df = pd.DataFrame(ts_frames)
                fig_line = px.line(ts_df, x="日期", y="篇數", color="關鍵字",
                    markers=True,
                    color_discrete_sequence=["#E24B4A","#FF8C00","#1D9E75","#185FA5","#534AB7"],
                    labels={"篇數":"新聞篇數","日期":""})
                fig_line.update_layout(height=360, plot_bgcolor="rgba(0,0,0,0)",
                    paper_bgcolor="rgba(0,0,0,0)", hovermode="x unified",
                    legend=dict(orientation="h", yanchor="bottom", y=1.02))
                st.plotly_chart(fig_line, use_container_width=True)
    else:
        st.info("📈 折線圖將於明天 15:30 後開始顯示（需要 2 天以上資料）")

    st.divider()

    # ── 圖三：Exploding Topics 風格表格 ───────────────────────
    st.subheader("③ 題材生命週期表")

    stage_filter = st.multiselect("篩選階段",
        ["🔥 爆發","⚡ 成長","🌱 萌芽","📉 衰退"],
        default=["🔥 爆發","⚡ 成長","🌱 萌芽"])
    filtered = trend_df.copy()
    if stage_filter:
        filtered = filtered[filtered["階段"].apply(
            lambda s: any(f in str(s) for f in stage_filter))]

    def make_sparkline(kw):
        if kw not in timeseries_data:
            return '<span style="color:#ccc;font-size:11px">（累積中）</span>'
        vals = timeseries_data[kw].values[-7:]
        if len(vals) == 0 or max(vals) == 0:
            return '<span style="color:#ccc;font-size:11px">（無資料）</span>'
        max_v = max(vals)
        bars = []
        for v in vals:
            h = max(2, int(v/max_v*28))
            c = "#E24B4A" if v>=max_v*0.8 else "#FF8C00" if v>=max_v*0.4 else "#C8E6C9"
            bars.append(f'<span style="display:inline-block;width:7px;height:{h}px;background:{c};margin:0 1px;border-radius:2px;vertical-align:bottom"></span>')
        return "".join(bars)

    scm = {"爆發":"#E24B4A","成長":"#FF8C00","萌芽":"#1D9E75","衰退":"#888780"}

    st.markdown("""<div style="display:flex;padding:4px 14px;font-size:11px;color:#999;font-weight:600">
        <div style="width:120px">關鍵字</div>
        <div style="width:100px">7日趨勢</div>
        <div style="width:110px">階段</div>
        <div style="width:80px">成長率</div>
        <div>今日篇數</div>
    </div>""", unsafe_allow_html=True)

    for _, row in filtered.head(20).iterrows():
        kw    = str(row.get("關鍵字",""))
        stage = str(row.get("階段",""))
        gr    = float(row.get("成長率%") or 0)
        today = int(float(row.get("今日篇數") or 0))
        spark = make_sparkline(kw)
        sc    = next((v for k,v in scm.items() if k in stage),"#888")
        gc    = "#E24B4A" if gr>0 else "#888780"
        gs    = "↑" if gr>0 else "↓"
        bg    = "#FFF8F8" if "爆發" in stage else "#FFFBF5" if "成長" in stage else "#F8FFF8" if "萌芽" in stage else "#FAFAFA"

        st.markdown(f"""<div style="display:flex;align-items:center;padding:8px 14px;margin:3px 0;
            border-radius:8px;border:0.5px solid #eee;background:{bg};">
            <div style="width:120px;font-weight:600;font-size:14px">{kw}</div>
            <div style="width:100px;display:flex;align-items:flex-end;height:32px">{spark}</div>
            <div style="width:110px;font-size:12px;color:{sc};font-weight:600">{stage}</div>
            <div style="width:80px;font-size:13px;color:{gc};font-weight:500">{gs}{abs(gr):.0f}%</div>
            <div style="font-size:12px;color:#666">📰 {today} 篇</div>
        </div>""", unsafe_allow_html=True)
# ══════════════════════════════════════════════════════════════
# 頁面：新聞×籌碼交叉
# ══════════════════════════════════════════════════════════════
elif page == "新聞×籌碼交叉":
    st.title("新聞 × 籌碼 交叉驗證")
    st.caption("Claude AI 語意分析新聞 + ETF籌碼交叉 = 高機率標的")
    cross_df = load_sheet(SHEET_CROSS)
    if cross_df.empty:
        st.warning("尚無交叉驗證資料（每日 21:00 後更新）")
        st.stop()

    is_ai_version = "影響方向" in cross_df.columns

    if is_ai_version:
        st.success("✅ AI語意分析版本")
        pos = cross_df[cross_df["影響方向"] == "正面"] if "影響方向" in cross_df.columns else pd.DataFrame()
        neg = cross_df[cross_df["影響方向"] == "負面"] if "影響方向" in cross_df.columns else pd.DataFrame()
        high = cross_df[cross_df["影響程度"] == "高"] if "影響程度" in cross_df.columns else pd.DataFrame()
        c1, c2, c3 = st.columns(3)
        c1.metric("正面影響", f"{len(pos)} 筆")
        c2.metric("負面影響", f"{len(neg)} 筆")
        c3.metric("高度影響", f"{len(high)} 筆")
        st.divider()
        st.subheader("正面影響標的")
        if not pos.empty:
            avail = [c for c in ["股票代號","股票名稱","新聞摘要","影響程度","原因"] if c in pos.columns]
            st.dataframe(pos[avail].astype(str), use_container_width=True)
        st.subheader("負面影響標的（需注意）")
        if not neg.empty:
            avail = [c for c in ["股票代號","股票名稱","新聞摘要","影響程度","原因"] if c in neg.columns]
            st.dataframe(neg[avail].astype(str), use_container_width=True)
        else:
            st.info("今日無負面影響標的")
    else:
        st.info("💡 同時滿足「新聞題材發酵」+「多檔ETF持有」的個股")
        st.dataframe(cross_df.astype(str), use_container_width=True)

# 頁面：散戶情緒（Google Trends）
# ══════════════════════════════════════════════════════════════
elif page == "題材總覽":
    ss = get_spreadsheet()

    from topic_analyzer import build_master_theme_overview

    st.title("🗂️ 母題材總覽")
    st.caption("依已核准母題材彙整，把散落在各股票底下、語義重疊的細關鍵字收斂到題材層級")

    active_theme_df, dormant_theme_df = build_master_theme_overview(ss)
    if active_theme_df.empty and dormant_theme_df.empty:
        st.info("尚無已核准的母題材對應資料（需先在「母題材審核」核准新題材、在「關鍵字審核」核准關鍵字，且該關鍵字已配對母題材）")
    else:
        if not active_theme_df.empty:
            st.dataframe(active_theme_df, use_container_width=True, hide_index=True)
        else:
            st.caption("目前沒有活躍題材（可能全部題材都超過30天無新聞熱度）")

        if not dormant_theme_df.empty:
            with st.expander(f"😴 已沉寂題材（連續30天無新聞熱度，{len(dormant_theme_df)}個）"):
                st.caption("熱度回升時會自動移回上方主要清單，不需要手動處理")
                st.dataframe(dormant_theme_df, use_container_width=True, hide_index=True)

    st.markdown("---")

    st.caption("ETF布局題材 × 新聞熱度 × 散戶情緒反向指標")
    df = load_sheet("題材總覽")
    if df.empty:
        st.warning("尚無題材總覽資料（每日 21:00 後更新）")
    else:
        # 顯示 AI 洞察
        if len(df) > 0 and "AI分析" in str(df.iloc[0].values):
            st.info(str(df.iloc[0].values[0]).replace("AI分析：",""))
            df = df.iloc[1:].reset_index(drop=True)

        num_cols(df, ["今日篇數","近3日均","ETF布局數"])

        # ETF有布局的題材
        etf_df = df[pd.to_numeric(df.get("ETF布局數", 0), errors="coerce").fillna(0) != 0] if "ETF布局數" in df.columns else pd.DataFrame()
        if not etf_df.empty:
            st.subheader(f"ETF有布局的題材（{len(etf_df)} 個）")
            avail = [c for c in ["題材","階段","今日篇數","趨勢","散戶關注","進場訊號","ETF相關持股","ETF布局數"] if c in etf_df.columns]
            st.dataframe(
                etf_df[avail].reset_index(drop=True),
                use_container_width=True, hide_index=True,
                column_config={
                    "今日篇數":   st.column_config.NumberColumn("今日篇數", format="%.0f"),
                    "ETF布局數":  st.column_config.NumberColumn("ETF布局數", format="%.0f"),
                }
            )

            # 2026-10-13新增：逐題材展開「哪一檔ETF布局了哪一檔股票、布局多久」明細——
            # 題材總覽表只看得到「幾檔ETF有布局」，看不出是哪一檔ETF、布局哪檔股票多久，
            # 這裡從獨立的「題材ETF布局明細」分頁撈出來，依題材篩選後展開顯示
            detail_df = load_sheet("題材ETF布局明細")
            if not detail_df.empty and "題材" in detail_df.columns:
                num_cols(detail_df, ["布局天數"])
                st.caption("👇 展開看每個題材底下，哪一檔ETF布局了哪一檔股票、布局多久（依ETF分組，同ETF內布局天數大到小排序）")
                for _, trow in etf_df.iterrows():
                    theme_name = trow["題材"]
                    theme_detail = detail_df[detail_df["題材"] == theme_name]
                    if theme_detail.empty:
                        continue
                    with st.expander(f"📂 {theme_name}　布局明細（{len(theme_detail)} 組）"):
                        detail_cols = ["ETF代碼","ETF名稱","股票代號","股票名稱","布局天數","首次布局日期","備註"]
                        detail_avail = [c for c in detail_cols if c in theme_detail.columns]
                        st.dataframe(
                            theme_detail[detail_avail].reset_index(drop=True),
                            use_container_width=True, hide_index=True,
                            column_config={
                                "布局天數": st.column_config.NumberColumn("布局天數", format="%.0f 天"),
                            }
                        )
        st.divider()
        st.subheader("所有題材")
        avail = [c for c in ["題材","階段","今日篇數","近3日均","趨勢","散戶關注","進場訊號"] if c in df.columns]
        st.dataframe(
            df[avail].reset_index(drop=True),
            use_container_width=True, hide_index=True,
            column_config={
                "今日篇數": st.column_config.NumberColumn("今日篇數", format="%.0f"),
                "近3日均":  st.column_config.NumberColumn("近3日均", format="%.1f"),
            }
        )

elif page == "散戶情緒":
    st.title("📱 散戶情緒指標")
    st.caption("Google Trends 搜尋量 — 散戶關注度越低，越是法人布局期")

    retail_df = load_sheet(SHEET_RETAIL)
    pos_df    = load_sheet(SHEET_POS)

    if retail_df.empty:
        st.warning("尚無散戶情緒資料")
        st.stop()

    num_cols(retail_df, ["當前搜尋量","近3日均","近7日均","搜尋成長%","峰值","相對峰值%"])

    # 摘要（2026-09-16：散戶關注度改成5級分類後，這裡補上原本沒有的「退場」欄位；
    # 「🌱 萌芽」原本標題誤寫成「法人期」，跟下面「題材位置分析」的「🎯 法人期」是
    # 完全不同的兩件事，容易搞混，這裡一併修正標籤文字）
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("💤 最佳布局", f"{retail_df['散戶關注度'].str.contains('淡漠',na=False).sum()} 個")
    c2.metric("🌱 萌芽",     f"{retail_df['散戶關注度'].str.contains('萌芽',na=False).sum()} 個")
    c3.metric("⚡ 注意",     f"{retail_df['散戶關注度'].str.contains('追進',na=False).sum()} 個")
    c4.metric("🔥 危險",     f"{retail_df['散戶關注度'].str.contains('爆買',na=False).sum()} 個")
    c5.metric("📉 退場",     f"{retail_df['散戶關注度'].str.contains('退場',na=False).sum()} 個")

    st.divider()

    # 主表格
    display_cols = ["排名","主題","散戶關注度","進場訊號","當前搜尋量","搜尋成長%","相對峰值%"]
    avail = [c for c in display_cols if c in retail_df.columns]

    # 顏色標記（2026-09-16修正：這個函式原本定義了卻從沒被實際套用到任何表格上，
    # 是死碼——下面補上.style.map()實際套用，「進場訊號」欄位才會真的有顏色區分）
    def highlight_signal(val):
        if "最佳" in str(val) or "法人期" in str(val):
            return "background-color: #E8F5E9"
        elif "注意" in str(val) or "謹慎" in str(val):
            return "background-color: #FFF3E0"
        elif "危險" in str(val) or "爆買" in str(val):
            return "background-color: #FFEBEE"
        return ""

    styler = retail_df[avail].reset_index(drop=True)
    if "進場訊號" in avail:
        styler = styler.style.map(highlight_signal, subset=["進場訊號"])

    st.dataframe(
        styler,
        use_container_width=True, height=420, hide_index=True,
        column_config={
            "當前搜尋量":  st.column_config.ProgressColumn("搜尋量", min_value=0, max_value=100, format="%d"),
            "相對峰值%":   st.column_config.NumberColumn("相對峰值%", format="%.0f%%"),
            "搜尋成長%":   st.column_config.NumberColumn("搜尋成長%", format="%.1f%%"),
        }
    )

    # 散點圖：搜尋量 vs 進場訊號
    st.subheader("散戶關注度 vs 搜尋趨勢")
    if "搜尋成長%" in retail_df.columns and "當前搜尋量" in retail_df.columns:
        stage_colors = {
            "💤 散戶淡漠": "#1D9E75",
            "🌱 散戶萌芽": "#4CAF50",
            "⚡ 散戶追進": "#FF8C00",
            "🔥 散戶爆買": "#E24B4A",
            "📉 散戶退場": "#888780",
        }
        fig = px.scatter(
            retail_df, x="當前搜尋量", y="搜尋成長%",
            color="散戶關注度", text="主題",
            color_discrete_map=stage_colors,
            size_max=20,
            labels={"當前搜尋量":"Google搜尋量（0-100）","搜尋成長%":"7日搜尋成長%"},
        )
        fig.update_traces(textposition="top center", textfont_size=11)
        fig.add_vline(x=30, line_dash="dot", line_color="orange",
                      annotation_text="散戶開始注意", opacity=0.7)
        fig.add_vline(x=60, line_dash="dot", line_color="red",
                      annotation_text="散戶爆買警戒", opacity=0.7)
        fig.update_layout(height=400, plot_bgcolor="rgba(0,0,0,0)",
                          paper_bgcolor="rgba(0,0,0,0)")
        st.plotly_chart(fig, use_container_width=True)

    # 題材位置交叉表（2026-09-16修正：「題材位置」欄位原本從未被算出過，這裡永遠是空的
    # ——見trends_fetcher.py::cross_news_and_trends()這次補上的classify_topic_position()）
    if not pos_df.empty:
        st.subheader("📍 題材位置分析（新聞 × 搜尋）")
        st.caption("新聞熱但搜尋冷 = 法人期 = 最佳進場時機")
        pos_display = ["排名","主題","題材位置","新聞篇數","當前搜尋量"]
        pos_avail = [c for c in pos_display if c in pos_df.columns]
        if pos_avail:
            def highlight_position(val):
                if "法人期" in str(val):
                    return "background-color: #E8F5E9"
                elif "過熱" in str(val):
                    return "background-color: #FFEBEE"
                elif "退燒" in str(val):
                    return "background-color: #FFF3E0"
                return ""

            pos_styler = pos_df[pos_avail].reset_index(drop=True)
            if "題材位置" in pos_avail:
                pos_styler = pos_styler.style.map(highlight_position, subset=["題材位置"])

            st.dataframe(pos_styler, use_container_width=True, height=350, hide_index=True)
        else:
            st.caption("尚無可顯示欄位（等待下次21:00新聞job更新）")


# ══════════════════════════════════════════════════════════════
# 頁面 1：今日聰明錢名單
# ══════════════════════════════════════════════════════════════
elif page == "聰明錢名單":
    st.title("🎯 今日聰明錢名單")
    st.caption("被最多主動式ETF同時持有的股票 = 專業法人高度共識標的")

    df = load_sheet(SHEET_SMART)
    if df.empty:
        st.warning("尚無資料，請確認 Cloud Run Job 已執行")
        st.stop()

    # 數字轉換
    num_cols(df, ["持有ETF數", "平均權重%", "排名", "收盤價", "漲跌幅%", "MA5", "MA10", "MA20", "連續站上月線天數", "量能比", "持股市值(千萬)"])

    # 篩選
    col1, col2 = st.columns([1, 3])
    with col1:
        min_etf = st.slider("最少被幾檔ETF持有", 1, 20, 3)
    filtered = df[df["持有ETF數"] >= min_etf].copy() if "持有ETF數" in df.columns else df

    # 摘要指標
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("符合標的", f"{len(filtered)} 檔")
    if "持有ETF數" in filtered.columns:
        c2.metric("超高集中 (≥10檔)", f"{(filtered['持有ETF數'] >= 10).sum()} 檔")
        c3.metric("高度共識 (≥5檔)",  f"{(filtered['持有ETF數'] >= 5).sum()} 檔")
        c4.metric("多方認同 (≥3檔)",  f"{(filtered['持有ETF數'] >= 3).sum()} 檔")

    # 加漲跌幅顏色欄
    if "漲跌幅%" in filtered.columns:
        filtered["漲跌"] = filtered["漲跌幅%"].apply(format_change)

    # 除權息/股票分割提示（2026-09-03新增）：漲跌幅%被price_fetcher.py刻意留空時，
    # 「技術指標狀態」欄位會註記原因（見price_fetcher.py的ABNORMAL_CHANGE_PCT_THRESHOLD），
    # 這裡额外用一個提示區塊把受影響的股票明講出來，避免使用者誤以為是資料抓取出錯或忽略不看
    if "技術指標狀態" in filtered.columns:
        split_flagged = filtered[filtered["技術指標狀態"].astype(str).str.contains("除權息", na=False)]
        if not split_flagged.empty:
            names = "、".join(
                f"{r.get('股票代號','')} {r.get('股票名稱','')}"
                for _, r in split_flagged.iterrows()
            )
            st.info(f"ℹ️ 以下股票今日疑似除權息／股票分割，漲跌%欄位已留空避免誤導（收盤價本身仍正確）：{names}")

    st.divider()

    # 主表格 — 含股價欄位
    display_cols = [
        "排名", "股票代號", "股票名稱",
        "持有ETF數", "平均權重%", "訊號",
        "收盤價", "漲跌", "站上MA20", "連續站上月線天數", "均線排列", "量能比", "持股市值(千萬)"
    ]
    available = [c for c in display_cols if c in filtered.columns]

    col_config = {
        "持有ETF數": st.column_config.ProgressColumn(
            "持有ETF數", min_value=0, max_value=34, format="%d 檔"
        ),
        "平均權重%":  st.column_config.NumberColumn("平均權重%",  format="%.2f%%"),
        "收盤價":     st.column_config.NumberColumn("收盤價",     format="%.1f"),
        "持股市值(千萬)": st.column_config.NumberColumn("持股市值(千萬)", format="%.2f"),
        "站上MA20":   st.column_config.CheckboxColumn("站上月線"),
        "連續站上月線天數": st.column_config.NumberColumn("連續站上天數", format="%d 天"),
        "量能比":     st.column_config.NumberColumn("量能比", format="%.2f"),
    }

    st.dataframe(
        filtered[available].reset_index(drop=True),
        use_container_width=True,
        height=520,
        hide_index=True,
        column_config=col_config,
    )

    # 漲跌幅 vs 持有ETF數 散點圖（若有股價）
    if "漲跌幅%" in filtered.columns and "收盤價" in filtered.columns:
        has_price = filtered[filtered["收盤價"].notna() & filtered["漲跌幅%"].notna()]
        if not has_price.empty:
            st.subheader("漲跌幅 vs 聰明錢集中度")
            fig_scatter = px.scatter(
                has_price,
                x="持有ETF數",
                y="漲跌幅%",
                size="平均權重%",
                color="漲跌幅%",
                color_continuous_scale=["#E24B4A", "#CCCCCC", "#1D9E75"],
                hover_data=["股票代號", "股票名稱", "收盤價"],
                labels={"持有ETF數": "ETF持有數", "漲跌幅%": "今日漲跌幅%"},
            )
            fig_scatter.add_hline(y=0, line_dash="dot", line_color="gray")
            fig_scatter.update_layout(
                height=380,
                plot_bgcolor="rgba(0,0,0,0)",
                paper_bgcolor="rgba(0,0,0,0)",
            )
            st.plotly_chart(fig_scatter, use_container_width=True)

    # Top 20 長條圖
    if "持有ETF數" in filtered.columns and "股票名稱" in filtered.columns:
        st.subheader("Top 20 聰明錢集中度")
        top20 = filtered.head(20).copy()
        top20["標籤"] = top20["股票代號"].astype(str) + " " + top20["股票名稱"].astype(str)
        fig = px.bar(
            top20, x="持有ETF數", y="標籤", orientation="h",
            color="持有ETF數",
            color_continuous_scale=["#FFF3CD", "#FF8C00", "#1D9E75"],
            labels={"持有ETF數": "持有該股的ETF數量", "標籤": ""},
        )
        fig.update_layout(
            height=520,
            yaxis={"categoryorder": "total ascending"},
            showlegend=False,
            plot_bgcolor="rgba(0,0,0,0)",
            paper_bgcolor="rgba(0,0,0,0)",
            margin=dict(l=150, r=20, t=20, b=40),
        )
        st.plotly_chart(fig, use_container_width=True)


# ══════════════════════════════════════════════════════════════
# 頁面 2：ETF 覆蓋分析
# ══════════════════════════════════════════════════════════════
elif page == "每日AI總結":
    st.title("每日 AI 投資報告")
    st.caption("由 Claude AI 整合 ETF籌碼、法人、基本面、題材、美股，產生專業投資分析")

    def render_report_in_chunks(full_report):
        """把報告依照 ## 或 ### 標題切割成多段，分次渲染避免單次內容過長造成截斷"""
        sections = re.split(r'(?=\n#{2,3} )', full_report)
        for i, section in enumerate(sections):
            if section.strip():
                try:
                    st.markdown(section, unsafe_allow_html=True)
                except Exception as e:
                    st.error(f"第{i}段渲染失敗: {e}")

    try:
        _vals = load_ai_report_raw()
        if len(_vals) < 2:
            st.warning("尚無 AI 報告（每日05:00台股開盤前更新）")
        else:
            _headers = _vals[0]
            _rows = pd.DataFrame(_vals[1:], columns=_headers)
            _latest = _rows.iloc[-1]
            _date = _latest.get("日期","")
            _time = _latest.get("更新時間","")
            _p1 = _latest.get("AI分析報告（上）", _latest.get("AI分析報告",""))
            _p2 = _latest.get("AI分析報告（下）","")
            _report = _p1 + _p2
            st.caption(f"📅 {_date} 更新：{_time}")
            if _report.strip():
                render_report_in_chunks(_report)
            else:
                st.warning("報告內容為空，請等待05:00更新")
            st.divider()
            if len(_rows) > 1:
                with st.expander("歷史報告"):
                    for _, _row in _rows.iloc[:-1].iloc[::-1].iterrows():
                        _rp1 = _row.get("AI分析報告（上）",_row.get("AI分析報告",""))
                        _rp2 = _row.get("AI分析報告（下）","")
                        st.caption(f"📅 {_row.get('日期','')} {_row.get('更新時間','')}")
                        render_report_in_chunks(_rp1 + _rp2)
                        st.divider()
    except Exception as _e:
        st.error(f"無法載入 AI 報告: {_e}")

elif page == "每週回顧":
    st.title("📅 每週回顧")
    st.caption("本週（這週五 vs 上週五）ETF持股淨變化彙總——純資料彙整，不呼叫AI，"
               "不含美股/總經（刻意範圍限制，詳見「每週回顧」功能說明）")

    def _load_weekly_review_raw(retries: int = 3):
        """讀取「每週回顧」分頁的原始資料——跟load_ai_report_raw()同樣理由，
        這張表的「週回顧內容」欄位是大塊文字，不套用load_sheet()的表頭偵測邏輯，
        直接假設第一列就是表頭，對應weekly_review.write_weekly_review_to_sheets()
        固定寫入的格式。"""
        import time as _time3
        last_err = None
        for attempt in range(retries + 1):
            try:
                _client = get_client()
                _sid = st.secrets.get("SPREADSHEET_ID", "") or os.environ.get("SPREADSHEET_ID", "")
                _ss = _client.open_by_key(_sid)
                _ws = _ss.worksheet("每週回顧")
                return _ws.get_all_values()
            except gspread.exceptions.WorksheetNotFound:
                return []
            except gspread.exceptions.APIError as e:
                last_err = e
                is_rate_limit = "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e) or "Quota exceeded" in str(e)
                if is_rate_limit and attempt < retries:
                    _time3.sleep(2 * (attempt + 1))
                    continue
                raise
        if last_err:
            raise last_err
        return []

    try:
        _wvals = _load_weekly_review_raw()
        if len(_wvals) < 2:
            st.warning("尚無每週回顧資料（每週六清晨自動產生，第一次上線後要等滿一週才有資料）")
        else:
            _wheaders = _wvals[0]
            _wrows = pd.DataFrame(_wvals[1:], columns=_wheaders)
            _wlatest = _wrows.iloc[-1]
            st.caption(
                f"📅 {_wlatest.get('上週比較基準日','')} → {_wlatest.get('本週最後交易日','')}"
                f"　產生時間：{_wlatest.get('產生時間','')}"
            )
            st.markdown(_wlatest.get("週回顧內容", ""))
            st.divider()
            if len(_wrows) > 1:
                with st.expander("歷史週回顧"):
                    for _, _wrow in _wrows.iloc[:-1].iloc[::-1].iterrows():
                        st.caption(
                            f"📅 {_wrow.get('上週比較基準日','')} → {_wrow.get('本週最後交易日','')}"
                            f"　產生時間：{_wrow.get('產生時間','')}"
                        )
                        st.markdown(_wrow.get("週回顧內容", ""))
                        st.divider()
    except Exception as _e:
        st.error(f"無法載入每週回顧: {_e}")

elif page == "ETF 覆蓋分析":
    st.title("📊 ETF 覆蓋分析")
    st.caption("哪些股票被最多主動式ETF同時納入持股")

    df = load_sheet(SHEET_SMART)
    if df.empty:
        st.warning("尚無資料")
        st.stop()

    num_cols(df, ["持有ETF數", "平均權重%"])

    col1, col2 = st.columns(2)
    with col1:
        st.subheader("持有ETF數分布")
        dist = df["持有ETF數"].value_counts().sort_index(ascending=False).head(15)
        fig1 = px.bar(
            x=dist.index, y=dist.values,
            labels={"x": "持有ETF數", "y": "股票數量"},
            color=dist.index,
            color_continuous_scale=["#E6F1FB", "#1D9E75"],
        )
        fig1.update_layout(showlegend=False, height=350,
                           plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)")
        st.plotly_chart(fig1, use_container_width=True)

    with col2:
        st.subheader("訊號分布")
        if "訊號" in df.columns:
            signal_counts = df["訊號"].value_counts()
            fig2 = px.pie(
                values=signal_counts.values, names=signal_counts.index,
                color_discrete_sequence=["#1D9E75", "#FF8C00", "#185FA5", "#888780"],
                hole=0.5,
            )
            fig2.update_layout(height=350, paper_bgcolor="rgba(0,0,0,0)")
            st.plotly_chart(fig2, use_container_width=True)

    # 站上月線統計（若有）
    if "站上MA20" in df.columns:
        st.subheader("站上月線統計")
        above = df["站上MA20"].astype(str).str.lower().isin(["true", "1", "是", "yes"]).sum()
        total_with_price = df["站上MA20"].astype(str).ne("").sum()
        ca, cb, cc = st.columns(3)
        ca.metric("站上月線", f"{above} 檔")
        cb.metric("月線以下", f"{total_with_price - above} 檔")
        cc.metric("比例", f"{above/total_with_price*100:.0f}%" if total_with_price else "—")

    # 個股被哪些ETF持有
    if "持有ETF清單" in df.columns:
        st.subheader("個股被哪些ETF持有（Top 10）")
        for _, row in df.head(10).iterrows():
            code  = row.get("股票代號", "")
            name  = row.get("股票名稱", "")
            n     = row.get("持有ETF數", 0)
            etfs  = row.get("持有ETF清單", "")
            close = row.get("收盤價", "")
            chg   = row.get("漲跌幅%", "")
            label = f"{code} {name}　— 被 {n} 檔ETF持有"
            if close:
                label += f"　收盤 {close}"
            if chg:
                try:
                    label += f"　漲跌 {float(chg):+.2f}%"
                except:
                    pass
            with st.expander(label):
                st.write(etfs)


# ══════════════════════════════════════════════════════════════
# 頁面 3：個股查詢
# ══════════════════════════════════════════════════════════════
elif page == "個股查詢":
    st.title("📈 個股查詢")

    #開放非ETF個股查詢
    for p in ["自選股查詢"]:
        if st.button(p, key=f"btn_{p}", use_container_width=True):
            st.session_state.selected_page = p

    df = load_sheet(SHEET_SMART)
    raw_df = load_sheet(SHEET_RAW)

    if df.empty:
        st.warning("尚無資料")
        st.stop()

    search = st.text_input("輸入股票代號或名稱", placeholder="例如：2330 或 台積電")

    if search:
        mask = (
            df.get("股票代號", pd.Series()).astype(str).str.contains(search) |
            df.get("股票名稱", pd.Series()).astype(str).str.contains(search)
        )
        result = df[mask]
    else:
        result = df
        st.caption(f"目前顯示全部 {len(df)} 檔追蹤股票（可在上方輸入關鍵字篩選）")

    if result.empty:
        st.info("找不到符合的股票")
        st.stop()

    num_cols(result, ["持有ETF數", "平均權重%", "收盤價", "漲跌幅%", "MA20", "持股市值(千萬)"])

    display_cols = [
        "排名", "股票代號", "股票名稱", "持有ETF數", "平均權重%",
        "訊號", "收盤價", "漲跌幅%", "MA20", "站上MA20", "持股市值(千萬)", "持有ETF清單"
    ]
    available = [c for c in display_cols if c in result.columns]
    st.dataframe(result[available].reset_index(drop=True),
                 use_container_width=True, hide_index=True)

    # 個股在各ETF的權重圖
    if not raw_df.empty and search and "股票代號" in raw_df.columns:
        stock_data = raw_df[
            raw_df["股票代號"].astype(str).str.contains(search) |
            raw_df.get("股票名稱", pd.Series()).astype(str).str.contains(search)
        ]
        if not stock_data.empty and "權重%" in stock_data.columns and "ETF代碼" in stock_data.columns:
            st.subheader("各ETF中的持股權重")
            stock_data = stock_data.copy()
            stock_data["權重%"] = pd.to_numeric(stock_data["權重%"], errors="coerce")
            fig = px.bar(
                stock_data.sort_values("權重%", ascending=False),
                x="ETF代碼", y="權重%",
                color="權重%",
                color_continuous_scale=["#E6F1FB", "#1D9E75"],
                labels={"ETF代碼": "ETF", "權重%": "持股權重%"},
            )
            fig.update_layout(height=350,
                              plot_bgcolor="rgba(0,0,0,0)",
                              paper_bgcolor="rgba(0,0,0,0)")
            st.plotly_chart(fig, use_container_width=True)


# ══════════════════════════════════════════════════════════════
# 頁面 4：原始持股庫
# ══════════════════════════════════════════════════════════════

elif page == "持股異動明細":
    st.title("📊 持股異動明細")
    st.caption("各檔ETF對個股的每日買賣明細（張數 / 資金動向）")
    df = load_sheet("持股異動明細")
    if df.empty:
        st.warning("尚無持股異動明細（每日 15:30 後更新）")
    else:
        num_cols(df, ["持股數_今","持股數_昨","變動張數","資金動向(千萬)"])

        col1, col2, col3 = st.columns(3)
        with col1:
            etf_options = ["全部"] + sorted(df["ETF代碼"].dropna().unique().tolist()) if "ETF代碼" in df.columns else ["全部"]
            selected_etf = st.selectbox("篩選ETF", etf_options)
        with col2:
            status_options = ["全部"] + sorted(df["狀態"].dropna().unique().tolist()) if "狀態" in df.columns else ["全部"]
            selected_status = st.selectbox("篩選狀態", status_options)
        with col3:
            keyword = st.text_input("搜尋股票代號/名稱", "")

        filtered = df.copy()
        if selected_etf != "全部" and "ETF代碼" in filtered.columns:
            filtered = filtered[filtered["ETF代碼"] == selected_etf]
        if selected_status != "全部" and "狀態" in filtered.columns:
            filtered = filtered[filtered["狀態"] == selected_status]
        if keyword:
            mask = pd.Series(False, index=filtered.index)
            if "股票代號" in filtered.columns:
                mask |= filtered["股票代號"].astype(str).str.contains(keyword, na=False)
            if "股票名稱" in filtered.columns:
                mask |= filtered["股票名稱"].astype(str).str.contains(keyword, na=False)
            filtered = filtered[mask]

        c1, c2, c3 = st.columns(3)
        c1.metric("符合筆數", f"{len(filtered)} 筆")
        if "變動張數" in filtered.columns:
            c2.metric("合計變動張數", f"{filtered['變動張數'].sum():,.0f} 張")
        if "資金動向(千萬)" in filtered.columns:
            c3.metric("合計資金動向", f"{filtered['資金動向(千萬)'].sum():,.2f} 千萬")

        display_cols = ["股票代號","股票名稱","ETF代碼","狀態","持股數_今","持股數_昨",
                         "變動張數","資金動向(千萬)","今日","昨日"]
        avail = [c for c in display_cols if c in filtered.columns]
        st.dataframe(
            filtered[avail],
            use_container_width=True,
            column_config={
                "持股數_今":       st.column_config.NumberColumn("持股數(今,股)", format="%.0f"),
                "持股數_昨":       st.column_config.NumberColumn("持股數(昨,股)", format="%.0f"),
                "變動張數":        st.column_config.NumberColumn("變動張數(張)", format="%.1f"),
                "資金動向(千萬)":  st.column_config.NumberColumn("資金動向(千萬)", format="%.2f"),
            },
        )

        if "ETF代碼" in filtered.columns and "變動張數" in filtered.columns and not filtered.empty:
            st.subheader("各ETF買賣張數排行")
            etf_summary = (
                filtered.groupby("ETF代碼", as_index=False)["變動張數"]
                .sum()
                .sort_values("變動張數")
            )
            if len(etf_summary) > 0:
                fig = px.bar(
                    etf_summary, x="變動張數", y="ETF代碼", orientation="h",
                    labels={"變動張數":"變動張數合計","ETF代碼":""},
                    color="變動張數",
                    color_continuous_scale=["#FF8C00","#E6F1FB","#1D9E75"],
                )
                fig.update_layout(height=max(300, len(etf_summary)*22), showlegend=False,
                                   plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)")
                st.plotly_chart(fig, use_container_width=True)

elif page == "基本面資料":
    st.title("📈 基本面資料")
    st.caption("月營收、本益比、成長率")
    df = load_sheet("基本面資料")
    if df.empty:
        st.warning("尚無基本面資料（每日 16:45 後更新）")
    else:
        df = enrich_with_name(df)
        num_cols(df, ["月營收(億)","年增率%","月增率%","本益比","基本面分數"])
        display_cols = ["股票代號","股票名稱","最新月份","月營收(億)","年增率%","月增率%","營收訊號","本益比","本益比訊號","基本面分數"]
        avail = [c for c in display_cols if c in df.columns]
        st.dataframe(
            df[avail].reset_index(drop=True),
            use_container_width=True, hide_index=True,
            column_config={
                "月營收(億)": st.column_config.NumberColumn("月營收(億)", format="%.2f"),
                "年增率%":    st.column_config.NumberColumn("年增率%", format="%.1f%%"),
                "月增率%":    st.column_config.NumberColumn("月增率%", format="%.1f%%"),
                "本益比":     st.column_config.NumberColumn("本益比", format="%.1f"),
                "基本面分數": st.column_config.NumberColumn("基本面分數", format="%.1f"),
            }
        )

elif page == "題材位置":
    st.title("🎯 題材位置")
    st.caption("新聞題材與散戶情緒交叉分析")
    df = load_sheet("題材位置")
    if df.empty:
        st.warning("尚無題材位置資料（每日 21:00 後更新）")
    else:
        try:
            df = df.astype(str)
            # 修復重複欄位名稱
            seen = {}
            new_cols = []
            for c in df.columns:
                if c in seen:
                    seen[c] += 1
                    new_cols.append(f"{c}_{seen[c]}")
                else:
                    seen[c] = 0
                    new_cols.append(c)
            df.columns = new_cols
            st.dataframe(df, use_container_width=True)
        except Exception as e:
            st.warning(f"顯示錯誤: {e}")
            st.write(df)
elif page == "原始持股庫":
    st.title("🗂️ 原始持股庫")
    st.caption("34 檔主動式ETF完整持股明細")

    raw_df = load_sheet(SHEET_RAW)

    if raw_df.empty:
        st.warning("尚無原始資料")
        st.stop()

    col1, col2 = st.columns(2)
    with col1:
        if "ETF代碼" in raw_df.columns:
            etf_list = ["全部"] + sorted(raw_df["ETF代碼"].dropna().unique().tolist())
            selected_etf = st.selectbox("選擇ETF", etf_list)
        else:
            selected_etf = "全部"
    with col2:
        search_stock = st.text_input("搜尋股票", placeholder="代號或名稱")

    filtered = raw_df.copy()
    if "ETF代碼" in filtered.columns and selected_etf != "全部":
        filtered = filtered[filtered["ETF代碼"] == selected_etf]
    if search_stock:
        mask = pd.Series(False, index=filtered.index)
        for col in ["股票代號", "股票名稱"]:
            if col in filtered.columns:
                mask |= filtered[col].astype(str).str.contains(search_stock, na=False)
        filtered = filtered[mask]

    st.caption(f"顯示 {len(filtered)} 筆")
    num_cols(filtered, ["權重%", "持股數"])
    st.dataframe(filtered.reset_index(drop=True),
                 use_container_width=True, height=600, hide_index=True)

elif page == "回測績效":
    st.title("📈 回測績效追蹤")
    st.caption("驗證「綜合評分」「法人訊號」「法人交易量/一致性」「相對大盤表現」與未來實際報酬率的相關性")

    ss = get_spreadsheet()

    from backtest_tracker import (
        get_backtest_summary, get_signal_summary, get_institutional_intensity_summary,
        get_relative_strength_by_period, get_etf_holding_group_summary, get_etf_trend_group_summary,
        get_technical_signal_summary, get_first_listing_backtest_summary,
        _load_backtest_sheet, MAX_WINDOW, score_bucket,
    )

    raw_backtest = _load_backtest_sheet(ss)
    total_records = len(raw_backtest) if not raw_backtest.empty else 0

    if total_records == 0:
        st.warning("尚無回測記錄，資料會從下次 etf-sniper-inst job（16:45）開始累積，每天新增一批獨立快照。")
        st.info("💡 說明：回測不追蹤「固定一籃子股票」，而是把每天每檔股票的評分/訊號/收盤價各存一筆獨立紀錄，"
                "之後用「同股票、N個交易日後」的紀錄回頭查詢股價計算報酬率，因此每天上榜組成變動不影響回測有效性。")
        st.stop()

    from backtest_tracker import check_data_sufficiency, generate_backtest_ai_report

    st.metric("累積快照筆數", f"{total_records:,} 筆")

    sufficiency = check_data_sufficiency(ss)
    with st.expander("🤖 AI 綜合分析報告", expanded=sufficiency["sufficient"]):
        if not sufficiency["sufficient"]:
            st.warning("資料量尚不足以進行AI分析")
            bucket_text = "、".join(f"{b}：{c}筆" for b, c in sufficiency["bucket_counts"].items())
            st.caption(f"目前各評分區間樣本數 — {bucket_text}（門檻：每組需≥100筆，且需累積滿20個交易日）")
            for r in sufficiency["reasons"]:
                st.caption(f"- {r}")
        else:
            st.success("資料量已達分析門檻")
            if st.button("📝 產生AI分析報告", type="primary"):
                with st.spinner("分析中，約需30-60秒..."):
                    report_text = generate_backtest_ai_report(ss)
                st.session_state["backtest_ai_report"] = report_text
            if "backtest_ai_report" in st.session_state:
                st.markdown(st.session_state["backtest_ai_report"])

    st.markdown("---")

    # ── ① 綜合評分 vs 未來報酬率 ──────────────────────────
    st.subheader("① 綜合評分 → 未來報酬率／勝率／波段最大機會")
    st.caption("如果評分系統有效，分數越高的組別，未來報酬、勝率、以及出現大波段機會的比例應該越高")

    score_summary = get_backtest_summary(ss)
    if score_summary.empty:
        st.info("尚無足夠資料統計（需要至少 T+1 交易日後的資料才會有第一批結果）")
    else:
        display_cols = ["評分區間", "樣本數"]
        for n in [1, 3, 5, 10, 20]:
            for suffix in [f"T{n}平均報酬%", f"T{n}勝率%"]:
                if suffix in score_summary.columns:
                    display_cols.append(suffix)
        max_col = f"T{MAX_WINDOW}內平均最大報酬%"
        prob_col = "出現50%+機會比例%"
        if max_col in score_summary.columns:
            display_cols += [max_col, prob_col]

        st.dataframe(
            score_summary[[c for c in display_cols if c in score_summary.columns]],
            use_container_width=True, hide_index=True,
        )
        st.caption(f"💡 「T{MAX_WINDOW}內平均最大報酬%」是掃描進場後20個交易日內出現過的最高點計算，"
                   f"不是只看第20天當天價格，能反映「盤整後才噴出」的波段行情；"
                   f"「出現50%+機會比例%」則是這個評分區間裡，有多少比例的樣本在20天內曾經漲超過50%。")

        if "T5平均報酬%" in score_summary.columns:
            plot_df = score_summary.dropna(subset=["T5平均報酬%"])
            if not plot_df.empty:
                fig = px.bar(
                    plot_df, x="評分區間", y="T5平均報酬%",
                    color="T5平均報酬%",
                    color_continuous_scale=["#E85D5D", "#E6F1FB", "#1D9E75"],
                    text="T5平均報酬%",
                )
                fig.update_traces(texttemplate="%{text:.2f}%", textposition="outside")
                fig.update_layout(
                    title="各評分區間 T+5交易日 平均報酬率比較",
                    plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                    showlegend=False,
                )
                st.plotly_chart(fig, use_container_width=True)

        # ── 個股明細鑽取：看是哪幾檔股票組成這個評分區間的統計 ──
        st.markdown("**🔎 查看評分區間內的個股明細**")
        bucket_options = [b for b in ["8分以上", "6-8分", "4-6分", "4分以下"] if b in score_summary["評分區間"].tolist()]
        if bucket_options:
            selected_bucket = st.selectbox("選擇評分區間", bucket_options, key="bucket_drilldown")

            detail_df = raw_backtest.copy()
            detail_df["綜合評分"] = pd.to_numeric(detail_df["綜合評分"], errors="coerce")
            detail_df["評分區間"] = detail_df["綜合評分"].apply(score_bucket)
            detail_df = detail_df[detail_df["評分區間"] == selected_bucket].copy()

            detail_cols = ["記錄日期", "股票代號", "股票名稱", "進場收盤價", "綜合評分", "法人訊號",
                           "T1報酬率%", "T3報酬率%", "T5報酬率%", "T10報酬率%", "T20報酬率%",
                           f"T{MAX_WINDOW}內最大報酬%"]
            avail_cols = [c for c in detail_cols if c in detail_df.columns]

            view_mode = st.radio("檢視方式", ["逐筆快照明細", "依股票彙總"], horizontal=True, key="bucket_view_mode")

            if view_mode == "逐筆快照明細":
                st.dataframe(
                    detail_df[avail_cols].sort_values("記錄日期", ascending=False),
                    use_container_width=True, hide_index=True,
                )
            else:
                agg_dict = {"記錄日期": "count"}
                for n in [1, 3, 5, 10, 20]:
                    col = f"T{n}報酬率%"
                    if col in detail_df.columns:
                        detail_df[col] = pd.to_numeric(detail_df[col], errors="coerce")
                        agg_dict[col] = "mean"
                max_col2 = f"T{MAX_WINDOW}內最大報酬%"
                if max_col2 in detail_df.columns:
                    detail_df[max_col2] = pd.to_numeric(detail_df[max_col2], errors="coerce")
                    agg_dict[max_col2] = "max"

                stock_agg = detail_df.groupby(["股票代號", "股票名稱"]).agg(agg_dict).reset_index()
                stock_agg = stock_agg.rename(columns={"記錄日期": "出現次數"})
                stock_agg = stock_agg.sort_values("出現次數", ascending=False)
                st.dataframe(stock_agg, use_container_width=True, hide_index=True)
                st.caption("💡 「出現次數」代表這檔股票在此評分區間被記錄了幾次快照（不同交易日各算一次），報酬率為該股票在此區間所有快照的平均值")
        else:
            st.caption("目前尚無資料可鑽取明細")

    st.markdown("---")

    # ── ② 法人訊號 vs 未來報酬率 ──────────────────────────
    st.subheader("② 法人訊號類型 → 未來報酬率／勝率")
    st.caption("判斷哪種法人訊號（三大齊買/外資主導/雙向買超...）與未來報酬呈正相關或負相關")

    signal_summary = get_signal_summary(ss)
    if signal_summary.empty:
        st.info("尚無足夠資料統計（每種訊號類型需累積至少5筆樣本才會顯示，避免樣本太少誤導）")
    else:
        display_cols2 = ["法人訊號", "樣本數"]
        for n in [1, 3, 5, 10, 20]:
            for suffix in [f"T{n}平均報酬%", f"T{n}勝率%"]:
                if suffix in signal_summary.columns:
                    display_cols2.append(suffix)
        st.dataframe(
            signal_summary[[c for c in display_cols2 if c in signal_summary.columns]],
            use_container_width=True, hide_index=True,
        )

        if "T5平均報酬%" in signal_summary.columns:
            plot_df2 = signal_summary.dropna(subset=["T5平均報酬%"]).sort_values("T5平均報酬%")
            if not plot_df2.empty:
                fig2 = px.bar(
                    plot_df2, x="T5平均報酬%", y="法人訊號", orientation="h",
                    color="T5平均報酬%",
                    color_continuous_scale=["#E85D5D", "#E6F1FB", "#1D9E75"],
                    labels={"T5平均報酬%": "T+5交易日平均報酬%", "法人訊號": ""},
                )
                fig2.update_layout(
                    title="各法人訊號類型 T+5交易日 平均報酬率排行（由低到高）",
                    plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                    showlegend=False,
                    height=max(300, len(plot_df2) * 40),
                )
                st.plotly_chart(fig2, use_container_width=True)

    st.markdown("---")

    # ── ③ 法人交易量/一致性 vs 未來報酬率 ──────────────────────────
    st.subheader("③ 法人交易量／一致性 → 未來報酬率")
    st.caption("驗證：三大合計張數本身不等於成交量或漲幅——用「法人換手強度%」「買超轉換率%」實際檢驗")

    intensity_results = get_institutional_intensity_summary(ss)
    if not intensity_results:
        st.info("尚無足夠資料統計（每個區間需累積至少5筆樣本才會顯示）")
    else:
        if "換手強度" in intensity_results:
            st.markdown("**法人換手強度%**（法人交易量佔當日總成交量比例，越高代表法人參與度越高，不是散戶在自己玩）")
            st.dataframe(intensity_results["換手強度"], use_container_width=True, hide_index=True)

        if "買超轉換率" in intensity_results:
            st.markdown("**買超轉換率%**（淨買超佔法人總交易量比例，越接近100%代表法人方向越一致，"
                        "越低代表法人內部買賣分歧、方向不明確）")
            st.dataframe(intensity_results["買超轉換率"], use_container_width=True, hide_index=True)

        st.caption("💡 如果這兩個表格顯示「數值越高，未來報酬確實越好」，代表法人交易量與一致性是有效訊號；"
                   "如果沒有明顯差異甚至相反，代表法人量能本身不足以當作獨立判斷依據，需要搭配其他指標一起看。")

    st.markdown("---")

    # ── ④ 相對大盤表現／反彈強度分析 ──────────────────────────
    st.subheader("④ 相對大盤表現 → 評分是否能預測抗跌力／反彈強度")
    st.caption("用「超額報酬%」= 個股報酬率 − 大盤(0050)同期報酬率，排除大盤系統性漲跌的干擾，"
               "可自訂期間單獨檢視「回檔期」或「反彈期」評分是否真的有相對選股能力")

    BENCHMARK_COL = "大盤0050收盤價"
    has_benchmark = BENCHMARK_COL in raw_backtest.columns and pd.to_numeric(
        raw_backtest[BENCHMARK_COL], errors="coerce"
    ).notna().any()

    if not has_benchmark:
        st.warning("目前尚無大盤(0050)基準資料，需等下次 job 執行後才會開始記錄。"
                   "在此之前只能看①②③區塊的絕對報酬率統計。")
    else:
        available_dates = sorted(raw_backtest["記錄日期"].dropna().unique().tolist())
        if available_dates:
            col1, col2, col3 = st.columns(3)
            with col1:
                period_mode = st.radio("分析範圍", ["全部期間", "自訂區間"], horizontal=True, key="period_mode")
            start_d, end_d = None, None
            if period_mode == "自訂區間":
                with col2:
                    start_d = st.selectbox("起始日期", available_dates, index=0, key="rs_start")
                with col3:
                    end_d = st.selectbox("結束日期", available_dates, index=len(available_dates) - 1, key="rs_end")

            rel_summary = get_relative_strength_by_period(ss, start_d, end_d)
            if rel_summary.empty:
                st.info("此期間尚無足夠資料統計")
            else:
                display_cols4 = ["評分區間", "樣本數"]
                for n in [1, 3, 5, 10, 20]:
                    for suffix in [f"T{n}超額報酬%", f"T{n}跑贏大盤率%"]:
                        if suffix in rel_summary.columns:
                            display_cols4.append(suffix)
                st.dataframe(
                    rel_summary[[c for c in display_cols4 if c in rel_summary.columns]],
                    use_container_width=True, hide_index=True,
                )

                if "T5超額報酬%" in rel_summary.columns:
                    plot_df4 = rel_summary.dropna(subset=["T5超額報酬%"])
                    if not plot_df4.empty:
                        fig4 = px.bar(
                            plot_df4, x="評分區間", y="T5超額報酬%",
                            color="T5超額報酬%",
                            color_continuous_scale=["#E85D5D", "#E6F1FB", "#1D9E75"],
                            text="T5超額報酬%",
                        )
                        fig4.update_traces(texttemplate="%{text:.2f}%", textposition="outside")
                        fig4.update_layout(
                            title="各評分區間 T+5交易日 相對大盤超額報酬率比較",
                            plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                            showlegend=False,
                        )
                        st.plotly_chart(fig4, use_container_width=True)

                st.caption("💡 正的超額報酬代表跑贏大盤（大盤跌時代表相對抗跌，大盤漲時代表領漲）。"
                           "如果評分越高的組別超額報酬越明顯為正，就是「評分真的有選股能力」的證據，"
                           "不會被大盤系統性漲跌淹沒判讀。")

    # ── ⑤ ETF共識階段分析 ──────────────────────────
    st.subheader("⑤ ETF共識階段 → 未來報酬率（早期未獲共識 vs 高度共識）")
    st.caption("驗證假設：ETF持有數少（可能還沒被多數經理人認可）是否代表早期機會？"
               "持有數多（高度共識）是否代表股價已被推升、剩餘空間較小？")

    etf_group_all = get_etf_holding_group_summary(ss)
    if etf_group_all.empty:
        st.info("尚無足夠資料統計（每組需累積至少5筆樣本才會顯示）")
    else:
        st.markdown("**全部樣本（不分評分高低）**")
        display_cols5 = ["ETF共識分組", "樣本數"]
        for n in [1, 3, 5, 10, 20]:
            for suffix in [f"T{n}平均報酬%", f"T{n}勝率%"]:
                if suffix in etf_group_all.columns:
                    display_cols5.append(suffix)
        max_col5 = f"T{MAX_WINDOW}內平均最大報酬%"
        if max_col5 in etf_group_all.columns:
            display_cols5.append(max_col5)
        st.dataframe(
            etf_group_all[[c for c in display_cols5 if c in etf_group_all.columns]],
            use_container_width=True, hide_index=True,
        )

        if "T5平均報酬%" in etf_group_all.columns:
            plot_df5 = etf_group_all.dropna(subset=["T5平均報酬%"])
            if not plot_df5.empty:
                fig5 = px.bar(
                    plot_df5, x="ETF共識分組", y="T5平均報酬%",
                    color="T5平均報酬%",
                    color_continuous_scale=["#E85D5D", "#E6F1FB", "#1D9E75"],
                    text="T5平均報酬%",
                )
                fig5.update_traces(texttemplate="%{text:.2f}%", textposition="outside")
                fig5.update_layout(
                    title="各ETF共識分組 T+5交易日 平均報酬率比較",
                    plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                    showlegend=False,
                )
                st.plotly_chart(fig5, use_container_width=True)

    st.markdown("---")
    st.markdown("**只看高分股（綜合評分≥7分）——精準回答「同樣是高分股，ETF共識階段不同，報酬有沒有差異」**")
    etf_group_highscore = get_etf_holding_group_summary(ss, min_score=7.0)
    if etf_group_highscore.empty:
        st.info("尚無足夠資料統計（評分≥7分且每組需累積至少5筆樣本才會顯示）")
    else:
        st.dataframe(
            etf_group_highscore[[c for c in display_cols5 if c in etf_group_highscore.columns]],
            use_container_width=True, hide_index=True,
        )
        st.caption("💡 如果「≤3檔」這組報酬率明顯優於「≥9檔」，代表在共識形成早期進場確實有優勢，"
                   "股價還沒完全反映利多；如果「≥9檔」報酬反而更好或差不多，代表高度共識帶來的動能"
                   "可能比「早期卡位」更重要，或者早期階段的訊號本身可靠度較低（畢竟還沒被多數ETF驗證過）。")

    st.markdown("---")

    # ── ⑥ ETF持有趨勢分析（解決「低持有數=早期機會 or 正在流失」的疑慮）──
    st.subheader("⑥ ETF持有趨勢 → 未來報酬率（上升 vs 持平 vs 下降）")
    st.caption("關鍵疑慮：「持有ETF數少」可能是①正在被更多ETF發現的早期階段，也可能是②原本很多、後來被減碼/清倉的衰退階段——"
               "這兩種完全相反，只看當下水位分不出來，這裡改看「10個交易日前 vs 現在」的變化方向")

    etf_trend_all = get_etf_trend_group_summary(ss, lookback_days=10)
    if etf_trend_all.empty:
        st.info("尚無足夠資料統計（需要累積至少10個交易日以上才能算出趨勢方向，每組需至少5筆樣本）")
    else:
        st.markdown("**全部樣本**")
        display_cols6 = ["ETF趨勢", "樣本數"]
        for n in [1, 3, 5, 10, 20]:
            for suffix in [f"T{n}平均報酬%", f"T{n}勝率%"]:
                if suffix in etf_trend_all.columns:
                    display_cols6.append(suffix)
        st.dataframe(
            etf_trend_all[[c for c in display_cols6 if c in etf_trend_all.columns]],
            use_container_width=True, hide_index=True,
        )

    st.markdown("---")
    st.markdown("**只看「≤3檔」這組——精準驗證：同樣是低持有數，上升趨勢 vs 下降趨勢，報酬差多少？**")
    etf_trend_low = get_etf_trend_group_summary(ss, lookback_days=10, level_filter="≤3檔")
    if etf_trend_low.empty:
        st.info("尚無足夠資料統計")
    else:
        st.dataframe(
            etf_trend_low[[c for c in display_cols6 if c in etf_trend_low.columns]],
            use_container_width=True, hide_index=True,
        )
        st.caption("💡 如果「上升趨勢」明顯優於「下降趨勢」，代表你的假設成立——低持有數要搭配「正在被發現」"
                   "的動能才是真機會，單純持有數低本身不夠，還要看方向；如果「下降趨勢」的股票報酬也不差，"
                   "可能代表這些股票只是短期被個別ETF調節部位，不代表基本面轉弱，需要更細緻的判讀。")

    st.markdown("---")

    # ── ⑦ 技術面訊號 vs 未來報酬率 ──────────────────────────
    st.subheader("⑦ 技術面共振/KD/MACD訊號 → 未來報酬率")
    st.caption("驗證提早預警訊號（醞釀交叉/動能趨緩/共振燈號）是否真的能提早抓到機會")

    tech_tab = st.radio("選擇要分析的技術指標", ["技術面共振", "KD訊號", "MACD訊號"], horizontal=True)
    tech_summary = get_technical_signal_summary(ss, signal_col=tech_tab)
    if tech_summary.empty:
        st.info("尚無足夠資料統計（每種訊號需累積至少5筆樣本才會顯示）")
    else:
        display_cols7 = [tech_tab, "樣本數"]
        for n in [1, 3, 5, 10, 20]:
            for suffix in [f"T{n}平均報酬%", f"T{n}勝率%"]:
                if suffix in tech_summary.columns:
                    display_cols7.append(suffix)
        st.dataframe(
            tech_summary[[c for c in display_cols7 if c in tech_summary.columns]],
            use_container_width=True, hide_index=True,
        )

    st.markdown("---")

    with st.expander("🔍 查看原始回測記錄（除錯用）"):
        st.dataframe(raw_backtest.tail(200), use_container_width=True, hide_index=True)

    st.markdown("---")
    st.subheader("📌 只看首次上榜（排除連續多天重複計算）")
    st.caption("上面①~⑦的統計把「每天在榜上」都當成一筆獨立樣本，同一檔股票連續上榜多天"
               "會產生多筆高度相關的樣本。這裡改成只取每一波「首次上榜日」當成唯一進場訊號，"
               "樣本數會比上面少很多，短期內可能每個評分區間都偏少，屬於正常現象，"
               "資料量會隨時間自然累積。")

    first_listing_summary = get_first_listing_backtest_summary(ss)
    if first_listing_summary.empty:
        st.info("尚無足夠資料統計（需要至少有一波「首次上榜」且已走滿T+1交易日才會有第一批結果）")
    else:
        display_cols_fl = ["評分區間", "樣本數"]
        for n in [1, 3, 5, 10, 20]:
            for suffix in [f"T{n}平均報酬%", f"T{n}勝率%"]:
                if suffix in first_listing_summary.columns:
                    display_cols_fl.append(suffix)
        max_col_fl = f"T{MAX_WINDOW}內平均最大報酬%"
        prob_col_fl = "出現50%+機會比例%"
        if max_col_fl in first_listing_summary.columns:
            display_cols_fl += [max_col_fl, prob_col_fl]

        st.dataframe(
            first_listing_summary[[c for c in display_cols_fl if c in first_listing_summary.columns]],
            use_container_width=True, hide_index=True,
        )


elif page == "關鍵字審核":
    st.title("🔍 AI關鍵字審核")
    st.caption("勾選要「刪除／拒絕」的關鍵字，其餘未勾選的會一次核准。核准後才會生效（比對新聞/Trends）")

    ss = get_spreadsheet()

    from keyword_generator import get_pending_keywords, apply_review_decisions, STATUS_APPROVED, STATUS_REJECTED

    # ── 讀取一次快取起來，之後勾選互動只在記憶體操作，不重複呼叫Google Sheets ──
    # 只有第一次進頁面、或明確按「重新整理」才會真的讀取（避免每次勾選checkbox都觸發整頁重跑+重新讀取，
    # 446筆候選字若逐一勾選很容易撞到Google Sheets每分鐘60次請求的限制）
    if "keyword_review_cache" not in st.session_state:
        with st.spinner("讀取候選關鍵字..."):
            st.session_state["keyword_review_cache"] = get_pending_keywords(ss)

    col_a, col_b = st.columns([1, 5])
    with col_a:
        if st.button("🔄 重新整理"):
            with st.spinner("讀取候選關鍵字..."):
                st.session_state["keyword_review_cache"] = get_pending_keywords(ss)
            st.rerun()

    pending_df = st.session_state["keyword_review_cache"]

    if pending_df.empty:
        st.success("目前沒有待審核的關鍵字。AI會依股票代號固定分配到週一~週五陸續產生候選字，若當週沒有新股票需要更新，這裡就會是空的。")
        st.stop()

    st.info(f"共有 **{len(pending_df)}** 筆候選關鍵字待審核，來自 **{pending_df['股票代號'].nunique()}** 檔股票。"
            f"勾選你想**刪除**的關鍵字，其餘未勾選的送出後會**全部核准**。")

    checked_keys = set()  # 存放被勾選要刪除的 (股票代號, 關鍵字)

    for (code, name), grp in pending_df.groupby(["股票代號", "股票名稱"]):
        with st.expander(f"{code} {name}（{len(grp)} 個候選字）", expanded=True):
            # 每檔股票內部用 checkbox 逐一列出，勾選=標記刪除
            n_cols = 3
            rows = [grp.iloc[i:i + n_cols] for i in range(0, len(grp), n_cols)]
            for row_group in rows:
                cols = st.columns(n_cols)
                for c, (row_idx, kw_row) in zip(cols, row_group.iterrows()):
                    kw = kw_row["關鍵字"]
                    checked = c.checkbox(f"🗑️ {kw}", key=f"del_row_{row_idx}")
                    if checked:
                        checked_keys.add((code, kw))

    st.markdown("---")
    st.caption(f"目前勾選要刪除：**{len(checked_keys)}** 個關鍵字；其餘 **{len(pending_df) - len(checked_keys)}** 個將被核准")

    if st.button("✅ 送出（勾選的刪除，其餘全部核准）", type="primary", use_container_width=True):
        decisions = {}
        for _, row in pending_df.iterrows():
            key = (row["股票代號"], row["關鍵字"])
            if key in checked_keys:
                decisions[key] = STATUS_REJECTED
            else:
                decisions[key] = STATUS_APPROVED

        with st.spinner("寫入中..."):
            updated = apply_review_decisions(ss, decisions)
        st.success(f"已處理 {updated} 筆：核准 {len(pending_df) - len(checked_keys)} 個，刪除 {len(checked_keys)} 個。"
                   f"核准的關鍵字下次job執行時就會生效。")
        del st.session_state["keyword_review_cache"]  # 清快取，下次進頁面重新讀取最新狀態
        st.rerun()

elif page == "持倉監控":
    st.title("💼 持倉監控")
    st.caption("進出場訊號規則：進場嚴選評分/法人一致性高的標的；出場採「停損／停利／訊號轉弱／技術面提早轉弱」四重條件，先觸發先出。"
               "支援自選股（不在ETF追蹤範圍的股票）追蹤，同股票分批買進會自動合併為加權平均價")

    ss = get_spreadsheet()

    from position_manager import (
        add_position, close_position, delete_position, update_position,
        evaluate_open_positions, get_entry_candidates,
        _load_positions, STATUS_OPEN, STATUS_CLOSED, DATA_SOURCE_ETF, DATA_SOURCE_ADHOC,
        get_closed_trades, get_monthly_net_income,
        MAX_POSITIONS, ENTRY_MIN_SCORE, ENTRY_MIN_CONVERSION, ENTRY_MAX_PRICE,
        DEFAULT_STOP_LOSS_PCT, DEFAULT_TAKE_PROFIT_PCT, suggest_stop_loss_from_atr,
    )

    cross_df = load_sheet("多方驗證名單")

    # ── 💰 損益總表（已實現，含0.3%證券交易稅）──────────────
    st.subheader("💰 損益總表")
    st.caption("只計算「已出場」的已實現交易（分批賣出的每一筆都獨立列出），已扣除0.3%證券交易稅（賣出金額×0.3%，不含券商手續費）")

    closed_trades = get_closed_trades(ss)
    if closed_trades.empty:
        st.info("目前還沒有任何已出場的交易紀錄")
    else:
        total_net = closed_trades["淨損益"].sum()
        total_tax = closed_trades["交易稅"].sum()
        win_count = int((closed_trades["淨損益"] > 0).sum())
        win_rate = win_count / len(closed_trades) * 100

        m1, m2, m3, m4 = st.columns(4, gap="small")
        m1.metric("累計淨損益（稅後）", f"{total_net:+,.0f} 元")
        m2.metric("累計交易稅", f"{total_tax:,.0f} 元")
        m3.metric("交易筆數", f"{len(closed_trades)} 筆")
        m4.metric("勝率", f"{win_rate:.1f}%")
        st.caption(f"💰 {win_count} 賺／{len(closed_trades) - win_count} 賠")

        monthly = get_monthly_net_income(ss)
        if not monthly.empty:
            st.markdown("**📅 每月淨收入**")
            if len(monthly) >= 2 and monthly.iloc[0]["較上月"]:
                st.caption(f"📈 {monthly.iloc[0]['年月']} 較上月：{monthly.iloc[0]['較上月']}")
            if len(monthly) < 3:
                st.caption(f"⚠️ 目前只累積{len(monthly)}個月的資料，月增率波動本來就大，僅供參考，建議累積3個月以上再判斷趨勢是否穩定")
            mc1, mc2 = st.columns([2, 3])
            with mc1:
                display_cols = [c for c in ["年月", "交易筆數", "淨損益", "較上月"] if c in monthly.columns]
                st.dataframe(monthly[display_cols], use_container_width=True, hide_index=True)
            with mc2:
                chart_df = monthly.sort_values("年月").set_index("年月")[["淨損益"]]
                st.bar_chart(chart_df, use_container_width=True)

        st.markdown("**📋 交易明細**")
        detail_cols = ["股票代號", "股票名稱", "進場日期", "進場價", "累計股數",
                        "出場日期", "出場價", "實際報酬率%", "損益金額", "交易稅", "淨損益", "出場原因"]
        st.dataframe(
            closed_trades.sort_values("出場日期", ascending=False)[[c for c in detail_cols if c in closed_trades.columns]],
            use_container_width=True, hide_index=True,
        )

    st.markdown("---")

    # ── ① 目前持倉出場評估 ──────────────────────────
    st.subheader("① 目前持倉 —— 出場訊號檢查")

    eval_df = evaluate_open_positions(ss, cross_df) if not cross_df.empty else pd.DataFrame()

    if eval_df.empty:
        st.info("目前沒有記錄中的持倉，或最新資料尚未讀到。可在下方「新增持倉」登記你實際買進的股票。")
    else:
        # 2026-10-21新增：產品成熟度檢視，讀一次整表，迴圈裡重複使用，不逐檔重讀Sheet
        maturity_df_pos = load_sheet("產品成熟度追蹤")

        def _get_latest_maturity(code: str) -> dict:
            """從「產品成熟度追蹤」整表裡，取這支股票代號最新一筆（日期最大）的分類結果"""
            if maturity_df_pos.empty or "股票代號" not in maturity_df_pos.columns:
                return {}
            rows = maturity_df_pos[maturity_df_pos["股票代號"].astype(str).str.strip() == code]
            if rows.empty:
                return {}
            rows = rows.sort_values("日期")
            last = rows.iloc[-1]
            return {"分類": last.get("分類", ""), "判斷依據摘要": last.get("判斷依據摘要", "")}

        for _, row in eval_df.iterrows():
            ret = row["目前報酬率%"]
            ret_display = f"{ret:+.2f}%" if ret is not None and pd.notna(ret) else "N/A"
            pnl = row.get("損益金額")
            pnl_display = f"（損益 {pnl:+,.0f} 元）" if pnl is not None and pd.notna(pnl) else ""
            source_tag = "🔍自選" if row.get("資料來源") == "即時查詢備援" else "📊ETF"
            shares_val = row.get("累計股數", 0)
            shares_display = f"{shares_val:.0f}股" if shares_val and shares_val > 0 else "股數未登記"
            current_price_display = row['目前收盤價'] if row['目前收盤價'] is not None and pd.notna(row['目前收盤價']) else "N/A"
            header = (f"{source_tag} {row['股票代號']} {row['股票名稱']}｜"
                      f"進場價{row['進場價']}（{shares_display}）→ 目前{current_price_display}"
                      f"（{ret_display}{pnl_display}）")

            box_icon = "🔴 建議出場" if row["建議出場"] else "🟢 持有中"
            with st.expander(f"{box_icon}：{header}", expanded=row["建議出場"]):
                for reason in row["觸發原因"]:
                    st.markdown(f"- {reason}")
                st.caption(
                    f"目前評分：{row.get('目前評分','N/A')}｜法人訊號：{row.get('法人訊號') or 'N/A'}｜"
                    f"KD：{row.get('KD訊號') or 'N/A'}｜MACD：{row.get('MACD訊號') or 'N/A'}｜"
                    f"技術面共振：{row.get('技術面共振') or 'N/A'}"
                )
                st.caption(
                    f"支撐：{row.get('支撐價') or 'N/A'}｜壓力：{row.get('壓力價') or 'N/A'}｜"
                    f"價格位置：{row.get('價格位置') or 'N/A'}｜K線型態：{row.get('K線型態') or '無'}｜"
                    f"量能訊號：{row.get('量能訊號') or '無'}"
                )
                maturity_info = _get_latest_maturity(str(row["股票代號"]).strip())
                if maturity_info:
                    st.caption(f"產品面：{maturity_info['分類']}（{maturity_info['判斷依據摘要']}）")
                if row.get("資料來源") == "即時查詢備援":
                    st.caption("ℹ️ 此股不在ETF追蹤範圍，法人/評分相關的出場條件不適用，僅監控停損/停利/技術面")

                ridx = int(row["row_index"])

                if row["建議出場"]:
                    c1, c2, c3 = st.columns(3)
                    with c1:
                        exit_price = st.number_input(
                            "出場價",
                            value=float(row["目前收盤價"]) if row["目前收盤價"] and pd.notna(row["目前收盤價"]) else 0.0,
                            key=f"exit_price_{ridx}"
                        )
                    with c2:
                        max_sell_shares = float(shares_val) if shares_val and shares_val > 0 else None
                        exit_shares = st.number_input(
                            "股數（可分批賣出，預設全部）",
                            value=float(shares_val) if shares_val else 0.0,
                            min_value=0.0, max_value=max_sell_shares, step=1.0,
                            key=f"exit_shares_{ridx}"
                        )
                    with c3:
                        if st.button("✅ 確認出場", key=f"close_{ridx}", type="primary"):
                            if exit_shares <= 0:
                                st.warning("請輸入要賣出的股數")
                            else:
                                today_str = datetime.now().strftime("%Y-%m-%d")
                                close_position(ss, ridx, today_str, exit_price, "; ".join(row["觸發原因"]), exit_shares=exit_shares)
                                if shares_val and exit_shares < shares_val:
                                    st.success(f"已記錄分批出場！賣出{exit_shares:.0f}股，剩餘{shares_val - exit_shares:.0f}股繼續持有")
                                else:
                                    st.success("已記錄出場！")
                                st.rerun()

                st.markdown("---")
                st.caption("✏️ 修改或刪除這筆持倉")
                with st.form(f"edit_form_{ridx}"):
                    ec1, ec2, ec3 = st.columns(3)
                    with ec1:
                        edit_price = st.number_input("進場價", value=float(row["進場價"]) if row["進場價"] else 0.0, key=f"edit_price_{ridx}")
                    with ec2:
                        edit_shares = st.number_input("累計股數", value=float(shares_val) if shares_val else 0.0, step=1.0, key=f"edit_shares_{ridx}")
                    with ec3:
                        edit_stop = st.number_input("停損%", value=10.0, step=0.5, key=f"edit_stop_{ridx}")

                    ec4, ec5 = st.columns(2)
                    with ec4:
                        if st.form_submit_button("💾 儲存修改", use_container_width=True):
                            update_position(ss, ridx, 進場價=edit_price, 累計股數=edit_shares, **{"自訂停損%": edit_stop})
                            st.success("已更新！")
                            st.rerun()
                    with ec5:
                        if st.form_submit_button("🗑️ 刪除此筆持倉", use_container_width=True):
                            delete_position(ss, ridx)
                            st.warning("已刪除該筆持倉紀錄")
                            st.rerun()

    st.markdown("---")

    # ── ② 新增持倉 ──────────────────────────
    st.subheader("② 新增持倉")
    st.caption("實際買進後在這裡登記。同一檔股票若已有「持有中」的紀錄，這次會自動合併（加權平均價+加總股數），"
               "不會產生重複持倉。也可以查詢非ETF追蹤範圍的自選股（股票名稱需手動輸入）")

    lookup_code = st.text_input("股票代號（輸入後查詢ATR建議停損＋自動帶入名稱/評分）", key="lookup_code")
    suggested_stop = DEFAULT_STOP_LOSS_PCT
    lookup_name = ""
    lookup_score, lookup_signal, lookup_conversion = None, "", None
    is_adhoc = True

    if lookup_code:
        match_lookup = cross_df[cross_df["股票代號"].astype(str) == lookup_code] if not cross_df.empty else pd.DataFrame()
        if not match_lookup.empty:
            is_adhoc = False
            lookup_name = match_lookup.iloc[0].get("股票名稱", "")
            lookup_score = pd.to_numeric(match_lookup.iloc[0].get("綜合評分"), errors="coerce")
            lookup_signal = match_lookup.iloc[0].get("法人訊號", "")
            lookup_conversion = pd.to_numeric(match_lookup.iloc[0].get("買超轉換率%"), errors="coerce")
            atr_pct_val = pd.to_numeric(match_lookup.iloc[0].get("ATR%"), errors="coerce")
            if pd.notna(atr_pct_val):
                suggested_stop = suggest_stop_loss_from_atr(atr_pct_val)
            st.success(f"✅ ETF追蹤範圍內：{lookup_code} {lookup_name}（評分{lookup_score}｜建議停損{suggested_stop}%）")
        else:
            # 不在ETF追蹤範圍，嘗試即時抓股價當備援，順便查ATR
            with st.spinner("查無ETF追蹤資料，嘗試即時查詢..."):
                try:
                    from price_fetcher import get_stock_price_single
                    live = get_stock_price_single(lookup_code)
                except Exception:
                    live = None
            if live:
                lookup_name = live.get("股票名稱", "")
                atr_pct_val = live.get("ATR%")
                if atr_pct_val:
                    suggested_stop = suggest_stop_loss_from_atr(atr_pct_val)
                st.info(f"🔍 自選股（不在ETF追蹤範圍）：{lookup_code} {lookup_name or '（查無名稱，請手動輸入）'}"
                        f"，建議停損{suggested_stop}%。此股後續只會監控停損/停利/技術面，無法人/評分類條件")
            else:
                st.warning("查無此股票代號的即時資料，請確認代號正確，或稍後在下方手動輸入資訊新增")

    with st.form("add_position_form"):
        col1, col2 = st.columns(2)
        with col1:
            new_code = st.text_input("股票代號（正式登記，需與上方一致）", value=lookup_code)
            new_name = st.text_input("股票名稱（自選股請手動輸入，ETF追蹤股會自動帶入）", value=lookup_name)
            new_price = st.number_input("進場價", min_value=0.0, step=0.1)
            new_shares = st.number_input("買進股數", min_value=1, step=1, value=1000,
                                          help="零股請直接輸入實際股數，例如買100股就輸入100")
        with col2:
            new_date = st.date_input("進場日期", value=datetime.now())
            new_stop_loss = st.slider("停損%（觸及即建議出場）", 5.0, 25.0, float(suggested_stop), 0.5)
            new_take_profit = st.slider("停利%（觸及即建議出場）", 10.0, 50.0, DEFAULT_TAKE_PROFIT_PCT, 1.0)

        submitted = st.form_submit_button("新增／合併持倉", type="primary", use_container_width=True)
        if submitted:
            if not new_code or new_price <= 0 or new_shares <= 0:
                st.error("請填寫股票代號、進場價、買進股數")
            else:
                match = cross_df[cross_df["股票代號"].astype(str) == new_code] if not cross_df.empty else pd.DataFrame()
                if not match.empty:
                    final_name = match.iloc[0].get("股票名稱", "") or new_name
                    score = pd.to_numeric(match.iloc[0].get("綜合評分"), errors="coerce")
                    signal = match.iloc[0].get("法人訊號", "")
                    conversion = pd.to_numeric(match.iloc[0].get("買超轉換率%"), errors="coerce")
                    source = DATA_SOURCE_ETF
                else:
                    final_name = new_name
                    score, signal, conversion = None, "", None
                    source = DATA_SOURCE_ADHOC
                    if not final_name:
                        st.warning("找不到股票名稱資料，建議填寫股票名稱方便日後辨識，仍會繼續新增")

                action = add_position(
                    ss, new_code, final_name, str(new_date), new_price, new_shares,
                    score if pd.notna(score) else None, signal,
                    conversion if pd.notna(conversion) else None,
                    new_stop_loss, new_take_profit, source,
                )
                if action == "合併":
                    st.success(f"已合併進既有持倉：{new_code} {final_name}（自動計算加權平均價）")
                else:
                    st.success(f"已新增持倉：{new_code} {final_name}")
                st.rerun()

    st.markdown("---")

    # ── ③ 今日進場候選（依規則篩選）──────────────────────────
    st.subheader("③ 今日進場候選（依規則自動篩選）")

    price_limit = st.slider(
        "股價上限（資金有限時可調整，優先看零股負擔較輕的標的）",
        min_value=50, max_value=3000, value=int(ENTRY_MAX_PRICE), step=50,
    )
    st.caption(f"篩選條件：綜合評分 ≥ {ENTRY_MIN_SCORE}分 且 買超轉換率% ≥ {ENTRY_MIN_CONVERSION}% 且 股價 ≤ {price_limit}元，"
               f"取評分最高前{MAX_POSITIONS}檔（因資金有限，嚴選不求多）。"
               f"「技術面提早轉強」欄位是額外參考資訊（KD/MACD醞釀或已黃金交叉），不是硬性篩選條件。"
               f"僅適用ETF追蹤範圍股票，自選股不會出現在這裡（沒有評分/法人資料可篩選）")

    candidates = get_entry_candidates(cross_df, MAX_POSITIONS, price_limit) if not cross_df.empty else pd.DataFrame()
    if candidates.empty:
        if cross_df.empty:
            st.warning("多方驗證名單目前無資料，請確認 etf-sniper-daily job 是否已執行完成")
        else:
            max_score_today = pd.to_numeric(cross_df.get("綜合評分"), errors="coerce").max()
            st.info(f"目前沒有符合進場條件的標的（今日追蹤股票池最高評分為 {max_score_today:.1f} 分，"
                    f"未達{ENTRY_MIN_SCORE}分門檻，或買超轉換率/股價條件不符）。"
                    f"這是正常情況，不代表資料異常，可以調整下方股價上限或等待市況變化")
    else:
        display_cols = ["排名","股票代號","股票名稱","持有ETF數","買超法人數",
                    "法人訊號","綜合評分","多方驗證","年增率%","營收訊號","三大合計",
                    "買超轉換率%","法人換手強度%","融資訊號","券資比%","籌碼矛盾",
                    "KD訊號","MACD訊號","背離警示","量能訊號","支撐價","壓力價","價格位置","K線型態",
                    "距離60日低點漲幅%","低點回溯提示",
                    "技術面共振","ATR%","收盤價","漲跌幅%"]
        st.dataframe(
            candidates[[c for c in display_cols if c in candidates.columns]],
            use_container_width=True, hide_index=True,
            column_config={
                "排名":     st.column_config.Column("排名", pinned=True),
                "股票代號": st.column_config.TextColumn("股票代號", pinned=True),
                "股票名稱": st.column_config.TextColumn("股票名稱", pinned=True),
            },
        )

    st.markdown("---")
    st.caption("💡 投資筆記已搬到側邊欄的「投資筆記」頁面（可以另開瀏覽器分頁同步記錄），這裡不再重複顯示。")

    st.markdown("---")

    # ── 已出場歷史 ──────────────────────────
    with st.expander("📜 已出場歷史"):
        all_positions = _load_positions(ss)
        closed = all_positions[all_positions["狀態"] == STATUS_CLOSED] if not all_positions.empty else pd.DataFrame()
        if closed.empty:
            st.caption("尚無已出場紀錄")
        else:
            closed_display = closed.copy()
            closed_display["進場價"] = pd.to_numeric(closed_display["進場價"], errors="coerce")
            closed_display["出場價"] = pd.to_numeric(closed_display["出場價"], errors="coerce")
            closed_display["累計股數"] = pd.to_numeric(closed_display.get("累計股數"), errors="coerce")
            closed_display["實際報酬率%"] = (
                (closed_display["出場價"] - closed_display["進場價"]) / closed_display["進場價"] * 100
            ).round(2)
            closed_display["損益金額"] = (
                (closed_display["出場價"] - closed_display["進場價"]) * closed_display["累計股數"]
            ).round(0)
            display_close_cols = ["股票代號", "股票名稱", "進場日期", "進場價", "累計股數",
                                   "出場日期", "出場價", "實際報酬率%", "損益金額", "出場原因"]
            st.dataframe(
                closed_display[[c for c in display_close_cols if c in closed_display.columns]],
                use_container_width=True, hide_index=True,
            )
            avg_ret = closed_display["實際報酬率%"].mean()
            win_rate = (closed_display["實際報酬率%"] > 0).sum() / len(closed_display) * 100
            total_pnl = closed_display["損益金額"].sum()
            c1, c2, c3 = st.columns(3)
            c1.metric("平均報酬率", f"{avg_ret:.2f}%")
            c2.metric("勝率", f"{win_rate:.1f}%")
            c3.metric("累計損益", f"{total_pnl:+,.0f} 元")

elif page == "AI模擬倉":
    st.title("🤖 AI模擬倉 —— 主動出擊版投資模擬器")
    st.caption(
        "虛擬部位，不涉及真實下單：系統每天從「多方驗證名單」自動篩選候選並列出理由，"
        "由你挑選1-2檔開始「虛擬投資」；之後系統每天自動評估出場條件（沿用「持倉監控」"
        "同一套停損/停利/訊號轉弱/技術面提早轉弱四重條件），觸發就自動虛擬出場並透過"
        "LINE通知你，出場後立刻補新候選。目的是讓你觀察系統選股/進出場的邏輯說不說得通，"
        "跟「持倉監控」（你的真實持倉，手動進出場）完全獨立，互不影響。"
    )

    ss = get_spreadsheet()
    import ai_virtual_trader as avt

    cross_df_avt_page = load_sheet("多方驗證名單")

    # ── 💰 損益總表 ──────────────────────────
    st.subheader("💰 虛擬損益總表")
    st.caption("只計算「已出場」的已實現虛擬交易，已扣除0.3%證券交易稅（固定1張/1000股虛擬股數，"
               "方便損益金額有感，不代表要準備這麼多資金）")

    closed_trades_avt = avt.get_closed_trades(ss)
    if closed_trades_avt.empty:
        st.info("目前還沒有任何已出場的虛擬交易紀錄")
    else:
        total_net_avt = closed_trades_avt["淨損益"].sum()
        win_count_avt = int((closed_trades_avt["淨損益"] > 0).sum())
        win_rate_avt = win_count_avt / len(closed_trades_avt) * 100

        m1, m2, m3 = st.columns(3, gap="small")
        m1.metric("累計淨損益（稅後，虛擬）", f"{total_net_avt:+,.0f} 元")
        m2.metric("交易筆數", f"{len(closed_trades_avt)} 筆")
        m3.metric("勝率", f"{win_rate_avt:.1f}%")
        st.caption(f"💰 {win_count_avt} 賺／{len(closed_trades_avt) - win_count_avt} 賠")

        monthly_avt = avt.get_monthly_net_income(ss)
        if not monthly_avt.empty:
            st.markdown("**📅 每月虛擬淨收入**")
            mc1, mc2 = st.columns([2, 3])
            with mc1:
                st.dataframe(monthly_avt, use_container_width=True, hide_index=True)
            with mc2:
                chart_df_avt = monthly_avt.sort_values("年月").set_index("年月")[["淨損益"]]
                st.bar_chart(chart_df_avt, use_container_width=True)

        st.markdown("**📋 虛擬交易明細**")
        detail_cols_avt = ["股票代號", "股票名稱", "進場日期", "進場價",
                            "出場日期", "出場價", "實際報酬率%", "損益金額", "交易稅", "淨損益", "出場原因"]
        st.dataframe(
            closed_trades_avt.sort_values("出場日期", ascending=False)[
                [c for c in detail_cols_avt if c in closed_trades_avt.columns]
            ],
            use_container_width=True, hide_index=True,
        )

    st.markdown("---")

    # ── ① 目前虛擬持有部位 ──────────────────────────
    st.subheader("① 目前虛擬持有部位")
    preview_df = avt.evaluate_open_positions_preview(ss, cross_df_avt_page) if not cross_df_avt_page.empty else pd.DataFrame()
    if preview_df.empty:
        st.info("目前沒有虛擬持有中的部位。等下方出現候選後，挑一檔開始虛擬投資。")
    else:
        for _, row in preview_df.iterrows():
            ret = row["目前報酬率%"]
            ret_display = f"{ret:+.2f}%" if ret is not None and pd.notna(ret) else "N/A"
            cur_price = row["目前收盤價"] if row["目前收盤價"] is not None and pd.notna(row["目前收盤價"]) else "N/A"
            header = f"{row['股票代號']} {row['股票名稱']}｜進場{row['進場價']} → 目前{cur_price}（{ret_display}）"
            with st.expander(header):
                st.caption(f"進場日期：{row['進場日期']}")
                st.caption(f"進場理由：{row['進場理由'] or '無'}")
                st.caption(
                    f"目前評分：{row.get('目前評分') or 'N/A'}｜法人訊號：{row.get('法人訊號') or 'N/A'}｜"
                    f"KD：{row.get('KD訊號') or 'N/A'}｜MACD：{row.get('MACD訊號') or 'N/A'}"
                )
        st.caption("ℹ️ 以上是即時預覽目前報酬率，真正的出場判斷＋自動執行是每天系統排程跑的時候進行，"
                   "觸發出場條件時會透過LINE通知你，不需要在這裡手動操作")

    st.markdown("---")

    # ── ② 候選名單 ──────────────────────────
    st.subheader("② 候選名單 —— 挑一檔開始虛擬投資")

    candidates_avt = avt._load_candidates(ss)
    pending_avt = (
        candidates_avt[candidates_avt["狀態"] == avt.CANDIDATE_PENDING]
        if not candidates_avt.empty else pd.DataFrame()
    )

    if pending_avt.empty:
        st.info("目前沒有待選的候選名單（可能虛擬部位已滿、或今天沒有符合條件的標的，"
                "系統明天會再評估一次）")
    else:
        for _, row in pending_avt.iterrows():
            c1, c2 = st.columns([4, 1])
            with c1:
                st.markdown(f"**{row['股票代號']} {row['股票名稱']}**　收盤價 {row['收盤價']}")
                st.caption(f"進場理由：{row['進場理由']}")
            with c2:
                if st.button("✅ 選這檔進場", key=f"confirm_avt_{row['股票代號']}", use_container_width=True):
                    msg = avt.confirm_entry(ss, row["股票代號"])
                    st.success(msg)
                    st.rerun()
            st.markdown("---")

        if st.button("🔄 換一批候選"):
            avt.reject_all_candidates(ss)
            st.info("已清空這批候選，下次系統執行（每天排程）會重新評估產生新的候選名單")
            st.rerun()

    st.markdown("---")
    with st.expander("📜 已出場虛擬交易歷史"):
        all_sim_positions = avt._load_sim_positions(ss)
        closed_sim = (
            all_sim_positions[all_sim_positions["狀態"] == avt.STATUS_CLOSED]
            if not all_sim_positions.empty else pd.DataFrame()
        )
        if closed_sim.empty:
            st.caption("尚無已出場紀錄")
        else:
            st.dataframe(
                closed_sim[[c for c in ["股票代號", "股票名稱", "進場日期", "進場價",
                                         "出場日期", "出場價", "出場原因"] if c in closed_sim.columns]],
                use_container_width=True, hide_index=True,
            )

elif page == "投資筆記":
    from position_manager import _load_positions

    st.header("📝 投資筆記 —— 記錄判斷，練習紀律")
    st.caption("追蹤一檔股票從「觀察」到「持有」到「賣出」整個過程的心得，系統會自動依「我的持倉」"
               "目前狀態判斷階段（持有中/已賣出/追蹤中），不用自己選。填了「預期方向」的筆記，"
               "系統會即時比對目前股價，算出命中率，幫你回頭檢視自己的判斷準不準——這不是嚴謹回測，"
               "純粹是給自己練習紀律跟自我檢視用的。\n\n"
               "2026-10-06獨立成專屬頁面：可以在瀏覽器另開一個分頁停在這裡，"
               "搭配其他頁面（例如多方驗證名單、持倉監控）同步記錄當下的想法，"
               "不用為了寫筆記而中斷正在看的資料。")

    from investment_journal import (
        add_journal_entry, delete_journal_entry, get_journal_by_code,
        get_tracked_codes, evaluate_journal_accuracy, get_accuracy_summary,
        determine_stage, STAGE_WATCHING, DIRECTION_UP, DIRECTION_DOWN,
    )

    ss = get_spreadsheet()
    cross_df = load_sheet(SHEET_MULTI)

    JOURNAL_TAB_WATCH = "🔍 追蹤筆記（尚未投資）"
    JOURNAL_TAB_HOLD = "📈 持倉筆記（已投資）"
    if "journal_active_tab" not in st.session_state:
        st.session_state.journal_active_tab = JOURNAL_TAB_WATCH
    # 用session_state記住的radio取代st.tabs()——st.tabs()選到的分頁只存在前端，
    # 不會存進session_state，表單送出/刪除筆記呼叫st.rerun()後st.tabs()會重置回
    # 第一個分頁，導致畫面從「持倉筆記」跳回「追蹤筆記」。改用radio+session_state
    # 綁定key，st.rerun()後能正確記住使用者原本停留的分頁。
    st.radio(
        "筆記類型", [JOURNAL_TAB_WATCH, JOURNAL_TAB_HOLD],
        key="journal_active_tab", horizontal=True, label_visibility="collapsed",
    )

    all_positions_for_journal = _load_positions(ss)
    holding_codes = []
    if not all_positions_for_journal.empty:
        for _, r in all_positions_for_journal.drop_duplicates("股票代號").iterrows():
            holding_codes.append((r["股票代號"], r["股票名稱"]))

    journal_eval_df = evaluate_journal_accuracy(ss, cross_df)  # 整頁只算一次，下面三處都重複使用

    if st.session_state.journal_active_tab == JOURNAL_TAB_HOLD:
        if not holding_codes:
            st.info("目前沒有任何持倉紀錄（含已出場），請先在「持倉監控」頁面新增持倉")
        else:
            code_options = {f"{c} {n}": c for c, n in holding_codes}
            picked_label = st.selectbox("選擇股票", list(code_options.keys()), key="journal_holding_pick")
            picked_code = code_options[picked_label]
            picked_name = next(n for c, n in holding_codes if c == picked_code)
            st.caption(f"目前階段：{determine_stage(ss, picked_code)}")

            default_price = None
            match_price = cross_df[cross_df["股票代號"].astype(str) == picked_code] if not cross_df.empty else pd.DataFrame()
            if not match_price.empty:
                default_price = pd.to_numeric(match_price.iloc[0].get("收盤價"), errors="coerce")

            with st.form(f"journal_form_holding_{picked_code}"):
                note_date = st.date_input(
                    "筆記日期（預設今天，事後補寫可以往前調整）",
                    value=datetime.now().date(), key=f"journal_date_h_{picked_code}")
                note_price = st.number_input(
                    "當時股價（預設帶入今日收盤價，可自行修改成實際你看盤時的價格）",
                    value=float(default_price) if default_price and pd.notna(default_price) else 0.0,
                    key=f"journal_price_h_{picked_code}")
                note_content = st.text_area("心得內容", key=f"journal_content_h_{picked_code}",
                                             placeholder="例如：法人連續買超但股價還沒反應，我判斷接下來會補漲...")
                note_direction = st.radio("預期方向（選填，填了才會被計入準確度統計）",
                                           ["不填（純記錄）", DIRECTION_UP, DIRECTION_DOWN],
                                           key=f"journal_dir_h_{picked_code}", horizontal=True)
                nc1, nc2 = st.columns(2)
                with nc1:
                    note_target = st.number_input("目標價（選填）", min_value=0.0, step=0.1, key=f"journal_target_h_{picked_code}")
                with nc2:
                    note_stop = st.number_input("停損價（選填）", min_value=0.0, step=0.1, key=f"journal_stop_h_{picked_code}")

                if st.form_submit_button("📝 新增筆記", type="primary"):
                    if not note_content:
                        st.error("請填寫心得內容")
                    else:
                        direction_val = "" if note_direction == "不填（純記錄）" else note_direction
                        add_journal_entry(
                            ss, picked_code, picked_name, note_price if note_price > 0 else None,
                            note_content, direction_val,
                            note_target if note_target > 0 else None,
                            note_stop if note_stop > 0 else None,
                            entry_date=note_date,
                        )
                        st.success("已新增投資筆記！")
                        st.rerun()

            st.markdown("##### 歷史筆記")
            hist = journal_eval_df[journal_eval_df["股票代號"] == picked_code] if not journal_eval_df.empty else pd.DataFrame()
            if hist.empty:
                st.caption("這檔股票還沒有任何筆記")
            else:
                for _, r in hist.sort_values("日期時間", ascending=False).iterrows():
                    st.markdown(f"**{r['日期時間']}**｜{r['階段']}｜當時股價{r['當時股價']}"
                                f"{'｜目前'+str(r.get('目前股價','')) if r.get('目前股價') else ''}｜{r.get('判定','')}")
                    st.caption(r["心得內容"])
                    if st.button("🗑️ 刪除", key=f"del_journal_h_{r.name}"):
                        delete_journal_entry(ss, int(r.name))
                        st.rerun()
                    st.markdown("---")

    else:
        tracked = get_tracked_codes(ss, STAGE_WATCHING)
        st.caption("追蹤中的股票清單直接從投資筆記本身累積，不需要另外維護自選股清單——"
                   "第一次要追蹤一檔新股票，直接在下面輸入代號開始寫第一筆筆記就會自動出現在清單裡")

        new_or_existing = st.text_input("股票代號（已追蹤過的股票會自動帶出名稱）", key="journal_watch_code")
        if new_or_existing:
            watch_name = next((n for c, n in tracked if c == new_or_existing), "")
            match_price2 = cross_df[cross_df["股票代號"].astype(str) == new_or_existing] if not cross_df.empty else pd.DataFrame()
            if not watch_name and not match_price2.empty:
                watch_name = match_price2.iloc[0].get("股票名稱", "")

            with st.form(f"journal_form_watch_{new_or_existing}"):
                watch_final_name = st.text_input("股票名稱（查無資料時手動輸入）", value=watch_name,
                                                  key=f"journal_watch_name_{new_or_existing}")
                note_date2 = st.date_input(
                    "筆記日期（預設今天，事後補寫可以往前調整）",
                    value=datetime.now().date(), key=f"journal_date_w_{new_or_existing}")
                default_price2 = pd.to_numeric(match_price2.iloc[0].get("收盤價"), errors="coerce") if not match_price2.empty else None
                note_price2 = st.number_input("當時股價", value=float(default_price2) if default_price2 and pd.notna(default_price2) else 0.0,
                                               key=f"journal_price_w_{new_or_existing}")
                note_content2 = st.text_area("心得內容", key=f"journal_content_w_{new_or_existing}",
                                              placeholder="例如：題材剛發酵，先觀察法人會不會跟進，還沒想買...")
                note_direction2 = st.radio("預期方向（選填）", ["不填（純記錄）", DIRECTION_UP, DIRECTION_DOWN],
                                            key=f"journal_dir_w_{new_or_existing}", horizontal=True)

                if st.form_submit_button("📝 新增追蹤筆記", type="primary"):
                    if not note_content2:
                        st.error("請填寫心得內容")
                    else:
                        direction_val2 = "" if note_direction2 == "不填（純記錄）" else note_direction2
                        add_journal_entry(
                            ss, new_or_existing, watch_final_name, note_price2 if note_price2 > 0 else None,
                            note_content2, direction_val2,
                            entry_date=note_date2,
                        )
                        st.success("已新增追蹤筆記！")
                        st.rerun()

        if not tracked:
            st.caption("目前沒有追蹤中的股票筆記")
        else:
            st.markdown("##### 追蹤清單")
            for code, name in tracked:
                with st.expander(f"🔍 {code} {name}"):
                    sub_hist = journal_eval_df[journal_eval_df["股票代號"] == code] if not journal_eval_df.empty else pd.DataFrame()
                    for _, r in sub_hist.sort_values("日期時間", ascending=False).iterrows():
                        st.markdown(f"**{r['日期時間']}**｜當時股價{r['當時股價']}"
                                    f"{'｜目前'+str(r.get('目前股價','')) if r.get('目前股價') else ''}｜{r.get('判定','')}")
                        st.caption(r["心得內容"])
                        if st.button("🗑️ 刪除", key=f"del_journal_w_{r.name}"):
                            delete_journal_entry(ss, int(r.name))
                            st.rerun()

    st.markdown("##### 準確度統計（依階段分組）")
    summary_df = get_accuracy_summary(journal_eval_df)
    if summary_df.empty:
        st.caption("目前還沒有足夠的筆記可以統計（需要至少填過一筆「預期方向」，且漲跌幅超過1%才會列入結果）")
    else:
        st.dataframe(summary_df, use_container_width=True, hide_index=True)

elif page == "母題材審核":
    st.title("🗂️ 母題材審核")
    st.caption("AI生成關鍵字時，若現有母題材清單沒有合適選項，會建議新母題材。核准後才會生效，成為之後配對的選項")

    ss = get_spreadsheet()

    from theme_manager import (
        get_pending_themes, apply_theme_review_decisions, get_approved_themes,
        get_pending_merges, apply_merge_decisions,
    )

    # ── 讀取一次快取起來，之後勾選互動只在記憶體操作，不重複呼叫Google Sheets ──
    # 只有第一次進頁面、或明確按「重新整理」才會真的讀取
    if "theme_review_cache" not in st.session_state:
        with st.spinner("讀取母題材資料..."):
            st.session_state["theme_review_cache"] = {
                "approved": get_approved_themes(ss),
                "pending_themes": get_pending_themes(ss),
                "pending_merges": get_pending_merges(ss),
            }

    col_a, col_b = st.columns([1, 5])
    with col_a:
        if st.button("🔄 重新整理"):
            with st.spinner("讀取母題材資料..."):
                st.session_state["theme_review_cache"] = {
                    "approved": get_approved_themes(ss),
                    "pending_themes": get_pending_themes(ss),
                    "pending_merges": get_pending_merges(ss),
                }
            st.rerun()

    cache = st.session_state["theme_review_cache"]
    approved = cache["approved"]
    pending_df = cache["pending_themes"]
    pending_merges = cache["pending_merges"]

    st.metric("目前已核准母題材數", f"{len(approved)} 個")

    with st.expander("📋 查看目前已核准的母題材清單"):
        st.write("、".join(approved) if approved else "（尚無）")

    st.markdown("---")

    if pending_df.empty:
        st.success("目前沒有待審核的新母題材建議。")
    else:
        st.info(f"共有 **{len(pending_df)}** 個新母題材建議待審核")

        decisions = {}
        for _, row in pending_df.iterrows():
            theme = row["母題材"]
            with st.container():
                c1, c2, c3 = st.columns([2, 3, 2])
                c1.markdown(f"**{theme}**")
                c2.caption(f"建議來源：{row.get('來源關鍵字', '')}")
                choice = c3.radio(
                    "決定", ["待審核", "核准", "拒絕"],
                    key=f"theme_{theme}", horizontal=True, label_visibility="collapsed",
                )
                if choice == "核准":
                    decisions[theme] = "已核准"
                elif choice == "拒絕":
                    decisions[theme] = "已拒絕"
            st.markdown("---")

        if st.button("✅ 送出審核結果", type="primary", use_container_width=True, key="submit_new_theme"):
            if not decisions:
                st.warning("沒有任何項目被標記為核准或拒絕，維持待審核狀態不變。")
            else:
                with st.spinner("寫入中..."):
                    updated = apply_theme_review_decisions(ss, decisions)
                st.success(f"已處理 {updated} 個母題材審核決定！核准的母題材下次生成關鍵字時就會加入配對選項。")
                del st.session_state["theme_review_cache"]  # 清快取，下次進頁面重新讀取最新狀態
                st.rerun()

    st.markdown("---")
    st.subheader("🔀 母題材整併建議")
    st.caption("每週一AI會檢視現有母題材清單，找出語義重複的組合建議合併。核准後，來源題材底下的關鍵字會自動改指向保留名稱")

    if pending_merges.empty:
        st.success("目前沒有待審核的整併建議。")
    else:
        st.info(f"共有 **{len(pending_merges)}** 組整併建議待審核")
        merge_decisions = {}
        for _, row in pending_merges.iterrows():
            group_key = row["建議合併組"]
            with st.container():
                c1, c2, c3 = st.columns([2, 2, 2])
                c1.markdown(f"**{group_key}**")
                c2.markdown(f"→ 保留為「**{row['建議保留名稱']}**」")
                choice = c3.radio(
                    "決定", ["待審核", "核准", "拒絕"],
                    key=f"merge_{group_key}", horizontal=True, label_visibility="collapsed",
                )
                if choice == "核准":
                    merge_decisions[group_key] = "已核准"
                elif choice == "拒絕":
                    merge_decisions[group_key] = "已拒絕"
            st.markdown("---")

        if st.button("✅ 送出整併審核結果", type="primary", use_container_width=True, key="submit_merge"):
            if not merge_decisions:
                st.warning("沒有任何項目被標記為核准或拒絕，維持待審核狀態不變。")
            else:
                with st.spinner("寫入中..."):
                    updated = apply_merge_decisions(ss, merge_decisions)
                st.success(f"已處理 {updated} 組整併決定！核准的合併已立即套用到所有相關關鍵字。")
                del st.session_state["theme_review_cache"]
                st.rerun()

elif page == "自選股查詢":
    st.title("🔍 自選股即時查詢")
    st.caption("輸入任意股票代號即時查詢（不限ETF持股股票），適合了解低價/中價股，不套用ETF共識評分——"
               "這裡只呈現原始資料（股價/技術指標/法人/融資融券/基本面），由你自己判斷，不是系統推薦")

    st.warning("⚠️ 這是即時查詢（現場連線TWSE/FinMind抓資料），最多同時查5檔，每檔約需5-10秒，請耐心等待")

    codes_input = st.text_input(
        "輸入股票代號，多檔用逗號分隔（例如：2603,1101,2609）",
        placeholder="2603,1101,2609",
    )
    max_query = 5

    if st.button("🔎 查詢", type="primary"):
        if not codes_input.strip():
            st.error("請輸入至少一個股票代號")
            st.stop()

        codes = [c.strip() for c in codes_input.split(",") if c.strip()][:max_query]
        if len(codes_input.split(",")) > max_query:
            st.info(f"最多同時查詢{max_query}檔，已自動取前{max_query}個代號")

        with st.spinner(f"查詢中（{len(codes)}檔）..."):
            from price_fetcher import get_stock_price_single
            from institutional_fetcher import fetch_batch_institutional, compute_institutional_signal
            from margin_fetcher import fetch_margin_for_stocks, compute_margin_signal
            from fundamental_fetcher import fetch_batch_fundamental

            price_results = {c: get_stock_price_single(c) for c in codes}

            try:
                inst_df = fetch_batch_institutional(codes)
                inst_df = compute_institutional_signal(inst_df) if not inst_df.empty else inst_df
            except Exception:
                inst_df = pd.DataFrame()

            try:
                margin_df = fetch_margin_for_stocks(codes)
            except Exception:
                margin_df = pd.DataFrame()

            try:
                fund_df = fetch_batch_fundamental(codes, delay=0.3)
            except Exception:
                fund_df = pd.DataFrame()

        st.session_state["adhoc_query_results"] = {
            "codes": codes, "price": price_results, "inst": inst_df,
            "margin": margin_df, "fund": fund_df,
        }

    if "adhoc_query_results" in st.session_state:
        res = st.session_state["adhoc_query_results"]
        for code in res["codes"]:
            price_info = res["price"].get(code, {})
            if not price_info:
                st.error(f"❌ {code}：查無股價資料（可能代號錯誤、今日尚無交易，或此股為**上櫃股**——"
                        f"目前僅支援TWSE上市股票股價，上櫃股需要另外串接TPEx資料源，尚未支援）")
                st.markdown("---")
                continue

            name = price_info.get("股票名稱", "")
            # get_stock_price_single(TWSE股價)本身不回傳公司名稱，優先用融資融券資料補上
            # （MI_MARGN涵蓋約1292檔，範圍比股價API廣，較容易查到名稱）
            if not name:
                margin_row_for_name = res["margin"][res["margin"]["股票代號"].astype(str) == code] if not res["margin"].empty else pd.DataFrame()
                if not margin_row_for_name.empty:
                    name = margin_row_for_name.iloc[0].get("股票名稱", "")
            close = price_info.get("收盤價", "")
            change_pct = price_info.get("漲跌幅%", "")

            st.subheader(f"{code} {name}　收盤 {close}（{change_pct:+.2f}%）" if isinstance(change_pct, (int, float)) else f"{code} {name}")
            if price_info.get("技術指標狀態"):
                st.caption(f"ℹ️ {price_info['技術指標狀態']}")

            c1, c2, c3, c4 = st.columns(4)
            c1.metric("技術面共振", price_info.get("技術面共振", "N/A"))
            c2.metric("KD訊號", price_info.get("KD訊號", "N/A"))
            c3.metric("MACD訊號", price_info.get("MACD訊號", "N/A"))
            c4.metric("背離警示", price_info.get("背離警示", "") or "無")

            c5, c6, c7, c8 = st.columns(4)
            c5.metric("布林位置", price_info.get("布林位置", "N/A"))
            c6.metric("ATR%", f"{price_info.get('ATR%', 'N/A')}")
            c7.metric("均線排列", price_info.get("均線排列", "N/A"))
            c8.metric("量能比", f"{price_info.get('量能比', 'N/A')}")

            # 2026-10-01新增：支撐/壓力/價格位置/K線型態/量能訊號（技術分析課程缺口
            # 分析①②③項的欄位），這頁是逐股詳細檢視的地方，之前只有主表格跟進場
            # 候選表格顯示，這裡沒跟著補，等於查單一股票時反而看不到這些欄位
            c9, c10, c11, c12, c13 = st.columns(5)
            c9.metric("支撐價", price_info.get("支撐價", "N/A"))
            c10.metric("壓力價", price_info.get("壓力價", "N/A"))
            c11.metric("價格位置", price_info.get("價格位置", "N/A"))
            c12.metric("K線型態", price_info.get("K線型態", "") or "無")
            c13.metric("量能訊號", price_info.get("量能訊號", "") or "無")

            # 法人
            inst_row = res["inst"][res["inst"]["股票代號"].astype(str) == code] if not res["inst"].empty else pd.DataFrame()
            if not inst_row.empty:
                r = inst_row.iloc[0]
                st.caption(f"**三大法人**：{r.get('法人訊號','')}（合計 {r.get('三大合計','')} 張）")
            else:
                st.caption("**三大法人**：今日無資料")

            # 融資融券
            margin_row = res["margin"][res["margin"]["股票代號"].astype(str) == code] if not res["margin"].empty else pd.DataFrame()
            if not margin_row.empty:
                r = margin_row.iloc[0]
                m_signal = compute_margin_signal(r)
                st.caption(f"**融資融券**：{m_signal}（融資餘額 {r.get('融資餘額(張)','')} 張／券資比 {r.get('券資比%','')}%）")
            else:
                st.caption("**融資融券**：今日無資料")

            # 基本面
            fund_row = res["fund"][res["fund"]["股票代號"].astype(str) == code] if not res["fund"].empty else pd.DataFrame()
            if not fund_row.empty:
                r = fund_row.iloc[0]
                st.caption(f"**基本面**：月營收年增率 {r.get('年增率%','N/A')}%／本益比 {r.get('本益比','N/A')}（{r.get('本益比訊號','')}）")
            else:
                st.caption("**基本面**：查無資料")

            st.markdown("---")

        st.caption("💡 這裡的資料是即時抓取的原始事實，沒有經過ETF共識驗證（因為這些股票不一定被追蹤的主動式ETF持有），"
                   "判斷時建議自行綜合考量，不是系統推薦標的。")


elif page == "ETF連續加碼追蹤":
    st.title("📈 ETF連續加碼／減碼追蹤")
    st.caption("哪一檔ETF連續好幾個交易日持續加碼或減碼同一檔股票——比單看「今天vs昨天」更有說服力，"
               "代表這是有意識的、持續性的布局或出貨動作，不是單日的正常調節")

    # 2026-09-10新增：連續減碼/出貨鏡像版。原本這一頁只有「連續加碼」單一方向，使用者指出
    # 少了對稱的「持續賣超」警示——同一套(股票,ETF)顆粒度的邏輯，只是方向反過來
    # （main.py新增呼叫compute_consecutive_distribution()，寫進獨立的「ETF連續減碼追蹤」
    # 分頁），這裡用radio切換兩個方向共用同一段渲染邏輯，避免寫兩份幾乎一樣的UI程式碼。
    direction = st.radio(
        "追蹤方向", ["🔺 連續加碼（買超）", "🔻 連續減碼（賣超）"],
        horizontal=True, key="streak_direction",
    )
    is_up = direction.startswith("🔺")

    if is_up:
        sheet_name, days_col, change_col, change_label, bar_color = (
            "ETF連續加碼追蹤", "連續加碼交易日數", "累計加碼張數", "加碼", "#1D9E75",
        )
    else:
        sheet_name, days_col, change_col, change_label, bar_color = (
            "ETF連續減碼追蹤", "連續減碼交易日數", "累計減碼張數", "減碼", "#E24B4A",
        )

    streak_df = load_sheet(sheet_name)

    if streak_df.empty:
        st.info(f"目前尚無資料，可能原因：①歷史資料還在累積中（需要至少4個交易日才能判斷連續趨勢）"
                f"②目前沒有任何(股票,ETF)組合連續{change_label}達3天以上——這是正常情況，不代表資料異常")
    else:
        num_cols(streak_df, [days_col, change_col, "最新持股數(張)"])

        min_days = st.slider(f"最少連續{change_label}交易日數", 3, 15, 3, key=f"min_days_{change_label}")
        filtered = streak_df[streak_df[days_col] >= min_days].copy()

        st.metric("符合條件組合數", f"{len(filtered)} 組")

        if filtered.empty:
            st.info(f"目前沒有連續{change_label}達{min_days}天以上的組合，可調低門檻或稍後再查看")
        else:
            filtered = filtered.sort_values(days_col, ascending=False)
            filtered["股票代號"] = filtered["股票代號"].astype(str).str.strip()

            # 2026-09-10新增：跟「連續站上月線天數」交叉對照——這波持續加碼/減碼期間，股價
            # 有沒有同步反應（例如持續加碼卻沒站上月線，可能代表布局尚未被市場認同；持續
            # 加碼又同時連續站上月線，訊號更一致）。從聰明錢名單帶入最新的價格/均線欄位，
            # 不另外重抓資料——聰明錢名單本來就有這幾欄（enrich_with_prices()寫入的）。
            smart_ref = load_sheet(SHEET_SMART)
            ref_cols = [c for c in ["股票代號", "收盤價", "漲跌幅%", "站上MA20", "連續站上月線天數"]
                        if c in smart_ref.columns]
            if not smart_ref.empty and "股票代號" in ref_cols:
                smart_ref = smart_ref[ref_cols].drop_duplicates("股票代號").copy()
                smart_ref["股票代號"] = smart_ref["股票代號"].astype(str).str.strip()
                filtered = filtered.merge(smart_ref, on="股票代號", how="left")

            if "站上MA20" in filtered.columns:
                filtered["站上月線"] = filtered["站上MA20"].astype(str).str.lower().isin(
                    ["true", "1", "是", "yes"]
                ).map({True: "✅ 站上", False: "— 未站上"})

            display_cols = ["股票代號", "股票名稱", "ETF代碼", days_col, change_col, "最新持股數(張)",
                             "收盤價", "漲跌幅%", "站上月線", "連續站上月線天數"]
            display_cols = [c for c in display_cols if c in filtered.columns]

            st.dataframe(
                filtered[display_cols], use_container_width=True, hide_index=True,
                column_config={
                    days_col:              st.column_config.NumberColumn(f"連續{change_label}天數", format="%d 天"),
                    change_col:            st.column_config.NumberColumn(f"累計{change_label}(張)", format="%.1f"),
                    "最新持股數(張)":       st.column_config.NumberColumn("最新持股(張)", format="%.1f"),
                    "收盤價":              st.column_config.NumberColumn("收盤價", format="%.1f"),
                    "漲跌幅%":             st.column_config.NumberColumn("漲跌幅%", format="%.2f%%"),
                    "連續站上月線天數":     st.column_config.NumberColumn("連續站上月線(天)", format="%d 天"),
                }
            )

            # 同一檔股票被多檔ETF同時持續加碼/減碼，是更強的訊號——額外標示出來
            multi_etf = filtered.groupby("股票代號").filter(lambda g: len(g) >= 2)
            if not multi_etf.empty:
                st.markdown("---")
                st.subheader(f"🔥 多檔ETF同時持續{change_label}同一股票（更強訊號）")
                st.caption(f"不只一檔ETF在連續{change_label}，代表這不是單一基金經理人的個別判斷，"
                           "是跨機構的共同動作，訊號強度更高")
                multi_stocks = multi_etf["股票代號"].unique().tolist()
                for code in multi_stocks:
                    sub = multi_etf[multi_etf["股票代號"] == code]
                    name = sub["股票名稱"].iloc[0]
                    st.markdown(f"**{code} {name}** — 被 {len(sub)} 檔ETF同時連續{change_label}")
                    sub_cols = [c for c in ["ETF代碼", days_col, change_col, "最新持股數(張)"] if c in sub.columns]
                    st.dataframe(sub[sub_cols], use_container_width=True, hide_index=True)

            # 2026-09-10新增：個股股價走勢圖，跟這波連續加碼/減碼期間疊圖對照。刻意做成
            # on-demand（選好股票、按按鈕才抓）而不是頁面一載入就對表格裡每一檔股票都各打
            # 一次TWSE——這頁的組合數不固定，一次性把它們全部抓過一輪對TWSE跟頁面載入速度
            # 都不必要，比照「個股查詢」頁既有的作法，只在使用者實際想看時才即時抓一檔。
            st.markdown("---")
            st.subheader("📉 個股股價走勢對照")
            st.caption(f"選擇一檔股票，查看最近股價走勢，並標示出這波持續{change_label}的期間，"
                       "快速看出股價有沒有跟著這波布局反應")
            stock_options = filtered[["股票代號", "股票名稱"]].drop_duplicates().copy()
            stock_options["標籤"] = stock_options["股票代號"] + " " + stock_options["股票名稱"].astype(str)
            picked_label = st.selectbox(
                "選擇股票", stock_options["標籤"].tolist(), key=f"price_pick_{change_label}"
            )
            if picked_label:
                picked_code = picked_label.split(" ")[0]
                streak_days_for_pick = int(filtered.loc[filtered["股票代號"] == picked_code, days_col].max())
                if st.button(f"載入 {picked_label} 股價走勢", key=f"load_price_btn_{change_label}"):
                    with st.spinner("正在抓取股價歷史資料..."):
                        from price_fetcher import get_stock_price_history
                        hist = get_stock_price_history(picked_code)
                    if hist.empty:
                        st.warning("暫時抓不到這檔股票的股價歷史資料，可能是TWSE暫時無法連線，稍後再試")
                    else:
                        hist_plot = hist.tail(40).copy()  # 近40個交易日，涵蓋streak期間再往前多留一些對照
                        fig = px.line(hist_plot, x="日期", y="收盤價", markers=True)
                        n_mark = min(streak_days_for_pick + 1, len(hist_plot))
                        if n_mark >= 2:
                            mark_start = hist_plot["日期"].iloc[-n_mark]
                            mark_end = hist_plot["日期"].iloc[-1]
                            fig.add_vrect(
                                x0=mark_start, x1=mark_end,
                                fillcolor=bar_color, opacity=0.15, line_width=0,
                                annotation_text=f"持續{change_label}期間", annotation_position="top left",
                            )
                        fig.update_layout(
                            height=380, plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                            margin=dict(l=40, r=20, t=30, b=30),
                        )
                        st.plotly_chart(fig, use_container_width=True)
                        st.caption("💡 標示區間是依連續天數往回框選最近的交易日，僅為概略對照——"
                                   "ETF申報揭露的持股數跟股價揭露時間可能有些微落差，僅供參考，"
                                   "不是逐日精確對應。")

    st.markdown("---")
    st.caption("💡 這是籌碼面「持續性」訊號，跟「多方驗證名單」的當日評分是互補角度："
               "評分反映「今天綜合表現如何」，這裡反映「過去這段期間有沒有被持續性布局或出貨」，"
               "兩者一起看更完整。")


# ══════════════════════════════════════════════════════════════
# 頁面：手動籌碼分析（2026-09-16新增，2026-09-23併入籌碼總覽並改名）
# 2026-09-23：原名「券商分點分析」，因為新增支援籌碼總覽截圖（外資/投信/自營/
# 法人、融資/融券、大戶/散戶、主力、董監），涵蓋範圍不再只是分點，所以改名成
# 「手動籌碼分析」。注意：只有這裡的頁面顯示標籤改了，Google Sheets儲存分頁名稱
# SHEET_BROKER_ANALYSIS仍是"券商分點分析"（broker_branch_analyzer.py），刻意保留
# 不改，避免既有歷史分析紀錄的資料遷移風險——請勿手動把Sheets的分頁名稱改成跟
# 這裡的新標籤一致，否則load_broker_branch_history()/save_broker_branch_analysis()
# 會找不到這張分頁。
# ══════════════════════════════════════════════════════════════

elif page == "手動籌碼分析":
    st.title("🔍 手動籌碼分析")

    from broker_branch_analyzer import ANALYSIS_TYPE_BROKER_BRANCH, ANALYSIS_TYPE_PATTERN

    bb_analysis_type = st.radio(
        "分析類型", [ANALYSIS_TYPE_BROKER_BRANCH, ANALYSIS_TYPE_PATTERN],
        horizontal=True, key="bb_analysis_type",
    )

    if bb_analysis_type == ANALYSIS_TYPE_PATTERN:
        st.caption("上傳K線走勢圖截圖，由AI辨識箱型整理/軌道線突破/頭肩頂底/W底M頭等古典價格型態")
        st.info(
            "💡 型態辨識需要的截圖：**只需要一張乾淨、完整連續的K線價格走勢圖**"
            "（建議涵蓋2~3個月以上，太短看不出箱型整理/頭肩頂底/W底M頭這類需要時間"
            "醞釀的型態），如果App一張畫面裝不下，最多再補1~2張（最多3張）。\n\n"
            "不需要成交量/KD/MACD等技術指標截圖——這些系統已經有即時資料，分析完成後"
            "會自動帶出來並排顯示，不用你額外截圖，也避免AI從圖片估測不準。\n\n"
            "⚠️ 如果你的App會把走勢圖跟指標面板切成分開區塊，請只上傳乾淨的走勢圖"
            "那一塊，不要連被切開的指標區塊也傳上來，避免AI誤判成不連續的型態。"
        )
    else:
        st.caption("上傳分點/技術指標/籌碼總覽等截圖，由AI判讀籌碼動向，輔助判斷進場時機")
        st.info(
            "💡 這個功能不會自動幫所有股票抓這些資料——分點資料TWSE官方查詢系統有CAPTCHA"
            "擋自動化，第三方資料商（FinMind）雖然有分點資料但需要額外付費訂閱且涵蓋範圍"
            "未確認；大戶/散戶、董監目前也還沒自動化；「主力」則是券商App專屬的proprietary"
            "指標，本來就沒有公開資料源可以抓。所以做成「你截圖、AI幫你判讀」的手動工具："
            "券商App（例如Fugle、玩股網等）查好某檔股票的分點進出、技術指標，或「籌碼總覽」"
            "頁面後，把畫面截圖上傳到這裡即可，可以混合上傳不同類型的截圖。"
        )

    if not os.environ.get("ANTHROPIC_API_KEY"):
        st.warning(
            "⚠️ 尚未設定 ANTHROPIC_API_KEY，這個頁面無法呼叫AI分析。"
            "請在 Streamlit Cloud 的 Secrets 設定裡加入 ANTHROPIC_API_KEY"
            "（跟 Cloud Run Job 用同一把 Key，見 .streamlit/secrets.toml.template）。"
        )

    col_code, col_name = st.columns(2)
    with col_code:
        bb_code = st.text_input("股票代號", placeholder="例如：2308", key="bb_stock_code")
    with col_name:
        bb_name = st.text_input("股票名稱（選填）", placeholder="例如：台達電", key="bb_stock_name")

    from broker_branch_analyzer import MAX_ANALYSIS_IMAGES, MAX_PATTERN_IMAGES

    # 2026-10-01新增：型態辨識只需要少量乾淨的走勢圖，上限用MAX_PATTERN_IMAGES
    # （比籌碼分析的MAX_ANALYSIS_IMAGES低很多），避免使用者沿用籌碼分析的習慣
    # 一次塞很多張不相干的截圖進來
    bb_effective_max = MAX_PATTERN_IMAGES if bb_analysis_type == ANALYSIS_TYPE_PATTERN else MAX_ANALYSIS_IMAGES

    # 2026-10-06新增：籌碼分析模式下，同一批上傳的圖片常常本來就會混到走勢圖截圖，
    # 使用者不想為了型態辨識再重傳一次。勾選後會額外跑一次型態辨識，用同一批圖片，
    # AI靠build_pattern_recognition_prompt()既有的保守設計自動忽略跟型態無關的
    # 截圖（不強行分析），不需要使用者自己標記哪幾張是走勢圖。只在籌碼分析模式下
    # 顯示這個勾選框——如果使用者本來就直接選「型態辨識」模式，代表上傳的本來就是
    # 走勢圖，不需要反向勾選同時做籌碼分析。
    bb_also_pattern = False
    if bb_analysis_type == ANALYSIS_TYPE_BROKER_BRANCH:
        bb_also_pattern = st.checkbox(
            "☑️ 同時做型態辨識（用同一批圖片，不用重傳）",
            key="bb_also_pattern",
            help="如果這批截圖裡也包含走勢圖，勾選後會額外用這批圖片跑一次型態辨識，"
                 "AI會自動忽略跟型態辨識無關的截圖（籌碼表格/技術指標數字等），兩種"
                 "分析結果各自存成一筆歷史紀錄。會多呼叫一次AI，費用跟著加倍。",
        )

    # 2026-09-23再追加：使用者反映截圖通常要分好幾次才截得齊（分點統計/走勢＋技術
    # 指標＋籌碼總覽近5日/近5週，一檔股票實測常常要準備到6~8張），一次file_uploader
    # 選取視窗不一定能一次選齊。改成「累積上傳清單」：每次選檔後按「加入清單」，
    # 加進session_state持續累積，可以分好幾次選、也可以個別移除某一張，湊齊了才按
    # 「AI分析」一次送出。file_uploader用遞增的key版本號重置控件本身——Streamlit的
    # 元件是用key識別狀態，換一個key等於給一個全新的空白選取狀態，是官方建議的
    # 「清空上傳控件」作法（沒有st.file_uploader.clear()這種API）。
    if "bb_pending_images" not in st.session_state:
        st.session_state.bb_pending_images = []  # [{"name":..., "bytes":...}, ...]
    if "bb_uploader_ver" not in st.session_state:
        st.session_state.bb_uploader_ver = 0

    pending = st.session_state.bb_pending_images
    st.caption(f"📋 目前清單：{len(pending)}/{bb_effective_max} 張（可分多次加入，湊齊再按下面「AI分析」）")

    new_imgs = st.file_uploader(
        "選擇截圖加入清單（分點統計/走勢、技術指標、籌碼總覽皆可混合，可一次選多張）",
        type=["png", "jpg", "jpeg"], key=f"bb_upload_{st.session_state.bb_uploader_ver}",
        accept_multiple_files=True,
    )

    col_add, col_clear = st.columns([1, 1])
    with col_add:
        if st.button("➕ 加入清單", disabled=not new_imgs, use_container_width=True):
            room_left = bb_effective_max - len(pending)
            if room_left <= 0:
                st.warning(f"清單已達上限{bb_effective_max}張，請先移除幾張再加入新的")
            else:
                to_add = new_imgs[:room_left]
                for _f in to_add:
                    pending.append({"name": _f.name, "bytes": _f.getvalue()})
                if len(new_imgs) > room_left:
                    st.warning(f"清單只剩{room_left}個空位，只加入了前{room_left}張，"
                               f"其餘的請先移除清單裡的舊圖後再重新選取加入")
                st.session_state.bb_uploader_ver += 1  # 重置上傳控件，避免同一批被重複加入
                st.rerun()
    with col_clear:
        if st.button("🗑️ 清空清單", disabled=not pending, use_container_width=True):
            st.session_state.bb_pending_images = []
            st.session_state.bb_uploader_ver += 1
            st.rerun()

    if pending:
        _n_cols = min(len(pending), 4)
        preview_cols = st.columns(_n_cols)
        for _i, _item in enumerate(pending):
            with preview_cols[_i % _n_cols]:
                st.image(_item["bytes"], caption=_item["name"], width=200)
                if st.button("移除", key=f"bb_remove_{_i}"):
                    st.session_state.bb_pending_images.pop(_i)
                    st.rerun()

    if st.button("🤖 AI 分析", type="primary", disabled=(not pending or not bb_code.strip())):
        from broker_branch_analyzer import (
            analyze_broker_branch_screenshot, analyze_chart_pattern_screenshot,
            save_broker_branch_analysis, load_broker_branch_history,
        )

        with st.spinner("Claude 正在判讀截圖，請稍候（圖片較多時可能需要30~60秒，勾選同時型態辨識會更久）..."):
            image_bytes_list = [item["bytes"] for item in pending]
            try:
                _ss_for_history = get_spreadsheet()
                _hist_df = load_broker_branch_history(
                    _ss_for_history, stock_code=bb_code.strip(), analysis_type=bb_analysis_type
                )
                recent_history = _hist_df.head(3).iloc[::-1].to_dict("records") if not _hist_df.empty else None
            except Exception:
                recent_history = None
            if bb_analysis_type == ANALYSIS_TYPE_PATTERN:
                analysis = analyze_chart_pattern_screenshot(
                    image_bytes_list, bb_code.strip(), bb_name.strip(), recent_history=recent_history
                )
                pattern_analysis = None
            else:
                analysis = analyze_broker_branch_screenshot(
                    image_bytes_list, bb_code.strip(), bb_name.strip(), recent_history=recent_history
                )
                pattern_analysis = None
                if bb_also_pattern:
                    try:
                        _pattern_hist_df = load_broker_branch_history(
                            _ss_for_history, stock_code=bb_code.strip(), analysis_type=ANALYSIS_TYPE_PATTERN
                        )
                        _pattern_recent_history = (
                            _pattern_hist_df.head(3).iloc[::-1].to_dict("records")
                            if not _pattern_hist_df.empty else None
                        )
                    except Exception:
                        _pattern_recent_history = None
                    pattern_analysis = analyze_chart_pattern_screenshot(
                        image_bytes_list, bb_code.strip(), bb_name.strip(),
                        recent_history=_pattern_recent_history, max_images=MAX_ANALYSIS_IMAGES,
                    )

        if not analysis:
            st.error("分析失敗，可能是AI回應逾時或圖片無法判讀，請重試一次；若持續失敗請確認上方的ANTHROPIC_API_KEY設定。")
        else:
            st.success("分析完成")
            if bb_also_pattern:
                st.markdown(f"**📊 {bb_analysis_type}**")
            st.markdown(analysis)

            if bb_also_pattern:
                st.markdown("---")
                if pattern_analysis:
                    st.markdown(f"**📐 {ANALYSIS_TYPE_PATTERN}（同時分析，使用同一批圖片）**")
                    st.markdown(pattern_analysis)
                else:
                    st.caption("⚠️ 型態辨識未能產出結果（可能AI回應逾時，或這批圖片裡沒有找到可判讀的走勢圖），"
                               "可以晚點單獨切換到「型態辨識」模式重新分析")

            # 2026-10-01新增：型態辨識時，在AI判讀旁邊附上系統既有的技術面資料當
            # 佐證（量能/KD/MACD/支撐壓力/K線型態），直接查「多方驗證名單」既有
            # 欄位，不靠AI從截圖估測——這些資料只在該股票仍在「多方驗證名單」
            # 追蹤範圍內才查得到，清單外的自選股查無資料時會明講，不會假裝有
            # 2026-10-06調整：同時分析模式下，只要型態辨識真的有產出結果，也一併顯示
            if bb_analysis_type == ANALYSIS_TYPE_PATTERN or (bb_also_pattern and pattern_analysis):
                try:
                    _multi_df = load_sheet(SHEET_MULTI)
                    _match = (_multi_df[_multi_df["股票代號"].astype(str) == bb_code.strip()]
                              if not _multi_df.empty else pd.DataFrame())
                except Exception:
                    _match = pd.DataFrame()
                if _match.empty:
                    st.caption("📊 系統既有資料：不在「多方驗證名單」追蹤範圍內，查無現成資料可對照")
                else:
                    _row = _match.iloc[0]
                    _snapshot_items = [
                        ("量能訊號", _row.get("量能訊號")), ("量能比", _row.get("量能比")),
                        ("KD訊號", _row.get("KD訊號")), ("MACD訊號", _row.get("MACD訊號")),
                        ("支撐價", _row.get("支撐價")), ("壓力價", _row.get("壓力價")),
                        ("價格位置", _row.get("價格位置")), ("K線型態", _row.get("K線型態")),
                    ]
                    _snapshot_text = "　".join(
                        f"{k}: {v}" for k, v in _snapshot_items if str(v) not in ("None", "", "nan")
                    )
                    if _snapshot_text:
                        st.caption(f"📊 系統既有資料（{_row.get('資料日期', '')}）：{_snapshot_text}")
                    else:
                        st.caption("📊 系統既有資料：目前沒有可顯示的技術面欄位")

            try:
                ss = get_spreadsheet()
                today_str = datetime.now().strftime("%Y-%m-%d")
                save_broker_branch_analysis(
                    ss, bb_code.strip(), bb_name.strip(), analysis, today_str, analysis_type=bb_analysis_type
                )
                if bb_also_pattern and pattern_analysis:
                    save_broker_branch_analysis(
                        ss, bb_code.strip(), bb_name.strip(), pattern_analysis, today_str,
                        analysis_type=ANALYSIS_TYPE_PATTERN,
                    )
                st.caption("✅ 已存檔，可在下方「歷史分析紀錄」查看")
                st.cache_data.clear()
            except Exception as e:
                st.caption(f"⚠️ 分析結果存檔失敗（不影響上面顯示的分析內容）: {e}")
            # 分析成功送出後清空清單，避免下次不小心對同一批圖重複分析、或誤加到
            # 下一檔股票的分析裡；失敗時刻意不清空，讓使用者不用重新截圖/重新選取
            st.session_state.bb_pending_images = []
            st.session_state.bb_uploader_ver += 1

    st.markdown("---")
    st.subheader("📜 歷史分析紀錄")
    col_hf1, col_hf2 = st.columns(2)
    with col_hf1:
        hist_filter = st.text_input("篩選股票代號（留空顯示全部）", placeholder="例如：2308", key="bb_hist_filter")
    with col_hf2:
        hist_type_filter = st.selectbox(
            "篩選分析類型", ["全部", ANALYSIS_TYPE_BROKER_BRANCH, ANALYSIS_TYPE_PATTERN], key="bb_hist_type_filter"
        )
    try:
        from broker_branch_analyzer import load_broker_branch_history
        ss = get_spreadsheet()
        _hist_type_arg = None if hist_type_filter == "全部" else hist_type_filter
        hist_df = load_broker_branch_history(ss, stock_code=hist_filter.strip() or None, analysis_type=_hist_type_arg)
        if hist_df.empty:
            st.caption("尚無歷史分析紀錄")
        else:
            for _, r in hist_df.iterrows():
                _type_label = r.get("分析類型", ANALYSIS_TYPE_BROKER_BRANCH)
                with st.expander(f"📅 {r.get('日期','')}　{r.get('股票代號','')} {r.get('股票名稱','')}　"
                                  f"[{_type_label}]　（上傳於 {r.get('上傳時間','')}）"):
                    st.markdown(r.get("AI分析", ""))
    except Exception as e:
        st.caption(f"讀取歷史紀錄失敗: {e}")