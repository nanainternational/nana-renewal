# -*- coding: utf-8 -*-
"""나나 웹 통합수집기 - 중앙 Windows 실행 에이전트.

기존 nana_unified_collector_v1.4.2.py 파일을 수정하지 않고 사용합니다.
Windows 로그인 데스크톱에서 실행해야 합니다 (Tk / Chrome 사용).
관리자 화면에서 발급한 일회용 연결 코드로 등록합니다. 별도 Render 비밀키 설정은 필요하지 않습니다.
기존 환경변수 COLLECTOR_API_BASE, COLLECTOR_WORKER_TOKEN, NANA_COLLECTOR_FILE도 지원합니다.
"""

import importlib.util
import logging
from logging.handlers import RotatingFileHandler
import json
import os
import queue
import re
import socket
import sys
import threading
import time
import webbrowser
from types import SimpleNamespace
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

VERSION = "0.5.5"
BASE_URL = os.environ.get("COLLECTOR_API_BASE", "https://nanainter.com").rstrip("/")
CONFIG_PATH = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".config"))) / "NanaCollector" / "agent.json"


def read_config():
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return {}


def save_config(**values):
    data = read_config()
    data.update(values)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        CONFIG_PATH.chmod(0o600)
    except OSError:
        pass


STORED_CONFIG = read_config()
TOKEN = os.environ.get("COLLECTOR_WORKER_TOKEN", "") or STORED_CONFIG.get("token", "")
COLLECTOR_FILE = Path(os.environ.get(
    "NANA_COLLECTOR_FILE",
    STORED_CONFIG.get("collector_file", str(Path(__file__).with_name("nana_unified_collector_v1.4.2.py"))),
)).expanduser().resolve()
WORKER_ID = re.sub(r"[^A-Za-z0-9_.-]", "-", socket.gethostname())[:64] or "nana-collector"
POLL_SECONDS = 4
PLATFORM_METHODS = {
    "ably": "start",
    "4910": "start",
    "zigzag": "start_scraping_auto",
    "domeggook": "start",
}
FAILURE_WORDS = ("오류", "실패", "차단", "접근 제한", "❌", "error")
UPLOAD_LOCK = threading.RLock()

# ABLY top-ten cycle is deliberately embedded: the admin downloads this agent as one file.
ABLY_CYCLE_PATH = CONFIG_PATH.with_name("ably_top10_cycle.json")
ABLY_RANK_URL = "https://mobile.a-bly.com/search/search-helper?show_keyboard=true"
ABLY_KEYWORD_URLS = 3000  # URL target per keyword; parse and upload before switching.
ABLY_STALL_SECONDS = 360
ABLY_CHROME_CHILD_MB = 1600
ABLY_CHROME_TOTAL_MB = 4096


def ably_has_unfinished_cycle(data, today=None):
    """Resume only today's incomplete ranking snapshot (Korea local date)."""
    keywords = data.get("keywords")
    index = data.get("next_index")
    return (data.get("date") == (today or ably_today()) and
            data.get("mode") == "manual" and
            isinstance(keywords, list) and len(keywords) == 10 and
            all(isinstance(k, str) and 0 < len(k) <= 70 for k in keywords) and
            type(index) is int and 0 <= index < 10)


def install_ably_url_filter(collector):
    """Allow new Chrome sessions to rediscover old pages without parsing saved goods again."""
    if not hasattr(collector, "_ably_original_readers"):
        original = (collector._read_hook_urls, collector._read_cdp_goods_urls)
        collector._ably_original_readers = original

        def filtered_hook():
            return set(original[0]()) - getattr(collector, "_ably_skip_urls", set())

        def filtered_cdp():
            return set(original[1]()) - getattr(collector, "_ably_skip_urls", set())

        collector._read_hook_urls = filtered_hook
        collector._read_cdp_goods_urls = filtered_cdp
    collector._ably_skip_urls = set()


def ably_memory_pressure(collector):
    """Inspect the collector Chrome processes as well as system RAM, without killing PCs."""
    try:
        import psutil
        ram = psutil.virtual_memory()
        if ram.percent >= 85 or ram.available <= 2 * 1024**3:
            return f"PC 메모리 경고: {ram.percent:.0f}% / 여유 {ram.available / 1024**3:.1f}GB"
        processes = {}
        for name in ("list_driver", "guide_driver"):
            driver = getattr(collector, name, None)
            if not driver:
                continue
            service_process = getattr(getattr(driver, "service", None), "process", None)
            pids = (getattr(driver, "browser_pid", None), getattr(service_process, "pid", None))
            for pid in pids:
                if not pid:
                    continue
                try:
                    parent = psutil.Process(pid)
                    for process in [parent, *parent.children(recursive=True)]:
                        processes[process.pid] = process
                except psutil.Error:
                    continue
        usages = []
        for process in processes.values():
            try:
                usages.append(process.memory_info().rss / 1024**2)
            except psutil.Error:
                continue
        if usages and (max(usages) >= ABLY_CHROME_CHILD_MB or sum(usages) >= ABLY_CHROME_TOTAL_MB):
            return f"Chrome 메모리 한계 근접: 최대 {max(usages):.0f}MB / 합계 {sum(usages):.0f}MB"
    except (ImportError, OSError, ValueError):
        return None
    return None


def ably_today():
    from datetime import timezone, timedelta
    return datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d")

def write_ably_cycle(data):
    ABLY_CYCLE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = ABLY_CYCLE_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(ABLY_CYCLE_PATH)

def read_ably_cycle():
    try:
        data = json.loads(ABLY_CYCLE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}

def parse_ably_rankings(text):
    """Only accept an explicitly labelled top-ten list, not arbitrary search suggestions."""
    import unicodedata
    lines = [unicodedata.normalize("NFKC", part).strip() for part in text.splitlines()]
    lines = [line for line in lines if line]
    anchor = next((i for i, line in enumerate(lines) if "인기 검색어" in line or
                   "인기검색어" in line or "실시간 검색어" in line), None)
    if anchor is None:
        raise RuntimeError("에이블리 인기 검색어 영역을 찾지 못했습니다.")
    section = lines[anchor + 1:anchor + 55]
    found = {}
    for i, line in enumerate(section):
        match = re.match(r"^(10|[1-9])\s*[.위]?\s+(.{1,70})$", line)
        if match:
            rank, keyword = int(match.group(1)), match.group(2).strip()
        elif re.fullmatch(r"(?:10|[1-9])위?", line) and i + 1 < len(section):
            rank, keyword = int(line.rstrip("위")), section[i + 1].strip()
        else:
            continue
        keyword = re.sub(r"\s+(?:NEW|HOT|상승|하락|유지)\s*$", "", keyword, flags=re.I).strip()
        if re.fullmatch(r"[가-힣A-Za-z0-9][가-힣A-Za-z0-9\s+&/()._-]{0,69}", keyword):
            found.setdefault(rank, keyword)
        if len(found) == 10:
            break
    if sorted(found) != list(range(1, 11)) or len(set(found.values())) != 10:
        raise RuntimeError("인기 검색어 1~10위를 검증하지 못했습니다. 임의 키워드로 실행하지 않습니다.")
    return [found[i] for i in range(1, 11)]

def get_ably_top10(headless=True):
    """Read the public search-helper with a disposable Chrome session, without bypassing restrictions."""
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    options = Options()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1100,1300")
    driver = webdriver.Chrome(options=options)
    try:
        driver.set_page_load_timeout(35)
        driver.get(ABLY_RANK_URL)
        deadline = time.monotonic() + 25
        last_error = None
        while time.monotonic() < deadline:
            try:
                content = driver.execute_script("return document.body ? document.body.innerText : ''") or ""
                return parse_ably_rankings(content)
            except RuntimeError as exc:
                last_error = exc
                time.sleep(1)
        raise RuntimeError(str(last_error or "인기검색어를 읽지 못했습니다."))
    finally:
        driver.quit()

def ably_keyword_url(keyword):
    from urllib.parse import urlencode
    return "https://mobile.a-bly.com/search/search-result?" + urlencode({"query": keyword, "search_type": "POPULAR"})



def apply_settings(app, platform, settings):
    """Only write known widgets on Tk's main thread; never execute remote code."""
    if not isinstance(settings, dict):
        raise ValueError("웹에서 URL과 수집 설정을 저장한 후 다시 실행하세요.")
    url = settings.get("url", "")
    keyword = settings.get("keyword", "")
    hosts = {"ably": "a-bly.com", "4910": "4910.kr", "zigzag": "zigzag.kr", "domeggook": "domeggook.com"}
    if not isinstance(url, str) or not isinstance(keyword, str) or len(url) > 2000 or len(keyword) > 500:
        raise ValueError("올바르지 않은 URL/검색어입니다.")
    if url:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443)
                or not (host == hosts[platform] or host.endswith("." + hosts[platform]))):
            raise ValueError("해당 플랫폼의 HTTPS URL만 사용할 수 있습니다.")
    if platform in ("ably", "zigzag") and not url:
        raise ValueError("수집 URL을 입력하세요.")
    if platform == "domeggook" and (not keyword.strip() or url):
        raise ValueError("도매꾹은 검색어를 입력하세요.")
    for key, maximum in (("limit", 10000), ("emptyRounds", 100)):
        if type(settings.get(key)) is not int or not 1 <= settings[key] <= maximum:
            raise ValueError("수집 수량/횟수는 범위 내 양의 정수여야 합니다.")
    for key in ("headless", "autoCategory", "thumbnails"):
        if type(settings.get(key)) is not bool:
            raise ValueError("올바르지 않은 실행 옵션입니다.")
    if platform == "4910" and not url and not keyword and not settings["autoCategory"]:
        raise ValueError("4910 URL, 검색어 또는 카테고리 자동 순회를 설정하세요.")
    collector = app.collectors[platform]
    def entry(name, value):
        widget = getattr(collector, name)
        widget.delete(0, "end")
        widget.insert(0, str(value))
    if platform == "ably":
        entry("kw_entry", url)
        entry("count_entry", settings["limit"])
    elif platform == "4910":
        entry("url_entry", url)
        entry("kw_entry", keyword)
        entry("count_entry", settings["limit"])
        entry("empty_rounds_entry", settings["emptyRounds"])
        collector.auto_category_mode.set(settings["autoCategory"])
    elif platform == "zigzag":
        entry("site_url_input", url)
        entry("repeat_entry", settings["limit"])
        collector.collect_thumbnails.set(settings["thumbnails"])
    else:
        entry("keyword_entry", keyword)
        entry("page_entry", settings["limit"])
    getattr(collector, "secret_mode" if platform == "domeggook" else "headless_mode").set(settings["headless"])
    namespace = app.namespaces[platform]
    # Restore original defaults on every job, so a previous job's sheet cannot leak.
    if "_web_sheet_defaults" not in namespace:
        namespace["_web_sheet_defaults"] = {key: namespace[key] for key in
            ("SPREADSHEET_ID", "WORKSHEET_NAME", "WORKSHEET_NAME_4910") if key in namespace}
    namespace.update(namespace["_web_sheet_defaults"])
    sheet = settings.get("spreadsheetId", "")
    worksheet = settings.get("worksheet", "")
    if not isinstance(sheet, str) or (sheet and not re.fullmatch(r"[A-Za-z0-9_-]{20,200}", sheet)):
        raise ValueError("Google 시트 ID가 올바르지 않습니다.")
    if not isinstance(worksheet, str) or len(worksheet) > 100:
        raise ValueError("시트 탭 이름이 올바르지 않습니다.")
    if sheet:
        namespace["SPREADSHEET_ID"] = sheet
    if worksheet:
        namespace["WORKSHEET_NAME_4910" if platform == "4910" else "WORKSHEET_NAME"] = worksheet


def request(method, path, payload=None):
    response = requests.request(
        method,
        BASE_URL + path,
        json=payload if method != "GET" else None,
        headers={"x-collector-worker-token": TOKEN},
        timeout=15,
    )
    response.raise_for_status()
    return response.json()



def patch_legacy_sheet_exports(module):
    """Run all four legacy collectors without writing XLSX/temporary pictures to Desktop.

    Replace only final exporter methods in the embedded scripts, before GUI creation.
    Reject a changed/incompatible legacy source instead of silently leaving file writes.
    """
    def replace_method(source, start, end, replacement, old_write):
        if source.count(start) != 1 or (end and source.count(end) != 1):
            raise RuntimeError("통합수집기 저장 함수 구조 변경 · 바탕화면 저장 방지 패치 적용 불가")
        begin = source.index(start)
        finish = source.index(end, begin + len(start)) if end else len(source)
        if old_write not in source[begin:finish]:
            raise RuntimeError("기존 수집기의 엑셀 저장 함수를 확인하지 못했습니다.")
        return source[:begin] + replacement + source[finish:]

    ably_export = '''
    def export_excel(self, auto=False):
        if not self.parsed_rows:
            return
        df = pd.DataFrame(self.parsed_rows)
        if "URL" in df.columns:
            df = df.drop_duplicates(subset=["URL"], keep="first")
        columns = ["상호", "대표자명", "전화번호", "이메일", "주소",
                   "사업자등록번호", "통신판매업신고번호"]
        for column in columns:
            if column not in df.columns:
                df[column] = ""
        df = df[columns]
        try:
            upload_dataframe_to_gsheet(df)
            if not auto:
                messagebox.showinfo("완료", f"구글시트 저장 요청 {len(df)}건")
        except Exception as exc:
            print(f"에이블리 구글시트 저장 실패: {exc}")
            if not auto:
                messagebox.showerror("오류", f"구글시트 저장 실패: {exc}")

'''
    market_export = '''
    def export_excel(self, auto=False):
        if not self.parsed_rows:
            return
        df = pd.DataFrame(self.parsed_rows)
        if "market_sno" in df.columns:
            has_market = df["market_sno"].astype(str).str.strip() != ""
            a = df[has_market].drop_duplicates(subset=["market_sno"], keep="first")
            b = df[~has_market]
            if "URL" in b.columns:
                b = b.drop_duplicates(subset=["URL"], keep="first")
            df = pd.concat([a, b], ignore_index=True)
        elif "URL" in df.columns:
            df = df.drop_duplicates(subset=["URL"], keep="first")
        try:
            added, skipped, indexed = upload_dataframe_to_gsheet_4910(df)
            self.auto_saved = True
            print(f"[4910 저장 요약] 신규 {added}건 / 중복 {skipped}건 / 인덱스 {indexed}개")
            if not auto:
                messagebox.showinfo("완료", f"구글시트 신규 {added}건, 중복 {skipped}건")
        except Exception as exc:
            print(f"4910 구글시트 저장 실패: {exc}")
            if not auto:
                messagebox.showerror("오류", f"구글시트 저장 실패: {exc}")

'''
    zigzag_export = '''
    def save_to_excel(self):
        if not self.results:
            self.status_label.configure(text="[INFO] 저장할 데이터가 없습니다.")
            return
        data_snapshot = list(self.results)
        added = upload_to_gsheet(data_snapshot, self.log)
        self.status_label.configure(text=f"[INFO] 구글시트 신규 {added}건")
        self.log(f"[SAVE] 구글시트 저장 요청 완료 · 신규 {added}건")

'''
    domeggook_export = '''
    def save_to_excel(self, keyword=None):
        if not self.results:
            self.status_label.configure(text="❌ 저장할 데이터가 없습니다.")
            return
        keyword_str = keyword.replace(" ", "_") if keyword else "결과"
        source = f"domeggook_{keyword_str}_{datetime.now():%Y%m%d_%H%M%S}"
        df = pd.DataFrame(self.results)
        try:
            added, skipped = upload_to_gsheet(df, source)
            self.status_label.configure(text=f"✅ 구글시트 신규 {added}건 / 중복 {skipped}건")
            self.result_text.insert("end", f"✅ '{keyword_str}' 시트 {added}건 추가 · 중복 {skipped}건\n")
            self.result_text.see("end")
        except Exception as exc:
            self.status_label.configure(text="⚠️ 구글시트 업로드 실패 · 복구 파일 확인")
            self.result_text.insert("end", f"⚠️ 구글시트 업로드 실패: {exc}\n")
            self.result_text.see("end")
'''
    # Escaped newlines in the embedded legacy source must remain escaped Python
    # literals, not literal linebreaks inside a quoted string.
    domeggook_export = domeggook_export.replace('건\n")', '건\\n")').replace('{exc}\n")', '{exc}\\n")')

    configs = (
        ("ABLY_SOURCE", "    def export_excel(self, auto=False):",
         "    def on_close(self):", ably_export, ".to_excel("),
        ("KR4910_SOURCE", "    def export_excel(self, auto=False):",
         "    def on_close(self):", market_export, ".to_excel("),
        ("ZIGZAG_SOURCE", "    def save_to_excel(self):",
         "\n# ===== run =====", zigzag_export, "wb.save("),
        ("DOMEGGOOK_SOURCE", "    def save_to_excel(self, keyword=None):",
         None, domeggook_export, ".to_excel("),
    )
    for name, start, end, replacement, old_write in configs:
        source = getattr(module, name)
        updated = replace_method(source, start, end, replacement, old_write)
        # A future standalone export must not accidentally bypass web-only policy.
        if ".to_excel(" in updated or "wb.save(" in updated:
            raise RuntimeError(name + ": 다른 바탕화면 엑셀 저장 코드가 남아 있습니다.")
        compile(updated, "<sheet-only-" + name + ">", "exec")
        setattr(module, name, updated)


def stage_sheet_backup(platform, data, source_file=None):
    """Stage a recoverable snapshot inside local app data until Sheet succeeds."""
    import secrets
    if hasattr(data, "to_dict"):
        rows = data.fillna("").to_dict("records")
    else:
        rows = list(data)
    directory = CONFIG_PATH.parent / "pending_uploads"
    directory.mkdir(parents=True, exist_ok=True)
    filename = f"{platform}_{datetime.now():%Y%m%d_%H%M%S_%f}_{secrets.token_hex(4)}.json"
    path = directory / filename
    temp = path.with_suffix(".tmp")
    payload = {"platform": platform, "created_at": datetime.now().isoformat(),
               "source_file": source_file, "rows": rows}
    temp.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
    temp.replace(path)
    return path


def preserve_failed_upload(path):
    if not path:
        return None
    directory = CONFIG_PATH.parent / "failed_uploads"
    directory.mkdir(parents=True, exist_ok=True)
    backup = directory / path.name
    path.replace(backup)
    return backup


def recover_abandoned_uploads():
    """Previous process crashes leave pending JSON; retain it as failed, never discard."""
    directory = CONFIG_PATH.parent / "pending_uploads"
    if directory.is_dir():
        for pending in directory.glob("*.json"):
            try:
                preserve_failed_upload(pending)
            except OSError as exc:
                print("[이전 업로드 복구 보존 실패]", str(pending), str(exc)[:160], flush=True)


def clear_pending_upload(path):
    if path:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            print("[임시 데이터 정리 실패]", str(path), str(exc)[:150], flush=True)


def load_app():
    global COLLECTOR_FILE
    if not COLLECTOR_FILE.is_file():
        from tkinter import Tk, filedialog
        root = Tk()
        root.withdraw()
        try:
            chosen = filedialog.askopenfilename(
                title="기존 나나 통합수집기 Python 파일 선택",
                filetypes=[("Python 파일", "*.py")],
            )
        finally:
            root.destroy()
        if not chosen:
            raise RuntimeError("수집기 파일을 선택해야 합니다.")
        COLLECTOR_FILE = Path(chosen).resolve()
        save_config(collector_file=str(COLLECTOR_FILE))
    spec = importlib.util.spec_from_file_location("nana_central_collector", COLLECTOR_FILE)
    if spec is None or spec.loader is None:
        raise RuntimeError("통합수집기 모듈을 읽지 못했습니다.")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    patch_legacy_sheet_exports(module)
    return module.UnifiedCollectorApp()


def contact_keys(row):
    """Empty contacts are not duplicate keys. Keep distinct sellers without contacts."""
    def clean(value):
        text = str(value or "").strip()
        return "" if text.lower() in ("", "없음", "none", "nan", "null") else text
    keys = set()
    for column, kind in (("전화번호", "phone"), ("문의번호", "phone"),
                         ("이메일", "email"), ("사업자등록번호", "business"), ("URL", "url")):
        value = clean(row.get(column))
        if kind in ("phone", "business"):
            value = re.sub(r"\D", "", value)
        elif kind == "email":
            value = value.lower()
        elif kind == "url":
            value = value.split("?")[0].rstrip("/")
        if value:
            keys.add((kind, value))
    if not keys:
        fallback = tuple(clean(row.get(c)) for c in ("상호", "대표자명", "주소"))
        if any(fallback):
            keys.add(("seller", fallback))
    return keys


def append_unique_ably(namespace, dataframe, phase):
    """Filter before append; never delete existing rows or collapse blank phone/email cells."""
    import gspread
    rows = dataframe.fillna("").to_dict("records")
    phase("connecting", "파싱 완료 · Google 시트 연결 중", 88)
    sheet = namespace["get_gspread_client"]().open_by_key(namespace["SPREADSHEET_ID"])
    columns = list(namespace["GS_COLUMNS"])
    try:
        worksheet = sheet.worksheet(namespace["WORKSHEET_NAME"])
    except gspread.WorksheetNotFound:
        worksheet = sheet.add_worksheet(title=namespace["WORKSHEET_NAME"], rows="1000", cols=str(len(columns)))
    values = worksheet.get_all_values()
    if not values:
        worksheet.append_row(columns, value_input_option="RAW")
        values = [columns]
    header = list(values[0])
    if any(column not in header for column in columns if column not in ("수집날짜", "수집시간")):
        raise ValueError("Google 시트 열 이름이 수집기 설정과 다릅니다.")
    for column in ("수집날짜", "수집시간"):
        if column not in header:
            header.append(column)
            worksheet.update_cell(1, len(header), column)
    phase("deduplicating", "시트 기존 데이터와 전화번호·이메일·사업자번호 중복 확인 중", 92)
    seen = set()
    for row in values[1:]:
        seen.update(contact_keys(dict(zip(header, row))))
    added_rows = []
    now = datetime.now()
    for row in rows:
        keys = contact_keys(row)
        if keys and seen.intersection(keys):
            continue
        seen.update(keys)
        row.update({"수집날짜": now.strftime("%Y-%m-%d"), "수집시간": now.strftime("%H:%M:%S")})
        added_rows.append([str(row.get(column, "") or "") for column in header])
    added, skipped = len(added_rows), len(rows) - len(added_rows)
    if added_rows:
        # Sheets API append_rows() may detect an incomplete logical table and overwrite
        # older rows. Use the actual last nonempty row, then verify the saved values.
        first_row = len(values) + 1
        end_row = first_row + added - 1
        end_cell = gspread.utils.rowcol_to_a1(end_row, len(header))
        target_range = f"A{first_row}:{end_cell}"
        phase("uploading", f"중복 {skipped}건 제외 · 신규 {added}건 Google 시트 {first_row}~{end_row}행 저장 중", 96)
        if end_row > worksheet.row_count:
            worksheet.add_rows(end_row - worksheet.row_count)
        worksheet.update(range_name=target_range, values=added_rows, value_input_option="RAW")
        saved_rows = worksheet.get(target_range)
        if saved_rows != added_rows:
            raise RuntimeError(f"Google 시트 저장 검증 실패: {target_range}")
    return added, skipped


class UploadState:
    def __init__(self, report):
        self.report = report
        self.lock = threading.RLock()
        self.reset()

    def reset(self):
        with self.lock:
            self.phase = "collecting"
            self.message = ""
            self.error = ""
            self.added = self.skipped = self.uploads = 0
            self.uploading = False

    def set_phase(self, phase, message, progress):
        with self.lock:
            changed = (phase, message) != (self.phase, self.message)
            self.phase, self.message = phase, message
        if changed:
            self.report("running", message, progress=progress)

    def fail(self, message):
        with self.lock:
            if not self.error:
                self.error = message
        self.set_phase("upload_failed", message + " · 실패 데이터 복구파일을 확인하세요.", 90)

    def summary(self):
        with self.lock:
            return f"Google 시트 업로드 완료 · 신규 {self.added}건 / 중복 제외 {self.skipped}건"


def install_upload_tracking(app, state):
    """Adapt legacy engines without editing originals, including errors they otherwise swallow."""
    for platform, namespace in app.namespaces.items():
        original_print = namespace.get("print", print)
        def tracked_print(*args, _original=original_print, _platform=platform, **kwargs):
            text = " ".join(str(arg) for arg in args)
            _original(*args, **kwargs)
            if _platform == "ably" and "URL 수집 스레드 종료." in text:
                # Legacy run_dual() has finished using the list browser at this point,
                # and is about to wait for its parser queue. Release ONLY the list Chrome.
                collector = app.collectors["ably"]
                state.set_phase("closing_list", "URL 수집 완료 · 목록 Chrome 종료 중 · 파싱 브라우저 유지", 65)
                driver = getattr(collector, "list_driver", None)
                if driver:
                    try:
                        driver.quit()
                        collector.list_driver = None
                    except Exception as exc:
                        print("[에이블리 목록 Chrome 종료 오류]", str(exc)[:180], flush=True)
                remaining = getattr(getattr(collector, "queue", None), "unfinished_tasks", 0)
                state.set_phase("parsing", f"목록 수집 종료 · 상세 파싱 브라우저 유지 · 대기열 {remaining}건", 70)
            if state.uploading and any(word in text for word in ("업로드 실패", "APIError", "중복 제거 중 오류")):
                state.fail("Google 시트 업로드 실패 · 계정 권한 또는 연결을 확인하세요")
        namespace["print"] = tracked_print

        original_flow = namespace.get("InstalledAppFlow")
        if original_flow:
            class BoundedFlow:
                @staticmethod
                def from_client_secrets_file(*args, _flow=original_flow, **kwargs):
                    flow = _flow.from_client_secrets_file(*args, **kwargs)
                    original_run = flow.run_local_server
                    def run_local_server(*args, **kwargs):
                        state.set_phase("auth_required", "Google 인증 대기 · PC 브라우저에서 로그인·허용하세요 (최대 3분)", 88)
                        kwargs.update(timeout_seconds=180, authorization_prompt_message="")
                        try:
                            credentials = original_run(*args, **kwargs)
                        except Exception:
                            state.fail("Google 인증 실패 또는 시간 초과 · PC에서 인증한 뒤 다시 실행하세요")
                            raise
                        state.set_phase("connecting", "Google 인증 완료 · 시트 연결 중", 89)
                        return credentials
                    flow.run_local_server = run_local_server
                    return flow
            namespace["InstalledAppFlow"] = BoundedFlow

        original_client = namespace.get("get_gspread_client")
        if original_client:
            def client(*args, _original=original_client, **kwargs):
                # Legacy engines share token.pickle. Do not refresh/write it concurrently.
                with UPLOAD_LOCK:
                    result = _original(*args, **kwargs)
                result.http_client.set_timeout((10, 30))
                if state.uploading:
                    state.set_phase("uploading", "Google 인증 확인 완료 · 중복 확인과 시트 업로드 중", 91)
                else:
                    state.set_phase("collecting", "Google 인증 확인 완료 · 수집 중", 10)
                return result
            namespace["get_gspread_client"] = client

        name = {"ably": "upload_dataframe_to_gsheet", "4910": "upload_dataframe_to_gsheet_4910",
                "zigzag": "upload_to_gsheet", "domeggook": "upload_to_gsheet"}[platform]
        original_upload = namespace[name]
        def upload(data, *args, _original=original_upload, _platform=platform, _namespace=namespace, **kwargs):
            pending = None
            state.uploading = True
            state.set_phase("saving", "파싱 완료 · 중복 정리와 Google 시트 업로드 준비", 87)
            try:
                if _platform in ("ably", "4910"):
                    # ABLY normally drains the parser queue before exporting.
                    # Never close the active guide browser for an unfinished queue.
                    collector = app.collectors[_platform]
                    if _platform == "ably":
                        pending = getattr(getattr(collector, "queue", None), "unfinished_tasks", 0)
                        stopped = bool(getattr(getattr(collector, "stop_evt", None), "is_set", lambda: False)())
                        if pending and not stopped:
                            raise RuntimeError(f"파싱 대기열 {pending}건 미완료 · 시트 저장 및 파싱 브라우저 종료 차단")
                    pending = stage_sheet_backup(_platform, data, args[0] if _platform == "domeggook" and args else None)
                    collector._shutdown_browsers()
                else:
                    pending = stage_sheet_backup(_platform, data, args[0] if _platform == "domeggook" and args else None)
                if _platform == "ably":
                    added, skipped = append_unique_ably(_namespace, data, state.set_phase)
                    result = None  # legacy exporter ignores the return value
                else:
                    # Zigzag reports caught failures through its log callback, not print.
                    if _platform == "zigzag":
                        callback = args[0] if args else kwargs.get("log")
                        def log(text):
                            if callback: callback(text)
                            if "업로드 실패" in str(text):
                                state.fail("Google 시트 업로드 실패 · 계정 권한 또는 연결을 확인하세요")
                        args, kwargs = (log,), {}
                    state.set_phase("uploading", "시트 기존 데이터와 중복 확인 · Google 시트 업로드 중", 92)
                    result = _original(data, *args, **kwargs)
                    if _platform in ("4910", "domeggook"):
                        added, skipped = result[:2]
                    else:
                        added, skipped = int(result), max(0, len(data) - int(result))
                if state.error:
                    raise RuntimeError(state.error)
                state.added += added
                state.skipped += skipped
                state.uploads += 1
                state.set_phase("uploaded", state.summary(), 98)
                clear_pending_upload(pending)
                return result
            except Exception as exc:
                try:
                    backup = preserve_failed_upload(pending)
                    message = ("Google 시트 저장 실패 · 복구 파일: " + str(backup)) if backup else (
                        "Google 시트 업로드 전 오류 · " + str(exc)[:160])
                except Exception as backup_exc:
                    message = "구글시트 실패 · 복구파일 저장 실패: " + str(backup_exc)[:160]
                state.fail(message)
                state.set_phase("upload_failed", message, 90)
                raise
            finally:
                state.uploading = False
        def serialized_upload(*args, _upload=upload, **kwargs):
            # Collect independently, but serialize read/deduplicate/append across engines.
            if not UPLOAD_LOCK.acquire(blocking=False):
                state.set_phase("waiting_to_save", "다른 플랫폼의 시트 저장 완료를 기다리는 중 · 수집 결과 보존", 86)
                UPLOAD_LOCK.acquire()
            try:
                return _upload(*args, **kwargs)
            finally:
                UPLOAD_LOCK.release()
        namespace[name] = serialized_upload


class PlatformRunner:
    def __init__(self, app, platform=None):
        self.app = app
        self.incoming = queue.Queue()
        self.outgoing = queue.Queue()
        self.lock = threading.Lock()
        self.active = None
        self.claimed = False
        self.stop_requested = False
        self.seen_alive = False
        self.started_at = 0.0
        self.last_message = ""
        self.last_reported_at = 0.0
        self.running = True
        self.closing = False
        self.connection_status = "연결 확인 중"
        self.tray = None
        self.upload_state = UploadState(self.send_report)
        self.ably_cycle = None
        self.ably_total_added = 0
        self.ably_total_skipped = 0
        self.ably_auto_stop_reason = None
        self.ably_engine_message = ""
        self.ably_last_change = 0.0
        self.ably_last_memory_check = 0.0
        tracked = app if platform is None else SimpleNamespace(
            namespaces={platform: app.namespaces[platform]} if platform in app.namespaces else {},
            collectors=app.collectors)
        install_upload_tracking(tracked, self.upload_state)

    def snapshot(self):
        with self.lock:
            return dict(self.active) if self.active else None

    def send_report(self, status, message, progress=None, terminal=False):
        job = self.snapshot()
        if not job:
            return
        self.outgoing.put({
            "path": "/api/internal/collector/jobs/" + job["id"] + "/report",
            "payload": {
                "worker_id": WORKER_ID,
                "status": status,
                "message": str(message)[:900],
                "progress": progress,
            },
            "terminal": terminal,
            "platform": job["platform"],
        })

    def finish(self, status, message):
        self.send_report(
            status, message, progress=100 if status == "completed" or
            (status == "cancelled" and self.upload_state.uploads) else None, terminal=True
        )
        with self.lock:
            self.active = None
        self.stop_requested = False
        self.seen_alive = False
        self.ably_cycle = None
        self.last_message = ""
        self.last_reported_at = 0.0

    def current_thread(self):
        job = self.snapshot()
        if not job:
            return None
        obj = self.app.collectors.get(job["platform"])
        if obj is None:
            return None
        return getattr(obj, "worker", None) or getattr(obj, "worker_thread", None)

    def start_job(self, job):
        platform = str(job.get("platform", ""))
        if platform not in PLATFORM_METHODS:
            # The backend rejects unknown platforms, so this is a defensive check.
            with self.lock:
                self.active = dict(job)
            self.finish("failed", "지원하지 않는 수집기입니다: " + platform)
            return
        with self.lock:
            self.active = dict(job)
        self.stop_requested = False
        self.seen_alive = False
        self.started_at = time.monotonic()
        self.last_message = ""
        self.last_reported_at = 0
        self.upload_state.reset()
        self.ably_auto_stop_reason = None
        try:
            settings = job.get("settings") or {}
            if platform == "ably" and settings.get("ablyTop10"):
                self.ably_total_added = 0
                self.ably_total_skipped = 0
                today = ably_today()
                saved = read_ably_cycle()
                # Same-day restart resumes; a new calendar day fetches today's top ten
                # from rank 1. Keep the old checkpoint if ranking lookup fails.
                if ably_has_unfinished_cycle(saved, today):
                    cycle = saved
                    self.send_report("running", f"오늘의 인기검색어 {saved['next_index']+1}/10위 재개")
                else:
                    keywords = get_ably_top10(headless=settings.get("headless", True))
                    cycle = {"date": today, "mode": "manual", "keywords": keywords,
                             "next_index": 0, "completed": [], "failures": [],
                             "processed_urls": {}, "retry_count": 0,
                             "added_total": 0, "skipped_total": 0}
                    write_ably_cycle(cycle)
                    self.send_report("running", f"{today} 최신 인기검색어 1~10위 조회 완료 · 1위부터 새 수집")
                self.ably_cycle = cycle
                if cycle["next_index"] >= 10:
                    self.finish("completed", "오늘의 인기검색어 1~10위 수집은 이미 완료됐습니다.")
                    return
                self.start_ably_keyword()
                return
            apply_settings(self.app, platform, settings)
            collector = self.app.collectors[platform]
            if platform == "ably" and hasattr(collector, "_ably_skip_urls"):
                collector._ably_skip_urls = set()
            getattr(collector, PLATFORM_METHODS[platform])()
            self.send_report("running", "중앙 수집기에서 " + platform + " 시작 명령 실행")
        except Exception as exc:
            self.finish("failed", "시작 오류: " + str(exc))
            return

    def start_ably_keyword(self):
        cycle = self.ably_cycle
        if not cycle:
            return
        index = cycle["next_index"]
        keyword = cycle["keywords"][index]
        settings = dict(self.snapshot()["settings"])
        settings["url"] = ably_keyword_url(keyword)
        # Restore earlier verified URLs without exceeding the keyword's 3,000-URL target.
        known = cycle.setdefault("processed_urls", {}).get(str(index), [])
        remaining = ABLY_KEYWORD_URLS - len(set(known))
        if remaining <= 0:
            self.complete_ably_rank()
            return
        settings["limit"] = remaining
        collector = self.app.collectors["ably"]
        install_ably_url_filter(collector)
        collector._ably_skip_urls = set(known)
        self.upload_state.reset()
        self.seen_alive = False
        self.started_at = time.monotonic()
        self.ably_last_change = self.started_at
        self.ably_last_memory_check = 0
        self.ably_engine_message = ""
        self.ably_auto_stop_reason = None
        apply_settings(self.app, "ably", settings)
        self.send_report("running", f"에이블리 {index+1}/10위 [{keyword}] · 저장된 URL {len(known)}건 제외 · 남은 URL 목표 {settings['limit']}건",
                         int(index * 100 / 10))
        collector.start()

    def save_ably_partial(self):
        """After a crashed browser, persist parsed results before changing the cursor."""
        if self.upload_state.uploads:
            return True
        rows = list(getattr(self.app.collectors["ably"], "parsed_rows", []) or [])
        if not rows:
            return False
        try:
            import pandas as pd
            with UPLOAD_LOCK:
                namespace = self.app.namespaces["ably"]
                data = pd.DataFrame(rows)
                pending = stage_sheet_backup("ably", data)
                try:
                    added, skipped = append_unique_ably(namespace, data, self.upload_state.set_phase)
                except Exception:
                    backup = preserve_failed_upload(pending)
                    self.send_report("running", "중간 저장 실패 · 복구 파일: " + str(backup))
                    raise
                clear_pending_upload(pending)
            self.upload_state.error = ""
            self.upload_state.added += added
            self.upload_state.skipped += skipped
            self.upload_state.uploads += 1
            self.send_report("running", f"중간 결과 복구 저장 완료 · 신규 {added}건 / 중복 {skipped}건")
            return True
        except Exception as exc:
            self.send_report("running", "메모리 복구 저장 실패: " + str(exc)[:180])
            return False

    def advance_ably_keyword(self, engine_message=""):
        cycle = self.ably_cycle
        if not cycle:
            return
        index = cycle["next_index"]
        collector = self.app.collectors["ably"]
        urls = set(getattr(collector, "urls", set()) or set())
        rows = list(getattr(collector, "parsed_rows", []) or [])
        uploaded = self.save_ably_partial() if rows else bool(self.upload_state.uploads)
        save_error = self.upload_state.error
        engine_failed = any(k in engine_message.lower() for k in
                            ("에러 발생", "시작 실패", "브라우저 시작 오류", "실패 —"))
        previous = set(cycle.setdefault("processed_urls", {}).get(str(index), []))
        previous_count = len(previous)
        # The engine normally waits for its parsing queue before upload and thread exit.
        # If any parsing work remains, acknowledge only the saved, parsed rows.
        parser_pending = getattr(getattr(collector, "queue", None), "unfinished_tasks", 0)
        if uploaded and not save_error and not engine_failed and not self.ably_auto_stop_reason and not self.stop_requested and not parser_pending:
            previous.update(urls)
        elif uploaded and not save_error:
            previous.update(row.get("URL") for row in rows if isinstance(row, dict) and row.get("URL"))
        cycle["processed_urls"][str(index)] = sorted(previous)
        if uploaded and not save_error:
            cycle["added_total"] = cycle.get("added_total", 0) + self.upload_state.added
            cycle["skipped_total"] = cycle.get("skipped_total", 0) + self.upload_state.skipped
        gained = len(previous) - previous_count
        # Only a confirmed cursor write advances the batch, never an unverified upload.
        write_ably_cycle(cycle)
        if self.stop_requested:
            self.finish("cancelled", f"저장 후 중지 · {index+1}/10위 내 URL {len(previous)}건 처리 · 같은 순위부터 재개")
            return
        error = save_error or (engine_message if engine_failed else "")
        if parser_pending and not error:
            error = f"파싱 대기열 미완료 {parser_pending}건 · 같은 순위에서 재개"
        if not uploaded and rows and not error:
            error = "중간 결과 Google 시트 저장 미확인"
        if not uploaded and urls and not rows and not error:
            error = "URL 수집 후 상세정보 0건 · 안전을 위해 재시도"
        if self.ably_auto_stop_reason:
            self.send_report("running", f"브라우저 자동 정리: {self.ably_auto_stop_reason} · 저장된 URL {len(previous)}건 유지")
            error = error or self.ably_auto_stop_reason
        if error:
            # A partial successful batch is progress, not repeated failure.
            cycle["retry_count"] = 0 if gained > 0 and uploaded else int(cycle.get("retry_count", 0)) + 1
            write_ably_cycle(cycle)
            if cycle["retry_count"] >= 2:
                cycle.setdefault("failures", []).append({
                    "rank": index + 1, "keyword": cycle["keywords"][index],
                    "reason": str(error)[:250]})
                self.complete_ably_rank(failed=True)
                return
            self.send_report("running", f"에이블리 {index+1}/10위 복구 재시도 · {str(error)[:160]}")
            return self.restart_ably_keyword()
        # No 200-URL Chrome restart. A successful keyword is fully parsed and uploaded
        # before complete_ably_rank closes/reopens Chrome for the following keyword.
        self.complete_ably_rank()

    def restart_ably_keyword(self):
        try:
            self.start_ably_keyword()
        except Exception as exc:
            cycle = self.ably_cycle
            if not cycle:
                return
            cycle["retry_count"] = int(cycle.get("retry_count", 0)) + 1
            if cycle["retry_count"] >= 2:
                cycle.setdefault("failures", []).append({
                    "rank": cycle["next_index"] + 1,
                    "keyword": cycle["keywords"][cycle["next_index"]],
                    "reason": "브라우저 재시작 실패: " + str(exc)[:170]})
                self.complete_ably_rank(failed=True)
            else:
                write_ably_cycle(cycle)
                self.send_report("running", "브라우저 재시작 오류 · 재시도: " + str(exc)[:150])
                self.restart_ably_keyword()

    def complete_ably_rank(self, failed=False):
        cycle = self.ably_cycle
        if not cycle:
            return
        index = cycle["next_index"]
        if not failed:
            cycle.setdefault("completed", []).append(index + 1)
        cycle["next_index"] = index + 1
        cycle["retry_count"] = 0
        cycle.setdefault("processed_urls", {}).pop(str(index), None)
        write_ably_cycle(cycle)
        self.send_report("running", f"에이블리 인기검색어 {index+1}/10위 {'실패 기록' if failed else '완료'}",
                         (index + 1) * 10)
        if cycle["next_index"] >= 10:
            self.finish("failed" if cycle.get("failures") else "completed",
                        f"1~10위 종료 · 신규 {cycle.get('added_total', 0)}건 / 중복 {cycle.get('skipped_total', 0)}건 / 실패 {len(cycle.get('failures', []))}개")
        else:
            self.restart_ably_keyword()

    def check_ably_resources(self, message):
        if not self.ably_cycle or self.stop_requested or self.ably_auto_stop_reason:
            return
        now = time.monotonic()
        if message != self.ably_engine_message:
            self.ably_engine_message = message
            self.ably_last_change = now
        if now - self.ably_last_memory_check < 10 or self.upload_state.phase != "collecting":
            return
        self.ably_last_memory_check = now
        reason = ably_memory_pressure(self.app.collectors["ably"])
        if not reason and now - self.ably_last_change >= ABLY_STALL_SECONDS:
            reason = f"수집 진행 {ABLY_STALL_SECONDS}초 정체"
        if reason:
            self.ably_auto_stop_reason = reason
            self.send_report("running", reason + " · 중간 결과 저장 후 브라우저 재시작")
            self.app.collectors["ably"].stop()

    def handle_cancel(self):
        if self.stop_requested or not self.snapshot():
            return
        self.stop_requested = True
        job = self.snapshot()
        try:
            self.app.collectors[job["platform"]].stop()
            message = "중지 요청 · 수집된 데이터의 중복 정리와 시트 저장 후 종료합니다."
            if self.upload_state.phase == "auth_required":
                message = self.upload_state.message + " · 중지 요청 접수, 저장 후 종료"
            self.send_report("running", message)
        except Exception as exc:
            self.send_report("running", "중지 호출 실패: " + str(exc))

    def tick(self):
        while True:
            try:
                kind, data = self.incoming.get_nowait()
            except queue.Empty:
                break
            if kind == "start":
                if self.snapshot() is None:
                    self.start_job(data)
            elif kind == "cancel":
                if self.snapshot() and self.snapshot()["id"] == data:
                    self.handle_cancel()
            elif kind == "show":
                self.app.deiconify()
                self.app.lift()
            elif kind == "quit":
                self.closing = True
                self.handle_cancel()

        job = self.snapshot()
        if job:
            current = self.current_thread()
            alive = bool(current and current.is_alive())
            self.seen_alive = self.seen_alive or alive
            try:
                message = self.app._status_text(job["platform"])
            except Exception:
                message = "상태 확인 중"
            engine_message = message
            if self.ably_cycle and alive:
                self.check_ably_resources(engine_message)
            if self.upload_state.phase not in ("collecting", "parsing"):
                message = self.upload_state.message
                self.last_message = message  # pipeline phase changes already queued a report
            elif message != self.last_message and time.monotonic() - self.last_reported_at >= POLL_SECONDS:
                self.last_message = message
                self.last_reported_at = time.monotonic()
                self.send_report("running", message)
            if self.seen_alive and not alive and self.ably_cycle:
                self.advance_ably_keyword(engine_message)
            elif self.seen_alive and not alive:
                if self.upload_state.error:
                    self.finish("failed", self.upload_state.error + " · 로컬 failed_uploads 폴더 확인")
                elif any(term.lower() in engine_message.lower() for term in FAILURE_WORDS):
                    self.finish("failed", "수집기 오류 종료: " + engine_message)
                elif self.upload_state.uploads:
                    self.finish("cancelled" if self.stop_requested else "completed",
                                self.upload_state.summary() + (" · 중지 완료" if self.stop_requested else " · 작업 종료"))
                elif self.result_count(job["platform"]):
                    self.finish("failed", "시트 업로드 성공을 확인하지 못했습니다. 엑셀 결과를 확인하세요.")
                else:
                    self.finish("cancelled" if self.stop_requested else "completed", "수집 결과 0건 · 업로드 없이 종료")
            elif not self.seen_alive and time.monotonic() - self.started_at > 30:
                self.finish("failed", "시작 후 30초 동안 수집 작업 스레드를 확인하지 못했습니다.")

    def result_count(self, platform):
        collector = self.app.collectors[platform]
        return len(getattr(collector, "parsed_rows", None) or getattr(collector, "results", None) or [])

class WebAgent:
    """One Tk thread, one independent runner per platform, shared network/report queue."""
    def __init__(self, app):
        self.app = app
        self.incoming = queue.Queue()
        self.outgoing = queue.Queue()
        self.runners = {p: PlatformRunner(app, p) for p in PLATFORM_METHODS}
        for runner in self.runners.values():
            runner.outgoing = self.outgoing
        self.running = True
        self.closing = False
        self.tray = None
        self.connection_status = "연결 확인 중"
        self.metrics = None
        self.pending_report = None

    def available_platforms(self):
        return [p for p, runner in self.runners.items() if not runner.claimed and not runner.snapshot()]

    def tick(self):
        while True:
            try:
                kind, data = self.incoming.get_nowait()
            except queue.Empty:
                break
            if kind == "start":
                runner = self.runners[data["platform"]]
                if runner.snapshot() is None:
                    runner.start_job(data)
                    if self.closing:
                        runner.handle_cancel()
            elif kind == "cancel":
                for runner in self.runners.values():
                    job = runner.snapshot()
                    if job and job["id"] == data:
                        runner.handle_cancel()
            elif kind == "show":
                self.app.deiconify()
                self.app.lift()
            elif kind == "quit":
                self.closing = True
                for runner in self.runners.values():
                    runner.handle_cancel()
        for runner in self.runners.values():
            runner.tick()
        if self.closing and len(self.available_platforms()) == len(self.runners):
            self.running = False
            if self.tray:
                self.tray.stop()
            self.app.destroy()
            return
        if self.running:
            self.app.after(500, self.tick)

    def sample_metrics(self):
        import psutil
        from datetime import timezone
        psutil.cpu_percent()  # Prime on this same thread; discard the first sample.
        while self.running:
            time.sleep(1)
            try:
                memory = psutil.virtual_memory()
                self.metrics = {
                    "cpu_percent": round(psutil.cpu_percent(), 1),
                    "memory_percent": round(memory.percent, 1),
                    "memory_total_gb": round(memory.total / 1024**3, 2),
                    "memory_used_gb": round((memory.total - memory.available) / 1024**3, 2),
                    "sampled_at": datetime.now(timezone.utc).isoformat(),
                }
            except Exception as exc:
                self.metrics = None
                print("[PC 상태 측정 오류]", type(exc).__name__, flush=True)

    def network_cycle(self):
        # Keep terminal reports reserved until acknowledged. One platform's finish
        # cannot release another platform or overwrite its upload/cancel state.
        while True:
            if self.pending_report is None:
                try:
                    self.pending_report = self.outgoing.get_nowait()
                except queue.Empty:
                    break
            pending = self.pending_report
            request("POST", pending["path"], pending["payload"])
            if pending["terminal"]:
                self.runners[pending["platform"]].claimed = False
            self.pending_report = None
        current = [job for runner in self.runners.values() if (job := runner.snapshot())]
        request("POST", "/api/internal/collector/heartbeat", {
            "worker_id": WORKER_ID, "worker_name": socket.gethostname(),
            "version": VERSION, "web_settings": True,
            "current_job": current[0]["id"] if current else None,
            "max_parallel": len(self.runners), "metrics": self.metrics,
        })
        self.connection_status = "홈페이지 연결됨 · " + str(len(current)) + "개 플랫폼 실행 중"
        for job in current:
            path = "/api/internal/collector/jobs/" + job["id"] + "/status"
            status = request("GET", path + "?worker_id=" + quote(WORKER_ID))["status"]
            if status == "cancel_requested":
                self.incoming.put(("cancel", job["id"]))
        if not self.closing:
            available = self.available_platforms()
            while available:
                data = request("POST", "/api/internal/collector/next", {
                    "worker_id": WORKER_ID, "web_settings": True, "platforms": available,
                })
                job = data.get("job")
                if not job:
                    break
                platform = job["platform"]
                if platform not in available:
                    raise RuntimeError("서버에서 중복 플랫폼 작업을 전달했습니다.")
                self.runners[platform].claimed = True
                self.incoming.put(("start", job))
                available.remove(platform)
    def network_loop(self):
        # The queue item must remain outside a failed cycle so requests can retry.
        while self.running:
            try:
                self.network_cycle()
            except Exception as exc:
                self.connection_status = "연결 끊김 · 재연결 중"
                print("[웹 연결 오류]", type(exc).__name__, str(exc)[:250], flush=True)
            time.sleep(POLL_SECONDS)


    def start(self):
        import pystray
        from PIL import Image, ImageDraw
        image = Image.new("RGB", (64, 64), "#0f766e")
        ImageDraw.Draw(image).text((17, 12), "N", fill="white", font_size=36)
        self.tray = pystray.Icon("NanaCollector", image, "나나 수집기", menu=pystray.Menu(
            pystray.MenuItem(lambda item: self.connection_status, None, enabled=False),
            pystray.MenuItem("홈페이지에서 관리", lambda: webbrowser.open(BASE_URL + "/admin/collector"), default=True),
            pystray.MenuItem("PC 설정 / 로그인 확인", lambda: self.incoming.put(("show", None))),
            pystray.MenuItem("수집 중지 후 종료", lambda: self.incoming.put(("quit", None))),
        ))
        self.app.withdraw()
        self.app.protocol("WM_DELETE_WINDOW", self.app.withdraw)
        self.app.after(0, self.app.withdraw)
        self.tray.run_detached()
        threading.Thread(target=self.sample_metrics, daemon=True, name="nana-pc-metrics").start()
        threading.Thread(target=self.network_loop, daemon=True, name="nana-web-agent").start()
        self.app.after(1000, self.tick)
        self.app.mainloop()
        self.running = False
        self.tray.stop()


def main():
    global TOKEN
    if sys.platform == "win32":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.restype = ctypes.c_void_p
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        global _instance_handle
        _instance_handle = kernel.CreateMutexW(None, False, "Local\\NanaCollector-" + WORKER_ID)
        if not _instance_handle:
            raise OSError(ctypes.get_last_error(), "수집기 실행 잠금을 만들 수 없습니다.")
        if ctypes.get_last_error() == 183:
            raise SystemExit("수집기가 이미 실행 중입니다. 트레이 아이콘을 확인하세요.")
    if not BASE_URL.startswith("https://") and not BASE_URL.startswith("http://127.0.0.1:"):
        raise SystemExit("COLLECTOR_API_BASE는 HTTPS 주소여야 합니다.")
    if len(TOKEN) < 32:
        print("홈페이지 관리자 통합수집기 메뉴에서 '연결 코드 발급'을 누르세요.")
        if sys.stdin is not None and sys.stdin.isatty():
            code = input("연결 코드 입력 (예: A1B2-C3D4-E5F6-7890): ").strip()
        else:
            from tkinter import Tk, simpledialog
            root = Tk(); root.withdraw()
            try:
                code = simpledialog.askstring("나나 수집기 연결", "홈페이지 관리자 통합수집기에서 발급한 연결 코드를 입력하세요.", parent=root)
            finally:
                root.destroy()
            if not code:
                raise SystemExit("연결 코드 입력을 취소했습니다.")
            code = code.strip()
        try:
            response = requests.post(
                BASE_URL + "/api/internal/collector/pair",
                json={"worker_id": WORKER_ID, "worker_name": socket.gethostname(), "code": code},
                timeout=15,
            )
            response.raise_for_status()
            result = response.json()
            TOKEN = result["token"]
            if len(TOKEN) < 32:
                raise ValueError("서버에서 올바른 연결 토큰을 받지 못했습니다.")
            save_config(token=TOKEN, worker_id=WORKER_ID)
            print("홈페이지와 인증 연결을 완료했습니다.")
        except (requests.RequestException, ValueError, KeyError) as exc:
            raise SystemExit("연결 실패. 코드를 다시 발급해 확인하세요: " + str(exc)) from exc
    print("중앙 수집기", VERSION, "연결:", BASE_URL)
    print("통합수집기 경로:", COLLECTOR_FILE)
    print("작업 PC:", WORKER_ID)
    recover_abandoned_uploads()
    app = load_app()
    WebAgent(app).start()


if __name__ == "__main__":
    # pythonw.exe has no console. Keep startup/network errors available locally.
    if sys.stdout is None or sys.stderr is None:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(CONFIG_PATH.with_name("agent.log"), maxBytes=2_000_000, backupCount=2, encoding="utf-8")
        class LogStream:
            def write(self, text):
                if text.strip(): logging.getLogger("collector").info(text.strip())
            def flush(self): pass
        logging.basicConfig(handlers=[handler], level=logging.INFO)
        logging.getLogger("google_auth_oauthlib.flow").setLevel(logging.WARNING)
        sys.stdout = sys.stderr = LogStream()
    try:
        main()
    except Exception:
        import traceback
        traceback.print_exc()
        from tkinter import Tk, messagebox
        root = Tk(); root.withdraw()
        messagebox.showerror("나나 수집기 시작 실패", "수집기를 시작하지 못했습니다. Python 패키지와 통합수집기 경로를 확인하세요.\n로그: " + str(CONFIG_PATH.with_name("agent.log")), parent=root)
        root.destroy()
        raise
