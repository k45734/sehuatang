import os
import re
import time
import random
import sqlite3
from datetime import datetime, timezone
from bs4 import BeautifulSoup as bs
from feedgen.feed import FeedGenerator
from seleniumbase import SB

# --- [1] 설정 구간 ---
TARGET_DOMAIN = "https://www.sehuatang.org"
MY_DIR = os.path.dirname(os.path.realpath(__file__))
RSS_SAVE_PATH = os.path.join(MY_DIR, "rss.xml")
DB_PATH = os.path.join(MY_DIR, "sehuatang.db")
BOARD_LIST = ["104", "152", "36", "37", "2", "103"]

BOARD_DELAY_SECONDS = 3.0
DETAIL_DELAY_SECONDS = 1.5
MAX_ITEMS_PER_BOARD = 15
MAIN_MAX_ATTEMPTS = 3
READY_MAX_WAIT_SECONDS = 35.0

GATE_MARKERS = (
    "确认访问",
    "You are about to visit",
)
CHALLENGE_MARKERS = (
    "Just a moment...",
    "Checking your browser",
    "challenges.cloudflare.com",
)


def log(msg: str):
    """버퍼링 없이 즉시 콘솔 출력"""
    print(msg, flush=True)


def init_db():
    """DB 초기화 및 기존 DB 구조 자동 수정(Migration)"""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS torrents (
            magnet TEXT PRIMARY KEY,
            title TEXT,
            link TEXT,
            board_id TEXT,
            reg_date TIMESTAMP
        )
    """)

    cur.execute("PRAGMA table_info(torrents)")
    columns = [column[1] for column in cur.fetchall()]

    if "rss_applied" not in columns:
        log("🔧 기존 DB 구조를 감지했습니다. rss_applied 컬럼을 추가합니다...")
        try:
            cur.execute("ALTER TABLE torrents ADD COLUMN rss_applied INTEGER DEFAULT 0")
            conn.commit()
            log("✅ DB 업그레이드 완료 (rss_applied 컬럼 추가).")
        except sqlite3.OperationalError:
            pass

    return conn


def get_page_title(html: str) -> str:
    """HTML에서 title 문자열 추출"""
    if not html:
        return "<EMPTY>"
    match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if not match:
        return "<NO_TITLE>"
    return re.sub(r"\s+", " ", match.group(1)).strip()


def is_gate_page(html: str) -> bool:
    """'确认访问 / You are about to visit' 중간 확인 화면 여부"""
    if not html:
        return False
    return any(m in html for m in GATE_MARKERS)


def is_challenge_page(html: str) -> bool:
    """Cloudflare 챌린지 화면 여부"""
    if not html:
        return False
    return any(m in html for m in CHALLENGE_MARKERS)


def wait_until_ready(sb, max_wait: float = READY_MAX_WAIT_SECONDS) -> str:
    """챌린지 및 중간 확인 화면이 사라질 때까지 대기 후 HTML 반환"""
    deadline = time.time() + max_wait
    html = sb.get_page_source()

    while time.time() < deadline:
        if is_gate_page(html):
            try:
                if sb.is_element_present("div.enter-btn"):
                    sb.click("div.enter-btn")
                else:
                    sb.execute_script("document.querySelector('div.enter-btn, .enter-btn')?.click()")
                sb.sleep(2.0)
            except Exception as e:
                log(f"   [DEBUG] enter-btn 클릭 중 일시 오류: {e}")
        elif not is_challenge_page(html):
            return html

        sb.sleep(2.0)
        try:
            html = sb.get_page_source()
        except Exception as e:
            log(f"   [DEBUG] 본문 조회 중 일시 오류: {e}")

    return html


def fetch_page_html(sb, url: str, label: str = "페이지", max_wait: float = READY_MAX_WAIT_SECONDS) -> str:
    """URL 이동 후 중간 확인/챌린지 통과 및 HTML 반환"""
    log(f"   [DEBUG] {label} 요청: {url}")
    try:
        sb.open(url)
    except Exception as e:
        log(f"   [DEBUG] {label} open 경고: {e}")

    sb.sleep(2.0)
    html = wait_until_ready(sb, max_wait=max_wait)

    log(
        f"   [DEBUG] {label} 완료 | url={sb.get_current_url()} | title=\"{get_page_title(html)}\" | len={len(html)}"
    )
    return html


def is_already_crawled(conn, detail_url: str) -> bool:
    """동일 상세 URL이 이미 DB에 기록되어 있는지 확인"""
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM torrents WHERE link = ? LIMIT 1", (detail_url,))
    return cur.fetchone() is not None


def make_rss(items, conn):
    """균형 잡힌 아이템들로 rss.xml 생성 및 DB 상태 업데이트"""
    fg = FeedGenerator()
    fg.title("Sehuatang Smart Balanced RSS")
    fg.link(href=TARGET_DOMAIN, rel="alternate")
    fg.description("신규(🆕) 및 기존(✅) 데이터 통합 업데이트 피드")

    applied_magnets = []
    for item in items:
        fe = fg.add_entry()
        status_icon = "🆕" if item[5] == 0 else "✅"
        display_title = f"{status_icon} [{item[3]}] {item[1]}"

        fe.title(display_title)
        fe.link(href=item[0])
        fe.description(f"Board: {item[3]}<br>Time: {item[4]}<br>Original: <a href='{item[2]}'>Link</a>")
        fe.id(item[0])

        applied_magnets.append(item[0])

    fg.rss_file(RSS_SAVE_PATH, pretty=True, encoding="utf-8")

    if applied_magnets:
        cur = conn.cursor()
        cur.executemany("UPDATE torrents SET rss_applied = 1 WHERE magnet = ?", [(m,) for m in applied_magnets])
        conn.commit()

    log(f"💾 rss.xml 업데이트 완료 (항목 {len(applied_magnets)}개)")


def run_full_crawler():
    conn = init_db()
    log(f"🚀 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} 크롤링 시작 (SeleniumBase UC)...")

    new_count = 0

    with SB(uc=True, xvfb=True) as sb:
        log("🏠 메인 페이지 초기 접속 및 세션 확보...")
        home_html = ""
        for attempt in range(1, MAIN_MAX_ATTEMPTS + 1):
            log(f"   [DEBUG] 메인 접속 시도 {attempt}/{MAIN_MAX_ATTEMPTS}")
            home_html = fetch_page_html(sb, TARGET_DOMAIN, label="메인", max_wait=READY_MAX_WAIT_SECONDS)
            if not is_challenge_page(home_html):
                break
            if attempt < MAIN_MAX_ATTEMPTS:
                wait_sec = 5.0 * attempt
                log(f"   [DEBUG] 메인 챌린지 유지 중 → {wait_sec:.0f}초 대기 후 재시도")
                sb.sleep(wait_sec)

        if is_challenge_page(home_html):
            log("⚠️ 메인 페이지 챌린지가 남았지만 게시판 스캔을 이어서 진행합니다.")

        total_boards = len(BOARD_LIST)
        for idx, board in enumerate(BOARD_LIST):
            if idx > 0:
                delay = BOARD_DELAY_SECONDS + random.uniform(0.5, 1.5)
                log(f"⏳ 다음 게시판 이동 전 {delay:.1f}초 대기...")
                time.sleep(delay)

            board_url = f"{TARGET_DOMAIN}/forum-{board}-1.html"
            log(f"📂 게시판 {board} 스캔 중... [{idx + 1}/{total_boards}]")

            try:
                board_html = fetch_page_html(sb, board_url, label=f"게시판 {board}")
                if is_challenge_page(board_html) or is_gate_page(board_html):
                    log(f"⚠️ 게시판 {board} 진입 미완료로 건너뜁니다.")
                    continue

                soup = bs(board_html, "html.parser")
                links = soup.select("a.xst")
                log(f"   [DEBUG] 게시판 {board} 게시글 링크 {len(links)}개 감지 (상위 {MAX_ITEMS_PER_BOARD}개 확인)")

                if len(links) == 0:
                    continue

                for link in links[:MAX_ITEMS_PER_BOARD]:
                    title = link.get_text(strip=True)
                    href = link.get("href")
                    if not href:
                        continue

                    detail_url = href if href.startswith("http") else f"{TARGET_DOMAIN}/{href.lstrip('/')}"

                    if is_already_crawled(conn, detail_url):
                        continue

                    detail_html = fetch_page_html(sb, detail_url, label=f"상세({board})")
                    if is_challenge_page(detail_html) or is_gate_page(detail_html):
                        log(f"⚠️ 상세 페이지 진입 미완료, 스킵: {detail_url}")
                        time.sleep(1.5)
                        continue

                    mag_match = re.search(
                        r"magnet:\?xt=urn:btih:[a-zA-Z0-9]{32,40}",
                        detail_html,
                        re.I,
                    )
                    if mag_match:
                        magnet = mag_match.group(0)
                        cur = conn.cursor()
                        cur.execute(
                            """
                            INSERT OR IGNORE INTO torrents (magnet, title, link, board_id, reg_date)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                magnet,
                                title,
                                detail_url,
                                board,
                                datetime.now(timezone.utc).isoformat(),
                            ),
                        )
                        if cur.rowcount > 0:
                            new_count += 1
                            log(f"   ➕ 신규 추가 [{board}]: {title[:40]}")

                    time.sleep(DETAIL_DELAY_SECONDS + random.uniform(0.2, 0.6))
            except Exception as e:
                log(f"⚠️ 게시판 {board} 처리 중 오류: {e}")
                continue

    conn.commit()
    log(f"📊 신규 데이터 추가: {new_count}개")

    balanced_items = []
    cur = conn.cursor()
    for b_id in BOARD_LIST:
        cur.execute(
            """
            SELECT * FROM torrents
            WHERE board_id = ?
            ORDER BY rss_applied ASC, reg_date DESC
            LIMIT ?
            """,
            (b_id, MAX_ITEMS_PER_BOARD),
        )
        balanced_items.extend(cur.fetchall())

    balanced_items.sort(key=lambda x: x[4], reverse=True)

    if balanced_items:
        make_rss(balanced_items, conn)

    conn.close()


if __name__ == "__main__":
    run_full_crawler()