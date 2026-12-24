#!/usr/bin/env python3
"""
台股處置股儀表板自動更新腳本
每個交易日盤後由 GitHub Actions 執行（排程 17:37 台灣時間，20:17 補跑一次；
GitHub scheduled workflows 為 best-effort，實際起跑可能再延遲數小時）。

自動更新範圍：
  - Header 日期
  - 市場脈絡 Banner（大盤數字 + 處置統計）
  - Summary Stats（處置中總數、最新批次數、二次處置數）
  - Tab 1：處置中（各批次 details 區塊）
  - Tab 2：即將被處置（尚未生效的 upcoming_groups，可能多批；2026-09 R08
    修正前誤用「最新公告批次」，沒有 upcoming 時會混入已生效的 active 批次）
  - Tab 3：注意累計 + 近期出關名單

不更新：
  - Tab 3 的觸發門檻說明卡片（靜態內容）
"""

import json
import csv
import hashlib
import io
import re
import sys
import time
import urllib.request
import urllib.error
import contextlib
import shutil
import tempfile
import artifact_bundle
import market_calendar
from datetime import date, timedelta
from pathlib import Path
from collections import defaultdict

# ──────────────────────────────────────────────
# 常數
# ──────────────────────────────────────────────
# 上市處置公告：RWD 為主、openapi 為備援。openapi 對公告日 D 的公告要到 D+1 早上
# 才出現（2026-10/11 探測 86 次確認），兩班排程一律晚一天；RWD 當天約 18:15 前就有。
TWSE_PUNISH_RWD  = "https://www.twse.com.tw/rwd/zh/announcement/punish"
TWSE_PUNISH_API  = "https://openapi.twse.com.tw/v1/announcement/punish"
TWSE_NOTETRANS   = "https://openapi.twse.com.tw/v1/announcement/notetrans"
TWSE_MI_INDEX    = "https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?response=json"
TWSE_STOCK_DAY   = "https://www.twse.com.tw/exchangeReport/STOCK_DAY_ALL?response=json"
TWSE_STOCK_AVG   = "https://www.twse.com.tw/exchangeReport/STOCK_DAY_AVG_ALL?response=json"
TWSE_STOCK_HIST  = "https://www.twse.com.tw/exchangeReport/STOCK_DAY"  # 個股月資料
TPEX_DISPOSAL    = "https://www.tpex.org.tw/www/zh-tw/bulletin/disposal"
TPEX_DISPOSAL_BACKUP = "https://www.tpex.org.tw/openapi/v1/tpex_disposal_information"
TPEX_WARNING     = "https://www.tpex.org.tw/www/zh-tw/bulletin/warning"
TPEX_REFERER_D   = "https://www.tpex.org.tw/zh-tw/announce/market/disposal.html"
TPEX_REFERER_W   = "https://www.tpex.org.tw/zh-tw/announce/market/warning.html"
TPEX_QUOTES      = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes"
TPEX_STOCK_HIST  = "https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock"  # 個股月資料

# 公司基本資料（自動補 stock_info 的 name/sector 用）
TWSE_COMPANY_API = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
TPEX_COMPANY_API = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"

# MOPS 產業別代碼（上市/上櫃共用編碼）
INDUSTRY_NAMES = {
    "01": "水泥工業", "02": "食品工業", "03": "塑膠工業", "04": "紡織纖維",
    "05": "電機機械", "06": "電器電纜", "08": "玻璃陶瓷", "09": "造紙工業",
    "10": "鋼鐵工業", "11": "橡膠工業", "12": "汽車工業", "14": "建材營造",
    "15": "航運業",   "16": "觀光餐旅", "17": "金融保險", "18": "貿易百貨",
    "19": "綜合",     "20": "其他",     "21": "化學工業", "22": "生技醫療",
    "23": "油電燃氣", "24": "半導體",   "25": "電腦及週邊設備", "26": "光電",
    "27": "通信網路", "28": "電子零組件", "29": "電子通路", "30": "資訊服務",
    "31": "其他電子", "32": "文化創意", "33": "農業科技", "34": "電子商務",
    "35": "綠能環保", "36": "數位雲端", "37": "運動休閒", "38": "居家生活",
    "91": "存託憑證",
}

# 注意標準門檻（%）：(第一款 6日累積, 第二款 30日起迄)
# 依證交所/櫃買「注意交易資訊異常標準詳細數據」：TWSE 32/100、TPEx 30/100。
# 注意：法規另有「與大盤及同類股差幅」等相對條件，免費資料無法完整計算，
# 故此處門檻為「可能觸發的最低價位」（必要非充分條件）。
ATTENTION_PCT = {"TWSE": (32.0, 100.0), "TPEx": (30.0, 100.0)}

# ── 處置新制（2026-08-10 上路，證交所/櫃買同步）────────────────────────────
# 1. 處置期間：一般 10 → 5 個營業日；涉當沖警示 12 → 7 個營業日
# 2. 撮合：原 5 分／20 分（創新板 10 分）一律改為「約每 2 分鐘」，第一次與第二次相同
# 3. 過渡：新制生效日仍在處置中者立即適用——已達新制日數者當日解除，
#    未達者續處置至滿 5（或 7）個營業日止，不必做滿原本的 10（或 12）日；
#    撮合時間則自生效日起一律直接改為 2 分鐘。
# ⚠ 兩市場的 API 都只回傳「公告當下」的原始條文，不會回頭修改 8/10 前公告的
#   紀錄（已用 8/7 快照比對確認 0 筆被改），故新制生效前公告、且跨過生效日
#   仍在處置中的案子，必須由本程式自行換算實際迄日與撮合方式。
NEW_RULE_DATE      = date(2026, 8, 10)   # 新制生效日
NEW_RULE_PREV_DAY  = date(2026, 8, 7)    # 生效日前最後一個交易日（已達日數者處置到此為止）
NEW_RULE_DAYS      = 5                   # 一般處置新制營業日數
NEW_RULE_DAYS_DT   = 7                   # 涉當沖警示處置新制營業日數
OLD_RULE_DAYS_DT   = 11                  # 原始長度 ≥ 此值視為當沖警示型（原制 12 日）

REPO_ROOT        = Path(__file__).parent.parent
HTML_PATH        = REPO_ROOT / "index.html"
STOCK_INFO_PATH  = REPO_ROOT / "data" / "stock_info.json"
LAST_COUNTS_PATH = REPO_ROOT / "data" / "last_counts.json"  # 資料源健康度狀態檔
PERF_STATS_PATH  = REPO_ROOT / "data" / "perf_stats.json"   # 出關股績效快取

SVG_CHEV = (
    '<svg class="chev w-4 h-4 text-slate-400" fill="none" stroke="currentColor" '
    'viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" '
    'stroke-width="2" d="M19 9l-7 7-7-7"/></svg>'
)


# ──────────────────────────────────────────────
# HTTP 工具
# ──────────────────────────────────────────────
# 暫時性錯誤退避重試。R02 之後「必需來源抓取失敗」會硬中止整班，所以一次
# 網路瞬斷就等於當天不更新又亮紅燈；一次退避重試能擋掉大部分這種假警報。
# 只對「可能自己好起來」的錯誤重試：連線層錯誤、逾時、以及 5xx/429/408。
# 404/403 這種是真的沒有或被擋，重試只是浪費時間。
HTTP_ATTEMPTS = 3
HTTP_BACKOFF_SECONDS = (1, 3)
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}


def _is_retryable(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _RETRYABLE_STATUS
    return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))


def _read_with_retry(req, url, attempts):
    """回傳 response bytes；attempts=1 等同不重試。"""
    for i in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if i:
                    print(f"  （重試第 {i} 次後成功：{url}）")
                return resp.read()
        except Exception as e:
            last = i == attempts - 1
            if last or not _is_retryable(e):
                raise
            wait = HTTP_BACKOFF_SECONDS[min(i, len(HTTP_BACKOFF_SECONDS) - 1)]
            print(f"  WARNING: {type(e).__name__} {url}，{wait} 秒後重試"
                  f"（{i + 2}/{attempts}）", file=sys.stderr)
            time.sleep(wait)


def fetch_json(url, extra_headers=None, attempts=HTTP_ATTEMPTS):
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    return json.loads(_read_with_retry(req, url, attempts).decode("utf-8"))


# ──────────────────────────────────────────────
# 來源健康度（2026-09 review R02）
# ──────────────────────────────────────────────
# 舊版所有抓取失敗都被 safe_fetch_* 吞掉並回傳與「合法零筆」一模一樣的空值，
# 呼叫端無從分辨「API 說今天沒有」與「根本沒抓到」，於是只能用「兩市場都有
# 處置股才算正常」這種啟發式猜測；報價全掛時甚至退回系統時鐘偽造資料日。
#
# 所有網路失敗都必經 safe_fetch_json / safe_fetch_text 這個唯一窄口，所以在
# 這裡登記來源狀態，就能讓呼叫端精確區分兩者，不必改寫 11 個 fetch_* 的簽名。
SOURCE_STATUS = {}


def record_source(name, *, ok, as_of=None, rows=None, error=None):
    """登記一個資料來源這次執行的結果。name 為來源代號（如 twse_punish）。"""
    if not name:
        return
    SOURCE_STATUS[name] = {
        "ok": bool(ok),
        "as_of": as_of.isoformat() if isinstance(as_of, date) else as_of,
        "rows": rows,
        "error": error,
    }


def source_ok(name):
    """該來源這次是否成功取得回應（沒登記過視為未取得）。"""
    return bool(SOURCE_STATUS.get(name, {}).get("ok"))


def degraded_sources():
    """回傳所有抓取失敗的來源代號，供 UI 明示降級與部署 manifest 記錄。"""
    return sorted(n for n, s in SOURCE_STATUS.items() if not s.get("ok"))


def safe_fetch_json(url, extra_headers=None, default=None, source=None,
                    attempts=HTTP_ATTEMPTS):
    try:
        data = fetch_json(url, extra_headers, attempts=attempts)
        record_source(source, ok=True)
        return data
    except Exception as e:
        print(f"  WARNING: 無法取得 {url}: {e}", file=sys.stderr)
        record_source(source, ok=False, error=f"{type(e).__name__}: {e}")
        return default


def fetch_text(url, extra_headers=None, attempts=HTTP_ATTEMPTS):
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
        "Accept": "text/csv,application/json,*/*",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    return _read_with_retry(req, url, attempts).decode("utf-8")


def safe_fetch_text(url, extra_headers=None, default="", source=None,
                    attempts=HTTP_ATTEMPTS):
    try:
        text = fetch_text(url, extra_headers, attempts=attempts)
        record_source(source, ok=True)
        return text
    except Exception as e:
        print(f"  WARNING: 無法取得 {url}: {e}", file=sys.stderr)
        record_source(source, ok=False, error=f"{type(e).__name__}: {e}")
        return default


# ──────────────────────────────────────────────
# 日期解析
# ──────────────────────────────────────────────
def roc_to_date(s):
    s = s.strip().replace("/", "")
    if len(s) == 7:
        y, m, d = int(s[:3]) + 1911, int(s[3:5]), int(s[5:7])
    elif len(s) == 6:
        y, m, d = int(s[:2]) + 1911, int(s[2:4]), int(s[4:6])
    else:
        raise ValueError(f"Unknown ROC date: {s!r}")
    return date(y, m, d)


def parse_period(period_str):
    parts = re.split(r"[～~]", period_str.strip())
    return roc_to_date(parts[0]), roc_to_date(parts[1])


def ad_to_date(s):
    """西元 'YYYYMMDD' → date；格式不符或空值回 None（報價 dict 的 date 欄位用）。"""
    s = (s or "").strip()
    if len(s) != 8 or not s.isdigit():
        return None
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def fmt_short(d):
    return f"{d.month}/{d.day}"


# ──────────────────────────────────────────────
# 文字清理
# ──────────────────────────────────────────────
def clean_name(raw):
    """
    移除 HTML 標籤，以及 TPEx 名稱中內嵌的相對 URL。
    例：'尚茂(../../mainboard/listed/company-detail.html?code=8291)' → '尚茂'
    """
    s = re.sub(r"<[^>]+>", "", str(raw))
    # TPEx 名稱格式：股名(相對URL)
    s = re.sub(r"\([^)]*(?:\.\./|https?://)[^)]*\)", "", s)
    # 股名會直接進到頁面文字與 data-* 屬性：殘缺標籤或引號在入口就拿掉
    return re.sub(r"[<>\"'`\\]", "", s).strip()


def is_regular_stock(code):
    """只保留 4 位股票代號（跳過可轉債、權證等 5+ 位，以及任何非英數字元）。"""
    return re.fullmatch(r"[0-9A-Z]{4}", code) is not None


def _biz_days_between(start, end):
    """start~end（含兩端）的營業日數。僅跳週末——換算窗口 7/27–8/18 無國定假日。"""
    n, d = 0, start
    while d <= end:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


def _add_biz_days(start, n):
    """自 start 起算的第 n 個營業日（start 本身為第 1 日）。"""
    d = start
    while d.weekday() >= 5:
        d += timedelta(days=1)
    count = 1
    while count < n:
        d += timedelta(days=1)
        if d.weekday() < 5:
            count += 1
    return d


def apply_new_rule_period(ann_date, period_start, period_end):
    """
    處置新制（2026-08-10）過渡換算：把「生效前公告、且跨過生效日仍在處置中」
    的案子，換算成新制實際迄日。兩市場 API 都不會回頭改舊紀錄，故須自行計算。

    - 生效日起公告者：API 已是新制日數，原樣返回
    - 生效前已結束者：不受影響，原樣返回
    - 其餘：迄日 = 自起始日起第 5（涉當沖警示者 7）個營業日，
      但至少到生效日前一交易日（生效日前已達日數者當日解除），
      且不得晚於原迄日（新制只縮短、不延長）
    """
    if ann_date >= NEW_RULE_DATE or period_end < NEW_RULE_DATE:
        return period_end
    orig_len = _biz_days_between(period_start, period_end)
    new_len  = NEW_RULE_DAYS_DT if orig_len >= OLD_RULE_DAYS_DT else NEW_RULE_DAYS
    new_end  = max(_add_biz_days(period_start, new_len), NEW_RULE_PREV_DAY)
    return min(new_end, period_end)


def get_auction_type(detail_text, measures_text="", period_end=None):
    """撮合方式。period_end 請傳「新制換算後」的迄日（見 apply_new_rule_period）。"""
    txt = f"{detail_text} {measures_text}"
    # 新制公告文字：TWSE 寫「約每二分鐘」、TPEx 寫「約每2分鐘」
    # （"二分鐘"/"2分鐘" 不會誤匹配舊制的 "二十分鐘"/"20分鐘"，字元不連續）
    if "二分鐘" in txt or "2分鐘" in txt:
        return "2分撮合"
    # 生效日起仍在處置中者，撮合一律改 2 分鐘——舊公告條文仍寫 5／20 分，須覆寫
    if period_end is not None and period_end >= NEW_RULE_DATE:
        return "2分撮合"
    if "五分鐘" in detail_text or "5分鐘" in detail_text:
        return "5分撮合"
    if "二十分鐘" in detail_text or "20分鐘" in detail_text:
        return "20分撮合"
    if "第一次處置" in measures_text:
        return "5分撮合"
    if "第二次處置" in measures_text:
        return "20分撮合"
    return "5分撮合"


def get_disposition_count(measures_text):
    m = re.search(r"第([一二三四五六七八九十]+)次處置", measures_text)
    if m:
        d = {"一":1,"二":2,"三":3,"四":4,"五":5,"六":6,"七":7,"八":8,"九":9,"十":10}
        return d.get(m.group(1), 1)
    return 1


# ──────────────────────────────────────────────
# 資料抓取與正規化
# ──────────────────────────────────────────────
def _invalid_source(source, message):
    record_source(source, ok=False, error=f"格式驗證失敗：{message}")
    raise ValueError(f"{source}: {message}")


def _validate_rows(raw_rows, source, required, code_key=None):
    """
    格式驗證。給 code_key 時，代號明確「不是一般股票」的列（可轉債 5 碼、
    權證 6 碼…）略過驗證 —— 它們之後本來就會被過濾掉，其欄位空白不該讓整班
    中止（2026-11-06 TPEx 備援疑似即因此被拒）。代號空白的列仍照常驗證：
    那無法判斷是否為一般股票，也可能是欄位改名這類格式變更，必須擋下。
    """
    if not isinstance(raw_rows, list):
        _invalid_source(source, "預期資料列陣列")
    for i, row in enumerate(raw_rows):
        if code_key and isinstance(row, dict):
            code = clean_name(str(row.get(code_key) or ""))
            if code and not is_regular_stock(code):
                continue
        if not isinstance(row, dict) or any(
                k not in row or not isinstance(row[k], str) or not row[k].strip()
                for k in required):
            _invalid_source(source, f"第 {i + 1} 列缺少有效欄位 {required}")
    return raw_rows


# 處置公告查詢區間。只查「目前公告中」會讓期滿的處置立刻消失——近期出關清單與
# 出關績效統計就是因此從 2026-09 起完全沒有新資料。近期出關要往回看 30 個營業日
# （含國定假日約 45 個日曆日），留餘裕取 60 天；往後 14 天涵蓋已公告待生效者。
DISPOSAL_LOOKBACK_DAYS  = 60
DISPOSAL_LOOKAHEAD_DAYS = 14

_RWD_PUNISH_FIELDS = {"公布日期": "Date", "證券代號": "Code", "證券名稱": "Name",
                      "處置起迄時間": "DispositionPeriod", "處置措施": "DispositionMeasures",
                      "處置內容": "Detail"}


def _disposal_window():
    target = LAST_TRADE_DATE
    if not target:
        raise ValueError("目標資料日未知，無法決定處置公告查詢區間")
    return (target - timedelta(days=DISPOSAL_LOOKBACK_DAYS),
            target + timedelta(days=DISPOSAL_LOOKAHEAD_DAYS))


def _rwd_punish_rows(data):
    """RWD 回應轉成 openapi 欄位格式，以便沿用 normalize_twse_rows。"""
    if not isinstance(data, dict) or data.get("stat") != "OK":
        raise ValueError(f"stat={data.get('stat') if isinstance(data, dict) else type(data).__name__}")
    fields, rows = data.get("fields"), data.get("data")
    if not isinstance(fields, list) or not isinstance(rows, list):
        raise ValueError("fields/data 不是陣列")
    missing = [f for f in _RWD_PUNISH_FIELDS if f not in fields]
    if missing:
        raise ValueError(f"缺少欄位 {missing}")
    out = []
    for r in rows:
        if not isinstance(r, list) or len(r) < len(fields):
            raise ValueError("資料列長度不符")
        d = dict(zip(fields, r))
        # 少數列的公布日期帶「*」前綴（探測期間 336 筆中 11 筆）
        out.append({dst: str(d.get(src) or "").lstrip("*").strip()
                    for src, dst in _RWD_PUNISH_FIELDS.items()})
    return out


def fetch_twse_disposal_raw():
    """上市處置公告（openapi 欄位格式）。RWD 失敗或格式不符時改用 openapi。"""
    try:
        start, end = _disposal_window()
        url = (f"{TWSE_PUNISH_RWD}?response=json"
               f"&startDate={start:%Y%m%d}&endDate={end:%Y%m%d}")
        data = safe_fetch_json(url, {"Referer": "https://www.twse.com.tw/"},
                               default=None, source="twse_punish")
        if not source_ok("twse_punish"):
            raise ValueError(SOURCE_STATUS["twse_punish"].get("error"))
        rows = _rwd_punish_rows(data)
        SOURCE_STATUS["twse_punish"]["endpoint"] = TWSE_PUNISH_RWD
        return rows
    except ValueError as exc:
        reason = str(exc)
        print(f"  WARNING: 上市處置 RWD 無法採用（{reason}），改用 openapi（約晚一天）",
              file=sys.stderr)
    raw = safe_fetch_json(TWSE_PUNISH_API, default=None, source="twse_punish")
    if source_ok("twse_punish"):
        SOURCE_STATUS["twse_punish"].update(endpoint=TWSE_PUNISH_API, fallback_reason=reason)
    return raw


def normalize_twse_rows(raw_rows):
    _validate_rows(raw_rows, "twse_punish", ("Code", "Date", "DispositionPeriod"),
                   code_key="Code")
    result = []
    for row in raw_rows:
        code = row.get("Code", "").strip()
        if not code or not is_regular_stock(code):
            continue
        try:
            ann_date = roc_to_date(row["Date"])
            period_start, period_end = parse_period(row["DispositionPeriod"])
            if period_start > period_end:
                raise ValueError("處置起日晚於迄日")
        except (ValueError, TypeError, KeyError) as exc:
            _invalid_source("twse_punish", f"{code} 日期無效：{exc}")
        detail   = row.get("Detail", "")
        measures = row.get("DispositionMeasures", "")
        period_end = apply_new_rule_period(ann_date, period_start, period_end)
        result.append({
            "code": code,
            "name": clean_name(row.get("Name", "")),
            "exchange": "TWSE",
            "ann_date": ann_date,
            "period_start": period_start,
            "period_end": period_end,
            "auction": get_auction_type(detail, measures, period_end),
            "disp_count": get_disposition_count(measures),
        })
    # record_source 會整筆重設；保留抓取階段記下的端點與備援原因（manifest／健康列要用）
    kept = {k: v for k, v in SOURCE_STATUS.get("twse_punish", {}).items()
            if k in ("endpoint", "fallback_reason")}
    record_source("twse_punish", ok=True, rows=len(result))
    SOURCE_STATUS["twse_punish"].update(kept)
    return result


_SECURITY_CODE = re.compile(r"\d{4,6}[A-Z]?")


def _is_tpex_placeholder(values):
    """
    TPEx「本日無資料」占位列：某欄寫著「本日無…」且整列沒有任何證券代號。

    已知兩種格式：單欄版 ['本日無公布注意交易累計資訊']（2026-09）；以及補滿全部
    欄位的版本——公布日期為當天、處置內容寫「本日無處置資料」、其餘欄位空白
    （2026-11-13 抓到；11-06 與 10-14 停更的根因）。後者長度與資料列相同，
    舊的「單欄白名單」認不得，會被當成資料列而因代號空白中止整班。

    「沒有證券代號」是關鍵條件：只要列裡有代號，就算某欄出現「本日無…」也
    絕不當成占位列吞掉，避免誤刪真實資料。
    """
    texts = [str(v).strip() for v in values if v is not None]
    return (any(t.startswith("本日無") for t in texts)
            and not any(_SECURITY_CODE.fullmatch(t) for t in texts))


def _tpex_rows_to_dicts(fields, rows):
    """
    TPEx 表格 API 的 {fields, data} 轉成 list[dict]。

    只略過已知格式的「本日無資料」占位列（見 _is_tpex_placeholder）；
    未知短列是格式錯誤，不冒充零筆。
    """
    if not isinstance(fields, list) or not isinstance(rows, list):
        raise ValueError("TPEx fields/data 必須為陣列")
    out = []
    for row in rows:
        if isinstance(row, list) and _is_tpex_placeholder(row):
            continue
        if not isinstance(row, list) or not fields or len(row) < len(fields):
            raise ValueError("TPEx 未知短列或缺少欄位")
        if any(value is None or not isinstance(value, (str, int, float)) for value in row[:len(fields)]):
            raise ValueError("TPEx 欄位不是有效純量")
        out.append({f: str(row[i]) for i, f in enumerate(fields)})
    return out


def _tpex_table_rows(raw, source, required, code_key=None):
    try:
        table = raw["tables"][0]
        if not set(required).issubset(table["fields"]):
            raise ValueError("必要欄位缺漏")
        rows = _tpex_rows_to_dicts(table["fields"], table["data"])
        return _validate_rows(rows, source, required, code_key=code_key)
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        _invalid_source(source, str(exc))


def fetch_and_normalize_tpex(referer):
    try:
        start, end = _disposal_window()
        url = f"{TPEX_DISPOSAL}?startDate={start:%Y/%m/%d}&endDate={end:%Y/%m/%d}&response=json"
    except ValueError:
        url = TPEX_DISPOSAL
    raw = safe_fetch_json(url, {"Referer": referer},
                          default={"tables": [{"fields":[],"data":[]}]},
                          source="tpex_disposal")
    if not source_ok("tpex_disposal"):
        reason = SOURCE_STATUS["tpex_disposal"]["error"]
        try:
            raw_backup = fetch_json(TPEX_DISPOSAL_BACKUP)
            fields = {"Date": "公布日期", "SecuritiesCompanyCode": "證券代號",
                      "CompanyName": "證券名稱", "DispositionPeriod": "處置起訖時間",
                      "DisposalCondition": "處置內容"}
            if isinstance(raw_backup, list):
                raw_backup = [r for r in raw_backup
                              if not (isinstance(r, dict) and _is_tpex_placeholder(r.values()))]
            _validate_rows(raw_backup, "tpex_disposal", tuple(fields),
                           code_key="SecuritiesCompanyCode")
            rows = [{dst: row.get(src) or "" for src, dst in fields.items()}
                    for row in raw_backup]
            result = _normalize_tpex_disposal_rows(rows)
            _validate_tpex_backup(result)
            record_source("tpex_disposal", ok=True, rows=len(result),
                          as_of=max(r["ann_date"] for r in result))
            SOURCE_STATUS["tpex_disposal"].update(
                endpoint=TPEX_DISPOSAL_BACKUP, fallback_reason=reason)
            print(f"  TPEx 使用官方 OpenAPI 備援：{len(result)} 筆；主來源失敗：{reason}")
            return result
        except Exception as exc:
            failure = f"主來源：{reason}；備援：{type(exc).__name__}: {exc}"
            print(f"  WARNING: TPEx 備援拒絕採用：{exc}", file=sys.stderr)
            try:
                rows, origin = _carry_forward_tpex()
            except ValueError as cf_exc:
                record_source("tpex_disposal", ok=False, error=f"{failure}；無法沿用：{cf_exc}")
                return []
            # ok 維持 False：這是過期資料，必須出現在降級清單、頁面與 manifest 裡
            record_source("tpex_disposal", ok=False, as_of=origin, rows=len(rows),
                          error=f"主來源與官方備援皆失敗，沿用 {origin} 已驗證資料（{failure}）")
            SOURCE_STATUS["tpex_disposal"]["carried_from"] = origin.isoformat()
            print(f"  WARNING: TPEx 處置公告暫時無法取得，沿用 {origin} 的 {len(rows)} 筆"
                  f"已驗證資料（頁面會標示）", file=sys.stderr)
            return rows
    rows = _tpex_table_rows(raw, "tpex_disposal", ("證券代號", "公布日期", "處置起訖時間"),
                            code_key="證券代號")
    result = _normalize_tpex_disposal_rows(rows)
    record_source("tpex_disposal", ok=True, rows=len(result))
    SOURCE_STATUS["tpex_disposal"]["endpoint"] = TPEX_DISPOSAL
    return result


# 上櫃處置公告沿用的期限（日曆日）。涵蓋長週末＋單日故障；超過就中止讓人工介入，
# 避免源站長期掛掉時網站默默顯示越來越舊的上櫃資料。
TPEX_CARRY_FORWARD_MAX_DAYS = 7


def _carry_forward_tpex():
    """
    主來源與官方備援都失敗時，沿用上一份已驗證快照（dispo.json）的上櫃處置紀錄。

    背景：2026-11-06 TPEx 源站整晚回 HTTP 520，備援也被驗證拒絕，兩班都中止——
    上市資料明明正常，整個網站卻停更一個交易日。上櫃處置紀錄有明確起迄日，
    沿用後由 group_into_batches 依今天重新分類（到期的自然移到出關），
    唯一缺的是故障當天新公告的上櫃案件，頁面會明示沿用日期。

    期限以「最初那份真正抓到的資料日」計算：前一份快照若本身就是沿用來的，
    沿用 carried_from 而非快照日期，避免每天串接、無限期顯示舊資料。
    """
    path = REPO_ROOT / "dispo.json"
    try:
        prev = json.loads(path.read_text(encoding="utf-8"))
        origin = date.fromisoformat(
            ((prev.get("sources") or {}).get("tpex_disposal") or {}).get("carried_from")
            or prev["date"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"沒有可沿用的已驗證快照（{type(exc).__name__}）")
    target = LAST_TRADE_DATE
    if not target:
        raise ValueError("目標資料日未知")
    if origin > target:
        raise ValueError(f"既有資料日 {origin} 晚於目標日 {target}")
    if (target - origin).days > TPEX_CARRY_FORWARD_MAX_DAYS:
        raise ValueError(f"最近一次取得的上櫃資料是 {origin}，"
                         f"已超過 {TPEX_CARRY_FORWARD_MAX_DAYS} 天沿用期限")
    entries = [e for key in ("active", "upcoming", "released")
               for e in prev.get(key) or [] if e.get("exchange") == "TPEx"]
    try:
        rows = [_row_from_entry(e) for e in entries]
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError(f"既有快照的上櫃紀錄格式不符（{type(exc).__name__}）")
    return rows, origin


def _validate_tpex_backup(rows):
    """OpenAPI 缺少查詢區間/產製日：保守拒絕無法證明新鮮度的結果。"""
    target = LAST_TRADE_DATE
    if not target or not rows or max(r["ann_date"] for r in rows) != target:
        raise ValueError("備援無有效股票或最新公告日不等於目標資料日")
    previous = json.loads((REPO_ROOT / "dispo.json").read_text(encoding="utf-8"))
    if date.fromisoformat(previous["date"]) > target:
        raise ValueError("備援目標日早於既有資料日")
    # 逐事件核對，不只比檔數；不把快取合併進新資料。
    def key(row):
        return tuple(str(row[k]) for k in ("code", "ann_date", "period_start", "period_end"))
    available = {key(row) for row in rows}
    for row in previous["active"] + previous["upcoming"]:
        if row["exchange"] == "TPEx" and date.fromisoformat(row["period_end"]) >= target:
            if key(row) not in available:
                raise ValueError(f"備援遺漏既有有效處置事件：{row['code']}")


def _normalize_tpex_disposal_rows(rows):
    result = []
    for d in rows:
        code = clean_name(d.get("證券代號", ""))
        if not code or not is_regular_stock(code):
            continue
        pub_date_str = d.get("公布日期", "")
        period_str   = d.get("處置起訖時間", "")
        measures     = d.get("處置內容", "")
        try:
            ann_date = roc_to_date(pub_date_str.replace("/", ""))
            period_start, period_end = parse_period(period_str)
            if period_start > period_end:
                raise ValueError("處置起日晚於迄日")
        except (ValueError, TypeError) as exc:
            _invalid_source("tpex_disposal", f"{code} 日期無效：{exc}")
        period_end = apply_new_rule_period(ann_date, period_start, period_end)
        result.append({
            "code": code,
            "name": clean_name(d.get("證券名稱", "")),
            "exchange": "TPEx",
            "ann_date": ann_date,
            "period_start": period_start,
            "period_end": period_end,
            "auction": get_auction_type(measures, measures, period_end),
            "disp_count": get_disposition_count(measures),
        })
    return result


def fetch_taiex():
    """回傳最新一日加權指數資料，找不到時回傳 None。"""
    data = safe_fetch_json(TWSE_MI_INDEX, default={}, source="taiex")
    rows = data.get("data", [])
    if not rows:
        return None
    last = rows[-1]
    try:
        close  = float(last[4].replace(",", ""))
        change = float(last[5].replace(",", ""))
        prev   = close - change
        pct    = (change / prev * 100) if prev != 0 else 0.0
        roc_date = last[0].replace("/", "")  # '115/06/23' → '1150623'
        return {
            "收盤指數":   f"{close:.2f}",
            "漲跌點數":   f"{abs(change):.2f}",
            "漲跌百分比": f"{abs(pct):.2f}",
            "漲跌":       "+" if change >= 0 else "-",
            "日期":       roc_date,
        }
    except (ValueError, IndexError):
        return None


def fetch_recent_trading_days(today):
    """
    回傳資料日本月及前兩月的實際交易日（由 FMTQIK 推導），由舊到新排序。

    這是判斷「真正的前一個交易日」的地面真相來源——比「上次腳本成功執行的
    日期」（data/last_counts.json 的 baseline）更可靠。baseline 混淆了「市場
    休市」與「我們自己的排程漏跑」這兩件事：一旦腳本連續多天沒跑成功（如
    2026-09-11～09-15 的 TPEx 崩潰事故），baseline 會停在事故前最後一天，
    被誤當成「前一交易日」，導致「今日恢復交易」與 KPI 對比基準整批算錯。
    FMTQIK 本身只在真實交易日發布資料，天然正確跳過週末與國定假日，且不受
    我們自己排程是否執行影響。

    任一月份不可驗證就回傳空清單，不以執行日期或平日推測休市。
    """
    months = [today.replace(day=1)]
    for _ in range(2):
        months.append((months[-1] - timedelta(days=1)).replace(day=1))
    days = set()
    for month in months:
        data = safe_fetch_json(f"{TWSE_MI_INDEX}&date={month:%Y%m%d}", source="trading_calendar")
        try:
            if not isinstance(data, dict) or data.get("stat") != "OK" or not data.get("data"):
                raise ValueError(f"{month:%Y-%m} 日曆資料不可用")
            for row in data["data"]:
                d = roc_to_date(str(row[0]).replace("/", ""))
                if d.replace(day=1) != month:
                    raise ValueError("日曆回應月份不符")
                if d <= today:
                    days.add(d)
        except (ValueError, IndexError, TypeError) as exc:
            record_source("trading_calendar", ok=False, error=str(exc))
            return []
    if today not in days:
        record_source("trading_calendar", ok=False, error=f"交易日曆尚未涵蓋報價日 {today}")
        return []
    record_source("trading_calendar", ok=True, as_of=max(days), rows=len(days))
    return sorted(days)


def fetch_twse_stock_quotes():
    """
    回傳 TWSE 全股日資料 dict：{code: {close, change, change_pct, vol_k, monthly_avg}}.
    - vol_k: 成交量（千股 = 張）
    - monthly_avg: 月均價（STOCK_DAY_AVG_ALL）
    TPEx 股票不在此資料中，呼叫後查不到會回傳 None。
    """
    # STOCK_DAY_ALL 已由 TWSE 改為 CSV 格式（欄位：日期,證券代號,證券名稱,
    # 成交股數,成交金額,開盤價,最高價,最低價,收盤價,漲跌價差,成交筆數）
    resp_date, day_quotes = _fetch_twse_stock_day_csv()

    avg_resp = safe_fetch_json(TWSE_STOCK_AVG, default={})
    avg_map = {}
    for row in avg_resp.get("data", []):
        if len(row) >= 4 and row[0] and row[3]:
            avg_map[row[0]] = row[3]

    result = {}
    for code, (close, change, vol_k) in day_quotes.items():
        try:
            prev   = close - change if close is not None else None
            pct    = (change / prev * 100) if (prev and prev != 0) else None
            mavg_s = avg_map.get(code, "")
            mavg   = float(mavg_s.replace(",", "")) if mavg_s else None
        except (ValueError, TypeError):
            continue
        result[code] = {
            "close": close, "change": change, "change_pct": pct,
            "vol_k": vol_k, "monthly_avg": mavg,
            "date": resp_date,
        }
    return result


def _fetch_twse_stock_day_csv():
    """
    抓取 STOCK_DAY_ALL（TWSE 全股當日收盤）CSV，回傳
    (resp_date_yyyymmdd, {code: (close, change, vol_k)})。
    CSV 欄位索引：0=日期(民國) 1=代號 2=名稱 3=成交股數 8=收盤價 9=漲跌價差
    """
    text = safe_fetch_text(TWSE_STOCK_DAY, default="", source="twse_quotes")
    resp_date = ""
    quotes = {}
    if not text:
        return resp_date, quotes
    for r in csv.reader(io.StringIO(text)):
        # 僅接受資料列：第一欄為 7 碼民國日期（跳過標題與雜訊列）
        if len(r) < 11 or not (r[0].isdigit() and len(r[0]) == 7):
            continue
        if not resp_date:
            resp_date = str(int(r[0][:3]) + 1911) + r[0][3:]  # 民國→西元 yyyymmdd
        code = r[1].strip()
        if not code:
            continue
        try:
            close  = float(r[8].replace(",", "")) if r[8].strip() not in ("", "--", "---") else None
            change = float(r[9].replace(",", "")) if r[9].strip() not in ("", "--", "---") else 0.0
            vol_k  = int(r[3].replace(",", "")) // 1000 if r[3].strip() else 0
        except (ValueError, TypeError):
            continue
        quotes[code] = (close, change, vol_k)
    # R02：抓取成功才補登資料日與筆數（失敗時 safe_fetch_text 已記 ok=False，
    # 不可在這裡覆寫成成功）。
    if source_ok("twse_quotes"):
        record_source("twse_quotes", ok=True, as_of=resp_date or None, rows=len(quotes))
    return resp_date, quotes


def fetch_tpex_quotes():
    """
    TPEx 全上櫃收盤 {code: {close, change, change_pct, vol_k, date}}。
    date 為 AD yyyymmdd（openapi 回傳 ROC 7 碼）。
    """
    raw = safe_fetch_json(TPEX_QUOTES, default=[], source="tpex_quotes") or []
    out = {}
    for r in raw:
        code = (r.get("SecuritiesCompanyCode") or "").strip()
        if not code:
            continue
        try:
            close_s = (r.get("Close") or "").replace(",", "").strip()
            close   = float(close_s) if close_s not in ("", "--", "---") else None
            chg_s   = (r.get("Change") or "").replace(",", "").strip()
            change  = float(chg_s) if chg_s not in ("", "--", "---") else 0.0
            vol_k   = int((r.get("TradingShares") or "0").replace(",", "")) // 1000
            d       = (r.get("Date") or "").strip()
            ad      = (str(int(d[:3]) + 1911) + d[3:]) if (len(d) == 7 and d.isdigit()) else ""
        except (ValueError, TypeError):
            continue
        prev = close - change if close is not None else None
        pct  = (change / prev * 100) if (prev and prev != 0) else None
        out[code] = {"close": close, "change": change, "change_pct": pct,
                     "vol_k": vol_k, "date": ad}
    if source_ok("tpex_quotes"):
        as_of = next((q["date"] for q in out.values() if q.get("date")), None)
        record_source("tpex_quotes", ok=True, as_of=as_of, rows=len(out))
    return out


def fetch_tpex_stock_history(code, today, since=None):
    """
    TPEx 個股最近 2 個月日成交（www afterTrading/tradingStock）。
    回傳 [{date, close, vol_k}] 由舊到新，與 fetch_twse_stock_history 同型。
    欄位: [日期, 成交仟股, 成交仟元, 開, 高, 低, 收, 漲跌, 筆數]（量已是千股=張）
    """
    records = {}
    # 與 TWSE 版同一慣例：since 未給維持「當月+前一月」，給了就抓齊整個區間
    if since is None:
        spans = [( (today.year, today.month - b) if today.month - b > 0
                   else (today.year - 1, today.month - b + 12) ) for b in range(2)]
    else:
        spans = _months_between(since, today)
    for y, m in spans:
        url = f"{TPEX_STOCK_HIST}?code={code}&date={y}/{m:02d}/01&response=json"
        # attempts=1：逐檔迴圈會跑數十次，全面故障時重試會把延遲乘上數十倍；
        # 個股歷史抓不到只會少算門檻，本來就能優雅降級，不值得重試。
        data = safe_fetch_json(url, {"Referer": TPEX_REFERER_D}, default={}, attempts=1)
        tables = data.get("tables") or [{}]
        for row in (tables[0].get("data") or []):
            try:
                d     = roc_to_date(row[0].replace("/", ""))
                close = float(row[6].replace(",", ""))
                vol_k = int(float(row[1].replace(",", "")))
                if close > 0:
                    records[d] = {"date": d, "close": close, "vol_k": vol_k}
            except (ValueError, IndexError):
                pass
    return sorted(records.values(), key=lambda x: x["date"])


_CN_INT = {"一":1,"二":2,"三":3,"四":4,"五":5,
           "六":6,"七":7,"八":8,"九":9,"十":10,"十一":11,"十二":12}
_DOW_ZH = ["一","二","三","四","五","六","日"]

def cn_to_int(s):
    return _CN_INT.get(s, 0)

def next_weekday(d):
    """返回 d 之後的下一個交易日（僅跳週末，不排除假日）。"""
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


# 最後實際交易日（main 由報價資料日填入）。連續達標是否中斷的正確判準：
# 最後達標日 >= 最後交易日 ⇒ 未有交易日空手而過，連續仍活著。
# 僅靠 next_weekday 會把颱風假等非週末休市誤判為中斷。
LAST_TRADE_DATE = None


def streak_is_alive(latest_end, today):
    if LAST_TRADE_DATE is not None:
        return latest_end >= LAST_TRADE_DATE
    return next_weekday(latest_end) > today

def prev_trading_day(today, baseline=None, trading_days=None):
    """
    只用已驗證交易日；baseline 保留呼叫相容性，但不是市場日曆。
    查不到時回傳 None，呼叫端須明示未確認，不猜測平日或使用上次執行日。
    """
    if trading_days:
        earlier = [d for d in trading_days if d < today]
        if earlier:
            return max(earlier)

    return None


def fmt_weekday(d):
    return f"{d.month}/{d.day}（{_DOW_ZH[d.weekday()]}）"


def analyze_criteria(raw):
    """
    解析原始累計標準字串，回傳結構化資料。
    例：'115年6月17日至115年6月18日連續二次115年6月15日至115年6月18日連續四次'

    回傳欄位（2026-09 review R09 修正，區分「歷史最高」與「目前仍活著的連續」）：
    - entries：解析出的所有區段（連續/累計），供「最近達標」摘要列表顯示用，
      是對過去事實的忠實記錄，不代表現在的狀態。
    - max_consecutive、latest_end：舊欄位維持不變，僅供歷史摘要顯示——這兩者
      各自獨立取「所有 entries 裡的最大值」，可能來自不同的 entry（例如
      max_consecutive 來自很久以前一段已經結束的連續，latest_end 卻來自後來
      一段較弱的累計條件），組合起來會產生「目前存在著一段活著的連續紀錄」
      的錯覺，但那段連續其實早就斷了。舊版直接拿這兩個值判斷「現在」的狀態
      正是 R09 的根因：實測「8/3–8/5 連續三次」在 9/8 執行時仍被標成
      「已達處置條件・待公告」。
    - current_streak、current_streak_end：目前仍在計算中的連續次數，一定
      來自「同一個」連續型 entry（end 最新的那個連續 entry），不會混用不同
      entry 的次數與日期；沒有連續型 entry 時為 (0, None)。呼叫端還要另外
      用 streak_is_alive(current_streak_end, today) 確認這個 entry 本身
      有沒有已經中斷（本函式只負責正確配對次數與日期，不判斷是否還活著）。
    - current_cumulative：目前仍在計算中的累計次數，來自 end 最新的累計型
      entry；沒有累計型 entry 時為 0。法規「30日內累計6次」與「連續3日」是
      各自獨立的觸發條件，舊版排序/危險度完全沒有用到這個欄位。
    """
    pattern = r'(\d+)年(\d+)月(\d+)日至(\d+)年(\d+)月(\d+)日(連續|累計)([一二三四五六七八九十]+)次'
    matches = re.findall(pattern, raw)
    if not matches:
        return None
    entries = []
    for y1, m1, d1, y2, m2, d2, kind, cn in matches:
        try:
            start = date(int(y1)+1911, int(m1), int(d1))
            end   = date(int(y2)+1911, int(m2), int(d2))
            cnt   = cn_to_int(cn)
            entries.append({"start": start, "end": end, "kind": kind, "count": cnt, "cn": cn})
        except Exception:
            pass
    if not entries:
        return None
    max_consec = max((e["count"] for e in entries if e["kind"] == "連續"), default=0)
    latest_end = max(e["end"] for e in entries)

    consec_entries = [e for e in entries if e["kind"] == "連續"]
    if consec_entries:
        cur = max(consec_entries, key=lambda e: e["end"])
        current_streak, current_streak_end = cur["count"], cur["end"]
    else:
        current_streak, current_streak_end = 0, None

    cumul_entries = [e for e in entries if e["kind"] == "累計"]
    current_cumulative = max((e["count"] for e in cumul_entries), default=0)

    return {"entries": entries, "max_consecutive": max_consec, "latest_end": latest_end,
            "current_streak": current_streak, "current_streak_end": current_streak_end,
            "current_cumulative": current_cumulative}


def render_risk_detail(analysis, today, quote=None, extra_html=""):
    """
    生成處置門檻進度詳情，放在 .table-row 內 grid-column: 1/-1 的欄位。
    quote: dict {close, change, change_pct, vol_k, monthly_avg} 或 None
    extra_html: 在進度條後追加的額外內容（如觸發條件區塊）
    """
    if not analysis:
        return ""

    max_c       = analysis["max_consecutive"]
    latest_end  = analysis["latest_end"]

    # R09：連續3日門檻的存活判斷／風險日推算，必須綁在 current_streak_end
    # （與 current_streak 同一筆 entry），不能用 latest_end——latest_end
    # 可能來自「累計」型 entry，用它判斷連續是否還活著會誤判。
    cur_streak     = analysis["current_streak"]
    cur_streak_end = analysis["current_streak_end"]
    streak_alive   = cur_streak_end is not None and streak_is_alive(cur_streak_end, today)
    live_streak    = cur_streak if streak_alive else 0
    cumulative_hit = analysis["current_cumulative"] >= 6

    # ── 達標摘要 ──
    parts = []
    for e in analysis["entries"]:
        parts.append(
            f'<span class="mono text-yellow-200">{e["kind"]}{e["cn"]}次</span>'
            f'<span class="text-slate-500"> ({fmt_short(e["start"])}–{fmt_short(e["end"])})</span>'
        )
    summary_html = (
        f'<div class="flex flex-wrap gap-x-3 gap-y-0.5 mb-1.5">'
        f'<span class="text-slate-500">最近達標：</span>'
        + "、".join(parts)
        + f'<span class="text-slate-500 ml-2">最後達標日：</span>'
        f'<span class="mono text-slate-300">{fmt_weekday(latest_end)}</span>'
        f'</div>'
    )

    # ── 報價補充（報價日 + 偏離月均）──
    # R15：收盤/漲跌%/量在列摘要的 _quote_span 已經有了，明細再列一次只是讓
    # 手機滑動距離變長。這裡只保留列上沒有的兩項：報價資料日與偏離月均。
    # 報價日必須取自 quote 本身的資料日，不可用 latest_end（那是「最後注意
    # 達標日」，與報價日是兩件事；兩者不同日時會把報價標成錯誤日期）。
    qdate = ad_to_date(quote.get("date")) if quote else None
    mavg  = quote.get("monthly_avg") if quote else None
    close = quote.get("close") if quote else None

    quote_parts = []
    if qdate:
        quote_parts.append(f'<span class="text-slate-500">報價日</span>'
                           f'<span class="mono text-slate-300 ml-1">{fmt_weekday(qdate)} 收盤</span>')
    if close is not None and mavg and mavg > 0:
        dev = (close - mavg) / mavg * 100
        dev_clr = "text-red-400" if dev > 20 else ("text-amber-400" if dev > 10 else "text-slate-300")
        quote_parts.append(f'<span class="text-slate-500">偏離月均</span>'
                           f'<span class="mono {dev_clr} ml-1">{"+" if dev >= 0 else ""}{dev:.1f}%</span>')

    quote_html = (
        f'<div class="flex flex-wrap gap-x-4 gap-y-0.5 mb-1.5 border-l-2 border-slate-700 pl-2">'
        + "".join(quote_parts)
        + f'</div>'
    ) if quote_parts else ""

    # ── 風險預警 ──
    # R09：改用 live_streak／cumulative_hit 驅動，不再用 max_c（歷史最大值，
    # 可能早已失效）。累計次數達門檻是與連續次數獨立的觸發條件，舊版完全
    # 沒有處理，這裡補上專屬分支。
    if cumulative_hit and live_streak < 3:
        warn_html = (
            f'<div class="flex items-start gap-1.5">'
            f'<span class="text-red-400 shrink-0 font-bold">！</span>'
            f'<span class="text-red-300">30日內已累計達{analysis["current_cumulative"]}次 ≥ 門檻，'
            f'是否處置與措施待官方公告確認</span>'
            f'</div>'
        )
    elif live_streak >= 5:
        warn_html = (
            f'<div class="flex items-start gap-1.5">'
            f'<span class="text-red-400 shrink-0 font-bold">！</span>'
            f'<span class="text-red-300">已達連續{live_streak}日 ≥ 門檻，是否處置與措施待官方公告確認</span>'
            f'</div>'
        )
    elif live_streak >= 3:
        warn_html = (
            f'<div class="flex items-start gap-1.5">'
            f'<span class="text-red-400 shrink-0 font-bold">！</span>'
            f'<span class="text-red-300">已達連續{live_streak}日門檻，'
            f'是否處置與措施待官方公告確認</span>'
            f'</div>'
        )
    elif live_streak == 2:
        warn_html = (
            f'<div class="flex items-start gap-1.5">'
            f'<span class="text-amber-400 shrink-0">⚠</span>'
            f'<span class="text-amber-200">'
            f'後續交易日若再達注意標準，可能達到 <span class="font-semibold text-white">連續3日門檻</span>；'
            f'<span class="text-red-300">是否處置與措施待官方公告確認</span></span>'
            f'</div>'
        )
    elif live_streak == 1:
        warn_html = (
            f'<div class="flex items-start gap-1.5">'
            f'<span class="text-yellow-500 shrink-0">●</span>'
            f'<span class="text-slate-300">'
            f'仍需後續連續兩個交易日達標，才可能達到連續3日門檻；以官方公告為準</span>'
            f'</div>'
        )
    elif cur_streak_end is not None:
        # R09：連續紀錄存在但已失效（不是舊版的「部分條件符合，待官方確認」
        # 這種含糊說法）——我們知道確切是哪段連續、何時中斷，直接講清楚。
        warn_html = (
            f'<div class="flex items-start gap-1.5">'
            f'<span class="text-slate-500 shrink-0">•</span>'
            f'<span class="text-slate-500">此波連續紀錄已於 '
            f'<span class="mono">{fmt_weekday(cur_streak_end)}</span> 中斷，需重新累積</span>'
            f'</div>'
        )
    else:
        warn_html = ""

    # R15：改成真正的 <details>，預設收合。舊版回傳一般 div，「可展開」其實
    # 永遠展開，每檔都把達標摘要＋門檻試算整段攤開，手機要滑很久才看得完下一檔。
    # 連續進度條不在這裡重複渲染——列摘要（render_notetrans_rows 的 prog）已經有
    # 同一組 3 點進度條，兩邊畫同一個數字只是佔版面。
    return (
        f'<details class="risk-detail" style="grid-column:1/-1">'
        f'<summary class="flex items-center gap-1 text-[11px] text-slate-500 '
        f'mt-1 pt-2 border-t border-slate-800/50">'
        f'<span>達標明細與門檻試算</span>{SVG_CHEV}'
        f'</summary>'
        f'<div class="text-[11px] leading-5 pb-1 pt-1">'
        + summary_html + quote_html + warn_html + extra_html
        + '</div></details>'
    )


def parse_criteria(raw):
    """
    供 fetch 函數使用的短標籤版，仍保留向後相容。
    """
    a = analyze_criteria(raw)
    if a:
        parts = [f"{e['kind']}{e['cn']}次 ({fmt_short(e['start'])}–{fmt_short(e['end'])})"
                 for e in a["entries"]]
        return " + ".join(parts)
    m = re.search(r'(連續.+?次|累計.+?次)', raw)
    return m.group(1) if m else raw[:30]


def fetch_twse_notetrans():
    """注意累計次數異常（TWSE，接近處置門檻）。只回傳 4 碼股票。"""
    data = safe_fetch_json(TWSE_NOTETRANS, default=[], source="twse_notetrans")
    if not source_ok("twse_notetrans"):
        return []
    # 當日沒有任何注意累計時，openapi 回的是「唯一一列、欄位全空」而不是空陣列。
    # 舊版把它當格式錯誤，頁面因此誤報「來源暫時無法取得」（2026-11-26、11-27、
    # 12-09）。只認這一種形狀：欄位名稱仍要齊全；多列中夾空列照樣視為格式錯誤。
    keys = ("Code", "RecentlyMetAttentionSecuritiesCriteria")
    if (isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict)
            and all(k in data[0] for k in keys)
            and not any(str(v or "").strip() for v in data[0].values())):
        data = []
    try:
        _validate_rows(data, "twse_notetrans", keys)
    except ValueError:
        return []
    record_source("twse_notetrans", ok=True, rows=len(data))
    return [
        {"code": r.get("Code",""), "name": clean_name(r.get("Name","")),
         "exchange": "TWSE",
         "criteria":     parse_criteria(r.get("RecentlyMetAttentionSecuritiesCriteria","")),
         "raw_criteria": r.get("RecentlyMetAttentionSecuritiesCriteria","")}
        for r in data if r.get("Code") and is_regular_stock(r.get("Code",""))
    ]


def fetch_tpex_warning():
    """TPEx 注意累計（接近處置門檻）。只回傳 4 碼股票。"""
    raw = safe_fetch_json(TPEX_WARNING, {"Referer": TPEX_REFERER_W},
                          default={"tables": [{"fields":[],"data":[]}]},
                          source="tpex_warning")
    if not source_ok("tpex_warning"):
        return []
    try:
        rows = _tpex_table_rows(raw, "tpex_warning",
                               ("證券代號", "證券名稱", "近期達本公司「公布注意交易資訊」標準之情形"))
    except ValueError:
        return []
    record_source("tpex_warning", ok=True, rows=len(rows))
    result = []
    for d in rows:
        code = clean_name(d.get("證券代號", ""))
        name = clean_name(d.get("證券名稱", ""))
        if not code or not is_regular_stock(code):
            continue
        rc = d.get("近期達本公司「公布注意交易資訊」標準之情形", "")
        result.append({"code": code, "name": name, "exchange": "TPEx",
                        "criteria": parse_criteria(rc), "raw_criteria": rc})
    return result


def fetch_twse_stock_history(code, today, since=None):
    """
    抓取個股最近 2 個月日成交資料（TWSE 舊版 exchangeReport/STOCK_DAY API）。
    回傳 [{date, close, vol_k}] 由舊到新排列，已去重。
    Fields: [日期, 成交股數, 成交金額, 開盤價, 最高價, 最低價, 收盤價, 漲跌價差, 成交筆數, 註記]
    """
    records = {}
    # since 未給時維持原本「當月+前一月」；給了就把區間內每個月都抓齊
    # （績效統計需要處置前的進場基準，跨月事件用兩個月會抓不到）。
    if since is None:
        spans = [( (today.year, today.month - b) if today.month - b > 0
                   else (today.year - 1, today.month - b + 12) ) for b in range(2)]
    else:
        spans = _months_between(since, today)
    for y, m in spans:
        url = f"{TWSE_STOCK_HIST}?response=json&date={y}{m:02d}01&stockNo={code}"
        data = safe_fetch_json(url, default={}, attempts=1)   # 同上：逐檔迴圈不重試
        if not isinstance(data, dict) or data.get("stat") != "OK":
            continue
        for row in data.get("data", []):
            try:
                d      = roc_to_date(row[0].replace("/", ""))
                close  = float(row[6].replace(",", ""))
                vol_k  = int(row[1].replace(",", "")) // 1000
                if close > 0:
                    records[d] = {"date": d, "close": close, "vol_k": vol_k}
            except (ValueError, IndexError):
                pass
    return sorted(records.values(), key=lambda x: x["date"])


def calculate_attention_thresholds(history, pct6=32.0, pct30=100.0):
    """
    依注意交易資訊「異常標準詳細數據」計算觸發門檻（免費資料可算的絕對條件）。
    - 第一款: 最近 6 個營業日累積收盤漲幅 ≥ pct6（TWSE 32% / TPEx 30%）。
      基準價為窗口前一日收盤（不含在 6 日窗口內）。
    - 第二款: 最近 30 個營業日「含當日」起迄收盤漲幅 ≥ pct30（兩市場皆 100%）。
      條文是「30 個營業日含當日起迄」，起日本身就是這 30 天之一（不是額外
      多抓一天當基準），故基準價為 nth_before(29)——window 為
      [latest-29, latest] 共 30 天，起日 latest-29 兼作基準與窗口第一天。
      R10 review：舊版誤用 nth_before(30)，等於用「窗口外的第 31 天」當
      基準，多算了一天。
    - 量參考: 60 日平均量（量/週轉率各款的部分依據，集中度條件不在此計算）。
    法規另有「與大盤及同類股差幅」相對條件無法以免費資料完整計算，
    故本門檻為「可能觸發的最低價位」（必要非充分）——僅供單一絕對價格
    條件試算，不代表完整觸發判定。
    回傳 dict 或 None（資料不足時）。
    """
    if len(history) < 7:
        return None

    latest       = history[-1]
    current_close = latest["close"]

    def nth_before(n):
        idx = len(history) - 1 - n
        return history[idx] if idx >= 0 else None

    result = {
        "current_close": current_close,
        "latest_date":   latest["date"],
        "history_days":  len(history),
    }

    ref6 = nth_before(6)
    if ref6:
        cum6 = (current_close - ref6["close"]) / ref6["close"] * 100
        thr6 = ref6["close"] * (1 + pct6 / 100)
        result["clause1"] = {
            "ref_date":  ref6["date"],
            "ref_close": ref6["close"],
            "cum_pct":   cum6,
            "pct":       pct6,
            "threshold": thr6,
            "diff_pct":  (thr6 - current_close) / current_close * 100,
            "triggered": current_close >= thr6,
        }
        # R10：下一交易日的 6 日窗口會往前滾一天（基準從 latest-6 移到
        # latest-5），不能沿用今天的 threshold 當「明日收盤」門檻——那是
        # 用今天的窗口算的，只對「今天」這個判定時點有效。
        ref5 = nth_before(5)
        if ref5 and not result["clause1"]["triggered"]:
            thr6_next = ref5["close"] * (1 + pct6 / 100)
            result["clause1"]["next_session_ref_date"]   = ref5["date"]
            result["clause1"]["next_session_threshold"]  = thr6_next

    ref30 = nth_before(29)
    if ref30:
        cum30 = (current_close - ref30["close"]) / ref30["close"] * 100
        thr30 = ref30["close"] * (1 + pct30 / 100)
        result["clause2"] = {
            "ref_date":  ref30["date"],
            "ref_close": ref30["close"],
            "cum_pct":   cum30,
            "pct":       pct30,
            "threshold": thr30,
            "diff_pct":  (thr30 - current_close) / current_close * 100,
            "triggered": current_close >= thr30,
        }

    # 量：60 日均量（不含今日，作為第三/六款量條件參考）
    past = history[:-1][-60:]
    if len(past) >= 10:
        avg_vol = sum(r["vol_k"] for r in past) / len(past)
        result["vol_avg"] = avg_vol
        result["vol_days"] = len(past)

    return result


def render_attention_conditions(thresholds, trade_date):
    """
    生成注意股觸發條件 HTML。不含外層 grid-column wrapper。
    trade_date: 資料所屬的交易日（用於標題顯示）。
    """
    if not thresholds:
        return ""

    lines = []
    current = thresholds["current_close"]

    lines.append(
        f'<div class="text-[10px] text-slate-500 uppercase tracking-wider mt-2.5 mb-1 mono '
        f'border-t border-slate-700/50 pt-2">'
        f'注意股單一條件試算 {fmt_weekday(trade_date)}（不含全部條件）</div>'
    )

    c1 = thresholds.get("clause1")
    if c1:
        ref_s = fmt_short(c1["ref_date"])
        p1 = c1.get("pct", 32.0)
        lines.append(
            f'<div class="flex items-start gap-2 mb-0.5">'
            f'<span class="mono text-slate-600 shrink-0 w-10">第一款</span>'
            f'<span class="text-slate-400">'
            f'6日累積 <span class="mono {"text-red-400" if c1["cum_pct"]>=p1 else ("text-amber-300" if c1["cum_pct"]>=p1*0.7 else "text-slate-400")}">'
            f'{c1["cum_pct"]:+.1f}%</span>'
            f'<span class="text-slate-600">（{ref_s} 起，門檻≥{p1:.0f}%）</span>'
            f' → '
            + (
                '<span class="text-red-300 font-semibold">今日已達標</span>'
                if c1["triggered"] else
                (
                    f'收盤需 ≥ <span class="mono {"text-amber-300" if c1["diff_pct"]<=5 else "text-slate-300"} font-semibold">{c1["threshold"]:.2f}</span>'
                    + (f'<span class="text-green-600">（跌 {abs(c1["diff_pct"]):.1f}% 仍觸發）</span>'
                       if c1["diff_pct"] <= 0 else
                       f'<span class="text-slate-500">（還差 {c1["diff_pct"]:.1f}%）</span>')
                )
            )
            + f'</span></div>'
        )

    c2 = thresholds.get("clause2")
    if c2:
        ref_s = fmt_short(c2["ref_date"])
        p2 = c2.get("pct", 100.0)
        lines.append(
            f'<div class="flex items-start gap-2 mb-0.5">'
            f'<span class="mono text-slate-600 shrink-0 w-10">第二款</span>'
            f'<span class="text-slate-400">'
            f'30日起迄 <span class="mono {"text-red-400" if c2["cum_pct"]>=p2 else ("text-amber-300" if c2["cum_pct"]>=p2*0.7 else "text-slate-400")}">'
            f'{c2["cum_pct"]:+.1f}%</span>'
            f'<span class="text-slate-600">（{ref_s} 起，門檻≥{p2:.0f}%）</span>'
            f' → '
            + (
                '<span class="text-red-300 font-semibold">今日已達標</span>'
                if c2["triggered"] else
                (
                    f'收盤需 ≥ <span class="mono {"text-amber-300" if c2["diff_pct"]<=5 else "text-slate-300"} font-semibold">{c2["threshold"]:.2f}</span>'
                    + (f'<span class="text-green-600">（跌 {abs(c2["diff_pct"]):.1f}% 仍觸發）</span>'
                       if c2["diff_pct"] <= 0 else
                       f'<span class="text-slate-500">（還差 {c2["diff_pct"]:.1f}%）</span>')
                )
            )
            + f'</span></div>'
        )

    vol_avg = thresholds.get("vol_avg")
    if vol_avg is not None:
        days = thresholds.get("vol_days", 0)
        vol3x = vol_avg * 3
        lines.append(
            f'<div class="flex items-start gap-2 mb-0.5">'
            f'<span class="mono text-slate-600 shrink-0 w-10">量條件</span>'
            f'<span class="text-slate-400">'
            f'{days}日均量 <span class="mono text-slate-300">{vol_avg:,.0f} 張</span>'
            f' → 量需 > <span class="mono text-slate-300">{vol3x:,.0f} 張</span>'
            f'<span class="text-slate-600 text-[10px]">（×3，另需集中度條件）</span>'
            f'</span></div>'
        )

    # R10：以上僅為可用免費資料算出的單一絕對價格/量條件試算，法規另有
    # 與大盤及同類股相對差幅等條件無法計算，任一款門檻達標不代表確定
    # 觸發注意/處置，僅供接近程度參考。
    lines.append(
        '<div class="text-[10px] text-slate-600 mt-1">'
        '※ 以上為可計算之單一價格/量條件試算，與大盤及同類股相對差幅等'
        '條件未列入，達標僅供參考、不代表確定觸發</div>'
    )

    return "".join(lines)


# ──────────────────────────────────────────────
# 前科追蹤（#13）：歷史庫觀測以來每檔的 distinct 處置期數
# ──────────────────────────────────────────────
CAREER_COUNTS = {}  # code -> 期數；main() 填入後供 render/_stock_entry 讀取


# 歷史庫覆蓋度（review 其他優化 #4）：前科數與績效統計都只是「本站收錄到的」，
# 不是官方累犯次數，也不是完整歷史。載入時一併記錄涵蓋範圍供畫面揭露。
HISTORY_COVERAGE = {"since": None, "days": 0, "backfill": 0}


def load_career_counts(active_records):
    periods = defaultdict(set)
    hist_dir = REPO_ROOT / "data" / "history"
    dates, backfill = [], 0
    if hist_dir.exists():
        for f in sorted(hist_dir.glob("*.json")):
            try:
                snap = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            dates.append(snap.get("date") or f.stem)
            if snap.get("source") == "backfill":
                backfill += 1
            for s in snap.get("active", []):
                if s.get("code") and s.get("period_start"):
                    periods[s["code"]].add(s["period_start"])
    HISTORY_COVERAGE.update({"since": min(dates) if dates else None,
                             "days": len(dates), "backfill": backfill})
    for s in active_records:
        periods[s["code"]].add(s["period_start"].isoformat())
    return {c: len(v) for c, v in periods.items()}


def render_history_coverage_note():
    """歷史庫涵蓋範圍。回填快照是從 git 歷史重建的，沒有當時的報價。"""
    cov = HISTORY_COVERAGE
    if not cov["since"] or not cov["days"]:
        return ""
    bf = (f"，其中 {cov['backfill']} 個交易日為事後回填、不含當時報價"
          if cov["backfill"] else "")
    return (f'<div class="text-[10px] text-slate-500 mt-1 leading-4">'
            f'歷史庫自 {cov["since"]} 起收錄 {cov["days"]} 個交易日快照{bf}。'
            f'「收錄 N 段」是本站觀測到的處置期數，<span class="text-slate-400">'
            f'不是官方累犯次數</span>，也不代表完整歷史。</div>')


# ──────────────────────────────────────────────
# 出關股績效（#12）：處置期間報酬 / 出關後5日報酬，個股歷史只抓一次入快取
# ──────────────────────────────────────────────
def _months_between(since, until):
    """[(year, month)] 由舊到新、含頭含尾，用於決定要抓哪幾個月的個股歷史。"""
    y, m = since.year, since.month
    out = []
    while (y, m) <= (until.year, until.month):
        out.append((y, m))
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return out


def _idx_on_or_before(history, d):
    """history（由舊到新）中日期 ≤ d 的最後一筆 index；無則 -1。"""
    idx = -1
    for i, r in enumerate(history):
        if r["date"] <= d:
            idx = i
        else:
            break
    return idx


def _perf_complete(e):
    """兩個指標都有效才算完整。舊版只看 after5_pct，導致 during_pct 仍缺就永久跳過。"""
    return bool(e) and e.get("during_pct") is not None and e.get("after5_pct") is not None


def update_perf_stats(released_groups, today, disposition_rows=()):
    """
    對出關股計算：處置期間報酬（處置前一交易日收盤 → 處置末日收盤）與出關後
    5 個交易日報酬，累積於 data/perf_stats.json。

    設計要點（2026-09 review R13）：
    - 待補隊列 = 快取中未完成事件 ∪ 目前 released_groups。舊版只從 released_groups
      （近 30 天窗）建隊列，事件一旦滾出窗口就永遠不再重試；實測有 40 筆
      after5 因此永久流失。
    - 完整度需 during 與 after5 皆有效（舊版只看 after5）。
    - 寫回採「只補缺、不覆寫既有有效值」。舊版整筆覆寫，一旦稍後抓不到進場
      基準，已算好的 during_pct 會被回寫成 null，快取資料隨時間倒退。
    - 進出場日需貼近事件日期才採用，避免 _idx_on_or_before 靜靜退到更早的收盤。
    """
    try:
        stats = (json.loads(PERF_STATS_PATH.read_text(encoding="utf-8"))
                 if PERF_STATS_PATH.exists() else {})
    except Exception:
        stats = {}

    # 需要檢查出關後是否另有處置。保留事件原值，只把受干擾樣本排除於 after5 統計。
    def cached_event(e):
        try:
            return {"code": e["code"],
                    "period_start": date.fromisoformat(e["period_start"]),
                    "period_end": date.fromisoformat(e["period_end"])}
        except (KeyError, TypeError, ValueError):
            return None

    known_events = list(disposition_rows)
    for e in stats.values():
        parsed = cached_event(e)
        if parsed:
            known_events.append(parsed)
            for evidence in e.get("after5_overlap_events", []):
                parsed_evidence = cached_event(evidence)
                if parsed_evidence:
                    known_events.append(parsed_evidence)

    def possible_overlap(e):
        ps = date.fromisoformat(e["period_start"])
        pe = date.fromisoformat(e["period_end"])
        return any(r["code"] == e["code"] and
                   (r["period_start"], r["period_end"]) != (ps, pe) and
                   r["period_end"] > pe and r["period_start"] <= pe + timedelta(days=15)
                   for r in known_events)

    # ── 建待補隊列：快取未完成 ∪ 本次 released_groups ──
    pending = {}          # key -> {code,name,exchange,period_start,period_end}(date 物件)
    for pe, grp in released_groups.items():
        for s_ in grp["stocks"]:
            key = f'{s_["code"]}:{s_["period_start"]}:{s_["period_end"]}'
            if not _perf_complete(stats.get(key)):
                pending[key] = {
                    "code": s_["code"], "name": s_["name"], "exchange": s_["exchange"],
                    "period_start": s_["period_start"], "period_end": s_["period_end"],
                }
    for key, e in stats.items():
        if not cached_event(e):
            continue
        needs_overlap_date = possible_overlap(e) and not e.get("after5_date")
        if (_perf_complete(e) and not needs_overlap_date) or key in pending:
            continue
        try:
            pending[key] = {
                "code": e["code"], "name": e.get("name", ""),
                "exchange": e.get("exchange", "TWSE"),
                "period_start": date.fromisoformat(e["period_start"]),
                "period_end":   date.fromisoformat(e["period_end"]),
            }
        except (KeyError, ValueError):
            continue          # 快取條目殘缺，略過而不是讓整批中止

    if pending:
        print(f"  出關股績效（{len(pending)} 檔待算/補算）...")
    changed = False
    for key, ev in sorted(pending.items()):
        ps, pe_ = ev["period_start"], ev["period_end"]
        fetch = (fetch_twse_stock_history if ev["exchange"] == "TWSE"
                 else fetch_tpex_stock_history)
        # 抓齊「進場基準前 10 天」到今天，跨月事件才拿得到 period_start-1 的收盤
        hist = fetch(ev["code"], today, since=ps - timedelta(days=10))
        # 即使第一次完全抓不到，也必須寫入缺值事件，否則滾出顯示窗就永久漏補。

        i_entry = _idx_on_or_before(hist, ps - timedelta(days=1))
        i_exit  = _idx_on_or_before(hist, pe_)

        # 進場：需落在處置起始日前 10 天內，否則視為抓不到基準（不硬算）
        entry_c = None
        if i_entry >= 0 and (ps - hist[i_entry]["date"]).days <= 10:
            entry_c = hist[i_entry]["close"]

        # 出場：需落在處置迄日前 7 天內（迄日可能是假日，故容忍數日）
        exit_c = None
        if i_exit >= 0 and (pe_ - hist[i_exit]["date"]).days <= 7:
            exit_c = hist[i_exit]["close"]

        during = ((exit_c / entry_c - 1) * 100
                  if (entry_c and exit_c) else None)

        # 出關後第 5 個交易日：需資料連續（與出場相隔不超過 15 個日曆日），
        # 否則 index+5 可能跨過資料缺口而取到更遠的收盤
        after5 = None
        after5_date = None
        if exit_c is not None:
            i_a5 = i_exit + 5
            if i_a5 < len(hist):
                gap = (hist[i_a5]["date"] - hist[i_exit]["date"]).days
                if gap <= 15:
                    after5 = (hist[i_a5]["close"] / exit_c - 1) * 100
                    after5_date = hist[i_a5]["date"]

        prev = stats.get(key) or {}
        merged = {
            **prev,
            "code": ev["code"], "name": ev["name"] or prev.get("name", ""),
            "exchange": ev["exchange"],
            "period_start": ps.isoformat(),
            "period_end":   pe_.isoformat(),
            # 只補缺、不覆寫既有有效值
            "entry_close": prev.get("entry_close") if prev.get("entry_close") is not None else entry_c,
            "exit_close":  prev.get("exit_close")  if prev.get("exit_close")  is not None else exit_c,
            "during_pct":  prev.get("during_pct")  if prev.get("during_pct")  is not None else during,
            "after5_pct":  prev.get("after5_pct")  if prev.get("after5_pct")  is not None else after5,
        }
        if prev.get("after5_date") or after5_date:
            merged["after5_date"] = prev.get("after5_date") or after5_date.isoformat()
        missing = [k for k in ("during_pct", "after5_pct") if merged[k] is None]
        if missing:
            merged["missing"] = missing
        else:
            merged.pop("missing", None)
        if merged != prev:
            stats[key] = merged
            changed = True

    # 每班重新檢查，包含已完成但後來才取得另一筆處置公告的快取。
    for e in stats.values():
        if not cached_event(e):
            continue
        ps, pe = date.fromisoformat(e["period_start"]), date.fromisoformat(e["period_end"])
        end = date.fromisoformat(e["after5_date"]) if e.get("after5_date") else pe + timedelta(days=15)
        peers = {(r["period_start"], r["period_end"]) for r in known_events
                 if r["code"] == e["code"] and
                 (r["period_start"], r["period_end"]) != (ps, pe) and
                 r["period_end"] > pe and r["period_start"] <= pe + timedelta(days=15)}
        overlap = any(start <= end for start, _ in peers)
        # 保存公告證據，避免上游滾動窗口移除公告後把樣本錯誤重新納入。
        evidence = [{"code": e["code"], "period_start": start.isoformat(), "period_end": finish.isoformat()}
                    for start, finish in sorted(peers)]
        if e.get("after5_overlap") and not evidence and not e.get("after5_overlap_events"):
            overlap = True  # 舊版只存布林時，證據缺失不能視為排除理由消失。
        if evidence and evidence != e.get("after5_overlap_events"):
            e["after5_overlap_events"] = evidence
            changed = True
        # 無 after5_date 的舊資料僅在有可能重疊時保守排除，待補算後精確判定。
        if e.get("after5_overlap") != overlap:
            e["after5_overlap"] = overlap
            changed = True

    if changed:
        PERF_STATS_PATH.write_text(
            json.dumps(stats, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
            encoding="utf-8")
    return stats


def _agg(xs):
    xs = sorted(xs)
    if not xs:
        return None
    n = len(xs)
    med = xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2
    return {"n": n, "avg": sum(xs) / n, "med": med,
            "win": sum(1 for x in xs if x > 0) / n * 100}


def perf_stats_summary(stats):
    """回傳 {'during': agg, 'after5': agg}（樣本不足回傳空欄位）。"""
    during = _agg([e["during_pct"] for e in stats.values()
                   if isinstance(e, dict) and e.get("during_pct") is not None])
    after5 = _agg([e["after5_pct"] for e in stats.values()
                   if isinstance(e, dict) and e.get("after5_pct") is not None and not e.get("after5_overlap")])
    return {"during": during, "after5": after5}


def render_perf_stats_card(summary, sample_since="2026-06"):
    d, a = summary.get("during"), summary.get("after5")
    if not d or d["n"] < 3:
        return ""
    def line(label, g, min_n=3):
        # 樣本數不足不出這一行：小樣本不足以推論處置造成漲跌
        if not g or g["n"] < min_n:
            return ""
        clr = "text-green-400" if g["avg"] > 0 else "text-red-400"
        return (f'<div class="flex flex-wrap items-baseline gap-x-3 gap-y-0.5 text-[12px]">'
                f'<span class="text-slate-400 w-24">{label}</span>'
                f'<span>平均 <span class="mono {clr} font-semibold">{g["avg"]:+.1f}%</span></span>'
                f'<span>中位 <span class="mono text-slate-300">{g["med"]:+.1f}%</span></span>'
                f'<span>上漲比例 <span class="mono text-slate-300">{g["win"]:.0f}%</span></span>'
                f'<span class="text-slate-600 mono">n={g["n"]}</span>'
                f'</div>')
    # 兩個指標的基準價**不同**，不能共用一句說明（原本統一寫「以處置前一日收盤
    # 為基準」是錯的）：
    #   處置期間  = 處置末日收盤 / 處置前一日收盤 - 1
    #   出關後5日 = 出關後第5個交易日收盤 / **處置末日**收盤 - 1
    # 見 update_perf_stats()：during 用 entry_c，after5 用 exit_c。
    return f"""    <div class="card mb-3">
      <div class="p-3 border-b border-slate-800">
        <div class="text-sm font-semibold">📊 處置績效統計</div>
        <div class="text-[11px] text-slate-400 mt-1">出關樣本自 {sample_since} 起累積</div>
      </div>
      <div class="p-3 flex flex-col gap-1.5">
        {line("處置期間", d)}
        {line("出關後5日", a)}
        <div class="text-[10px] text-slate-500 mt-1 leading-4">
          基準：處置期間＝處置末日 vs 處置<span class="text-slate-400">前一日</span>收盤；
          出關後5日＝出關後第5個交易日 vs <span class="text-slate-400">處置末日</span>收盤。
          未調整除權息與交易成本；同一檔多次處置分別計為獨立事件。
          出關後統計排除已知重疊處置或重疊待確認樣本；處置期間統計仍保留各事件。
          樣本小，僅描述已發生的分布，不足以推論處置造成漲跌。
        </div>
        {render_history_coverage_note()}
      </div>
    </div>"""


# ──────────────────────────────────────────────
# 批次分組
# ──────────────────────────────────────────────
def group_into_batches(all_rows, today, trading_days=None):
    """
    返回 (active_groups, upcoming_groups)。
    每個 group 的 key 是 period_start。
    同一股票同一 period 只保留最新公告那筆。
    """
    dedup = {}
    for row in all_rows:
        key = (row["code"], row["period_start"])
        if key not in dedup or row["ann_date"] > dedup[key]["ann_date"]:
            dedup[key] = row

    active   = [r for r in dedup.values() if r["period_start"] <= today <= r["period_end"]]
    upcoming = [r for r in dedup.values() if r["period_start"] > today]
    sessions = sorted({d for d in (trading_days or []) if d <= today})
    # 展示窗口不是再處置判定窗口；日曆不足時 UI 明示使用日曆日備援。
    cutoff = sessions[-30] if len(sessions) >= 30 else today - timedelta(days=30)
    released = [r for r in dedup.values()
                if r["period_end"] < today and r["period_end"] >= cutoff]

    def build(rows):
        groups = defaultdict(list)
        for r in rows:
            groups[r["period_start"]].append(r)
        result = {}
        for ps, stocks in groups.items():
            twse = sorted([s for s in stocks if s["exchange"] == "TWSE"], key=lambda x: x["code"])
            tpex = sorted([s for s in stocks if s["exchange"] == "TPEx"], key=lambda x: x["code"])
            ann_date  = max(s["ann_date"]    for s in stocks)
            period_end = max(s["period_end"] for s in stocks)
            result[ps] = {"period_start": ps, "period_end": period_end,
                          "ann_date": ann_date, "stocks": twse + tpex}
        return result

    released_groups = {}
    r_dedup = {}
    for r in released:
        key = (r["code"], r["period_end"])
        if key not in r_dedup or r["ann_date"] > r_dedup[key]["ann_date"]:
            r_dedup[key] = r
    rg = defaultdict(list)
    for r in r_dedup.values():
        rg[r["period_end"]].append(r)
    for pe, stocks in rg.items():
        twse = sorted([s for s in stocks if s["exchange"] == "TWSE"], key=lambda x: x["code"])
        tpex = sorted([s for s in stocks if s["exchange"] == "TPEx"], key=lambda x: x["code"])
        released_groups[pe] = {"period_end": pe, "stocks": twse + tpex}

    return build(active), build(upcoming), released_groups


def released_securities(expired_groups, active_groups):
    """事件期滿不一定解除管制；只保留目前無有效處置者最近一次期滿。"""
    active_codes = set(_canonical_active_by_code(active_groups))
    latest = {}
    for group in expired_groups.values():
        for stock in group["stocks"]:
            code = stock["code"]
            if code not in active_codes and (code not in latest or
                    stock["period_end"] > latest[code]["period_end"]):
                latest[code] = stock
    groups = {}
    for stock in sorted(latest.values(), key=lambda s: s["code"]):
        pe = stock["period_end"]
        groups.setdefault(pe, {"period_end": pe, "stocks": []})["stocks"].append(stock)
    return groups


# ──────────────────────────────────────────────
# 結構化輸出：dispo.json（隨 Pages 發佈）+ data/history/ 每日快照
# 內容為確定性（不含執行時間戳），同日重跑產生相同位元組 → 補跑不產生空 diff。
# ──────────────────────────────────────────────
def _jsonable(obj):
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, date):
        return obj.isoformat()
    return obj


def _stock_entry(s, stock_quotes):
    q = (stock_quotes or {}).get(s["code"]) or {}
    return {
        "code": s["code"], "name": s["name"], "exchange": s["exchange"],
        "ann_date": s["ann_date"].isoformat(),
        "period_start": s["period_start"].isoformat(),
        "period_end": s["period_end"].isoformat(),
        "auction": s["auction"], "disp_count": s["disp_count"],
        "career_count": CAREER_COUNTS.get(s["code"], 1),
        "close": q.get("close"), "change_pct": q.get("change_pct"),
        "vol_k": q.get("vol_k"),
    }


def build_snapshot(today, taiex, active_stocks, upcoming_stocks,
                   notetrans_twse, notetrans_tpex, nt_thresholds, stock_quotes,
                   counts, source="live", released_stocks=(), prev_trading=None,
                   announcement_asof=None):
    """
    快照同時是 dispo.json（下游消費）與 data/history/ 稽核檔，R03 起也是
    --render-only 的輸入。新增欄位一律採「純新增」：下游（績效儀表板的
    dashlib/related.py、active-etf 的 crosslinks.py）都是 .get() 寬鬆取值、
    沒有 schema 檢查，多幾個鍵不會壞。
    """
    def nt_entry(r):
        e = {"code": r["code"], "name": r["name"], "exchange": r["exchange"],
             "criteria": r["criteria"], "raw_criteria": r["raw_criteria"]}
        t = (nt_thresholds or {}).get(r["code"])
        if t:
            e["thresholds"] = _jsonable(t)
        return e

    # active 為「處置紀錄」列表：同一代碼可能有多筆重疊處置（如先 5分撮合、
    # 期間內再犯升級 20分撮合）。counts.active 計唯一代碼；下游取現行有效
    # 管制時應選 period_end 最大（並列時 disp_count 最大）的那筆。
    key = lambda s: (s["exchange"], s["code"], s["period_start"], s["period_end"])
    codes = {s["code"] for s in list(active_stocks) + list(upcoming_stocks)
             + list(released_stocks)} | {r["code"] for r in notetrans_twse + notetrans_tpex}
    return {
        "schema": 1,
        "date": today.isoformat(),
        "source": source,
        "taiex": taiex,
        "counts": counts,
        "active":    [_stock_entry(s, stock_quotes) for s in sorted(active_stocks, key=key)],
        "upcoming":  [_stock_entry(s, stock_quotes) for s in sorted(upcoming_stocks, key=key)],
        "notetrans": [nt_entry(r) for r in notetrans_twse + notetrans_tpex],
        # ── 以下為 R03 新增，供 --render-only 離線重繪還原畫面 ──
        "released":  [_stock_entry(s, stock_quotes) for s in sorted(released_stocks, key=key)],
        # _stock_entry 只留 close/change_pct/vol_k（下游夠用），但明細面板還要
        # change/monthly_avg/報價日，所以另外存一份完整報價（只存畫面用得到的代碼）。
        "quotes": {c: _jsonable(q) for c, q in sorted((stock_quotes or {}).items())
                   if c in codes},
        "prev_trading":    prev_trading.isoformat() if prev_trading else None,
        # 公告與報價是不同的發布時程，資料可信度列要分開顯示；離線重繪也需要它
        # 才能產生與 live 完全相同的頁面。
        "announcement_asof": (announcement_asof.isoformat()
                              if hasattr(announcement_asof, "isoformat") else announcement_asof),
        "last_trade_date": LAST_TRADE_DATE.isoformat() if LAST_TRADE_DATE else None,
        "sources": dict(sorted(SOURCE_STATUS.items())),
    }


def write_snapshot(snap):
    """
    寫出 dispo.json（當前狀態，覆寫屬正常）與 data/history/{資料日}.json（歷史庫）。

    歷史檔的覆寫規則（R01 後改為永遠生效，不再綁在 --force 上）：
    **只允許覆寫「最新的那一天」，不得回頭改寫更舊的日期。**

    為什麼要允許覆寫同一天：R01 修好後每班都會重抓公告，晚間第二班補抓到的
    新公告本來就該併進當天的快照（review 的 R01 驗收明確要求「第二次新增一筆
    → HTML/JSON/快照更新」）。

    為什麼仍不得覆寫更舊的日期：實例是 2026-09-03 上午的 force 執行改寫了
    data/history/2026-09-02.json，把當時還沒公告的個股補了進去——等於用「現在」
    的名單回頭篡改稽核軌跡，會讓「那天到底抓到什麼」的事後分析失真。
    """
    text = json.dumps(snap, ensure_ascii=False, indent=1) + "\n"
    (REPO_ROOT / "dispo.json").write_text(text, encoding="utf-8")
    # 歷史庫只收交易日快照；週末手動執行時資料與週五相同，不重複入庫
    if date.fromisoformat(snap["date"]).weekday() >= 5:
        print("  ✓ 寫入 dispo.json（週末，不寫入 data/history/）")
        return
    hist_dir = REPO_ROOT / "data" / "history"
    hist_dir.mkdir(parents=True, exist_ok=True)
    hist_file = hist_dir / f"{snap['date']}.json"
    newest = max((p.stem for p in hist_dir.glob("*.json")), default=None)
    if newest and snap["date"] < newest:
        print(f"  ✓ 寫入 dispo.json（不覆寫較舊的歷史快照 {hist_file.name}，"
              f"歷史庫最新為 {newest}）")
        return
    hist_file.write_text(text, encoding="utf-8")
    print(f"  ✓ 寫入 dispo.json + data/history/{snap['date']}.json")


def _sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_build_manifest(today, *, mode, announcement_asof=None):
    """
    產出 build-manifest.json（隨 Pages 發佈，線上可直接抓）。

    R04：舊的部署驗證只比對頁面 <title> 裡的 `Updated YYYY/MM/DD`。同一天內
    改了 CSS、補抓到新公告、或 dispo.json 變了但 HTML 沒上線，日期字串都一樣，
    於是一律判定「線上已是最新」——2026-09-16 就實際踩到：CI 回報部署成功，
    線上其實還是舊內容。改以內容雜湊為準才問得出「線上的東西是不是我這次產的」。

    內容必須是決定性的：**不可寫入建置時間**，否則每班都產生 diff，
    R01 的「內容沒變就不 commit」會退化成每天兩個空 commit。
    generator 取本腳本自身的雜湊——改了 renderer 會自動變動，不必手動 bump 版號。
    """
    if (REPO_ROOT / 'dispo.json').exists():
        html = HTML_PATH.read_text(encoding='utf-8')
        html = re.sub(r'<div id="update-health"(?: data-market-hash="[^"]*")?',
                      '<div id="update-health" data-market-hash="' + _sha256_file(REPO_ROOT / 'dispo.json') + '"', html)
        HTML_PATH.write_text(html, encoding='utf-8')
    artifacts = {rel: _sha256_file(REPO_ROOT / rel)
                 for rel in ("index.html", "dispo.json", "assets/health.js")
                 if (REPO_ROOT / rel).exists()}
    manifest = {
        "schema": 1,
        "generator": _sha256_file(Path(__file__).resolve())[:12],
        "mode": mode,
        "data_date": today.isoformat(),
        "announcement_asof": (announcement_asof.isoformat()
                              if hasattr(announcement_asof, "isoformat") else announcement_asof),
        "sources": dict(sorted(SOURCE_STATUS.items())),
        "artifacts": artifacts,
    }
    path = REPO_ROOT / "build-manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    print(f"  ✓ 寫入 build-manifest.json（generator {manifest['generator']}，"
          f"{len(artifacts)} 個產物雜湊）")
    return manifest


# ──────────────────────────────────────────────
# HTML 生成 — 共用
# ──────────────────────────────────────────────
# 主題標籤（stock_info.json 手動 tags）→ 篩選鈕文字
THEME_NAMES = {
    "t50": "台股50", "memory": "記憶體", "icdesign": "IC設計", "icmanufacturing": "IC製造",
    "packaging": "封測", "pcb": "PCB/ABF", "passive": "被動元件", "power": "電源/散熱",
    "optical": "光通訊", "satellite": "衛星", "shipping": "航運", "finance": "金融",
    "telecom": "電信",
}
INDUSTRY_TAG = "ind:"   # data-tags 裡官方產業別的前綴，與主題標籤區隔


def load_stock_info():
    with open(STOCK_INFO_PATH, encoding="utf-8") as f:
        return json.load(f)


def autofill_stock_info(stock_info, codes_needed):
    """
    對 stock_info 缺漏的代碼（或缺官方產業別者），從公司基本資料 API 補齊。
    industry 是官方產業別，頁面顯示與篩選都用它；sector 是早期手動描述，
    與官方分類不一致的有 70 檔，只保留作紀錄。tags 維持手動。
    有新增時就地更新 dict 並寫回 stock_info.json，回傳更新檔數。
    """
    missing = sorted(c for c in codes_needed
                     if is_regular_stock(c) and "industry" not in stock_info.get(c, {}))
    if not missing:
        return 0

    maps = {}   # code -> (簡稱, 產業代碼, 交易所)
    for url, code_k, abbr_k, ind_k, ex in (
        (TWSE_COMPANY_API, "公司代號", "公司簡稱", "產業別", "TWSE"),
        (TPEX_COMPANY_API, "SecuritiesCompanyCode", "CompanyAbbreviation",
         "SecuritiesIndustryCode", "TPEx"),
    ):
        for r in (safe_fetch_json(url, default=[], attempts=1) or []):
            c = (r.get(code_k) or "").strip()
            if c:
                maps.setdefault(c, ((r.get(abbr_k) or "").strip(),
                                    (r.get(ind_k) or "").strip(), ex))

    added = 0
    for c in missing:
        if c not in maps:
            continue
        name, ind, ex = maps[c]
        industry = INDUSTRY_NAMES.get(ind, "")
        entry = stock_info.setdefault(
            c, {"name": name, "exchange": ex, "tags": "", "sector": industry})
        entry["industry"] = industry
        added += 1

    if added:
        STOCK_INFO_PATH.write_text(
            json.dumps(stock_info, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
    return added


def get_stock_meta(code, stock_info):
    """顯示用產業與 data-tags（手動主題標籤 + 官方產業別）。"""
    meta     = stock_info.get(code, {})
    industry = meta.get("industry") or meta.get("sector", "")
    tags     = set(meta.get("tags", "").split())
    if industry:
        tags.add(INDUSTRY_TAG + re.sub(r"\s+", "", industry))
    return {"tags": " ".join(sorted(tags)), "sector": industry}


def render_filter_chips(*fragments):
    """
    只列出頁面上真的有股票的產業／主題，依檔數排序。

    舊版是 13 個寫死的主題鈕，新股只有官方產業別、沒有主題標籤，於是多數按鈕
    按下去永遠是空的。檔數是三個分頁合計的不重複代碼；切換分頁時由前端改成
    該分頁的檔數並隱藏 0 檔者。
    """
    members, codes = defaultdict(set), set()
    for html in fragments:
        for code, attrs in re.findall(r'data-code="([^"]+)"([^>]*)>', html):
            codes.add(code)
            m = re.search(r'data-tags="([^"]*)"', attrs)
            for tag in (m.group(1).split() if m else []):
                if tag.startswith(INDUSTRY_TAG) or tag in THEME_NAMES:
                    members[tag].add(code)

    def chip(tag, label, n, active=False):
        return (f'        <button type="button" class="chip" data-tag="{tag}" data-label="{label}"'
                f' aria-pressed="{str(active).lower()}" data-active="{str(active).lower()}"'
                f' onclick="toggleChip(this)">{label} <span class="chip-n">{n}</span></button>')

    ranked = sorted(members.items(),
                    key=lambda kv: (not kv[0].startswith(INDUSTRY_TAG), -len(kv[1]), kv[0]))
    return "\n".join([chip("", "全部", len(codes), True)] + [
        chip(tag, THEME_NAMES.get(tag) or tag[len(INDUSTRY_TAG):], len(c)) for tag, c in ranked])


def _quote_span(quote):
    """收盤/漲跌%/量 的小型 mono 標籤（站內慣例：綠漲紅跌）。"""
    if not quote or quote.get("close") is None:
        return ' <span class="data-gap">報價未取得</span>'
    close = quote["close"]
    chg   = quote.get("change") or 0
    pct   = quote.get("change_pct")
    vol_k = quote.get("vol_k") or 0
    if chg > 0:
        clr, arrow = "text-green-400", "▲"
    elif chg < 0:
        clr, arrow = "text-red-400", "▼"
    else:
        clr, arrow = "text-slate-400", "–"
    close_s = f"{close:,.2f}".rstrip("0").rstrip(".")
    pct_s   = f"{arrow}{abs(pct):.1f}%" if pct is not None else arrow
    vol_s   = f' <span class="text-slate-600" style="white-space:nowrap">{vol_k:,}張</span>' if vol_k else ""
    return (f' <span class="mono {clr}" style="font-size:11px">'
            f'{close_s} {pct_s}</span>{vol_s}')


def render_stock_row(stock, stock_info, today, pill_class_override=None, pill_label_override=None,
                     quote=None):
    meta = get_stock_meta(stock["code"], stock_info)
    tags_attr = f' data-tags="{meta["tags"]}"' if meta["tags"] else ""
    sector    = meta["sector"] or stock.get("exchange","")

    is_second  = stock.get("disp_count", 1) >= 2
    is_yellow  = pill_class_override == "pill-yellow"

    if is_yellow:
        severity_color = "bg-yellow-500"
        ticker_class   = "text-yellow-300 font-bold"
    elif is_second:
        severity_color = "bg-red-500"
        ticker_class   = "text-amber-300 font-bold"
    else:
        severity_color = "bg-amber-500"
        ticker_class   = "text-amber-300 font-bold"

    pill_class = pill_class_override or ("pill-red" if is_second else "pill-amber")
    pill_label = pill_label_override or stock.get("auction", "5分撮合")

    name_html = stock["name"]
    if is_second and not is_yellow:
        nth = "3rd+" if stock.get("disp_count",1) >= 3 else "2nd"
        name_html += f' <span class="pill pill-red ml-1">{nth}</span>'
    career = CAREER_COUNTS.get(stock["code"], 0)
    if career >= 2:
        # 「前科N」聽起來像官方累犯紀錄，但這只是本站歷史庫觀測到的段數
        since = HISTORY_COVERAGE.get("since")
        since_s = f"（自 {since} 起收錄）" if since else ""
        name_html += (f' <span class="pill pill-gray ml-1" '
                      f'title="本站歷史庫收錄到 {career} 段處置期{since_s}，'
                      f'非官方累犯次數">收錄{career}段</span>')

    end_html = ""
    if "period_end" in stock:
        end_label = fmt_short(stock["period_end"])
        end_text  = f"{end_label} 期滿" if is_yellow else f"至 {end_label}"
        if end_text != pill_label:   # 標籤已寫同一句就不重複
            end_html = f'<div class="text-[10px] text-slate-500 mt-1 mono">{end_text}</div>'

    # R16：data-code/data-name 讓前端搜尋只比對代碼/股名，不再誤中價格、
    # 成交量等欄位文字；data-group="released" 讓 Tab3 的「注意累計」徽章
    # 能排除掉同樣用 .table-row 渲染的「近期出關」股票（is_yellow 是既有
    # 判斷「這是出關股列」的訊號，Tab3 出關區塊是目前唯一傳入
    # pill_class_override="pill-yellow" 的呼叫端）。
    group_attr = ' data-group="released"' if is_yellow else ''
    return (
        f'<div class="table-row" data-code="{stock["code"]}" data-name="{stock["name"]}"'
        f'{group_attr}{tags_attr}>'
        f'<div class="flex items-center gap-2">'
        f'<span class="severity-bar {severity_color}" style="height:32px;"></span>'
        f'<span class="ticker {ticker_class}">{stock["code"]}</span>'
        f'</div>'
        f'<div>'
        f'<div class="text-sm font-semibold">{name_html}</div>'
        f'<div class="sector">{sector}{_quote_span(quote)}</div>'
        f'</div>'
        f'<div class="end-date-desktop text-right">'
        f'<span class="pill {pill_class}">{pill_label}</span>'
        f'{end_html}'
        f'</div>'
        f'</div>'
    )


def exchange_section(label, stocks, stock_info, today,
                     pill_class_override=None, pill_label_override=None, border=False,
                     stock_quotes=None):
    if not stocks:
        return ""
    sq = stock_quotes or {}
    border_cls = " border-t border-slate-800" if border else ""
    rows = "".join(
        render_stock_row(s, stock_info, today, pill_class_override, pill_label_override,
                         quote=sq.get(s["code"]))
        for s in stocks
    )
    return (
        f'<div class="text-[10px] tracking-widest text-slate-500 uppercase '
        f'px-3 pt-3 pb-1 mono{border_cls}">{label}</div>'
        f'<div>{rows}</div>'
    )


# ──────────────────────────────────────────────
# HTML 生成 — Context Banner
# ──────────────────────────────────────────────
SOURCE_LABELS = {
    "twse_quotes":    "上市報價",
    "tpex_quotes":    "上櫃報價",
    "taiex":          "大盤指數",
    "twse_punish":    "上市處置公告",
    "tpex_disposal":  "上櫃處置公告",
    "twse_notetrans": "上市注意累計",
    "tpex_warning":   "上櫃注意累計",
    "trading_calendar": "交易日曆",
}


def _fmt_src_date(name):
    """來源的資料日（yyyymmdd 字串或 ISO）→ M/D；沒有就回 None。"""
    d = ad_to_date((SOURCE_STATUS.get(name) or {}).get("as_of"))
    return fmt_short(d) if d else None


def render_data_freshness(today, announcement_asof=None):
    """
    資料可信度列（2026-09 review 其他優化 #1）。

    舊版整個頁面只有一個「自動更新 {日期}」，而那其實是**報價資料日**，不是
    「這頁什麼時候被檢查過」。收盤報價、處置公告、注意累計是三個不同的發布
    時程（R01 的成因正是把它們當成同一件事），各自的資料日必須分開講。

    刻意不顯示「最近檢查時間」：那需要寫入執行當下的時鐘，會讓頁面每班都
    產生 diff，R01 好不容易做到的「內容沒變就不 commit」會退化成每天兩個
    空 commit。頁面只呈現資料本身帶的日期，這些都是決定性的。
    """
    parts = [f'<span class="text-slate-400">報價</span> '
             f'<span class="mono text-slate-300">{fmt_short(today)}</span>']
    tpex_q = _fmt_src_date("tpex_quotes")
    if tpex_q and tpex_q != fmt_short(today):
        parts.append(f'<span class="text-slate-400">上櫃報價</span> '
                     f'<span class="mono text-amber-300">{tpex_q}</span>')
    if announcement_asof:
        parts.append(f'<span class="text-slate-400">最新公告</span> '
                     f'<span class="mono text-slate-300">{fmt_short(announcement_asof)}</span>')
    return ('        <div class="text-[11px] text-slate-500 mt-1">資料日｜'
            + '　'.join(parts)
            + '</div>\n')


def render_source_notice():
    """
    R02：有來源抓取失敗（或資料被判定不可用而棄用）時，必須在頁面上明示，
    不能讓「沒抓到」長得跟「今天真的沒有」一樣。全部正常時不佔版面。
    """
    bad = degraded_sources()
    if not bad:
        return ""
    parts = []
    for n in bad:
        label = SOURCE_LABELS.get(n, n)
        carried = (SOURCE_STATUS.get(n) or {}).get("carried_from")
        parts.append(f"{label}（沿用 {fmt_short(date.fromisoformat(carried))} 資料）"
                     if carried else label)
    names = "、".join(parts)
    return (f'        <div class="text-[11px] text-amber-300 mt-1">'
            f'⚠ 部分更新：{names} 本次未取得，該區塊顯示的數字不代表市場實況</div>\n')


def next_session_changes(active_groups, upcoming_groups, today):
    """
    下一交易日的異動：(日期, 恢復正常交易, 新處置生效)。

    恢復交易＝現行有效處置在下一交易日之前期滿者；若同一檔當天又有新處置生效，
    它並沒有恢復，只列在「新處置生效」。
    """
    nxt = market_calendar.next_session(today)
    starts = {}
    for ps, group in upcoming_groups.items():
        if ps <= nxt:
            for s in group["stocks"]:
                starts.setdefault(s["code"], s)
    resumes = [s for s in _canonical_active_by_code(active_groups).values()
               if s["period_end"] < nxt and s["code"] not in starts]
    by_code = lambda s: s["code"]
    return nxt, sorted(resumes, key=by_code), sorted(starts.values(), key=by_code)


def render_next_session(active_groups, upcoming_groups, today):
    """頁首的「下一交易日」摘要——收盤後看這頁的人最需要的一行。"""
    nxt, resumes, starts = next_session_changes(active_groups, upcoming_groups, today)

    def names(stocks):
        text = "、".join(f'{s["name"]}({s["code"]})' for s in stocks[:8])
        return text + (f" …等 {len(stocks)} 檔" if len(stocks) > 8 else "")

    parts = []
    if resumes:
        parts.append(f'<div><span class="pill pill-green">恢復交易 {len(resumes)}</span> {names(resumes)}</div>')
    if starts:
        parts.append(f'<div><span class="pill pill-red">新處置生效 {len(starts)}</span> {names(starts)}</div>')
    if not parts:
        parts.append('<div class="text-slate-400">沒有已公告的處置異動</div>')
    return (f'        <div class="next-session"><div class="next-session-date">下一交易日 {fmt_weekday(nxt)}</div>'
            + "".join(parts) + '</div>\n')


def render_context_banner(taiex, total_active, today_released_count,
                          upcoming_count, upcoming_date, notetrans_twse, notetrans_tpex, today,
                          announcement_asof=None, next_session_html=""):
    # 大盤數字
    if taiex:
        close  = float(taiex["收盤指數"].replace(",",""))
        change = float(taiex["漲跌點數"].replace(",",""))
        pct    = float(taiex["漲跌百分比"])
        sign   = taiex.get("漲跌","+")
        color  = "text-green-400" if sign == "+" else "text-red-400"
        sign_s = "+" if sign == "+" else "-"
        taiex_html = (
            f'<span class="{color} font-bold mono">'
            f'{close:,.0f}</span>'
            f' <span class="{color}">{sign_s}{change:,.2f} ({sign_s}{pct:.2f}%)</span>'
        )
        taiex_date = roc_to_date(taiex["日期"])
        taiex_label = f"大盤 {fmt_short(taiex_date)}"
    else:
        taiex_html  = '<span class="text-slate-500">資料取得中</span>'
        taiex_label = "大盤"

    # 即將加入
    if upcoming_count and upcoming_date:
        upcoming_html = (
            f'<span class="text-amber-400 font-bold mono">{upcoming_count} 檔</span>'
            f'<span class="text-slate-500 ml-1">({fmt_short(upcoming_date)} 起)</span>'
        )
    else:
        upcoming_html = '<span class="text-slate-400">—</span>'

    # 注意累計：兩市場分開講，沒抓到的寫「未取得」，不能寫成 0
    def nt_part(label, source, rows):
        if SOURCE_STATUS.get(source, {}).get("ok") is False:
            return f"{label}未取得"
        return f"{label} {len(rows)} 檔"
    nt_html = (nt_part("上市", "twse_notetrans", notetrans_twse) + "・"
               + nt_part("上櫃", "tpex_warning", notetrans_tpex))
    nt_codes = "、".join(f'{r["name"]}({r["code"]})' for r in (notetrans_twse + notetrans_tpex))
    if nt_codes:
        nt_html += f'：<span class="text-slate-400">{nt_codes}</span>'

    return f"""  <div class="card mb-6 p-4 border-l-4" style="border-left-color: var(--amber);">
    <div class="flex items-start gap-3">
      <div class="text-amber-400 text-xl">⚡</div>
      <div class="flex-1">
        <div class="text-sm font-semibold mb-2 text-amber-200">市場概況</div>
        <div class="flex flex-wrap gap-x-6 gap-y-1 text-xs mb-2">
          <div><span class="text-slate-400">{taiex_label}</span> {taiex_html}</div>
          <div><span class="text-slate-400">處置中</span> <span class="text-red-400 font-bold mono">{total_active} 檔</span></div>
          <div><span class="text-slate-400">{fmt_short(today)} 恢復交易</span> <span class="text-yellow-400 font-bold mono">{today_released_count} 檔</span></div>
          {f'<div><span class="text-slate-400">即將加入</span> {upcoming_html}</div>' if upcoming_count else ''}
        </div>
{next_session_html}        <div class="text-[11px] text-slate-500">注意累計 {nt_html}</div>
{render_data_freshness(today, announcement_asof)}{render_source_notice()}      </div>
    </div>
  </div>"""


# ──────────────────────────────────────────────
# HTML 生成 — Tab 1
# ──────────────────────────────────────────────
def render_batch_block(batch, stock_info, today, is_latest=False, is_open=True,
                       stock_quotes=None, status_pill=None):
    """
    status_pill：覆寫預設的狀態標籤。預設邏輯（最新公告/最後一天/處置中）
    是為 Tab1「處置中」批次設計的，全部假設批次「已生效」；Tab2 現在改渲染
    upcoming_groups（尚未生效的批次），這三種標籤沒有一個語意正確，所以呼叫
    端（render_tab2_upcoming_batches）改傳入自訂的「即將生效」標籤覆蓋。
    """
    ps     = batch["period_start"]
    pe     = batch["period_end"]
    stocks = batch["stocks"]
    count  = len(stocks)
    ann    = batch["ann_date"]

    is_expiring = (pe == today)
    ends = [s["period_end"] for s in stocks if s.get("period_end")]
    first_end = min(ends, default=pe)

    if status_pill is not None:
        pill = status_pill
    elif is_expiring:
        # 迄日當天仍受管制，次一交易日才恢復正常交易
        pill = '<span class="pill pill-red">最後一天 ⏰</span>'
    elif is_latest:
        # 這批是「最近開始生效」；最新公告的通常還沒生效，列在分頁 2
        pill = '<span class="pill pill-amber">最近生效</span>'
    else:
        pill = '<span class="pill pill-gray">處置中</span>'

    # 同一天開始的處置有 5 日與 7 日兩種，迄日不同時兩個都要寫
    end_label = fmt_short(pe) if first_end == pe else f"{fmt_short(first_end)}／{fmt_short(pe)}"
    period_label = f"處置期 {fmt_short(ps)} – {end_label}"
    ann_label    = f"公告 {fmt_short(ann)}"
    open_attr    = " open" if is_open else ""

    twse_stocks = [s for s in stocks if s["exchange"] == "TWSE"]
    tpex_stocks = [s for s in stocks if s["exchange"] == "TPEx"]

    rows_html  = exchange_section("TWSE 上市", twse_stocks, stock_info, today,
                                  stock_quotes=stock_quotes)
    rows_html += exchange_section("TPEx 上櫃", tpex_stocks, stock_info, today,
                                  border=bool(twse_stocks), stock_quotes=stock_quotes)

    return f"""    <details class="card mb-3"{open_attr}>
      <summary class="p-3 flex items-center justify-between border-b border-slate-800">
        <div class="flex flex-wrap items-center gap-2">
          {pill}
          <span class="text-sm font-semibold">{period_label}</span>
          <span class="text-[10px] text-slate-500 mono">{count} 檔</span>
          <span class="text-[10px] text-slate-500 mono">{ann_label}</span>
        </div>
        {SVG_CHEV}
      </summary>
      <div>{rows_html}</div>
    </details>"""


def render_tab1_batches(active_groups, stock_info, today, stock_quotes=None):
    """
    R09 review R07：處置中股票歸零是合法的市場狀態（所有批次都已出關、
    尚無新批次生效），不是資料源故障——main() 現在會照常發佈這種狀態，
    這裡必須有明確的空狀態文字，不能讓 marker 區段變成空白（那看起來像
    渲染壞掉，而不是「目前沒有處置中股票」）。
    """
    if not active_groups:
        return """    <div class="empty-state-server">
      <div class="empty-state-icon">✅</div>
      <div class="empty-state-title">目前沒有處置中的股票</div>
      <div class="empty-state-hint">所有批次皆已出關，尚無新批次生效</div>
    </div>"""
    sorted_batches = sorted(active_groups.values(), key=lambda b: b["period_start"], reverse=True)
    blocks = [render_release_schedule(active_groups, today)]
    for i, batch in enumerate(sorted_batches):
        blocks.append(render_batch_block(batch, stock_info, today,
                                         is_latest=(i == 0), is_open=(i < 3),
                                         stock_quotes=stock_quotes))
    return "\n".join(blocks)


# ──────────────────────────────────────────────
# HTML 生成 — Tab 2
# ──────────────────────────────────────────────
def _canonical_active_by_code(active_groups):
    """
    同一代碼在 active_groups 可能有多筆重疊處置紀錄（如先 5分撮合、期間內
    再犯升級 20分撮合）。回傳 {code: 現行有效管制那一筆}，取 period_end 最大
    （並列時 disp_count 最大）者為現行有效紀錄。

    2026-09 review R12：main() 原本用「rows 裡先遇到的那筆」(seen set 去重)，
    但 active_groups 的走訪順序繼承自 API 回傳順序——與此處規則不一致，導致
    重疊時 second_count 等 KPI 隨 API 回傳順序而變、不是穩定值。這裡是唯一
    正確的選擇規則來源，所有需要「這檔現在算第幾次處置」的地方都應呼叫本函式，
    不要各自重寫一份等價邏輯。
    """
    best = {}
    for b in active_groups.values():
        for s in b["stocks"]:
            cur = best.get(s["code"])
            if cur is None or (s["period_end"], s.get("disp_count", 1)) > \
                              (cur["period_end"], cur.get("disp_count", 1)):
                best[s["code"]] = s
    return best


def _latest_batch_stats(active_groups, upcoming_groups):
    """
    「最近一批」統計卡用：active+upcoming 合併後 period_start 最大的那一批。

    R07：active_groups 現在可能因為「今天沒有任何處置中股票」這種合法情境
    而為空（見 main()）；若 upcoming_groups 也剛好同時為空（例如公告空窗
    期），兩者合併後仍是空 dict，對空 dict 取 max() 會丟 ValueError。
    """
    all_combined = {**active_groups, **upcoming_groups}
    if not all_combined:
        return 0, None
    latest_batch = max(all_combined.values(), key=lambda b: b["period_start"])
    return len(latest_batch["stocks"]), latest_batch["ann_date"]


def _unexplained_drop(prev_total, total_active, released_groups, last_processed_date):
    """
    R07：驟降保護原本只看總數比例，長時間漏跑或大量同批同日期滿都會被誤攔，
    而且攔下來之後 state 不會前進，下一班仍拿同一個 prev_total 比對，可能
    永遠卡住。這裡先扣掉「已知合法出關」的部分，只有『扣除後仍解釋不了的
    下降』才視為異常。

    released_groups 涵蓋近 30 日內 period_end < today 的紀錄；只計入
    period_end >= last_processed_date 的（上次執行之後才出關的），因為
    period_end 更早的那些在上次執行時就已經出關，本來就不會被算進
    prev_total，不能拿來重複解釋這次的下降。

    回傳「扣除已知出關後」仍未被解釋的下降檔數；<= 0 代表沒有異常下降。
    """
    drop = prev_total - total_active
    if drop <= 0 or last_processed_date is None:
        return drop
    explained = sum(len(g["stocks"]) for pe, g in released_groups.items()
                    if pe >= last_processed_date)
    return drop - explained


def render_release_schedule(active_groups, today):
    """出關時間軸（#18）：現行有效管制（每檔取 period_end 最大）按出關日分組。"""
    by_end = defaultdict(list)
    for s in _canonical_active_by_code(active_groups).values():
        by_end[s["period_end"]].append(s)
    if not by_end:
        return ""
    rows = []
    for pe in sorted(by_end):
        stocks = sorted(by_end[pe], key=lambda s: s["code"])
        left   = market_calendar.sessions_left(today, pe)
        tag    = ('<span class="pill pill-red">最後一天</span>' if left == 0
                  else f'<span class="text-slate-400">剩 {left} 日</span>')
        resume = fmt_weekday(market_calendar.next_session(pe))
        names  = "、".join(f'{s["name"]}({s["code"]})' for s in stocks[:8])
        if len(stocks) > 8:
            names += f" …等{len(stocks)}檔"
        rows.append(
            f'<div class="sched-row">'
            f'<span class="sched-date">{fmt_weekday(pe)}</span>'
            f'<span class="sched-tag">{tag}</span>'
            f'<span class="sched-count">{len(stocks)}檔</span>'
            f'<span class="sched-names"><span class="sched-resume">{resume} 恢復</span> {names}</span>'
            f'</div>')
    return f"""    <div class="card mb-3">
      <div class="p-3 border-b border-slate-800">
        <div class="text-sm font-semibold">📅 出關排程</div>
        <div class="text-[11px] text-slate-400 mt-1">左側為處置<span class="text-slate-300">最後一日</span>；「剩 N 日」是交易日（已扣休市日，不含資料日當天）。重疊處置取較長者，再處置以官方公告為準。</div>
        <div class="text-[10px] text-slate-500 mt-0.5">本表為全市場總覽，不受下方搜尋/產業篩選影響</div>
      </div>
      <div>{"".join(rows)}</div>
    </div>"""


def render_tab2_upcoming_batches(upcoming_groups, stock_info, today, stock_quotes=None):
    """
    Tab2「即將被處置」：只渲染真正尚未生效的批次（period_start > today）。

    2026-09 review R08：舊版拿 latest_batch（active_groups 與 upcoming_groups
    合併後 period_start 最大的那批）當 Tab2 內容——沒有 upcoming 時會誤把已
    生效的 active 批次當成「即將被處置」顯示；有多個 upcoming 批次時又只顯示
    起始日最大的一批，較早生效的批次會漏掉（實測：全是 active、upcoming 為空
    時，Tab2 仍會生出股票）。現在改為完整渲染 upcoming_groups 裡的每一批
    （按生效日由近到遠排序），沒有任何 upcoming 時顯示明確的空狀態，不再
    靜默借用 active 的內容頂替。
    """
    notice = '<p class="scope-note">正式公告：僅列已公告、尚未生效的處置批次，不含雷達推估。生效日與措施以官方公告為準。</p>'
    if not upcoming_groups:
        return notice + """    <div class="empty-state-server">
      <div class="empty-state-icon">📭</div>
      <div class="empty-state-title">目前沒有已公告待生效處置</div>
      <div class="empty-state-hint">已公告的批次都已生效，或尚未有新公告</div>
    </div>"""

    status_pill = '<span class="pill pill-blue">即將生效</span>'
    sorted_batches = sorted(upcoming_groups.values(), key=lambda b: b["period_start"])
    blocks = [
        render_batch_block(batch, stock_info, today, is_open=(i < 3),
                           stock_quotes=stock_quotes, status_pill=status_pill)
        for i, batch in enumerate(sorted_batches)
    ]
    return notice + "\n".join(blocks)


# ──────────────────────────────────────────────
# HTML 生成 — Tab 3
# ──────────────────────────────────────────────
def _notetrans_urgency(r, today, thr):
    """注意累計股的危險度：(need, diff, live_streak, c1, cumulative_hit)。
    need = 還需連續達標日數（0=已達處置條件）；diff = 第一款門檻距離%（越小越近）；
    live_streak = 目前仍活著的連續次數（已中斷則為 0，供進度條渲染用）；
    cumulative_hit = 是否由累計次數（非連續次數）觸發 need=0。
    排序用前兩個鍵，越前面代表越接近進處置（原「下一批雷達」的核心邏輯）。

    2026-09 review R09 修正：
    - 舊版 `max_c >= 3` 直接回 need=0，完全不檢查這段連續是否還活著——
      實測「8/3–8/5 連續三次」在 9/8（一個月後）執行時 urgency 仍是
      (0, ..., 3, ...)，被排到最前面且標成「已達處置條件」。現在改用
      current_streak_end（與 current_streak 保證同一個 entry）餵給
      streak_is_alive；已中斷的連續一律視為 0，need 需重新累積到 3。
    - 累計次數達 6 次（法規「30日內累計6次」與「連續3日」是各自獨立的觸發
      條件）時，即使連續紀錄已中斷，也視為已達處置條件——舊版完全沒有把
      累計條件反映到危險度排序上。
    """
    a = analyze_criteria(r.get("raw_criteria", ""))
    if not a:
        return 3, 999.0, 0, None, False

    streak_alive = (a["current_streak_end"] is not None
                    and streak_is_alive(a["current_streak_end"], today))
    live_streak    = a["current_streak"] if streak_alive else 0
    cumulative_hit = a["current_cumulative"] >= 6

    if cumulative_hit or live_streak >= 3:
        need = 0
    elif streak_alive:
        need = 3 - live_streak
    else:
        need = 3

    c1 = (thr.get(r["code"]) or {}).get("clause1")
    diff = c1["diff_pct"] if c1 else None
    return need, (diff if diff is not None else 999.0), live_streak, c1, cumulative_hit


def render_notetrans_rows(notetrans_list, stock_info, today, stock_quotes=None, nt_thresholds=None):
    """注意累計清單，依觸發距離（危險度）排序：越接近進處置越上面。
    每列 = 危險度狀態 + 連續進度條 + 明日觸發價（原雷達內容），底下可展開完整門檻明細。"""
    if not notetrans_list:
        return ""
    sq  = stock_quotes   or {}
    thr = nt_thresholds  or {}
    ranked = sorted(notetrans_list, key=lambda r: _notetrans_urgency(r, today, thr)[:2])

    rows = []
    for r in ranked:
        meta     = get_stock_meta(r["code"], stock_info)
        tags     = f' data-tags="{meta["tags"]}"' if meta["tags"] else ""
        sector   = meta["sector"] or r.get("exchange","")
        analysis = analyze_criteria(r.get("raw_criteria",""))
        quote    = sq.get(r["code"])
        need, _, live_streak, c1, cumulative_hit = _notetrans_urgency(r, today, thr)
        # Count parsing and price-history availability are independent.
        c1 = (thr.get(r['code']) or {}).get('clause1')

        # R09：嚴重度顏色改用 need==0（真正達到門檻，不論是連續或累計觸發），
        # 不再單看連續次數——舊版用 max_c>=3 判斷，即使那段連續早就斷了、
        # need 其實是 3（要重新累積）也照樣標紅。
        if need == 0:
            sev_color = "bg-red-500"
            ticker_cl = "text-red-300 font-bold"
        else:
            sev_color = "bg-yellow-500"
            ticker_cl = "text-yellow-300 font-bold"

        # 危險度狀態（吸收原雷達的「差 N 日」判斷）
        if not analysis:
            status = '<span class="pill pill-gray">累計條件未確認</span>'
        elif need == 0:
            status = '<span class="pill pill-red">次數達門檻・待官方確認</span>'
        elif need == 1:
            status = '<span class="pill pill-amber">差 1 日</span>'
        else:
            status = f'<span class="pill pill-gray">差 {need} 日</span>'

        prog = "".join(
            f'<span class="inline-block" style="width:18px;height:5px;border-radius:2px;'
            f'margin-right:2px;background:{"#eab308" if i < live_streak else "#334155"}"></span>'
            for i in range(3))

        # 進度條旁的文字說明：連續已中斷、累計觸發、或正常倒數三種情境要
        # 分開講清楚，不能統一寫「連續 X/3」——舊版連續斷了進度條卻仍畫著
        # 舊次數，這裡改成明確標示「已中斷」或「累計已達門檻」
        if not analysis:
            prog_note = '資料不足，無法判定進度'
            prog = ''
        elif cumulative_hit and live_streak < 3:
            prog_note = "累計已達門檻"
        elif live_streak == 0:
            prog_note = "此波連續已中斷" if (analysis or {}).get("current_streak", 0) else "尚無連續紀錄"
        else:
            prog_note = f"連續 {live_streak}/3"

        # 明日觸發價（第一款絕對條件）。R10：c1["threshold"] 是用「今天」的
        # 6 日窗口算的，明天窗口會往前滾一天、基準價不同，不能直接沿用；
        # 必須用 calculate_attention_thresholds 另外算好的
        # next_session_threshold（用明天窗口實際會用到的基準價）。算不出來
        # （史料不足）就不displaying 具體價位，避免給錯誤的明日門檻。
        next_thr = c1.get("next_session_threshold") if c1 else None
        if c1 and not c1["triggered"] and next_thr is not None:
            tomo = (f'<div class="mt-0.5"><span class="text-slate-500 text-[11px]">下一交易日收盤 ≥ '
                    f'<span class="mono text-slate-300">{next_thr:.2f}</span>'
                    f'<span class="text-slate-600">（單一價格條件試算，下一交易日窗口基準價）</span>'
                    f'</span></div>')
        elif c1 and not c1["triggered"]:
            tomo = (f'<div class="mt-0.5"><span class="text-slate-500 text-[11px]">今日收盤需 ≥ '
                    f'<span class="mono text-slate-300">{c1["threshold"]:.2f}</span>'
                    f'（差 {c1["diff_pct"]:.1f}%，下一交易日門檻窗口滾動後另計）</span></div>')
        elif c1:
            tomo = ('<div class="mt-0.5"><span class="text-red-300 text-[11px]">'
                    '最新收盤已達單一價格門檻（非確定觸發）</span></div>')
        else:
            tomo = '<div class="data-gap">價格門檻未取得，無法試算</div>'

        # 展開明細：達標摘要 + 完整門檻條件（TWSE/TPEx 皆有 thr）
        t_data      = thr.get(r["code"])
        cond_date   = t_data["latest_date"] if t_data else today
        cond_html   = render_attention_conditions(t_data, cond_date) if t_data else ""
        detail_html = render_risk_detail(analysis, today, quote=quote, extra_html=cond_html)
        if not analysis and cond_html:
            detail_html = ('<details class="risk-detail" style="grid-column:1/-1">'
                           '<summary class="text-[11px] text-slate-500">價格門檻試算（累計條件未確認）</summary>'
                           + cond_html + '</details>')

        rows.append(
            # R16：data-code/data-name 讓前端搜尋只比對代碼/股名（見
            # render_stock_row 的同一備註），不會誤中收盤價、成交量等文字。
            f'<div class="table-row row-wide" data-code="{r["code"]}" data-name="{r["name"]}"{tags}>'
            f'<div class="flex items-center gap-2">'
            f'<span class="severity-bar {sev_color}" style="height:32px;"></span>'
            f'<span class="ticker {ticker_cl}">{r["code"]}</span>'
            f'</div>'
            f'<div>'
            f'<div class="text-sm font-semibold">{r["name"]}{_quote_span(quote)}</div>'
            f'<div class="sector">{sector}</div>'
            f'</div>'
            f'<div class="end-date-desktop text-right">'
            f'{status}'
            f'<div class="mt-1">{prog}<span class="text-[10px] text-slate-500 ml-1">{prog_note}</span></div>'
            f'{tomo}'
            f'</div>'
            + detail_html
            + '</div>'
        )
    return "".join(rows)


def render_tab3(notetrans_twse, notetrans_tpex, released_groups, stock_info, today,
                stock_quotes=None, nt_thresholds=None, perf_html="", prev_trading=None,
                release_window="近 30 日曆日（交易日曆未確認）"):
    sections = []
    sq  = stock_quotes  or {}
    thr = nt_thresholds or {}

    # ── Section 1: 注意累計 — 依觸發距離排序（原「下一批雷達」已併入此處）──
    # TWSE+TPEx 合併成單一排序清單，越上面越接近進處置；每列可展開門檻明細。
    all_notetrans = notetrans_twse + notetrans_tpex
    # R02：注意累計來源抓取失敗時，清單會是空的——但那跟「今天真的沒有注意
    # 累計股」是完全不同的兩件事，不能長得一樣。來源掛掉就明講掛掉。
    nt_down = [n for n in ("twse_notetrans", "tpex_warning") if not source_ok(n)]
    if all_notetrans:
        nt_rows = render_notetrans_rows(all_notetrans, stock_info, today, sq, thr)
        down_names = '、'.join(SOURCE_LABELS.get(n, n) for n in nt_down)
        warning = (f'<p class="source-warning" role="status">⚠ {down_names}來源暫時無法取得；下方僅顯示可取得資料，不代表完整清單。</p>' if nt_down else '')
        sections.append(f"""    <div class="card mb-3" data-section="radar">
      <div class="p-3 border-b border-slate-800">
        <div class="text-sm font-semibold">⚡ 注意累計中 — 依觸發距離排序</div>
        <div class="text-[11px] text-slate-400 mt-1">雷達推估，非正式處置公告。依已取得的注意次數與單一價格條件排序；差 N 日指尚需連續達標的次數，不是確定處置倒數。是否處置及措施以官方公告為準。</div>
        {warning}
      </div>
      <div>{nt_rows}</div>
    </div>""")
    elif nt_down:
        down_names = "、".join(SOURCE_LABELS.get(n, n) for n in nt_down)
        sections.append(f"""    <div class="card mb-3">
      <div class="p-3">
        <div class="text-sm font-semibold text-amber-300">⚠ 注意累計：來源暫時無法取得</div>
        <div class="text-[11px] text-slate-400 mt-1">{down_names}本次抓取失敗，此清單<span class="text-slate-300">不是「今天沒有注意累計股」</span>，而是查不到。下一班會自動重試。</div>
      </div>
    </div>""")
    else:
        sections.append(f"""    <div class="card mb-3" data-section="radar">
      <div class="p-3">
        <div class="text-sm font-semibold">⚡ 注意累計中：{fmt_short(today)} 沒有股票</div>
        <div class="text-[11px] text-slate-400 mt-1">兩市場來源都正常，名單內沒有 4 碼股票（權證、可轉債不列入）。</div>
      </div>
    </div>""")

    # ── Section 1.5: 處置績效統計（歷史庫樣本）──
    if perf_html:
        sections.append(perf_html)

    # ── Section 2: 近期出關（按出關日期分組）──
    if released_groups:
        sorted_releases = sorted(released_groups.items(), key=lambda x: x[0], reverse=True)
        release_blocks  = []
        for pe, grp in sorted_releases:
            stocks = grp["stocks"]
            if not stocks:
                continue
            # 近 30 營業日的出關可達近百檔、數十個日期群組；比照 Tab1 批次只展開最近 3 個，
            # 其餘收合（搜尋命中時 applyFilter 會自動展開）。
            open_attr = " open" if len(release_blocks) < 3 else ""
            # pe 是處置最後一日；pe == 前一交易日 ⇒ 今天起恢復正常交易
            is_today = (pe == prev_trading)
            label_pill = f"{fmt_short(today)} 恢復交易" if is_today else f"{fmt_short(pe)} 期滿"
            pill_cls   = "pill-red" if is_today else "pill-gray"
            count      = len(stocks)

            twse_s = [s for s in stocks if s["exchange"] == "TWSE"]
            tpex_s = [s for s in stocks if s["exchange"] == "TPEx"]

            rows_html  = exchange_section("TWSE 上市", twse_s, stock_info, today,
                                          "pill-yellow", label_pill, stock_quotes=sq)
            rows_html += exchange_section("TPEx 上櫃", tpex_s, stock_info, today,
                                          "pill-yellow", label_pill,
                                          border=bool(twse_s), stock_quotes=sq)

            release_blocks.append(f"""      <details class="mb-0"{open_attr}>
        <summary class="px-3 py-2 flex items-center gap-2 border-b border-slate-800 cursor-pointer">
          <span class="pill {pill_cls}">{label_pill}</span>
          <span class="text-[11px] text-slate-400">{count} 檔</span>
        </summary>
        <div>{rows_html}</div>
      </details>""")

        sections.append(f"""    <div class="card">
      <div class="p-3 border-b border-slate-800">
        <div class="text-sm font-semibold">近期出關 — 目前無有效處置</div>
        <div class="text-[11px] text-slate-400 mt-1">展示處置期滿於{release_window}的股票。再處置觀察的是最近 30 個營業日內的<span class="text-amber-300">發布處置紀錄</span>，不是從出關日起算；是否再次處置及措施以官方公告為準。</div>
      </div>
{"".join(release_blocks)}
    </div>""")

    if not sections:
        return '    <div class="card p-4"><div class="text-slate-500 text-sm text-center">今日無注意資料</div></div>'

    return "\n".join(sections)


# ──────────────────────────────────────────────
# HTML 生成 — 其他
# ──────────────────────────────────────────────
def _delta_span(d):
    """KPI 昨日對比：增=amber（管制壓力升）、減=green，0 或無基準不顯示。"""
    if not d:
        return ""
    clr = "text-amber-400" if d > 0 else "text-green-400"
    return f'<span class="text-sm {clr} mono ml-1">({d:+d})</span>'


def render_stats(total_active, latest_count, second_count,
                 twse_count, tpex_count, latest_ann_date, deltas=None, baseline_date=None):
    ann_str = fmt_short(latest_ann_date) if latest_ann_date else "—"
    dl = deltas or {}
    return f"""  <div class="grid grid-cols-3 gap-3 mb-6">
    <div class="stat-block">
      <div class="text-[10px] text-slate-500 uppercase tracking-wider mono">處置中</div>
      <div class="flex items-baseline gap-2 mt-1">
        <span class="num-display text-3xl text-red-400">{total_active}</span>
        <span class="text-xs text-slate-400">檔</span>{_delta_span(dl.get("total_active"))}
      </div>
      <div class="text-[10px] text-slate-500 mt-1">上市 {twse_count} · 上櫃 {tpex_count}{f' · 比較 {baseline_date}' if baseline_date else ''}</div>
    </div>
    <div class="stat-block">
      <div class="text-[10px] text-slate-500 uppercase tracking-wider mono">最近一批</div>
      <div class="flex items-baseline gap-2 mt-1">
        <span class="num-display text-3xl text-amber-400">{latest_count}</span>
        <span class="text-xs text-slate-400">檔</span>
      </div>
      <div class="text-[10px] text-slate-500 mt-1">{ann_str} 公告</div>
    </div>
    <div class="stat-block">
      <div class="text-[10px] text-slate-500 uppercase tracking-wider mono">二次處置</div>
      <div class="flex items-baseline gap-2 mt-1">
        <span class="num-display text-3xl text-yellow-400">{second_count}</span>
        <span class="text-xs text-slate-400">檔</span>{_delta_span(dl.get("second"))}
      </div>
      <div class="text-[10px] text-slate-500 mt-1">含升級/延長{f' · 比較 {baseline_date}' if baseline_date else ''}</div>
    </div>
  </div>"""


def render_date_block(today):
    return (
        f'      <div class="mono text-sm font-bold text-slate-200">{today.strftime("%Y.%m.%d")}</div>\n'
        f'      <div class="mono text-[10px] text-slate-500" style="margin-top: 1px;">資料日・非執行時間</div>'
    )


# ──────────────────────────────────────────────
# HTML 替換
# ──────────────────────────────────────────────
class MarkerError(RuntimeError):
    """AUTO marker 缺失／重複／順序錯誤。必須中止，不得發布。"""


def replace_between(html, start_marker, end_marker, new_content):
    """
    取代兩個 marker 之間的內容。marker 必須各恰好出現一次且 START 在 END 之前，
    否則 raise MarkerError。

    為何要 fail-fast（2026-09 review R06）：舊版只印 WARNING 並回傳原字串，
    於是「新日期＋舊清單」照樣發布，而且會連鎖癱瘓另外三道機制 ——
    title 日期由獨立 regex 更新（marker 全炸也照改成新日期）→ workflow 的
    部署驗證只比日期因而放行 → last_counts.json 記成功使資料日前進 →
    隔天「無新交易日」守則擋住重跑，錯誤內容就此固定下來。
    """
    n_start = html.count(start_marker)
    n_end   = html.count(end_marker)
    if n_start != 1 or n_end != 1:
        raise MarkerError(
            f"marker 數量異常：{start_marker!r}×{n_start}、{end_marker!r}×{n_end}"
            f"（各須恰好 1 次）")
    if html.index(start_marker) > html.index(end_marker):
        raise MarkerError(f"marker 順序錯誤：{start_marker!r} 出現在 {end_marker!r} 之後")

    pattern = rf"({re.escape(start_marker)}).*?({re.escape(end_marker)})"
    result, count = re.subn(
        # 用函式插入：字串樣板會把內容裡的反斜線當跳脫序列解讀
        pattern, lambda m: f"{m.group(1)}\n{new_content}\n{m.group(2)}",
        html, count=1, flags=re.DOTALL)
    if count != 1:
        raise MarkerError(f"marker 區段取代失敗：{start_marker!r}")
    return result


def _sub_once(html, pattern, repl, what):
    """替換且必須恰好命中 1 次，否則 raise MarkerError（避免版面改版後靜默失效）。"""
    result, n = re.subn(pattern, repl, html)
    if n != 1:
        raise MarkerError(f"{what} 取代次數異常：{n}（須為 1）")
    return result


def update_inline_counts(html, tab1_total, tab1_latest, tab3_nt=0, tab2_upcoming=None):
    """
    tab1_latest：「最近一批」統計卡的數字（最近公告批次，可能是 active 或
    upcoming，語意不變）。
    tab2_upcoming：Tab2 導覽徽章（data-count="2"）專用，2026-09 review R08
    修正——這個徽章代表 Tab2 分頁實際顯示的內容數量，必須是 upcoming_groups
    的唯一代碼數，不可再沿用 tab1_latest（那是單一批次的股數，upcoming 有
    多批或為空時兩者會對不上）。未提供時退回 tab1_latest 以維持相容。
    """
    tab2_count = tab1_latest if tab2_upcoming is None else tab2_upcoming
    html = _sub_once(html, r'(data-count="1">)[^<]+(<)',
                     rf'\g<1>{tab1_total} 檔\2', "tab1 badge")
    html = _sub_once(html, r'(data-count="2">)[^<]+(<)',
                     rf'\g<1>{tab2_count} 檔\2', "tab2 badge")
    html = _sub_once(html, r'(data-count="3">)[^<]+(<)',
                     rf'\g<1>{tab3_nt} 注意累計\2', "tab3 badge")
    html = _sub_once(html, r'(class="mono text-2xl font-bold text-red-400">)[^<]+(<)',
                     rf'\g<1>{tab1_total}\2', "處置中統計數字")
    html = _sub_once(html, r'(class="mono text-2xl font-bold text-amber-400">)[^<]+(<)',
                     rf'\g<1>{tab1_latest}\2', "最新批次統計數字")
    html = _sub_once(html, r'(class="mono text-2xl font-bold text-yellow-400">)[^<]+(<)',
                     rf'\g<1>{tab3_nt}\2', "注意累計統計數字")
    return html


# ──────────────────────────────────────────────
# 主流程
# ──────────────────────────────────────────────
# R03：舊版只有一個 --force，而它一次解除了四道互不相干的防線（無新交易日、
# TWSE 空來源、TPEx 空來源、檔數驟降）。實際上大家用 --force 幾乎都只是想在
# 改了 renderer 之後重新產生頁面，卻順手把資料品質防線全關掉。
#
# 拆解後：
#   - 「改版後重新渲染」已由 R01（每班都抓、內容有變才寫出）自動達成，
#     另提供 --render-only 從已驗證快照離線重繪，完全不碰即時 API。
#   - 空來源判斷改由 R02 的來源狀態自動分辨，不需要人工覆寫。
#   - 只剩檔數驟降需要人工確認，對應單一旗標 --allow-drop。
USAGE = """用法：
  python3 scripts/update_dashboard.py [選項]

  （無選項）        正常執行：抓取最新資料、重繪頁面、寫入快照與狀態
  --render-only [快照]
                    離線重繪：從已驗證的快照（預設 dispo.json）重新產生
                    .preview/資料日/index.html 與配套快照，完全不連外部 API。
                    不覆寫正式 index.html、dispo.json 或狀態檔；預覽不得部署。
  --allow-drop      確認過檔數驟降屬實時，放行驟降守則（僅此一項）
"""


def _parse_args(argv):
    args = {"render_only": False, "snapshot": None, "allow_drop": False}
    rest = argv[1:]
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--force":
            sys.exit("ERROR: --force 已移除（2026-09 review R03：它會一次解除所有資料品質"
                     "防線）。改版後重新渲染已不需要旗標——每班都會重抓並重繪，內容有變"
                     "就會寫出；要離線重繪請用 --render-only。\n\n" + USAGE)
        elif a == "--render-only":
            args["render_only"] = True
            if i + 1 < len(rest) and not rest[i + 1].startswith("-"):
                args["snapshot"] = rest[i + 1]
                i += 1
        elif a == "--allow-drop":
            args["allow_drop"] = True
        elif a in ("-h", "--help"):
            print(USAGE)
            sys.exit(0)
        else:
            sys.exit(f"ERROR: 未知選項 {a}\n\n{USAGE}")
        i += 1
    return args


def _load_state():
    """上次執行狀態（驟降保險 + KPI 昨日對比共用）。讀不到就當第一次跑。"""
    if not LAST_COUNTS_PATH.exists():
        return {}
    try:
        return json.loads(LAST_COUNTS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _disposal_source_gate(label, name, rows):
    """
    處置源放行判斷。抓不到回應就中止（讓 workflow 亮紅燈）；抓到但零筆是合法狀態。
    唯一例外是 TPEx 已沿用上一份已驗證資料（見 _carry_forward_tpex）：上市照常
    更新，上櫃標示過期，不再因為單一市場源站故障讓整個網站停更。
    """
    status = SOURCE_STATUS.get(name, {})
    if source_ok(name):
        if not rows:
            print(f"  {label} 處置股：來源正常但回傳 0 筆（合法零筆，非故障）")
        return
    if name == "tpex_disposal" and status.get("carried_from"):
        print(f"  {label} 處置股：來源暫時無法取得，沿用 {status['carried_from']} 已驗證資料")
        return
    sys.exit(f"ERROR: {label} 處置股來源抓取失敗"
             f"（{status.get('error', '未取得回應')}），中止更新")


def gather_live():
    """抓取所有來源並驗證，回傳渲染所需的資料束（bundle）。"""
    global LAST_TRADE_DATE

    # 「今天」一律以報價 API 回傳的實際交易日為準，不用系統時鐘（無論 UTC 或
    # Asia/Taipei）。教訓（2026-07-14）：GitHub 排程延遲跨過午夜時，若用系統
    # 時鐘取「今天」，在市場尚未開盤前就已跨日，導致「今天」比最新報價日
    # 還新一天，誤判成「非交易日」而整批放棄更新——7/13 兩次排程因此都沒有
    # 寫入任何資料，卻仍回報 success。改用資料本身的日期，不受執行時間影響。
    print("  TWSE 個股報價...")
    stock_quotes = fetch_twse_stock_quotes()
    print("  TPEx 個股報價...")
    tpex_quotes = fetch_tpex_quotes()
    # 日期一致性（B6 教訓）：兩市場報價日不一致時棄用 TPEx，避免混入舊價
    twse_dates = {q.get("date", "") for q in stock_quotes.values()}
    tpex_dates = {q.get("date", "") for q in tpex_quotes.values()}
    if len(twse_dates) > 1 or "" in twse_dates:
        sys.exit("ERROR: TWSE 報價日期不一致或缺漏，中止更新")
    if len(tpex_dates) > 1 or "" in tpex_dates:
        record_source("tpex_quotes", ok=False, error="報價日期不一致或缺漏")
        tpex_quotes, tpex_dates = {}, set()
    twse_qdate = next(iter(twse_dates), "")
    tpex_qdate = next(iter(tpex_dates), "")
    if twse_qdate and tpex_qdate and twse_qdate != tpex_qdate:
        print(f"  WARNING: 報價日不一致 TWSE {twse_qdate} vs TPEx {tpex_qdate}，"
              f"棄用 TPEx 報價", file=sys.stderr)
        # R02：被棄用等於這次沒有可用的上櫃報價，要跟抓取失敗一樣登記為降級並
        # 在頁面明示——否則上櫃個股整片沒有價格，畫面上看不出是什麼原因。
        record_source("tpex_quotes", ok=False, as_of=tpex_qdate,
                      error=f"報價日 {tpex_qdate} 與 TWSE {twse_qdate} 不一致，已棄用")
    else:
        stock_quotes = {**stock_quotes, **tpex_quotes}

    if not twse_qdate:
        # R02：舊版在這裡退回系統時鐘當資料日。那等於在「完全不知道現在是哪個
        # 交易日」的狀態下繼續產頁面、寫快照、推進 last_counts 的日期——正是
        # 2026-07-14 那類 bug 的溫床（時鐘跨日 → 資料日比實際交易日新一天）。
        # 資料日只能來自資料本身；拿不到就中止，讓 workflow 亮紅燈。
        sys.exit("ERROR: 無法取得 TWSE 報價資料日（"
                 + ("報價來源抓取失敗" if not source_ok("twse_quotes") else "回應中沒有可解析的日期")
                 + "），無法確定資料日，中止更新")
    today = date(int(twse_qdate[:4]), int(twse_qdate[4:6]), int(twse_qdate[6:8]))

    print(f"開始更新，資料日（今天）: {today}")
    LAST_TRADE_DATE = today
    state = _load_state()

    # R01：這裡原本有「資料日沒比上次新就整班 return」的守則，而且位置在所有
    # 公告抓取之前——收盤價、處置公告、注意累計根本不是同一個發布時程，於是
    # 第一班跑完之後，第二班即使有新公告也完全不會去抓（實測公告抓取呼叫次數
    # 為 0），形同失效。排程實測延遲讓第一班約 21:47、第二班約 00:40 才執行，
    # 證交所的晚間公告正好落在兩者之間，這正是大量「公告當天漏抓」的成因。
    #
    # 現在改成每班都完整抓取並重繪。內容真的沒變時產出的 bytes 也相同
    # （快照與頁面都是決定性的、不含執行時間戳），workflow 既有的
    # `git diff --cached --quiet` 會自然判定無變更而不 commit，不需要額外機制。
    if state.get("date") and today.isoformat() < state["date"]:
        sys.exit(f"ERROR: 資料日倒退 {state['date']} → {today}，保留既有產物")
    if state.get("date") and today.isoformat() == state["date"]:
        print(f"  資料日 {today} 與上次相同（{state['date']}）；仍照常抓取公告，"
              f"內容有變才會寫出變更")

    # 抓處置股資料
    print("  TWSE 處置股...")
    twse_raw  = fetch_twse_disposal_raw()
    twse_rows = normalize_twse_rows(twse_raw)
    print(f"  TPEx 處置股...")
    tpex_rows = fetch_and_normalize_tpex(TPEX_REFERER_D)

    # 資料源防呆。R02：判斷依據從「列表是不是空的」改成「這個來源有沒有抓到
    # 回應」。舊版把「API 正常回答今天沒有處置股」與「根本沒抓到」當成同一件事，
    # 只能靠「正常時兩市場都有處置股」這個啟發式猜測，所以真的清零那天會誤判成
    # 故障而中止（也逼人用 --force 覆寫，連帶解除其他防線）。
    # 抓不到回應 → 中止讓 workflow 亮紅燈；抓到但零筆 → 合法狀態，照常發佈空狀態。
    for label, name, rows in (("TWSE", "twse_punish", twse_rows),
                              ("TPEx", "tpex_disposal", tpex_rows)):
        _disposal_source_gate(label, name, rows)

    all_rows = twse_rows + tpex_rows
    print(f"  合計 {len(all_rows)} 筆（去重前）")

    # R01：公告的發布時程與收盤報價不同，所以「公告看到哪一天」要跟資料日
    # 分開記錄。這一行是判讀「第二班有沒有補抓到晚間新公告」的唯一依據——
    # 沒有它，log 上看起來只是又跑了一次一模一樣的流程。
    ann_asof = max((r["ann_date"] for r in all_rows), default=None)
    prev_ann = state.get("announcement_asof")
    if ann_asof:
        moved = " ← 較上次新" if prev_ann and ann_asof.isoformat() > prev_ann else ""
        print(f"  公告最新日期: {ann_asof}（上次 {prev_ann or '—'}）{moved}")

    # 抓大盤 & 注意累計
    print("  大盤指數...")
    taiex = fetch_taiex()
    trading_days = fetch_recent_trading_days(today)
    print("  TWSE 注意累計...")
    notetrans_twse = fetch_twse_notetrans()
    print("  TPEx 注意累計...")
    notetrans_tpex = fetch_tpex_warning()

    print("  注意累計歷史（計算觸發門檻，TWSE+TPEx）...")
    nt_thresholds = {}
    for r in notetrans_twse + notetrans_tpex:
        if r["exchange"] == "TWSE":
            hist = fetch_twse_stock_history(r["code"], today)
        else:
            hist = fetch_tpex_stock_history(r["code"], today)
        if hist:
            pct6, pct30 = ATTENTION_PCT[r["exchange"]]
            t = calculate_attention_thresholds(hist, pct6, pct30)
            if t:
                nt_thresholds[r["code"]] = t

    return {
        "live": True, "today": today, "state": state,
        "stock_quotes": stock_quotes, "taiex": taiex,
        "all_rows": all_rows, "ann_asof": ann_asof,
        "notetrans_twse": notetrans_twse, "notetrans_tpex": notetrans_tpex,
        "nt_thresholds": nt_thresholds, "trading_days": trading_days,
        "prev_trading": None, "release_stats": None,
    }


def _revive_dates(obj, keys):
    """快照裡的日期是 ISO 字串，渲染端要的是 date 物件。"""
    for k in keys:
        v = obj.get(k)
        if isinstance(v, str):
            try:
                obj[k] = date.fromisoformat(v)
            except ValueError:
                obj[k] = None
    return obj


def _row_from_entry(e):
    """快照的股票 entry → group_into_batches 吃的 row dict。"""
    row = {"code": e["code"], "name": e["name"], "exchange": e["exchange"],
           "auction": e.get("auction", ""), "disp_count": e.get("disp_count", 1)}
    row.update({k: date.fromisoformat(e[k])
                for k in ("ann_date", "period_start", "period_end")})
    return row


def bundle_from_snapshot(path=None):
    """
    R03：從已驗證的快照離線重繪。改 renderer／CSS 時不必碰即時 API，本機也不
    必再繞過 SSL 憑證問題（本機 Python 對證交所憑證鏈較嚴格，urllib 會失敗）。
    """
    global LAST_TRADE_DATE
    snap_path = Path(path) if path else (REPO_ROOT / "dispo.json")
    if not snap_path.exists():
        sys.exit(f"ERROR: 找不到快照 {snap_path}（--render-only 需要已驗證的快照）")
    snap = json.loads(snap_path.read_text(encoding="utf-8"))

    missing = [k for k in ("released", "quotes", "last_trade_date") if k not in snap]
    if missing:
        sys.exit(f"ERROR: 快照 {snap_path.name} 缺少 {missing}，是 R03 之前的舊格式；"
                 f"請先正常執行一次產生新版快照再用 --render-only")

    today = date.fromisoformat(snap["date"])
    SOURCE_STATUS.clear()
    SOURCE_STATUS.update(snap.get("sources") or {})
    LAST_TRADE_DATE = (date.fromisoformat(snap["last_trade_date"])
                       if snap.get("last_trade_date") else today)

    notetrans = snap.get("notetrans", [])
    nt_thresholds = {}
    for e in notetrans:
        t = e.get("thresholds")
        if not t:
            continue
        t = json.loads(json.dumps(t))          # 複製，避免改到 snap
        _revive_dates(t, ["latest_date"])
        for clause in ("clause1", "clause2"):
            if isinstance(t.get(clause), dict):
                _revive_dates(t[clause], ["ref_date", "next_session_ref_date"])
        nt_thresholds[e["code"]] = t

    print(f"離線重繪（--render-only），快照 {snap_path.name}，資料日 {today}")
    return {
        "live": False, "today": today, "state": {},
        "comparison_baseline": snap.get("comparison_baseline"),
        "snapshot": snap,
        "stock_quotes": {c: dict(q) for c, q in (snap.get("quotes") or {}).items()},
        "taiex": snap.get("taiex"),
        "all_rows": [_row_from_entry(e) for e in
                     snap.get("active", []) + snap.get("upcoming", []) + snap.get("released", [])],
        "ann_asof": (date.fromisoformat(snap["announcement_asof"])
                     if snap.get("announcement_asof") else None),
        "notetrans_twse": [e for e in notetrans if e.get("exchange") == "TWSE"],
        "notetrans_tpex": [e for e in notetrans if e.get("exchange") != "TWSE"],
        "nt_thresholds": nt_thresholds,
        "trading_days": [date.fromisoformat(d) for d in snap.get("trading_days", [])],
        "prev_trading": (date.fromisoformat(snap["prev_trading"])
                         if snap.get("prev_trading") else None),
        "release_stats": snap.get("release_stats"),
    }


@contextlib.contextmanager
def _output_root(root):
    global REPO_ROOT, HTML_PATH, STOCK_INFO_PATH, PERF_STATS_PATH, LAST_COUNTS_PATH
    previous = REPO_ROOT, HTML_PATH, STOCK_INFO_PATH, PERF_STATS_PATH, LAST_COUNTS_PATH
    REPO_ROOT = Path(root)
    HTML_PATH = REPO_ROOT / "index.html"
    STOCK_INFO_PATH = REPO_ROOT / "data/stock_info.json"
    PERF_STATS_PATH = REPO_ROOT / "data/perf_stats.json"
    LAST_COUNTS_PATH = REPO_ROOT / "data/last_counts.json"
    try:
        yield
    finally:
        REPO_ROOT, HTML_PATH, STOCK_INFO_PATH, PERF_STATS_PATH, LAST_COUNTS_PATH = previous


def render_and_publish(bundle, *, allow_drop=False, _locked=False):
    """Generate and validate in staging; preview never replaces published files."""
    root = REPO_ROOT
    if not _locked:
        with artifact_bundle.locked(root):
            if not bundle['live'] and (root / artifact_bundle.JOURNAL).exists():
                raise RuntimeError('正式產物有待復原交易；離線預覽不會修改正式檔案，請先執行正式復原')
            if bundle['live']:
                artifact_bundle.recover(root)
            return render_and_publish(bundle, allow_drop=allow_drop, _locked=True)
    with tempfile.TemporaryDirectory(prefix='.dashboard-stage-', dir=root) as tmp:
        stage = Path(tmp)
        shutil.copy2(HTML_PATH, stage / 'index.html')
        (stage / 'assets').mkdir()
        shutil.copy2(Path(__file__).resolve().parents[1] / 'assets/health.js', stage / 'assets/health.js')
        if (root / 'data').exists():
            shutil.copytree(root / 'data', stage / 'data')
        else:
            (stage / 'data').mkdir()
        if not bundle['live']:
            (stage / 'dispo.json').write_text(json.dumps(bundle['snapshot'], ensure_ascii=False, indent=1) + '\n')
        with _output_root(stage):
            _render_bundle(bundle, allow_drop=allow_drop)
        artifact_bundle.validate(stage, allow_preview=not bundle['live'])
        if bundle['live']:
            artifact_bundle.publish(stage, root)
            return root
        output = root / '.preview' / bundle['today'].isoformat()
        output.mkdir(parents=True, exist_ok=True)
        artifact_bundle.publish(stage, output)
        print(f'離線預覽：{output / "index.html"}（正式產物未修改）')
        return output


def _render_bundle(bundle, *, allow_drop=False):
    """把 bundle 渲染成頁面；live 執行才寫快照與狀態檔。"""
    live           = bundle["live"]
    today          = bundle["today"]
    state          = bundle["state"]
    stock_quotes   = bundle["stock_quotes"]
    all_rows       = bundle["all_rows"]
    notetrans_twse = bundle["notetrans_twse"]
    notetrans_tpex = bundle["notetrans_tpex"]
    nt_thresholds  = bundle["nt_thresholds"]
    ann_asof       = bundle["ann_asof"]

    # 分組
    active_groups, upcoming_groups, released_groups = group_into_batches(
        all_rows, today, trading_days=bundle["trading_days"])
    released_display = released_securities(released_groups, active_groups)

    if not active_groups:
        # R07：處置中歸零是合法狀態（全部批次已出關、尚無新批次生效），
        # 不是資料源故障——前面已經個別驗證過處置源本身有回應，這裡不該再把
        # 「業務上真的零筆」跟「資料源故障」混為一談而整批放棄更新。舊版在此
        # return，若這個狀態持續發生，網站會永遠停在最後一次還有處置股的舊
        # 畫面，因為 last_counts.json 也不會前進。
        print("  今天沒有任何處置中的股票（合法零筆，照常發佈空狀態）。")

    # 統計（R12：改用 _canonical_active_by_code 的「period_end 最大」規則，
    # 不再是「API 回傳時先遇到的那筆」——後者會讓 second_count 隨 API 回傳
    # 順序而變，同一份資料重跑兩次可能算出不同結果）
    all_active = list(_canonical_active_by_code(active_groups).values())

    total_active  = len(all_active)
    twse_count    = sum(1 for s in all_active if s["exchange"] == "TWSE")
    tpex_count    = sum(1 for s in all_active if s["exchange"] == "TPEx")
    second_count  = sum(1 for s in all_active if s["disp_count"] >= 2)

    # 檔數驟降保險：處置批次出關是漸進的，單日驟降過半通常是資料源回傳
    # 不完整；但大量同批同日期滿、或漏跑多日一次補回一大段出關，也會造成
    # 同樣的降幅，卻是合法的。R07：扣掉「已知合法出關」（released_groups
    # 裡上次執行之後才出關的）之後，只有仍解釋不了的下降才視為異常中止。
    # 離線重繪沒有抓取行為，沒有「資料源不完整」的可能，不適用本守則。
    if live:
        prev_total = int(state.get("total_active", 0) or 0)
        last_processed_date = date.fromisoformat(state["date"]) if state.get("date") else None
        unexplained = _unexplained_drop(prev_total, total_active, released_groups,
                                        last_processed_date)
        if not allow_drop and prev_total >= 10 and unexplained > prev_total * 0.5:
            sys.exit(f"ERROR: 處置中檔數異常下降 {prev_total} → {total_active}"
                     f"（已知合法出關可解釋 {prev_total - total_active - unexplained} 檔，"
                     f"仍有 {unexplained} 檔無法解釋，上次: {state.get('date','?')}），"
                     f"疑似資料源不完整，中止更新（確認屬實可用 --allow-drop）")

    # KPI 昨日對比基準：同日重跑沿用原本的 prev_day，跨日則以上次執行為基準
    if not live:
        baseline = bundle.get("comparison_baseline")
    elif state.get("date") == today.isoformat():
        baseline = state.get("prev_day")
    elif state:
        baseline = {k: state.get(k) for k in
                    ("date", "total_active", "twse", "tpex", "second", "notetrans")}
    else:
        baseline = None
    deltas = {}
    if baseline:
        for cur, key in ((total_active, "total_active"), (second_count, "second")):
            prev_v = baseline.get(key)
            if prev_v is not None:
                deltas[key] = cur - int(prev_v)

    # 今日出關 = 前一交易日為處置最後一日者，今天起恢復正常交易。
    # （舊版比對 pe == today，但 released_groups 的篩選條件是 pe < today，
    #   兩者互斥導致此數字恆為 0；處置迄日當天仍受管制，不算已出關。）
    prev_trading = (prev_trading_day(today, baseline, bundle["trading_days"])
                    if live else bundle["prev_trading"])
    today_released = (sum(len(g["stocks"]) for pe, g in released_display.items()
                          if pe == prev_trading) if prev_trading else "未確認")

    # 最新批次（active + upcoming 中 period_start 最大）——僅供「最近一批」
    # 統計卡使用（最近公告的批次，不論是否已生效）。R07：兩者皆空（合法零
    # 處置 + 公告空窗期同時發生）時不可對空 dict 取 max()，改用安全版本。
    latest_count, latest_ann = _latest_batch_stats(active_groups, upcoming_groups)

    # R08：Tab2／banner「即將加入」需完整反映 upcoming_groups，不能只看
    # latest_batch 那一批——upcoming 有多批（起始日不同）時只取其中一批會
    # 漏掉較早生效的批次；upcoming 為空時 latest_batch 會落到 active，若
    # 沿用會把「已生效」誤標成「即將加入」。upcoming_date 取最早生效日
    # （下一個會發生的事件），upcoming_count 取跨所有 upcoming 批次的唯一
    # 代碼數（同一代碼理論上不會橫跨兩批 upcoming，但仍以 set 保險）。
    upcoming_codes = {s["code"] for g in upcoming_groups.values() for s in g["stocks"]}
    upcoming_count = len(upcoming_codes)
    upcoming_date  = min(upcoming_groups) if upcoming_groups else None

    print(f"  處置中: {total_active} 檔 (TWSE:{twse_count} TPEx:{tpex_count})")
    print(f"  最新批次: {latest_count} 檔 / 即將被處置: {upcoming_count} 檔 / 資料日恢復交易: {today_released} 檔")
    print(f"  二次處置: {second_count} 檔 / 注意累計: TWSE {len(notetrans_twse)} TPEx {len(notetrans_tpex)}")

    # 讀 stock_info（離線重繪不對外補抓缺漏的公司基本資料）
    stock_info = load_stock_info()
    if live:
        needed = ({s["code"] for s in all_rows}
                  | {r["code"] for r in notetrans_twse + notetrans_tpex})
        added = autofill_stock_info(stock_info, needed)
        if added:
            print(f"  ✓ stock_info.json 自動補 {added} 檔（name/sector，tags 留手動）")

    # 前科追蹤（#13）：渲染與快照前先聚合歷史庫（讀本地歷史檔，離線也可用）
    active_records = [s for b in active_groups.values() for s in b["stocks"]]
    CAREER_COUNTS.update(load_career_counts(active_records))

    # 出關股績效（#12）。離線重繪沿用快照裡算好的統計，不重抓個股歷史。
    if live:
        perf_summary = perf_stats_summary(update_perf_stats(released_groups, today,
                                                            disposition_rows=all_rows))
    else:
        perf_summary = bundle["release_stats"] or {}
    perf_html = render_perf_stats_card(perf_summary)

    # 生成 HTML 片段
    context_html = render_context_banner(
        bundle["taiex"], total_active, today_released,
        upcoming_count, upcoming_date,
        notetrans_twse, notetrans_tpex, today,
        announcement_asof=ann_asof,
        next_session_html=render_next_session(active_groups, upcoming_groups, today),
    )
    if market_calendar.needs_extension(today):
        print(f"::warning::休市日曆只到 {market_calendar.COVERAGE_END}，"
              f"請在 scripts/market_calendar.py 補次年休市日")
    stats_html = render_stats(total_active, latest_count, second_count,
                              twse_count, tpex_count, latest_ann, deltas=deltas,
                              baseline_date=baseline.get("date") if baseline else None)
    tab1_html  = render_tab1_batches(active_groups, stock_info, today,
                                     stock_quotes=stock_quotes)
    tab2_html  = render_tab2_upcoming_batches(upcoming_groups, stock_info, today,
                                              stock_quotes=stock_quotes)
    release_window = ("近 30 個交易日" if len(bundle["trading_days"] or []) >= 30
                      else "近 30 日曆日（交易日曆未確認）")
    tab3_html  = render_tab3(notetrans_twse, notetrans_tpex, released_display, stock_info, today,
                             stock_quotes=stock_quotes, nt_thresholds=nt_thresholds,
                             perf_html=perf_html, prev_trading=prev_trading,
                             release_window=release_window)
    date_html  = render_date_block(today)

    # 讀 HTML
    html = HTML_PATH.read_text(encoding="utf-8")

    # 替換 marker 區段
    html = replace_between(html, "<!-- AUTO:DATE_START -->",          "<!-- AUTO:DATE_END -->",          date_html)
    html = replace_between(html, "<!-- AUTO:CONTEXT_START -->",       "<!-- AUTO:CONTEXT_END -->",       context_html)
    html = replace_between(html, "<!-- AUTO:STATS_START -->",         "<!-- AUTO:STATS_END -->",         stats_html)
    html = replace_between(html, "<!-- AUTO:CHIPS_START -->",         "<!-- AUTO:CHIPS_END -->",
                           render_filter_chips(tab1_html, tab2_html, tab3_html))
    html = replace_between(html, "<!-- AUTO:TAB1_BATCHES_START -->",  "<!-- AUTO:TAB1_BATCHES_END -->",  tab1_html)
    html = replace_between(html, "<!-- AUTO:TAB2_CONTENT_START -->",  "<!-- AUTO:TAB2_CONTENT_END -->",  tab2_html)
    html = replace_between(html, "<!-- AUTO:TAB3_CONTENT_START -->",  "<!-- AUTO:TAB3_CONTENT_END -->",  tab3_html)

    # 更新 <title> 日期。這是獨立於 marker 的 regex，同樣要驗證：格式一改就會
    # 靜默沿用舊日期，而 R06 的連鎖失效正是從「日期照改、內容沒改」開始。
    html, n_title = re.subn(r'(Updated )\d{4}/\d{2}/\d{2}(</title>)',
                            rf'\g<1>{today.strftime("%Y/%m/%d")}\2', html)
    if n_title != 1:
        raise MarkerError(f"<title> 的 Updated 日期取代次數異常：{n_title}（須為 1）")

    # 更新 tab nav 數字
    tab3_nt = len(notetrans_twse) + len(notetrans_tpex)
    html = update_inline_counts(html, total_active, latest_count, tab3_nt,
                                tab2_upcoming=upcoming_count)
    html_contract = {
        'date': today.isoformat(), 'sources': dict(sorted(SOURCE_STATUS.items())),
        'announcement_asof': ann_asof.isoformat() if ann_asof else None,
        'counts': {'active': total_active, 'twse': twse_count, 'tpex': tpex_count,
                   'second': second_count, 'notetrans': tab3_nt}}

    html = re.sub(r'<div id="update-health".*?</div>\s*', '', html, flags=re.S)
    preview = 'false' if live else 'true'
    health_text = '正在查詢更新健康狀態…' if live else '離線預覽，非即時健康檢查；正式網站未變更。'
    health = (f'<div id="update-health" data-preview="{preview}" role="status" '
              'class="health-line">'
              f'<span data-health-output>{health_text}</span> '
              '<a href="https://github.com/nctuwanglin/twse-disposition/actions/workflows/update.yml" '
              'target="_blank" rel="noopener">更新執行紀錄</a></div>')
    html = html.replace('<!-- AUTO:CONTEXT_END -->', health + '\n<!-- AUTO:CONTEXT_END -->')
    if 'src="assets/health.js"' not in html:
        html = html.replace('</head>', '<script src="assets/health.js" defer></script>\n</head>')
    html = artifact_bundle.stamp_html(html, html_contract)
    HTML_PATH.write_text(html, encoding="utf-8")
    print(f"  ✓ 寫入 {HTML_PATH}")

    # 結構化輸出：dispo.json（供績效儀表板等下游讀取）+ 每日歷史快照
    # active 傳「全部處置紀錄」而非 all_active（後者按 code 去重，會丟失重疊
    # 處置中較新的那筆，如二次處置升級）；active_records 已於前面計算
    upcoming_stocks = [s for g in upcoming_groups.values() for s in g["stocks"]]
    released_stocks = [s for g in released_groups.values() for s in g["stocks"]]
    if not live:
        # 離線重繪不得改寫快照與狀態檔（那是 live 抓取的產物），但仍要更新
        # manifest —— 頁面已經重繪過了，部署驗證要比對的是新頁面的雜湊。
        write_build_manifest(today, mode="render-only", announcement_asof=ann_asof)
        print("離線重繪完成（未寫入快照與狀態檔）")
        return
    snap = build_snapshot(
        today, bundle["taiex"], active_records, upcoming_stocks,
        notetrans_twse, notetrans_tpex, nt_thresholds, stock_quotes,
        counts={"active": total_active, "twse": twse_count, "tpex": tpex_count,
                "second": second_count,
                "notetrans": len(notetrans_twse) + len(notetrans_tpex)},
        released_stocks=released_stocks, prev_trading=prev_trading,
        announcement_asof=ann_asof,
    )
    snap["release_stats"] = perf_summary
    snap["trading_days"] = [d.isoformat() for d in (bundle["trading_days"] or [])]
    snap["comparison_baseline"] = baseline
    write_snapshot(snap)

    # 記錄本次檔數：驟降比對 + 下次的昨日對比基準（隨 commit 入庫）
    # 注意：這個檔案必須保持決定性——不可寫入任何執行時間戳，否則每班都會
    # 產生 diff，R01 的「內容沒變就不 commit」會退化成每天兩個空 commit。
    LAST_COUNTS_PATH.write_text(json.dumps({
        "date": today.isoformat(),
        "quote_date": today.isoformat(),
        "announcement_asof": ann_asof.isoformat() if ann_asof else None,
        "total_active": total_active,
        "twse": twse_count,
        "tpex": tpex_count,
        "second": second_count,
        "notetrans": len(notetrans_twse) + len(notetrans_tpex),
        "prev_day": baseline,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # manifest 必須最後寫：它記錄 index.html 與 dispo.json 的雜湊
    write_build_manifest(today, mode="live", announcement_asof=ann_asof)
    print("更新完成！")


def main(argv=None, *, _locked=False):
    args = _parse_args(list(argv if argv is not None else sys.argv))
    if not _locked:
        with artifact_bundle.locked(REPO_ROOT):
            return main(argv, _locked=True)
    if args['render_only'] and (REPO_ROOT / artifact_bundle.JOURNAL).exists():
        raise RuntimeError('正式產物有待復原交易；離線預覽不會修改正式檔案，請先執行正式復原')
    if not args['render_only']:
        artifact_bundle.recover(REPO_ROOT)
        SOURCE_STATUS.clear()
    bundle = (bundle_from_snapshot(args["snapshot"]) if args["render_only"]
              else gather_live())
    render_and_publish(bundle, allow_drop=args["allow_drop"], _locked=True)


if __name__ == "__main__":
    main()
