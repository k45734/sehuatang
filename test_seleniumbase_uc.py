import re
import time
from seleniumbase import SB

TARGET_URL = "https://www.sehuatang.org/forum-104-1.html"
GATE_MARKERS = ("确认访问", "You are about to visit")
CHALLENGE_MARKERS = ("Just a moment...", "challenges.cloudflare.com")


def log(msg: str):
    print(msg, flush=True)


def get_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else "<NO_TITLE>"


def run_test():
    log(f"[SeleniumBase-UC] 접속 시작: {TARGET_URL}")
    with SB(uc=True, xvfb=True) as sb:
        sb.open(TARGET_URL)
        sb.sleep(5)

        html = sb.get_page_source()
        log(f"[SeleniumBase-UC] 1차 상태 | url={sb.get_current_url()} | title=\"{get_title(html)}\" | len={len(html)}")

        if any(k in html for k in GATE_MARKERS):
            log("[SeleniumBase-UC] div.enter-btn 클릭 시도")
            try:
                if sb.is_element_present("div.enter-btn"):
                    sb.click("div.enter-btn")
                else:
                    sb.execute_script("document.querySelector('div.enter-btn, .enter-btn')?.click()")
            except Exception as e:
                log(f"[SeleniumBase-UC] 클릭 예외: {e}")

            deadline = time.time() + 25
            while time.time() < deadline:
                sb.sleep(2)
                html = sb.get_page_source()
                still_ch = any(c in html for c in CHALLENGE_MARKERS)
                still_gate = any(g in html for g in GATE_MARKERS)
                log(f"[SeleniumBase-UC] 대기 중 | title=\"{get_title(html)}\" | len={len(html)} | challenge={still_ch} | gate={still_gate}")
                if not still_ch and not still_gate:
                    break

        xst_count = len(sb.find_elements("a.xst"))
        thread_count = len(sb.find_elements('a[href*="thread-"]'))
        log(f"[SeleniumBase-UC] 최종 결과 | url={sb.get_current_url()} | title=\"{get_title(html)}\" | len={len(html)} | a.xst={xst_count} | thread_links={thread_count}")


if __name__ == "__main__":
    run_test()