import re
import time
from urllib.parse import urljoin
from seleniumbase import SB

TARGET_URL = "https://www.sehuatang.org"
GATE_MARKERS = ("确认访问", "You are about to visit")
CHALLENGE_MARKERS = ("Just a moment...", "challenges.cloudflare.com")
FORUM_LINK_RE = re.compile(r"^forum-.+\.html(?:\?.*)?$", re.I)


def log(msg: str):
    print(msg, flush=True)


def get_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else "<NO_TITLE>"


def extract_forum_links(sb, base_url: str) -> list[str]:
    # 브라우저 DOM에서 a[href]를 직접 읽어 JS로 동적 생성된 링크까지 확보합니다.
    raw_hrefs = sb.execute_script(
        "return Array.from(document.querySelectorAll('a[href]')).map(a => a.getAttribute('href') || '');"
    ) or []

    matched = []
    for href in raw_hrefs:
        href = href.strip()
        if not href:
            continue

        # 전체 URL 형태(.../forum-xx-1.html)와 상대 경로 형태(forum-xx-1.html)를 모두 처리합니다.
        last_segment = href.split("/")[-1]
        if FORUM_LINK_RE.match(last_segment):
            full_url = urljoin(base_url, href)
            matched.append(full_url)

    # 등장 순서를 유지하면서 중복 제거
    return list(dict.fromkeys(matched))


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

        current_url = sb.get_current_url()
        xst_count = len(sb.find_elements("a.xst"))
        thread_count = len(sb.find_elements('a[href*="thread-"]'))
        forum_links = extract_forum_links(sb, current_url)

        log(
            f"[SeleniumBase-UC] 최종 결과 | url={current_url} | title=\"{get_title(html)}\" "
            f"| len={len(html)} | a.xst={xst_count} | thread_links={thread_count} | forum_links={len(forum_links)}"
        )
        for idx, link in enumerate(forum_links, 1):
            log(f"  [{idx}] {link}")

        return forum_links


if __name__ == "__main__":
    run_test()