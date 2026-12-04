import os
import re
import time
import random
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

CHALLENGE_WAIT_SECONDS = 35
CHALLENGE_MAX_RETRIES = 2
BOARD_DELAY_SECONDS = 4.0
DETAIL_DELAY_SECONDS = 1.5
MAX_ITEMS_PER_BOARD = 15

CHALLENGE_MARKERS = (
    "Just a moment...",
    "Checking your browser",
    "challenges.cloudflare.com",
    "cf-browser-verification",
)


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


def get_page_title(html: str) -> str:
    """HTML에서 title 문자열 추출"""
    if not html:
        return "<EMPTY>"
    match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if not match:
        return "<NO_TITLE>"
    return re.sub(r"\s+", " ", match.group(1)).strip()


def find_challenge_markers(html: str) -> list[str]:
    """감지된 Cloudflare 챌린지 단서 목록 반환"""
    if not html:
        return ["<EMPTY_HTML>"]
    return [m for m in CHALLENGE_MARKERS if m in html]


def is_challenge_page(html: str) -> bool:
    """Cloudflare 챌린지 대기 화면 여부 판별"""
    return len(find_challenge_markers(html)) > 0


def create_browser_session(playwright):
    """새 브라우저 및 컨텍스트 생성"""
    browser = playwright.chromium.launch(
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
    return browser, context, page


def wait_for_challenge_clear(page, timeout_sec: int = CHALLENGE_WAIT_SECONDS) -> str:
    """챌린지 화면이 사라지고 실제 콘텐츠가 나타날 때까지 대기"""
    deadline = time.time() + timeout_sec
    html = page.content()

    while time.time() < deadline:
        if not is_challenge_page(html):
            return html
        time.sleep(2.0)
        try:
            html = page.content()
        except Exception as e:
            print(f"   [DEBUG] 페이지 본문 조회 중 일시 오류: {e}")

    return html


def fetch_html_with_retry(
    playwright,
    browser,
    context,
    page,
    url: str,
    wait_selector: str | None = None,
    max_retries: int = CHALLENGE_MAX_RETRIES,
    label: str = "페이지",
):
    """챌린지 재시도 및 디버그 로그를 포함한 HTML 로드"""
    status_code = None

    for attempt in range(0, max_retries + 1):
        print(f"   [DEBUG] {label} 요청 시도 {attempt + 1}/{max_retries + 1}: {url}")

        try:
            if attempt == 0:
                response = page.goto(url, wait_until="domcontentloaded", timeout=35000)
                status_code = response.status if response else None
            else:
                # 2차 시도부터는 새로고침 후 대기, 마지막 시도 직전에는 새 컨텍스트로 전환
                if attempt == max_retries:
                    print("   [DEBUG] 챌린지 지속으로 새 브라우저 컨텍스트 재생성...")
                    try:
                        context.close()
                        browser.close()
                    except Exception:
                        pass
                    browser, context, page = create_browser_session(playwright)
                    response = page.goto(url, wait_until="domcontentloaded", timeout=35000)
                    status_code = response.status if response else None
                else:
                    print("   [DEBUG] 챌린지 재시도를 위해 페이지 새로고침 수행...")
                    response = page.reload(wait_until="domcontentloaded", timeout=35000)
                    status_code = response.status if response else None
        except PlaywrightTimeoutError:
            print(f"   [DEBUG] 초기 로딩 타임아웃 발생 ({url}), 현재 DOM 상태 확인")
        except Exception as e:
            print(f"   [DEBUG] 페이지 이동 중 예외 발생: {e}")

        html = wait_for_challenge_clear(page, timeout_sec=CHALLENGE_WAIT_SECONDS)
        title = get_page_title(html)
        markers = find_challenge_markers(html)
        cookie_count = len(context.cookies())

        print(
            f"   [DEBUG] 응답 요약 | status={status_code} | title=\"{title}\" "
            f"| cookies={cookie_count} | markers={markers if markers else 'NONE'}"
        )

        if not markers:
            if wait_selector:
                try:
                    page.wait_for_selector(wait_selector, timeout=10000)
                    html = page.content()
                    print(f"   [DEBUG] 셀렉터 '{wait_selector}' 확인 완료")
                except PlaywrightTimeoutError:
                    print(f"   [DEBUG] 셀렉터 '{wait_selector}' 대기 시간 초과 (현재 HTML로 진행)")
            return html, browser, context, page

        if attempt < max_retries:
            backoff = 3.0 + random.uniform(0.5, 2.0)
            print(f"   [DEBUG] 챌린지 미해제 → {backoff:.1f}초 대기 후 재시도")
            time.sleep(backoff)

    return html, browser, context, page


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
        browser, context, page = create_browser_session(p)

        try:
            print("🏠 메인 페이지 초기 접속 및 세션 확보...")
            home_html, browser, context, page = fetch_html_with_retry(
                p,
                browser,
                context,
                page,
                TARGET_DOMAIN,
                max_retries=CHALLENGE_MAX_RETRIES,
                label="메인",
            )
            if is_challenge_page(home_html):
                print("❌ 메인 페이지에서 Cloudflare 챌린지를 통과하지 못했습니다.")
                return

            for idx, board in enumerate(BOARD_LIST):
                if idx > 0:
                    delay = BOARD_DELAY_SECONDS + random.uniform(0.5, 2.0)
                    print(f"⏳ 다음 게시판 이동 전 {delay:.1f}초 대기...")
                    time.sleep(delay)

                board_url = f"{TARGET_DOMAIN}/forum-{board}-1.html"
                print(f"📂 게시판 {board} 스캔 중...")

                try:
                    board_html, browser, context, page = fetch_html_with_retry(
                        p,
                        browser,
                        context,
                        page,
                        board_url,
                        wait_selector="a.xst",
                        max_retries=CHALLENGE_MAX_RETRIES,
                        label=f"게시판 {board}",
                    )
                    if is_challenge_page(board_html):
                        print(f"⚠️ 게시판 {board} 챌린지 미통과로 건너뜁니다.")
                        continue

                    soup = bs(board_html, "html.parser")
                    links = soup.select("a.xst")
                    print(f"   [DEBUG] 게시판 {board} 게시글 링크 {len(links)}개 감지 (상위 {MAX_ITEMS_PER_BOARD}개 확인)")

                    for link in links[:MAX_ITEMS_PER_BOARD]:
                        title = link.get_text(strip=True)
                        href = link.get("href")
                        if not href:
                            continue

                        detail_url = href if href.startswith("http") else f"{TARGET_DOMAIN}/{href.lstrip('/')}"

                        if is_already_crawled(conn, detail_url):
                            continue

                        detail_html, browser, context, page = fetch_html_with_retry(
                            p,
                            browser,
                            context,
                            page,
                            detail_url,
                            max_retries=1,
                            label=f"상세({board})",
                        )
                        if is_challenge_page(detail_html):
                            print(f"⚠️ 상세 페이지 챌린지 발생, 스킵: {detail_url}")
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
                                print(f"   ➕ 신규 추가 [{board}]: {title[:40]}")

                        time.sleep(DETAIL_DELAY_SECONDS + random.uniform(0.2, 0.8))
                except Exception as e:
                    print(f"⚠️ 게시판 {board} 처리 중 오류: {e}")
                    continue
        finally:
            try:
                context.close()
                browser.close()
            except Exception:
                pass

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