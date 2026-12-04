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

CHALLENGE_WAIT_SECONDS = 20
CHALLENGE_MAX_RETRIES = 2
BOARD_DELAY_SECONDS = 3.5
DETAIL_DELAY_SECONDS = 1.5
MAX_ITEMS_PER_BOARD = 15
SAVE_DEBUG_HTML_ON_EMPTY = True

CHALLENGE_MARKERS = (
    "Just a moment...",
    "Checking your browser",
    "challenges.cloudflare.com",
    "cf-browser-verification",
)

GATE_MARKERS = (
    "确认访问",
    "You are about to visit",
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


def find_challenge_markers(html: str) -> list[str]:
    """감지된 Cloudflare 챌린지 단서 목록 반환"""
    if not html:
        return ["<EMPTY_HTML>"]
    return [m for m in CHALLENGE_MARKERS if m in html]


def is_gate_page(html: str) -> bool:
    """'确认访问 / You are about to visit' 중간 확인 화면 여부"""
    if not html:
        return False
    return any(m in html for m in GATE_MARKERS)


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
    page.set_default_timeout(15000)
    return browser, context, page


def wait_for_challenge_clear(page, timeout_sec: int = CHALLENGE_WAIT_SECONDS) -> str:
    """챌린지 화면이 사라지고 실제 콘텐츠가 나타날 때까지 대기"""
    deadline = time.time() + timeout_sec
    html = page.content()

    while time.time() < deadline:
        if not find_challenge_markers(html):
            return html
        time.sleep(1.5)
        try:
            html = page.content()
        except Exception as e:
            log(f"   [DEBUG] 페이지 본문 조회 중 일시 오류: {e}")

    return html


def click_gate_if_present(page, html: str) -> str:
    """'确认访问 / Continue' (div.enter-btn) 중간 확인 화면 통과"""
    if not is_gate_page(html):
        return html

    log("   [DEBUG] 중간 확인 화면('div.enter-btn') 감지 → 통과 시도")
    before_cookies = len(page.context.cookies())

    try:
        page.wait_for_selector("div.enter-btn", state="visible", timeout=10000)
        time.sleep(1.0)
        btn = page.locator("div.enter-btn").first
        btn.click(timeout=5000)
        log(f"   [DEBUG] div.enter-btn 클릭 완료 (클릭 전 cookies={before_cookies})")
    except Exception as e:
        log(f"   [DEBUG] 일반 클릭 실패({e}), JS 클릭 시도...")
        try:
            page.evaluate("""() => {
                const btn = document.querySelector('div.enter-btn, .enter-btn');
                if (btn) btn.click();
            }""")
            log("   [DEBUG] JS 클릭 호출 완료")
        except Exception as je:
            log(f"   [DEBUG] JS 클릭도 실패: {je}")

    deadline = time.time() + 15
    while time.time() < deadline:
        time.sleep(1.0)
        try:
            current_html = page.content()
        except Exception:
            continue
        if not find_challenge_markers(current_html) and not is_gate_page(current_html):
            break

    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except PlaywrightTimeoutError:
        pass

    final_html = wait_for_challenge_clear(page, timeout_sec=CHALLENGE_WAIT_SECONDS)
    after_cookies = len(page.context.cookies())
    log(
        f"   [DEBUG] 확인 통과 후 | url={page.url} | title=\"{get_page_title(final_html)}\" "
        f"| cookies={before_cookies}->{after_cookies} | len={len(final_html)}"
    )
    return final_html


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
    """챌린지 재시도, 중간 확인 클릭 및 디버그 로그를 포함한 HTML 로드"""
    status_code = None

    for attempt in range(0, max_retries + 1):
        log(f"   [DEBUG] {label} 요청 시도 {attempt + 1}/{max_retries + 1}: {url}")

        try:
            if attempt == max_retries:
                log("   [DEBUG] 새 브라우저 컨텍스트 재생성...")
                try:
                    context.close()
                    browser.close()
                except Exception:
                    pass
                browser, context, page = create_browser_session(playwright)

            response = page.goto(url, wait_until="domcontentloaded", timeout=25000)
            status_code = response.status if response else None
        except PlaywrightTimeoutError:
            log(f"   [DEBUG] 초기 로딩 타임아웃 발생 ({url}), 현재 DOM 상태 확인")
        except Exception as e:
            log(f"   [DEBUG] 페이지 이동 중 예외 발생: {e}")

        html = wait_for_challenge_clear(page, timeout_sec=CHALLENGE_WAIT_SECONDS)
        title = get_page_title(html)
        markers = find_challenge_markers(html)
        cookie_count = len(context.cookies())

        log(
            f"   [DEBUG] 응답 요약 | status={status_code} | title=\"{title}\" "
            f"| cookies={cookie_count} | len={len(html)} | markers={markers if markers else 'NONE'}"
        )

        if not markers:
            html = click_gate_if_present(page, html)
            if wait_selector:
                try:
                    page.wait_for_selector(wait_selector, timeout=8000)
                    html = page.content()
                    log(f"   [DEBUG] 셀렉터 '{wait_selector}' 확인 완료")
                except PlaywrightTimeoutError:
                    log(f"   [DEBUG] 셀렉터 '{wait_selector}' 대기 시간 초과 (현재 HTML로 진행)")
            return html, browser, context, page

        if attempt < max_retries:
            backoff = 2.5 + random.uniform(0.5, 1.5)
            log(f"   [DEBUG] 챌린지 미해제 → {backoff:.1f}초 대기 후 재시도")
            time.sleep(backoff)

    return html, browser, context, page


def save_debug_board_html(board: str, html: str, soup: bs):
    """200 응답이지만 링크가 0개일 때 분석용 HTML 저장 및 요약 출력"""
    if SAVE_DEBUG_HTML_ON_EMPTY:
        debug_path = os.path.join(MY_DIR, f"debug_board_{board}.html")
        with open(debug_path, "w", encoding="utf-8") as f:
            f.write(html)
        log(f"   [DEBUG] 디버그 HTML 저장 완료: {debug_path} (길이={len(html)})")

    sample_hrefs = [a.get("href") for a in soup.select("a")[:10]]
    body_text = re.sub(r"\s+", " ", soup.body.get_text(" ", strip=True))[:250] if soup.body else ""
    log(f"   [DEBUG] 샘플 링크 10개: {sample_hrefs}")
    log(f"   [DEBUG] 본문 텍스트 일부: {body_text}")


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
    log(f"🚀 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} 크롤링 시작...")

    new_count = 0

    with sync_playwright() as p:
        browser, context, page = create_browser_session(p)

        try:
            log("🏠 메인 페이지 초기 접속 및 세션 확보...")
            home_html, browser, context, page = fetch_html_with_retry(
                p,
                browser,
                context,
                page,
                TARGET_DOMAIN,
                max_retries=CHALLENGE_MAX_RETRIES,
                label="메인",
            )
            if find_challenge_markers(home_html):
                log("❌ 메인 페이지에서 Cloudflare 챌린지를 통과하지 못했습니다.")
                return

            total_boards = len(BOARD_LIST)
            for idx, board in enumerate(BOARD_LIST):
                if idx > 0:
                    delay = BOARD_DELAY_SECONDS + random.uniform(0.5, 1.5)
                    log(f"⏳ 다음 게시판 이동 전 {delay:.1f}초 대기...")
                    time.sleep(delay)

                board_url = f"{TARGET_DOMAIN}/forum-{board}-1.html"
                log(f"📂 게시판 {board} 스캔 중... [{idx + 1}/{total_boards}]")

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
                    if find_challenge_markers(board_html):
                        log(f"⚠️ 게시판 {board} 챌린지 미통과로 건너뜁니다.")
                        continue

                    soup = bs(board_html, "html.parser")
                    links = soup.select("a.xst")
                    log(f"   [DEBUG] 게시판 {board} 게시글 링크 {len(links)}개 감지 (상위 {MAX_ITEMS_PER_BOARD}개 확인)")

                    if len(links) == 0:
                        save_debug_board_html(board, board_html, soup)
                        continue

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
                        if find_challenge_markers(detail_html):
                            log(f"⚠️ 상세 페이지 챌린지 발생, 스킵: {detail_url}")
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
        finally:
            try:
                context.close()
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass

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