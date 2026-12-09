from bs4 import BeautifulSoup as bs
from seleniumbase import SB

URL = "https://014.toonkor.net"

with SB(uc=True, headless=False) as sb:
    sb.open(URL)
    sb.sleep(3)  # 리다이렉트나 동적 렌더링 대기

    print("현재 URL:", sb.get_current_url())
    print("페이지 제목:", sb.get_title())

    html = sb.get_page_source()
    soup = bs(html, "html.parser")

    items = (
        soup.select("li.section-item")
        or soup.select(".media-body")
        or soup.select(".list-item")
    )
    print(f"찾은 항목 수: {len(items)}")

    for idx, item in enumerate(items, start=1):
        a_tag = item.select_one("a")
        if not a_tag:
            continue

        title = a_tag.get_text(strip=True)
        href = a_tag.get("href", "")
        print(f"[{idx}] {title} -> {href}")