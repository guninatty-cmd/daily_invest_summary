"""
수집 결과를 Notion '투자 데이터 아카이브' DB 에 저장한다. (엑셀과 병행 중)

- 필요 환경변수: NOTION_API_KEY  (없으면 조용히 건너뜀)
- 대상 DB: NOTION_ARCHIVE_DS_ID (기본값 = 아래 데이터 소스 ID). 해당 DB 의 '연결(Connections)'에 통합을 추가해야 한다.
- PDF 파일은 올리지 않고 텔레그램 메시지 링크만 저장한다.
- 점검:  python notion_archive.py --check   (읽기만 함)
"""
import base64
import os
import re
import sys
import time
import unicodedata
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import requests

API = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"
DEFAULT_DS_ID = "43872cef-58c9-8148-a151-000b78347cc7"
MIN_INTERVAL = 0.34          # Notion 평균 초당 3요청 제한
CHUNK, MAX_BLOCKS = 1900, 15  # 본문 블록 크기/개수 상한

_lock = threading.Lock()
_next_at = 0.0


def _ds_id() -> str:
    return os.environ.get("NOTION_ARCHIVE_DS_ID") or DEFAULT_DS_ID


def _request(method: str, path: str, body: dict | None = None) -> requests.Response:
    global _next_at
    headers = {"Authorization": f"Bearer {os.environ['NOTION_API_KEY'].strip()}",
               "Notion-Version": NOTION_VERSION, "Content-Type": "application/json"}
    for attempt in range(5):
        with _lock:
            wait = _next_at - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _next_at = time.monotonic() + MIN_INTERVAL
        try:
            r = requests.request(method, API + path, headers=headers, json=body, timeout=30)
        except requests.ConnectionError:
            if attempt == 4:
                raise
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code == 429 or r.status_code >= 500:
            if attempt < 4:
                time.sleep(float(r.headers.get("Retry-After") or 2 * (attempt + 1)))
                continue
        return r
    return r


def _option(name: str) -> str:
    """select 옵션 이름: 쉼표 불가, 100자 제한."""
    return re.sub(r"\s+", " ", str(name or "").replace(",", " ")).strip()[:100]


_NEWS_TAG = re.compile(r"[\[\(【]\s*(속보|단독|종합\d*|1보|2보|상보|포토|영상)\s*[\]\)】]")


def clean_title(title: str) -> str:
    """제목에서 마크다운 기호, 대괄호류, 머리 장식기호, 이모지를 걷어낸다 (따옴표·괄호·숫자는 유지)."""
    t = re.sub(r"\[([^\]]*)\]\(https?://[^)]*\)", r"\1", str(title or ""))
    t = re.sub(r"https?://\S+", " ", t)
    t = _NEWS_TAG.sub(" ", t)
    t = re.sub(r"\*+|__+|~~|`+", "", t)
    t = re.sub(r"[\[\]【】《》〈〉「」『』]", " ", t)
    t = "".join(c for c in t if unicodedata.category(c) != "So" and c not in "\ufe0f\u200d\u20e3")
    t = re.sub(r"\s+", " ", t).strip()
    return re.sub(r"^[#>\-–—=·•ㆍ※|:/,.!\s]+", "", t).strip()


def title_key(title: str, body: str = "") -> str:
    """제목 기준 중복 키. 제목이 너무 짧으면(머리글 수준) 본문 앞부분을 붙여 오삭제를 막는다."""
    key = re.sub(r"[^\w]", "", clean_title(title)).casefold()
    if len(key) < 8:
        key += re.sub(r"[^\w]", "", str(body or "")).casefold()[:120]
    return key


def _row(kind, title, source, link, body, md=None) -> dict:
    return {"구분": kind, "제목": clean_title(title)[:200] or "(제목 없음)", "출처": _option(source),
            "링크": (link or "")[:2000], "본문": "" if body in (None, "없음") else str(body),
            "본문MD": md if isinstance(md, list) and md else None}


def build_rows(arts, tgs, yts, pdf_rows, pdf_body, pdf_links) -> list[dict]:
    """중복이 겹치면 앞의 것이 남으므로 뉴스·리서치 → PDF → 영상 → 텔레그램 순."""
    rows = [_row("뉴스" if a.get("구분") == "뉴스·미디어" else "리서치", a["제목"], a.get("출처"),
                 a.get("링크"), a.get("본문"), a.get("본문MD")) for a in arts]
    full = {}
    for b in pdf_body:
        full[b["파일명"]] = full.get(b["파일명"], "") + b["본문"]
    for p in pdf_rows:
        name = p["파일명"]
        title = re.sub(r"^\[[^\]]*\]\s*|\.pdf$", "", name, flags=re.I).replace("_", " ")
        rows.append(_row("PDF", title, p.get("채널"), pdf_links.get(name, ("", ""))[0],
                         full.get(name) or p.get("첫쪽미리보기")))
    rows += [_row("영상", y["제목"], y.get("채널"), y.get("링크"), "") for y in yts]
    for t in tgs:
        first = ""   # 첫 줄이 머리글뿐이면 다음 줄까지 이어 붙인다
        for line in t["내용"].splitlines():
            first = f"{first} {clean_title(line)}".strip()
            if len(first) >= 8:
                break
        rows.append(_row("텔레그램", first[:90], t.get("채널"), t.get("링크"), t["내용"]))
    return rows


def _query_pages(flt: dict) -> list[dict]:
    pages, cursor = [], None
    while True:
        body = {"page_size": 100, "filter": flt}
        if cursor:
            body["start_cursor"] = cursor
        r = _request("POST", f"/data_sources/{_ds_id()}/query", body)
        r.raise_for_status()
        data = r.json()
        pages += data["results"]
        if not data.get("has_more"):
            return pages
        cursor = data["next_cursor"]


def _existing_keys(since: str) -> set:
    pages = _query_pages({"property": "수집일", "date": {"on_or_after": since}})
    return {title_key("".join(t["plain_text"] for t in p["properties"]["제목"]["title"])) for p in pages}


def _existing_pages(since: str) -> dict:
    """최근 페이지: 제목 키 -> 페이지 id (본문 보충에 쓴다)"""
    pages = _query_pages({"property": "수집일", "date": {"on_or_after": since}})
    return {title_key("".join(t["plain_text"] for t in p["properties"]["제목"]["title"])): p["id"] for p in pages}


def _rt(t: str) -> list[dict]:
    return [{"type": "text", "text": {"content": t[i:i + CHUNK]}} for i in range(0, max(len(t), 1), CHUNK)][:100]


def _body_blocks(text: str, md=None) -> list[dict]:
    """본문 블록. md(원문 구조)가 있으면 소제목·문단·인용·목록으로, 없으면 글자 수대로 잘라 문단으로 저장한다.
    구조 본문은 맨 앞에 구분선(divider)을 둔다 — Topic Dashboard 가 이 표시로 구조 본문을 알아본다."""
    if md:
        blocks, total = [{"object": "block", "type": "divider", "divider": {}}], 0
        for kind, t in md:
            t = str(t).strip()
            if not t:
                continue
            total += len(t)
            if total > CHUNK * MAX_BLOCKS or len(blocks) >= 95:
                break
            if kind == "h":
                blocks.append({"object": "block", "type": "heading_3", "heading_3": {"rich_text": _rt(t[:200])}})
            elif kind == "q":
                blocks.append({"object": "block", "type": "quote", "quote": {"rich_text": _rt(t)}})
            elif kind == "li":
                blocks.append({"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": _rt(t)}})
            else:
                blocks.append({"object": "block", "type": "paragraph", "paragraph": {"rich_text": _rt(t)}})
        if len(blocks) > 1:
            return blocks
    text = text.strip()[:CHUNK * MAX_BLOCKS]
    # 줄바꿈이 있는 글(텔레그램 등)은 줄마다 문단으로 나눠 저장한다 (한 덩어리로 붙어 읽기 어려운 문제)
    lines = [l.strip() for l in re.split(r"[\r\n]+", text) if l.strip()]
    out = []
    for l in lines:
        for i in range(0, len(l), CHUNK):
            out.append({"object": "block", "type": "paragraph", "paragraph": {
                "rich_text": [{"type": "text", "text": {"content": l[i:i + CHUNK]}}]}})
    return out[:95]


def _backfill(page_id: str, text: str, md=None) -> str:
    """기존 페이지에 본문이 비어 있고 이번 수집에서 본문을 얻었으면 채운다. 반환: 'filled'/'has'/'error'"""
    r = _request("GET", f"/blocks/{page_id}/children?page_size=1")
    if not r.ok:
        return "error"
    if r.json().get("results"):
        return "has"
    blocks = _body_blocks(text, md)
    if not blocks:
        return "has"
    r = _request("PATCH", f"/blocks/{page_id}/children", {"children": blocks})
    return "filled" if r.ok else "error"


def _thumb_blocks(link: str) -> list[dict]:
    """유튜브 썸네일: 노션 화면용 이미지 블록 + 모바일 화면(Topic Dashboard)용 data URI 코드 블록. 실패하면 빈 목록."""
    m = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", link or "")
    if not m:
        return []
    url = f"https://i.ytimg.com/vi/{m[1]}/mqdefault.jpg"   # 320x180, 보통 10~20KB
    try:
        r = requests.get(url, timeout=10)
        r.raise_for_status()
    except requests.RequestException:
        return []
    data = "data:image/jpeg;base64," + base64.b64encode(r.content).decode()
    if not r.content.startswith(b"\xff\xd8") or len(data) > CHUNK * 100:   # rich_text 배열은 최대 100개
        return []
    return [{"object": "block", "type": "image", "image": {"type": "external", "external": {"url": url}}},
            {"object": "block", "type": "code", "code": {"language": "plain text", "rich_text": [
                {"type": "text", "text": {"content": data[i:i + CHUNK]}} for i in range(0, len(data), CHUNK)]}}]


def _payload(row: dict, collected: str) -> dict:
    props = {
        "제목": {"title": [{"text": {"content": row["제목"]}}]},
        "구분": {"select": {"name": row["구분"]}},
        "수집일": {"date": {"start": collected}},
    }
    if row["출처"]:
        props["출처"] = {"select": {"name": row["출처"]}}
    if row.get("보도수"):
        props["보도 수"] = {"number": row["보도수"]}
    if row["링크"].startswith("http"):
        props["링크"] = {"url": row["링크"]}
    text = row["본문"].strip()
    body = {"parent": {"type": "data_source_id", "data_source_id": _ds_id()}, "properties": props}
    if text:
        body["children"] = _body_blocks(text, row.get("본문MD") if row["구분"] == "뉴스" else None)
    rel = [x for x in row.get("관련", []) if str(x.get("링크", "")).startswith("http")]
    if rel:   # 같은 사건을 다룬 다른 기사·텔레그램·영상을 본문 맨 아래에 링크로 (대시보드가 이 구역을 따로 보여준다)
        kids = body.get("children", [])
        kids = kids + [{"object": "block", "type": "heading_3",
                        "heading_3": {"rich_text": _rt("관련 기사·텔레그램")}}]
        for x in rel[:12]:
            label = f'{x["구분"]} · {x["출처"]} · {x["제목"]}'[:180]
            kids.append({"object": "block", "type": "bulleted_list_item",
                         "bulleted_list_item": {"rich_text": [{"type": "text", "text": {"content": label, "link": {"url": x["링크"]}}}]}})
        body["children"] = kids
    if row["구분"] == "영상":
        thumb = _thumb_blocks(row["링크"])
        if thumb:
            body["children"] = thumb + body.get("children", [])
    return body


CREATED: list[dict] = []   # 이번 실행에서 새로 만든 뉴스 행 (요약 대상 파일용)


def upload(rows: list[dict], window, budget_sec: int = 1200) -> str:
    """rows 를 Notion 에 추가. 반환: 요약 문자열. 일부가 실패하면 RuntimeError."""
    from news_filter import refine
    total = len(rows)
    rows, note = refine(rows)
    if os.environ.get("NOTION_KEEP_TG_PDF") != "1":   # 대시보드에 안 보이는 텔레그램·PDF 행은 올리지 않는다 (원본은 드라이브 엑셀에 있음)
        n_all = len(rows)
        rows = [r for r in rows if r["구분"] not in ("텔레그램", "PDF")]
        note += f" / 노션에 올리지 않은 텔레그램·PDF {n_all - len(rows)}건"
    print(f"🧹 {note}")
    started = time.monotonic()
    collected = f"{window[1]:%Y-%m-%d}"
    known = _existing_pages(f"{window[1] - timedelta(days=7):%Y-%m-%d}")   # 최근 7일 + 오늘 것과 제목 비교
    seen = set(known)
    todo, fill = [], []
    for row in rows:
        k = title_key(row["제목"], row["본문"])
        if k in seen:
            # 먼저 올라간 기사가 본문 없이 저장된 경우를 위해, 이번에 본문을 얻었으면 보충 대상으로 둔다
            if k in known and row["구분"] == "뉴스" and len(row["본문"].strip()) >= 150:
                fill.append((known.pop(k), row["본문"], row.get("본문MD")))
            continue
        seen.add(k)
        todo.append(row)
    stats = {"저장": 0, "실패": 0, "시간초과": 0}
    errors = []

    def one(row):
        if time.monotonic() - started > budget_sec:
            stats["시간초과"] += 1
            return
        if stats["저장"] == 0 and stats["실패"] >= 20:   # 설정 오류면 계속 두드리지 않는다
            stats["실패"] += 1
            return
        try:
            r = _request("POST", "/pages", _payload(row, collected))
            err = "" if r.ok else f"{r.status_code} {r.json().get('message', '')[:200]}"
            if r.ok and row["구분"] in ("뉴스", "리서치") and len(row["본문"].strip()) >= 200:
                with _lock:
                    CREATED.append({"id": r.json()["id"], "제목": row["제목"], "출처": row["출처"], "보도수": row.get("보도수") or 1,
                                    "함께": [f"{k} {s}" for k, s in row.get("함께", [])], "본문": re.sub(r"\s+", " ", row["본문"]).strip()[:1500]})
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:200]
        with _lock:
            stats["실패" if err else "저장"] += 1
            if err and len(errors) < 3:
                errors.append(err)

    with ThreadPoolExecutor(max_workers=3) as ex:
        list(ex.map(one, todo))
    filled = {"filled": 0, "has": 0, "error": 0}

    def refill(item):
        if time.monotonic() - started > budget_sec:
            return
        try:
            res = _backfill(*item)
        except Exception:
            res = "error"
        with _lock:
            filled[res] += 1

    with ThreadPoolExecutor(max_workers=3) as ex:
        list(ex.map(refill, fill))
    if fill:
        print(f"🩹 본문 보충: 비어 있던 {filled['filled']}건 채움 / 이미 있음 {filled['has']}건 / 실패 {filled['error']}건")
    summary = (f"{note} / 전체 {total}건 중 대상 {len(rows)}건 / 중복 제외 {len(rows) - len(todo)}건 / 저장 {stats['저장']}건 / "
               f"실패 {stats['실패']}건 / 시간초과 {stats['시간초과']}건")
    if stats["실패"] or stats["시간초과"]:
        raise RuntimeError(summary + (f" | {errors}" if errors else ""))
    return summary


def trash_sources(sources: list[str]) -> int:
    """출처가 sources 와 정확히 같은 행을 휴지통으로 옮긴다 (Notion 휴지통에서 복원 가능)."""
    failed = 0
    for source in sources:
        flt = ({"property": "수집일", "date": {"is_empty": True}} if source == "@undated"   # 수집일 없는 옛 행
               else {"property": "출처", "select": {"equals": _option(source)}})
        ids = [p["id"] for p in _query_pages(flt)]
        with ThreadPoolExecutor(max_workers=3) as ex:
            bad = sum(ex.map(lambda i: not _request("PATCH", f"/pages/{i}", {"archived": True}).ok, ids))
        failed += bad
        print(f"🗑️ {source}: 대상 {len(ids)}건 / 휴지통 {len(ids) - bad}건 / 실패 {bad}건")
    return 1 if failed else 0


def purge_old(days: int = 3, budget_sec: int = 600, today=None) -> str:
    """수집일이 days 일보다 오래됐고 '보관' 이 꺼져 있으며 '주제 연결' 이 비어 있는 행을 휴지통으로 옮긴다.
    (Notion 휴지통에서 30일 안에 복원 가능. 보관/주제 연결된 행은 건드리지 않는다.)"""
    from datetime import date
    cutoff = ((today or date.today()) - timedelta(days=days)).isoformat()
    flt = {"and": [
        {"property": "수집일", "date": {"before": cutoff}},
        {"property": "보관", "checkbox": {"equals": False}},
        {"property": "주제 연결", "relation": {"is_empty": True}},
    ]}
    t0, done, bad, total = time.monotonic(), 0, 0, 0
    while time.monotonic() - t0 < budget_sec:
        body = {"page_size": 100, "filter": flt}
        r = _request("POST", f"/data_sources/{_ds_id()}/query", body)
        r.raise_for_status()
        ids = [p["id"] for p in r.json()["results"]]
        if not ids:
            break
        total += len(ids)
        with ThreadPoolExecutor(max_workers=3) as ex:
            fails = sum(ex.map(lambda i: not _request("PATCH", f"/pages/{i}", {"archived": True}).ok, ids))
        bad += fails
        done += len(ids) - fails
        if fails == len(ids):   # 전부 실패하면 같은 행을 계속 읽게 되므로 중단
            break
    return f"{cutoff} 이전 {done}건 휴지통 이동 / 실패 {bad}건 (보관·주제 연결 행 제외)"


def check() -> int:
    if not os.environ.get("NOTION_API_KEY"):
        print("❌ NOTION_API_KEY 가 없습니다 (GitHub Secrets 확인)")
        return 1
    r = _request("GET", f"/data_sources/{_ds_id()}")
    if not r.ok:
        print(f"❌ {r.status_code}: {r.json().get('message')}")
        print("   401 = 토큰 오류 / 404 = DB 의 '연결'에 통합이 추가되지 않음")
        return 1
    missing = {"제목", "구분", "출처", "링크", "수집일", "확인", "보도 수"} - set(r.json()["properties"])
    if missing:
        print(f"❌ DB 에 없는 칸: {missing}")
        return 1
    print("✅ Notion 연결 정상")
    return 0


if __name__ == "__main__":
    if "--purge" in sys.argv:
        print(purge_old(int(os.environ.get("NOTION_RETAIN_DAYS", "3"))))
        sys.exit(0)
    if "--check" in sys.argv:
        sys.exit(check())
    if "--trash-sources" in sys.argv:   # 이름은 '|' 로 구분
        sys.exit(trash_sources([s.strip() for s in os.environ.get("TRASH_SOURCES", "").split("|") if s.strip()]))
