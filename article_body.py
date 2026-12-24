"""
후보 기사(후보=Y)의 본문 수집.

네이버 뉴스는 봇 접근을 막으므로 원칙은 '언론사 원문 페이지'에서 본문을 읽는 것이다.
  1) 링크가 이미 언론사 직링크면 그 페이지에서 본문 추출
  2) 링크가 네이버(n.news.naver.com)면 원문 링크(a.media_end_head_origin_link)를 찾아 그 언론사 페이지에서 추출
     - requests 로 못 찾으면 Selenium(목록 수집에 이미 쓰는 헤드리스 Chrome)으로 한 번 더 시도
  3) 언론사 페이지 본문을 못 얻으면 마지막 수단으로 네이버 페이지 본문(#dic_area)을 쓰고 '본문출처'에 표시
결과: it["본문"] (최대 BODY_MAX자), it["본문출처"] ('원문'/'네이버'/'없음'), 원문 링크를 찾으면 it["링크"] 도 직링크로 교체.
수집 실패는 조용히 '없음'으로 넘어가며 파이프라인을 멈추지 않는다.
"""
import json
import re
from urllib.parse import urlsplit
import time
import concurrent.futures

import requests
from bs4 import BeautifulSoup

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
           "Accept-Language": "ko-KR,ko;q=0.9"}
BODY_MAX = 20000   # 원문 전체 저장 (비정상적으로 긴 페이지만 자름)
MIN_BODY = 150
BODY_SELECTORS = ["[itemprop=articleBody]", "#dic_area", "#newsct_article", "#articleBody", "#article-view-content-div",
                  "#articletxt", "#article_txt", "#newsEndContents", ".article_body", ".article-body", ".articleBody",
                  ".news_cnt_detail_wrap", ".view_cont", ".art_txt", "#content article", "article"]
JUNK_SEL = ("script,style,noscript,nav,footer,aside,header,form,iframe,figure,figcaption,img,.ad,.advertisement,.reporter_area,.byline,.copyright,.btn_area,"
            ".caption,.img_desc,.photo_desc,.image_caption,.article_photo,.thumb_caption,.photo_caption,em.img_desc,.end_photo_org")
JUNK_LINE = re.compile(r"(무단\s*전재|재배포\s*금지|Copyright|ⓒ|구독하기|기자\s*구독|관련기사|저작권자|\S+@\S+\.\S+)")


# 사진 캡션·이미지 설명 줄(본문 글로 섞여 들어오는 것)
CAP_LINE = re.compile(r"^[\[\(<【]?\s*(사진|이미지|그래픽|자료|도표|표)\s*[=:]|^(사진|이미지)\s*(제공|출처)|^(이미지|사진)\s*(확대|보기)|^기사\s*이미지$|^닫기$")


class Body(str):
    """본문 텍스트. .blocks = [["h"|"p"|"q"|"li", 글], ...] (원문 구조; 못 얻으면 None)"""
    blocks = None


def _txt(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()


def _blocks_from(node) -> list:
    out = []
    for el in node.find_all(["p", "h1", "h2", "h3", "h4", "h5", "blockquote", "li"]):
        if el.name != "blockquote" and el.find_parent("blockquote"):
            continue
        if el.name == "p" and el.find_parent("li"):
            continue
        t = _txt(el)
        if len(t) < 2 or JUNK_LINE.search(t) or CAP_LINE.search(t):
            continue
        if el.name[0] == "h":
            kind = "h"
        elif el.name == "blockquote":
            kind = "q"
        elif el.name == "li":
            kind = "li"
        else:
            strong = el.find(["strong", "b"])
            bold = bool(strong) and re.sub(r"\s+", "", _txt(strong)) == re.sub(r"\s+", "", t)
            kind = "h" if (bold or re.match(r"^[■◆▶●▲◇]", t)) and len(t) <= 60 and not t.endswith(".") else "p"
        if kind == "h" and len(t) > 80:
            kind = "p"
        out.append([kind, t])
    return out


def _lines_blocks(text: str) -> list:
    return [["p", l] for l in (re.sub(r"\s+", " ", x).strip() for x in re.split(r"[\r\n]+", text))
            if len(l) >= 2 and not JUNK_LINE.search(l) and not CAP_LINE.search(l)]


def _make(text: str, blocks) -> "Body":
    b = Body(text)
    # 구조를 제대로 얻었을 때만 쓴다 (본문 글자의 60% 이상을 블록이 담아야 함)
    if blocks and sum(len(t) for _, t in blocks) >= 0.6 * len(text):
        b.blocks = blocks
    return b


def is_naver(url: str) -> bool:
    return "naver.com" in (url or "")


def _clean(text: str) -> str:
    lines = [re.sub(r"\s+", " ", l).strip() for l in re.split(r"[\r\n]+", text)]
    lines = [l for l in lines if l and not JUNK_LINE.search(l)]
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def extract_body(html: str) -> str:
    """HTML -> 본문 텍스트. 기사 본문 셀렉터를 우선, 없으면 긴 <p> 들을 이어 붙인다."""
    soup = BeautifulSoup(html, "html.parser")
    jsonld = _from_jsonld(soup)   # script 를 지우기 전에 읽는다
    for tag in soup.select(JUNK_SEL):
        tag.decompose()
    for sel in BODY_SELECTORS:
        node = soup.select_one(sel)
        if node:
            t = _clean(node.get_text("\n"))
            if len(t) >= MIN_BODY:
                return _make(t[:BODY_MAX], _blocks_from(node))
    if len(jsonld) >= MIN_BODY:
        return _make(jsonld[:BODY_MAX], None)
    t = _densest_block(soup)
    if len(t) >= MIN_BODY:
        return _make(t[:BODY_MAX], None)
    paras = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
    t = _clean("\n".join(p for p in paras if len(p) >= 30))
    return _make(t[:BODY_MAX], [["p", p] for p in paras if len(p) >= 30 and not CAP_LINE.search(p)]) if len(t) >= MIN_BODY else Body("")


def _from_jsonld(soup) -> str:
    """<script type=application/ld+json> 의 articleBody (일부 언론사는 본문 셀렉터가 달라도 여기에 전문이 있다)"""
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                body = d.get("articleBody")
                if isinstance(body, str) and len(body) >= MIN_BODY:
                    return _clean(body)
                stack.extend(v for v in d.values() if isinstance(v, (dict, list)))
            elif isinstance(d, list):
                stack.extend(d)
    return ""


def _densest_block(soup) -> str:
    """클래스 이름을 몰라도, <p>(또는 <br> 줄) 텍스트가 가장 많이 모인 컨테이너를 본문으로 본다."""
    best, best_len = None, 0
    for node in soup.find_all(["div", "section", "article", "main"]):
        paras = [p.get_text(" ", strip=True) for p in node.find_all("p", recursive=False)]
        n = sum(len(p) for p in paras if len(p) >= 20)
        if n > best_len:
            best, best_len = node, n
    if best is not None and best_len >= MIN_BODY:
        return _clean("\n".join(p.get_text(" ", strip=True) for p in best.find_all("p", recursive=False)))
    # <p> 없이 <br> 로만 줄을 나누는 사이트: 직계 텍스트가 가장 긴 컨테이너
    best, best_len = None, 0
    for node in soup.find_all(["div", "section", "article"]):
        n = sum(len(str(c).strip()) for c in node.children if isinstance(c, str))
        if n > best_len:
            best, best_len = node, n
    if best is not None and best_len >= 400:
        return _clean("\n".join(str(c).strip() for c in best.children if isinstance(c, str)))
    return ""


MOBILE_UA = "Mozilla/5.0 (Linux; Android 14; SM-S921N) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"


def _clean_url(url: str) -> str:
    """?ref=naver 같은 유입 표시는 떼고 요청한다 (일부 언론사가 이 경우 축약 페이지를 준다)."""
    return re.sub(r"[?&]ref=naver\b", "", url).rstrip("?&")


_tl = __import__("threading").local()   # 스레드별 마지막 실패 사유 (진단 집계용)


_naver_gate = __import__("threading").BoundedSemaphore(4)   # 네이버는 동시 접속을 줄여야 타임아웃이 안 난다


def _get(url: str, timeout=8, tries=1):
    url = _clean_url(url)
    _tl.why = ""
    last = None
    for attempt in range(tries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
            if r.status_code in (403, 406, 429, 503) or (r.status_code == 200 and len(r.text) < 3000):
                # 차단·축약으로 보이면 모바일 UA + 검색 유입 Referer 로 한 번 더
                if r.status_code == 429:
                    time.sleep(2 + attempt * 2)
                r = requests.get(url, headers={**HEADERS, "User-Agent": MOBILE_UA, "Referer": "https://www.google.com/"}, timeout=timeout)
            if r.status_code in (429, 500, 502, 503, 504) and attempt + 1 < tries:
                time.sleep(1.5 * (attempt + 1))
                continue
            last = None
            break
        except Exception as e:
            last = e
            _tl.why = f"접속오류:{type(e).__name__}"
            if attempt + 1 < tries:
                time.sleep(1.5 * (attempt + 1))
                continue
    if last is not None:
        raise last
    if r.status_code != 200:
        _tl.why = f"HTTP {r.status_code}"
        return ""
    if len(r.text) < 3000:
        _tl.why = "응답 너무 짧음"
    if not r.encoding or r.encoding.lower() in ("iso-8859-1", "ascii"):
        r.encoding = r.apparent_encoding
    return r.text


def _origin_from_html(html: str) -> str:
    tag = BeautifulSoup(html, "html.parser").select_one("a.media_end_head_origin_link")
    return tag["href"] if tag and tag.has_attr("href") else ""


def _fetch_direct(url: str):
    """언론사 직링크 -> (본문, 사용한 링크)"""
    try:
        return extract_body(_get(url)), url
    except Exception:
        return "", url


def _fetch_via_requests(it: dict):
    url = it.get("링크", "")
    if not url:
        return
    if not is_naver(url):
        body, _ = _fetch_direct(url)
        if body:
            it["본문"], it["본문출처"], it["본문MD"] = body, "원문", getattr(body, "blocks", None)
        else:
            it["_why"] = getattr(_tl, "why", "") or "본문 추출 실패(선택자 불일치)"
        return
    m = re.search(r"/article/(?:newspaper/)?(\d{3})/(\d+)", url)
    html = ""
    with _naver_gate:
        for u in [url] + ([f"https://m.news.naver.com/article/{m[1]}/{m[2]}"] if m else []):
            try:
                html = _get(u, timeout=10, tries=2)
            except Exception:
                html = ""
            if html:
                break
    if not html and not getattr(_tl, "why", ""):
        _tl.why = "빈 응답"
    if not html:
        it["_why"] = "네이버 " + (getattr(_tl, "why", "") or "빈 응답")
        return
    origin = _origin_from_html(html)
    if origin:
        it["링크"] = origin
        body, _ = _fetch_direct(origin)
        if body:
            it["본문"], it["본문출처"], it["본문MD"] = body, "원문", getattr(body, "blocks", None)
            return
    nb = extract_body(html)
    if nb:
        it["_naver_body"] = nb


def _fetch_via_selenium(items: list, budget_sec: int):
    """requests 로 원문 링크를 못 찾은 네이버 기사만, 헤드리스 Chrome 으로 한 번 더."""
    todo = [it for it in items if not it.get("본문") and is_naver(it.get("링크", ""))]
    if not todo:
        return
    from scrapers.naver_news import _build_driver
    driver = _build_driver()
    t0 = time.time()
    try:
        for it in todo:
            if time.time() - t0 > budget_sec:
                break
            try:
                driver.get(it["링크"])
                time.sleep(1.0)
                html = driver.page_source
                origin = _origin_from_html(html)
                if origin:
                    it["링크"] = origin
                    body, _ = _fetch_direct(origin)
                    if body:
                        it["본문"], it["본문출처"], it["본문MD"] = body, "원문", getattr(body, "blocks", None)
                        continue
                nb = extract_body(html)
                if nb and not it.get("_naver_body"):
                    it["_naver_body"] = nb
            except Exception:
                continue
    finally:
        driver.quit()



# ── 본문을 못 받은 기사: 제목으로 검색해 같은 기사를 실어 준 다른 곳(포털·다른 언론사)에서 찾는다 ──
_SKIP_DOMAINS = ("youtube.com", "youtu.be", "facebook.com", "instagram.com", "x.com", "twitter.com", "t.me", "blog.naver.com", "cafe.naver.com",
                 "tistory.com", "brunch.co.kr", "namu.wiki", "wikipedia.org", "dcinside.com", "fmkorea.com", "google.", "bing.com", "duckduckgo.com")


def _search_links(query: str) -> list:
    from urllib.parse import quote, unquote, parse_qs
    out = []
    try:
        r = requests.get("https://html.duckduckgo.com/html/?q=" + quote(query), headers=HEADERS, timeout=10)
        if r.status_code == 200:
            for a in BeautifulSoup(r.text, "html.parser").select("a.result__a"):
                h = a.get("href", "")
                if "uddg=" in h:
                    h = unquote(parse_qs(urlsplit(h).query).get("uddg", [""])[0])
                if h.startswith("http"):
                    out.append(h)
    except Exception:
        pass
    if len(out) < 3:
        try:
            r = requests.get("https://www.bing.com/search?setlang=ko&q=" + quote(query), headers=HEADERS, timeout=10)
            if r.status_code == 200:
                for a in BeautifulSoup(r.text, "html.parser").select("li.b_algo h2 a"):
                    h = a.get("href", "")
                    if h.startswith("http"):
                        out.append(h)
        except Exception:
            pass
    return out


def _title_tokens(t: str) -> set:
    return {w for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", t)}


def _fetch_via_search(it: dict):
    """제목 검색 결과에서 같은 기사로 보이는 페이지의 본문을 받는다. 못 찾으면 아무것도 바꾸지 않는다."""
    title = re.sub(r"\s+", " ", it.get("제목", "")).strip()
    if len(title) < 8:
        return
    want = _title_tokens(title)
    if len(want) < 3:
        return
    own = urlsplit(it.get("링크", "")).netloc.replace("www.", "")
    tried = 0
    for url in _search_links(f'"{title}"')[:8]:
        host = urlsplit(url).netloc.replace("www.", "")
        if not host or host == own or any(d in host for d in _SKIP_DOMAINS):
            continue
        tried += 1
        if tried > 3:
            break
        try:
            html = _get(url, timeout=8)
        except Exception:
            continue
        if not html:
            continue
        soup = BeautifulSoup(html, "html.parser")
        head = " ".join(x.get_text(" ", strip=True) for x in soup.select("title, h1, meta[property='og:title']")[:3]) + " " + (
            (soup.select_one("meta[property='og:title']") or {}).get("content", "") if soup.select_one("meta[property='og:title']") else "")
        if len(want & _title_tokens(head)) / len(want) < 0.6:
            continue   # 다른 기사
        body = extract_body(html)
        if body and len(body) >= 300:
            it["본문"], it["본문출처"], it["본문MD"] = body, "검색", getattr(body, "blocks", None)
            return


def attach_article_bodies(items: list, workers=12, selenium_budget_sec=600) -> dict:
    """모든 기사에 본문을 붙인다(네이버 링크는 언론사 원문 링크로 교체). 반환: 집계 dict"""
    cands = sorted(items, key=lambda it: it.get("후보") != "Y")   # 후보 먼저
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(_fetch_via_requests, cands))
    # 네이버가 몰려서 막은 기사는 천천히 한 번 더 (동시 3개)
    again = [it for it in cands if not it.get("본문") and not it.get("_naver_body") and is_naver(it.get("링크", ""))]
    if again:
        print(f"   ↻ 네이버 본문 {len(again)}건 천천히 재시도")
        t0 = time.time()
        def _slow(it):
            if time.time() - t0 < 300:
                time.sleep(0.4)
                _fetch_via_requests(it)
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            list(ex.map(_slow, again))
    # 그래도 본문이 없는 기사: 제목으로 검색해 다른 곳에 실린 같은 기사를 찾는다 (최대 150건, 5분)
    miss = [it for it in cands if not it.get("본문") and not it.get("_naver_body")][:150]
    if miss:
        print(f"   🔍 본문 없는 {len(miss)}건 제목 검색으로 보충 시도")
        t1 = time.time()
        def _srch(it):
            if time.time() - t1 < 300:
                _fetch_via_search(it)
                time.sleep(0.3)
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            list(ex.map(_srch, miss))
        print(f"   🔍 검색으로 {sum(1 for it in miss if it.get('본문'))}건 보충")
    try:
        _fetch_via_selenium(cands, selenium_budget_sec)
    except Exception as e:
        print(f"   ⚠️ Selenium 본문 보강 실패: {type(e).__name__}: {str(e)[:80]}")
    stat = {"원문": 0, "네이버": 0, "없음": 0}
    why = {}
    for it in cands:
        if it.get("본문"):
            stat["원문"] += 1
        elif it.get("_naver_body"):
            it["본문"], it["본문출처"], it["본문MD"] = it["_naver_body"], "네이버", getattr(it["_naver_body"], "blocks", None)
            stat["네이버"] += 1
        else:
            it["본문"], it["본문출처"] = "", "없음"
            stat["없음"] += 1
            k = (urlsplit(it.get("링크", "")).netloc.replace("www.", "") or "링크없음", it.pop("_why", "") or "원인 미상")
            why[k] = why.get(k, 0) + 1
        it.pop("_naver_body", None)
    if why:   # 어떤 사이트가 왜 실패했는지 로그로 남긴다 (고칠 곳 찾는 용도)
        print("   🔎 본문 수집 실패 사유 (사이트 / 사유 / 건수)")
        for (dom, reason), n in sorted(why.items(), key=lambda x: -x[1])[:15]:
            print(f"      {dom} / {reason} / {n}")
    return stat
