"""
Notion 에 올릴 뉴스를 고르고(관심 범위 밖 제외), 같은 사건을 다룬 기사를 하나로 묶는다.
엑셀(투자데이터_통합.xlsx)에는 영향이 없다. 원본은 모두 엑셀에 남는다.
리서치·PDF·영상·텔레그램은 건드리지 않는다.
"""
import math
import re
from collections import Counter
from urllib.parse import urlsplit

# 순서대로 판정한다: 항상 제외 → 미국 단서 → 내 관심(부동산·세금) → 국내·정치 제외 → 글로벌·산업 → 나머지 제외
_ALWAYS_DROP = re.compile(r"^\s*(사설|기고|포토|인사|부고|게시판|알림)\b|\[(사설|기고|포토|인사|부고)\]|취재수첩|테헤란로|골프|KLPGA|LPGA|프로야구|K리그|올림픽|불륜|지지율")
_US = re.compile(r"美|미국|뉴욕|월가|나스닥|다우|S&P|필라델피아|연준|FOMC|파월|베선트|러트닉|트럼프|국채|달러|"
                 r"엔비디아|애플|마이크론|테슬라|구글|알파벳|아마존|메타\b|마이크로소프트|MS\b|오픈AI|앤트로픽|팔란티어|브로드컴|AMD|인텔|오라클|퀄컴|넷플릭스|스페이스X|TSMC|버핏|버리|젠슨 황|CES")
_MINE = re.compile(r"청약|분양|아파트|검단|집값|전세|월세|주담대|주택담보|특례대출|디딤돌|버팀목|재건축|재개발|부동산|주택|양도세|취득세|종부세|재산세|보유세|상속|증여|"
                   r"세액공제|소득공제|연말정산|ISA|연금저축|퇴직연금|육아휴직|육아|출산|신생아|기준금리|한은|한국은행")
_DOMESTIC = re.compile(r"코스피|코스닥|韓|한국|국내|국산|토종|삼전|닉스|삼성|SK|LG|현대|기아|롯데|한화|포스코|네이버|카카오|두산|HD|GS|CJ|LS|KT|"
                       r"증권|자산운용|운용사|은행|금융지주|금융그룹|신한|우리금융|하나금융|KB|농협|보험|카드사|저축은행|새마을금고|금감원|금융위|공정위|개미|동학")
_POLITICS = re.compile(r"탄핵|국힘|국민의힘|민주당|與|野|특검|검찰|검사|경찰|법원|헌재|국회|총리실|대통령실|靑|의원|장관|선거|시국선언")
_GLOBAL = re.compile(r"반도체|D램|HBM|낸드|파운드리|AI|인공지능|데이터센터|로봇|휴머노이드|원전|원자력|SMR|전력|전력망|양자|우주|위성|배터리|전기차|자율주행|"
                     r"환율|엔화|위안|유가|원유|금값|구리|원자재|금리|물가|인플레|고용|관세|수출|무역|中|중국|日|일본|유럽|EU|대만|ETF|비트코인|증시|IPO|빅테크")


def is_relevant(title: str) -> bool:
    if _ALWAYS_DROP.search(title):
        return False
    if _US.search(title) or _MINE.search(title):
        return True
    if _DOMESTIC.search(title) or _POLITICS.search(title):
        return False
    return bool(_GLOBAL.search(title))


def _grams(text: str) -> Counter:
    g = Counter()
    for word in re.findall(r"[가-힣A-Za-z0-9一-龥]+", text):
        g.update(word[i:i + 2].lower() for i in range(max(1, len(word) - 1)))
    return g


def _vectors(texts: list[str]) -> list[dict]:
    counts = [_grams(t) for t in texts]
    df = Counter(k for c in counts for k in c)
    n = len(texts) + 1
    out = []
    for c in counts:
        v = {k: (1 + math.log(f)) * math.log(n / df[k]) for k, f in c.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        out.append({k: x / norm for k, x in v.items()})
    return out


def _cos(a: dict, b: dict) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(k, 0.0) for k, x in a.items())


def _outlet(row: dict) -> str:
    """언론사 구분 키. 네이버 뉴스 링크는 언론사 코드로, 그 외는 도메인으로 센다."""
    u = urlsplit(row.get("링크") or "")
    m = re.search(r"/article/(?:newspaper/)?(\d{3})/", u.path)
    if "naver.com" in u.netloc and m:
        return "naver-" + m[1]
    return u.netloc.replace("www.", "") or row.get("출처", "")


THRESHOLD = 0.30


def cluster(rows: list[dict], threshold: float = THRESHOLD) -> list[list[dict]]:
    """제목+본문 앞부분이 비슷한 기사를 묶는다. 각 묶음의 첫 항목이 대표(본문이 가장 긴 기사 우선)."""
    order = sorted(range(len(rows)), key=lambda i: -len(rows[i].get("본문") or ""))
    title = _vectors([r["제목"] for r in rows])
    body = _vectors([(r.get("본문") or "")[:600] for r in rows])
    groups: list[list[int]] = []
    for i in order:
        best, score = None, threshold
        for g in groups:
            lead = g[0]
            t = _cos(title[i], title[lead])
            s = 0.5 * t + 0.5 * _cos(body[i], body[lead]) if body[i] and body[lead] else t
            if s >= score:
                best, score = g, s
        if best is None:
            groups.append([i])
        else:
            best.append(i)
    return [[rows[i] for i in g] for g in groups]


def refine(rows: list[dict]) -> tuple[list[dict], str]:
    """뉴스 행만 거르고 묶는다. 대표 행에 '보도수'(언론사 수)를 붙이고, 보도가 많은 순으로 앞에 둔다."""
    news = [r for r in rows if r["구분"] == "뉴스"]
    others = [r for r in rows if r["구분"] != "뉴스"]
    kept = [r for r in news if is_relevant(r["제목"])]
    reps = []
    for group in cluster(kept):
        reps.append({**group[0], "보도수": len({_outlet(r) for r in group})})
    reps.sort(key=lambda r: -r["보도수"])
    note = f"뉴스 {len(news)}건 → 관심 밖 {len(news) - len(kept)}건 제외 → 비슷한 기사 묶어 {len(reps)}건"
    return reps + others, note
