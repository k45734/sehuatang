#-*- coding: utf-8 -*-
import os
import sqlite3
import logging
import asyncio
import base64
import argparse
import re
import random
import json
import time
import zlib
from datetime import datetime
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup as bs
from seleniumbase import SB
from telegram import Bot

try:
    from curl_cffi import requests as cffi_requests
    HAS_CURL_CFFI = True
except ImportError:
    cffi_requests = None
    HAS_CURL_CFFI = False

# [1. 설정]
if os.name == 'nt':
    BASE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
else:
    BASE_DIR = "/data"

CONFIG = {
    "TELEGRAM_TOKEN": os.environ.get("TELEGRAM_TOKEN", ""),
    "BASE_DIR": BASE_DIR,
    "DEFAULT_URL": "https://toonkor0.org",
    "SEARCH_PATH": "/bbs/search.php?sfl=wr_subject||wr_content&stx=",
    "DEFAULT_MAX_MINUTES": 120,
    "CURL_IMPERSONATE": "chrome124",
}


def setup_logging(name):
    log_dir = os.path.join(CONFIG["BASE_DIR"], "log")
    os.makedirs(log_dir, exist_ok=True)

    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if logger.handlers:
        logger.handlers.clear()

    formatter = logging.Formatter('[%(asctime)s] [%(levelname)s] %(message)s', '%Y-%m-%d %H:%M:%S')

    sh = logging.StreamHandler()
    sh.setFormatter(formatter)
    logger.addHandler(sh)

    log_file = os.path.join(log_dir, f"{name}.log")
    fh = logging.FileHandler(log_file, encoding='utf-8')
    fh.setFormatter(formatter)
    logger.addHandler(fh)

    return logger


def get_today_wt_day(sunday_is_zero: bool = True) -> int:
    """오늘 요일에 해당하는 wt_day 번호를 반환합니다."""
    wd = datetime.now().weekday()
    if sunday_is_zero:
        return (wd + 1) % 7
    return wd


class TimeBudget:
    """경과 시간 기준으로 작업 조기 종료 여부를 판단합니다."""

    def __init__(self, max_seconds: int):
        self.start = time.monotonic()
        self.max_seconds = max(0, int(max_seconds))

    def expired(self) -> bool:
        if self.max_seconds <= 0:
            return False
        return (time.monotonic() - self.start) >= self.max_seconds

    def elapsed(self) -> float:
        return time.monotonic() - self.start


class WebtoonManager:
    def __init__(self, gbun=None, tel_targets=None, use_sb=False, sb_fallback=False):
        self.gbun = None if (not gbun or str(gbun).strip().lower() == "all") else str(gbun).strip().lower()
        self.tel_targets = [t.strip() for t in tel_targets if t.strip()] if tel_targets else []
        self.sb_fallback = bool(sb_fallback)
        self.use_sb = bool(use_sb) or (not HAS_CURL_CFFI and not self.sb_fallback)

        log_name = self.gbun if self.gbun else ("all_crawl" if not self.tel_targets else "alim_service")
        self.logger = setup_logging(log_name)

        if not HAS_CURL_CFFI and not use_sb:
            if self.sb_fallback:
                self.logger.warning("curl_cffi가 설치되어 있지 않아 SeleniumBase 폴백으로 동작합니다.")
            else:
                self.logger.warning("curl_cffi가 설치되어 있지 않아 SeleniumBase 모드로 자동 전환합니다.")

        self.config_file = os.path.join(CONFIG["BASE_DIR"], "site_config.json")
        cookie_suffix = self.gbun if self.gbun else "all"
        self.cookie_file = os.path.join(CONFIG["BASE_DIR"], f"webtoon_cookie_{cookie_suffix}.json")
        self.base_url = None

        db_dir = os.path.join(CONFIG["BASE_DIR"], "db")
        os.makedirs(db_dir, exist_ok=True)

        self.adult_db_path = os.path.join(db_dir, "webtoonserver_adult.db")
        self.normal_db_path = os.path.join(db_dir, "webtoonserver_normal.db")

        if self.gbun in ("adult", "normal"):
            self.db_path = os.path.join(db_dir, f"webtoonserver_{self.gbun}.db")
            self._init_db(self.db_path)
        elif not self.tel_targets:
            self._init_db(self.adult_db_path)
            self._init_db(self.normal_db_path)
            self.db_path = self.normal_db_path
        else:
            self.db_path = None

    def _get_db_by_adult(self, is_adult: int) -> str:
        db_path = self.adult_db_path if int(is_adult or 0) == 1 else self.normal_db_path
        self._init_db(db_path)
        return db_path

    def _sb_kwargs(self):
        is_linux = os.name != 'nt'
        return {
            "uc": True,
            "headless": False,
            "xvfb": is_linux,
        }

    def _looks_like_challenge(self, status_code: int, html: str) -> bool:
        if status_code in (403, 429, 503):
            return True
        if not html or len(html) < 800:
            return True
        lowered = html.lower()
        challenge_markers = (
            "just a moment",
            "cf-browser-verification",
            "challenge-platform",
            "ddos-guard",
            "attention required! | cloudflare",
        )
        return any(m in lowered for m in challenge_markers)

    def _fetch_with_curl_cffi(self, url: str, referer: str = None, timeout: int = 30):
        """curl_cffi로 페이지를 요청하고 (final_url, html, blocked_or_failed)를 반환합니다."""
        if not HAS_CURL_CFFI:
            return url, None, True

        saved = self.load_cookies() or {}
        ua = saved.get("_user_agent")
        cookies = {k: v for k, v in saved.items() if not k.startswith("_") and v is not None}

        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        if ua:
            headers["User-Agent"] = str(ua)
        if referer:
            headers["Referer"] = referer

        try:
            resp = cffi_requests.get(
                url,
                headers=headers,
                cookies=cookies,
                impersonate=CONFIG.get("CURL_IMPERSONATE", "chrome124"),
                timeout=timeout,
                allow_redirects=True,
            )
            html = resp.text or ""
            final_url = str(resp.url) if getattr(resp, "url", None) else url

            try:
                if resp.cookies:
                    merged = dict(saved)
                    for k, v in resp.cookies.items():
                        merged[k] = v
                    self.save_cookies(merged)
            except Exception:
                pass

            if self._looks_like_challenge(resp.status_code, html):
                self.logger.warning(f"curl_cffi 차단/응답 이상 감지 (status={resp.status_code}, len={len(html)}): {url}")
                return final_url, None, True

            return final_url, html, False
        except Exception as e:
            self.logger.warning(f"curl_cffi 요청 실패 ({url}): {e}")
            return url, None, True

    def _fetch_page_sync(self, url, wait_sec=3.0, referer=None, timeout=120):
        """기본 curl_cffi 사용, --sb-fallback 지정 시 차단/실패 시에만 SeleniumBase를 사용합니다."""
        if not self.use_sb:
            final_url, html, blocked_or_failed = self._fetch_with_curl_cffi(
                url, referer=referer, timeout=min(timeout, 30)
            )
            if not blocked_or_failed and html:
                return final_url, html
            if not self.sb_fallback:
                return final_url, None
            self.logger.info(f"curl_cffi 차단/실패 -> SeleniumBase 폴백으로 전환: {url}")

        saved_cookies = self.load_cookies()
        with SB(**self._sb_kwargs()) as sb:
            sb.uc_open_with_reconnect(url, reconnect_time=4)
            sb.sleep(wait_sec)

            if saved_cookies:
                current_host = urlparse(sb.get_current_url()).hostname or ""
                for name, value in saved_cookies.items():
                    if name.startswith("_"):
                        continue
                    try:
                        sb.driver.add_cookie({"name": name, "value": str(value)})
                    except Exception:
                        pass
                if current_host:
                    sb.sleep(1.0)

            current_url = sb.get_current_url()
            html = sb.get_page_source()

            try:
                raw_cookies = sb.driver.get_cookies()
                cookie_dict = {c["name"]: c["value"] for c in raw_cookies if "name" in c and "value" in c}
                ua = sb.execute_script("return navigator.userAgent;")
                if ua:
                    cookie_dict["_user_agent"] = ua
                if cookie_dict:
                    self.save_cookies(cookie_dict)
            except Exception as e:
                self.logger.debug(f"쿠키 수집 스킵: {e}")

            return current_url, html

    async def initialize(self):
        """프로그램 시작 시 딱 한 번만 호출"""
        if not self.gbun and self.tel_targets:
            return
        if not self.base_url:
            self.base_url = await self.init_base_url()
            if self.use_sb:
                engine_mode = "SeleniumBase only"
            elif self.sb_fallback:
                engine_mode = "curl_cffi + SB fallback"
            else:
                engine_mode = "curl_cffi only"
            self.logger.info(f"초기 URL 설정 완료: {self.base_url} (전송 엔진: {engine_mode})")

    async def init_base_url(self):
        """저장된 URL을 불러오거나, 차단 시 다음 URL을 찾아내어 저장합니다."""
        saved_url = CONFIG.get("DEFAULT_URL", "https://toonkor0.org")
        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, 'r', encoding='utf-8') as f:
                    saved_url = json.load(f).get("latest_url", saved_url)
            except Exception:
                pass

        valid_url = await asyncio.to_thread(self.check_url_sync, saved_url)

        if not valid_url:
            self.logger.warning("기본 URL 차단됨. 다음 주소 탐색 시작.")
            match = re.search(r'tkor(\d+)', saved_url)
            base_num = int(match.group(1)) if match else 116
            for i in range(1, 5):
                next_url = saved_url.replace(f"tkor{base_num}", f"tkor{base_num + i}")
                valid_url = await asyncio.to_thread(self.check_url_sync, next_url)
                if valid_url:
                    break

        final_url = valid_url if valid_url else saved_url
        self.save_config(final_url)
        return final_url

    def check_url_sync(self, url):
        """도메인 리다이렉트 및 사이트 유효성을 검증합니다."""
        parsed = urlparse(url)
        domain_only = f"{parsed.scheme}://{parsed.netloc}"

        try:
            current_url_str, html = self._fetch_page_sync(domain_only, wait_sec=3.0)
            current_parsed = urlparse(current_url_str)
            current_domain = f"{current_parsed.scheme}://{current_parsed.netloc}"

            if html and "웹툰" in html:
                if current_domain != domain_only:
                    self.logger.info(f"[*] 리다이렉트 감지: {domain_only} -> {current_domain}")
                self.save_config(current_domain)
                self.base_url = current_domain
                return current_domain
        except Exception as e:
            self.logger.warning(f"접속 검증 실패 ({domain_only}): {e}")

        return None

    def get_html(self, url, timeout=120, referer=None):
        """페이지 HTML을 가져옵니다."""
        try:
            wait_sec = random.uniform(2.0, 4.0)
            _, html = self._fetch_page_sync(url, wait_sec=wait_sec, referer=referer, timeout=timeout)
            if html and len(html) > 1000:
                return html
            self.logger.warning(f"수신된 HTML이 짧거나 유효하지 않습니다: {url}")
        except Exception as e:
            self.logger.error(f"페이지 로드 에러 ({url}): {e}")

        return None

    def save_config(self, url):
        """도메인 부분만 추출하여 저장합니다."""
        parsed = urlparse(url)
        base_url = f"{parsed.scheme}://{parsed.netloc}"

        config_data = {}
        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, 'r', encoding='utf-8') as f:
                    config_data = json.load(f)
            except Exception:
                pass

        config_data["latest_url"] = base_url

        try:
            with open(self.config_file, 'w', encoding='utf-8') as f:
                json.dump(config_data, f, indent=4)
            self.logger.info(f"설정 저장 완료: {base_url}")
        except Exception as e:
            self.logger.error(f"❌ 설정 저장 실패: {e}")

    def save_cookies(self, cookie_dict):
        """브라우저 쿠키와 UA를 파일로 저장합니다."""
        try:
            with open(self.cookie_file, 'w', encoding='utf-8') as f:
                json.dump(cookie_dict, f, indent=4, ensure_ascii=False)
            self.logger.info("✅ 쿠키 파일 저장 완료")
        except Exception as e:
            self.logger.error(f"❌ 쿠키 저장 실패: {e}")

    def load_cookies(self):
        """저장된 쿠키 파일을 읽어옵니다."""
        if os.path.exists(self.cookie_file):
            try:
                with open(self.cookie_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                self.logger.error(f"❌ 쿠키 로드 실패: {e}")
        return None

    def _init_db(self, db_path=None):
        target = db_path if db_path else self.db_path
        with sqlite3.connect(target) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS TARGET_LIST "
                "(TITLE TEXT, URL TEXT UNIQUE, MYTOON TEXT, IS_CRAWLED INTEGER DEFAULT 0, IS_ADULT INTEGER DEFAULT 0)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS TOON "
                "(TITLE TEXT, SUBTITLE TEXT, SITE TEXT, URL TEXT, IMAGE TEXT, IMG_NUM TEXT, COMPLETE TEXT, TOTAL_COUNT INTEGER, "
                "PRIMARY KEY (TITLE, SUBTITLE, IMG_NUM))"
            )
            conn.commit()

    def _upsert_target_item(self, title, href, is_adult):
        target_db = self._get_db_by_adult(is_adult)
        with sqlite3.connect(target_db, timeout=20) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO TARGET_LIST (TITLE, URL, MYTOON, IS_ADULT) VALUES (?, ?, ?, ?)",
                (title, href, "WEB", is_adult)
            )
            conn.commit()

    def _load_targets(self, target_title=None):
        """대상 작품 목록을 (title, url, site, is_adult, db_path) 튜플 리스트로 반환합니다."""
        if self.gbun in ("adult", "normal"):
            dbs_to_read = [self._get_db_by_adult(1 if self.gbun == "adult" else 0)]
        else:
            dbs_to_read = [self._get_db_by_adult(1), self._get_db_by_adult(0)]

        targets = []
        seen_urls = set()

        for db_p in dbs_to_read:
            with sqlite3.connect(db_p, timeout=20) as conn:
                query = "SELECT TITLE, URL, MYTOON, IS_ADULT FROM TARGET_LIST WHERE IS_CRAWLED = 0"
                params = []
                if target_title:
                    query += " AND TITLE LIKE ? "
                    params.append(f"%{target_title}%")
                rows = conn.execute(query, params).fetchall()
                for t_title, t_url, t_site, is_adult in rows:
                    if t_url in seen_urls:
                        continue
                    seen_urls.add(t_url)
                    targets.append((t_title, t_url, t_site, is_adult, db_p))

        return targets

    async def send_to_channel(self, data_list, channel_id, budget=None) -> bool:
        """텔레그램 채널로 청크 단위 전송을 수행하고, 전체 성공 여부를 반환합니다."""
        token = CONFIG.get("TELEGRAM_TOKEN", "").strip()
        if not token:
            self.logger.error("TELEGRAM_TOKEN 환경 변수가 설정되어 있지 않아 전송을 중단합니다.")
            return False

        bot = Bot(token=token)
        chunk_size = 30
        chunks = [data_list[i:i + chunk_size] for i in range(0, len(data_list), chunk_size)]

        self.logger.info(f"텔레그램 전송 시작: 총 {len(data_list)}개 항목 ({len(chunks)}개 청크로 분할)")

        for idx, chunk in enumerate(chunks, 1):
            if budget and budget.expired():
                self.logger.info(f"청크 전송 중 제한 시간({budget.elapsed():.1f}초) 도달 -> 에피소드 미완료 처리 후 중단")
                return False

            json_str = json.dumps(chunk)
            compressed = zlib.compress(json_str.encode('utf-8'), level=9)
            b64_data = base64.b64encode(compressed).decode()
            try:
                await bot.send_message(chat_id=channel_id, text=f"DATA_Z:{b64_data}")
                self.logger.info(f"-> 텔레그램 청크 {idx}/{len(chunks)} 전송 성공")
                await asyncio.sleep(3.5)
            except Exception as e:
                self.logger.error(f"-> 텔레그램 청크 {idx}/{len(chunks)} 전송 실패: {e}")
                return False

        return True

    async def run_alim(self, target_title=None, target_subtitle=None, max_minutes=60):
        TARGET_CHANNEL = "@webtoon_db"
        limit_min = 60 if max_minutes is None else max_minutes
        budget = TimeBudget(max_seconds=limit_min * 60)

        if budget.max_seconds > 0:
            self.logger.info(f"텔레그램 알림 시간 제한 설정: {limit_min}분 ({budget.max_seconds}초)")

        target_episodes = []
        for target in self.tel_targets:
            db_p = os.path.join(CONFIG["BASE_DIR"], "db", f"webtoonserver_{target}.db")
            if not os.path.exists(db_p):
                self.logger.warning(f"DB 파일이 존재하지 않아 건너뜁니다: {db_p}")
                continue
            with sqlite3.connect(db_p, timeout=20) as conn:
                query = "SELECT TITLE, SUBTITLE, TOTAL_COUNT, COUNT(IMG_NUM) FROM TOON WHERE COMPLETE = 'False' "
                params = []
                if target_title:
                    query += " AND TITLE LIKE ? "
                    params.append(f"%{target_title}%")
                if target_subtitle:
                    query += " AND SUBTITLE LIKE ? "
                    params.append(f"%{target_subtitle}%")
                query += " GROUP BY TITLE, SUBTITLE HAVING COUNT(IMG_NUM) >= TOTAL_COUNT"
                res = conn.execute(query, params).fetchall()
                for r in res:
                    target_episodes.append({'title': r[0], 'subtitle': r[1], 'db_path': db_p, 'type': target})

        if not target_episodes:
            self.logger.info("알림 전송 대상 에피소드가 없습니다.")
            return

        self.logger.info(f"총 알림 전송 대상 에피소드: {len(target_episodes)}개")
        sent_count = 0

        for ep in target_episodes:
            if budget.expired():
                self.logger.info(f"제한 시간({budget.elapsed():.1f}초) 도달로 알림 전송을 조기 종료합니다. (완료: {sent_count}/{len(target_episodes)}개)")
                break

            self.logger.info(f"알림 대상 처리 중: [{ep['type']}] {ep['title']} - {ep['subtitle']}")
            with sqlite3.connect(ep['db_path'], timeout=20) as conn:
                rows = conn.execute(
                    """
                    SELECT TITLE, SUBTITLE, IMAGE, IMG_NUM, TOTAL_COUNT
                    FROM TOON
                    WHERE TITLE=? AND SUBTITLE=?
                    ORDER BY CAST(IMG_NUM AS INTEGER) ASC
                    """,
                    (ep['title'], ep['subtitle'])
                ).fetchall()

                if not rows:
                    continue

                b64_list = []
                for r in rows:
                    item_list = [None] * 9
                    item_list[0] = r[0]
                    item_list[1] = r[1]
                    item_list[2] = r[2]
                    item_list[3] = r[3]
                    item_list[4] = r[4]
                    item_list[8] = ep['type']
                    b64_list.append(item_list)

                success = await self.send_to_channel(b64_list, TARGET_CHANNEL, budget=budget)
                if success:
                    conn.execute(
                        "UPDATE TOON SET COMPLETE = 'True' WHERE TITLE = ? AND SUBTITLE = ?",
                        (ep['title'], ep['subtitle'])
                    )
                    conn.commit()
                    sent_count += 1
                    self.logger.info(f"✅ 전송 완료 및 COMPLETE='True' 갱신: [{ep['type']}] {ep['title']} - {ep['subtitle']}")
                else:
                    self.logger.warning(f"⚠️ 전송 미완료로 COMPLETE='False' 유지: [{ep['type']}] {ep['title']} - {ep['subtitle']}")
                    if budget.expired():
                        break

        self.logger.info(f"텔레그램 알림 종료 (총 완료: {sent_count}개, 경과 시간: {budget.elapsed():.1f}초)")

    async def run_crawling(self, target_title=None, target_sub=None, today_only=True, max_minutes=None):
        mode_label = self.gbun if self.gbun else "all(adult+normal)"
        self.logger.info(f"크롤링 모드: {mode_label}")

        limit_min = CONFIG["DEFAULT_MAX_MINUTES"] if max_minutes is None else max_minutes
        budget = TimeBudget(max_seconds=limit_min * 60)

        if budget.max_seconds > 0:
            self.logger.info(f"작업 시간 제한 설정: {limit_min}분 ({budget.max_seconds}초)")

        # 1. 검색 방식 수집
        if target_title:
            url = self.base_url + CONFIG['SEARCH_PATH'] + target_title
            await asyncio.sleep(random.uniform(5.0, 12.0))
            res = await asyncio.to_thread(self.get_html, url, 120, self.base_url)

            if res is None:
                self.logger.error("데이터 수집 실패")
                return

            soup = bs(res, "html.parser")
            items = soup.select('li.section-item') or soup.select('.media-body') or soup.select('.list-item')

            for item in items:
                a_tag = item.select_one('a')
                if not a_tag:
                    continue
                title, href = a_tag.get_text(strip=True), a_tag.get('href', '')
                if target_title and target_title not in title:
                    continue
                is_adult = 1 if item.select_one('.toon-adult') else 0
                self._upsert_target_item(title, href, is_adult)

        # 2. 요일별 + 페이지별 수집 (기본: 오늘 요일 wt_day만 수집)
        else:
            if today_only:
                today_day = get_today_wt_day(sunday_is_zero=True)
                days_to_crawl = [today_day]
                self.logger.info(f"오늘 요일(wt_day={today_day}) 목록만 수집합니다.")
            else:
                days_to_crawl = list(range(7))
                self.logger.info("전체 요일(wt_day=0~6) 목록을 수집합니다.")

            stop_listing = False
            for wt_day in days_to_crawl:
                if budget.expired():
                    self.logger.info(f"목록 수집 중 제한 시간({budget.elapsed():.1f}초) 도달 -> 조기 종료")
                    stop_listing = True
                    break

                self.logger.info(f"=== [요일 진입: wt_day={wt_day}] 크롤링 시작 ===")
                page = 2

                while True:
                    if budget.expired():
                        self.logger.info(f"페이지 순회 중 제한 시간({budget.elapsed():.1f}초) 도달 -> 조기 종료")
                        stop_listing = True
                        break

                    api_path = f"/skin/board/bt_webtoon/day.rows.php?wt_day={wt_day}&page={page}&fil=%EC%B5%9C%EC%8B%A0&bo_table=wtoon"
                    url = urljoin(self.base_url, api_path)

                    await asyncio.sleep(random.uniform(2.0, 5.0))
                    res = await asyncio.to_thread(self.get_html, url, 120, self.base_url)

                    if res is None:
                        self.logger.error(f"데이터 수집 실패 (day: {wt_day}, page: {page})")
                        break

                    soup = bs(res, "html.parser")
                    items = soup.select('li.section-item') or soup.select('.media-body') or soup.select('.list-item') or soup.select('li')

                    if not items:
                        self.logger.info(f"-> [요일 {wt_day}] 페이지 {page}: 목록 없음. 다음 요일로 이동합니다.")
                        break

                    self.logger.info(f"--- [요일: {wt_day}, 페이지: {page}] {len(items)}개 항목 발견 ---")

                    for item in items:
                        a_tag = item.select_one('a')
                        if not a_tag:
                            continue
                        title, href = a_tag.get_text(strip=True), a_tag.get('href', '')
                        is_adult = 1 if item.select_one('.toon-adult') else 0
                        self._upsert_target_item(title, href, is_adult)

                    page += 1

                if stop_listing:
                    break

        # 3. 타겟 목록 조회
        targets = self._load_targets(target_title=target_title)
        self.logger.info(f"=== 총 크롤링 대상 작품 수: {len(targets)}개 ===")

        # 4. 작품별 크롤링 (작품의 is_adult에 따라 adult / normal DB에 저장)
        stop_all = False
        for t_title, t_url, t_site, is_adult, target_db in targets:
            if budget.expired():
                self.logger.info(f"제한 시간({budget.elapsed():.1f}초) 도달로 작품 크롤링을 종료합니다.")
                break

            self._init_db(target_db)
            gbun_label = "adult" if int(is_adult or 0) == 1 else "normal"

            with sqlite3.connect(target_db, timeout=20) as conn:
                self.logger.info(f"--- [작품 진입: {t_title}] ({gbun_label}) DB: {os.path.basename(target_db)}")
                await asyncio.sleep(random.uniform(5.0, 12.0))

                if budget.expired():
                    self.logger.info(f"제한 시간({budget.elapsed():.1f}초) 도달로 상세 페이지 요청 전 종료합니다.")
                    stop_all = True
                    break

                detail_url = urljoin(self.base_url, t_url)
                det_res = await asyncio.to_thread(self.get_html, detail_url, 120, self.base_url)
                if det_res is None:
                    self.logger.warning(f"상세 페이지를 불러오지 못해 건너뜁니다: {t_title} ({detail_url})")
                    continue

                det_soup = bs(det_res, "html.parser")

                all_elements = det_soup.find_all(attrs={"data-role": True})
                ep_dict = {}
                for el in all_elements:
                    path = el.get('data-role')
                    if not path or not path.endswith('.html'):
                        continue

                    name_candidates = [el.get('alt'), el.get('title'), el.get_text(strip=True)]
                    if el.parent:
                        name_candidates.append(el.parent.get('alt'))
                        name_candidates.append(el.parent.get_text(strip=True))

                    valid_names = [n for n in name_candidates if n and not re.match(r'^\d{4}-\d{2}-\d{2}$', n) and len(n) > 1]
                    best_name = max(valid_names, key=len) if valid_names else ""

                    if path not in ep_dict or len(best_name) > len(ep_dict[path]):
                        ep_dict[path] = best_name

                final_list = []
                for p, n in ep_dict.items():
                    if not n:
                        n = os.path.basename(p).replace('.html', '').replace('_', ' ')
                    final_list.append({'path': p, 'name': n})

                def sort_key(item):
                    nums = re.findall(r'\d+', item['name'])
                    return int(nums[0]) if nums else 9999

                try:
                    final_list.sort(key=sort_key)
                except Exception:
                    final_list = final_list[::-1]

                if not final_list:
                    continue

                completed_all_eps = True
                for ep_info in final_list:
                    if budget.expired():
                        self.logger.info(f"회차 처리 중 제한 시간({budget.elapsed():.1f}초) 도달 -> 중단")
                        completed_all_eps = False
                        stop_all = True
                        break

                    ep_path = ep_info['path']
                    raw_name = ep_info['name']

                    match_ep = re.search(r'(\d+부\s*\d+화|\d+화)', raw_name)
                    try:
                        if match_ep:
                            ep_name = match_ep.group(1)
                        else:
                            clean_name = re.sub(r'\d{4}-\d{2}-\d{2}.*$', '', str(raw_name)).strip()
                            if t_title and t_title in clean_name:
                                clean_name = clean_name.replace(t_title, "").strip()
                            ep_name = clean_name if clean_name else "1화"
                    except Exception as e:
                        self.logger.error(f"회차 추출 중 에러 발생: {e}, raw_name: {raw_name}")
                        continue

                    if target_sub and target_sub not in ep_name:
                        continue

                    await asyncio.sleep(random.uniform(5.0, 12.0))
                    ep_url = urljoin(self.base_url, ep_path)
                    img_res = await asyncio.to_thread(self.get_html, ep_url, 120, detail_url)
                    if not img_res:
                        self.logger.error(f"데이터를 받지 못해 해당 회차를 건너뜁니다: {ep_url}")
                        completed_all_eps = False
                        continue

                    actual_data = []
                    match = re.search(r"var\s+toon_img\s*=\s*'([^']+)'", img_res)

                    if match:
                        b64_str = match.group(1)
                        decoded_html = base64.b64decode(b64_str).decode('utf-8', errors='ignore')
                        img_soup = bs(decoded_html, "html.parser")
                        imgs = img_soup.find_all("img")

                        for img in imgs:
                            src = img.get('src')
                            if src:
                                alt_str = img.get('alt', '')
                                num_match = re.search(r'이미지\s*(\d+)', alt_str)
                                actual_data.append({
                                    'src': src if src.startswith('http') else urljoin(self.base_url, src),
                                    'num': num_match.group(1).zfill(3) if num_match else None
                                })

                    if not actual_data:
                        completed_all_eps = False
                        continue

                    for idx, d in enumerate(actual_data):
                        num = d['num'] if d['num'] else str(idx + 1).zfill(3)
                        conn.execute(
                            "INSERT INTO TOON (TITLE, SUBTITLE, SITE, URL, IMAGE, IMG_NUM, COMPLETE, TOTAL_COUNT) "
                            "VALUES (?,?,?,?,?,?,?,?) "
                            "ON CONFLICT(TITLE, SUBTITLE, IMG_NUM) DO UPDATE SET IMAGE=EXCLUDED.IMAGE, COMPLETE='False'",
                            (t_title, ep_name, t_site, ep_path, d['src'], num, 'False', len(actual_data))
                        )
                    conn.commit()
                    self.logger.info(f"    └ {ep_name} ({len(actual_data)}장) 저장 완료")
                    await asyncio.sleep(random.uniform(1.2, 1.8))

                if not target_title and completed_all_eps:
                    conn.execute("UPDATE TARGET_LIST SET IS_CRAWLED = 1 WHERE URL = ?", (t_url,))
                    conn.commit()

            if stop_all:
                break

        self.logger.info(f"크롤링 종료 (총 경과 시간: {budget.elapsed():.1f}초)")


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--gbun', help='all / adult / normal')
    parser.add_argument('--title', help='제목')
    parser.add_argument('--sub', help='회차')
    parser.add_argument('--tel_msg', help='대상')
    parser.add_argument('--all-days', action='store_true', help='오늘 요일만이 아닌 전체 요일(0~6) 수집')
    parser.add_argument('--max-minutes', type=int, default=None, help='최대 실행 시간(분), 0이면 무제한')
    parser.add_argument('--sb-fallback', action='store_true', help='curl_cffi 차단/실패 시에만 SeleniumBase 폴백 사용')
    parser.add_argument('--use-sb', action='store_true', help='처음부터 SeleniumBase(SB)만 강제 사용')
    args = parser.parse_args()

    today_only = not args.all_days

    if args.gbun:
        raw_tokens = [t.strip().lower() for t in args.gbun.split(',') if t.strip()]
        if "all" in raw_tokens:
            crawl_min = CONFIG["DEFAULT_MAX_MINUTES"] if args.max_minutes is None else args.max_minutes
            print(f"[*] all(adult+normal) 통합 모드 크롤링 시작 (today_only={today_only}, max_minutes={crawl_min}, sb_fallback={args.sb_fallback}, use_sb={args.use_sb})")
            mgr = WebtoonManager(gbun="all", tel_targets=[], use_sb=args.use_sb, sb_fallback=args.sb_fallback)
            await mgr.initialize()
            await mgr.run_crawling(
                target_title=args.title,
                target_sub=args.sub,
                today_only=today_only,
                max_minutes=crawl_min
            )
        else:
            for g in raw_tokens:
                crawl_min = CONFIG["DEFAULT_MAX_MINUTES"] if args.max_minutes is None else args.max_minutes
                print(f"[*] {g} 모드 크롤링 시작 (today_only={today_only}, max_minutes={crawl_min}, sb_fallback={args.sb_fallback}, use_sb={args.use_sb})")
                mgr = WebtoonManager(gbun=g, tel_targets=[], use_sb=args.use_sb, sb_fallback=args.sb_fallback)
                await mgr.initialize()
                await mgr.run_crawling(
                    target_title=args.title,
                    target_sub=args.sub,
                    today_only=today_only,
                    max_minutes=crawl_min
                )

    if args.tel_msg:
        alim_min = 60 if args.max_minutes is None else args.max_minutes
        print(f"[*] 텔레그램 알림 전송 시작 (targets={args.tel_msg}, max_minutes={alim_min})")
        mgr_alim = WebtoonManager(tel_targets=args.tel_msg.split(','))
        await mgr_alim.run_alim(
            target_title=args.title,
            target_subtitle=args.sub,
            max_minutes=alim_min
        )


if __name__ == "__main__":
    asyncio.run(main())