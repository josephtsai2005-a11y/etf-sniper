"""
main.py v2
整合新版 fetcher（etfinfo.tw）+ analyzer + sheets_writer
Cloud Run Jobs 執行入口
"""
import os
import pandas as pd
import sys
import logging
from datetime import datetime

from etf_registry import refresh_industry_classification

# 確保 src 目錄在 path 中
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytz
from fetcher import fetch_all_etfs, aggregate_smart_money, get_last_trading_date, get_tracked_etf_list
from price_fetcher import enrich_with_prices, get_stock_price_single
from diff_analyzer import load_history_from_sheets, compute_daily_diff, compute_fund_flow, aggregate_stock_diff
from news_fetcher import fetch_all_news, tag_articles, auto_extract_hot_words
from institutional_fetcher import fetch_batch_institutional, compute_institutional_signal, cross_with_etf
from fundamental_fetcher import fetch_batch_fundamental
from trends_fetcher import fetch_all_trends, compute_trends_signal, cross_news_and_trends
from keyword_generator import get_dynamic_trend_keywords
from ai_analyzer import generate_investment_report, write_ai_report_to_sheets, generate_stock_keywords, analyze_news_impact
from topic_analyzer import build_topic_overview, ai_analyze_topic_overview, write_topic_overview_to_sheets
from us_market_fetcher import fetch_all_us_market, format_us_market_for_ai, get_market_sentiment_summary
from trend_analyzer import compute_keyword_timeseries, compute_trend_report, match_keywords_to_stocks
from sheets_writer import get_client, get_or_create_spreadsheet
from keyword_generator import get_or_generate_keyword_map
from backtest_tracker import record_daily_snapshot, backfill_returns
from analyzer import run_analysis
from margin_fetcher import fetch_margin_for_stocks
from retry_utils import retry_sheets_write

def now_tw():
    return datetime.now(pytz.timezone("Asia/Taipei"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
log = logging.getLogger(__name__)

SPREADSHEET_ID   = os.environ.get("SPREADSHEET_ID", "")
SERPAPI_KEY      = os.environ.get("SERPAPI_KEY", "")
CREDENTIALS_PATH = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
LINE_TOKEN        = os.environ.get("LINE_NOTIFY_TOKEN", "")
ALPHA_VANTAGE_KEY = os.environ.get("ALPHA_VANTAGE_KEY", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
# 交易日判斷：15:30 前用前一個交易日，15:30 後用今日
import pytz as _pytz
from datetime import timedelta
_tw_now = __import__("datetime").datetime.now(_pytz.timezone("Asia/Taipei"))
if _tw_now.hour < 15 or (_tw_now.hour == 15 and _tw_now.minute < 30):
    _trade_day = _tw_now - timedelta(days=1)
    # 若前一天是週日(6)或週一(0)要再往前
    while _trade_day.weekday() >= 5:
        _trade_day -= timedelta(days=1)
else:
    _trade_day = _tw_now
_today_str = _trade_day.strftime("%Y%m%d")
TRADE_DATE = os.environ.get("TRADE_DATE", _today_str)
RUN_MODE = os.environ.get("RUN_MODE", "core")  # core | inst | news | ai | etf_scan | weekly_review


def send_line_notify(message: str):
    if not LINE_TOKEN:
        return
    import requests
    try:
        requests.post(
            "https://notify-api.line.me/api/notify",
            headers={"Authorization": f"Bearer {LINE_TOKEN}"},
            data={"message": message},
            timeout=10,
        )
        log.info("LINE 通知已送出")
    except Exception as e:
        log.warning(f"LINE 通知失敗: {e}")


def write_smart_money_to_sheets(ss, smart_df, trade_date: str):
    """
    將聰明錢名單寫入 Google Sheets 專用分頁（含重試保護）。
    這是每日核心輸出，前面已經花時間抓34檔ETF+聰明錢聚合+股價才算出這份清單，
    如果只因為一次網路瞬斷就整份放棄重跑，成本很高，所以clear()+寫入整段包進重試裡，
    只有判斷為暫時性錯誤（連線中斷等）才重試，認證/權限這類重試也沒用的錯誤直接放棄。
    """
    import gspread

    SHEET_SMART = "聰明錢名單"
    SHEET_RAW   = "盤後原始數據庫"

    existing = [ws.title for ws in ss.worksheets()]

    # 建立分頁（若不存在）
    for name in [SHEET_SMART, SHEET_RAW]:
        if name not in existing:
            ss.add_worksheet(title=name, rows=3000, cols=20)
            log.info(f"建立分頁：{name}")

    ws_smart = ss.worksheet(SHEET_SMART)

    header_row = [f"⚡ 聰明錢名單 {trade_date}　更新：{now_tw().strftime('%H:%M')}"]
    cols = ["排名", "股票代號", "股票名稱", "持有ETF數", "平均權重%", "訊號", "收盤價", "漲跌幅%",
        "MA5", "MA10", "MA20", "站上MA20", "均線排列", "連續站上月線天數", "量能比",
        "成交量", "持股市值(萬)", "持有ETF清單", "技術指標狀態"]
    available = [c for c in cols if c in smart_df.columns]
    rows = smart_df[available].fillna("").values.tolist()

    def _do_write():
        ws_smart.clear()
        ws_smart.append_row(header_row)
        ws_smart.append_row(available)
        ws_smart.append_rows(rows, value_input_option="USER_ENTERED")

    retry_sheets_write(_do_write, retries=2, label="聰明錢名單寫入")

    # 高分行標記顏色
    try:
        for i, (_, row) in enumerate(smart_df.iterrows(), start=3):
            n = row.get("持有ETF數", 0)
            if n >= 10:
                color = {"red": 0.88, "green": 1.0, "blue": 0.88}  # 深綠
            elif n >= 5:
                color = {"red": 1.0, "green": 0.95, "blue": 0.80}  # 淺黃
            else:
                continue
            ws_smart.format(f"A{i}:G{i}", {
                "backgroundColor": color,
                "textFormat": {"bold": n >= 10}
            })
    except Exception as e:
        log.warning(f"格式化失敗（不影響資料）: {e}")

    log.info(f"聰明錢名單寫入完成：{len(smart_df)} 檔 → {SHEET_SMART}")
    return ws_smart



def _write_fundamental_to_sheets(ss, fund_df, trade_date, retries: int = 2):
    """寫入基本面資料到 Sheets（含重試，避免偶發網路中斷導致抓到資料卻寫不進去）"""
    import time as _t

    SHEET_FUND = "基本面資料"

    title_row = [f"基本面資料 {trade_date}　更新：{now_tw().strftime('%H:%M')}"]
    all_rows = [title_row]

    if not fund_df.empty:
        cols = ["股票代號","資料來源","最新月份","月營收(億)","年增率%","月增率%","營收訊號","本益比","本益比訊號","基本面分數"]
        avail = [c for c in cols if c in fund_df.columns]
        all_rows.append(avail)
        rows = fund_df[avail].fillna("").values.tolist()
        all_rows.extend(rows)

    last_error = None
    for attempt in range(retries + 1):
        try:
            existing = [ws.title for ws in ss.worksheets()]
            if SHEET_FUND not in existing:
                ss.add_worksheet(title=SHEET_FUND, rows=500, cols=15)
            ws = ss.worksheet(SHEET_FUND)
            ws.clear()
            ws.append_rows(all_rows, value_input_option="USER_ENTERED")
            log.info(f"基本面資料 寫入完成")
            return
        except Exception as e:
            last_error = e
            if attempt < retries:
                log.warning(f"基本面資料寫入失敗，重試中（第{attempt+1}次）: {e}")
                _t.sleep(5)
                continue
            log.warning(f"基本面資料寫入失敗（已重試{retries}次，放棄本次寫入）: {e}")
            raise last_error


def _write_trends_to_sheets(ss, trends_df, cross_df, trade_date):
    """寫入 Google Trends 資料到 Sheets（含重試保護——SerpAPI是付費額度，寫入失敗等於白花一次額度）"""
    import time
    for sheet_name, df in [("散戶情緒", trends_df), ("題材位置", cross_df)]:
        existing = [ws.title for ws in ss.worksheets()]
        if sheet_name not in existing:
            ss.add_worksheet(title=sheet_name, rows=500, cols=15)
        ws = ss.worksheet(sheet_name)

        title_row = [f"{sheet_name} {trade_date}　更新：{now_tw().strftime('%H:%M')}"]
        cols = df.columns.tolist() if not df.empty else []
        rows = df.fillna("").values.tolist() if not df.empty else []

        def _do_write(ws=ws, title_row=title_row, cols=cols, rows=rows, df=df):
            ws.clear()
            ws.append_row(title_row)
            if not df.empty:
                time.sleep(5)
                ws.append_row(cols)
                time.sleep(3)
                ws.append_rows(rows, value_input_option="USER_ENTERED")

        try:
            retry_sheets_write(_do_write, retries=2, label=f"{sheet_name}寫入")
            log.info(f"{sheet_name} 寫入完成")
        except Exception as e:
            log.warning(f"{sheet_name} 寫入失敗（不影響主流程，但今天這張表資料遺失）: {e}")
        time.sleep(10)


def _write_institutional_to_sheets(ss, inst_df, cross_df, trade_date):
    """寫入三大法人資料到 Sheets（含重試保護，上游是逐檔股票分別抓取的批次法人/融資資料，耗時較高，
    不希望最後寫入這一步因為偶發網路問題就讓整批白抓）"""
    import time
    for sheet_name, df, cols in [
        ("三大法人", inst_df, ["排名","股票代號","外資買賣超","投信買賣超","自營買賣超","三大合計","買超法人數","法人訊號"]),
        ("多方驗證名單", cross_df, ["排名","股票代號","股票名稱","持有ETF數","買超法人數","法人訊號","綜合評分","多方驗證","三大合計","買超轉換率%","法人換手強度%","融資增減(張)","券資比%","融資訊號","籌碼矛盾","KD訊號","MACD訊號","背離警示","量能訊號","支撐價","壓力價","價格位置","K線型態","距離60日低點漲幅%","低點回溯提示","ATR%","技術面共振","收盤價","漲跌幅%","技術指標狀態","首次上榜日期","本波累積上榜天數","上榜資料不足提示"]),
    ]:
        existing = [ws.title for ws in ss.worksheets()]
        if sheet_name not in existing:
            ss.add_worksheet(title=sheet_name, rows=1000, cols=20)
        ws = ss.worksheet(sheet_name)

        avail = [c for c in cols if c in df.columns] if not df.empty else []
        title_row = [f"{sheet_name} {trade_date}　更新：{now_tw().strftime('%H:%M')}"]
        rows = df[avail].fillna("").values.tolist() if not df.empty else []

        def _do_write(ws=ws, title_row=title_row, avail=avail, rows=rows, df=df):
            ws.clear()
            ws.append_row(title_row)
            if not df.empty:
                time.sleep(2)
                ws.append_row(avail)
                ws.append_rows(rows, value_input_option="USER_ENTERED")

        try:
            retry_sheets_write(_do_write, retries=2, label=f"{sheet_name}寫入")
            log.info(f"{sheet_name} 寫入完成")
        except Exception as e:
            log.warning(f"{sheet_name} 寫入失敗（不影響主流程，但今天這張表資料遺失）: {e}")
        time.sleep(5)


def _write_news_to_sheets(ss, news_df, trade_date):
    """
    寫入新聞歷史庫（每日追加，含重試保護）。
    這個特別重要：main()裡新聞區塊的AI新聞影響分析、題材總覽、題材趨勢分析都排在這一步之後，
    同一個try/except包住，這裡如果失敗又沒有重試，會連帶讓後面幾個功能當天全部沒資料。
    """
    SHEET_NEWS = "新聞歷史庫"
    existing = [ws.title for ws in ss.worksheets()]
    if SHEET_NEWS not in existing:
        ss.add_worksheet(title=SHEET_NEWS, rows=50000, cols=15)
        log.info(f"建立分頁：{SHEET_NEWS}")

    ws = ss.worksheet(SHEET_NEWS)

    def _read_existing():
        return ws.get_all_values()

    all_vals = retry_sheets_write(_read_existing, retries=2, label="新聞歷史庫讀取")

    # 只保留有命中關鍵字的新聞（節省空間）
    tagged = news_df[news_df["關鍵字數"] > 0].copy() if "關鍵字數" in news_df.columns else news_df

    cols = ["抓取日期", "來源", "標題", "命中關鍵字", "發布時間", "連結"]
    avail = [c for c in cols if c in tagged.columns]
    need_header = not all_vals or all_vals == [[]]
    rows = tagged[avail].fillna("").values.tolist()

    def _do_write():
        if need_header:
            ws.append_row(avail)
        if rows:
            ws.append_rows(rows, value_input_option="USER_ENTERED")

    retry_sheets_write(_do_write, retries=2, label="新聞歷史庫寫入")
    log.info(f"新聞寫入：{len(rows)} 篇 → {SHEET_NEWS}")


def _load_news_history(ss, days: int = 14) -> pd.DataFrame:
    """讀取最近 N 天的新聞歷史"""
    try:
        ws = ss.worksheet("新聞歷史庫")
        all_vals = ws.get_all_values()
        if not all_vals or len(all_vals) < 2:
            return pd.DataFrame()
        df = pd.DataFrame(all_vals[1:], columns=all_vals[0])
        df = df[df.apply(lambda r: r.astype(str).str.strip().ne("").any(), axis=1)]

        if "抓取日期" in df.columns:
            dates = sorted(df["抓取日期"].unique())[-days:]
            df = df[df["抓取日期"].isin(dates)]
        return df
    except Exception as e:
        log.warning(f"讀取新聞歷史失敗: {e}")
        return pd.DataFrame()


def _write_trend_to_sheets(ss, trend_df, cross_df, trade_date):
    """寫入題材趨勢報告（含重試保護）"""
    for sheet_name, df in [("題材趨勢", trend_df), ("新聞×籌碼交叉(關鍵字版)", cross_df)]:
        existing = [ws.title for ws in ss.worksheets()]
        if sheet_name not in existing:
            ss.add_worksheet(title=sheet_name, rows=1000, cols=20)

        ws = ss.worksheet(sheet_name)

        title_row = [f"題材分析 {trade_date}　更新：{now_tw().strftime('%H:%M')}"]
        all_rows = [title_row]
        if not df.empty:
            all_rows.append(df.columns.tolist())
            all_rows.extend(df.fillna("").values.tolist())

        def _do_write(ws=ws, all_rows=all_rows):
            ws.clear()
            ws.append_rows(all_rows, value_input_option="USER_ENTERED")

        try:
            retry_sheets_write(_do_write, retries=2, label=f"{sheet_name}寫入")
            log.info(f"{sheet_name} 寫入完成")
        except Exception as e:
            log.warning(f"{sheet_name} 寫入失敗（不影響主流程，但今天這張表資料遺失）: {e}")

def _write_etf_strength_history(ss, stock_diff, trade_date):
    """把每日ETF力道資料追加寫入歷史分頁，供之後計算連續天數（含重試保護——
    這張表是累積歷史，某天漏寫會讓「連續加碼天數」計算在那天斷掉，值得重試救回來）"""
    SHEET = "ETF力道歷史"
    existing = [ws.title for ws in ss.worksheets()]
    if SHEET not in existing:
        ss.add_worksheet(title=SHEET, rows=20000, cols=10)
    ws = ss.worksheet(SHEET)

    all_vals = retry_sheets_write(lambda: ws.get_all_values(), retries=2, label="ETF力道歷史讀取")

    cols = ["股票代號","股票名稱","總變動張數","成交量","ETF力道%","加碼ETF數","減碼ETF數"]
    avail = [c for c in cols if c in stock_diff.columns]
    need_header = not all_vals or all_vals == [[]]

    rows = []
    for _, row in stock_diff[avail].fillna(0).iterrows():
        rows.append([trade_date] + row.tolist())

    def _do_write():
        if need_header:
            ws.append_row(["日期"] + avail)
        if rows:
            ws.append_rows(rows, value_input_option="USER_ENTERED")

    try:
        retry_sheets_write(_do_write, retries=2, label="ETF力道歷史寫入")
        log.info(f"ETF力道歷史追加完成：{len(rows)} 筆 ({trade_date})")
    except Exception as e:
        log.warning(f"ETF力道歷史追加失敗（不影響主流程，但今天連續加碼天數計算會少一天樣本）: {e}")

def _add_consecutive_days(ss, stock_diff, trade_date, lookback=10, retries=2):
    """計算每檔股票連續被淨加碼的天數"""
    for attempt in range(retries):
        try:
            ws = ss.worksheet("ETF力道歷史")
            all_vals = ws.get_all_values()
            if len(all_vals) < 2:
                stock_diff["連續加碼天數"] = 0
                return stock_diff

            headers = all_vals[0]
            hist_df = pd.DataFrame(all_vals[1:], columns=headers)
            hist_df["總變動張數"] = pd.to_numeric(hist_df["總變動張數"], errors="coerce").fillna(0)

            def count_consecutive(code):
                sub = hist_df[hist_df["股票代號"] == code].tail(lookback)
                sub = sub.sort_values("日期")
                count = 0
                for _, r in sub.iloc[::-1].iterrows():
                    if r["總變動張數"] > 0:
                        count += 1
                    else:
                        break
                return count

            stock_diff["連續加碼天數"] = stock_diff["股票代號"].apply(count_consecutive)
            return stock_diff
        except Exception as e:
            if attempt < retries - 1:
                log.warning(f"計算連續加碼天數失敗，重試中: {e}")
                time.sleep(3)
                continue
            else:
                log.warning(f"計算連續加碼天數失敗（不影響主流程）: {str(e)[:200]}")
                stock_diff["連續加碼天數"] = 0
                return stock_diff


def _write_diff_to_sheets(ss, stock_diff, diff_detail, trade_date):
    """寫入差異比對結果到 Google Sheets（含重試保護）"""
    SHEET_DIFF    = "今日訊號"
    SHEET_DETAIL  = "持股異動明細"

    existing = [ws.title for ws in ss.worksheets()]
    for name in [SHEET_DIFF, SHEET_DETAIL]:
        if name not in existing:
            ss.add_worksheet(title=name, rows=3000, cols=20)
            log.info(f"建立分頁：{name}")

    # 寫入今日訊號（聚合）
    ws_diff = ss.worksheet(SHEET_DIFF)
    header = [f"⚡ 今日訊號 {trade_date}　更新：{now_tw().strftime('%H:%M')}"]
    all_diff_rows = [header]

    if not stock_diff.empty:
        cols = ["排名","股票代號","股票名稱","主要狀態",
        "加碼ETF數","減碼ETF數","新增ETF數","清倉ETF數",
        "總變動張數","ETF力道%","連續加碼天數","平均權重變動%","總資金動向","收盤價"]
        available = [c for c in cols if c in stock_diff.columns]
        all_diff_rows.append(available)
        rows = stock_diff[available].fillna("").values.tolist()
        all_diff_rows.extend(rows)

    retry_sheets_write(
        lambda: (ws_diff.clear(), ws_diff.append_rows(all_diff_rows, value_input_option="USER_ENTERED")),
        retries=2, label="今日訊號寫入",
    )

    # 格式化加碼/減碼行（改用 batch_format，1 次 API 呼叫取代逐列呼叫）
    if not stock_diff.empty:
        try:
            formats = []
            for i, (_, row) in enumerate(stock_diff.iterrows(), start=3):
                status = row.get("主要狀態", "")
                if "加碼" in status or "新增" in status:
                    color = {"red": 0.88, "green": 1.0, "blue": 0.88}
                elif "減碼" in status or "清倉" in status:
                    color = {"red": 1.0, "green": 0.88, "blue": 0.88}
                else:
                    continue
                formats.append({
                    "range": f"A{i}:K{i}",
                    "format": {"backgroundColor": color}
                })
            if formats:
                ws_diff.batch_format(formats)
        except Exception as e:
            log.warning(f"格式化失敗: {e}")

    log.info(f"今日訊號寫入完成 → {SHEET_DIFF}")

    # 寫入異動明細
    ws_detail = ss.worksheet(SHEET_DETAIL)
    all_detail_rows = None
    if not diff_detail.empty:
        detail_cols = ["股票代號","股票名稱","ETF代碼","狀態",
                       "持股數_今","持股數_昨","變動張數","資金動向(萬)","今日","昨日"]
        avail = [c for c in detail_cols if c in diff_detail.columns]
        all_detail_rows = [avail]
        rows = diff_detail[avail].fillna("").values.tolist()
        all_detail_rows.extend(rows)

    def _do_write_detail():
        ws_detail.clear()
        if all_detail_rows:
            ws_detail.append_rows(all_detail_rows, value_input_option="USER_ENTERED")

    try:
        retry_sheets_write(_do_write_detail, retries=2, label="異動明細寫入")
        log.info(f"異動明細寫入完成 → {SHEET_DETAIL}")
    except Exception as e:
        log.warning(f"異動明細寫入失敗（不影響主流程，但今天這張表資料遺失）: {e}")


def _write_streak_sheet(ss, sheet_name: str, streak_df, trade_date: str):
    """2026-09-10新增：把compute_consecutive_accumulation()／compute_consecutive_distribution()
    算出來的(股票,ETF)連續加碼/減碼結果寫入指定分頁，抽成共用函式，避免「ETF連續加碼追蹤」
    「ETF連續減碼追蹤」兩張表各自維護一份幾乎一樣的清空+標題+寫入邏輯。"""
    existing_sheets = [w.title for w in ss.worksheets()]
    if sheet_name not in existing_sheets:
        ws_streak = ss.add_worksheet(title=sheet_name, rows=200, cols=10)
    else:
        ws_streak = ss.worksheet(sheet_name)

    def _do_write_streak(ws_streak=ws_streak, streak_df=streak_df):
        ws_streak.clear()
        ws_streak.append_row([f"{sheet_name} {trade_date}"])
        ws_streak.append_row(streak_df.columns.tolist())
        ws_streak.append_rows(streak_df.fillna("").values.tolist(), value_input_option="USER_ENTERED")

    retry_sheets_write(_do_write_streak, retries=2, label=f"{sheet_name}寫入")

def _write_sector_flow_sheet(ss, sector_flow_df, trade_date: str):
    """2026-11-17新增：寫入compute_etf_sector_flow()算出的「ETF產業資金流」排行，
    跟_write_streak_sheet()共用同一套簡單的清空+標題+欄名+資料寫入模式。"""
    sheet_name = "ETF產業資金流"
    existing_sheets = [w.title for w in ss.worksheets()]
    if sheet_name not in existing_sheets:
        ws = ss.add_worksheet(title=sheet_name, rows=200, cols=10)
    else:
        ws = ss.worksheet(sheet_name)

    def _do_write(ws=ws, sector_flow_df=sector_flow_df):
        ws.clear()
        ws.append_row([f"{sheet_name} {trade_date}"])
        ws.append_row(sector_flow_df.columns.tolist())
        ws.append_rows(sector_flow_df.fillna("").values.tolist(), value_input_option="USER_ENTERED")

    retry_sheets_write(_do_write, retries=2, label=f"{sheet_name}寫入")

def main():
    log.info(f"===== ETF 狙擊系統啟動 | {TRADE_DATE} =====")

    if not SPREADSHEET_ID:
        log.error("缺少 SPREADSHEET_ID 環境變數")
        sys.exit(1)
    if not CREDENTIALS_PATH:
        log.error("缺少 GOOGLE_APPLICATION_CREDENTIALS 環境變數")
        sys.exit(1)

    # ── RUN_MODE=etf_scan：季度ETF清單掃描（2026-09-11新增）──────────────
    # 獨立的Cloud Run Job，由Cloud Scheduler每季觸發一次，跟每天16:45的daily job是
    # 完全不同的流程（不抓持股、不做聰明錢聚合），只做「掃描市場上現有的主動式ETF、
    # 跟目前追蹤中的清單比對、新的直接加入追蹤、幫全部追蹤中的ETF標註近期績效」，
    # 結果寫進獨立的「ETF清單管理」分頁。完成或失敗都直接return，不會往下跑到抓持股
    # 那一段（那一段假設RUN_MODE是core/inst/news/ai其中之一）。
    if RUN_MODE == "etf_scan":
        log.info("RUN_MODE=etf_scan，執行季度ETF清單掃描（不執行每日持股抓取流程）...")
        try:
            client = get_client(CREDENTIALS_PATH)
            ss = get_or_create_spreadsheet(client, SPREADSHEET_ID)
            from etf_registry import run_quarterly_etf_scan
            run_quarterly_etf_scan(ss)
            log.info("季度ETF清單掃描完成")

            # 2026-11-17新增：產業分類快取，跟季度ETF掃描同一週期更新，供「ETF產業資金流」
            # （每日core流程）使用。獨立try/except，這裡失敗不影響上面季度ETF掃描的結果。
            try:
                refresh_industry_classification(ss)
            except Exception as e:
                log.warning(f"產業分類快取更新失敗（不影響季度ETF掃描本身）: {e}")
                
        except Exception as e:
            log.error(f"季度ETF清單掃描失敗: {e}")
            import traceback
            log.debug(traceback.format_exc())
            sys.exit(1)
        log.info("===== 全部完成 =====")
        return

    # -- RUN_MODE=weekly_review：每週回顧（2026-12-12新增）--------------
    # 獨立的Cloud Run Job，由Cloud Scheduler每週六06:00台北時間觸發一次，跟每天
    # 16:45的daily job完全不同的流程（不抓持股、不做聰明錢聚合），只做「把這週五
    # vs上週五的ETF持股原始快照拿來重新跑一次既有的diff/彙總管線，算出一週淨變化」，
    # 詳見src/weekly_review.py跟claude/feature_20261212_weekly_review.md。完成或
    # 失敗都直接return，不會往下跑到抓持股那段邏輯（那段假設RUN_MODE是
    # core/inst/news/ai/etf_scan其中之一）。
    if RUN_MODE == "weekly_review":
        log.info("RUN_MODE=weekly_review，執行每週回顧（不執行每日持股抓取流程）...")
        try:
            client = get_client(CREDENTIALS_PATH)
            ss = get_or_create_spreadsheet(client, SPREADSHEET_ID)
            from weekly_review import run_weekly_review
            produced = run_weekly_review(ss, TRADE_DATE)
            if produced:
                log.info("每週回顧產生完成")
            else:
                log.info("本次無法產生每週回顧（資料不足或無變動，詳見上方log）")
        except Exception as e:
            log.error(f"每週回顧執行失敗: {e}")
            import traceback
            log.debug(traceback.format_exc())
            sys.exit(1)
        log.info("===== 全部完成 =====")
        return

    # ── 階段一：採集追蹤中的主動式 ETF ──────────────────────────────
    # 2026-09-11修改：改用get_tracked_etf_list()動態決定要抓哪些ETF代號，不再只認
    # fetcher.py裡寫死的ETF_LIST常數——這是季度掃描（RUN_MODE=etf_scan）新增的ETF能夠
    # 「直接自動加入追蹤」的關鍵，如果這裡還是只抓ETF_LIST，季度掃描把新代號寫進
    # 「ETF清單管理」分頁也不會有任何實際效果。任何原因讀不到清單都會安全退回ETF_LIST，
    # 不影響現有25檔ETF的每日抓取。
    # -- RUN_MODE=gap_analysis：題材缺口分析（2026-12-23新增，一次性診斷工具，非常態排程）--
    # 不是排程功能，是針對特定股票代號清單，直接從「盤後原始數據庫」全歷史回答「這幾檔
    # 股票哪一天第一次被我們追蹤的ETF買進」，繞過關鍵字比對系統——像「資安」這種目前
    # 完全沒有關鍵字覆蓋（STOCK_KEYWORD_MAP／SEED_THEMES都沒有）的題材，新聞比對系統
    # 看不到任何東西，但ETF實際持股資料不受這個限制。透過GAP_CODES環境變數（逗號分隔
    # 股票代號）指定要查的清單，沒有設定時預設查一組資安概念股清單（20檔，來源：2026年
    # 下半年媒體整理的資安概念股名單）。結果只寫進log，不寫入Sheets（純查詢，不是
    # 常態累積的資料）。完成或失敗都直接return，不會往下跑到抓持股那段邏輯。
    if RUN_MODE == "gap_analysis":
        log.info("RUN_MODE=gap_analysis，執行題材缺口分析（不執行每日持股抓取流程）...")
        try:
            client = get_client(CREDENTIALS_PATH)
            ss = get_or_create_spreadsheet(client, SPREADSHEET_ID)
            from diff_analyzer import find_first_entry_dates

            default_codes = (
                "2453,2468,2471,2480,3029,4953,5212,6112,6148,6183,"
                "6214,6561,6590,6689,6690,6791,6811,6865,7765,7767"
            )
            codes_raw = os.environ.get("GAP_CODES", default_codes)
            candidate_codes = [c.strip() for c in codes_raw.split(",") if c.strip()]

            result_df = find_first_entry_dates(ss, candidate_codes, max_lookback_days=400)
            if result_df.empty:
                log.info("缺口分析：查無資料")
            else:
                log.info(f"缺口分析結果（共 {len(result_df)} 檔候選股票）：")
                for _, row in result_df.iterrows():
                    log.info(
                        f"  {row['股票代號']} {row['股票名稱']} | "
                        f"首次出現日期={row['首次出現日期']} | "
                        f"首次持有ETF={row['首次持有ETF代碼']} | "
                        f"目前是否仍持有={row['目前是否仍持有']} | "
                        f"歷史上曾持有ETF數={row['歷史上曾持有ETF數']} | "
                        f"資料涵蓋起始日={row['資料涵蓋起始日']}"
                    )
        except Exception as e:
            log.error(f"題材缺口分析失敗: {e}")
            import traceback
            log.debug(traceback.format_exc())
            sys.exit(1)
        log.info("===== 全部完成 =====")
        return

    from fetcher import get_tracked_etf_list
    _list_client = get_client(CREDENTIALS_PATH)
    _list_ss = get_or_create_spreadsheet(_list_client, SPREADSHEET_ID)
    tracked_etf_codes = get_tracked_etf_list(_list_ss)
    log.info(f"[1/3] 抓取 {len(tracked_etf_codes)} 檔追蹤中的主動式 ETF 持股...")

    if RUN_MODE in ("inst", "news"):
        # inst/news 模式：直接從 Sheets 讀取今日資料，不重新抓取
        log.info(f"RUN_MODE={RUN_MODE}，從 Sheets 讀取今日資料...")
        raw_df = load_history_from_sheets(_list_ss, days=1)
        raw_df = raw_df[raw_df["抓取時間"] == TRADE_DATE].copy() if not raw_df.empty else pd.DataFrame()
        if raw_df.empty:
            log.warning(f"Sheets 無 {TRADE_DATE} 資料，改為重新抓取")
            raw_df = fetch_all_etfs(TRADE_DATE, etf_codes=tracked_etf_codes)
    else:
        raw_df = fetch_all_etfs(TRADE_DATE, etf_codes=tracked_etf_codes)

    if raw_df.empty:
        msg = f"[{TRADE_DATE}] 無資料（可能非交易日）"
        log.warning(msg)
        send_line_notify(f"\n⚠️ {msg}")
        sys.exit(0)

    log.info(f"採集完成：{len(raw_df)} 筆持股記錄")

    # ── 階段二：聰明錢聚合分析 ──────────────────────────────
    log.info("[2/3] 執行聰明錢聚合分析...")
    smart_df = aggregate_smart_money(raw_df)

    if smart_df.empty:
        log.error("聚合結果為空")
        sys.exit(1)

    # 印出 Top 10
    log.info("今日 Top 10 聰明錢標的：")
    cols_show = ["排名", "股票代號", "股票名稱", "持有ETF數", "訊號"]
    available = [c for c in cols_show if c in smart_df.columns]
    for _, row in smart_df.head(10).iterrows():
        log.info(f"  [{row.get('排名','?'):2}] {row.get('股票代號','')} {row.get('股票名稱',''):8} "
                 f"被 {row.get('持有ETF數',0):2d} 檔ETF持有  {row.get('訊號','')}")

    # ── 階段二.五：串接股價（寫入前先抓） ──────────────────────
    log.info("[+] 串接 TWSE 股價（收盤價、漲跌幅、持股市值）...")
    try:
        smart_df = enrich_with_prices(smart_df)
        got = smart_df['收盤價'].notna().sum() if '收盤價' in smart_df.columns else 0
        log.info(f"股價合併完成，有收盤價：{got} 檔")

        # 過期資料偵測：比對每檔股票實際抓到的「資料日期」是否等於今天的TRADE_DATE，
        # 不等於代表TWSE當天可能還沒更新該股資料、或資料源本身延遲，日誌明確標示出來，
        # 避免像2026-08-28聯茂那次一樣，資料整天停留在前一天卻沒人發現
        if "資料日期" in smart_df.columns:
            stale = smart_df[
                smart_df["資料日期"].notna() & (smart_df["資料日期"].astype(str).str.strip() != "") &
                (smart_df["資料日期"].astype(str).str.replace("-", "") != TRADE_DATE)
            ]
            if not stale.empty:
                stale_list = stale[["股票代號", "股票名稱", "資料日期"]].values.tolist()
                log.warning(f"⚠️ 發現 {len(stale)} 檔股票資料日期與今日({TRADE_DATE})不符，可能是過期資料：{stale_list}")
    except Exception as e:
        log.warning(f"股價串接失敗（不影響主流程）: {e}")

    # ── 階段三：寫入 Google Sheets（僅 core 模式）────────────
    log.info("[3/3] 寫入 Google Sheets...")
    try:
        client = get_client(CREDENTIALS_PATH)
        ss = get_or_create_spreadsheet(client, SPREADSHEET_ID)
        if RUN_MODE == "core":
            write_smart_money_to_sheets(ss, smart_df, TRADE_DATE)
            log.info("Google Sheets 寫入完成！")
        else:
            log.info(f"RUN_MODE={RUN_MODE}，跳過聰明錢/盤後寫入")
        # inst/news 模式也需要 ss2
        if RUN_MODE != "core":
            import time as _t2; _t2.sleep(5)
            client2 = get_client(CREDENTIALS_PATH)
            ss2 = get_or_create_spreadsheet(client2, SPREADSHEET_ID)

        # ── 追加盤後原始數據庫 ──
        try:
            ws_raw = ss.worksheet("盤後原始數據庫")
            all_vals = retry_sheets_write(lambda: ws_raw.get_all_values(), retries=2, label="盤後原始數據庫讀取")
            raw_cols = ["股票代號","股票名稱","權重%","持股數","ETF代碼","資料來源","抓取時間"]
            avail = [c for c in raw_cols if c in raw_df.columns]
            need_header = not all_vals or all_vals == [[]]
            today_dates = [r[avail.index("抓取時間")] if "抓取時間" in avail else "" for r in all_vals[1:]]
            unique_dates = list(set(today_dates))
            log.info(f"盤後原始數據庫現有日期: {sorted(unique_dates)[-5:]}")
            log.info(f"今日 TRADE_DATE: {TRADE_DATE}")
            if TRADE_DATE not in today_dates:
                import time
                time.sleep(3)
                rows = raw_df[avail].fillna("").values.tolist()

                def _do_write_raw():
                    if need_header:
                        ws_raw.append_row(avail)
                    ws_raw.append_rows(rows, value_input_option="USER_ENTERED")

                retry_sheets_write(_do_write_raw, retries=2, label="盤後原始數據庫寫入")
                log.info(f"盤後原始數據庫追加完成：{len(rows)} 筆 ({TRADE_DATE})")
            else:
                log.info(f"盤後原始數據庫已有 {TRADE_DATE} 資料，跳過")
        except Exception as e:
            log.warning(f"盤後原始數據庫寫入失敗（不影響主流程）: {e}")
    except Exception as e:
        log.error(f"Sheets 寫入失敗: {e}")
        sys.exit(1)

    # ── 階段四：每日差異比對（僅 core 模式）───────────────────────
    if RUN_MODE != "core":
        log.info(f"RUN_MODE={RUN_MODE}，跳過差異比對")
    else:
        log.info("[4/4] 執行每日差異比對...")
        try:
            client2 = get_client(CREDENTIALS_PATH)
            ss2 = get_or_create_spreadsheet(client2, SPREADSHEET_ID)
            history_df = load_history_from_sheets(ss2, days=2)
            if history_df.empty:
                log.warning("歷史資料不足，跳過差異比對（需要兩天資料）")
            else:
                diff_detail = compute_daily_diff(raw_df, history_df, TRADE_DATE)
                if not diff_detail.empty:
                    if "收盤價" in smart_df.columns:
                        price_ref = smart_df[["股票代號","收盤價"]].drop_duplicates()
                        diff_detail = compute_fund_flow(diff_detail, price_ref)
                    stock_diff = aggregate_stock_diff(diff_detail)

                    # ── ETF買賣力道% + 連續加碼天數 ──────────────────
                    if "成交量" in smart_df.columns:
                        vol_ref = smart_df[["股票代號","成交量"]].drop_duplicates()
                        stock_diff = stock_diff.merge(vol_ref, on="股票代號", how="left")
                        stock_diff["成交量"] = pd.to_numeric(stock_diff["成交量"], errors="coerce").fillna(0)
                        stock_diff["ETF力道%"] = (
                            stock_diff["總變動張數"].abs() / stock_diff["成交量"].replace(0, pd.NA) * 100
                        ).round(2).fillna(0)
                    else:
                        stock_diff["ETF力道%"] = 0

                    _write_etf_strength_history(ss2, stock_diff, TRADE_DATE)
                    stock_diff = _add_consecutive_days(ss2, stock_diff, TRADE_DATE)

                    _write_diff_to_sheets(ss2, stock_diff, diff_detail, TRADE_DATE)
                    log.info(f"差異比對完成：{len(stock_diff)} 檔有變動")

                    # 2026-11-17新增：ETF持股產業資金流——把剛算完的stock_diff按產業分類
                    # 加總，是「主動式ETF資金輪動」功能第一階段。獨立try/except，這裡失敗
                    # 不影響上面已完成的今日訊號寫入，也不影響下面的ETF連續加碼/減碼追蹤。
                    try:
                        from sector_flow_analyzer import load_industry_map, compute_etf_sector_flow
                        industry_map = load_industry_map(ss2)
                        sector_flow_df = compute_etf_sector_flow(stock_diff, industry_map)
                        if not sector_flow_df.empty:
                            _write_sector_flow_sheet(ss2, sector_flow_df, TRADE_DATE)
                            log.info(f"ETF產業資金流寫入完成：{len(sector_flow_df)} 個產業")
                        else:
                            log.info("ETF產業資金流：本次無資料可彙總")
                    except Exception as e:
                        log.warning(f"ETF產業資金流計算失敗（不影響主流程）: {e}")

                    # 個別ETF連續加碼追蹤（比上面的股票整體加總更細，能看出是哪一檔ETF在持續買、
                    # 或有沒有多檔ETF同時持續加碼同一股票）
                    try:
                        from diff_analyzer import compute_consecutive_accumulation
                        streak_df = compute_consecutive_accumulation(ss2, lookback_days=15, min_streak=3)
                        if not streak_df.empty:
                            _write_streak_sheet(ss2, "ETF連續加碼追蹤", streak_df, TRADE_DATE)
                            log.info(f"ETF連續加碼追蹤（個別ETF層級）：{len(streak_df)} 組已寫入")
                        else:
                            log.info("ETF連續加碼追蹤：本次無符合條件的組合")
                    except Exception as e:
                        log.warning(f"ETF連續加碼追蹤失敗（不影響主流程）: {e}")

                    # 2026-09-10新增：連續加碼的鏡像版——個別ETF連續減碼/出貨追蹤。使用者指出
                    # 原本只有「持續買超」的正向訊號，沒有對稱的「持續賣超」警示，同一套邏輯
                    # 只是方向反過來，獨立包一層try/except，這裡失敗不影響上面已經成功寫入的
                    # 加碼追蹤，也不影響其餘主流程。
                    try:
                        from diff_analyzer import compute_consecutive_distribution
                        distrib_df = compute_consecutive_distribution(ss2, lookback_days=15, min_streak=3)
                        if not distrib_df.empty:
                            _write_streak_sheet(ss2, "ETF連續減碼追蹤", distrib_df, TRADE_DATE)
                            log.info(f"ETF連續減碼追蹤（個別ETF層級）：{len(distrib_df)} 組已寫入")
                        else:
                            log.info("ETF連續減碼追蹤：本次無符合條件的組合")
                    except Exception as e:
                        log.warning(f"ETF連續減碼追蹤失敗（不影響主流程）: {e}")
                else:
                    log.warning("差異比對無結果")
        except Exception as e:
            log.warning(f"差異比對失敗（不影響主流程）: {e}")

    # ── core 模式不再提早結束，直接接著跑法人階段（daily job 15:30→16:45 合併執行）──
    if RUN_MODE == "core":
        log.info("RUN_MODE=core，核心資料完成，接續執行法人階段（合併執行，不再等待獨立inst job）")

    # ── 階段五：新聞熱度收集與題材分析 ──────────────────────────
    # inst 模式跳過新聞，直接跑法人
    if RUN_MODE in ("inst", "core", "ai"):
        log.info(f"RUN_MODE={RUN_MODE}，跳過新聞階段（ai模式讀取21:00 news job已寫入的資料，不重複抓取）")
    else:
        log.info("[5/5] 收集財經新聞 + 題材生命週期分析...")
    if RUN_MODE not in ("inst", "core", "ai"):
      try:
          # 抓取最新新聞
          news_df = fetch_all_news(hours_back=26)
          if not news_df.empty:
              news_df = tag_articles(news_df)
              hot_words = auto_extract_hot_words(news_df)
              log.info(f"新聞抓取：{len(news_df)} 篇，命中關鍵字文章：{(news_df['關鍵字數']>0).sum()} 篇")
              log.info(f"自動偵測熱詞：{hot_words[:10]}")

              # 寫入新聞歷史庫
              _write_news_to_sheets(ss2, news_df, TRADE_DATE)

              # ── AI 直接分析新聞影響個股 ──────────────────────
              if ANTHROPIC_API_KEY:
                  try:
                      import time as _tai
                      log.info("AI 分析新聞對個股影響...")
                      news_impact_df = analyze_news_impact(news_df, smart_df)
                      if not news_impact_df.empty:
                          SHEET_CROSS = "新聞×籌碼交叉"
                          _ex = [ws.title for ws in ss2.worksheets()]
                          if SHEET_CROSS not in _ex:
                              ss2.add_worksheet(title=SHEET_CROSS, rows=500, cols=10)
                          ws_cross = ss2.worksheet(SHEET_CROSS)
                          all_cross_rows = [[f"新聞×籌碼交叉 {TRADE_DATE}（AI語意分析）"]]
                          all_cross_rows.append(news_impact_df.columns.tolist())
                          all_cross_rows.extend(news_impact_df.fillna("").values.tolist())

                          def _do_write_cross(ws_cross=ws_cross, all_cross_rows=all_cross_rows):
                              ws_cross.clear()
                              ws_cross.append_rows(all_cross_rows, value_input_option="USER_ENTERED")

                          retry_sheets_write(_do_write_cross, retries=2, label="新聞×籌碼交叉寫入")
                          log.info(f"AI新聞影響分析完成：{len(news_impact_df)} 筆")
                  except Exception as e:
                      log.warning(f"AI新聞影響分析失敗: {e}")

              # ── 題材總覽整合 ────────────────────────────────────
              if ANTHROPIC_API_KEY:
                  try:
                      import time as _tt
                      log.info("建立題材總覽...")
                      topic_df = build_topic_overview(ss2, smart_df, TRADE_DATE)
                      if not topic_df.empty:
                          ai_insight = ai_analyze_topic_overview(topic_df, TRADE_DATE)
                          _tt.sleep(5)
                          write_topic_overview_to_sheets(ss2, topic_df, ai_insight, TRADE_DATE)
                          log.info(f"題材總覽完成：{len(topic_df)} 個題材")

                          # 題材ETF布局明細（哪一檔ETF布局了哪個題材裡的哪一檔股票、布局多久）
                          # ──獨立包一層try/except，失敗不影響已經成功寫入的題材總覽
                          #
                          # 2026-12-24新增：同一次執行順便算「個股ETF進場彙總」（全股票版，
                          # 不限於有題材覆蓋的股票）——使用者在「新進場缺口」訊號上發現同一檔
                          # 股票會因為不同ETF先後第一次買進而重複觸發，進一步指出這其實是他
                          # 想追蹤的訊號本身（多位基金經理人短期內先後進場同一檔股票），見
                          # diff_analyzer.py::compute_multi_etf_entry_summary()的決策說明。
                          # 這裡先算一次compute_first_holding_dates()、把結果同時傳給
                          # build_topic_etf_detail()（題材版）跟compute_multi_etf_entry_summary()
                          # （全股票版），避免同一次執行對「盤後原始數據庫」200天歷史重複掃描
                          # 兩次。
                          try:
                              from topic_analyzer import build_topic_etf_detail, write_topic_etf_detail_to_sheets
                              from diff_analyzer import (
                                  compute_first_holding_dates,
                                  compute_multi_etf_entry_summary,
                                  write_stock_etf_entry_summary_to_sheets,
                              )

                              holding_df = compute_first_holding_dates(ss2)

                              detail_df = build_topic_etf_detail(ss2, topic_df, smart_df, holding_df=holding_df)
                              write_topic_etf_detail_to_sheets(ss2, detail_df, TRADE_DATE)
                              log.info(f"題材ETF布局明細完成：{len(detail_df)} 筆")

                              try:
                                  entry_summary_df = compute_multi_etf_entry_summary(holding_df, today_date_str=TRADE_DATE)
                                  write_stock_etf_entry_summary_to_sheets(ss2, entry_summary_df, TRADE_DATE)
                                  log.info(f"個股ETF進場彙總完成：{len(entry_summary_df)} 筆")
                              except Exception as e:
                                  log.warning(f"個股ETF進場彙總失敗（不影響題材ETF布局明細）: {e}")
                          except Exception as e:
                              log.warning(f"題材ETF布局明細失敗（不影響題材總覽）: {e}")
                  except Exception as e:
                      log.warning(f"題材總覽失敗: {e}")

              # 讀取歷史新聞做趨勢分析
              news_history = _load_news_history(ss2)
              if not news_history.empty:
                  pivot = compute_keyword_timeseries(news_history)
                  trend_df = compute_trend_report(pivot)

                  # AI自動生成關鍵字（取代手動DEFAULT_MAP，每月增量更新、保留舊關鍵字）
                  try:
                      ai_keyword_map = get_or_generate_keyword_map(ss2, smart_df, max_new_calls=50)
                      log.info(f"AI關鍵字映射：本次可用 {len(ai_keyword_map)} 檔股票的關鍵字")
                  except Exception as e:
                      log.warning(f"AI關鍵字生成失敗，改用內建DEFAULT_MAP: {e}")
                      ai_keyword_map = None

                    # 母題材維護：定期整併檢查（每週一）
                  try:
                      from theme_manager import suggest_theme_merges
                      if now_tw().weekday() == 0:  # 週一才檢查，避免每天都呼叫AI浪費成本
                          suggest_theme_merges(ss2)
                  except Exception as e:
                      log.warning(f"母題材整併檢查失敗（不影響主流程）: {e}")

                  cross_df = match_keywords_to_stocks(trend_df, smart_df, stock_keyword_map=ai_keyword_map)

                  # 母題材熱度更新：今天有新聞熱度的母題材，更新最後熱度日期（供沉寂淘汰判斷用）
                  try:
                      from theme_manager import update_theme_freshness
                      update_theme_freshness(ss2, trend_df)
                  except Exception as e:
                      log.warning(f"母題材熱度更新失敗（不影響主流程）: {e}")

                  # 寫入趨勢報告
                  _write_trend_to_sheets(ss2, trend_df, cross_df, TRADE_DATE)
                  log.info(f"題材分析：{len(trend_df)} 個關鍵字，{len(cross_df)} 檔個股有題材支撐")

      except Exception as e:
          log.warning(f"新聞模組失敗（不影響主流程）: {e}")
          import traceback
          log.debug(traceback.format_exc())

      # ── 階段五.五：Google Trends 散戶情緒（news 模式專屬）──────────
      log.info("[5.5] 抓取 Google Trends 散戶情緒...")
      try:
          try:
              extra_trend_keywords = get_dynamic_trend_keywords(ss2, max_extra=3)
              log.info(f"動態個股關鍵字：本次追加 {len(extra_trend_keywords)} 個（{list(extra_trend_keywords.keys())}）")
          except Exception as e:
              log.warning(f"動態關鍵字取得失敗，僅使用固定10個大盤主題: {e}")
              extra_trend_keywords = {}

          trends_raw = fetch_all_trends(extra_topics=extra_trend_keywords)
          if not trends_raw.empty:
              trends_signal = compute_trends_signal(trends_raw)
              news_hist2 = _load_news_history(ss2)
              cross_df2 = pd.DataFrame()
              if not news_hist2.empty:
                  pivot2 = compute_keyword_timeseries(news_hist2)
                  news_trend2 = compute_trend_report(pivot2)
                  cross_df2 = cross_news_and_trends(news_trend2, trends_signal)
                  cross_df2 = cross_df2.loc[:,~cross_df2.columns.duplicated()]
                  if "排名" in cross_df2.columns:
                      cross_df2 = cross_df2.drop(columns=["排名"])
              _write_trends_to_sheets(ss2, trends_signal, cross_df2, TRADE_DATE)
              log.info(f"Google Trends 完成：{len(trends_signal)} 個主題")
          else:
              log.warning("Google Trends 無資料")
      except Exception as e:
          log.warning(f"Google Trends 失敗（不影響主流程）: {e}")

      # ── news 模式到此結束，inst 模式跑法人/基本面 ────────────
      if RUN_MODE == "news":
          log.info("RUN_MODE=news，新聞階段完成")
          log.info("===== 全部完成 =====")
          return
    else:
        log.info(f"RUN_MODE={RUN_MODE}，跳過新聞/Trends（ai模式不重複抓取，直接產生AI報告）")


    # ── AI 模式：整合所有資料 + 美股 → 產生投資報告 ─────────────
    if RUN_MODE == "ai":
        log.info("[AI] 開始產生每日投資報告...")
        try:
            import time as _t
            import os as _os
            _os.environ["ALPHA_VANTAGE_KEY"] = ALPHA_VANTAGE_KEY
            _os.environ["ANTHROPIC_API_KEY"] = ANTHROPIC_API_KEY

            log.info("[AI] 抓取美股資料（約4分鐘）...")
            us_data = fetch_all_us_market()
            us_text = format_us_market_for_ai(us_data)
            us_summary = get_market_sentiment_summary(us_data)
            log.info(f"[AI] 美股摘要：{us_summary}")

            # 國際大型公司財報/重大消息影響分析（2026-10-15新增）：獨立重新抓一次
            # 「涵蓋到當下」的最新新聞，不是只靠21:00那次的舊資料——美股大公司通常是
            # 美股收盤後才公布財報，換算台灣時間剛好落在21:00 news job執行「之後」、
            # 這個05:00 AI job執行「之前」這段空窗期，21:00那次抓的新聞完全來不及
            # 涵蓋，所以這裡必須獨立重抓一次。
            major_company_text = ""
            news_df_ai = pd.DataFrame()  # 2026-10-21新增初始值：確保下面「產品成熟度」區塊
                                          # 不管這個try區塊成功與否，都能安全複用同一份新聞
                                          # 資料，不用重新呼叫fetch_all_news()浪費一次API
            try:
                from ai_analyzer import analyze_major_company_impact

                log.info("[AI] 抓取隔夜最新新聞（含美股盤後財報）...")
                news_df_ai = fetch_all_news(hours_back=12)
                if not news_df_ai.empty:
                    news_df_ai = tag_articles(news_df_ai)

                    def _read_3row_sheet_ai(sheet_name):
                        """讀取「標題列+表頭列+資料列」三列慣例的分頁，回傳DataFrame"""
                        ws = ss2.worksheet(sheet_name)
                        vals = ws.get_all_values()
                        if len(vals) < 2:
                            return pd.DataFrame()
                        return pd.DataFrame(vals[2:], columns=vals[1])

                    smart_df_ai = _read_3row_sheet_ai("聰明錢名單")

                    if not smart_df_ai.empty:
                        impact_df, major_company_text = analyze_major_company_impact(news_df_ai, smart_df_ai, us_market_text=us_text)
                        if not impact_df.empty:
                            SHEET_CROSS = "新聞×籌碼交叉"
                            _ex_ai = [ws.title for ws in ss2.worksheets()]
                            if SHEET_CROSS not in _ex_ai:
                                ss2.add_worksheet(title=SHEET_CROSS, rows=500, cols=10)
                            ws_cross_ai = ss2.worksheet(SHEET_CROSS)
                            append_rows_ai = impact_df.fillna("").values.tolist()

                            def _do_append_cross():
                                ws_cross_ai.append_rows(append_rows_ai, value_input_option="USER_ENTERED")

                            retry_sheets_write(_do_append_cross, retries=2, label="新聞×籌碼交叉附加寫入（大型公司財報）")
                            log.info(f"[AI] 大型公司財報影響分析：{len(impact_df)} 筆附加到新聞×籌碼交叉")
                        log.info(f"[AI] 大型公司財報摘要：{major_company_text[:50]}...")
                    else:
                        log.warning("[AI] 大型公司財報影響分析：讀不到聰明錢名單，跳過")
                else:
                    log.info("[AI] 大型公司財報影響分析：這次沒抓到新聞，跳過")
            except Exception as e:
                log.warning(f"大型公司財報影響分析失敗（不影響主報告）: {e}")

            # 總經/地緣政治風險評估（2026-11-06新增，見ai_analyzer.py的
            # analyze_macro_geopolitical_impact()）：重用上面已經fetch+tag好的news_df_ai，
            # 不另外重複抓新聞。跟大型公司財報影響不同，這裡不用關鍵字清單先篩選，而是把
            # 整批新聞標題交給AI自己判斷哪些屬於總經/地緣政治性質的重大事件（選舉結果、
            # 利率政策、關稅/晶片禁令、AI監管政策等），並評估對國際股市（特別是亞洲/台股
            # 科技供應鏈）的潛在影響，產生一段獨立的敘述性摘要。
            macro_geopolitical_text = ""
            try:
                from ai_analyzer import analyze_macro_geopolitical_impact
                macro_geopolitical_text = analyze_macro_geopolitical_impact(news_df_ai)
            except Exception as e:
                log.warning(f"總經/地緣政治風險分析失敗（不影響主報告）: {e}")

            # 產品成熟度檢視（2026-10-21新增，見ai_analyzer.py的analyze_product_maturity()）：
            # 月營收年增率＋新聞成熟度關鍵字綜合判斷候選名單∪目前持倉裡，哪些股票的題材相關
            # 產品已經有實際營收貢獻（成熟），哪些還在早期布局階段、尚未反映營收
            product_maturity_text = ""
            try:
                from ai_analyzer import analyze_product_maturity
                from position_manager import _load_positions, STATUS_OPEN

                def _read_3row_sheet_pm(sheet_name):
                    """讀取「標題列+表頭列+資料列」三列慣例的分頁，回傳DataFrame"""
                    ws = ss2.worksheet(sheet_name)
                    vals = ws.get_all_values()
                    if len(vals) < 2:
                        return pd.DataFrame()
                    return pd.DataFrame(vals[2:], columns=vals[1])

                positions_df_pm = _load_positions(ss2)
                open_codes_pm = (
                    positions_df_pm[positions_df_pm["狀態"] == STATUS_OPEN]["股票代號"]
                    .astype(str).str.strip().tolist()
                    if not positions_df_pm.empty else []
                )

                cross_df_pm = _read_3row_sheet_pm("多方驗證名單")
                fundamental_df_pm = _read_3row_sheet_pm("基本面資料")

                if not cross_df_pm.empty:
                    maturity_df, product_maturity_text = analyze_product_maturity(
                        news_df_ai, cross_df_pm, fundamental_df_pm, extra_codes=open_codes_pm, ss=ss2,
                    )
                    if not maturity_df.empty:
                        SHEET_MATURITY = "產品成熟度追蹤"
                        _ex_pm = [ws.title for ws in ss2.worksheets()]
                        is_new_sheet_pm = SHEET_MATURITY not in _ex_pm
                        if is_new_sheet_pm:
                            ss2.add_worksheet(title=SHEET_MATURITY, rows=2000, cols=10)
                        ws_maturity = ss2.worksheet(SHEET_MATURITY)
                        maturity_df.insert(0, "日期", TRADE_DATE)
                        append_rows_pm = maturity_df.fillna("").values.tolist()
                        if is_new_sheet_pm:
                            append_rows_pm = [maturity_df.columns.tolist()] + append_rows_pm

                        def _do_append_maturity():
                            ws_maturity.append_rows(append_rows_pm, value_input_option="USER_ENTERED")

                        retry_sheets_write(_do_append_maturity, retries=2, label="產品成熟度追蹤附加寫入")
                        log.info(f"[AI] 產品成熟度分析：{len(maturity_df)} 檔附加到產品成熟度追蹤")
                    else:
                        log.info("[AI] 產品成熟度分析：本次無法判斷任何標的")
                else:
                    log.warning("[AI] 產品成熟度分析：讀不到多方驗證名單，跳過")
            except Exception as e:
                log.warning(f"產品成熟度分析失敗（不影響主報告）: {e}")

            # 回填融資融券：TWSE融資融券日報約晚上9:30才公布，比16:45的daily job時間晚，
            # 16:45當下抓到的一定是空的，這裡（RUN_MODE=="ai"，2026-09-03起改成隔日05:00
            # 台股開盤前執行，原本是23:00，確定已過公布時間）重新抓一次真正的資料，
            # 回頭把「多方驗證名單」的融資融券相關欄位補上
            try:
                from margin_fetcher import backfill_margin_signals_to_multi_sheet
                log.info("[AI] 回填融資融券資料到多方驗證名單...")
                backfilled = backfill_margin_signals_to_multi_sheet(ss2, TRADE_DATE)
                log.info(f"[AI] 融資融券回填：{backfilled} 檔已更新")
            except Exception as e:
                log.warning(f"融資融券回填失敗（不影響主報告）: {e}")

            # 每日訊號提醒（2026-09-14新增）：聰明錢集中度提升／融資券異常變化／籌碼矛盾出現解除
            # 三種訊號都是純資料比對，不呼叫AI；必須放在上面融資融券回填「之後」執行，
            # 因為「多方驗證名單」的融資訊號/籌碼矛盾要到這裡才有真正的值（16:45當下是空的）
            alert_text = ""
            try:
                import alert_signals

                def _read_3row_sheet(sheet_name):
                    """讀取「標題列+表頭列+資料列」三列慣例的分頁，回傳DataFrame"""
                    ws = ss2.worksheet(sheet_name)
                    vals = ws.get_all_values()
                    if len(vals) < 2:
                        return pd.DataFrame()
                    return pd.DataFrame(vals[2:], columns=vals[1])

                multi_df_alert = _read_3row_sheet("多方驗證名單")
                diff_df_alert = _read_3row_sheet("今日訊號")

                try:
                    history_ws = ss2.worksheet(alert_signals.SHEET_CHIP_HISTORY)
                    history_vals = history_ws.get_all_values()
                    history_df_alert = (
                        pd.DataFrame(history_vals[1:], columns=history_vals[0])
                        if len(history_vals) >= 1 else pd.DataFrame()
                    )
                except Exception:
                    # 分頁可能還不存在（第一次執行），視為沒有歷史資料
                    history_df_alert = pd.DataFrame()

                # 2026-09-16新增：「技術面共振轉向」訊號要用的「回測記錄」——這張表在
                # RUN_MODE=core/inst（約16:45）就已經寫好今天的技術指標，不用像籌碼矛盾
                # 歷史那樣另外等，讀取失敗（例如分頁還不存在）視為沒有歷史資料，不影響
                # 其他3種訊號正常產生
                try:
                    from backtest_tracker import load_backtest_history
                    backtest_df_alert = load_backtest_history(ss2)
                except Exception as e:
                    log.warning(f"讀取回測記錄失敗（技術面共振轉向這項訊號跳過，不影響其他3種）: {e}")
                    backtest_df_alert = pd.DataFrame()

                alert_summary = alert_signals.build_daily_alert_summary(
                    multi_df_alert, diff_df_alert, history_df_alert,
                    backtest_df=backtest_df_alert, today_date_str=TRADE_DATE,
                )
                alert_text = alert_signals.format_alert_summary_for_ai(alert_summary)
                log.info(
                    f"[AI] 訊號提醒：集中度提升{len(alert_summary.get('concentration_up', []))}檔／"
                    f"融資異常{len(alert_summary.get('margin_abnormal', []))}檔／"
                    f"籌碼矛盾變化{len(alert_summary.get('chip_conflict_change', []))}檔／"
                    f"技術面共振轉向{len(alert_summary.get('resonance_shift', []))}檔／"
                    f"新進場缺口{len(alert_summary.get('keyword_coverage_gap', []))}檔"
                )

                # 2026-09-16新增：把四種訊號打包成「今天值得截圖看券商分點」的行動清單，
                # 附加在alert_text後面（見alert_signals.py::build_screenshot_worthy_list()
                # 的決策說明）——不新增generate_investment_report()的參數，直接併進
                # alert_text，沿用既有的「🔔 訊號提醒」段落一起呈現
                screenshot_df = alert_signals.build_screenshot_worthy_list(alert_summary)
                screenshot_text = alert_signals.format_screenshot_worthy_for_ai(screenshot_df)
                if screenshot_text:
                    alert_text = (alert_text + "\n\n" + screenshot_text) if alert_text else screenshot_text
                    log.info(f"[AI] 值得截圖提醒：{len(screenshot_df)} 檔")

                # 比對完成後才把今天的籌碼矛盾/融資訊號存進歷史，避免污染上面「今天 vs 昨天」的比對
                appended = alert_signals.append_chip_conflict_history(ss2, multi_df_alert, TRADE_DATE)
                log.info(f"[AI] 籌碼矛盾歷史記錄：新增 {appended} 筆")
            except Exception as e:
                log.warning(f"每日訊號提醒產生失敗（不影響主報告）: {e}")

            # 2026-09-24移除：原本這裡會撈「你上傳過的券商分點分析」附加進AI報告
            # （見2026-09-16的決策、ai_analyzer.py::generate_investment_report()），
            # 但這份資料是手動、選擇性截圖上傳的，沒有固定更新頻率，使用者若沒有每天/
            # 常常上傳，AI報告裡看到的永遠是同一批舊分析，時效性反而造成誤導——這次
            # 直接移除整段查詢與傳遞，AI報告不再包含這個附加段落，你上傳過的分析仍然
            # 完整保留在「手動籌碼分析」頁面歷史紀錄、以及「多方驗證名單」頁面的即時
            # 顯示（那裡是查詢當下、沒有時效性問題），只是不再進AI報告。

            # 股價回填：TWSE股價偶爾公布得比16:45晚，這裡重新確認一次
            # 2026-09-01：除了原本的「多方驗證名單」，新增回填「聰明錢名單」——
            # 這張表跟多方驗證名單同時間(16:45)寫入、同樣可能受TWSE延遲公布影響，
            # 原本只回填多方驗證名單，聰明錢名單過期股價沒人補，這裡一併補上
            try:
                from price_fetcher import backfill_prices_to_multi_sheet, backfill_prices_to_smart_money_sheet
                log.info("[AI] 回填股價/技術指標到多方驗證名單...")
                price_backfilled = backfill_prices_to_multi_sheet(ss2, TRADE_DATE)
                log.info(f"[AI] 股價回填（多方驗證名單）：{price_backfilled} 檔已更新")

                log.info("[AI] 回填股價/技術指標到聰明錢名單...")
                smart_backfilled = backfill_prices_to_smart_money_sheet(ss2, TRADE_DATE)
                log.info(f"[AI] 股價回填（聰明錢名單）：{smart_backfilled} 檔已更新")
            except Exception as e:
                log.warning(f"股價回填失敗（不影響主報告）: {e}")

            # 🤖 AI模擬倉（2026-12-24新增）：使用者提出的「主動出擊版」持倉模擬器——
            # 系統從多方驗證名單自動篩選候選，使用者在Streamlit頁面「AI模擬倉」挑選
            # 進場（進場價=今日收盤價），之後系統每天自動評估出場條件（沿用
            # position_manager.py同一套四重條件：停損/停利/訊號轉弱/技術面提早轉弱，
            # 差別是虛擬倉「觸發就自動執行」而不是只建議——因為這是模擬、不是真錢），
            # 出場後立刻補新候選，全程用LINE推播主動通知（既有的send_line_notify()，
            # 過去只用在警告/AI報告摘要/聰明錢Top5，這是第一次用在虛擬部位本身的
            # 進出場事件上）。獨立模組ai_virtual_trader.py、獨立Sheet（AI模擬倉／
            # AI模擬倉候選），完全不碰position_manager.py或「我的持倉」這個真倉功能。
            # 刻意放在股價回填「之後」執行，確保進出場判斷用的是當天最新收盤價/技術指標。
            try:
                import ai_virtual_trader as avt

                def _read_3row_sheet_avt(sheet_name):
                    """讀取「標題列+表頭列+資料列」三列慣例的分頁，回傳DataFrame"""
                    ws = ss2.worksheet(sheet_name)
                    vals = ws.get_all_values()
                    if len(vals) < 2:
                        return pd.DataFrame()
                    return pd.DataFrame(vals[2:], columns=vals[1])

                cross_df_avt = _read_3row_sheet_avt("多方驗證名單")
                if cross_df_avt.empty:
                    log.warning("[AI] AI模擬倉：讀不到多方驗證名單，跳過")
                else:
                    exited_avt = avt.evaluate_and_autoexit(ss2, cross_df_avt)
                    new_candidates_avt = avt.generate_candidates(ss2, cross_df_avt)

                    line_parts_avt = []
                    if exited_avt:
                        line_parts_avt.append(avt.format_exits_for_line(exited_avt))
                    if not new_candidates_avt.empty:
                        line_parts_avt.append(avt.format_candidates_for_line(new_candidates_avt))
                    if line_parts_avt:
                        send_line_notify("\n".join(line_parts_avt))

                    log.info(
                        f"[AI] AI模擬倉：虛擬出場{len(exited_avt)}檔／新候選{len(new_candidates_avt)}檔"
                    )
            except Exception as e:
                log.warning(f"AI模擬倉處理失敗（不影響主報告）: {e}")

            # 大盤法人氛圍需要的補充資料：全市場融資融券彙總 + 0050基準價變化
            market_margin = {}
            benchmark_change = None
            try:
                from margin_fetcher import fetch_market_margin_summary
                market_margin = fetch_market_margin_summary(TRADE_DATE)
                benchmark_result = get_stock_price_single("0050")
                if benchmark_result:
                    benchmark_change = benchmark_result.get("漲跌幅%")
            except Exception as e:
                log.warning(f"大盤法人氛圍補充資料抓取失敗（不影響主報告）: {e}")

            log.info("[AI] 產生投資報告...")
            report = generate_investment_report(
                ss2, TRADE_DATE, us_text,
                market_margin=market_margin, benchmark_price_change=benchmark_change,
                alert_text=alert_text, major_company_text=major_company_text,
                product_maturity_text=product_maturity_text,
                macro_geopolitical_text=macro_geopolitical_text,
            )

            if report:
                _t.sleep(5)
                write_success = write_ai_report_to_sheets(ss2, report, TRADE_DATE)
                if write_success:
                    send_line_notify(f"\n📊 {TRADE_DATE} AI投資報告\n\n{report[:300]}...\n\n完整報告請看 Sheets")
                    log.info("[AI] 報告完成！")
                else:
                    log.error("[AI] 報告已生成但寫入Sheets失敗（已重試仍失敗），本次報告內容遺失")
            else:
                log.warning("[AI] 報告產生失敗")
        except Exception as e:
            log.warning(f"AI 模式失敗: {e}")
            import traceback
            log.debug(traceback.format_exc())
        log.info("===== 全部完成 =====")
        return

    # ── 階段六.五：基本面資料 ───────────────────────────────────
    log.info("[6.5] 抓取基本面資料（月營收、本益比）...")
    fundamental_df = pd.DataFrame()
    try:
        stock_codes = smart_df["股票代號"].dropna().astype(str).unique().tolist()
        fundamental_df = fetch_batch_fundamental(stock_codes, delay=0.3)
        if not fundamental_df.empty:
            log.info(f"基本面完成：{len(fundamental_df)} 檔，高速成長：{fundamental_df.get('營收訊號','').eq('🚀 高速成長').sum() if '營收訊號' in fundamental_df.columns else 0} 檔")
            # 寫入 Sheets
            import time as _t; _t.sleep(15)
            _write_fundamental_to_sheets(ss2, fundamental_df, TRADE_DATE)
    except Exception as e:
        log.warning(f"基本面失敗（不影響主流程）: {e}")

    # ── 階段六：三大法人買賣超 ─────────────────────────────────
    log.info("[6] 抓取三大法人買賣超...")
    try:
        stock_codes = smart_df["股票代號"].dropna().astype(str).unique().tolist()
        inst_df = fetch_batch_institutional(stock_codes, TRADE_DATE)

        margin_df = pd.DataFrame()
        try:
            margin_df = fetch_margin_for_stocks(stock_codes, TRADE_DATE)
        except Exception as e:
            log.warning(f"融資融券抓取失敗（不影響主流程）: {e}")

        if not inst_df.empty:
            inst_df = compute_institutional_signal(inst_df)
            try:
                ws_retail = ss2.worksheet("散戶情緒")
                retail_vals = ws_retail.get_all_values()
                if len(retail_vals) > 2:
                    retail_df = pd.DataFrame(retail_vals[2:], columns=retail_vals[1])
                else:
                    retail_df = pd.DataFrame()
            except Exception as e:
                log.warning(f"讀取散戶情緒失敗（不影響主流程）: {e}")
                retail_df = pd.DataFrame()

            cross_df = cross_with_etf(inst_df, smart_df, fundamental_df, retail_df, margin_df)

            # 首次上榜日期／本波累積上榜天數（2026-10-29新增）：查「回測記錄」歷史算出
            # 每檔股票這一波（60交易日內沒中斷）第一次上榜的日期、累積上榜幾天。呼叫時間點
            # 在record_daily_snapshot()把「今天」寫進回測記錄之前，今天還不在歷史資料裡——
            # compute_first_listing_dates()靠today_date/today_codes參數自己把「今天」
            # 併入計算，不依賴回測記錄已經有今天的資料。單一功能失敗不應該拖垮多方驗證
            # 名單主流程，包在try/except裡，失敗時這幾欄留空。
            try:
                from backtest_tracker import compute_first_listing_dates
                listing_df = compute_first_listing_dates(
                    ss2, today_date=TRADE_DATE, today_codes=cross_df["股票代號"].tolist(),
                )
                if not listing_df.empty:
                    cross_df = cross_df.merge(listing_df, on="股票代號", how="left")
                    cross_df["上榜資料不足提示"] = cross_df["資料不足"].apply(
                        lambda x: "⚠️回測記錄資料有限，首次上榜日期可能早於實際" if x is True else ""
                    )
                    cross_df = cross_df.drop(columns=["資料不足"])
            except Exception as e:
                log.warning(f"首次上榜日期計算失敗（不影響多方驗證名單主流程）: {e}")

            # 寫入 Sheets
            import time as _t; _t.sleep(15)
            _write_institutional_to_sheets(ss2, inst_df, cross_df, TRADE_DATE)
            log.info(f"法人資料完成：{len(inst_df)} 檔，三大齊買：{(inst_df['買超法人數']==3).sum()} 檔")

            # 回測記錄：把今天每檔股票的評分/法人訊號/收盤價存成獨立快照，並回填舊紀錄的報酬率
            try:
                _t.sleep(10)

                # 抓大盤基準（0050）當天收盤價，用來計算相對大盤超額報酬%
                benchmark_price = None
                try:
                    benchmark_result = get_stock_price_single("0050")
                    if benchmark_result:
                        benchmark_price = benchmark_result.get("收盤價")
                except Exception as e:
                    log.warning(f"大盤基準(0050)股價抓取失敗，本次超額報酬將無法計算: {e}")

                record_daily_snapshot(ss2, cross_df, TRADE_DATE, benchmark_price=benchmark_price)
                backfill_returns(ss2)
            except Exception as e:
                log.warning(f"回測記錄失敗（不影響主流程）: {e}")
        else:
            log.warning("法人資料為空（盤後 16:30 後才有）")
    except Exception as e:
        log.warning(f"法人模組失敗（不影響主流程）: {e}")


    # ── LINE 通知 Top 5 ──────────────────────────────────────
    top5 = smart_df.head(5)
    lines = [f"\n⚡ 聰明錢名單 {TRADE_DATE}\n"]
    for _, row in top5.iterrows():
        lines.append(
            f"[{row.get('持有ETF數',0)}檔] "
            f"{row.get('股票代號','')} {row.get('股票名稱','')} "
            f"{row.get('訊號','')}"
        )
    lines.append("\n(ETF狙擊系統自動產生)")
    send_line_notify("\n".join(lines))

    log.info("===== 全部完成 =====")


if __name__ == "__main__":
    main()