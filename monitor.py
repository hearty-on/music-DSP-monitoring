import os
import re
import json
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin, quote

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
import gspread
from google.oauth2.service_account import Credentials

# ---------------------------------------------------------
# 1. 기본 설정 및 상수
# ---------------------------------------------------------
KST = timezone(timedelta(hours=9))
SPREADSHEET_URL = os.environ.get("SPREADSHEET_URL", "")
GCP_SA_JSON = os.environ.get("GCP_SA_JSON", "")

SHEET_EXPOSURE = "노출 기록"
SHEET_SHARE = "유통사별 점유율"
SHEET_RAW = "검증 원본"

DISTRIBUTOR_GROUPS = [
    "카카오엔터테인먼트",
    "지니뮤직 (+ STONE MUSIC)",
    "NHN 벅스",
    "Dreamus",
    "YG PLUS",
    "Sony Music",
    "워너뮤직 / ADA",
    "Universal Music Group",
    "기타",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}

TOTAL_SLOTS = 26

# 색상 정의 (0~1 RGB)
COLOR_HEADER_BLUE = {"red": 0.247, "green": 0.451, "blue": 0.725}   # 진한 파란색 헤더
COLOR_HEADER_TEXT = {"red": 1.0, "green": 1.0, "blue": 1.0}       # 흰색 글자
COLOR_LIGHT_GRAY_1 = {"red": 0.937, "green": 0.937, "blue": 0.937}  # 구글 시트 '연한 회색 1' (#efefef)
COLOR_WHITE = {"red": 1.0, "green": 1.0, "blue": 1.0}
COLOR_BLACK = {"red": 0.0, "green": 0.0, "blue": 0.0}

WEEKDAYS_KO = ["월", "화", "수", "목", "금", "토", "일"]


# ---------------------------------------------------------
# 2. 유틸리티: 시간/회차, 유통사 분류, 포맷팅
# ---------------------------------------------------------
def get_run_meta():
    now_kst = datetime.now(KST)
    date_str = now_kst.strftime("%Y-%m-%d")
    time_str = now_kst.strftime("%Y-%m-%d %H:%M:%S")
    round_str = "12:00" if now_kst.hour < 15 else "18:00"
    weekday_ko = WEEKDAYS_KO[now_kst.weekday()]
    display_date = f"{now_kst.month}/{now_kst.day}({weekday_ko})\n{round_str}"

    target_hour = 12 if round_str == "12:00" else 18
    target_dt = now_kst.replace(hour=target_hour, minute=0, second=0, microsecond=0)
    diff_min = (now_kst - target_dt).total_seconds() / 60.0
    delay_flag = "정시" if abs(diff_min) <= 15 else f"지연 ({int(diff_min)}분)"

    return date_str, round_str, display_date, time_str, delay_flag


def classify_distributor(raw_dist: str) -> str:
    if not raw_dist or raw_dist == "미확인":
        return "미확인"

    d = raw_dist.lower().replace(" ", "")

    if "카카오엔터테인먼트" in d or "kakaoentertainment" in d or "카카오" in d:
        return "카카오엔터테인먼트"
    if "지니뮤직" in d or "stonemusic" in d or "스톤뮤직" in d or "geniemusic" in d:
        return "지니뮤직 (+ STONE MUSIC)"
    if "nhn벅스" in d or "벅스" in d or "nhnbugs" in d:
        return "NHN 벅스"
    if "dreamus" in d or "드림어스" in d:
        return "Dreamus"
    if "ygplus" in d or "yg플러스" in d:
        return "YG PLUS"
    if "sonymusic" in d or "소니뮤직" in d:
        return "Sony Music"
    if "워너뮤직" in d or "warnermusic" in d or "ada" in d:
        return "워너뮤직 / ADA"
    if "universalmusic" in d or "유니버설뮤직" in d or "유니버셜뮤직" in d:
        return "Universal Music Group"

    return "기타"


def is_kakao_ent(raw_dist: str) -> bool:
    return classify_distributor(raw_dist) == "카카오엔터테인먼트"


def format_album_cell(artist: str, album_type: str, title_track: str, album_name: str) -> str:
    if not artist or artist == "미확인":
        return "미확인"
    base = f"{artist} {album_type} {title_track}".strip()
    if any(k in album_type for k in ["OST", "옴니버스"]):
        return f"{base} [{album_name}]"
    return base


# ---------------------------------------------------------
# 3. 멜론 상세 페이지 & 타임라인 기반 정규화
# ---------------------------------------------------------
def search_melon_album_url(artist: str, album_name: str) -> str | None:
    query = quote(f"{artist} {album_name}".strip())
    search_url = f"https://www.melon.com/search/album/index.htm?q={query}"
    try:
        res = requests.get(search_url, headers=HEADERS, timeout=10)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")
        link = soup.select_one("a[href*='goAlbumDetail']")
        if link:
            m = re.search(r"goAlbumDetail\('(\d+)'\)", link.get("href", ""))
            if m:
                return f"https://www.melon.com/album/detail.htm?albumId={m.group(1)}"
    except Exception:
        pass
    return None


def get_representative_title_from_timeline(artist_id: str, album_id: str) -> str | None:
    """타이틀곡이 2개 이상일 때 아티스트 페이지 타임라인의 대표 타이틀곡 1곡 추출"""
    if not artist_id:
        return None
    url = f"https://www.melon.com/artist/timeline.htm?artistId={artist_id}"
    try:
        res = requests.get(url, headers=HEADERS, timeout=10)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")
        for card in soup.select("li, div.entry"):
            if f"goAlbumDetail('{album_id}')" in str(card):
                song_el = card.select_one("a[href*='playSong'], .ellipsis.rank01 a, .song_name")
                if song_el:
                    return song_el.get_text(strip=True)
    except Exception:
        pass
    return None


def fetch_melon_album_detail(melon_url: str) -> dict:
    result = {
        "artist": "미확인",
        "album_name": "미확인",
        "album_type": "미확인",
        "title_track": "미확인",
        "distributor": "미확인",
        "melon_url": melon_url or "",
        "status": "미확인",
    }
    if not melon_url:
        return result

    try:
        res = requests.get(melon_url, headers=HEADERS, timeout=12)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")

        type_el = soup.select_one(".entry .info .gubun")
        if type_el:
            result["album_type"] = type_el.get_text(strip=True).strip("[]")

        name_el = soup.select_one(".entry .info .song_name")
        if name_el:
            for hidden in name_el.select(".none"):
                hidden.decompose()
            result["album_name"] = name_el.get_text(" ", strip=True)

        artist_els = soup.select(".entry .info .artist a.artist_name")
        if artist_els:
            result["artist"] = ", ".join(a.get_text(strip=True) for a in artist_els)
            first_href = artist_els[0].get("href", "")
            artist_id_match = re.search(r"goArtistDetail\('(\d+)'\)", first_href)
            artist_id = artist_id_match.group(1) if artist_id_match else ""
        else:
            artist_id = ""

        for dt in soup.select(".entry .meta dl.list dt"):
            if "발매사" in dt.get_text():
                dd = dt.find_next_sibling("dd")
                if dd:
                    result["distributor"] = dd.get_text(strip=True)
                    break

        title_songs = []
        for tr in soup.select("table tbody tr"):
            if tr.select_one(".bullet_icons.title, span[title='타이틀 곡']"):
                a = tr.select_one(".wrap_song_info .rank01 a")
                if a:
                    title_songs.append(a.get_text(strip=True))

        if len(title_songs) == 1:
            result["title_track"] = title_songs[0]
        elif len(title_songs) > 1:
            album_id_match = re.search(r"albumId=(\d+)", melon_url)
            album_id = album_id_match.group(1) if album_id_match else ""
            rep = get_representative_title_from_timeline(artist_id, album_id)
            result["title_track"] = rep if rep else title_songs[0]
        else:
            first_song = soup.select_one("table tbody tr .wrap_song_info .rank01 a")
            if first_song:
                result["title_track"] = first_song.get_text(strip=True)

        if result["artist"] != "미확인" and result["distributor"] != "미확인":
            result["status"] = "확인완료"
    except Exception:
        result["status"] = "접속실패"

    return result


# ---------------------------------------------------------
# 4. 4개 플랫폼 웹 메인 최신앨범 수집 (Playwright)
# ---------------------------------------------------------
def pad_items(items: list[dict], platform: str, count: int) -> list[dict]:
    while len(items) < count:
        items.append({
            "platform": platform,
            "slot": len(items) + 1,
            "raw_artist": "",
            "raw_album": "",
            "platform_url": "",
            "melon_url": "",
        })
    return items[:count]


def scrape_melon_main(page) -> list[dict]:
    items = []
    try:
        page.goto("https://www.melon.com/", wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1500)
        cards = page.locator(".new_album .list_wrap ul li").all()[:6]
        for idx, card in enumerate(cards, start=1):
            html = card.inner_html()
            m = re.search(r"goAlbumDetail\('(\d+)'\)", html)
            album_url = f"https://www.melon.com/album/detail.htm?albumId={m.group(1)}" if m else ""
            title = card.locator(".ellipsis.album_name, .title").first.inner_text().strip() if card.locator(".ellipsis.album_name, .title").count() else ""
            artist = card.locator(".ellipsis.artist, .artist").first.inner_text().strip() if card.locator(".ellipsis.artist, .artist").count() else ""
            items.append({
                "platform": "멜론",
                "slot": idx,
                "raw_artist": artist,
                "raw_album": title,
                "platform_url": album_url,
                "melon_url": album_url,
            })
    except Exception as e:
        print(f"[멜론 수집 오류] {e}")
    return pad_items(items, "멜론", 6)


def scrape_genie_main(page) -> list[dict]:
    items = []
    try:
        page.goto("https://www.genie.co.kr/", wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1500)
        cards = page.locator(".newest-list .list-album li, .list-wrap .list-album li").all()[:6]
        for idx, card in enumerate(cards, start=1):
            html = card.inner_html()
            m = re.search(r"fnViewAlbumLayer\('(\d+)'\)", html)
            album_url = f"https://www.genie.co.kr/detail/albumInfo?axnm={m.group(1)}" if m else ""
            title = card.locator(".album-title, .title").first.inner_text().strip() if card.locator(".album-title, .title").count() else ""
            artist = card.locator(".artist").first.inner_text().strip() if card.locator(".artist").count() else ""
            items.append({
                "platform": "지니",
                "slot": idx,
                "raw_artist": artist,
                "raw_album": title,
                "platform_url": album_url,
                "melon_url": "",
            })
    except Exception as e:
        print(f"[지니 수집 오류] {e}")
    return pad_items(items, "지니", 6)


def scrape_bugs_main(page) -> list[dict]:
    items = []
    try:
        page.goto("https://music.bugs.co.kr/", wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1500)
        cards = page.locator(".newAlbum .albumList li, section.newestAlbum .albumList li").all()[:6]
        for idx, card in enumerate(cards, start=1):
            link = card.locator("a[href*='/album/']").first
            href = link.get_attribute("href") if link.count() else ""
            album_url = urljoin("https://music.bugs.co.kr", href) if href else ""
            title = card.locator(".albumTitle a, .title a").first.inner_text().strip() if card.locator(".albumTitle a, .title a").count() else ""
            artist = card.locator(".artistTitle a, .artist a").first.inner_text().strip() if card.locator(".artistTitle a, .artist a").count() else ""
            items.append({
                "platform": "벅스",
                "slot": idx,
                "raw_artist": artist,
                "raw_album": title,
                "platform_url": album_url,
                "melon_url": "",
            })
    except Exception as e:
        print(f"[벅스 수집 오류] {e}")
    return pad_items(items, "벅스", 6)


def scrape_flo_main(page) -> list[dict]:
    """
    FLO: 최신음악 종합 첫 화면에서 왼쪽 4열(5번째 열 제외) 8개
    순서: (1열 위, 1열 아래, 2열 위, 2열 아래, 3열 위, 3열 아래, 4열 위, 4열 아래)
    """
    items = []
    try:
        page.goto("https://www.music-flo.com/", wait_until="networkidle", timeout=25000)
        page.wait_for_timeout(2000)
        raw_cards = page.locator(".thumbnail_list .thumbnail_item, .section_new_music li").all()

        order_indices = [0, 5, 1, 6, 2, 7, 3, 8]
        slot = 1
        for i in order_indices:
            if i >= len(raw_cards):
                break
            card = raw_cards[i]
            link = card.locator("a[href*='/album/']").first
            href = link.get_attribute("href") if link.count() else ""
            album_url = urljoin("https://www.music-flo.com", href) if href else ""
            title = card.locator(".title, .album_name").first.inner_text().strip() if card.locator(".title, .album_name").count() else ""
            artist = card.locator(".artist").first.inner_text().strip() if card.locator(".artist").count() else ""
            items.append({
                "platform": "FLO",
                "slot": slot,
                "raw_artist": artist,
                "raw_album": title,
                "platform_url": album_url,
                "melon_url": "",
            })
            slot += 1
    except Exception as e:
        print(f"[FLO 수집 오류] {e}")
    return pad_items(items, "FLO", 8)


# ---------------------------------------------------------
# 5. 구글 스프레드시트 연결 및 시트별 서식/레이아웃 빌더
# ---------------------------------------------------------
def get_spreadsheet():
    creds_dict = json.loads(GCP_SA_JSON)
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    client = gspread.authorize(creds)
    return client.open_by_url(SPREADSHEET_URL)


def ensure_worksheets(ss):
    worksheets = {}
    for title in [SHEET_EXPOSURE, SHEET_SHARE, SHEET_RAW]:
        try:
            ws = ss.worksheet(title)
        except gspread.WorksheetNotFound:
            ws = ss.add_worksheet(title=title, rows=2000, cols=16)
        worksheets[title] = ws
    return worksheets


def _border(style="SOLID"):
    return {"style": style, "color": COLOR_BLACK}


def _grid_range(sheet_id, r0, r1, c0, c1):
    return {
        "sheetId": sheet_id,
        "startRowIndex": r0,
        "endRowIndex": r1,
        "startColumnIndex": c0,
        "endColumnIndex": c1,
    }


def init_exposure_sheet_header(ss, ws):
    """시트 1(노출 기록) 상단 타이틀 및 파란색 헤더 레이아웃 초기화"""
    sid = ws.id
    # 1행: 제목, 2행: 컬럼 헤더 (A~H 좌측 3사, I 빈칸, J~L 우측 FLO)
    values = [
        ["■ POC별 최신앨범 노출현황 (모바일 1면 기준)", "", "", "", "", "", "", "", "", "", "", ""],
        ["일자", "멜론 (1면 6개)", "", "지니 (1면 6개)", "", "벅스 (1면 6개)", "", "노출 점유", "", "FLO (상위 8개)", "", "노출 점유"],
    ]
    ws.update("A1:L2", values, value_input_option="USER_ENTERED")

    requests_body = [
        # 병합 해제 방지용 병합 요청 (헤더)
        {"mergeCells": {"range": _grid_range(sid, 1, 2, 1, 3), "mergeType": "MERGE_ALL"}},   # B2:C2 멜론
        {"mergeCells": {"range": _grid_range(sid, 1, 2, 3, 5), "mergeType": "MERGE_ALL"}},   # D2:E2 지니
        {"mergeCells": {"range": _grid_range(sid, 1, 2, 5, 7), "mergeType": "MERGE_ALL"}},   # F2:G2 벅스
        {"mergeCells": {"range": _grid_range(sid, 1, 2, 9, 11), "mergeType": "MERGE_ALL"}},  # J2:K2 FLO
        # 전체 시트 기본 폰트 Arial 9
        {
            "repeatCell": {
                "range": {"sheetId": sid},
                "cell": {
                    "userEnteredFormat": {
                        "textFormat": {"fontFamily": "Arial", "fontSize": 9, "foregroundColor": COLOR_BLACK},
                        "verticalAlignment": "MIDDLE",
                    }
                },
                "fields": "userEnteredFormat(textFormat,verticalAlignment)",
            }
        },
        # 1행 타이틀 볼드
        {
            "repeatCell": {
                "range": _grid_range(sid, 0, 1, 0, 12),
                "cell": {
                    "userEnteredFormat": {
                        "textFormat": {"fontFamily": "Arial", "fontSize": 9, "bold": True, "foregroundColor": COLOR_BLACK},
                    }
                },
                "fields": "userEnteredFormat.textFormat",
            }
        },
        # 2행 파란색 헤더 (A2:H2, J2:L2)
        {
            "repeatCell": {
                "range": _grid_range(sid, 1, 2, 0, 8),
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": COLOR_HEADER_BLUE,
                        "horizontalAlignment": "CENTER",
                        "verticalAlignment": "MIDDLE",
                        "textFormat": {"fontFamily": "Arial", "fontSize": 9, "bold": True, "foregroundColor": COLOR_HEADER_TEXT},
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,verticalAlignment,textFormat)",
            }
        },
        {
            "repeatCell": {
                "range": _grid_range(sid, 1, 2, 9, 12),
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": COLOR_HEADER_BLUE,
                        "horizontalAlignment": "CENTER",
                        "verticalAlignment": "MIDDLE",
                        "textFormat": {"fontFamily": "Arial", "fontSize": 9, "bold": True, "foregroundColor": COLOR_HEADER_TEXT},
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,verticalAlignment,textFormat)",
            }
        },
        # 헤더 테두리
        {
            "updateBorders": {
                "range": _grid_range(sid, 1, 2, 0, 8),
                "top": _border("SOLID"), "bottom": _border("SOLID"),
                "left": _border("SOLID"), "right": _border("SOLID"),
                "innerVertical": _border("SOLID"),
            }
        },
        {
            "updateBorders": {
                "range": _grid_range(sid, 1, 2, 9, 12),
                "top": _border("SOLID"), "bottom": _border("SOLID"),
                "left": _border("SOLID"), "right": _border("SOLID"),
                "innerVertical": _border("SOLID"),
            }
        },
        # 열 너비 세팅
        *[
            {
                "updateDimensionProperties": {
                    "range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": col_idx, "endIndex": col_idx + 1},
                    "properties": {"pixelSize": px},
                    "fields": "pixelSize",
                }
            }
            for col_idx, px in [
                (0, 78),   # A: 일자
                (1, 220),  # B: 멜론 앨범
                (2, 125),  # C: 멜론 유통사
                (3, 220),  # D: 지니 앨범
                (4, 125),  # E: 지니 유통사
                (5, 220),  # F: 벅스 앨범
                (6, 125),  # G: 벅스 유통사
                (7, 72),   # H: 노출 점유(3사)
                (8, 20),   # I: 구분 빈 열
                (9, 220),  # J: FLO 앨범
                (10, 125), # K: FLO 유통사
                (11, 72),  # L: 노출 점유(FLO)
            ]
        ],
    ]
    ss.batch_update({"requests": requests_body})


def find_or_allocate_exposure_block_row(ws, display_date: str) -> int:
    """
    동일 날짜·회차 블록이 이미 있으면 해당 시작 행(1-based)을 반환(중복 방지 갱신),
    없으면 마지막 블록 아래(2행 띄움 포함 8행 간격)에 새 블록 시작 행을 반환.
    """
    col_a = ws.col_values(1)
    if len(col_a) <= 1:
        return 3  # 헤더 다음 첫 데이터 행 (3행)

    for idx, val in enumerate(col_a, start=1):
        if idx >= 3 and val.strip() == display_date.strip():
            return idx

    # 마지막 데이터가 있는 행 기준 다음 블록 시작 위치 계산
    col_j = ws.col_values(10)
    last_row = max(len(col_a), len(col_j))
    if last_row < 3:
        return 3

    # 3행부터 8행 단위로 정렬 (3, 11, 19, 27...)
    offset = (last_row - 3) // 8 + 1
    return 3 + offset * 8


def write_exposure_block(ss, ws, display_date: str, normalized: dict):
    """이미지 레이아웃과 동일한 회차별 8행 블록 기록 및 스타일링(Arial 9, 카카오엔터 연한 회색 1)"""
    sid = ws.id
    all_a = ws.col_values(1)
    if len(all_a) == 0 or "POC별" not in all_a[0]:
        init_exposure_sheet_header(ss, ws)

    start_row_1based = find_or_allocate_exposure_block_row(ws, display_date)
    r0 = start_row_1based - 1  # 0-based

    # 카카오엔터 점유율 계산 (좌측 3사 18구좌 기준, 우측 FLO 8구좌 기준)
    left_kakao = sum(
        1 for plat in ["멜론", "지니", "벅스"]
        for d in normalized[plat]
        if d["status"] == "확인완료" and is_kakao_ent(d["distributor"])
    )
    flo_kakao = sum(
        1 for d in normalized["FLO"]
        if d["status"] == "확인완료" and is_kakao_ent(d["distributor"])
    )
    left_pct = f"{round((left_kakao / 18) * 100)}%"
    flo_pct = f"{round((flo_kakao / 8) * 100)}%"

    # 8행 x 12열(A~L) 데이터 매트릭스 생성
    block_values = []
    for i in range(8):
        if i < 6:
            m = normalized["멜론"][i]
            g = normalized["지니"][i]
            b = normalized["벅스"][i]
            row = [
                display_date if i == 0 else "",
                format_album_cell(m["artist"], m["album_type"], m["title_track"], m["album_name"]),
                m["distributor"],
                format_album_cell(g["artist"], g["album_type"], g["title_track"], g["album_name"]),
                g["distributor"],
                format_album_cell(b["artist"], b["album_type"], b["title_track"], b["album_name"]),
                b["distributor"],
                left_pct if i == 0 else "",
                "",
            ]
        else:
            row = ["", "", "", "", "", "", "", "", ""]

        f = normalized["FLO"][i]
        row.extend([
            format_album_cell(f["artist"], f["album_type"], f["title_track"], f["album_name"]),
            f["distributor"],
            flo_pct if i == 0 else "",
        ])
        block_values.append(row)

    # 기존 병합이 있다면 해제 후 값 기록
    requests_body = [
        {"unmergeCells": {"range": _grid_range(sid, r0, r0 + 8, 0, 12)}},
    ]
    ss.batch_update({"requests": requests_body})

    ws.update(
        f"A{start_row_1based}:L{start_row_1based + 7}",
        block_values,
        value_input_option="USER_ENTERED",
    )

    # 서식/병합/테두리/배경색 일괄 적용
    style_requests = [
        # 블록 병합: 일자(A, 6행), 3사 점유율(H, 6행), FLO 점유율(L, 8행)
        {"mergeCells": {"range": _grid_range(sid, r0, r0 + 6, 0, 1), "mergeType": "MERGE_ALL"}},
        {"mergeCells": {"range": _grid_range(sid, r0, r0 + 6, 7, 8), "mergeType": "MERGE_ALL"}},
        {"mergeCells": {"range": _grid_range(sid, r0, r0 + 8, 11, 12), "mergeType": "MERGE_ALL"}},
        # 기본 흰색 배경 + Arial 9 + 수직 가운데 정렬
        {
            "repeatCell": {
                "range": _grid_range(sid, r0, r0 + 8, 0, 12),
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": COLOR_WHITE,
                        "verticalAlignment": "MIDDLE",
                        "horizontalAlignment": "LEFT",
                        "wrapStrategy": "CLIP",
                        "textFormat": {"fontFamily": "Arial", "fontSize": 9, "foregroundColor": COLOR_BLACK},
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,verticalAlignment,horizontalAlignment,wrapStrategy,textFormat)",
            }
        },
        # 일자 / 점유율 가운데 정렬 + 볼드(점유율)
        {
            "repeatCell": {
                "range": _grid_range(sid, r0, r0 + 6, 0, 1),
                "cell": {
                    "userEnteredFormat": {
                        "horizontalAlignment": "CENTER",
                        "wrapStrategy": "WRAP",
                        "textFormat": {"fontFamily": "Arial", "fontSize": 9, "foregroundColor": COLOR_BLACK},
                    }
                },
                "fields": "userEnteredFormat(horizontalAlignment,wrapStrategy,textFormat)",
            }
        },
        {
            "repeatCell": {
                "range": _grid_range(sid, r0, r0 + 6, 7, 8),
                "cell": {
                    "userEnteredFormat": {
                        "horizontalAlignment": "CENTER",
                        "textFormat": {"fontFamily": "Arial", "fontSize": 9, "bold": True, "foregroundColor": COLOR_BLACK},
                    }
                },
                "fields": "userEnteredFormat(horizontalAlignment,textFormat)",
            }
        },
        {
            "repeatCell": {
                "range": _grid_range(sid, r0, r0 + 8, 11, 12),
                "cell": {
                    "userEnteredFormat": {
                        "horizontalAlignment": "CENTER",
                        "textFormat": {"fontFamily": "Arial", "fontSize": 9, "bold": True, "foregroundColor": COLOR_BLACK},
                    }
                },
                "fields": "userEnteredFormat(horizontalAlignment,textFormat)",
            }
        },
        # 좌측 블록 테두리 (외곽 실선, 내부 점선)
        {
            "updateBorders": {
                "range": _grid_range(sid, r0, r0 + 6, 0, 8),
                "top": _border("SOLID"),
                "bottom": _border("SOLID"),
                "left": _border("SOLID"),
                "right": _border("SOLID"),
                "innerHorizontal": _border("DOTTED"),
                "innerVertical": _border("DOTTED"),
            }
        },
        # 좌측 일자/점유율 세로 경계 실선
        {
            "updateBorders": {
                "range": _grid_range(sid, r0, r0 + 6, 0, 1),
                "right": _border("SOLID"),
            }
        },
        {
            "updateBorders": {
                "range": _grid_range(sid, r0, r0 + 6, 7, 8),
                "left": _border("SOLID"),
            }
        },
        # 우측 FLO 블록 테두리 (외곽 실선, 내부 점선)
        {
            "updateBorders": {
                "range": _grid_range(sid, r0, r0 + 8, 9, 12),
                "top": _border("SOLID"),
                "bottom": _border("SOLID"),
                "left": _border("SOLID"),
                "right": _border("SOLID"),
                "innerHorizontal": _border("DOTTED"),
                "innerVertical": _border("DOTTED"),
            }
        },
        {
            "updateBorders": {
                "range": _grid_range(sid, r0, r0 + 8, 11, 12),
                "left": _border("SOLID"),
            }
        },
    ]

    # 카카오엔터테인먼트 유통 행 -> 연한 회색 1 (#efefef) 배경색 칠하기
    plat_col_map = [
        ("멜론", 6, 1, 3),   # B:C
        ("지니", 6, 3, 5),   # D:E
        ("벅스", 6, 5, 7),   # F:G
        ("FLO", 8, 9, 11),   # J:K
    ]
    for plat, limit, c_start, c_end in plat_col_map:
        for i in range(limit):
            if is_kakao_ent(normalized[plat][i]["distributor"]):
                style_requests.append({
                    "repeatCell": {
                        "range": _grid_range(sid, r0 + i, r0 + i + 1, c_start, c_end),
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": COLOR_LIGHT_GRAY_1,
                            }
                        },
                        "fields": "userEnteredFormat.backgroundColor",
                    }
                })

    ss.batch_update({"requests": style_requests})


def apply_sheet_font_arial_9(ss, ws):
    """시트 전체 폰트 Arial 9 통일"""
    ss.batch_update({
        "requests": [
            {
                "repeatCell": {
                    "range": {"sheetId": ws.id},
                    "cell": {
                        "userEnteredFormat": {
                            "textFormat": {"fontFamily": "Arial", "fontSize": 9}
                        }
                    },
                    "fields": "userEnteredFormat.textFormat",
                }
            }
        ]
    })


def upsert_rows_by_date_round(ss, ws, header: list[str], date_str: str, round_str: str, new_rows: list[list]):
    """동일 날짜·회차가 있으면 기존 행을 삭제하고 새 행으로 갱신 (재실행 중복 방지)"""
    all_values = ws.get_all_values()
    if not all_values:
        all_values = [header]
    kept = [r for r in all_values[1:] if not (len(r) >= 2 and r[0] == date_str and r[1] == round_str)]
    final_rows = [header] + kept + new_rows
    ws.clear()
    ws.update("A1", final_rows, value_input_option="USER_ENTERED")
    apply_sheet_font_arial_9(ss, ws)


# ---------------------------------------------------------
# 6. 메인 실행 파이프라인
# ---------------------------------------------------------
def main():
    date_str, round_str, display_date, obs_time, delay_flag = get_run_meta()
    print(f"[{obs_time}] 모니터링 시작 ({date_str} {round_str} / {delay_flag})")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=HEADERS["User-Agent"],
            locale="ko-KR",
            viewport={"width": 1440, "height": 900},
        )
        page = context.new_page()

        melon_raw = scrape_melon_main(page)
        genie_raw = scrape_genie_main(page)
        bugs_raw = scrape_bugs_main(page)
        flo_raw = scrape_flo_main(page)

        browser.close()

    all_raw = {"멜론": melon_raw, "지니": genie_raw, "벅스": bugs_raw, "FLO": flo_raw}

    normalized = {}
    confirmed_count = 0
    unconfirmed_count = 0

    for plat, items in all_raw.items():
        norm_list = []
        for item in items:
            m_url = item["melon_url"]
            if not m_url and (item["raw_artist"] or item["raw_album"]):
                m_url = search_melon_album_url(item["raw_artist"], item["raw_album"]) or ""
                time.sleep(0.3)

            detail = fetch_melon_album_detail(m_url) if m_url else {
                "artist": "미확인",
                "album_name": "미확인",
                "album_type": "미확인",
                "title_track": "미확인",
                "distributor": "미확인",
                "melon_url": "",
                "status": "미확인",
            }
            if detail["status"] == "확인완료":
                confirmed_count += 1
            else:
                unconfirmed_count += 1

            norm_list.append({**item, **detail})
        normalized[plat] = norm_list

    if confirmed_count == 0:
        print("[중단] 확인 완료 구좌가 0개이므로 기존 스프레드시트 기록을 삭제하지 않습니다.")
        return

    # 시트 2. 유통사별 점유율 (9개 그룹, 미확인 제외)
    counts = {g: {"멜론": 0, "지니": 0, "벅스": 0, "FLO": 0} for g in DISTRIBUTOR_GROUPS}
    for plat, items in normalized.items():
        for d in items:
            if d["status"] != "확인완료":
                continue
            grp = classify_distributor(d["distributor"])
            if grp in counts:
                counts[grp][plat] += 1

    status_note = f"잠정치 (미확인 {unconfirmed_count}개)" if unconfirmed_count > 0 else "확정"
    share_rows = []
    for grp in DISTRIBUTOR_GROUPS:
        c = counts[grp]
        total = c["멜론"] + c["지니"] + c["벅스"] + c["FLO"]
        pct = f"{(total / TOTAL_SLOTS) * 100:.2f}%"
        share_rows.append([
            date_str, round_str, grp,
            c["멜론"], c["지니"], c["벅스"], c["FLO"],
            total, pct, status_note,
        ])

    # 시트 3. 검증 원본
    raw_rows = []
    for plat, items in normalized.items():
        for d in items:
            raw_rows.append([
                date_str, round_str, obs_time, delay_flag, plat, d["slot"],
                d["artist"], d["album_name"], d["album_type"], d["title_track"], d["distributor"],
                d["platform_url"], d["melon_url"], d["status"],
            ])

    # 구글 스프레드시트 저장
    ss = get_spreadsheet()
    worksheets = ensure_worksheets(ss)

    # 시트 1. 노출 기록 (이미지 레이아웃 + Arial 9 + 카카오엔터 연한 회색 1)
    write_exposure_block(ss, worksheets[SHEET_EXPOSURE], display_date, normalized)

    # 시트 2. 유통사별 점유율
    share_header = [
        "날짜", "회차", "유통사 그룹",
        "멜론 구좌 수", "지니 구좌 수", "벅스 구좌 수", "FLO 구좌 수",
        "전체 구좌 수", "전체 점유율", "비고",
    ]
    upsert_rows_by_date_round(ss, worksheets[SHEET_SHARE], share_header, date_str, round_str, share_rows)

    # 시트 3. 검증 원본
    raw_header = [
        "날짜", "회차", "실제 관측 시각", "지연 여부", "플랫폼", "구좌 순번",
        "아티스트명", "앨범명", "앨범 유형", "타이틀곡명", "유통사 원문",
        "플랫폼 상세 URL", "멜론 상세 URL", "확인 상태",
    ]
    upsert_rows_by_date_round(ss, worksheets[SHEET_RAW], raw_header, date_str, round_str, raw_rows)

    # 완료 보고 출력
    print("\n===== 실행 완료 보고 =====")
    print(f"- 모니터링 날짜 및 시간: {date_str} {round_str} (관측: {obs_time}, {delay_flag})")
    print(f"- 확인 완료 구좌 수: {confirmed_count} / {TOTAL_SLOTS}")
    print(f"- 미확인 구좌 수: {unconfirmed_count}")
    print("- 유통사별 점유율:")
    for r in share_rows:
        print(f"  * {r[2]}: {r[7]}구좌 ({r[8]})")
    print("- 구글 스프레드시트 저장 성공 여부: 성공")


if __name__ == "__main__":
    main()
