import re
import time
from urllib.parse import urljoin
from seleniumbase import SB

TARGET_URL = "https://www.sehuatang.org"
GATE_MARKERS = ("确认访问", "You are about to visit")
CHALLENGE_MARKERS = ("Just a moment...", "challenges.cloudflare.com")
FORUM_LINK_RE = re.compile(r"^forum-.+\.html(?:\?.*)?$", re.I)

# 전체 47개를 모두 돌지 않고 테스트할 개수 (전체 순회 시 None)
MAX_FORUMS = 5


def log(msg: str):
    print(msg, flush=True)


def get_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else "<NO_TITLE>"


def extract_forum_links(sb, base_url: str) -> list[str]:
    raw_hrefs = sb.execute_script(
        "return Array.from(document.querySelectorAll('a[href]')).map(a => a.getAttribute('href') || '');"
    ) or []

    matched = []
    for href in raw_hrefs:
        href = (href or "").strip()
        if not href:
            continue

        last_segment = href.split("/")[-1]
        if FORUM_LINK_RE.match(last_segment):
            matched.append(urljoin(base_url, href))

    return list(dict.fromkeys(matched))


def wait_if_blocked(sb, timeout: int = 20) -> str:
    html = sb.get_page_source()
    if any(k in html for k in GATE_MARKERS):
        try:
            if sb.is_element_present("div.enter-btn"):
                sb.click("div.enter-btn")
            else:
                sb.execute_script("document.querySelector('div.enter-btn, .enter-btn')?.click()")
        except Exception as e:
            log(f"[SeleniumBase-UC] 게이트 클릭 예외: {e}")

    deadline = time.time() + timeout
    while time.time() < deadline:
        html = sb.get_page_source()
        still_ch = any(c in html for c in CHALLENGE_MARKERS)
        still_gate = any(g in html for g in GATE_MARKERS)
        if not still_ch and not still_gate:
            break
        sb.sleep(2)
    return html


def inspect_current_page(sb, label: str):
    current_url = sb.get_current_url()
    html = sb.get_page_source()
    xst_count = len(sb.find_elements("a.xst"))
    thread_count = len(sb.find_elements('a[href*="thread-"]'))
    forum_links = extract_forum_links(sb, current_url)

    log(
        f"[{label}] url={current_url} | title=\"{get_title(html)}\" "
        f"| len={len(html)} | a.xst={xst_count} | thread_links={thread_count} | forum_links={len(forum_links)}"
    )
    return xst_count, thread_count, forum_links


def run_test():
    log(f"[SeleniumBase-UC] 접속 시작: {TARGET_URL}")
    with SB(uc=True, xvfb=True) as sb:
        sb.open(TARGET_URL)
        sb.sleep(5)

        html = sb.get_page_source()
        log(f"[SeleniumBase-UC] 1차 상태 | url={sb.get_current_url()} | title=\"{get_title(html)}\" | len={len(html)}")

        if any(k in html for k in GATE_MARKERS) or any(c in html for c in CHALLENGE_MARKERS):
            log("[SeleniumBase-UC] 게이트/챌린지 처리 시도")
            wait_if_blocked(sb, timeout=25)

        _, _, root_forum_links = inspect_current_page(sb, "메인 결과")
        for idx, link in enumerate(root_forum_links, 1):
            log(f"  [메인 forum {idx}] {link}")

        target_forums = root_forum_links if MAX_FORUMS is None else root_forum_links[:MAX_FORUMS]
        results = {}

        for idx, forum_url in enumerate(target_forums, 1):
            log(f"[SeleniumBase-UC] 게시판 이동 ({idx}/{len(target_forums)}): {forum_url}")
            try:
                sb.open(forum_url)
                sb.sleep(3)
                wait_if_blocked(sb, timeout=15)

                xst_count, thread_count, sub_forum_links = inspect_current_page(sb, f"게시판#{idx}")
                results[forum_url] = {
                    "a.xst": xst_count,
                    "thread_links": thread_count,
                    "forum_links": sub_forum_links,
                }
            except Exception as e:
                log(f"[SeleniumBase-UC] 게시판 이동 오류 ({forum_url}): {e}")

        return results


if __name__ == "__main__":
    run_test()