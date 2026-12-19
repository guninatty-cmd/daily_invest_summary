"""
통합 투자 데이터 수집 파이프라인 (daily_invest_summary + invest-today-digest 통합본)

실행:  python main.py                  # 전체 수집 -> 엑셀/후보목록 생성 -> 구글 드라이브 업로드
       python main.py --youtube-only   # (PC용) 유튜브 전날 영상 목록 + 자막 추출만 -> '{날짜}_유튜브_자막.xlsx'
       python main.py --no-upload      # 로컬 테스트: 업로드/상태저장 없이 파일만 생성

수집 구간(전 수집기 공통): 어제 00:00 ~ 오늘 00:00 KST  (common.get_window 참고)
결과물은 엑셀 + 후보목록(txt) 이고, NOTION_API_KEY 가 있으면 Notion 아카이브에도 저장한다 (notion_archive.py).

출력 파일 (downloads/ -> 드라이브 '{오늘}_주식리포트_모음' 폴더)
  {오늘}_투자데이터_통합.xlsx   시트: 00_안내 / 기사_리서치 / 텔레그램 / 유튜브 / PDF목록 / PDF정독본 / 주가
  00_후보목록.txt               미국주식 관련 '후보'만 한 줄씩 압축한 목록 (Claude가 가장 먼저 읽는 파일)
  {오늘}_유튜브_자막.xlsx       (자막이 추출된 경우) 영상별 자막 전문 - 제목으로 고른 영상만 읽는다
  [채널] 파일명.pdf             텔레그램에서 받은 증권사 PDF 원본
"""
import os
import re
import sys
import asyncio
import hashlib
import datetime
import traceback
from pathlib import Path

import pandas as pd

from common import KST, get_window, parse_dt, has_time_part
from triage import (SeenState, annotate, dedupe, filter_window, load_watch_tickers, mark_link_keys, score_text)

DOWNLOAD_DIR = "downloads"
PROCESSED_HASHES_FILE = "processed_pdf_hashes.txt"
MAX_TXT_LINES = int(os.environ.get("MAX_CANDIDATE_LINES", "400"))
TRANSCRIPTS_ON_ACTIONS = os.environ.get("ACTIONS_TRANSCRIPTS", "0") == "1"


# ───────────── 유틸 ─────────────
def fmt_date(raw) -> str:
    dt = parse_dt(raw)
    if dt is None:
        return ""
    return dt.strftime("%Y-%m-%d %H:%M") if has_time_part(raw) else dt.strftime("%Y-%m-%d")


def kind_of(source: str) -> str:
    s = source or ""
    if s.startswith("유튜브"):
        return "유튜브"
    if any(k in s for k in ("증권", "컨센서스", "KB금융 리서치", "리서치")):
        return "증권사·리서치"
    if any(k in s for k in ("ETF", "KODEX", "TIGER", "TIME", "RISE", "KoAct", "KB자산운용", "KB Think")):
        return "ETF·운용사"
    return "뉴스·미디어"


def load_hashes() -> set[str]:
    p = Path(PROCESSED_HASHES_FILE)
    return set(l.strip() for l in p.read_text(encoding="utf-8").splitlines() if l.strip()) if p.exists() else set()


PDF_SIM_THRESHOLD = float(os.environ.get("PDF_SIM_THRESHOLD", "0.8"))  # 파일명 유사도 기준 (0.8 = 80%)
_WRAP_RE = re.compile(r"^\[[^\]]*\]\s*\d{4}\s*년\s*\d{1,2}\s*월\s*\d{1,2}\s*일")


def _pdf_title_key(path: str) -> str:
    """유사도 비교용 정규화 제목: 채널명 [..]·확장자·날짜·기호 제거, 소문자."""
    import re as _re
    name = os.path.splitext(os.path.basename(path))[0]
    name = _re.sub(r"^\[[^\]]*\]\s*", "", name)
    name = _re.sub(r"\d{4}[-./]?\d{2}[-./]?\d{2}|\d{6,8}|_\d+$|\(\d+\)$", "", name)
    return _re.sub(r"[^0-9a-zA-Z가-힣]", "", name).lower()


def dedupe_similar_pdfs(paths: list[str], threshold: float = PDF_SIM_THRESHOLD):
    """제목이 threshold 이상 비슷한 PDF는 용량이 큰 1개만 남기고 나머지는 삭제. 반환: (남은 경로, 제거 목록)"""
    from difflib import SequenceMatcher
    keep, dropped = [], []
    for p in sorted(paths, key=lambda x: -os.path.getsize(x) if os.path.exists(x) else 0):
        key = _pdf_title_key(p)
        is_wrap = bool(_WRAP_RE.match(os.path.basename(p)))
        dup_of = None
        if key and not is_wrap:
            for q in keep:
                kq = _pdf_title_key(q)
                if kq and not _WRAP_RE.match(os.path.basename(q)) and SequenceMatcher(None, key, kq).ratio() >= threshold:
                    dup_of = q
                    break
        if dup_of:
            dropped.append((os.path.basename(p), os.path.basename(dup_of)))
            try:
                os.remove(p)
            except OSError:
                pass
        else:
            keep.append(p)
    return keep, dropped


def filter_new_pdfs(paths: list[str], known: set[str]):
    new_paths, path_hash = [], {}
    for p in paths:
        if not os.path.exists(p):
            continue
        h = hashlib.sha256(open(p, "rb").read()).hexdigest()
        if h in known:
            os.remove(p)
        else:
            new_paths.append(p)
            path_hash[p] = h
    kept, dropped = dedupe_similar_pdfs(new_paths)
    for name, kept_name in dropped:
        print(f"   🗑️ 유사 PDF 제거(제목 {PDF_SIM_THRESHOLD:.0%}+ 중복): {name}  ≈  {kept_name}")
    filter_new_pdfs.last_dropped = dropped
    return kept, {p: path_hash[p] for p in kept}


SITE_SCRAPERS_ON = os.environ.get("SITE_SCRAPERS") == "1"   # 증권사·ETF 등 독립 사이트 수집기 (기본 꺼짐: Claude Code가 담당)
YOUTUBE_ON = os.environ.get("YOUTUBE_ON") == "1"            # 유튜브 목록+Gemini 분석 (기본 꺼짐)


def collect_sources() -> tuple[list[dict], dict]:
    """기사 수집. 기본은 네이버 뉴스(원문 링크 변환)만. 독립 사이트는 SITE_SCRAPERS=1 일 때만. 실패해도 나머지는 계속."""
    from scrapers.naver_news import scrape_naver_news

    scrapers = [("네이버 뉴스(6개 언론사+속보)", scrape_naver_news)]
    if SITE_SCRAPERS_ON:
        from scrapers.hankyung_consensus import scrape_hankyung_consensus
        from scrapers.generic_link_sites import scrape_generic_sites
        from scrapers.sol_etf import scrape_sol_etf
        from scrapers.kiwoom import scrape_kiwoom
        from scrapers.kodex_time_tiger import scrape_kodex, scrape_time_etf, scrape_tiger_etf
        from scrapers.ace_etf import scrape_ace_etf
        from scrapers.myasset import scrape_myasset
        from scrapers.hanaw import scrape_hanaw
        from scrapers.miraeasset import scrape_miraeasset
        scrapers += [
            ("한경 컨센서스", scrape_hankyung_consensus), ("직링크 11개 사이트", scrape_generic_sites),
            ("SOL ETF", scrape_sol_etf), ("키움증권", scrape_kiwoom), ("KODEX", scrape_kodex),
            ("TIME ETF", scrape_time_etf), ("TIGER ETF", scrape_tiger_etf), ("ACE ETF", scrape_ace_etf),
            ("유안타증권", scrape_myasset), ("하나증권", scrape_hanaw), ("미래에셋증권", scrape_miraeasset),
        ]
    items, status = [], {}
    for label, fn in scrapers:
        try:
            got = fn()
            for it in got:
                it.setdefault("게시일", it.get("작성일"))
            items.extend(got)
            status[label] = f"OK {len(got)}건"
            print(f"✅ {label}: {len(got)}건")
        except Exception as e:
            status[label] = f"실패: {type(e).__name__}: {str(e)[:80]}"
            print(f"❌ {label} 실패:")
            traceback.print_exc()
    return items, status


# ───────────── 엑셀/후보목록 ─────────────
def one_line(text: str, n: int) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    return t[:n] + ("…" if len(t) > n else "")


def write_candidate_txt(path, window, arts, tgs, yts, pdf_rows, stocks):
    start, end = window
    L = [f"# 후보목록 | 수집구간 {start:%m/%d %H:%M} ~ {end:%m/%d %H:%M} KST",
         "# 형식: ID|분류힌트|출처|제목  (전체 원문/링크는 엑셀의 같은 ID 행; 기사 본문은 01_후보본문.txt). 후보=Y 만 수록, 점수 높은 순.",
         "# 읽기 원칙: 이 파일만 먼저 읽고, 본문이 꼭 필요한 항목만 ID로 엑셀에서 추가 조회할 것.", ""]
    used = 0

    def section(title, lines):
        nonlocal used
        L.append(f"## {title} ({len(lines)}건)")
        room = max(MAX_TXT_LINES - used, 0)
        L.extend(lines[:room])
        if len(lines) > room:
            L.append(f"(… {len(lines) - room}건은 엑셀 참조)")
        used += min(len(lines), room)
        L.append("")

    section("기사·리서치", [f"{a['ID']}|{a['분류힌트']}|{a['출처']}|{one_line(a['제목'], 90)}" for a in arts if a["후보"] == "Y"])
    section("텔레그램", [f"{t['ID']}|{t['분류힌트']}|{t['채널']}|{t['시각'][5:]}|{one_line(t['내용'], 260)}" for t in tgs if t["후보"] == "Y"])
    section("유튜브(제목 후보. '분석:완료' 영상은 엑셀 '유튜브' 시트의 영상분석 열에 Gemini 요약이 있음)", [f"{y['ID']}|{y['분류힌트']}|{y['채널']}|{one_line(y['제목'], 90)}|분석:{y.get('자막상태', '대기')}" for y in yts if y["후보"] == "Y"])
    section("PDF (정독대상=Y 만 'PDF정독본' 시트에 본문 있음)", [f"{p['ID']}|{p['유형']}|{p['채널']}|{p['파일명']}|{p['쪽수']}쪽|정독:{p['정독대상']}" for p in pdf_rows])
    if stocks:
        L.append("## 관심종목 전일 등락")
        L.append(", ".join(f"{s['ticker']} {s['change_pct']:+.1f}%{'⚠' if s.get('alert') else ''}" for s in stocks if s.get("change_pct") is not None))
    Path(path).write_text("\n".join(L), encoding="utf-8")


def write_candidate_bodies(path, window, tgs, yts, pdf_body, arts=None, max_chars=150000):
    """Claude가 엑셀 전체를 읽지 않도록, 후보의 '읽을 본문'만 모은 압축 파일."""
    start, end = window
    L = [f"# 후보본문 | 수집구간 {start:%m/%d %H:%M} ~ {end:%m/%d %H:%M} KST",
         "# 후보목록(00)에서 고른 항목의 본문. 이 파일로 충분하면 엑셀을 열지 않는다.", ""]

    def top(rows, n):
        return sorted([r for r in rows if r.get("후보") == "Y"], key=lambda r: -float(r.get("점수") or 0))[:n]

    L.append("## 기사 후보 본문 (언론사 원문 우선. 본문출처=네이버는 네이버 본문, 없음이면 제목만 있음)")
    for a in top(arts or [], 45):
        if a.get("본문"):
            L.append(f"[{a['ID']}] {a['출처']} | {one_line(a['제목'], 90)} | 본문출처:{a.get('본문출처','')}")
            L.append(one_line(a["본문"], 1500))
    L.append("")
    L.append("## 텔레그램 후보 본문 (점수 상위)")
    for t in top(tgs, 40):
        L.append(f"[{t['ID']}] {t['채널']} | {one_line(t['내용'], 700)}")
    L.append("")
    L.append("## 유튜브 영상분석 (분석 완료 후보만)")
    for y in top(yts, 30):
        if y.get("영상분석"):
            L.append(f"[{y['ID']}] {y['채널']} | {one_line(y['제목'], 90)}")
            L.append(one_line(y["영상분석"], 1800))
    L.append("")
    L.append("## PDF 정독본 발췌 (상위 10건)")
    for p in (pdf_body or [])[:10]:
        L.append(f"[{p['유형']}] {p['파일명']}")
        L.append(one_line(p["본문"], 1800))
    text = "\n".join(L)
    Path(path).write_text(text[:max_chars], encoding="utf-8")


def _df(*args, **kwargs):
    """엑셀 저장 시 IllegalCharacterError(PDF 본문의 NUL 등 제어문자)를 막기 위해 문자열을 정리한다."""
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    df = pd.DataFrame(*args, **kwargs)
    for c in df.columns:
        df[c] = df[c].map(lambda v: ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else v)
    return df


def write_workbook(path, window, log_lines, arts, tgs, yts, pdf_rows, pdf_body, stocks):
    with pd.ExcelWriter(path, engine="openpyxl") as w:
        info = [["수집 구간(KST)", f"{window[0]:%Y-%m-%d %H:%M} ~ {window[1]:%Y-%m-%d %H:%M}"],
                ["읽는 법", "후보=Y 이고 점수 높은 행만 읽는다. 후보=N 은 제외사유 확인용(읽지 않는다)."],
                ["분류힌트", "규칙 기반 힌트일 뿐이며 최종 분류는 리포트 작성 시 확정"], ["", ""]] + [[k, v] for k, v in log_lines]
        _df(info, columns=["항목", "내용"]).to_excel(w, sheet_name="00_안내", index=False)
        a_cols = ["ID", "후보", "점수", "분류힌트", "구분", "출처", "제목", "게시일", "링크", "본문", "본문출처", "제외사유"]
        _df(arts, columns=a_cols).to_excel(w, sheet_name="기사_리서치", index=False)
        t_cols = ["ID", "후보", "점수", "분류힌트", "시각", "채널", "내용", "링크", "제외사유"]
        _df(tgs, columns=t_cols).to_excel(w, sheet_name="텔레그램", index=False)
        y_cols = ["ID", "후보", "점수", "분류힌트", "채널", "제목", "게시일", "링크", "길이(분)", "자막상태", "영상분석", "제외사유"]
        _df(yts, columns=y_cols).to_excel(w, sheet_name="유튜브", index=False)
        p_cols = ["ID", "정독대상", "유형", "채널", "파일명", "쪽수", "점수", "분류힌트", "첫쪽미리보기", "제외사유"]
        _df(pdf_rows, columns=p_cols).to_excel(w, sheet_name="PDF목록", index=False)
        _df(pdf_body, columns=["파일명", "유형", "분할", "본문"]).to_excel(w, sheet_name="PDF정독본", index=False)
        if stocks:
            _df([{"티커": s["ticker"], "날짜": s["date"], "종가($)": s["close"], "전일종가($)": s["prev_close"],
                           "등락률(%)": s["change_pct"], "±3%이상": "⚠" if s["alert"] else ""} for s in stocks]
                         ).to_excel(w, sheet_name="주가", index=False)


# ───────────── 유튜브 전용 모드 (PC) ─────────────
def run_youtube_only(upload: bool):
    from scrapers.youtube import scrape_youtube
    from youtube_transcripts import extract_transcripts, write_transcript_excel
    window = get_window()
    date_label = f"{window[1]:%Y-%m-%d}"
    print(f"📺 유튜브 전용 모드 | 구간 {window[0]:%m/%d %H:%M} ~ {window[1]:%m/%d %H:%M} KST")
    videos = extract_transcripts(scrape_youtube())
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    out = os.path.join(DOWNLOAD_DIR, f"{date_label}_유튜브_자막.xlsx")
    write_transcript_excel(videos, out)
    done = sum(v.get("자막상태") == "완료" for v in videos)
    print(f"✅ {out} | 영상 {len(videos)}건 중 자막 완료 {done}건")
    if upload and os.environ.get("GAS_WEBHOOK_URL"):
        from drive_upload import upload_to_drive_via_gas
        if not upload_to_drive_via_gas(out, f"{date_label}_주식리포트_모음"):
            sys.exit(1)


# ───────────── 메인 ─────────────
def main():
    args = set(sys.argv[1:])
    notion_test = os.environ.get("NOTION_TEST") == "1"   # Notion 저장만 시험: 드라이브 업로드·상태 저장 없음, 이미 수집한 항목도 포함
    upload = "--no-upload" not in args and not notion_test
    if "--youtube-only" in args:
        return run_youtube_only(upload)

    from stock_prices import collect_stock_prices
    from telegram_digest import run_telegram_digest
    from pdf_triage import triage_pdfs

    window = get_window()
    start, end = window
    date_label = f"{end:%Y-%m-%d}"
    folder_name = f"{date_label}_주식리포트_모음"
    last_run = Path("state/last_run.txt")
    if upload and os.environ.get("FORCE_RUN") != "1" and last_run.exists() and last_run.read_text().strip() == date_label:
        print(f"⏭️ {date_label} 구간은 이미 성공적으로 실행됨 - 중복 실행(지연된 스케줄 등) 건너뜀. 다시 하려면 FORCE_RUN=1")
        return
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    print(f"📅 수집 구간(KST): {start:%Y-%m-%d %H:%M} ~ {end:%Y-%m-%d %H:%M} | 업로드 폴더: {folder_name}\n")
    tickers = load_watch_tickers()
    log = [("실행 시각(KST)", f"{datetime.datetime.now(KST):%Y-%m-%d %H:%M:%S}")]

    # 1) 기사·리서치 (네이버 포함, 단일 수집기)
    items, status = collect_sources()
    log += [(f"수집기: {k}", v) for k, v in status.items()]
    for it in items:
        it["게시일"] = it.get("게시일") or it.get("작성일")
    mark_link_keys(items)
    n0 = len(items)
    items, dropped_old = filter_window(items)
    items = dedupe(items)
    seen = SeenState()
    if not notion_test:
        items = seen.filter_new(items)
    log.append(("기사·리서치 정리", f"수집 {n0} → 구간밖 {dropped_old}건 제거 → 중복/이전 실행분 제거 후 {len(items)}건"))
    annotate(items, ("제목",), tickers)
    items.sort(key=lambda i: (i["후보"] != "Y", -i["점수"]))
    try:   # 후보 기사 본문: 언론사 원문 페이지 우선(네이버 봇 차단), 실패 시 네이버 본문, 그래도 없으면 '없음'
        from article_body import attach_article_bodies
        body_stat = attach_article_bodies(items)
        log.append(("기사 본문 수집", f"원문 {body_stat['원문']}건 / 네이버 본문 {body_stat['네이버']}건 / 없음 {body_stat['없음']}건"))
        print(f"📰 기사 본문: {body_stat}")
    except Exception as e:
        log.append(("기사 본문 수집(후보)", f"실패: {type(e).__name__}: {str(e)[:80]}"))
        traceback.print_exc()
    arts = []
    for n, it in enumerate(items, 1):
        arts.append({"ID": f"A{n}", **{k: it.get(k, "") for k in ("후보", "점수", "분류힌트", "출처", "제목", "링크", "제외사유", "본문", "본문출처", "본문MD")},
                     "구분": kind_of(it.get("출처", "")), "게시일": fmt_date(it.get("게시일")), "_lk": it.get("_lk", "")})

    # 2) 유튜브 (제목/링크 + 선택적 자막)
    try:
        if YOUTUBE_ON:
            from scrapers.youtube import scrape_youtube
            videos = scrape_youtube()
            log.append(("유튜브 목록", f"OK {len(videos)}건"))
        else:
            videos = []
            log.append(("유튜브 목록", "꺼짐(YOUTUBE_ON=1 로 켬) - Claude Code가 담당"))
    except Exception as e:
        videos = []
        log.append(("유튜브 목록", f"실패: {e}"))
        traceback.print_exc()
    yt_new = [v for v in videos if notion_test or not seen.is_seen(v)]
    transcript_path = None
    if TRANSCRIPTS_ON_ACTIONS and yt_new:
        from youtube_transcripts import extract_transcripts, write_transcript_excel
        yt_new = extract_transcripts(yt_new)
        transcript_path = os.path.join(DOWNLOAD_DIR, f"{date_label}_유튜브_자막.xlsx")
        write_transcript_excel(yt_new, transcript_path)
    annotate(yt_new, ("제목",), tickers)
    try:
        if yt_new and os.environ.get("YOUTUBE_ANALYZE") == "1":   # 영상 요약은 기본 꺼짐: 제목·링크만
            from youtube_gemini import analyze
            _r = {}; _t = __import__("threading").Thread(target=lambda: _r.update(r=analyze(yt_new)), daemon=True); _t.start(); _t.join(int(os.environ.get("GEMINI_BUDGET_SEC", "900"))); log.append(("유튜브 Gemini 분석", _r.get("r", "시간초과 또는 오류로 건너뜀")))
        else:
            log.append(("유튜브 Gemini 분석", "꺼짐 또는 대상 없음"))
    except Exception as e:
        log.append(("유튜브 Gemini 분석", f"실패: {type(e).__name__}: {str(e)[:80]}"))
        traceback.print_exc()
    yts = []
    for n, v in enumerate(sorted(yt_new, key=lambda i: -i["점수"]), 1):
        yts.append({"ID": f"Y{n}", **{k: v.get(k, "") for k in ("후보", "점수", "분류힌트", "채널", "제목", "링크", "제외사유")},
                    "게시일": fmt_date(v.get("게시일")), "자막상태": v.get("분석상태") or v.get("자막상태", "자막대기"),
                    "영상분석": v.get("분석", ""), "길이(분)": round(v["길이초"] / 60) if v.get("길이초") else ""})

    # 3) 텔레그램 + PDF
    tgs, pdf_rows, pdf_body, pdf_paths, pdf_hash = [], [], [], [], {}
    known = set() if notion_test else load_hashes()
    pdf_links = {}
    try:
        msgs, pdf_raw = [], []
        try:
            asyncio.run(asyncio.wait_for(run_telegram_digest(DOWNLOAD_DIR, msgs, pdf_raw, pdf_links), int(os.environ.get("TELEGRAM_BUDGET_SEC", "1200"))))
        except asyncio.TimeoutError:   # 시간 초과여도 그때까지 모은 메시지·PDF는 버리지 않는다 (2026-11-10 전부 0건이 된 원인)
            print(f"⚠️ 텔레그램 시간 초과 - 부분 결과 사용: 메시지 {len(msgs)}건, PDF {len(pdf_raw)}건")
            msgs.reverse()
            log.append(("텔레그램 시간 초과", f"부분 수집 메시지 {len(msgs)}건 / PDF {len(pdf_raw)}건"))
        pdf_paths, pdf_hash = filter_new_pdfs(pdf_raw, known)
        _dd = len(getattr(filter_new_pdfs, "last_dropped", []))
        import domestic_filter
        log.append(("국내 종목 리포트 제외", f"{len(domestic_filter.SKIPPED)}건 (다운로드 전/후 단서로 걸러냄)"))
        log.append(("텔레그램", f"OK 메시지 {len(msgs)}건 / 새 PDF {len(pdf_paths)}건 (이미 처리한 PDF {len(pdf_raw) - len(pdf_paths) - _dd}건, 제목 유사 중복 {_dd}건 제외)"))
    except Exception as e:
        msgs = []
        log.append(("텔레그램", f"실패: {type(e).__name__}: {str(e)[:80]}"))
        traceback.print_exc()
    for m in msgs:
        score, reason, hint = score_text(m["내용"], tickers)
        if reason is None and len(m["내용"].strip()) < 30:
            reason = "너무 짧은 메시지"
        m.update({"점수": score, "분류힌트": hint, "후보": "N" if reason else "Y", "제외사유": reason or ""})
    msgs.sort(key=lambda m: (m["후보"] != "Y", -m["점수"]))
    for n, m in enumerate(msgs, 1):
        tgs.append({"ID": f"T{n}", **m})
    if pdf_paths:
        pdf_rows, pdf_body = triage_pdfs(pdf_paths)
        for n, r in enumerate(pdf_rows, 1):
            r["ID"] = f"P{n}"
        log.append(("PDF 선별", f"전체 {len(pdf_rows)}건 중 정독대상 {sum(r['정독대상'] == 'Y' for r in pdf_rows)}건 (본문 추출)"))

    # 4) 주가
    try:
        if os.environ.get("STOCKS_ON") == "1":
            stocks = collect_stock_prices()
            log.append(("주가", f"OK {len(stocks)}종목"))
        else:
            stocks = []
            log.append(("주가", "꺼짐(STOCKS_ON=1 로 켬)"))
    except Exception as e:
        stocks = []
        log.append(("주가", f"실패: {e}"))

    # 5) 파일 생성
    excel_path = os.path.join(DOWNLOAD_DIR, f"{date_label}_투자데이터_통합.xlsx")
    txt_path = os.path.join(DOWNLOAD_DIR, "00_후보목록.txt")
    write_workbook(excel_path, window, log, arts, tgs, yts, pdf_rows, pdf_body, stocks)
    write_candidate_txt(txt_path, window, arts, tgs, yts, pdf_rows, stocks)
    bodies_path = os.path.join(DOWNLOAD_DIR, "01_후보본문.txt")
    write_candidate_bodies(bodies_path, window, tgs, yts, pdf_body, arts)
    cand = lambda rows: sum(r.get("후보") == "Y" for r in rows)
    print(f"\n📊 기사 {len(arts)}(후보 {cand(arts)}) | 텔레그램 {len(tgs)}(후보 {cand(tgs)}) | "
          f"유튜브 {len(yts)} | PDF {len(pdf_rows)}")

    if not (arts or tgs or yts or pdf_rows):
        print("❌ 수집된 데이터가 전혀 없습니다 (모든 수집기 실패 가능).")
        sys.exit(1)
    if notion_test:
        import notion_archive
        rows = notion_archive.build_rows(arts, tgs, yts, pdf_rows, pdf_body, pdf_links)
        print(f"🗂️ Notion 시험 저장: {notion_archive.upload(rows, window, int(os.environ.get('NOTION_BUDGET_SEC', '1200')))}")
        return
    if not upload:
        return

    # 6) 드라이브 업로드 - 하나라도 실패하면 실행 자체를 '실패'로 표시한다 (조용한 성공 방지)
    from drive_upload import upload_to_drive_via_gas
    targets = [txt_path, bodies_path, excel_path] + ([transcript_path] if transcript_path else []) + pdf_paths
    failed, ok_pdf_hashes = [], set()
    from concurrent.futures import ThreadPoolExecutor   # PDF가 100개를 넘는 날 순차 업로드가 40분 제한에 걸린 사례(2026-11-10) -> 병렬 업로드
    core = targets[:len(targets) - len(pdf_paths)]
    for p in core:   # 핵심 파일은 먼저, 순서대로
        if not upload_to_drive_via_gas(p, folder_name):
            failed.append(os.path.basename(p))
    with ThreadPoolExecutor(max_workers=int(os.environ.get("UPLOAD_WORKERS", "4"))) as ex:
        results = list(ex.map(lambda p: (p, upload_to_drive_via_gas(p, folder_name)), pdf_paths))
    for p, ok in results:
        if ok:
            if p in pdf_hash:
                ok_pdf_hashes.add(pdf_hash[p])
        else:
            failed.append(os.path.basename(p))

    core_ok = not any(n in failed for n in (os.path.basename(txt_path), os.path.basename(excel_path)))
    if core_ok:   # 핵심 파일이 올라간 경우에만 '이미 수집함' 상태를 저장 (실패 시 다음 실행이 재시도)
        seen.add_and_save([{"링크": a["링크"], "제목": a["제목"], "_lk": a["_lk"]} for a in arts] +
                          [{"링크": y["링크"], "제목": y["제목"]} for y in yts])
    Path(PROCESSED_HASHES_FILE).write_text("\n".join(sorted(known | ok_pdf_hashes)), encoding="utf-8")
    if core_ok:
        last_run.parent.mkdir(parents=True, exist_ok=True)
        last_run.write_text(date_label)
    # 7) Notion 저장 (엑셀과 병행 중 - 실패해도 드라이브 결과는 유지, 경고만 남김)
    if os.environ.get("NOTION_API_KEY"):
        try:
            import notion_archive
            rows = notion_archive.build_rows(arts, tgs, yts, pdf_rows, pdf_body, pdf_links)
            print(f"🗂️ Notion: {notion_archive.upload(rows, window, int(os.environ.get('NOTION_BUDGET_SEC', '1200')))}")
            try:   # 요약 대상: 방금 노션에 만든 뉴스의 제목·본문 앞부분을 한 파일로 드라이브에 올린다 (Claude 예약 작업이 읽어 요약)
                if notion_archive.CREATED:
                    import json
                    from datetime import datetime
                    from drive_upload import upload_to_drive_via_gas
                    sp = os.path.join(DOWNLOAD_DIR, f"{date_label}_요약대상_{datetime.now():%H%M}.txt")
                    with open(sp, "w", encoding="utf-8") as f:
                        json.dump({"date": date_label, "items": notion_archive.CREATED}, f, ensure_ascii=False)
                    print(f"📝 요약 대상 {len(notion_archive.CREATED)}건 -> {os.path.basename(sp)}")
                    upload_to_drive_via_gas(sp, folder_name)
            except Exception as e:
                print(f"::warning title=요약 대상 파일 실패::{type(e).__name__}: {str(e)[:300]}")
            keep_days = int(os.environ.get("NOTION_RETAIN_DAYS", "3"))
            if keep_days > 0:   # 0 이면 자동 정리 끔
                print(f"🧹 Notion 정리: {notion_archive.purge_old(keep_days)}")
        except Exception as e:
            print(f"::warning title=Notion 저장 실패::{type(e).__name__}: {str(e)[:500]}")
            traceback.print_exc()
    if failed:
        print(f"\n❌ 업로드 실패 {len(failed)}건: {failed}")
        if not core_ok:   # 핵심 파일(후보목록·엑셀) 실패만 '실행 실패'. PDF 몇 개 실패는 해시를 기록하지 않아 다음 실행이 다시 올린다.
            sys.exit(1)
        print("⚠️ 핵심 파일은 업로드됨 - 실패한 PDF는 다음 실행에서 재시도")
    print(f"\n✅ 완료: {folder_name}")


if __name__ == "__main__":
    main()
