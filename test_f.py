import re
import time
from urllib.parse import urljoin
from seleniumbase import SB

TARGET_URL = "https://www.sehuatang.org"
GATE_MARKERS = ("确认访问", "You are about to visit")
CHALLENGE_MARKERS = ("Just a moment...", "challenges.cloudflare.com")
FORUM_LINK_RE = re.compile(r"^forum-.+\.html(?:\?.*)?$", re.I)
MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[a-zA-Z0-9]{32,40}", re.I)

# 테스트용 제한값 (전체 순회 시 None)
MAX_FORUMS = 3
MAX_POSTS_PER_FORUM = 10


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


def extract_post_links(sb, base_url: str) -> list[str]:
    raw_hrefs = sb.execute_script(
        "return Array.from(document.querySelectorAll('a.xst[href]')).map(a => a.getAttribute('href') || '');"
    ) or []

    post_links = []
    for href in raw_hrefs:
        href = (href or "").strip()
        if not href:
            continue
        post_links.append(urljoin(base_url, href))

    return list(dict.fromkeys(post_links))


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


def has_magnet_in_current_page(sb) -> bool:
    html = sb.get_page_source() or ""
    return bool(MAGNET_RE.search(html))


def run_test():
    log(f"[SeleniumBase-UC] 접속 시작: {TARGET_URL}")
    summary = []

    with SB(uc=True, xvfb=True) as sb:
        sb.open(TARGET_URL)
        sb.sleep(5)

        html = sb.get_page_source()
        log(f"[SeleniumBase-UC] 1차 상태 | url={sb.get_current_url()} | title=\"{get_title(html)}\" | len={len(html)}")

        if any(k in html for k in GATE_MARKERS) or any(c in html for c in CHALLENGE_MARKERS):
            log("[SeleniumBase-UC] 게이트/챌린지 처리 시도")
            wait_if_blocked(sb, timeout=25)

        root_url = sb.get_current_url()
        root_forum_links = extract_forum_links(sb, root_url)
        log(f"[메인] forum_links={len(root_forum_links)}")

        target_forums = root_forum_links if MAX_FORUMS is None else root_forum_links[:MAX_FORUMS]

        for f_idx, forum_url in enumerate(target_forums, 1):
            log(f"[포럼 {f_idx}/{len(target_forums)}] 이동: {forum_url}")
            try:
                sb.open(forum_url)
                sb.sleep(3)
                wait_if_blocked(sb, timeout=15)

                forum_current_url = sb.get_current_url()
                post_links = extract_post_links(sb, forum_current_url)
                target_posts = post_links if MAX_POSTS_PER_FORUM is None else post_links[:MAX_POSTS_PER_FORUM]
                log(f"  -> a.xst 게시물 {len(post_links)}개 발견 (검사 대상: {len(target_posts)}개)")

                for p_idx, post_url in enumerate(target_posts, 1):
                    try:
                        sb.open(post_url)
                        sb.sleep(2)
                        wait_if_blocked(sb, timeout=10)

                        has_magnet = has_magnet_in_current_page(sb)
                        log(f"    [{p_idx}/{len(target_posts)}] magnet={has_magnet} | {post_url}")

                        summary.append({
                            "forum_url": forum_url,
                            "post_url": post_url,
                            "has_magnet": has_magnet,
                        })
                    except Exception as e:
                        log(f"    [{p_idx}/{len(target_posts)}] 게시물 확인 오류 ({post_url}): {e}")

            except Exception as e:
                log(f"[포럼 {f_idx}/{len(target_forums)}] 이동 오류 ({forum_url}): {e}")

    magnet_found_count = sum(1 for item in summary if item["has_magnet"])
    forums_with_magnet = list(dict.fromkeys(
        item["forum_url"] for item in summary if item["has_magnet"]
    ))
    forums_text = ", ".join(forums_with_magnet) if forums_with_magnet else "없음"

    log(
        f"[완료] 총 검사 게시물={len(summary)}개 | magnet 포함={magnet_found_count}개 "
        f"| magnet 발견 포럼({len(forums_with_magnet)}개): {forums_text}"
    )
    return summary


if __name__ == "__main__":
    run_test()