import os
import re
import time
import sqlite3
from datetime import datetime, timezone
from bs4 import BeautifulSoup as bs
from feedgen.feed import FeedGenerator
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# --- [1] 설정 구간 ---
TARGET_DOMAIN = "https://www.sehuatang.org"
MY_DIR = os.path.dirname(os.path.realpath(__file__))
RSS_SAVE_PATH = os.path.join(MY_DIR, "rss.xml")
DB_PATH = os.path.join(MY_DIR, "sehuatang.db")
BOARD_LIST = ["104", "152", "36", "37", "2", "103"]

CHALLENGE_WAIT_SECONDS = 25
MAX_ITEMS_PER_BOARD = 15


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
        print("🔧 기존 DB 구조를 감지했습니다. rss_applied 컬럼을 추가합니다...")
        try:
            cur.execute("ALTER TABLE torrents ADD COLUMN rss_applied INTEGER DEFAULT 0")
            conn.commit()
            print("✅ DB 업그레이드 완료 (rss_applied 컬럼 추가).")
        except sqlite3.OperationalError:
            pass

    return conn


def is_challenge_page(html: str) -> bool:
    """Cloudflare 챌린지 대기 화면 여부 판별"""
    if not html:
        return True
    markers = ("Just a moment...", "challenges.cloudflare.com", "cf-browser-verification")
    return any(m in html for m in markers)


def wait_for_challenge_clear(page, timeout_sec: int = CHALLENGE_WAIT_SECONDS) -> str:
    """챌린지 화면이 사라지고 실제 콘텐츠가 나타날 때까지 대기"""
    deadline = time.time() + timeout_sec
    html = page.content()

    while time.time() < deadline:
        if not is_challenge_page(html):
            return html
        time.sleep(1.5)
        try:
            html = page.content()
        except Exception:
            pass

    return html


def fetch_html(page, url: str, wait_selector: str | None = None) -> str:
    """Playwright 페이지로 URL을 열고 챌린지 통과 후 HTML 반환"""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except PlaywrightTimeoutError:
        print(f"⚠️ 페이지 초기 로딩 타임아웃, 현재 HTML 확인 시도: {url}")

    html = wait_for_challenge_clear(page)

    if wait_selector and not is_challenge_page(html):
        try:
            page.wait_for_selector(wait_selector, timeout=8000)
            html = page.content()
        except PlaywrightTimeoutError:
            pass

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

    print(f"💾 rss.xml 업데이트 완료 (항목 {len(applied_magnets)}개)")


def run_full_crawler():
    conn = init_db()
    print(f"🚀 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} 크롤링 시작...")

    new_count = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )
        page = context.new_page()

        try:
            home_html = fetch_html(page, TARGET_DOMAIN)
            if is_challenge_page(home_html):
                print("❌ 메인 페이지에서 Cloudflare 챌린지를 통과하지 못했습니다.")
                browser.close()
                conn.close()
                return

            for board in BOARD_LIST:
                board_url = f"{TARGET_DOMAIN}/forum-{board}-1.html"
                print(f"📂 게시판 {board} 스캔 중...")
                try:
                    board_html = fetch_html(page, board_url, wait_selector="a.xst")
                    if is_challenge_page(board_html):
                        print(f"⚠️ 게시판 {board} 챌린지 미통과로 건너뜁니다.")
                        continue

                    soup = bs(board_html, "html.parser")
                    links = soup.select("a.xst")

                    for link in links[:MAX_ITEMS_PER_BOARD]:
                        title = link.get_text(strip=True)
                        href = link.get("href")
                        if not href:
                            continue

                        detail_url = href if href.startswith("http") else f"{TARGET_DOMAIN}/{href.lstrip('/')}"

                        if is_already_crawled(conn, detail_url):
                            continue

                        detail_html = fetch_html(page, detail_url)
                        if is_challenge_page(detail_html):
                            print(f"⚠️ 상세 페이지 챌린지 발생, 잠시 대기 후 스킵: {detail_url}")
                            time.sleep(2.0)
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

                        time.sleep(1.2)
                except Exception as e:
                    print(f"⚠️ 게시판 {board} 처리 중 오류: {e}")
                    continue
        finally:
            browser.close()

    conn.commit()
    print(f"📊 신규 데이터 추가: {new_count}개")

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