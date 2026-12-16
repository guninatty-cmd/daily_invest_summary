"""
수집 결과를 Notion '투자 데이터 아카이브' DB 에 저장한다. (엑셀과 병행 중)

- 필요 환경변수: NOTION_API_KEY  (없으면 조용히 건너뜀)
- 대상 DB: NOTION_ARCHIVE_DS_ID (기본값 = 아래 데이터 소스 ID). 해당 DB 의 '연결(Connections)'에 통합을 추가해야 한다.
- PDF 파일은 올리지 않고 텔레그램 메시지 링크만 저장한다.
- 점검:  python notion_archive.py --check   (읽기만 함)
"""
import os
import re
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import requests

from common import normalize_link, normalize_title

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


def _row(kind, title, date, source, hint, candidate, score, link, body) -> dict:
    title = re.sub(r"\s+", " ", str(title or "")).strip()[:200] or "(제목 없음)"
    return {"구분": kind, "제목": title, "게시일": str(date or ""), "출처": _option(source),
            "분류": hint or "", "후보": bool(candidate), "점수": score, "링크": (link or "")[:2000],
            "본문": str(body or "")}


def build_rows(arts, tgs, yts, pdf_rows, pdf_body, pdf_links) -> list[dict]:
    rows = []
    for a in arts:
        kind = "뉴스" if a.get("구분") == "뉴스·미디어" else "리서치"
        rows.append(_row(kind, a["제목"], a.get("게시일"), a.get("출처"), a.get("분류힌트"),
                         a.get("후보") == "Y", a.get("점수"), a.get("링크"), a.get("본문")))
    for t in tgs:
        first = next((l for l in t["내용"].splitlines() if l.strip()), "")
        rows.append(_row("텔레그램", first[:90], t.get("시각"), t.get("채널"), t.get("분류힌트"),
                         t.get("후보") == "Y", t.get("점수"), t.get("링크"), t["내용"]))
    for y in yts:
        rows.append(_row("영상", y["제목"], y.get("게시일"), y.get("채널"), y.get("분류힌트"),
                         y.get("후보") == "Y", y.get("점수"), y.get("링크"), y.get("영상분석")))
    full = {}
    for b in pdf_body:
        full[b["파일명"]] = full.get(b["파일명"], "") + b["본문"]
    for p in pdf_rows:
        name = p["파일명"]
        link, sent_at = pdf_links.get(name, ("", ""))
        title = re.sub(r"^\[[^\]]*\]\s*|\.pdf$", "", name, flags=re.I)
        rows.append(_row("PDF", title, sent_at, p.get("채널"), p.get("분류힌트"),
                         not p.get("제외사유"), p.get("점수"), link, full.get(name) or p.get("첫쪽미리보기")))
    return rows


def _keys(kind, link, title, date) -> list[tuple]:
    """중복 판단: 링크가 있으면 (구분, 링크), 없으면 (구분, 제목, 날짜)."""
    nl = normalize_link(link)
    return [(kind, nl)] if nl else [(kind, normalize_title(title), (date or "")[:10])]


def _existing_keys(since: str) -> set:
    keys, cursor = set(), None
    while True:
        body = {"page_size": 100, "filter": {"or": [
            {"property": "게시일", "date": {"on_or_after": since}},
            {"property": "게시일", "date": {"is_empty": True}}]}}
        if cursor:
            body["start_cursor"] = cursor
        r = _request("POST", f"/data_sources/{_ds_id()}/query", body)
        r.raise_for_status()
        data = r.json()
        for page in data["results"]:
            pr = page["properties"]
            keys.update(_keys((pr["구분"]["select"] or {}).get("name"), pr["링크"]["url"],
                              "".join(t["plain_text"] for t in pr["제목"]["title"]),
                              (pr["게시일"]["date"] or {}).get("start")))
        if not data.get("has_more"):
            return keys
        cursor = data["next_cursor"]


def _payload(row: dict) -> dict:
    props = {
        "제목": {"title": [{"text": {"content": row["제목"]}}]},
        "구분": {"select": {"name": row["구분"]}},
        "후보": {"checkbox": row["후보"]},
    }
    if row["게시일"]:
        d = row["게시일"].strip()
        props["게시일"] = {"date": {"start": d.replace(" ", "T") + ":00+09:00" if len(d) == 16 else d[:10]}}
    if row["출처"]:
        props["출처"] = {"select": {"name": row["출처"]}}
    if row["분류"]:
        props["분류"] = {"select": {"name": row["분류"]}}
    if isinstance(row["점수"], (int, float)):
        props["점수"] = {"number": row["점수"]}
    if row["링크"].startswith("http"):
        props["링크"] = {"url": row["링크"]}
    text = row["본문"].strip()[:CHUNK * MAX_BLOCKS]
    body = {"parent": {"type": "data_source_id", "data_source_id": _ds_id()}, "properties": props}
    if text:
        body["children"] = [{"object": "block", "type": "paragraph", "paragraph": {
            "rich_text": [{"type": "text", "text": {"content": text[i:i + CHUNK]}}]}}
            for i in range(0, len(text), CHUNK)]
    return body


def upload(rows: list[dict], window, budget_sec: int = 1200) -> str:
    """rows 를 Notion 에 추가. 반환: 요약 문자열. 일부가 실패하면 RuntimeError."""
    started = time.monotonic()
    seen = _existing_keys(f"{window[0] - timedelta(days=2):%Y-%m-%d}")
    todo = []
    for row in rows:
        ks = _keys(row["구분"], row["링크"], row["제목"], row["게시일"])
        if any(k in seen for k in ks):
            continue
        seen.update(ks)
        todo.append(row)
    todo.sort(key=lambda r: not r["후보"])   # 시간이 모자라도 후보부터 저장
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
            r = _request("POST", "/pages", _payload(row))
            err = "" if r.ok else f"{r.status_code} {r.json().get('message', '')[:200]}"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:200]
        with _lock:
            stats["실패" if err else "저장"] += 1
            if err and len(errors) < 3:
                errors.append(err)

    with ThreadPoolExecutor(max_workers=3) as ex:
        list(ex.map(one, todo))
    summary = (f"대상 {len(rows)}건 / 중복 제외 {len(rows) - len(todo)}건 / 저장 {stats['저장']}건 / "
               f"실패 {stats['실패']}건 / 시간초과 {stats['시간초과']}건")
    if stats["실패"] or stats["시간초과"]:
        raise RuntimeError(summary + (f" | {errors}" if errors else ""))
    return summary


def trash_sources(sources: list[str]) -> int:
    """출처가 sources 와 정확히 같은 행을 휴지통으로 옮긴다 (Notion 휴지통에서 복원 가능)."""
    failed = 0
    for source in sources:
        ids, cursor = [], None
        while True:
            body = {"page_size": 100, "filter": {"property": "출처", "select": {"equals": _option(source)}}}
            if cursor:
                body["start_cursor"] = cursor
            r = _request("POST", f"/data_sources/{_ds_id()}/query", body)
            r.raise_for_status()
            data = r.json()
            ids += [p["id"] for p in data["results"]]
            if not data.get("has_more"):
                break
            cursor = data["next_cursor"]
        with ThreadPoolExecutor(max_workers=3) as ex:
            bad = sum(ex.map(lambda i: not _request("PATCH", f"/pages/{i}", {"archived": True}).ok, ids))
        failed += bad
        print(f"🗑️ {source}: 대상 {len(ids)}건 / 휴지통 {len(ids) - bad}건 / 실패 {bad}건")
    return 1 if failed else 0


def check() -> int:
    if not os.environ.get("NOTION_API_KEY"):
        print("❌ NOTION_API_KEY 가 없습니다 (GitHub Secrets 확인)")
        return 1
    r = _request("GET", f"/data_sources/{_ds_id()}")
    if not r.ok:
        print(f"❌ {r.status_code}: {r.json().get('message')}")
        print("   401 = 토큰 오류 / 404 = DB 의 '연결'에 통합이 추가되지 않음")
        return 1
    missing = {"제목", "게시일", "구분", "출처", "분류", "후보", "점수", "링크"} - set(r.json()["properties"])
    if missing:
        print(f"❌ DB 에 없는 칸: {missing}")
        return 1
    print("✅ Notion 연결 정상")
    return 0


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(check())
    if "--trash-sources" in sys.argv:   # 이름은 '|' 로 구분
        sys.exit(trash_sources([s.strip() for s in os.environ.get("TRASH_SOURCES", "").split("|") if s.strip()]))
