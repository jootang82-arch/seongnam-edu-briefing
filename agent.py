"""성남시 6~8세 / 11~13세 공공 교육·체험 수업 데일리 브리핑 에이전트.

성남시 배움숲, 시립도서관 전체(어린이도서관 포함), 생태학습원(판교·맹산·에코성남·은행식물원),
박물관, 유스센터 전체(판교·서현·정자·야탑·중원·수정·양지·은행), 육아종합지원센터,
문화예술교육센터, 성남아트센터, 한국잡월드 등에서
사전 신청해서 들을 수 있는 수업을 6~8세 / 11~13세 트랙으로 나눠 수집·요약하고
카카오톡 및 공유 웹페이지로 안내합니다.

외부 패키지 설치 없이 Python 표준 라이브러리만으로 동작합니다.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
import hashlib
import html as html_lib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Windows PowerShell(CP949 등)에서 한글/이모지 출력 시 깨짐 방지
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

KST = timezone(timedelta(hours=9))
BASE_DIR = Path(__file__).resolve().parent
SEEN_POSTS_PATH = BASE_DIR / "seen_posts.json"
DOCS_DIR = BASE_DIR / "docs"
WEB_DATA_PATH = DOCS_DIR / "courses.json"
WEB_HTML_PATH = DOCS_DIR / "index.html"
WEB_GO_PATH = DOCS_DIR / "go.html"
MAX_SEEN_POSTS = 1000
MAX_WEB_ARCHIVE_DAYS = 45
MAX_WEB_COURSES = 80
DEFAULT_WEB_BRIEFING_URL = "https://jootang82-arch.github.io/seongnam-edu-briefing/"
ALLOWED_REDIRECT_DOMAIN_SUFFIXES = (
    "seongnam.go.kr",
    "snlib.go.kr",
    "snyouth.or.kr",
    "sneducare.or.kr",
    "snarte.or.kr",
    "snart.or.kr",
    "koreajobworld.or.kr",
    "jootang82-arch.github.io",
)

BAEUMSOOP_LIST_URL = "https://sugang.seongnam.go.kr/ilms/learning/learningList.do"
BAEUMSOOP_DETAIL_URL = (
    "https://sugang.seongnam.go.kr/ilms/learning/learningDetail.do?learning_id="
)
SNLIB_URL = "https://www.snlib.go.kr/"
SNYOUTH_LECTURE_API_URL = "https://www.snyouth.or.kr/rest/lecture/list"
SNYOUTH_LECTURE_DETAIL_URL = "https://www.snyouth.or.kr/fmcs/919?action=read"

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
PREFERRED_GEMINI_FALLBACKS = (
    "gemini-3.6-flash",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
)
GEMINI_ENDPOINT_TMPL = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)
KAKAO_TOKEN_URL = "https://kauth.kakao.com/oauth/token"
KAKAO_MEMO_SEND_URL = "https://kapi.kakao.com/v2/api/talk/memo/default/send"
KAKAO_FRIENDS_LIST_URL = "https://kapi.kakao.com/v1/api/talk/friends"
KAKAO_FRIENDS_SEND_URL = "https://kapi.kakao.com/v1/api/talk/friends/message/default/send"

# 카카오톡 기본 텍스트 템플릿 최대 글자 수(200자) 안전 마진
KAKAO_TEXT_MAX_LEN = 195

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}


class CourseHTMLParser(HTMLParser):
    """공공 포털 HTML에서 강좌 후보(tr/li 블록, 링크, onclick)와 본문 텍스트를 추출합니다."""

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self._skip_depth = 0
        self._in_title = False
        self.page_title = ""
        self._block_stack: list[dict] = []
        self.blocks: list[dict] = []
        self.text_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
            return
        if tag in ("script", "style", "noscript"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag in ("tr", "li", "article", "dl"):
            self._block_stack.append({"tag": tag, "texts": [], "hrefs": [], "onclicks": []})
        elif tag == "a" and not self._block_stack:
            self._block_stack.append({"tag": tag, "texts": [], "hrefs": [], "onclicks": []})

        if self._block_stack:
            href = attr_map.get("href", "").strip()
            onclick = attr_map.get("onclick", "").strip()
            if href and not href.startswith("#"):
                for block in self._block_stack:
                    block["hrefs"].append(href)
            if onclick:
                for block in self._block_stack:
                    block["onclicks"].append(onclick)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
            return
        if tag in ("script", "style", "noscript"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return

        if self._block_stack and self._block_stack[-1]["tag"] == tag:
            block = self._block_stack.pop()
            text = _normalize_ws(" ".join(block["texts"]))
            if len(text) >= 12:
                self.blocks.append(
                    {
                        "text": text,
                        "hrefs": block["hrefs"],
                        "onclicks": block["onclicks"],
                    }
                )

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.page_title += data
            return
        if self._skip_depth > 0:
            return
        cleaned = _normalize_ws(data)
        if not cleaned:
            return
        self.text_chunks.append(cleaned)
        for block in self._block_stack:
            block["texts"].append(cleaned)


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _clean_post_title(raw: str) -> tuple[str, str]:
    """게시글 텍스트에서 게시판 말머리(판/어 등)와 등록일을 분리해 깔끔한 제목과 날짜를 반환합니다."""
    text = _normalize_ws(raw)
    date_match = re.search(r"(20\d{2}[.\-/]\d{1,2}[.\-/]\d{1,2})", text)
    found_date = date_match.group(1) if date_match else ""
    if found_date:
        text = text.replace(found_date, " ")
    # 성남시 도서관 말머리(예: '판/어 ', '중/어 ', '해오름 ', '공지 ') 제거
    text = re.sub(
        r"^(?:판/어|중/어|중앙|분당|판교|구미|서현|운중|무지개|위례|복정|수정|중원|논골|해오름|공지|알림|모집|접수)\s+",
        "",
        text,
    )
    text = _normalize_ws(text)
    return text, found_date


_TITLE_STOPWORDS = frozenset(
    {
        "성남시",
        "성남",
        "도서관",
        "어린이도서관",
        "판교어린이도서관",
        "중원어린이도서관",
        "중앙도서관",
        "분당도서관",
        "유스센터",
        "육아종합지원센터",
        "성남시육아종합지원센터",
        "성남미디어센터",
        "모집",
        "안내",
        "수강생",
        "참가자",
        "프로그램",
        "교육",
        "체험",
        "특강",
        "정규강좌",
        "강좌",
        "수업",
        "어린이",
        "초등",
        "유아",
        "청소년",
        "전체연령",
        "전체",
        "2025",
        "2026",
        "2027",
        "2025년",
        "2026년",
        "2027년",
    }
)


def _strip_round_markers(text: str) -> str:
    """제목 앞뒤의 회차·기수·연령 말머리(예: '1회차', '[전체연령]', '만들기1')를 제거합니다."""
    s = _normalize_ws(text)
    s = re.sub(r"^\[?\s*전체연령\s*\]?\s*", "", s)
    # 목록 번호 + 회차/차수/기수/부 제거 (예: '1 2회차 ...', '1회차 ...', '1~2차')
    s = re.sub(r"^(?:\d+\s+)?\d+\s*(?:회차|회|차시|차|기|부)\s*", "", s)
    s = re.sub(r"\s*\d+\s*(?:회차|회|차시|차|기|부)\b", " ", s)
    return _normalize_ws(s)


def _title_fingerprint(title: str) -> str:
    """유사·중복 제목 판별용 정규화 키를 생성합니다."""
    cleaned, _ = _clean_post_title(_strip_round_markers(title))
    # 끝자리 순번(예: '쿠키만들기1' vs '쿠키만들기2') 제거
    cleaned = re.sub(r"([가-힣A-Za-z])[1-9]\b", r"\1", cleaned)
    compact = re.sub(r"[^0-9A-Za-z가-힣]", "", cleaned).lower()
    return compact[:22]


def _extract_title_tokens(title: str) -> set[str]:
    """중복 강좌 판별을 위해 제목에서 핵심 단어 토큰 집합을 추출합니다."""
    s = _strip_round_markers(title)
    s = re.sub(r"[^0-9A-Za-z가-힣\s]", " ", s)
    tokens: set[str] = set()
    for raw_tok in s.split():
        tok = re.sub(r"([가-힣A-Za-z])[1-9]$", r"\1", raw_tok).lower()
        if len(tok) < 2 or tok.isdigit() or tok in _TITLE_STOPWORDS:
            continue
        tokens.add(tok)
    return tokens


def _course_org_key(course: dict) -> str:
    inst = re.sub(r"\s+", "", str(course.get("institution", "") or course.get("source", ""))).lower()
    url = str(course.get("url", ""))
    host = urllib.parse.urlsplit(url).netloc.lower() if url.startswith(("http://", "https://")) else ""
    return inst or host


def _is_similar_course(c1: dict, c2: dict) -> bool:
    """같은 기관의 1·2회차 또는 제목만 약간 다르게 요약된 동일 강좌 여부를 판별합니다."""
    org1 = _course_org_key(c1)
    org2 = _course_org_key(c2)
    url1 = str(c1.get("url", ""))
    url2 = str(c2.get("url", ""))
    host1 = urllib.parse.urlsplit(url1).netloc.lower() if url1.startswith(("http://", "https://")) else ""
    host2 = urllib.parse.urlsplit(url2).netloc.lower() if url2.startswith(("http://", "https://")) else ""
    same_org = (org1 and org1 == org2) or (host1 and host1 == host2)
    if not same_org:
        return False

    t1 = _extract_title_tokens(str(c1.get("title", "") or c1.get("raw_text", "")))
    t2 = _extract_title_tokens(str(c2.get("title", "") or c2.get("raw_text", "")))
    if not t1 or not t2:
        return False
    if t1 == t2:
        return True
    overlap = t1 & t2
    if len(overlap) >= 2 and (len(overlap) / min(len(t1), len(t2))) >= 0.5:
        return True
    return False


def _format_display_title(title: str, age_group: str) -> str:
    """대상 연령이 '전체'인 강좌는 제목에 '[전체연령]' 표기를 일관되게 붙입니다."""
    cleaned = _normalize_ws(title)
    cleaned = re.sub(r"\s*~\s*20\d{2}-\d{2}-\d{2}\s*…?\s*$", "", cleaned)
    cleaned = re.sub(r"^\[?\s*전체연령\s*\]?\s*", "", cleaned)
    if age_group == "전체" and "전체연령" not in cleaned:
        return f"[전체연령] {cleaned}"
    return cleaned


def _make_course_id(title: str, institution: str = "", url: str = "") -> str:
    """강좌 중복 방지를 위한 고유 ID를 생성합니다."""
    url_str = url or ""
    match = re.search(r"learning_id=([A-Za-z0-9_\-]+)", url_str)
    if match:
        return f"baeumsoop:{match.group(1)}"

    snlib_match = re.search(r"postIdx=(\d+)", url_str)
    if snlib_match:
        return f"snlib:{snlib_match.group(1)}"

    generic_match = re.search(
        r"(?:seq|idx|nttId|boardSeq|eduSeq|pgmSeq|lectureIdx|progrmNo|eduIdx|action-value)=([A-Za-z0-9_\-]+)",
        url_str,
        re.IGNORECASE,
    )
    if generic_match:
        host = urllib.parse.urlparse(url_str).netloc.lower()
        return f"post:{host}:{generic_match.group(1)}"

    fp = _title_fingerprint(title) or _normalize_ws(f"{title}|{institution}").lower()
    digest = hashlib.sha1(fp.encode("utf-8")).hexdigest()[:12]
    return f"course:{digest}"


def _build_legacy_ssl_context() -> ssl.SSLContext:
    """일부 공공기관(.go.kr/.or.kr) 구형 TLS 암호군·인증서 체인 호환용 SSL 컨텍스트를 생성합니다."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    except ssl.SSLError:
        pass
    return ctx


def fetch_html(url: str, timeout: int = 20) -> str:
    """공개 웹 페이지 HTML을 가져옵니다. 일부 공공기관 인증서 체인·구형 TLS 이슈에 대비합니다."""
    req = urllib.request.Request(url, headers=HTTP_HEADERS, method="GET")

    def _read(context: ssl.SSLContext | None = None) -> str:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset()
            for enc in (charset, "utf-8", "euc-kr", "cp949"):
                if not enc:
                    continue
                try:
                    return raw.decode(enc)
                except (LookupError, UnicodeDecodeError):
                    continue
            return raw.decode("utf-8", errors="replace")

    try:
        return _read()
    except urllib.error.URLError as err:
        if isinstance(err.reason, ssl.SSLError) and (
            ".go.kr" in url or ".or.kr" in url
        ):
            print(f"[안내] {url} SSL/TLS 호환 모드(@SECLEVEL=1)로 재시도합니다.")
            return _read(context=_build_legacy_ssl_context())
        raise
    except ssl.SSLError:
        if ".go.kr" in url or ".or.kr" in url:
            print(f"[안내] {url} SSL/TLS 호환 모드(@SECLEVEL=1)로 재시도합니다.")
            return _read(context=_build_legacy_ssl_context())
        raise


def scrape_baeumsoop(max_pages: int = 2) -> tuple[list[dict], str]:
    """성남시 배움숲 강좌 목록 페이지에서 후보 강좌를 수집합니다."""
    candidates: list[dict] = []
    seen_keys: set[str] = set()
    raw_text_parts: list[str] = []

    for page in range(1, max_pages + 1):
        url = f"{BAEUMSOOP_LIST_URL}?pageIndex={page}"
        try:
            html = fetch_html(url)
        except Exception as exc:
            print(f"[경고] 배움숲 {page}페이지 수집 실패: {exc}")
            break

        parser = CourseHTMLParser(BAEUMSOOP_LIST_URL)
        parser.feed(html)

        if page == 1:
            body_preview = " ".join(parser.text_chunks)
            raw_text_parts.append(body_preview[:6000])
            if "WELLCONN" in html or "서비스 접근 대기 중" in body_preview:
                print(
                    "[진단] 배움숲이 대기열(WELLCONN TRACER) JS 게이트를 사용 중 — "
                    "시립도서관 직접 수집 + Gemini 웹 검색 보완으로 진행합니다."
                )
                break
            if not parser.blocks:
                print(
                    f"[진단] 배움숲 HTML 수신({len(html)}자, 제목='{_normalize_ws(parser.page_title)}'), "
                    f"파싱된 블록 0건 / 본문 미리보기: {body_preview[:160]!r}"
                )

        for block in parser.blocks:
            joined_links = " ".join(block["hrefs"] + block["onclicks"])
            learning_id = None
            id_match = re.search(
                r"(?:learning_id=|fn[A-Za-z_]*Detail\(['\"]?|fn[A-Za-z_]*View\(['\"]?)([A-Za-z0-9_\-]{4,})",
                joined_links,
            )
            if id_match:
                learning_id = id_match.group(1)

            detail_url = (
                f"{BAEUMSOOP_DETAIL_URL}{learning_id}"
                if learning_id
                else BAEUMSOOP_LIST_URL
            )

            text = block["text"]
            looks_like_course = bool(learning_id) or any(
                kw in text
                for kw in ("접수", "수강", "도서관", "교실", "특강", "체험", "어린이", "초등", "유아")
            )
            if not looks_like_course or len(text) > 500:
                continue

            key = f"baeumsoop:{learning_id}" if learning_id else _make_course_id(text[:80])
            if key in seen_keys:
                continue
            seen_keys.add(key)

            candidates.append(
                {
                    "id": key,
                    "source": "성남시 배움숲",
                    "raw_text": text,
                    "url": detail_url,
                }
            )

    print(f"[수집] 배움숲 후보 {len(candidates)}건 추출")
    return candidates, "\n".join(raw_text_parts)


# 열람실·단순 관람·행정 공지를 사전에 걸러내기 위한 제외 키워드
NON_CLASS_EXCLUDE_KEYWORDS = (
    "열람실",
    "좌석",
    "관람 안내",
    "관람안내",
    "관람시간",
    "관람 시간",
    "전시 안내",
    "전시안내",
    "상설전시",
    "기획전시",
    "개관",
    "휴관",
    "휴실",
    "휴원",
    "운영시간",
    "이용시간",
    "이용 안내",
    "이용안내",
    "도서 대출",
    "대출 반납",
    "대출반납",
    "상호대차",
    "희망도서",
    "신착도서",
    "도서기증",
    "도서 기증",
    "시설 점검",
    "공사 안내",
    "주차",
    "채용",
    "구인",
    "입찰",
    "수의계약",
    "행정예고",
    "강사 모집",
    "강사모집",
    "자원봉사자 모집",
    "서포터즈 모집",
    "회원가입",
    "오시는 길",
    "오시는길",
    "운영안내",
    "운영 안내",
    "프로그램안내",
    "인사말",
    "시설안내",
    "시설 안내",
    "나의신청정보",
    "희망자료",
    "관람예약",
    "견학신청",
    "관련사이트",
    "도서관달력",
    "로봇이란",
    "책드림",
    "자유수영",
    "보수교육",
    "교직원",
)

# 정적 메뉴·마이페이지·달력 등 실제 수업 신청 글이 아닌 URL 패턴
NON_CLASS_URL_PATTERNS = (
    "calendar.do",
    "/mypage/",
    "hopebook",
    "login",
    "sitemap",
    "privacy",
    "member",
    "search.do",
    "booksearch",
    "greeting",
    "location",
    "direction",
    "/content/view.do",
    "/space/rsvt/",
    "/eqpmnt/rsvt/",
    "reviewlist",
    "exhibition",
    "#none",
)

# 사전 신청해서 듣는 수업·체험 프로그램 키워드
CLASS_INCLUDE_KEYWORDS = (
    "수강",
    "강좌",
    "수업",
    "교실",
    "특강",
    "아카데미",
    "프로그램",
    "체험",
    "교육",
    "워크숍",
    "캠프",
    "동아리",
    "생태",
    "코딩",
    "과학",
    "어린이",
    "초등",
    "유아",
    "청소년",
    "모집",
    "접수",
    "예약",
    "신청",
)

# 성남시 공공 교육·체험 기관 전체 목록 (유스센터·육아종합지원센터·생태원·박물관·문화예술·도서관)
PUBLIC_SOURCES: tuple[tuple[str, str, str], ...] = (
    # 1) 유스센터 전체 공지사항 (실시간 강좌 접수 목록은 scrape_snyouth_lectures() REST API로 별도 수집)
    ("유스센터", "판교유스센터 공지", "https://www.snyouth.or.kr/fmcs/123"),
    ("유스센터", "서현유스센터 공지", "https://www.snyouth.or.kr/fmcs/73"),
    ("유스센터", "정자유스센터 공지", "https://www.snyouth.or.kr/fmcs/98"),
    ("유스센터", "야탑유스센터 공지", "https://www.snyouth.or.kr/fmcs/148"),
    ("유스센터", "중원유스센터 공지", "https://www.snyouth.or.kr/fmcs/47"),
    ("유스센터", "수정유스센터 공지", "https://www.snyouth.or.kr/fmcs/22"),
    ("유스센터", "양지유스센터 공지", "https://www.snyouth.or.kr/fmcs/173"),
    ("유스센터", "은행유스센터 공지", "https://www.snyouth.or.kr/fmcs/198"),
    ("유스센터", "성남시청소년청년재단 공지", "https://www.snyouth.or.kr/fmcs/289"),
    # 2) 성남시 육아종합지원센터 (부모·자녀 체험, 어린이극장, 요리쿡/목공놀이)
    ("육아종합지원센터", "성남시 육아종합지원센터", "https://www.sneducare.or.kr/M000185/S001/fw/edu/parents/list.do"),
    ("육아종합지원센터", "성남시 육아종합지원센터 요리·목공", "https://www.sneducare.or.kr/M001552/S001/fw/edu/cook/list.do"),
    # 3) 생태원·자연·환경 교육기관
    ("생태원", "판교환경생태학습원", "https://ppark.seongnam.go.kr:10013/community/noticeList"),
    ("생태원", "맹산환경생태학습원", "https://mpark.seongnam.go.kr:10003/main.php?menugrp=040100&master=bbs&act=list&master_sid=3"),
    ("생태원", "맹산환경생태학습원 예약", "https://mpark.seongnam.go.kr:10003/main.php?menugrp=020101&master=reserve&act=list"),
    ("생태원", "에코성남(탄천습지생태원)", "https://eco.seongnam.go.kr/"),
    ("생태원", "성남시 은행식물원", "https://epark.seongnam.go.kr:10010/"),
    # 4) 박물관·문화예술·직업체험 공공기관
    ("박물관", "성남시 박물관", "https://museum.seongnam.go.kr/shm/contents/shm-ingProgram.do"),
    ("문화예술", "성남문화예술교육센터(꿈꾸는예술터)", "https://www.snarte.or.kr/"),
    ("문화예술", "성남아트센터 교육신청", "https://www.snart.or.kr/main/education/list.do"),
    ("직업체험", "한국잡월드", "https://www.koreajobworld.or.kr/"),
    # 5) 성남시 공공도서관 (어린이도서관 포함 전체)
    ("도서관", "성남시 도서관 통합", "https://www.snlib.go.kr/"),
    ("도서관", "판교어린이도서관", "https://www.snlib.go.kr/cpg/index.do"),
    ("도서관", "중원어린이도서관", "https://www.snlib.go.kr/cjw/index.do"),
    ("도서관", "성남시 중앙도서관", "https://www.snlib.go.kr/ct/index.do"),
    ("도서관", "성남시 분당도서관", "https://www.snlib.go.kr/bd/index.do"),
    ("도서관", "성남시 구미도서관", "https://www.snlib.go.kr/gm/index.do"),
    ("도서관", "성남시 서현도서관", "https://www.snlib.go.kr/sh/index.do"),
    ("도서관", "성남시 운중도서관", "https://www.snlib.go.kr/uj/index.do"),
    ("도서관", "성남시 무지개도서관", "https://www.snlib.go.kr/mjg/index.do"),
    ("도서관", "성남시 위례도서관", "https://www.snlib.go.kr/wr/index.do"),
    ("도서관", "성남시 복정도서관", "https://www.snlib.go.kr/bj/index.do"),
    ("도서관", "성남시 수정도서관", "https://www.snlib.go.kr/sj/index.do"),
    ("도서관", "성남시 중원도서관", "https://www.snlib.go.kr/jw/index.do"),
    ("도서관", "성남시 논골도서관", "https://www.snlib.go.kr/ng/index.do"),
    ("도서관", "성남시 해오름도서관", "https://www.snlib.go.kr/hor/index.do"),
)

AGE_TRACK_SPECS: dict[str, dict[str, str]] = {
    "6~8세": {
        "emoji": "🐣",
        "label": "6~8세 추천",
        "desc": "만 6~8세 (6~7세 유아, 예비초등, 초등 1~2학년 저학년 전용 수업)",
    },
    "11~13세": {
        "emoji": "🚀",
        "label": "11~13세 추천",
        "desc": "만 11~13세 (초등 3~6학년·고학년, 예비중등·중1, 청소년 코딩·과학·생태·역사·예술 수업)",
    },
    "전체": {
        "emoji": "👨‍👩‍👧‍👦",
        "label": "전체연령 추천",
        "desc": "6~8세와 11~13세 모두 참여 가능한 공통 수업 (예: 초등 전학년 1~6학년, 어린이·가족 전체, 전체연령)",
    },
}


def _normalize_course_url(raw_url: str) -> str:
    """기관별 불필요한 빈 쿼리·검색 파라미터를 정리해 카톡/웹에서 깨지지 않는 짧은 URL로 정규화합니다."""
    url = _normalize_ws(html_lib.unescape(raw_url or ""))
    if not url.startswith(("http://", "https://")):
        return url
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return url

    host = parsed.netloc.lower()
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

    # 성남시 육아종합지원센터: cpage/rows/conditional=&keyword=& 등 빈 파라미터 제거하고 seq만 유지
    if "sneducare.or.kr" in host and "view.do" in parsed.path.lower() and qs.get("seq"):
        clean_q = urllib.parse.urlencode({"seq": qs["seq"][0]})
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, clean_q, ""))

    # 성남아트센터: 긴 search 토큰 제거하고 edu_crs_mng_sn만 유지
    if "snart.or.kr" in host and "view.do" in parsed.path.lower() and qs.get("edu_crs_mng_sn"):
        clean_q = urllib.parse.urlencode({"edu_crs_mng_sn": qs["edu_crs_mng_sn"][0]})
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, clean_q, ""))

    return url


def _is_valid_post_url(full_url: str) -> bool:
    """정적 메뉴/달력/마이페이지 URL을 제외하고 실제 게시글·신청 페이지인지 판별합니다."""
    lower = full_url.lower()
    if any(pat in lower for pat in NON_CLASS_URL_PATTERNS):
        return False
    # 성남시 도서관(snlib.go.kr)은 정적 메뉴(contents.do) 제외하고 실제 게시글/강좌 상세 URL만 허용
    if "snlib.go.kr" in lower:
        if "contents.do" in lower:
            return False
        return any(
            ok in lower
            for ok in ("bbspostdetail", "postidx=", "lecture", "event", "edu", "apply", "view.do", "detail.do")
        )
    return True


def _scrape_single_public_site(category: str, label: str, site_url: str) -> list[dict]:
    items: list[dict] = []
    seen_local: set[str] = set()
    try:
        html = fetch_html(site_url, timeout=10)
    except Exception:
        return items

    if "WELLCONN" in html or "서비스 접근 대기 중" in html:
        return items

    parser = CourseHTMLParser(site_url)
    parser.feed(html)

    for block in parser.blocks:
        # 첨부파일 미리보기/다운로드 아이콘 링크는 본문 링크 개수 판정에서 제외
        valid_hrefs = [
            h
            for h in dict.fromkeys(block["hrefs"])
            if not h.lower().startswith("javascript:")
            and not any(
                skip in h.lower()
                for skip in ("/file/preview/", "/file/docpreview/", "/file/download/")
            )
        ]
        # 링크가 3개 이상 묶인 블록은 상단/사이드 네비게이션 메뉴 컨테이너이므로 제외
        if len(valid_hrefs) > 2:
            continue

        text = block["text"]
        if len(text) < 12 or len(text) > 300:
            continue
        if re.search(r"(?:^|\s)(?:마감|종료|접수마감|모집마감|접수종료)$", text):
            continue
        if any(ex in text for ex in NON_CLASS_EXCLUDE_KEYWORDS):
            continue
        if not any(kw in text for kw in CLASS_INCLUDE_KEYWORDS):
            continue

        href = valid_hrefs[0] if valid_hrefs else ""
        if not href:
            continue
        full_url = _normalize_course_url(urllib.parse.urljoin(site_url, href))
        if not _is_valid_post_url(full_url):
            continue

        key = _make_course_id(text[:80], label, full_url)
        if key in seen_local:
            continue
        seen_local.add(key)

        items.append(
            {
                "id": key,
                "category": category,
                "source": label,
                "raw_text": text,
                "url": full_url,
            }
        )
    return items


def _fmt_yyyymmdd(val: str) -> str:
    digits = re.sub(r"[^0-9]", "", val or "")
    if len(digits) == 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return digits


def scrape_snyouth_lectures() -> list[dict]:
    """성남시청소년청년재단 산하 전체 유스센터(판교·서현·정자·야탑·중원·수정·양지·은행) 강좌 REST API를 수집합니다."""
    today_yyyymmdd = datetime.now(KST).strftime("%Y%m%d")
    adult_only_kw = (
        "(성인)",
        "성인전용",
        "성인 전용",
        "만19세",
        "시니어",
        "경로",
        "어르신",
        "실버",
        "지도사 양성",
        "지도사양성",
        "강사양성",
        "강사 양성",
        "임산부",
        "태교",
    )
    queries = (
        ("02", "R", 25),  # 초등 접수중
        ("02", "W", 10),  # 초등 준비중
        ("01", "R", 15),  # 유아 접수중
        ("01", "W", 8),   # 유아 준비중
        ("03", "R", 15),  # 중등 접수중
        ("03", "W", 8),   # 중등 준비중
    )

    def _fetch_one(target_code: str, status_code: str, page_size: int) -> list[dict]:
        params = urllib.parse.urlencode(
            {
                "company_code": "",
                "value_condition": f";;;;;;{target_code};1;;;",
                "search_type": "R",
                "category_level": "0",
                "search_status": status_code,
                "page": "1",
                "page_size": str(page_size),
            }
        )
        url = f"{SNYOUTH_LECTURE_API_URL}?{params}"
        try:
            raw = fetch_html(url, timeout=12)
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    raw_rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [
            pool.submit(_fetch_one, t_code, s_code, p_size)
            for t_code, s_code, p_size in queries
        ]
        for fut in as_completed(futures):
            try:
                raw_rows.extend(fut.result())
            except Exception:
                continue

    items: list[dict] = []
    seen_ids: set[str] = set()
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        comcd = _normalize_ws(str(row.get("comcd", "")))
        comnm = _normalize_ws(str(row.get("comnm", ""))) or "성남시 유스센터"
        class_cd = _normalize_ws(str(row.get("class_cd", "")))
        class_nm = _normalize_ws(str(row.get("class_nm", "")))
        if not comcd or not class_cd or not class_nm:
            continue

        status = _normalize_ws(str(row.get("status", ""))).upper()
        if status == "E":
            continue
        sdate = re.sub(r"[^0-9]", "", str(row.get("receive_sdate", "")))
        edate = re.sub(r"[^0-9]", "", str(row.get("receive_edate", "")))
        if len(edate) == 8 and edate < today_yyyymmdd:
            continue

        try:
            capa = int(row.get("capa") or 0)
            reg_person = int(row.get("reg_person") or 0)
        except (TypeError, ValueError):
            capa, reg_person = 0, 0
        if status == "R" and capa > 0 and reg_person >= capa:
            continue

        target_age = _normalize_ws(str(row.get("target_age_name", "")))
        combined_check = f"{class_nm} {target_age}"
        if any(ex in combined_check for ex in NON_CLASS_EXCLUDE_KEYWORDS):
            continue
        if any(ak in class_nm for ak in adult_only_kw):
            continue
        if target_age in ("성인", "만19세~", "만 19세~", "시니어", "경로", "어르신"):
            continue

        cid = f"snyouth:{comcd}:{class_cd}"
        if cid in seen_ids:
            continue
        seen_ids.add(cid)

        status_label = "접수중" if status == "R" else ("접수예정" if status == "W" else "")
        period_str = (
            f"{_fmt_yyyymmdd(sdate)}~{_fmt_yyyymmdd(edate)}"
            if len(sdate) == 8 and len(edate) == 8
            else (_fmt_yyyymmdd(edate) if len(edate) == 8 else "")
        )
        day_nm = _normalize_ws(str(row.get("train_day_nm", "")))
        stime = _normalize_ws(str(row.get("train_stime", "")))
        etime = _normalize_ws(str(row.get("train_etime", "")))
        time_str = f"{day_nm} {stime}~{etime}".strip() if (day_nm or stime) else ""
        fee = _normalize_ws(str(row.get("course_fee", "")))
        fee_str = f"수강료 {fee}원" if fee and fee != "0" else ("무료" if fee == "0" else "")

        parts = [class_nm, f"기관: {comnm}"]
        if target_age:
            parts.append(f"대상: {target_age}")
        if period_str:
            parts.append(f"접수기간: {period_str}" + (f"({status_label})" if status_label else ""))
        elif status_label:
            parts.append(status_label)
        if time_str:
            parts.append(f"수업: {time_str}")
        if fee_str:
            parts.append(fee_str)
        if capa > 0:
            parts.append(f"신청 {reg_person}/{capa}명")

        detail_url = (
            f"{SNYOUTH_LECTURE_DETAIL_URL}"
            f"&comcd={urllib.parse.quote(comcd)}"
            f"&classcd={urllib.parse.quote(class_cd)}"
            f"&type=R"
        )
        items.append(
            {
                "id": cid,
                "category": "유스센터",
                "source": comnm,
                "raw_text": " | ".join(parts),
                "url": detail_url,
            }
        )

    return items


def scrape_public_sites() -> list[dict]:
    """성남시 유스센터·육아종합지원센터·생태원·박물관·문화예술·도서관 전체를 병렬 수집합니다."""
    by_category: dict[str, list[dict]] = {}
    seen_keys: set[str] = set()
    seen_titles: set[str] = set()

    def _add_item(cat: str, item: dict) -> None:
        fp = _title_fingerprint(item["raw_text"])
        if item["id"] in seen_keys or (fp and fp in seen_titles):
            return
        seen_keys.add(item["id"])
        if fp:
            seen_titles.add(fp)
        by_category.setdefault(cat, []).append(item)

    with ThreadPoolExecutor(max_workers=10) as pool:
        snyouth_future = pool.submit(scrape_snyouth_lectures)
        future_map = {
            pool.submit(_scrape_single_public_site, cat, label, url): (cat, label)
            for cat, label, url in PUBLIC_SOURCES
        }
        try:
            for item in snyouth_future.result():
                _add_item("유스센터", item)
        except Exception:
            pass

        for future in as_completed(future_map):
            cat, _ = future_map[future]
            try:
                site_items = future.result()
            except Exception:
                continue
            for item in site_items:
                _add_item(cat, item)

    # 특정 기관(도서관)에만 쏠리지 않도록 카테고리별 라운드로빈으로 균형 배치
    cat_order = ["유스센터", "육아종합지원센터", "생태원", "박물관", "문화예술", "직업체험", "도서관"]
    ordered_cats = [c for c in cat_order if c in by_category] + [
        c for c in by_category if c not in cat_order
    ]
    candidates: list[dict] = []
    max_len = max((len(v) for v in by_category.values()), default=0)
    for i in range(max_len):
        for cat in ordered_cats:
            lst = by_category[cat]
            if i < len(lst):
                candidates.append(lst[i])

    summary = ", ".join(f"{k} {len(by_category[k])}건" for k in ordered_cats)
    print(f"[수집] 성남시 공공기관 총 {len(candidates)}건 추출 ({summary or '0건'})")
    return candidates


def list_fallback_gemini_models(api_key: str, exclude_model: str) -> list[str]:
    """현재 API 키로 호출 가능한 일반 텍스트용 대체 Gemini Flash 모델 목록을 조회합니다."""
    url = "https://generativelanguage.googleapis.com/v1beta/models"
    req = urllib.request.Request(url, method="GET")
    req.add_header("x-goog-api-key", api_key)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []

    excluded_tokens = (
        "omni",
        "robotics",
        "computer",
        "image",
        "tts",
        "audio",
        "live",
        "embedding",
        "thinking",
        "exp",
        "learnlm",
        "gemma",
    )
    found: list[tuple[tuple[int, int, int], str]] = []
    for m in data.get("models") or []:
        name = str(m.get("name", "")).replace("models/", "")
        methods = m.get("supportedGenerationMethods") or []
        if "generateContent" not in methods or name == exclude_model:
            continue
        if not name.startswith("gemini-") or "flash" not in name:
            continue
        if any(tok in name for tok in excluded_tokens):
            continue

        ver_match = re.search(r"gemini-(\d+)(?:\.(\d+))?", name)
        major = int(ver_match.group(1)) if ver_match else 0
        minor = int(ver_match.group(2) or 0) if ver_match else 0
        # flash-lite / stable 우선
        stability = 2 if "lite" in name else (1 if "preview" not in name else 0)
        found.append(((major, minor, stability), name))

    found.sort(key=lambda item: item[0], reverse=True)
    return [name for _, name in found[:5]]


def _post_gemini(url: str, body: bytes, api_key: str) -> dict:
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("x-goog-api-key", api_key)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def call_gemini_api(
    prompt: str,
    api_key: str,
    *,
    model: str = DEFAULT_GEMINI_MODEL,
    use_google_search: bool = False,
    json_mode: bool = False,
) -> str:
    """Gemini REST API(generateContent)를 재시도·대체 모델 폴백 포함해 호출합니다."""
    payload: dict = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
        },
    }
    if use_google_search:
        payload["tools"] = [{"google_search": {}}]
    elif json_mode:
        payload["generationConfig"]["responseMimeType"] = "application/json"

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    retry_delays = (0, 3, 6)
    models_to_try = [model]
    fallback_checked = False
    last_error: Exception | None = None

    idx = 0
    while idx < len(models_to_try):
        current_model = models_to_try[idx]
        url = GEMINI_ENDPOINT_TMPL.format(model=current_model)
        idx += 1

        for attempt, delay in enumerate(retry_delays, start=1):
            if delay:
                print(f"[재시도] Gemini({current_model}) {delay}초 후 {attempt}차 시도...")
                time.sleep(delay)
            try:
                result = _post_gemini(url, body, api_key)
                candidates = result.get("candidates") or []
                if not candidates:
                    raise RuntimeError(f"Gemini API 응답에 candidates가 없습니다: {result}")
                parts = candidates[0].get("content", {}).get("parts") or []
                texts = [p.get("text", "") for p in parts if p.get("text")]
                return "\n".join(texts).strip()
            except urllib.error.HTTPError as err:
                detail = err.read().decode("utf-8", errors="replace")
                last_error = RuntimeError(f"Gemini API({current_model}) HTTP {err.code}: {detail}")
                if err.code == 429:
                    print(f"[경고] Gemini({current_model}) 할당량/요청 제한(HTTP 429) — 다음 모델로 전환합니다.")
                    break
                if err.code in (500, 502, 503, 504):
                    print(f"[경고] Gemini({current_model}) 일시적 혼잡(HTTP {err.code})")
                    continue
                if err.code == 404:
                    print(f"[경고] Gemini({current_model}) 사용 불가(HTTP 404)")
                    break
                raise last_error from err
            except urllib.error.URLError as err:
                last_error = RuntimeError(f"Gemini API 네트워크 오류: {err}")
                print(f"[경고] {last_error}")
                continue

        if not fallback_checked:
            fallback_checked = True
            preferred = [m for m in PREFERRED_GEMINI_FALLBACKS if m not in models_to_try]
            alts = [
                m
                for m in list_fallback_gemini_models(api_key, current_model)
                if m not in models_to_try and m not in preferred
            ]
            combined_alts = preferred + alts
            if combined_alts:
                print(f"[보완] 대체 Gemini 모델 시도: {', '.join(combined_alts)}")
                models_to_try.extend(combined_alts)

    raise last_error or RuntimeError("Gemini API 호출에 실패했습니다.")


def _normalize_age_group(raw_group: str, target_text: str = "") -> str:
    """연령대 표기를 '6~8세', '11~13세', '전체' 표준 트랙으로 정규화합니다."""
    rg = _normalize_ws(raw_group)
    tt = _normalize_ws(target_text)
    if any(kw in rg for kw in ("전체", "공통", "전연령", "전학년")):
        return "전체"

    # 대상 문구 자체가 초등 전학년(1~6학년)·어린이·가족 공통이면 '전체'로 표기
    if tt:
        gr_m = _CHILD_GRADE_RANGE_RE.search(tt)
        if gr_m:
            g1, g2 = int(gr_m.group(1)), int(gr_m.group(2))
            if min(g1, g2) <= 2 and max(g1, g2) >= 4:
                return "전체"
        age_m = _AGE_RANGE_RE.search(tt)
        if age_m:
            a1, a2 = int(age_m.group(1)), int(age_m.group(2))
            if min(a1, a2) <= 8 and max(a1, a2) >= 11:
                return "전체"
        if any(
            kw in tt
            for kw in ("초등 전학년", "초등전학년", "전연령", "어린이 및 학부모", "초등 이상 청소년을 포함한 가족")
        ):
            return "전체"

    combined = f"{rg} {tt}"
    has_young = any(
        kw in combined
        for kw in ("6~8", "6세", "7세", "8세", "유아", "예비초등", "저학년", "초등 1", "초등 2", "초1", "초2", "어린이")
    )
    has_older = any(
        kw in combined
        for kw in ("11~13", "11세", "12세", "13세", "고학년", "초등 4", "초등 5", "초등 6", "초4", "초5", "초6", "중등", "중학생", "중1", "청소년")
    )
    if "11~13" in rg:
        return "11~13세"
    if "6~8" in rg:
        return "6~8세"
    if has_young and has_older:
        return "전체"
    if has_older and not has_young:
        return "11~13세"
    return "6~8세"


CLOSED_STATUS_KEYWORDS = (
    "접수마감",
    "접수 마감",
    "모집마감",
    "모집 마감",
    "신청마감",
    "신청 마감",
    "접수종료",
    "접수 종료",
    "모집종료",
    "모집 종료",
    "신청종료",
    "신청 종료",
    "모집완료",
    "모집 완료",
    "정원마감",
    "정원 마감",
    "마감되었습니다",
    "마감됐습니다",
    "종료되었습니다",
    "종료됐습니다",
    "[마감]",
    "(마감)",
    "[종료]",
    "(종료)",
)

_CONDITIONAL_CLOSE_RE = re.compile(
    r"(?:선착순\s*)?(?:접수|모집|신청|정원)?\s*(?:조기\s*)?(?:마감|종료)\s*(?:시|전|될\s*수|할\s*수|예정|일시|일)"
)
_RANGE_MD_RE = re.compile(
    r"(?:(20\d{2})\s*[.\-/년]\s*)?(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*일?"
    r"[^~\-–—\n]{0,28}?[~\-–—]\s*"
    r"(?:(20\d{2})\s*[.\-/년]\s*)?(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*일?"
)
_RANGE_SAME_MONTH_RE = re.compile(
    r"(?:(20\d{2})\s*[.\-/년]\s*)?(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*일?"
    r"[^~\-–—\n]{0,25}?[~\-–—]\s*(\d{1,2})\s*일"
)
_TILDE_END_RE = re.compile(
    r"~\s*(?:(20\d{2})\s*[.\-/년]\s*)?(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*일?"
)
_UNTIL_END_RE = re.compile(
    r"(?:(20\d{2})\s*[.\-/년]\s*)?(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*일?"
    r"(?:\s*\([월화수목금토일]\))?(?:\s*\d{1,2}:\d{2}|\s*\d{1,2}시(?:\s*\d{1,2}분)?)?"
    r"\s*(?:까지|마감)"
)
_YM_RANGE_RE = re.compile(
    r"(20\d{2})\s*년\s*(\d{1,2})\s*월\s*[~\-–—]\s*(?:(20\d{2})\s*년\s*)?(\d{1,2})\s*월"
)
_YM_SINGLE_RE = re.compile(r"(20\d{2})\s*년\s*(\d{1,2})\s*월")
_APP_PERIOD_LABEL_RE = re.compile(
    r"(?:접수|신청|모집|예약)\s*(?:기간|일정|일시|마감)\s*[:：]?\s*([^\n]{4,140})"
)
_OP_PERIOD_LABEL_RE = re.compile(
    r"(?:운영|교육|강의|수업|공연)\s*(?:기간|일정|일시)\s*[:：]?\s*([^\n]{4,140})"
)
_STANDALONE_DATE_LABEL_RE = re.compile(
    r"(?:^|[\s⭐✔◆▪●○□☐])일시\s*[:：]\s*([^\n]{4,100})"
)
_TARGET_LABEL_RE = re.compile(
    r"(?:신청|모집|교육|수강|참여|공연|강의)?\s*(?:대상|신청가능연령)(?:\s*[:：]\s*|\s+)([^\n]{2,100})"
)
_SECTION_STOP_RE = re.compile(
    r"(?:☐|□|■|●|○|※|✔|▪|▶|▷|⭐|◆|운영\s*기간|교육\s*기간|강의\s*일정|수업\s*일정|모집\s*방법|접수\s*방법|신청\s*방법|접수\s*방식|모집\s*대상|공연\s*대상|대상|장소|문\s*의|수강료|참가비|교육비|납부방법|인원수제한|인원제한|관심항목|대기접수|수강신청|모집인원|정원|신청\s*링크|강사|주제|목록\s*이전글)"
)
_EXPLICIT_YMD_RE = re.compile(
    r"(?<![0-9])(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*일?(?![0-9])"
)
_SHORT_MD_RE = re.compile(
    r"(?<![0-9.])(\d{1,2})\s*[/월]\s*(\d{1,2})\s*일?(?![0-9])"
)
_CHILD_GRADE_RANGE_RE = re.compile(
    r"(?:초등(?:학생)?|초)\s*(\d)\s*[~\-–—]\s*(?:초등?|초)?\s*(\d)\s*학년?"
)
_CHILD_GRADE_MIN_RE = re.compile(
    r"(?:초등(?:학생)?|초)\s*(\d)\s*학년?\s*이상"
)
_AGE_RANGE_RE = re.compile(
    r"(?:만\s*)?(\d{1,2})\s*[~\-–—]\s*(\d{1,2})\s*세"
)
_BIRTH_YEAR_RANGE_RE = re.compile(
    r"(20\d{2})\s*[~\-–—]\s*(20\d{2})\s*년생?"
)
_CAPACITY_FULL_RE = re.compile(
    r"정원\s*(\d+)\s*명?\s*/\s*총\s*(\d+)\s*명?"
)


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _infer_year_for_month(month: int, today: date) -> int:
    if month <= 2 and today.month >= 11:
        return today.year + 1
    if month >= 11 and today.month <= 2:
        return today.year - 1
    return today.year


def _has_explicit_closed_status(text: str) -> bool:
    if not text:
        return False
    sanitized = _CONDITIONAL_CLOSE_RE.sub(" ", text)
    return any(kw in sanitized for kw in CLOSED_STATUS_KEYWORDS)


def _extract_end_dates(text: str, today: date) -> list[date]:
    """텍스트에서 기간 종료일(시작~종료, ~종료, 종료일까지/마감)을 모두 추출합니다."""
    if not text:
        return []
    found: list[date] = []

    for m in _RANGE_MD_RE.finditer(text):
        sy, sm, sd, ey, em, ed = m.groups()
        sm_i, sd_i, em_i, ed_i = int(sm), int(sd), int(em), int(ed)
        sy_i = int(sy) if sy else _infer_year_for_month(sm_i, today)
        if ey:
            ey_i = int(ey)
        else:
            ey_i = sy_i + 1 if em_i < sm_i else sy_i
        if _safe_date(sy_i, sm_i, sd_i) is None:
            continue
        end_dt = _safe_date(ey_i, em_i, ed_i)
        if end_dt is not None:
            found.append(end_dt)

    for m in _RANGE_SAME_MONTH_RE.finditer(text):
        sy, sm, sd, ed = m.groups()
        sm_i, sd_i, ed_i = int(sm), int(sd), int(ed)
        sy_i = int(sy) if sy else _infer_year_for_month(sm_i, today)
        if _safe_date(sy_i, sm_i, sd_i) is None:
            continue
        end_dt = _safe_date(sy_i, sm_i, ed_i)
        if end_dt is not None:
            found.append(end_dt)

    for m in _TILDE_END_RE.finditer(text):
        ey, em, ed = m.groups()
        em_i, ed_i = int(em), int(ed)
        ey_i = int(ey) if ey else _infer_year_for_month(em_i, today)
        end_dt = _safe_date(ey_i, em_i, ed_i)
        if end_dt is not None:
            found.append(end_dt)

    for m in _UNTIL_END_RE.finditer(text):
        ey, em, ed = m.groups()
        em_i, ed_i = int(em), int(ed)
        ey_i = int(ey) if ey else _infer_year_for_month(em_i, today)
        end_dt = _safe_date(ey_i, em_i, ed_i)
        if end_dt is not None:
            found.append(end_dt)

    return found


def _is_course_text_expired(text: str, today: date) -> tuple[bool, str]:
    """강좌 제목/일정/요약 텍스트 기준으로 신청기간 만료 또는 마감 여부를 판별합니다."""
    if not text:
        return False, ""
    if _has_explicit_closed_status(text):
        return True, "마감/종료 표기"

    end_dates = _extract_end_dates(text, today)
    if end_dates:
        latest_end = max(end_dates)
        if latest_end < today:
            return True, f"기간 만료(~{latest_end.isoformat()})"
        return False, ""

    # 구체적 일자 없이 'YYYY년 M월'만 명시된 과거 월 공고(예: 2026년 10월 프로그램) 제외
    ym_list: list[tuple[int, int]] = []
    for m in _YM_RANGE_RE.finditer(text):
        sy, sm, ey, em = m.groups()
        sy_i, sm_i, em_i = int(sy), int(sm), int(em)
        ey_i = int(ey) if ey else (sy_i + 1 if em_i < sm_i else sy_i)
        if 1 <= em_i <= 12:
            ym_list.append((ey_i, em_i))
    for m in _YM_SINGLE_RE.finditer(text):
        y_i, m_i = int(m.group(1)), int(m.group(2))
        if 1 <= m_i <= 12:
            ym_list.append((y_i, m_i))

    if ym_list:
        max_ym = max(ym_list)
        if max_ym < (today.year, today.month):
            return True, f"과거 월 프로그램({max_ym[0]}년 {max_ym[1]}월)"

    return False, ""


def _trim_labeled_snippet(raw_snippet: str) -> str:
    stop = _SECTION_STOP_RE.search(raw_snippet)
    snippet = raw_snippet[: stop.start()] if stop else raw_snippet
    return _normalize_ws(snippet)[:90]


def _extract_start_dates(text: str, today: date) -> list[date]:
    """텍스트에서 기간 시작일 또는 단일 일자를 추출합니다."""
    if not text:
        return []
    found: list[date] = []
    for m in _RANGE_MD_RE.finditer(text):
        sy, sm, sd, _, _, _ = m.groups()
        sm_i, sd_i = int(sm), int(sd)
        sy_i = int(sy) if sy else _infer_year_for_month(sm_i, today)
        dt = _safe_date(sy_i, sm_i, sd_i)
        if dt is not None:
            found.append(dt)
    for m in _RANGE_SAME_MONTH_RE.finditer(text):
        sy, sm, sd, _ = m.groups()
        sm_i, sd_i = int(sm), int(sd)
        sy_i = int(sy) if sy else _infer_year_for_month(sm_i, today)
        dt = _safe_date(sy_i, sm_i, sd_i)
        if dt is not None:
            found.append(dt)
    if not found:
        for m in _EXPLICIT_YMD_RE.finditer(text):
            y_i, m_i, d_i = int(m.group(1)), int(m.group(2)), int(m.group(3))
            dt = _safe_date(y_i, m_i, d_i)
            if dt is not None:
                found.append(dt)
    if not found:
        for m in _SHORT_MD_RE.finditer(text):
            m_i, d_i = int(m.group(1)), int(m.group(2))
            if not (1 <= m_i <= 12 and 1 <= d_i <= 31):
                continue
            y_i = _infer_year_for_month(m_i, today)
            dt = _safe_date(y_i, m_i, d_i)
            if dt is not None:
                found.append(dt)
    return found


def _determine_apply_status(
    period_text: str,
    today: date,
    detail_start_iso: str = "",
) -> tuple[str, str]:
    """접수 시작일을 기준으로 ('접수중' | '접수예정', 'YYYY-MM-DD' 또는 '')를 판별합니다."""
    start_dt: date | None = None
    if detail_start_iso:
        try:
            start_dt = date.fromisoformat(detail_start_iso)
        except ValueError:
            start_dt = None

    cleaned_period = _normalize_ws(period_text)
    if start_dt is None and cleaned_period and not cleaned_period.startswith("공고 "):
        candidates = _extract_start_dates(cleaned_period, today)
        if candidates:
            start_dt = min(candidates)

    if start_dt is not None:
        if start_dt > today:
            return "접수예정", start_dt.isoformat()
        return "접수중", start_dt.isoformat()

    if any(kw in cleaned_period for kw in ("접수예정", "모집예정", "신청예정", "준비중", "오픈예정")):
        return "접수예정", ""
    return "접수중", ""


def _extract_main_body(body: str) -> str:
    """상단 메뉴·하단 푸터의 오탐 키워드를 배제하고 실제 게시글 본문 영역만 잘라냅니다."""
    start_markers = (
        "게시물 상세화면",
        "게시물 상세",
        "교육시간",
        "강좌횟수",
        "강좌소개",
        "작성일",
    )
    start_idx = 0
    for marker in start_markers:
        pos = body.find(marker)
        if pos != -1:
            start_idx = pos
            break

    sliced = body[start_idx:]
    end_markers = (
        "강사소개",
        "목록 이전글",
        "목록 배너모음",
        "콘텐츠 만족도 조사",
        "개인정보처리방침",
    )
    end_idx = len(sliced)
    for marker in end_markers:
        pos = sliced.find(marker)
        if pos > 40 and pos < end_idx:
            end_idx = pos
    return sliced[:end_idx]


def _classify_target_text(
    target_text: str, main_body: str, today: date
) -> tuple[str, bool, str]:
    """추출된 모집 대상 텍스트와 본문으로 (추천 트랙, 아동/청소년 제외 여부, 제외 사유)를 판별합니다."""
    t = _normalize_ws(target_text)
    body_no_lib = re.sub(r"[가-힣]*어린이도서관", "", main_body)

    # 1) 명백한 직장인/성인 전용 강좌 제외
    if any(kw in main_body for kw in ("퇴근 후", "직장인", "성인 전용", "성인전용")):
        has_child_in_body = bool(
            _CHILD_GRADE_RANGE_RE.search(main_body)
            or _CHILD_GRADE_MIN_RE.search(main_body)
            or any(kw in body_no_lib for kw in ("유아", "어린이", "초등", "청소년", "중학생"))
        )
        if not has_child_in_body:
            return "", True, "성인/직장인 전용 강좌"

    # 2) '기타 (전체)' / '전체' / '전체연령'은 전체연령 트랙으로 분류, 명백한 성인/일반인 전용은 제외
    if t and re.fullmatch(r"(?:기타\s*\(?전체\)?|전체\s*연령?|전연령)", t):
        return "전체", False, ""
    if t and re.fullmatch(r"(?:성인.*|일반인?|만\s*19세.*|청년.*)", t):
        has_child_in_body = bool(
            _CHILD_GRADE_RANGE_RE.search(main_body)
            or _CHILD_GRADE_MIN_RE.search(main_body)
            or any(kw in body_no_lib for kw in ("유아", "어린이", "초등", "청소년", "중학생", "가족"))
        )
        if not has_child_in_body:
            return "", True, f"아동/청소년 대상 아님({t[:24]})"

    if not t:
        return "", False, ""

    # 3) 출생연도 범위(예: 2020~2024년생, 2022~2025년생)
    by_m = _BIRTH_YEAR_RANGE_RE.search(t)
    if by_m:
        y1, y2 = int(by_m.group(1)), int(by_m.group(2))
        min_y, max_y = min(y1, y2), max(y1, y2)
        oldest_age = today.year - min_y
        youngest_age = today.year - max_y
        if oldest_age < 6:
            return "", True, f"0~5세 영아 전용({min_y}~{max_y}년생)"
        if youngest_age > 13:
            return "", True, f"14세 이상 대상({min_y}~{max_y}년생)"
        if oldest_age <= 9:
            return "6~8세", False, ""
        if youngest_age >= 10:
            return "11~13세", False, ""

    # 4) 초등 학년 범위(예: 초등학생 3~6학년, 초1~2학년, 초등 1~6학년)
    gr_m = _CHILD_GRADE_RANGE_RE.search(t)
    if gr_m:
        g1, g2 = int(gr_m.group(1)), int(gr_m.group(2))
        min_g, max_g = min(g1, g2), max(g1, g2)
        if min_g <= 2 and max_g >= 4:
            return "전체", False, ""
        if min_g >= 3 and max_g >= 4:
            return "11~13세", False, ""
        if max_g <= 3:
            return "6~8세", False, ""
        return "", False, ""

    # 5) 초등 N학년 이상(예: 초등 4학년 이상 권장)
    gmin_m = _CHILD_GRADE_MIN_RE.search(t)
    if gmin_m:
        min_g = int(gmin_m.group(1))
        if min_g >= 3:
            return "11~13세", False, ""
        if min_g <= 2:
            return "전체", False, ""

    # 6) 만 나이 범위(예: 6~7세, 11~13세, 6~13세, 0~5세, 14~24세)
    age_m = _AGE_RANGE_RE.search(t)
    if age_m:
        a1, a2 = int(age_m.group(1)), int(age_m.group(2))
        min_a, max_a = min(a1, a2), max(a1, a2)
        if max_a < 6:
            return "", True, f"0~5세 영유아 전용({min_a}~{max_a}세)"
        if min_a >= 14:
            return "", True, f"14세 이상 전용({min_a}~{max_a}세)"
        if min_a <= 8 and max_a >= 11:
            return "전체", False, ""
        if max_a <= 9:
            return "6~8세", False, ""
        if min_a >= 10:
            return "11~13세", False, ""

    # 7) 키워드 기반 판별
    if any(kw in t for kw in ("[영아]", "영아 전용", "영아전용")):
        return "", True, f"영아 전용({t[:24]})"
    if any(
        kw in t
        for kw in (
            "어린이 및 학부모",
            "초등 전학년",
            "초등전학년",
            "전연령",
            "누구나",
            "초등 이상 청소년을 포함한 가족",
        )
    ) and not any(kw in t for kw in ("유아", "저학년", "고학년", "중학생", "중등")):
        return "전체", False, ""
    if any(kw in t for kw in ("고학년", "중학생", "중등", "청소년")) and not any(
        kw in t for kw in ("유아", "저학년", "초1", "초2", "어린이")
    ):
        return "11~13세", False, ""
    if any(kw in t for kw in ("유아", "저학년", "예비초등", "6~7세")) and not any(
        kw in t for kw in ("고학년", "중학생", "중등")
    ):
        return "6~8세", False, ""

    return "", False, ""


def _extract_target_from_body(main_body: str) -> str:
    """상세 페이지 본문에서 실제 모집 대상(연령/학년) 문구를 추출합니다."""
    # 1) 라벨 기반 대상 문구 우선
    for m in _TARGET_LABEL_RE.finditer(main_body):
        snip = _trim_labeled_snippet(m.group(1))
        if not snip:
            continue
        # 테이블 헤더('강의명 대상 강의일정 강의실') 및 조사('대상으로', '대상자') 오탐 건너뛰기
        if re.match(r"^(?:강의일정|일정|강의실|시간|장소|내용|신청|별\b|자\b|으로|에\b|이\b|은\b|는\b)", snip):
            continue
        return snip[:50]

    # 2) 표(테이블) 내부에 적힌 구체적 아동/청소년 학년·연령 문구 탐색 (예: '초등학생 3~6학년')
    for pattern in (_CHILD_GRADE_RANGE_RE, _CHILD_GRADE_MIN_RE, _BIRTH_YEAR_RANGE_RE, _AGE_RANGE_RE):
        m = pattern.search(main_body)
        if m:
            return _normalize_ws(m.group(0))

    return ""


def _inspect_detail_page_info(url: str, today: date) -> dict:
    """상세 페이지에서 접수/운영기간, 정원 마감, 실제 모집 대상 및 연령 트랙을 통합 검증합니다."""
    empty = {
        "expired": False,
        "reason": "",
        "period": "",
        "app_start_date": "",
        "target": "",
        "inferred_age_group": "",
        "is_non_child": False,
    }
    if not url or not url.startswith(("http://", "https://")):
        return empty
    if url.rstrip("/") in (BAEUMSOOP_LIST_URL.rstrip("/"), SNLIB_URL.rstrip("/")):
        return empty

    try:
        html = fetch_html(url, timeout=12)
    except Exception:
        return empty

    if "WELLCONN" in html or "서비스 접근 대기 중" in html:
        return empty

    parser = CourseHTMLParser(url)
    parser.feed(html)
    full_body = _normalize_ws(" ".join(parser.text_chunks))
    if not full_body:
        return empty

    main_body = _extract_main_body(full_body)

    # 1) 실제 모집 대상 및 성인/영아 전용 여부 추출
    extracted_target = _extract_target_from_body(main_body)
    inferred_age, is_non_child, non_child_reason = _classify_target_text(
        extracted_target, main_body, today
    )
    if is_non_child:
        return {
            **empty,
            "expired": True,
            "is_non_child": True,
            "reason": f"상세페이지 대상 제외({non_child_reason})",
            "target": extracted_target,
        }

    # 2) 정원 마감(예: 정원 20명 / 총20명 + 대기접수) 판별
    cap_m = _CAPACITY_FULL_RE.search(main_body)
    if cap_m:
        cur_cnt, max_cnt = int(cap_m.group(1)), int(cap_m.group(2))
        if max_cnt > 0 and cur_cnt >= max_cnt:
            return {
                **empty,
                "expired": True,
                "reason": f"상세페이지 정원 마감({cur_cnt}/{max_cnt}명)",
                "target": extracted_target,
                "inferred_age_group": inferred_age,
            }

    # 3) 접수/신청/모집 기간 판별
    app_snippets = [
        _trim_labeled_snippet(m.group(1))
        for m in _APP_PERIOD_LABEL_RE.finditer(main_body)
    ]
    app_snippets = [s for s in app_snippets if s]
    extracted_period = app_snippets[0] if app_snippets else ""

    app_end_dates: list[date] = []
    app_start_dates: list[date] = []
    for snip in app_snippets:
        if _has_explicit_closed_status(snip):
            return {
                **empty,
                "expired": True,
                "reason": f"상세페이지 마감({snip[:40]})",
                "period": extracted_period,
                "target": extracted_target,
                "inferred_age_group": inferred_age,
            }
        app_end_dates.extend(_extract_end_dates(snip, today))
        app_start_dates.extend(_extract_start_dates(snip, today))

    earliest_app_start_iso = min(app_start_dates).isoformat() if app_start_dates else ""

    if app_end_dates:
        latest_app_end = max(app_end_dates)
        if latest_app_end < today:
            return {
                **empty,
                "expired": True,
                "reason": f"상세페이지 신청기간 만료(~{latest_app_end.isoformat()})",
                "period": extracted_period,
                "app_start_date": earliest_app_start_iso,
                "target": extracted_target,
                "inferred_age_group": inferred_age,
            }
        return {
            **empty,
            "period": extracted_period,
            "app_start_date": earliest_app_start_iso,
            "target": extracted_target,
            "inferred_age_group": inferred_age,
        }

    # 4) 접수기간이 '~ 마감 시'처럼 개방형이거나 미표기면 운영/교육/공연 기간 검증
    op_snippets = [
        _trim_labeled_snippet(m.group(1))
        for m in _OP_PERIOD_LABEL_RE.finditer(main_body)
    ]
    op_snippets.extend(
        _trim_labeled_snippet(m.group(1))
        for m in _STANDALONE_DATE_LABEL_RE.finditer(main_body)
    )
    op_snippets = [s for s in op_snippets if s]

    op_end_dates: list[date] = []
    op_start_dates: list[date] = []
    for snip in op_snippets:
        op_end_dates.extend(_extract_end_dates(snip, today))
        op_start_dates.extend(_extract_start_dates(snip, today))

    if op_end_dates:
        latest_op_end = max(op_end_dates)
        if latest_op_end < today:
            return {
                **empty,
                "expired": True,
                "reason": f"상세페이지 수업/운영기간 종료(~{latest_op_end.isoformat()})",
                "period": extracted_period,
                "target": extracted_target,
                "inferred_age_group": inferred_age,
            }

    if op_start_dates:
        latest_op_start = max(op_start_dates)
        if latest_op_start < today:
            return {
                **empty,
                "expired": True,
                "reason": f"상세페이지 수업 이미 개강({latest_op_start.isoformat()})",
                "period": extracted_period,
                "target": extracted_target,
                "inferred_age_group": inferred_age,
            }

    # 5) 운영기간 표기가 전혀 없는 개방형('~ 마감 시') 공고는 접수 시작 후 30일 경과 시 노후 마감으로 제외
    if app_start_dates and not op_start_dates and not op_end_dates:
        latest_app_start = max(app_start_dates)
        if (today - latest_app_start).days > 30:
            return {
                **empty,
                "expired": True,
                "reason": f"개방형 선착순 접수 개시 30일 경과({latest_app_start.isoformat()})",
                "period": extracted_period,
                "target": extracted_target,
                "inferred_age_group": inferred_age,
            }

    return {
        **empty,
        "period": extracted_period,
        "app_start_date": earliest_app_start_iso,
        "target": extracted_target,
        "inferred_age_group": inferred_age,
    }


def filter_expired_courses(courses: list[dict], today: date) -> list[dict]:
    """신청기간 만료·마감·성인 전용 강좌를 제외하고 상세페이지 기준으로 대상/연령 트랙을 교정합니다."""
    if not courses:
        return []

    text_passed: list[dict] = []
    for course in courses:
        title = str(course.get("title", ""))
        period = str(course.get("period", ""))
        summary = str(course.get("summary", ""))
        url = _normalize_course_url(str(course.get("url", "")))
        if url:
            course["url"] = url
        if url and not _is_valid_post_url(url):
            print(f"[비강좌 URL 제외] {title} ({url})")
            continue
        if any(kw in period for kw in ("대기접수", "관심항목 추가 대")):
            print(f"[정원마감 제외] {title} ({period[:40]})")
            continue
        if "관심항목" in period:
            period = _normalize_ws(re.sub(r"관심항목.*$", "", period))
            course["period"] = period
        # '공고 2026-11-05' 같은 등록일은 마감일이 아니므로 period 검사 시 제외
        period_for_check = "" if period.startswith("공고 ") else period
        combined = " | ".join(p for p in (title, period_for_check, summary) if p)
        expired, reason = _is_course_text_expired(combined, today)
        if expired:
            print(f"[기간만료 제외] {title} ({reason})")
            continue
        text_passed.append(course)

    if not text_passed:
        return []

    active: list[dict] = []
    detail_results: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        future_map = {
            pool.submit(_inspect_detail_page_info, str(c.get("url", "")), today): idx
            for idx, c in enumerate(text_passed)
        }
        for future in as_completed(future_map):
            idx = future_map[future]
            try:
                detail_results[idx] = future.result()
            except Exception:
                detail_results[idx] = {}

    placeholder_targets = ("", "6~8세 수준", "11~13세 수준", "홈페이지 확인", "전체")
    for idx, course in enumerate(text_passed):
        info = detail_results.get(idx) or {}
        if info.get("expired"):
            print(f"[검증 제외] {course.get('title', '')} ({info.get('reason', '기간/대상 부적합')})")
            continue

        extracted_period = str(info.get("period", ""))
        cur_period = _normalize_ws(str(course.get("period", "")))
        if (
            extracted_period
            and re.search(r"\d", extracted_period)
            and (
                not cur_period
                or cur_period == "홈페이지 확인"
                or cur_period.startswith("공고 ")
                or any(bad in cur_period for bad in ("관심항목", "모집인원", "대기접수"))
            )
        ):
            course["period"] = extracted_period[:48]

        extracted_target = str(info.get("target", ""))
        if extracted_target and re.fullmatch(r"기타\s*\(?전체\)?", extracted_target):
            extracted_target = "전체연령"
        cur_target = _normalize_ws(str(course.get("target", "")))
        if extracted_target and (
            cur_target in placeholder_targets or cur_target.endswith("수준")
        ):
            course["target"] = extracted_target[:48]

        inferred_age = str(info.get("inferred_age_group", ""))
        cur_age = str(course.get("age_group", ""))
        if inferred_age in ("6~8세", "11~13세", "전체") and inferred_age != cur_age:
            print(
                f"[대상교정] {course.get('title', '')}: {cur_age} → {inferred_age} "
                f"(상세페이지 대상: {extracted_target or '확인'})"
            )
            course["age_group"] = inferred_age
            if extracted_target:
                course["target"] = extracted_target[:48]
            elif inferred_age == "전체" and cur_target.endswith("수준"):
                course["target"] = "전체연령"

        apply_status, apply_start_iso = _determine_apply_status(
            str(course.get("period", "")),
            today,
            detail_start_iso=str(info.get("app_start_date", ""))
            or str(course.get("apply_start_date", "")),
        )
        course["apply_status"] = apply_status
        course["apply_start_date"] = apply_start_iso

        active.append(course)

    return active


def filter_and_summarize_rule_based(
    candidates: list[dict],
    target_tracks: tuple[str, ...] = ("6~8세", "11~13세", "전체"),
    today: date | None = None,
) -> list[dict]:
    """Gemini API를 사용할 수 없을 때 규칙·키워드 기반으로 신청형 수업을 6~8세 / 11~13세 / 전체로 선별합니다."""
    today = today or datetime.now(KST).date()
    young_only_kw = ("6세", "7세", "8세", "유아", "예비초등", "저학년", "초등 1", "초등 2", "초1", "초2", "동화", "인형극")
    young_kw = young_only_kw + ("어린이", "초등", "가족", "생태")
    older_only_kw = ("11세", "12세", "13세", "고학년", "초등 4", "초등 5", "초등 6", "초4", "초5", "초6", "중학생", "중등", "청소년", "수련관")
    older_kw = older_only_kw + ("초등", "코딩", "메이커", "미디어", "과학", "로봇", "토론", "독서교실", "역사", "박물관", "생태", "특강")
    action_kw = ("수강", "강좌", "수업", "교실", "특강", "아카데미", "체험", "교육", "워크숍", "캠프", "모집", "접수", "신청", "예약")
    exclude_kw = NON_CLASS_EXCLUDE_KEYWORDS + (
        "성인",
        "어르신",
        "시니어",
        "노인",
        "실버",
        "영유아",
        "[영아]",
        "베이비",
        "임산부",
        "태교",
        "마감",
        "종료",
    )

    by_track: dict[str, list[dict]] = {"6~8세": [], "11~13세": [], "전체": []}
    seen_fp: set[str] = set()
    for item in candidates:
        raw = _normalize_ws(str(item.get("raw_text", "")))
        if not raw:
            continue
        if any(ex in raw for ex in exclude_kw):
            continue
        if not any(act in raw for act in action_kw):
            continue

        cleaned_title, found_date = _clean_post_title(raw)
        expired, _ = _is_course_text_expired(cleaned_title, today)
        if expired:
            continue
        fp = _title_fingerprint(cleaned_title)
        if fp and fp in seen_fp:
            continue

        raw_no_lib = re.sub(r"[가-힣]*어린이도서관", "", raw)
        is_older_only = any(kw in raw for kw in older_only_kw) or item.get("category") == "청소년"
        is_young_only = any(kw in raw_no_lib for kw in young_only_kw)
        is_older = is_older_only or (any(kw in raw for kw in older_kw) and not is_young_only)
        is_young = is_young_only or (any(kw in raw_no_lib for kw in young_kw) and not is_older_only)
        if not is_young and not is_older:
            continue

        # 두 연령대 모두 참여 가능한 공통 수업은 '전체' 트랙으로 분류
        if is_older and not is_young:
            track = "11~13세"
        elif is_young and not is_older:
            track = "6~8세"
        elif "전체" in target_tracks:
            track = "전체"
        else:
            track = "11~13세" if "11~13세" in target_tracks else "6~8세"

        if track not in target_tracks or len(by_track[track]) >= 4:
            continue

        if fp:
            seen_fp.add(fp)
        title = cleaned_title[:48] + ("…" if len(cleaned_title) > 48 else "")
        by_track[track].append(
            {
                "id": item["id"],
                "age_group": track,
                "title": title,
                "institution": item.get("source", "성남시 공공기관"),
                "target": "전체 (초등·가족 공통)" if track == "전체" else f"{track} 수준",
                "period": f"공고 {found_date}" if found_date else "홈페이지 확인",
                "summary": "",
                "url": _normalize_course_url(item.get("url") or BAEUMSOOP_LIST_URL),
            }
        )

    result: list[dict] = []
    for t in target_tracks:
        result.extend(by_track.get(t, []))
    return result


def extract_json_payload(text: str) -> list[dict]:
    """LLM 응답 문자열에서 JSON 배열 또는 courses 리스트를 안전하게 파싱합니다."""
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned)
    if fenced:
        cleaned = fenced.group(1).strip()

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        arr_match = re.search(r"(\[[\s\S]*\])", cleaned)
        obj_match = re.search(r"(\{[\s\S]*\})", cleaned)
        snippet = arr_match.group(1) if arr_match else (obj_match.group(1) if obj_match else "")
        if not snippet:
            raise ValueError(f"JSON 형식을 찾을 수 없습니다: {text[:300]}")
        data = json.loads(snippet)

    if isinstance(data, dict):
        items = data.get("courses") or data.get("items") or []
        return items if isinstance(items, list) else []
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return []


def filter_and_summarize_with_gemini(
    candidates: list[dict],
    api_key: str,
    model: str,
    today_str: str,
    target_tracks: tuple[str, ...] = ("6~8세", "11~13세", "전체"),
) -> list[dict]:
    """수집된 후보에서 사전 신청형 수업을 6~8세 / 11~13세 / 전체 트랙별로 필터링·요약합니다."""
    trimmed = candidates[:60]
    tracks_desc = "\n".join(
        f"   - `{t}`: {AGE_TRACK_SPECS[t]['desc']}" for t in target_tracks
    )
    prompt = f"""오늘은 {today_str} (한국 시간)입니다.
아래는 성남시 공공기관(유스센터 전체, 육아종합지원센터, 도서관, 생태학습원, 식물원, 박물관, 문화예술교육센터, 아트센터, 잡월드 등)에서 수집한 후보 데이터입니다.

[엄격한 선별 기준]
1. **사전 신청(수강신청/참가예약/접수)을 통해 직접 참여해 듣는 수업·강좌·교실·특강·체험 교육 프로그램**만 선별하세요.
   - **현재 접수 중인 수업뿐 아니라, 아직 신청기간 이전(곧 접수 시작 예정/준비중)인 수업도 반드시 포함**하세요.
2. **절대 제외 항목 (하나라도 해당하면 무조건 탈락)**:
   - 열람실·자료실 좌석/개방/이용시간/휴관/개관 안내, 자유수영 등 단순 시설 이용
   - 단순 관람·전시·시설 이용 안내 (사전 신청하는 교육·체험·인형극 수업이 아닌 경우)
   - 도서 대출·반납·희망도서·신착도서·시설공사·주차·채용·강사모집·입찰·보육교직원 교육 공지
   - 성인 전용, 시니어 전용, 0~5세 영아 전용([영아])
   - 신청기간(접수기간)이 오늘({today_str}) 이전으로 이미 지났거나 마감·종료된 수업
3. 선별한 수업은 아래 요청된 연령 트랙 중 가장 알맞은 쪽으로 정확히 분류하세요(각 트랙당 최대 4건):
{tracks_desc}
   - 초등 전학년(1~6학년), 어린이·가족 전체, 전연령, 기타(전체) 등 6~8세와 11~13세 **모두** 참여 가능한 수업은 반드시 `전체`로 분류하고 `target`에 `전체연령`을 명시하세요.
   - 같은 기관의 1회차/2회차·1반/2반 등 동일 강좌·공연은 대표 1건만 선별하고 중복 선별하지 마세요.
   - 육아종합지원센터의 [유아]/2020년생(만 6세) 포함 부모자녀체험·어린이극장·요리쿡·목공놀이는 `6~8세` 트랙으로 선별하세요.
   - 유스센터(판교·서현·정자·야탑·중원·수정·양지·은행) 강좌는 대상 학년/연령에 맞춰 `6~8세`, `11~13세`, 또는 `전체`로 분류하세요.
4. 입력 데이터에 있는 사실과 URL만 사용하고, 없는 정보는 추측하지 마세요(불명확하면 "홈페이지 확인").
5. 아래 JSON 스키마로만 응답하세요. 적합한 수업이 없으면 `{{"courses": []}}`를 반환하세요.

{{
  "courses": [
    {{
      "id": "입력 항목의 id 그대로 유지",
      "age_group": "6~8세, 11~13세, 또는 전체",
      "title": "수업명 (25자 이내 간결하게)",
      "institution": "운영 기관명 (예: 판교환경생태학습원, 판교어린이도서관)",
      "target": "대상 (예: 6~7세 유아, 초등 4~6학년, 초등 1~6학년)",
      "period": "접수 또는 수업 일정 (짧게)",
      "summary": "수업 핵심 내용 1줄 (35자 이내)",
      "url": "입력 항목의 url 그대로 유지"
    }}
  ]
}}

[수집 데이터]
{json.dumps(trimmed, ensure_ascii=False)}
"""
    raw_resp = call_gemini_api(prompt, api_key, model=model, json_mode=True)
    items = extract_json_payload(raw_resp)
    return [
        item
        for item in items
        if _normalize_age_group(str(item.get("age_group", "")), str(item.get("target", "")))
        in target_tracks
    ]


def discover_via_gemini_search(
    api_key: str,
    model: str,
    today_str: str,
    seen_ids: set[str],
    target_tracks: tuple[str, ...] = ("6~8세", "11~13세"),
) -> list[dict]:
    """성남시 배움숲·생태원·박물관·청소년수련관·도서관 등을 연령 트랙별로 Gemini 웹 검색으로 탐색합니다."""
    fresh: list[dict] = []
    local_seen: set[str] = set()

    for track in target_tracks:
        spec = AGE_TRACK_SPECS[track]
        print(f"[탐색] Gemini 웹 검색으로 [{track}] 성남시 신청형 공공 수업을 찾는 중...")

        if track == "6~8세":
            priority_orgs = (
                "성남시 배움숲(sugang.seongnam.go.kr), 성남시 유스센터(판교·서현·정자·야탑·중원·수정·양지·은행, snyouth.or.kr), "
                "성남시 육아종합지원센터(부모자녀체험·어린이극장·요리쿡·목공놀이, sneducare.or.kr), "
                "판교어린이도서관/중원어린이도서관 등 성남시 시립도서관(snlib.go.kr), "
                "판교환경생태학습원(ppark.seongnam.go.kr), 맹산환경생태학습원(mpark.seongnam.go.kr), "
                "에코성남/탄천습지생태원(eco.seongnam.go.kr), 은행식물원, 판교박물관(museum.seongnam.go.kr), "
                "성남문화예술교육센터 꿈꾸는예술터(snarte.or.kr), 한국잡월드 어린이체험관"
            )
        else:
            priority_orgs = (
                "성남시 배움숲(sugang.seongnam.go.kr), 성남시 유스센터 전체(판교·서현·정자·야탑·중원·수정·양지·은행, snyouth.or.kr), "
                "성남시 시립도서관(snlib.go.kr), 판교환경생태학습원/맹산환경생태학습원/에코성남(eco.seongnam.go.kr), "
                "판교박물관/성남시박물관(museum.seongnam.go.kr), 성남문화예술교육센터/성남아트센터(snarte.or.kr, snart.or.kr), "
                "한국잡월드 청소년체험관/메카이브(koreajobworld.or.kr)"
            )

        prompt = f"""오늘은 {today_str} (한국 시간)입니다.
Google 검색을 사용해 성남시 공공기관에서 현재 접수 중이거나 곧 모집 예정인
**[{track}] ({spec['desc']})** 대상의 **사전 신청해서 듣는 수업·강좌·교실·체험 교육 프로그램**을 최대 4건 찾으세요.

[중점 탐색 기관]
{priority_orgs}

[절대 제외]
- 열람실·좌석·휴관·운영시간 안내, 단순 전시·박물관 관람 안내 (수업 신청이 아닌 것)
- 성인 전용, 시니어 전용, 0~5세 영유아 전용, 신청기간이 오늘({today_str}) 이전으로 이미 지났거나 마감·종료된 과거 수업
- 검색으로 확인되지 않은 임의 창작 정보 (확실한 수업이 없으면 빈 배열 반환)

[출력 형식 — 설명 문구 없이 JSON만 출력]
```json
{{
  "courses": [
    {{
      "age_group": "{track}",
      "title": "수업명 (25자 이내)",
      "institution": "운영 기관명 (예: 판교환경생태학습원)",
      "target": "대상 (예: {track} / 해당 학년)",
      "period": "접수 또는 수업 일정",
      "summary": "수업 핵심 내용 1줄 (35자 이내)",
      "url": "해당 수업을 신청하거나 확인할 수 있는 정확한 페이지 URL"
    }}
  ]
}}
```
"""
        try:
            raw_resp = call_gemini_api(prompt, api_key, model=model, use_google_search=True)
        except Exception as exc:
            print(f"[경고] Gemini 웹 검색([{track}]) 중단: {exc}")
            if "HTTP 429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                print("[안내] Gemini 웹 검색 할당량 제한으로 나머지 트랙 웹 검색을 생략합니다.")
                break
            continue
        courses = extract_json_payload(raw_resp)
        for item in courses:
            title = _normalize_ws(str(item.get("title", "")))
            if not title:
                continue
            if any(ex in title for ex in NON_CLASS_EXCLUDE_KEYWORDS):
                continue
            institution = _normalize_ws(str(item.get("institution", "")))
            url = _normalize_ws(str(item.get("url", "")))
            if not url.startswith(("http://", "https://")):
                url = BAEUMSOOP_LIST_URL
            cid = _make_course_id(title, institution, url)
            if cid in seen_ids or cid in local_seen:
                continue
            local_seen.add(cid)
            item["id"] = cid
            item["age_group"] = track
            item["url"] = url
            fresh.append(item)

    return fresh


def load_seen_posts() -> list[str]:
    if not SEEN_POSTS_PATH.exists():
        return []
    try:
        data = json.loads(SEEN_POSTS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(x) for x in data]
    except Exception as exc:
        print(f"[경고] seen_posts.json 읽기 실패({exc}) — 빈 목록으로 초기화합니다.")
    return []


def save_seen_posts(seen_list: list[str]) -> None:
    deduped = list(dict.fromkeys(seen_list))[-MAX_SEEN_POSTS:]
    SEEN_POSTS_PATH.write_text(
        json.dumps(deduped, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def get_web_briefing_url() -> str:
    return os.getenv("WEB_BRIEFING_URL", DEFAULT_WEB_BRIEFING_URL).strip() or DEFAULT_WEB_BRIEFING_URL


def load_web_archive() -> list[dict]:
    if not WEB_DATA_PATH.exists():
        return []
    try:
        data = json.loads(WEB_DATA_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("courses"), list):
            return [item for item in data["courses"] if isinstance(item, dict)]
    except Exception as exc:
        print(f"[경고] docs/courses.json 읽기 실패({exc}) — 새로 생성합니다.")
    return []


def _render_web_briefing_html(payload: dict) -> str:
    """GitHub Pages 공유용 모바일·PC 반응형 정적 웹페이지(docs/index.html)를 생성합니다."""
    updated_at = html_lib.escape(str(payload.get("updated_at", "")))
    updated_date = html_lib.escape(str(payload.get("updated_date", "")))
    total_count = int(payload.get("total_count", 0))
    today_new_count = int(payload.get("today_new_count", 0))
    count_open = int(payload.get("count_open", 0))
    count_upcoming = int(payload.get("count_upcoming", 0))
    count_6 = int(payload.get("count_6_8", 0))
    count_11 = int(payload.get("count_11_13", 0))
    count_all = int(payload.get("count_all", 0))
    # </script> 태그가 JSON 내부에 포함되더라도 스크립트 블록이 깨지지 않도록 안전 이스케이프
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>성남시 공공 교육·체험 데일리 브리핑</title>
  <meta name="description" content="성남시 6~8세, 11~13세, 전체 대상 사전 신청 가능·예정 공공 교육·체험 수업 매일 자동 브리핑 ({updated_date})" />
  <meta property="og:title" content="성남시 공공 교육·체험 데일리 브리핑" />
  <meta property="og:description" content="신청중({count_open}건) · 신청예정({count_upcoming}건) | 6~8세({count_6}) · 11~13세({count_11}) · 전체({count_all}) ({updated_date})" />
  <meta property="og:type" content="website" />
  <style>
    :root {{
      --bg: #f6f8fc;
      --surface: #ffffff;
      --surface-soft: #f1f5f9;
      --text: #0f172a;
      --text-muted: #475569;
      --border: #e2e8f0;
      --primary: #2563eb;
      --primary-hover: #1d4ed8;
      --young-bg: #fef3c7;
      --young-fg: #92400e;
      --older-bg: #e0e7ff;
      --older-fg: #3730a3;
      --all-bg: #e0f2fe;
      --all-fg: #0369a1;
      --new-bg: #dcfce7;
      --new-fg: #166534;
      --radius: 16px;
      --shadow: 0 4px 16px rgba(15, 23, 42, 0.05);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: "Pretendard", "Apple SD Gothic Neo", "Noto Sans KR", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }}
    .wrap {{
      max-width: 980px;
      margin: 0 auto;
      padding: 20px 16px 56px;
    }}
    .hero {{
      background: linear-gradient(135deg, #1e3a8a 0%, #2563eb 55%, #0284c7 100%);
      color: #ffffff;
      border-radius: 22px;
      padding: 24px 22px;
      box-shadow: 0 12px 28px rgba(37, 99, 235, 0.22);
    }}
    .hero-top {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
      flex-wrap: wrap;
    }}
    .hero h1 {{
      margin: 0;
      font-size: clamp(1.3rem, 3.8vw, 1.75rem);
      font-weight: 800;
      letter-spacing: -0.02em;
    }}
    .hero p {{
      margin: 6px 0 0;
      font-size: 0.92rem;
      color: rgba(255, 255, 255, 0.9);
    }}
    .share-btn {{
      appearance: none;
      border: 1px solid rgba(255, 255, 255, 0.35);
      background: rgba(255, 255, 255, 0.16);
      color: #ffffff;
      padding: 9px 14px;
      border-radius: 999px;
      font-size: 0.85rem;
      font-weight: 700;
      cursor: pointer;
      backdrop-filter: blur(6px);
      transition: background 0.15s ease;
    }}
    .share-btn:hover {{ background: rgba(255, 255, 255, 0.26); }}
    .meta-row {{
      margin-top: 16px;
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 10px;
    }}
    .stat {{
      background: rgba(255, 255, 255, 0.14);
      border-radius: 12px;
      padding: 10px 12px;
      text-align: center;
    }}
    .stat .val {{
      display: block;
      font-size: 1.2rem;
      font-weight: 800;
    }}
    .stat .lbl {{
      font-size: 0.76rem;
      color: rgba(255, 255, 255, 0.86);
    }}
    .updated-badge {{
      margin-top: 12px;
      font-size: 0.8rem;
      color: rgba(255, 255, 255, 0.88);
    }}
    .controls {{
      position: sticky;
      top: 0;
      z-index: 20;
      background: rgba(246, 248, 252, 0.92);
      backdrop-filter: blur(8px);
      padding: 14px 0 12px;
      margin-top: 8px;
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      justify-content: space-between;
    }}
    .tabs {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }}
    .tab {{
      appearance: none;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text-muted);
      padding: 8px 14px;
      border-radius: 999px;
      font-size: 0.86rem;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.15s ease;
    }}
    .tab.active {{
      background: var(--text);
      border-color: var(--text);
      color: #ffffff;
    }}
    .search-box {{
      flex: 1 1 220px;
      max-width: 320px;
    }}
    .search-box input {{
      width: 100%;
      padding: 9px 14px;
      border: 1px solid var(--border);
      border-radius: 999px;
      background: var(--surface);
      font-size: 0.88rem;
      color: var(--text);
      outline: none;
    }}
    .search-box input:focus {{
      border-color: var(--primary);
      box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.12);
    }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
      gap: 14px;
      margin-top: 6px;
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 18px;
      box-shadow: var(--shadow);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .badges {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 0.76rem;
      font-weight: 700;
    }}
    .badge-young {{ background: var(--young-bg); color: var(--young-fg); }}
    .badge-older {{ background: var(--older-bg); color: var(--older-fg); }}
    .badge-all {{ background: var(--all-bg); color: var(--all-fg); }}
    .badge-open {{ background: #dcfce7; color: #166534; }}
    .badge-upcoming {{ background: #ffedd5; color: #c2410c; }}
    .badge-new {{ background: #fce7f3; color: #9d174d; }}
    .section-block {{ margin-top: 22px; }}
    .section-block:first-child {{ margin-top: 8px; }}
    .section-head {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin: 0 0 12px;
      padding-bottom: 8px;
      border-bottom: 2px solid var(--border);
    }}
    .section-head h2 {{
      margin: 0;
      font-size: 1.08rem;
      font-weight: 800;
      color: var(--text);
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .section-sub {{
      font-size: 0.8rem;
      color: var(--text-muted);
      font-weight: 600;
    }}
    .controls-row {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      justify-content: space-between;
      width: 100%;
    }}
    .badge-inst {{
      background: var(--surface-soft);
      color: var(--text-muted);
      font-weight: 600;
    }}
    .card-title {{
      margin: 0;
      font-size: 1.03rem;
      font-weight: 800;
      line-height: 1.4;
      color: var(--text);
      word-break: keep-all;
    }}
    .card-meta {{
      margin: 0;
      padding: 0;
      list-style: none;
      display: flex;
      flex-direction: column;
      gap: 5px;
      font-size: 0.86rem;
      color: var(--text-muted);
    }}
    .card-meta strong {{
      color: var(--text);
      font-weight: 700;
      margin-right: 4px;
    }}
    .card-footer {{
      margin-top: auto;
      padding-top: 8px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      border-top: 1px solid var(--surface-soft);
    }}
    .seen-date {{
      font-size: 0.75rem;
      color: #64748b;
    }}
    .cta {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 9px 14px;
      border-radius: 10px;
      background: var(--primary);
      color: #ffffff;
      text-decoration: none;
      font-size: 0.85rem;
      font-weight: 700;
      transition: background 0.15s ease;
    }}
    .cta:hover {{ background: var(--primary-hover); }}
    .empty {{
      background: var(--surface);
      border: 1px dashed var(--border);
      border-radius: var(--radius);
      padding: 36px 20px;
      text-align: center;
      color: var(--text-muted);
      margin-top: 12px;
    }}
    .empty button {{
      margin-top: 12px;
      padding: 8px 16px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--surface-soft);
      color: var(--text);
      font-weight: 700;
      cursor: pointer;
    }}
    footer {{
      margin-top: 32px;
      text-align: center;
      font-size: 0.78rem;
      color: #64748b;
      line-height: 1.7;
    }}
    @media (max-width: 600px) {{
      .meta-row {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .search-box {{ max-width: none; }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <header class="hero">
      <div class="hero-top">
        <div>
          <h1>📚 성남시 공공 교육·체험 브리핑</h1>
          <p>6~8세 · 11~13세 사전 신청 가능한 공공 수업을 매일 자동으로 모아 정리합니다.</p>
        </div>
        <button class="share-btn" id="shareBtn" type="button">🔗 페이지 공유</button>
      </div>
      <div class="meta-row" style="grid-template-columns: repeat(auto-fit, minmax(110px, 1fr));">
        <div class="stat"><span class="val">{count_open}건</span><span class="lbl">🟢 현재 신청중</span></div>
        <div class="stat"><span class="val">{count_upcoming}건</span><span class="lbl">📅 신청 예정</span></div>
        <div class="stat"><span class="val">{count_6}건</span><span class="lbl">🐣 6~8세</span></div>
        <div class="stat"><span class="val">{count_11}건</span><span class="lbl">🚀 11~13세</span></div>
        <div class="stat"><span class="val">{count_all}건</span><span class="lbl">👨‍👩‍👧‍👦 전체연령</span></div>
      </div>
      <div class="updated-badge">🕒 최종 업데이트: {updated_at} (신청기간 만료 항목 자동 제외 · 접수 전 예정 강좌 포함)</div>
    </header>

    <section class="controls" aria-label="필터 및 검색">
      <div class="controls-row">
        <div class="tabs" id="statusTabs">
          <button class="tab active" type="button" data-status="all">전체 상태 ({total_count})</button>
          <button class="tab" type="button" data-status="접수중">🟢 현재 신청중 ({count_open})</button>
          <button class="tab" type="button" data-status="접수예정">📅 신청 예정 ({count_upcoming})</button>
        </div>
        <div class="search-box">
          <input id="searchInput" type="search" placeholder="기관명·수업명 검색 (예: 유스센터, 육아, 도서관, 생태)" />
        </div>
      </div>
      <div class="controls-row">
        <div class="tabs" id="filterTabs">
          <button class="tab active" type="button" data-filter="all">모든 연령 ({total_count})</button>
          <button class="tab" type="button" data-filter="today">✨ 오늘 신규 ({today_new_count})</button>
          <button class="tab" type="button" data-filter="6~8세">🐣 6~8세 ({count_6})</button>
          <button class="tab" type="button" data-filter="11~13세">🚀 11~13세 ({count_11})</button>
          <button class="tab" type="button" data-filter="전체">👨‍👩‍👧‍👦 전체연령 ({count_all})</button>
        </div>
      </div>
    </section>

    <main id="courseSections" aria-live="polite"></main>
    <div id="emptyState" class="empty" hidden>
      <div id="emptyMsg">조건에 맞는 수업이 없습니다.</div>
      <button id="resetBtn" type="button">필터 초기화</button>
    </div>

    <footer>
      수집 대상: 성남시 배움숲 · 유스센터(판교·서현·정자·야탑·중원·수정·양지·은행) · 성남시 육아종합지원센터 · 시립도서관(어린이도서관 포함) · 판교/맹산환경생태학습원 · 성남시 박물관 · 성남문화예술교육센터 · 성남아트센터<br />
      ※ 선착순 조기 마감이나 일정 변경이 있을 수 있으니 신청 전 기관 홈페이지에서 최종 내용을 확인해 주세요.
    </footer>
  </div>

  <script id="briefing-data" type="application/json">{safe_json}</script>
  <script>
    (function () {{
      const payload = JSON.parse(document.getElementById("briefing-data").textContent || "{{}}");
      const courses = Array.isArray(payload.courses) ? payload.courses : [];
      const updatedDate = payload.updated_date || "";
      let activeStatus = "all";
      let activeFilter = "all";
      let searchQuery = "";

      const sectionsEl = document.getElementById("courseSections");
      const emptyEl = document.getElementById("emptyState");
      const emptyMsg = document.getElementById("emptyMsg");
      const searchInput = document.getElementById("searchInput");
      const statusTabs = Array.from(document.querySelectorAll("#statusTabs .tab"));
      const tabs = Array.from(document.querySelectorAll("#filterTabs .tab"));

      function esc(str) {{
        return String(str || "")
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;")
          .replace(/'/g, "&#39;");
      }}

      function safeUrl(url) {{
        const u = String(url || "").trim();
        return /^https?:\\/\\//i.test(u) ? u : "{BAEUMSOOP_LIST_URL}";
      }}

      function calcDDay(startIso) {{
        if (!startIso || !updatedDate) return "";
        const s = new Date(startIso + "T00:00:00");
        const t = new Date(updatedDate + "T00:00:00");
        const diff = Math.round((s - t) / 86400000);
        return diff > 0 ? "D-" + diff : "";
      }}

      function renderCard(c) {{
        const isUpcoming = c.apply_status === "접수예정";
        const dday = isUpcoming ? calcDDay(c.apply_start_date) : "";
        const statusBadge = isUpcoming
          ? '<span class="badge badge-upcoming">📅 신청예정' + (dday ? " " + dday : "") + "</span>"
          : '<span class="badge badge-open">🟢 신청중</span>';
        const trackBadge =
          c.age_group === "6~8세"
            ? '<span class="badge badge-young">🐣 6~8세</span>'
            : c.age_group === "전체"
              ? '<span class="badge badge-all">👨‍👩‍👧‍👦 전체연령</span>'
              : '<span class="badge badge-older">🚀 11~13세</span>';
        const displayTitle =
          c.age_group === "전체" && !String(c.title || "").includes("전체연령")
            ? "[전체연령] " + String(c.title || "")
            : String(c.title || "");
        const newBadge = c.is_new_today
          ? '<span class="badge badge-new">NEW 오늘</span>'
          : "";
        const instBadge = c.institution
          ? '<span class="badge badge-inst">' + esc(c.institution) + "</span>"
          : "";
        const metaRows = [];
        if (c.target) metaRows.push("<li><strong>대상</strong>" + esc(c.target) + "</li>");
        if (c.period && c.period !== "홈페이지 확인") {{
          metaRows.push("<li><strong>일정</strong>" + esc(c.period) + "</li>");
        }}
        if (c.summary) metaRows.push("<li><strong>내용</strong>" + esc(c.summary) + "</li>");
        const seenLabel = c.first_seen ? "수집일 " + esc(c.first_seen) : "";

        return (
          '<article class="card">' +
            '<div class="badges">' + statusBadge + trackBadge + newBadge + instBadge + "</div>" +
            '<h2 class="card-title">' + esc(displayTitle) + "</h2>" +
            '<ul class="card-meta">' + metaRows.join("") + "</ul>" +
            '<div class="card-footer">' +
              '<span class="seen-date">' + seenLabel + "</span>" +
              '<a class="cta" href="' + esc(safeUrl(c.url)) + '" target="_blank" rel="noopener noreferrer">' +
                (isUpcoming ? "일정 확인하기 →" : "신청 바로가기 →") +
              "</a>" +
            "</div>" +
          "</article>"
        );
      }}

      function render() {{
        const q = searchQuery.trim().toLowerCase();
        const filtered = courses.filter((c) => {{
          const st = c.apply_status === "접수예정" ? "접수예정" : "접수중";
          if (activeStatus !== "all" && st !== activeStatus) return false;
          if (activeFilter === "today" && !c.is_new_today) return false;
          if ((activeFilter === "6~8세" || activeFilter === "11~13세" || activeFilter === "전체") && c.age_group !== activeFilter) return false;
          if (q) {{
            const hay = [c.title, c.institution, c.target, c.period, c.summary, c.age_group, st]
              .join(" ")
              .toLowerCase();
            if (!hay.includes(q)) return false;
          }}
          return true;
        }});

        if (!filtered.length) {{
          sectionsEl.innerHTML = "";
          emptyEl.hidden = false;
          emptyMsg.textContent =
            activeFilter === "today" && !q
              ? "오늘(" + updatedDate + ") 새로 등록된 수업이 없습니다. '모든 연령' 탭에서 신청 가능·예정 수업을 확인해 보세요."
              : "조건에 맞는 수업이 없습니다.";
          return;
        }}

        emptyEl.hidden = true;
        const openItems = filtered.filter((c) => c.apply_status !== "접수예정");
        const upcomingItems = filtered
          .filter((c) => c.apply_status === "접수예정")
          .sort((a, b) => (a.apply_start_date || "9999-99-99").localeCompare(b.apply_start_date || "9999-99-99"));

        const blocks = [];
        if (openItems.length) {{
          blocks.push(
            '<section class="section-block">' +
              '<div class="section-head">' +
                '<h2>🟢 현재 신청 중 (' + openItems.length + '건)</h2>' +
                '<span class="section-sub">지금 바로 접수 가능한 수업</span>' +
              '</div>' +
              '<div class="grid">' + openItems.map(renderCard).join("") + '</div>' +
            '</section>'
          );
        }}
        if (upcomingItems.length) {{
          blocks.push(
            '<section class="section-block">' +
              '<div class="section-head">' +
                '<h2>📅 신청 예정 · 접수 전 (' + upcomingItems.length + '건)</h2>' +
                '<span class="section-sub">접수 시작일 빠른 순 정렬</span>' +
              '</div>' +
              '<div class="grid">' + upcomingItems.map(renderCard).join("") + '</div>' +
            '</section>'
          );
        }}
        sectionsEl.innerHTML = blocks.join("");
      }}

      statusTabs.forEach((btn) => {{
        btn.addEventListener("click", () => {{
          activeStatus = btn.dataset.status || "all";
          statusTabs.forEach((t) => t.classList.toggle("active", t === btn));
          render();
        }});
      }});

      tabs.forEach((btn) => {{
        btn.addEventListener("click", () => {{
          activeFilter = btn.dataset.filter || "all";
          tabs.forEach((t) => t.classList.toggle("active", t === btn));
          render();
        }});
      }});

      searchInput.addEventListener("input", (e) => {{
        searchQuery = e.target.value || "";
        render();
      }});

      document.getElementById("resetBtn").addEventListener("click", () => {{
        activeStatus = "all";
        activeFilter = "all";
        searchQuery = "";
        searchInput.value = "";
        statusTabs.forEach((t) => t.classList.toggle("active", t.dataset.status === "all"));
        tabs.forEach((t) => t.classList.toggle("active", t.dataset.filter === "all"));
        render();
      }});

      const shareBtn = document.getElementById("shareBtn");
      shareBtn.addEventListener("click", async () => {{
        const url = window.location.href;
        try {{
          if (navigator.share) {{
            await navigator.share({{
              title: "성남시 공공 교육·체험 브리핑",
              text: "6~8세 · 11~13세 성남시 공공 교육·체험 수업 모음",
              url: url,
            }});
            return;
          }}
        }} catch (_) {{}}
        try {{
          await navigator.clipboard.writeText(url);
          const orig = shareBtn.textContent;
          shareBtn.textContent = "✅ 링크 복사됨!";
          setTimeout(() => {{ shareBtn.textContent = orig; }}, 1800);
        }} catch (_) {{
          window.prompt("아래 링크를 복사해서 공유하세요:", url);
        }}
      }});

      render();
    }})();
  </script>
</body>
</html>
"""


def _render_go_redirect_html() -> str:
    """카카오톡 '신청 바로가기' 버튼의 도메인 제한을 우회해 허용된 성남시 공공기관 페이지로 안전하게 이동하는 정적 리다이렉트 페이지(docs/go.html)를 생성합니다."""
    allowed_json = json.dumps(list(ALLOWED_REDIRECT_DOMAIN_SUFFIXES), ensure_ascii=False)
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>신청 페이지로 이동 중...</title>
  <style>
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #f6f8fc;
      color: #0f172a;
      font-family: "Pretendard", "Apple SD Gothic Neo", "Noto Sans KR", -apple-system, sans-serif;
      padding: 20px;
    }}
    .box {{
      max-width: 440px;
      width: 100%;
      background: #fff;
      border: 1px solid #e2e8f0;
      border-radius: 16px;
      padding: 24px;
      text-align: center;
      box-shadow: 0 6px 20px rgba(15, 23, 42, 0.06);
    }}
    h1 {{ margin: 0 0 10px; font-size: 1.1rem; }}
    p {{ margin: 0 0 18px; font-size: 0.9rem; color: #475569; word-break: break-all; }}
    a.btn {{
      display: inline-block;
      padding: 11px 18px;
      border-radius: 10px;
      background: #2563eb;
      color: #fff;
      text-decoration: none;
      font-weight: 700;
      font-size: 0.92rem;
    }}
  </style>
</head>
<body>
  <div class="box">
    <h1 id="title">신청 페이지로 이동 중입니다...</h1>
    <p id="desc">잠시만 기다려 주세요.</p>
    <a id="btn" class="btn" href="./index.html">신청 페이지 바로가기</a>
  </div>
  <script>
    (function () {{
      const allowed = {allowed_json};
      const params = new URLSearchParams(window.location.search);
      const raw = (params.get("u") || "").trim();
      const btn = document.getElementById("btn");
      const title = document.getElementById("title");
      const desc = document.getElementById("desc");

      function isAllowed(urlStr) {{
        try {{
          const u = new URL(urlStr);
          if (u.protocol !== "https:" && u.protocol !== "http:") return false;
          const host = u.hostname.toLowerCase();
          return allowed.some((suffix) => host === suffix || host.endsWith("." + suffix));
        }} catch (_) {{
          return false;
        }}
      }}

      if (raw && isAllowed(raw)) {{
        btn.href = raw;
        desc.textContent = raw;
        window.location.replace(raw);
      }} else {{
        title.textContent = "성남시 공공 교육 브리핑으로 이동합니다";
        desc.textContent = "유효한 신청 링크가 없어 전체 브리핑 목록으로 이동합니다.";
        btn.href = "./index.html";
        btn.textContent = "브리핑 목록 보기";
        window.location.replace("./index.html");
      }}
    }})();
  </script>
</body>
</html>
"""


def _build_kakao_button_url(course_url: str, web_url: str) -> str:
    """카카오톡 '신청 바로가기' 버튼이 GitHub Pages(go.html) 1개 도메인 등록만으로 모든 공공기관으로 이동하도록 URL을 생성합니다."""
    clean_course = _normalize_course_url(course_url)
    base_web = (web_url or DEFAULT_WEB_BRIEFING_URL).rstrip("/")
    if not clean_course.startswith(("http://", "https://")):
        return f"{base_web}/"
    if clean_course.startswith(base_web):
        return clean_course
    encoded = urllib.parse.quote(clean_course, safe="")
    return f"{base_web}/go.html?u={encoded}"


def update_web_briefing(
    new_courses: list[dict],
    now_kst: datetime,
) -> dict:
    """오늘 신규 강좌와 기존 신청 가능 강좌를 합쳐 docs/courses.json, docs/index.html, docs/go.html을 갱신합니다."""
    today = now_kst.date()
    today_str = today.strftime("%Y-%m-%d")
    updated_at_str = now_kst.strftime("%Y-%m-%d %H:%M KST")

    existing_raw = load_web_archive()
    # 기존 아카이브 항목도 상세페이지 기준으로 기간 만료·개강 경과·정원 마감·실제 대상(연령) 재검증
    existing = filter_expired_courses(existing_raw, today) if existing_raw else []
    merged: list[dict] = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    seen_fps: set[str] = set()

    def _add_course(raw_c: dict, *, is_new_today: bool) -> None:
        title = _normalize_ws(str(raw_c.get("title", "")))
        if not title:
            return
        if any(ex in title for ex in NON_CLASS_EXCLUDE_KEYWORDS):
            return
        url = _normalize_course_url(str(raw_c.get("url", "")))
        if not url.startswith(("http://", "https://")):
            url = BAEUMSOOP_LIST_URL
        if not _is_valid_post_url(url):
            return
        grp = _normalize_age_group(
            str(raw_c.get("age_group", "")), str(raw_c.get("target", ""))
        )
        cid = _normalize_ws(str(raw_c.get("id", ""))) or _make_course_id(
            title, str(raw_c.get("institution", "")), url
        )
        fp = _title_fingerprint(title)
        inst_clean = _normalize_ws(str(raw_c.get("institution", "")))
        probe = {"title": title, "institution": inst_clean, "url": url}
        if (
            cid in seen_ids
            or (url != BAEUMSOOP_LIST_URL and url in seen_urls)
            or (fp and fp in seen_fps)
            or any(_is_similar_course(probe, prev) for prev in merged)
        ):
            return

        period = _normalize_ws(re.sub(r"관심항목.*$", "", str(raw_c.get("period", ""))))
        summary = _normalize_ws(str(raw_c.get("summary", "")))
        if summary and _title_fingerprint(summary) == fp:
            summary = ""

        # 기존 아카이브 항목은 기간 만료·노후(45일 초과) 여부 재검증
        first_seen = _normalize_ws(str(raw_c.get("first_seen", ""))) or today_str
        if not is_new_today:
            period_for_check = "" if period.startswith("공고 ") else period
            combined = " | ".join(p for p in (title, period_for_check, summary) if p)
            expired, _ = _is_course_text_expired(combined, today)
            if expired:
                return
            try:
                seen_dt = date.fromisoformat(first_seen)
                if (today - seen_dt).days > MAX_WEB_ARCHIVE_DAYS:
                    return
            except ValueError:
                first_seen = today_str

        seen_ids.add(cid)
        if url != BAEUMSOOP_LIST_URL:
            seen_urls.add(url)
        if fp:
            seen_fps.add(fp)

        apply_status, apply_start_iso = _determine_apply_status(
            period,
            today,
            detail_start_iso=_normalize_ws(str(raw_c.get("apply_start_date", ""))),
        )
        display_title = _format_display_title(title, grp)
        target_clean = _normalize_ws(str(raw_c.get("target", "")))
        if grp == "전체" and (
            not target_clean
            or re.fullmatch(r"(?:전체|기타\s*\(?전체\)?)", target_clean)
            or target_clean.endswith("수준")
        ):
            target_clean = "전체연령"

        merged.append(
            {
                "id": cid,
                "age_group": grp,
                "apply_status": apply_status,
                "apply_start_date": apply_start_iso,
                "title": display_title,
                "institution": inst_clean,
                "target": target_clean,
                "period": period or "홈페이지 확인",
                "summary": summary,
                "url": url,
                "first_seen": today_str if is_new_today else first_seen,
                "is_new_today": is_new_today or first_seen == today_str,
            }
        )

    for c in new_courses:
        _add_course(c, is_new_today=True)
    for c in existing:
        _add_course(c, is_new_today=False)

    track_order = {"6~8세": 0, "11~13세": 1, "전체": 2}
    # 현재 신청중 우선 → 오늘 신규 우선 → 최신 수집일(예정은 접수 시작일 빠른 순) → 6~8세 → 11~13세 → 전체 순 정렬
    merged.sort(key=lambda c: track_order.get(c["age_group"], 3))
    merged.sort(key=lambda c: c["first_seen"], reverse=True)
    merged.sort(key=lambda c: 0 if c["is_new_today"] else 1)
    merged.sort(key=lambda c: 0 if c["apply_status"] != "접수예정" else 1)
    merged = merged[:MAX_WEB_COURSES]

    count_open = sum(1 for c in merged if c["apply_status"] != "접수예정")
    count_upcoming = sum(1 for c in merged if c["apply_status"] == "접수예정")
    count_6 = sum(1 for c in merged if c["age_group"] == "6~8세")
    count_11 = sum(1 for c in merged if c["age_group"] == "11~13세")
    count_all = sum(1 for c in merged if c["age_group"] == "전체")
    today_new_count = sum(1 for c in merged if c["is_new_today"])

    payload = {
        "updated_at": updated_at_str,
        "updated_date": today_str,
        "web_url": get_web_briefing_url(),
        "total_count": len(merged),
        "today_new_count": today_new_count,
        "count_open": count_open,
        "count_upcoming": count_upcoming,
        "count_6_8": count_6,
        "count_11_13": count_11,
        "count_all": count_all,
        "courses": merged,
    }

    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    (DOCS_DIR / ".nojekyll").write_text("", encoding="utf-8")
    WEB_DATA_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    WEB_HTML_PATH.write_text(_render_web_briefing_html(payload), encoding="utf-8")
    WEB_GO_PATH.write_text(_render_go_redirect_html(), encoding="utf-8")
    print(
        f"[웹페이지] docs/index.html 갱신 완료 "
        f"(전체 {len(merged)}건: 신청중 {count_open}건 · 신청예정 {count_upcoming}건 / 오늘 신규 {today_new_count}건 | "
        f"6~8세 {count_6}건 · 11~13세 {count_11}건 · 전체 {count_all}건)"
    )
    return payload


def _truncate_text(text: str, max_len: int) -> str:
    """지정된 길이를 초과하면 말줄임표(…)로 깔끔하게 자릅니다."""
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len == 1:
        return "…"
    return text[: max_len - 1].rstrip() + "…"


def format_briefing_messages(
    courses: list[dict],
    today_str: str,
    *,
    refresh_token_rotated: bool = False,
    web_summary: dict | None = None,
) -> list[dict]:
    """오늘의 브리핑 요약과 웹페이지 링크를 담은 단일 카카오톡 메시지를 생성합니다.

    카카오톡 기본 텍스트 템플릿 200자 제한 내에서 웹페이지 링크가 잘리지 않도록
    본문 길이를 자동 조절하며, 항상 1개의 메시지만 반환합니다.
    """
    web_url = get_web_briefing_url()
    footer = f"🌐 전체 보기\n{web_url}"
    if refresh_token_rotated:
        footer += "\n⚠️ 카카오 토큰 갱신 필요"

    max_body_len = KAKAO_TEXT_MAX_LEN - len(footer) - 1  # 본문과 푸터 사이 개행 1자

    if not courses:
        body_lines = [
            f"📚 성남시 교육 브리핑 ({today_str})",
            "오늘 새로 등록된 추천 수업은 없습니다.",
        ]
        if isinstance(web_summary, dict):
            w_total = int(web_summary.get("total_count") or 0)
            w_open = int(web_summary.get("count_open") or 0)
            w_up = int(web_summary.get("count_upcoming") or 0)
            if w_total > 0:
                if w_open > 0 and w_up > 0:
                    body_lines.append(
                        f"현재 웹에 총 {w_total}건 (신청중 {w_open} · 예정 {w_up}) 안내 중"
                    )
                elif w_open > 0:
                    body_lines.append(f"현재 웹에 신청중 {w_open}건 안내 중")
                elif w_up > 0:
                    body_lines.append(f"현재 웹에 신청예정 {w_up}건 안내 중")
        body = "\n".join(body_lines)
        if len(body) > max_body_len:
            body = _truncate_text(body, max_body_len)
        return [
            {
                "text": f"{body}\n{footer}",
                "url": web_url,
                "button_title": "웹 브리핑 보기",
            }
        ]

    try:
        today_dt = date.fromisoformat(today_str)
    except ValueError:
        today_dt = datetime.now(KST).date()

    track_order = {"6~8세": 0, "11~13세": 1, "전체": 2}
    enriched: list[tuple[str, str, str, dict]] = []
    for c in courses:
        grp = _normalize_age_group(str(c.get("age_group", "")), str(c.get("target", "")))
        st = str(c.get("apply_status", ""))
        start_iso = str(c.get("apply_start_date", ""))
        if st not in ("접수중", "접수예정"):
            st, start_iso = _determine_apply_status(
                str(c.get("period", "")), today_dt, detail_start_iso=start_iso
            )
        enriched.append((st, start_iso, grp, c))

    # 신청중 우선 → 신청예정(접수 시작일 빠른 순) → 6~8세 → 11~13세 → 전체 순 정렬
    enriched.sort(
        key=lambda row: (
            0 if row[0] != "접수예정" else 1,
            row[1] if row[0] == "접수예정" and row[1] else "9999-99-99",
            track_order.get(row[2], 3),
        )
    )

    total = len(enriched)
    cnt_open = sum(1 for row in enriched if row[0] != "접수예정")
    cnt_upcoming = total - cnt_open
    cnt_6 = sum(1 for row in enriched if row[2] == "6~8세")
    cnt_11 = sum(1 for row in enriched if row[2] == "11~13세")
    cnt_all = sum(1 for row in enriched if row[2] == "전체")

    if cnt_open > 0 and cnt_upcoming > 0:
        status_part = f"신청중 {cnt_open} · 예정 {cnt_upcoming}"
    elif cnt_open > 0:
        status_part = f"신청중 {cnt_open}"
    else:
        status_part = f"신청예정 {cnt_upcoming}"

    summary_line = f"신규 {total}건 ({status_part})"
    if isinstance(web_summary, dict):
        w_total = int(web_summary.get("total_count") or 0)
        if w_total > total:
            summary_line += f" | 웹 총 {w_total}건"

    age_parts: list[str] = []
    if cnt_6:
        age_parts.append(f"6~8세 {cnt_6}")
    if cnt_11:
        age_parts.append(f"11~13세 {cnt_11}")
    if cnt_all:
        age_parts.append(f"전체 {cnt_all}")

    body_lines = [
        f"📚 성남시 교육 브리핑 ({today_str})",
        summary_line,
    ]
    if age_parts:
        body_lines.append("대상: " + " · ".join(age_parts))

    header_body = "\n".join(body_lines)
    remaining = max_body_len - len(header_body)

    # 남은 글자 수 안에서 대표 강좌 최대 2건 미리보기 추가
    titles = [
        _format_display_title(str(row[3].get("title", "강좌명 미상")), row[2])
        for row in enriched
    ]
    preview_lines: list[str] = []
    if total == 1 and remaining >= 10:
        preview_lines.append("• " + _truncate_text(titles[0], remaining - 3))
    elif total >= 2 and remaining >= 28:
        # 2줄 표시 가능 여부 확인 (한쪽 제목이 짧으면 남은 여백을 다른 줄에 할당)
        extra = f" 외 {total - 2}건" if total > 2 else ""
        avail_two = remaining - 2  # 각 줄 앞 개행 2자
        need1 = len(titles[0]) + 2
        need2 = len(titles[1]) + 2 + len(extra)
        if need1 + need2 <= avail_two:
            first_max, second_max = need1, need2
        elif need2 <= avail_two // 2:
            second_max = need2
            first_max = avail_two - second_max
        elif need1 <= avail_two // 2:
            first_max = need1
            second_max = avail_two - first_max
        else:
            first_max = avail_two // 2
            second_max = avail_two - first_max

        if first_max >= min(need1, 10) and second_max >= min(need2, 10 + len(extra)):
            line1 = "• " + _truncate_text(titles[0], first_max - 2)
            line2 = "• " + _truncate_text(titles[1], second_max - 2 - len(extra)) + extra
            preview_lines.extend([line1, line2])
        else:
            extra1 = f" 외 {total - 1}건"
            if remaining >= 10 + len(extra1):
                preview_lines.append(
                    "• " + _truncate_text(titles[0], remaining - 3 - len(extra1)) + extra1
                )
    elif total >= 2:
        extra1 = f" 외 {total - 1}건"
        if remaining >= 10 + len(extra1):
            preview_lines.append(
                "• " + _truncate_text(titles[0], remaining - 3 - len(extra1)) + extra1
            )

    body = "\n".join(body_lines + preview_lines)
    if len(body) > max_body_len:
        body = _truncate_text(body, max_body_len)

    return [
        {
            "text": f"{body}\n{footer}",
            "url": web_url,
            "button_title": "웹 브리핑 보기",
        }
    ]


def refresh_kakao_access_token(
    rest_api_key: str,
    refresh_token: str,
    client_secret: str = "",
) -> tuple[str, str | None]:
    """카카오 Refresh Token으로 새 Access Token을 발급받습니다."""
    form = {
        "grant_type": "refresh_token",
        "client_id": rest_api_key,
        "refresh_token": refresh_token,
    }
    if client_secret:
        form["client_secret"] = client_secret

    data = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(KAKAO_TOKEN_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded;charset=utf-8")

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"카카오 토큰 갱신 실패 HTTP {err.code}: {detail}") from err

    access_token = result.get("access_token")
    if not access_token:
        raise RuntimeError(f"카카오 토큰 갱신 응답에 access_token이 없습니다: {result}")

    new_refresh_token = result.get("refresh_token")
    if new_refresh_token:
        print(
            "[중요] 카카오가 새 REFRESH_TOKEN을 발급했습니다(만료 1개월 미만). "
            "GitHub Secrets의 KAKAO_REFRESH_TOKEN을 갱신해 주세요."
        )
    else:
        print("[카카오] Access Token 자동 갱신 완료 (기존 Refresh Token 유지)")

    return access_token, new_refresh_token


def _build_kakao_template_object(
    text: str,
    *,
    link_url: str = BAEUMSOOP_LIST_URL,
    button_title: str = "배움숲 바로가기",
) -> dict:
    if len(text) > 200:
        text = text[:199] + "…"
    return {
        "object_type": "text",
        "text": text,
        "link": {
            "web_url": link_url,
            "mobile_web_url": link_url,
        },
        "button_title": button_title,
    }


def send_kakao_memo(
    access_token: str,
    text: str,
    *,
    link_url: str = BAEUMSOOP_LIST_URL,
    button_title: str = "배움숲 바로가기",
) -> None:
    """카카오톡 '나와의 채팅'으로 텍스트 메시지를 전송합니다."""
    template_object = _build_kakao_template_object(
        text, link_url=link_url, button_title=button_title
    )
    data = urllib.parse.urlencode(
        {"template_object": json.dumps(template_object, ensure_ascii=False)}
    ).encode("utf-8")

    req = urllib.request.Request(KAKAO_MEMO_SEND_URL, data=data, method="POST")
    req.add_header("Authorization", f"Bearer {access_token}")
    req.add_header("Content-Type", "application/x-www-form-urlencoded;charset=utf-8")

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode("utf-8")
            print(f"[카카오-나에게] 전송 성공: {body}")
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"카카오 나에게 전송 실패 HTTP {err.code}: {detail}") from err


def list_kakao_friends(access_token: str) -> list[dict]:
    """메시지 전송 가능한 카카오톡 친구 목록(팀 멤버·동의 완료 친구)을 조회합니다."""
    url = f"{KAKAO_FRIENDS_LIST_URL}?limit=100"
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {access_token}")

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"카카오 친구 목록 조회 실패 HTTP {err.code}: {detail} "
            "(동의항목 'friends' 활성화 및 scope=talk_message,friends 토큰 재발급 필요)"
        ) from err

    return result.get("elements") or []


def resolve_friend_uuids(access_token: str) -> list[str]:
    """환경변수(KAKAO_FRIEND_UUIDS / KAKAO_FRIEND_NAMES) 또는 동의된 친구 전체 UUID를 반환합니다."""
    raw_uuids = os.getenv("KAKAO_FRIEND_UUIDS", "").strip()
    if raw_uuids:
        return [u.strip() for u in raw_uuids.split(",") if u.strip()]

    friends = list_kakao_friends(access_token)
    allowed = [f for f in friends if f.get("uuid") and f.get("allowed_msg", True) is not False]

    raw_names = os.getenv("KAKAO_FRIEND_NAMES", "").strip()
    if raw_names:
        wanted = [n.strip() for n in raw_names.split(",") if n.strip()]
        matched = [
            f
            for f in allowed
            if any(w in str(f.get("profile_nickname", "")) for w in wanted)
        ]
        if not matched:
            raise RuntimeError(
                f"KAKAO_FRIEND_NAMES와 일치하는 친구를 찾지 못했습니다. "
                f"(조회된 허용 친구: {len(allowed)}명)"
            )
        print(f"[카카오-친구] 지정된 수신 대상 {len(matched)}명 선택 완료")
        return [str(f["uuid"]) for f in matched]

    if not allowed:
        raise RuntimeError(
            "전송 가능한 카카오톡 친구가 0명입니다. "
            "받는 친구를 카카오 디벨로퍼스 '팀 관리'에 초대하고, "
            "친구 계정으로 카카오 로그인 동의(friends, talk_message)를 완료해 주세요."
        )

    print(f"[카카오-친구] 수신 대상 {len(allowed)}명 자동 선택 완료")
    return [str(f["uuid"]) for f in allowed]


def send_kakao_friends_message(
    access_token: str,
    receiver_uuids: list[str],
    text: str,
    *,
    link_url: str = BAEUMSOOP_LIST_URL,
    button_title: str = "배움숲 바로가기",
) -> None:
    """카카오톡 친구(최대 5명씩 분할)에게 텍스트 메시지를 전송합니다."""
    template_object = _build_kakao_template_object(
        text, link_url=link_url, button_title=button_title
    )

    for start in range(0, len(receiver_uuids), 5):
        batch = receiver_uuids[start : start + 5]
        data = urllib.parse.urlencode(
            {
                "receiver_uuids": json.dumps(batch, ensure_ascii=False),
                "template_object": json.dumps(template_object, ensure_ascii=False),
            }
        ).encode("utf-8")

        req = urllib.request.Request(KAKAO_FRIENDS_SEND_URL, data=data, method="POST")
        req.add_header("Authorization", f"Bearer {access_token}")
        req.add_header("Content-Type", "application/x-www-form-urlencoded;charset=utf-8")

        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw_body = resp.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw_body)
                    ok_cnt = len(parsed.get("successful_receiver_uuids") or [])
                    fail_cnt = len(parsed.get("failure_info") or [])
                    print(f"[카카오-친구] 전송 완료 (요청 {len(batch)}명 | 성공 {ok_cnt}명 / 실패 {fail_cnt}명)")
                except ValueError:
                    print(f"[카카오-친구] 전송 성공({len(batch)}명)")
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"카카오 친구 전송 실패 HTTP {err.code}: {detail}") from err


def dispatch_kakao_message(
    access_token: str,
    send_mode: str,
    friend_uuids: list[str],
    text: str,
    *,
    link_url: str = BAEUMSOOP_LIST_URL,
    button_title: str = "배움숲 바로가기",
) -> None:
    """send_mode('me' | 'friends' | 'both')에 따라 나에게/친구에게 메시지를 전송합니다."""
    if send_mode in ("me", "both"):
        send_kakao_memo(
            access_token, text, link_url=link_url, button_title=button_title
        )
    if send_mode in ("friends", "both"):
        send_kakao_friends_message(
            access_token,
            friend_uuids,
            text,
            link_url=link_url,
            button_title=button_title,
        )


def resolve_kakao_token() -> tuple[str, bool]:
    """환경변수에서 카카오 토큰을 준비합니다(Refresh Token 우선 갱신)."""
    rest_api_key = os.getenv("KAKAO_REST_API_KEY", "").strip()
    refresh_token = os.getenv("KAKAO_REFRESH_TOKEN", "").strip()
    access_token = os.getenv("KAKAO_ACCESS_TOKEN", "").strip()
    client_secret = os.getenv("KAKAO_CLIENT_SECRET", "").strip()

    if rest_api_key and refresh_token:
        try:
            new_access, new_refresh = refresh_kakao_access_token(
                rest_api_key, refresh_token, client_secret
            )
            return new_access, bool(new_refresh)
        except Exception as exc:
            print(f"[경고] 토큰 자동 갱신 실패({exc}) — 기존 KAKAO_ACCESS_TOKEN으로 시도합니다.")
            if access_token:
                return access_token, False
            raise

    if access_token:
        print("[안내] KAKAO_REFRESH_TOKEN 미설정 — 기존 KAKAO_ACCESS_TOKEN을 사용합니다.")
        return access_token, False

    raise RuntimeError(
        "카카오 인증 정보가 없습니다. KAKAO_REST_API_KEY + KAKAO_REFRESH_TOKEN "
        "또는 KAKAO_ACCESS_TOKEN 환경변수를 설정해 주세요."
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="성남시 만 6세 이상 공공 교육 브리핑 에이전트"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="카카오톡 발송과 seen_posts.json 저장 없이 수집·요약 결과만 콘솔에 출력",
    )
    parser.add_argument(
        "--no-save",
        action="store_true",
        help="카카오톡은 발송하되 seen_posts.json은 수정하지 않음 (반복 테스트용)",
    )
    parser.add_argument(
        "--send-empty",
        action="store_true",
        help="신규 강좌가 없어도 '신규 강좌 없음' 안내 메시지 발송",
    )
    parser.add_argument(
        "--test-kakao",
        action="store_true",
        help="수집/Gemini 없이 카카오 토큰 갱신 및 테스트 메시지 발송만 검증",
    )
    parser.add_argument(
        "--no-gemini",
        action="store_true",
        help="Gemini API를 호출하지 않고 규칙·키워드 기반으로만 필터링",
    )
    parser.add_argument(
        "--age",
        choices=("all", "6", "11"),
        default="all",
        help="검색할 연령 트랙 선택 (all: 6~8세 + 11~13세, 6: 6~8세만, 11: 11~13세만)",
    )
    parser.add_argument(
        "--to",
        choices=("me", "friends", "both"),
        default=None,
        help="카카오톡 발송 대상 (me: 나에게, friends: 친구에게, both: 나+친구 모두 / 미지정 시 KAKAO_SEND_MODE 환경변수 사용)",
    )
    parser.add_argument(
        "--ignore-seen",
        action="store_true",
        help="seen_posts.json 중복 기록을 무시하고 현재 모집 중인 수업을 다시 전송 (테스트용)",
    )
    parser.add_argument(
        "--list-friends",
        action="store_true",
        help="현재 토큰으로 메시지 전송 가능한 카카오톡 친구 목록과 UUID 출력",
    )
    parser.add_argument(
        "--build-web",
        action="store_true",
        help="--dry-run과 함께 실행해도 공유용 웹페이지(docs/index.html, docs/courses.json)를 갱신",
    )
    parser.add_argument(
        "--web-search",
        action="store_true",
        help="Gemini Google Search Grounding(2차 웹 검색 보완) 활성화 (무료 등급에서는 한도 0일 수 있음)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    now_kst = datetime.now(KST)
    today_str = now_kst.strftime("%Y-%m-%d")
    send_mode = (args.to or os.getenv("KAKAO_SEND_MODE", "both")).strip().lower()
    if send_mode not in ("me", "friends", "both"):
        send_mode = "both"

    target_tracks = (
        ("6~8세", "전체")
        if args.age == "6"
        else (("11~13세", "전체") if args.age == "11" else ("6~8세", "11~13세", "전체"))
    )
    print(
        f"=== 성남시 교육 브리핑 에이전트 시작 ({now_kst.strftime('%Y-%m-%d %H:%M KST')} | 트랙: {', '.join(target_tracks)} | 대상: {send_mode}) ==="
    )

    if args.list_friends:
        access_token, _ = resolve_kakao_token()
        try:
            scope_req = urllib.request.Request(
                "https://kapi.kakao.com/v2/user/scopes", method="GET"
            )
            scope_req.add_header("Authorization", f"Bearer {access_token}")
            with urllib.request.urlopen(scope_req, timeout=15) as resp:
                scope_data = json.loads(resp.read().decode("utf-8"))
            scopes_summary = ", ".join(
                f"{s.get('id')}={'동의' if s.get('agreed') else '미동의'}"
                for s in (scope_data.get("scopes") or [])
                if s.get("id") in ("profile_nickname", "friends", "talk_message")
            )
            print(f"[카카오-내 권한] {scopes_summary or scope_data}")
        except Exception as exc:
            print(f"[참고] 권한 조회 실패: {exc}")

        friends = list_kakao_friends(access_token)
        print(f"[카카오-친구] 조회된 친구 총 {len(friends)}명:")
        for idx, f in enumerate(friends, start=1):
            print(
                f"  {idx}. 닉네임={f.get('profile_nickname')} | "
                f"uuid={f.get('uuid')} | 메시지허용={f.get('allowed_msg', True)}"
            )
        if not friends:
            print(
                "  (조회된 친구가 없습니다. 친구를 카카오 디벨로퍼스 팀 멤버로 추가하고, "
                "친구 계정으로 로그인 동의(friends, talk_message)를 완료해 주세요.)"
            )
        return 0

    if args.test_kakao:
        access_token, rotated = resolve_kakao_token()
        friend_uuids = (
            resolve_friend_uuids(access_token)
            if send_mode in ("friends", "both")
            else []
        )
        test_msg = (
            f"✅ 성남시 교육 브리핑 연동 테스트 성공 ({today_str})\n"
            f"발송 대상({send_mode}) 및 토큰 자동 갱신이 정상 동작합니다."
        )
        dispatch_kakao_message(access_token, send_mode, friend_uuids, test_msg)
        if rotated:
            print("[참고] 새 Refresh Token이 발급되었습니다.")
        return 0

    gemini_api_key = "" if args.no_gemini else os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    if not gemini_api_key:
        print("[안내] Gemini API 미사용 모드 — 규칙·키워드 기반 필터링으로 동작합니다.")

    seen_list = load_seen_posts()
    seen_set = set() if args.ignore_seen else set(seen_list)
    if args.ignore_seen:
        print(f"[기록] --ignore-seen 적용 (기존 기록 {len(seen_list)}건 무시하고 전체 조회)")
    else:
        print(f"[기록] 기존 안내 완료 강좌 수: {len(seen_set)}건")

    # 1. 배움숲 및 성남시 공공기관(생태원·박물관·청소년재단·문화예술·도서관 전체) 병렬 수집
    baeumsoop_items, _ = scrape_baeumsoop(max_pages=2)
    public_items = scrape_public_sites()
    all_raw = baeumsoop_items + public_items

    unseen_raw = [item for item in all_raw if item["id"] not in seen_set]
    print(f"[필터] 중복 제외 후 신규 후보: {len(unseen_raw)}건")

    # 2. Gemini 필터링·요약 + 부족한 연령 트랙은 Gemini 웹 검색 보완 (1차/2차 예외 분리)
    today_date = now_kst.date()
    selected_courses: list[dict] = []
    if gemini_api_key:
        if unseen_raw:
            try:
                selected_courses = filter_and_summarize_with_gemini(
                    unseen_raw, gemini_api_key, gemini_model, today_str, target_tracks
                )
            except Exception as exc:
                print(f"[경고] Gemini 1차 필터링 실패({exc}) — 규칙·키워드 기반 필터로 자동 전환합니다.")
                selected_courses = filter_and_summarize_rule_based(
                    unseen_raw, target_tracks, today=today_date
                )

        # 각 연령 트랙별로 직접 수집 결과가 2건 미만이면 옵션 활성화 시 웹 검색으로 보완 (실패해도 1차 결과 유지)
        enable_web_search = (
            args.web_search
            or os.getenv("ENABLE_GEMINI_WEB_SEARCH", "false").strip().lower() == "true"
        )
        missing_tracks = tuple(
            t
            for t in target_tracks
            if t in ("6~8세", "11~13세")
            and sum(
                1
                for c in selected_courses
                if _normalize_age_group(str(c.get("age_group", "")), str(c.get("target", "")))
                == t
            )
            < 2
        )
        if missing_tracks and enable_web_search:
            try:
                grounding_courses = discover_via_gemini_search(
                    gemini_api_key, gemini_model, today_str, seen_set, missing_tracks
                )
                selected_courses.extend(grounding_courses)
            except Exception as exc:
                print(f"[경고] Gemini 웹 검색 보완 실패({exc}) — 1차 선별 결과를 유지합니다.")
        elif missing_tracks:
            print(
                "[안내] Gemini 2차 웹 검색(Grounding)은 비활성화 상태입니다 "
                "(활성화: ENABLE_GEMINI_WEB_SEARCH=true 또는 --web-search)."
            )
    else:
        selected_courses = filter_and_summarize_rule_based(
            unseen_raw, target_tracks, today=today_date
        )

    # 최종 중복 방어(ID + URL + 유사 제목)·열람실/관람 제외·연령 트랙 정규화
    final_courses: list[dict] = []
    added_ids: set[str] = set()
    added_urls: set[str] = set()
    added_fps: set[str] = set()
    for course in selected_courses:
        title = _normalize_ws(str(course.get("title", "")))
        if not title:
            continue
        if any(ex in title for ex in NON_CLASS_EXCLUDE_KEYWORDS):
            continue
        raw_url = _normalize_course_url(str(course.get("url", "")))
        if raw_url and not _is_valid_post_url(raw_url):
            continue
        grp = _normalize_age_group(
            str(course.get("age_group", "")), str(course.get("target", ""))
        )
        if grp not in target_tracks:
            continue
        cid = _normalize_ws(str(course.get("id", ""))) or _make_course_id(
            title,
            str(course.get("institution", "")),
            raw_url,
        )
        fp = _title_fingerprint(title)
        probe = {
            "title": title,
            "institution": str(course.get("institution", "")),
            "url": raw_url,
        }
        if (
            cid in seen_set
            or cid in added_ids
            or (raw_url and raw_url != BAEUMSOOP_LIST_URL and raw_url in added_urls)
            or (fp and fp in added_fps)
            or any(_is_similar_course(probe, prev) for prev in final_courses)
        ):
            continue
        added_ids.add(cid)
        if raw_url:
            added_urls.add(raw_url)
        if fp:
            added_fps.add(fp)
        course["id"] = cid
        course["age_group"] = grp
        course["title"] = _format_display_title(title, grp)
        course["url"] = raw_url if raw_url.startswith(("http://", "https://")) else BAEUMSOOP_LIST_URL
        final_courses.append(course)

    # 신청기간이 지났거나 마감된 항목 제외 (텍스트 + 상세페이지 검증)
    final_courses = filter_expired_courses(final_courses, today_date)
    # 상세페이지 대상 교정으로 '전체'로 변경된 항목 제목에도 '[전체연령]' 반영
    for c in final_courses:
        c["title"] = _format_display_title(str(c.get("title", "")), str(c.get("age_group", "")))

    cnt_open = sum(1 for c in final_courses if c.get("apply_status") != "접수예정")
    cnt_upcoming = sum(1 for c in final_courses if c.get("apply_status") == "접수예정")
    cnt_6 = sum(1 for c in final_courses if c["age_group"] == "6~8세")
    cnt_11 = sum(1 for c in final_courses if c["age_group"] == "11~13세")
    cnt_all = sum(1 for c in final_courses if c["age_group"] == "전체")
    print(
        f"[요약] 최종 선별 신규 수업: 총 {len(final_courses)}건 "
        f"(신청중 {cnt_open}건 · 신청예정 {cnt_upcoming}건 | 6~8세: {cnt_6}건 / 11~13세: {cnt_11}건 / 전체: {cnt_all}건)"
    )

    # 공유용 웹페이지(docs/index.html, docs/courses.json) 갱신
    web_payload: dict | None = None
    if (not args.dry_run and not args.no_save) or args.build_web:
        web_payload = update_web_briefing(final_courses, now_kst)
    elif WEB_DATA_PATH.exists():
        try:
            loaded = json.loads(WEB_DATA_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                web_payload = loaded
        except Exception:
            web_payload = None

    send_empty = args.send_empty or os.getenv("SEND_EMPTY_BRIEFING", "").lower() == "true"
    if not final_courses and not send_empty:
        print("[완료] 신규 추천 강좌가 없어 카카오톡 발송을 생략합니다.")
        return 0

    # 3. 메시지 포맷팅 및 발송 (웹페이지 링크가 포함된 단일 요약 메시지 1건)
    if args.dry_run:
        messages = format_briefing_messages(
            final_courses, today_str, web_summary=web_payload
        )
        print("\n--- [DRY-RUN] 발송 예정 카카오톡 메시지 ---")
        for i, item in enumerate(messages, start=1):
            txt = item["text"]
            print(
                f"\n[메시지 {i}/{len(messages)} ({len(txt)}자) | 버튼: {item['button_title']} → {item['url']}]\n{txt}"
            )
        print("\n--- [DRY-RUN 종료: 발송 및 seen_posts.json 저장 생략] ---")
        return 0

    access_token, rotated = resolve_kakao_token()
    effective_send_mode = send_mode
    friend_uuids: list[str] = []
    if send_mode in ("friends", "both"):
        try:
            friend_uuids = resolve_friend_uuids(access_token)
        except Exception as exc:
            if send_mode == "both":
                print(f"[경고] 친구 목록 조회 실패({exc}) — '나에게 보내기(me)'만 진행합니다.")
                effective_send_mode = "me"
            else:
                raise
    messages = format_briefing_messages(
        final_courses,
        today_str,
        refresh_token_rotated=rotated,
        web_summary=web_payload,
    )

    for i, item in enumerate(messages, start=1):
        txt = item["text"]
        print(f"[발송] 메시지 {i}/{len(messages)} ({len(txt)}자, 대상={effective_send_mode}) 전송 중...")
        dispatch_kakao_message(
            access_token,
            effective_send_mode,
            friend_uuids,
            txt,
            link_url=item["url"],
            button_title=item["button_title"],
        )
        if i < len(messages):
            time.sleep(0.5)

    # 4. 중복 방지 기록 업데이트
    if final_courses and not args.no_save:
        new_ids = [c["id"] for c in final_courses]
        save_seen_posts(seen_list + new_ids)
        print(f"[저장] seen_posts.json에 {len(new_ids)}건 기록 완료")
    elif args.no_save:
        print("[안내] --no-save 옵션으로 seen_posts.json을 수정하지 않았습니다.")

    print("=== 브리핑 완료 ===")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"[오류] {exc}", file=sys.stderr)
        raise SystemExit(1)
