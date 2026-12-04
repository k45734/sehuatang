import re
import time
from camoufox.sync_api import Camoufox

TARGET_URL = "https://www.sehuatang.org/forum-104-1.html"
GATE_MARKERS = ("确认访问", "You are about to visit")
CHALLENGE_MARKERS = ("Just a moment...", "challenges.cloudflare.com")


def log(msg: str):
    print(msg, flush=True)


def get_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else "<NO_TITLE>"


def run_test():
    log(f"[Camoufox] 접속 시작: {TARGET_URL}")
    with Camoufox(headless=True) as browser:
        page = browser.new_page()
        page.set_default_timeout(20000)

        try:
            page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            log(f"[Camoufox] 초기 goto 경고: {e}")

        time.sleep(5)
        html = page.content()
        log(f"[Camoufox] 1차 상태 | url={page.url} | title=\"{get_title(html)}\" | len={len(html)}")

        if any(k in html for k in GATE_MARKERS):
            log("[Camoufox] div.enter-btn 클릭 시도")
            try:
                btn = page.locator("div.enter-btn").first
                if btn.count() > 0:
                    btn.click(timeout=5000)
                else:
                    page.evaluate("document.querySelector('div.enter-btn, .enter-btn')?.click()")
            except Exception as e:
                log(f"[Camoufox] 클릭 예외: {e}")

            deadline = time.time() + 25
            while time.time() < deadline:
                time.sleep(2)
                html = page.content()
                still_ch = any(c in html for c in CHALLENGE_MARKERS)
                still_gate = any(g in html for g in GATE_MARKERS)
                log(f"[Camoufox] 대기 중 | title=\"{get_title(html)}\" | len={len(html)} | challenge={still_ch} | gate={still_gate}")
                if not still_ch and not still_gate:
                    break

        links_count = page.locator("a.xst").count()
        thread_links = page.locator('a[href*="thread-"]').count()
        log(f"[Camoufox] 최종 결과 | url={page.url} | title=\"{get_title(html)}\" | len={len(html)} | a.xst={links_count} | thread_links={thread_links}")


if __name__ == "__main__":
    run_test()