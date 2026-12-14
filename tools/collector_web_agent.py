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

VERSION = "0.5.8"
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

ABLY_RANK_URL = "https://mobile.a-bly.com/search/search-helper?show_keyboard=true"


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

def parse_4910_rankings(text):
    lines = [" ".join(x.split()) for x in text.splitlines() if x.strip()]
    found = {}
    active = False
    for i, line in enumerate(lines):
        if re.fullmatch(r"(?:실시간\s*)?인기\s*검색어", line):
            active = True
            continue
        if not active:
            continue
        if re.search(r"인기\s*브랜드", line):
            break
        if re.fullmatch(r"[1-9]|1\d|20", line) and i+1 < len(lines):
            word = lines[i+1]
            if not word.isdecimal() and len(word) <= 70 and "인기 브랜드" not in word:
                found[int(line)] = word
    if len(found) != 20 or len(set(found.values())) != 20:
        raise RuntimeError("4910 실시간 인기 검색어 1~20위를 확인하지 못했습니다.")
    return [found[n] for n in range(1, 21)]


KR4910_POPUP = r"""
const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
for (const img of document.querySelectorAll('img[alt*="팝업"],img[src*="/banner/images/banner_image"]')) {
  if (!visible(img)) continue;
  let box = img.parentElement;
  for (let i=0; box && box!==document.body && i<9; i++,box=box.parentElement) {
    const label = (box.innerText||'').replace(/\s/g,'');
    if (label.length>200 || box.querySelector('a[href*="/goods/"]') && label.length>100) break;
    if (!/오늘.*(그만|보지|닫기)|다시보지/.test(label) && !box.matches('[role=dialog],[aria-modal=true]')) continue;
    const close = [...box.querySelectorAll('button,[role=button],[aria-label],span,p,div,a')]
      .reverse().find(el => visible(el) && /^(닫기|팝업 닫기|×|✕|X)$/.test(
        (el.getAttribute('aria-label')||el.innerText||'').trim()));
    if (close) { close.click(); return true; }
  }
}
return false;
"""


def close_4910_popup(driver, wait=0, stopped=lambda: False):
    deadline = time.monotonic() + wait
    count = 0
    while not stopped():
        if driver.execute_script(KR4910_POPUP):
            count += 1
            time.sleep(0.35)
            if count >= 3:
                if driver.execute_script("return !![...document.querySelectorAll('img[alt*=팝업]')].find(e=>e.offsetWidth && e.offsetHeight)"):
                    raise RuntimeError("4910 광고 팝업 닫기 실패")
                break
        elif count or time.monotonic() >= deadline:
            break
        else:
            time.sleep(0.2)
    return bool(count)


def patch_4910_popup(module):
    import inspect
    source = module.KR4910_SOURCE
    if "def _run_one_rotation_url(" not in source:
        return
    source += "\nKR4910_POPUP = " + repr(KR4910_POPUP) + "\n" + inspect.getsource(close_4910_popup) + "\n"
    start = source.index("    def _try_close_main_popup(")
    end = source.index("    def _search_from_home(", start)
    source = source[:start] + """    def _try_close_main_popup(self, timeout=3, repeat=3, quiet=False):
        return close_4910_popup(self.list_driver, 3 if timeout >= 1 else 0, self.stop_evt.is_set)

""" + source[end:]
    source = source.replace("""            if round_no in (1, 2, 4) or round_no % 12 == 0:
                self._try_close_main_popup(timeout=0.15, repeat=1, quiet=True)""",
        "            popup_closed = self._try_close_main_popup(timeout=0, quiet=True)")
    source = source.replace("                scroll_info = self._pump_once()",
        """                scroll_info = self._pump_once()
                if self._try_close_main_popup(timeout=0, quiet=True):
                    popup_closed = True
                    if not self.stop_evt.is_set():
                        scroll_info = self._pump_once()""", 1)
    source = source.replace("if new_market_this_round > 0 or discovering:",
                            "if popup_closed or new_market_this_round > 0 or discovering:", 1)
    compile(source, "<4910-popup>", "exec")
    module.KR4910_SOURCE = source


def get_4910_top20(headless=True):
    from selenium import webdriver
    from selenium.common.exceptions import ElementClickInterceptedException, StaleElementReferenceException
    options = webdriver.ChromeOptions()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--window-size=1440,1200")
    driver = webdriver.Chrome(options=options)
    try:
        driver.set_page_load_timeout(40)
        driver.get("https://4910.kr/desktop/home")
        close_4910_popup(driver, 3)
        retry_at = 0
        opened = False
        for attempt in range(60):
            if close_4910_popup(driver):
                retry_at = 0
            content = driver.execute_script("return document.body.innerText") or ""
            if re.search(r"인기\s*검색어", content):
                try:
                    return parse_4910_rankings(content)
                except RuntimeError:
                    opened = True
            elif time.monotonic() >= retry_at:
                button = driver.execute_script("""
                    return [...document.querySelectorAll('button')].find(b =>
                      b.offsetWidth && b.innerText.includes('무료배송') && b.querySelector('svg')) ||
                      document.querySelector('button:has(p[type="glyph14_regular"]):has(svg)')
                """)
                if button:
                    try:
                        button.click()
                        retry_at = time.monotonic() + 5
                    except (ElementClickInterceptedException, StaleElementReferenceException):
                        pass
            time.sleep(0.5)
        raise RuntimeError("4910 인기검색어 20개 검증 실패" if opened else "4910 검색창 열기 실패 · 팝업 또는 검색 버튼 확인")
    finally:
        driver.quit()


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


def patch_ably_ranked_engine(module):
    """Use successive list and detail Chrome sessions for each ranked keyword."""
    source = module.ABLY_SOURCE

    def edit(before, after):
        nonlocal source
        if source.count(before) != 1:
            raise RuntimeError("에이블리 수집기 구조가 변경되어 순차 파싱을 적용할 수 없습니다.")
        source = source.replace(before, after, 1)

    edit(
        "        self.stop_evt.clear()",
        """        self.stop_evt.clear()
        self._web_listing_complete = False
        self._web_parser_drained = False
        self._web_detail_errors = 0""",
    )
    edit(
        """            self.guide_driver = self._create_driver(
                pos=right_pos, size=size, enable_perf_log=False,
                block_media=True, pls="eager"
            )""",
        """            if not getattr(self, "_web_ranked", False):
                self.guide_driver = self._create_driver(
                    pos=right_pos, size=size, enable_perf_log=False,
                    block_media=True, pls="eager"
                )""",
    )
    edit(
        "            self._start_parser()\n            self.run_dual(target)",
        """            if not getattr(self, "_web_ranked", False):
                self._start_parser()
            self.run_dual(target)""",
    )
    edit(
        "            stable_rounds = 0\n            self.status.configure",
        "            stable_rounds = 0\n            ranked = getattr(self, \"_web_ranked\", False)\n            self.status.configure",
    )
    edit(
        "                    if moved or grew or not at_bottom:",
        """                    if (moved or grew or not at_bottom
                            or ranked and (not (dom_set or api_set) or self.cdp_pending)):""",
    )
    edit(
        "                if stable_rounds >= 10:",
        "                if stable_rounds >= 10:\n                    self._web_listing_complete = True",
    )
    edit(
        '            if self.stop_evt.is_set():\n                print(f"{ts()}[중지 정리]',
        """            if ranked:
                self._web_listing_complete = self._web_listing_complete or len(self.urls) >= target
                if not self.stop_evt.is_set() and not self._web_listing_complete:
                    raise RuntimeError("목록 수집 종료를 확인하지 못했습니다.")
                self._web_phase("closing_list", "목록 Chrome 종료 중", 65)
                if self.list_driver:
                    self.list_driver.quit()
                    self.list_driver = None
                if not self.stop_evt.is_set() and self.queue.unfinished_tasks:
                    self._web_phase("parsing", "목록 Chrome 종료 · 상세 파싱 시작", 70)
                    self._start_parser()

            if self.stop_evt.is_set():
                print(f"{ts()}[중지 정리]""",
    )
    edit(
        "            self._stop_parser()\n\n            stopped = self.stop_evt.is_set()",
        """            stopped = self.stop_evt.is_set()
            self._web_parser_drained = not stopped and self.queue.unfinished_tasks == 0
            self._stop_parser()""",
    )
    edit(
        '            except Exception as e:\n                print(f"{ts()}⚠️ 파서 예외: {e}")',
        """            except Exception as e:
                self._web_detail_errors += 1
                print(f"{ts()}⚠️ 파서 예외: {e}")""",
    )
    edit(
        "            if not ok:\n                return info",
        """            if not ok:
                if getattr(self, "_web_ranked", False) and not self.stop_evt.is_set():
                    raise RuntimeError("상세 페이지 연결에 실패했습니다.")
                return info""",
    )
    edit(
        """        except (TimeoutException, NoSuchWindowException):
            pass
        except Exception as e:
            print(f"{ts()}❌ 가이드 파싱 오류: {e}")""",
        """        except (TimeoutException, NoSuchWindowException):
            if getattr(self, "_web_ranked", False):
                raise
        except Exception as e:
            if getattr(self, "_web_ranked", False):
                raise
            print(f"{ts()}❌ 가이드 파싱 오류: {e}")""",
    )
    source = source.replace("엑셀/구글시트에 저장합니다.", "구글시트에 저장합니다.")
    compile(source, "<ably-ranked>", "exec")
    module.ABLY_SOURCE = source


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
    patch_4910_popup(module)
    patch_ably_ranked_engine(module)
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
        if platform == "ably":
            app.collectors[platform]._web_phase = state.set_phase
        original_print = namespace.get("print", print)
        def tracked_print(*args, _original=original_print, **kwargs):
            text = " ".join(str(arg) for arg in args)
            _original(*args, **kwargs)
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
                        unfinished = collector.queue.unfinished_tasks
                        if unfinished and not collector.stop_evt.is_set():
                            raise RuntimeError(f"파싱 대기열 {unfinished}건 미완료")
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
        self.kr_cycle = self.ably_cycle = None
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
        self.kr_cycle = self.ably_cycle = None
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
        try:
            settings = job.get("settings") or {}
            if platform == "4910" and settings.get("kr4910Top20"):
                self.send_report("running", "4910 실시간 인기검색어 확인 중")
                self.kr_cycle = dict(keywords=get_4910_top20(settings["headless"]), index=0, added=0, skipped=0)
                self.start_4910_keyword()
                return
            if platform == "ably" and settings.get("ablyTop10"):
                keywords = get_ably_top10(headless=settings.get("headless", True))
                self.ably_cycle = {"keywords": keywords, "index": 0, "added": 0, "skipped": 0}
                self.start_ably_keyword()
                return
            apply_settings(self.app, platform, settings)
            collector = self.app.collectors[platform]
            if platform == "ably":
                collector._web_ranked = False
            getattr(collector, PLATFORM_METHODS[platform])()
            self.send_report("running", "중앙 수집기에서 " + platform + " 시작 명령 실행")
        except Exception as exc:
            self.finish("failed", "시작 오류: " + str(exc))
            return

    def start_4910_keyword(self):
        cycle = self.kr_cycle
        index = cycle["index"]
        keyword = cycle["keywords"][index]
        settings = dict(self.snapshot()["settings"], url="", keyword=keyword, autoCategory=False)
        self.upload_state.reset()
        self.started_at = time.monotonic()
        self.last_message = ""
        self.last_reported_at = 0
        apply_settings(self.app, "4910", settings)
        self.send_report("running", f"4910 {index + 1}/20위 [{keyword}] · URL 수집 시작", index * 5)
        collector = self.app.collectors["4910"]
        previous = collector.worker
        collector.start()
        self.seen_alive = collector.worker is not previous

    def advance_4910_keyword(self, message):
        cycle = self.kr_cycle
        rank = cycle["index"] + 1
        prefix = f"4910 {rank}/20위"
        collector = self.app.collectors["4910"]
        state = self.upload_state
        if state.error:
            return self.finish("failed", prefix + " " + state.error)
        if self.stop_requested:
            return self.finish("cancelled", prefix + " 중지")
        if not message.startswith("완료") or collector.queue.unfinished_tasks:
            return self.finish("failed", prefix + " 수집 미완료 · " + message)
        if collector.parsed_rows and not state.uploads:
            return self.finish("failed", prefix + " 구글시트 저장 미확인")
        if collector.failed_market_snos and not collector.parsed_rows:
            return self.finish("failed", prefix + " 상세 파싱 실패")
        cycle["added"] += state.added
        cycle["skipped"] += state.skipped
        detail = "파싱 및 Google 시트 저장 완료" if state.uploads else "수집 결과 0건"
        self.send_report("running", f"{prefix} {detail} · 신규 {state.added}건 / 파싱 실패 {len(collector.failed_market_snos)}건", rank * 5)
        if rank == 20:
            return self.finish("completed", f"4910 1~20위 완료 · 신규 {cycle['added']}건 / 중복 제외 {cycle['skipped']}건")
        cycle["index"] += 1
        try:
            self.start_4910_keyword()
        except Exception as exc:
            self.finish("failed", f"4910 {rank + 1}/20위 시작 실패: {exc}")

    def start_ably_keyword(self):
        cycle = self.ably_cycle
        index = cycle["index"]
        keyword = cycle["keywords"][index]
        settings = dict(self.snapshot()["settings"])
        settings["url"] = ably_keyword_url(keyword)
        collector = self.app.collectors["ably"]
        collector._web_ranked = True
        self.upload_state.reset()
        self.started_at = time.monotonic()
        self.last_message = ""
        self.last_reported_at = 0
        apply_settings(self.app, "ably", settings)
        self.send_report("running", f"에이블리 {index + 1}/10위 [{keyword}] · URL 수집 시작")
        previous_worker = getattr(collector, "worker", None)
        collector.start()
        self.seen_alive = getattr(collector, "worker", None) is not previous_worker

    def advance_ably_keyword(self, engine_message):
        cycle = self.ably_cycle
        rank = cycle["index"] + 1
        collector = self.app.collectors["ably"]
        if self.upload_state.error:
            self.finish("failed", self.upload_state.error)
            return
        if self.stop_requested:
            self.finish("cancelled", f"에이블리 {rank}/10위에서 중지")
            return
        if any(word.lower() in engine_message.lower() for word in FAILURE_WORDS):
            self.finish("failed", f"에이블리 {rank}/10위 수집기 오류: {engine_message}")
            return
        if not collector._web_listing_complete or not collector._web_parser_drained or collector._web_detail_errors:
            self.finish("failed", f"에이블리 {rank}/10위 상세 파싱 미완료 · 다음 키워드로 이동하지 않았습니다.")
            return
        if not self.upload_state.uploads:
            self.finish("failed", f"에이블리 {rank}/10위 구글시트 저장 결과 미확인")
            return
        cycle["added"] += self.upload_state.added
        cycle["skipped"] += self.upload_state.skipped
        self.send_report("running", f"에이블리 {rank}/10위 파싱 및 Google 시트 저장 완료", rank * 10)
        if rank == len(cycle["keywords"]):
            self.finish("completed", f"1~10위 완료 · 신규 {cycle['added']}건 / 중복 제외 {cycle['skipped']}건")
            return
        cycle["index"] += 1
        try:
            self.start_ably_keyword()
        except Exception as exc:
            self.finish("failed", f"에이블리 {rank + 1}/10위 시작 실패: {exc}")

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
            if self.upload_state.phase not in ("collecting", "parsing"):
                message = self.upload_state.message
                self.last_message = message  # pipeline phase changes already queued a report
            elif message != self.last_message and time.monotonic() - self.last_reported_at >= POLL_SECONDS:
                self.last_message = message
                self.last_reported_at = time.monotonic()
                self.send_report("running", message)
            if self.seen_alive and not alive and self.kr_cycle:
                self.advance_4910_keyword(engine_message)
            elif self.seen_alive and not alive and self.ably_cycle:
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
                    self.finish("failed", "시트 업로드 성공을 확인하지 못했습니다. 로컬 failed_uploads 폴더를 확인하세요.")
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
