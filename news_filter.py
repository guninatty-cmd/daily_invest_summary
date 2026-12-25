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
# 2026-12 추가: 국내 정책·행사·지역·연예/스포츠·분양 광고 등 관심 밖 패턴 (미국 단서가 있어도 제외)
_NOISE = re.compile(r"지방\s?이전|공론화|시민참여단|신규 원전|원전 (?:건설|확대|추가|공론)|수능|입시|교육감|"
                    r"\d[\d,]*\s?(?:가구|세대).{0,12}(?:분양|공급)|내달 분양|분양 (?:공고|예정)|모델하우스|"
                    r"수상|시상|협약|MOU|개최|발대식|출범식|포럼|세미나|캠페인|워크숍|결과발표회|성과공유회|진로교육|박람회|엑스포|"
                    r"바둑|축구|농구|배구|프로농구|KBO|셰플러|연예|배우 |아나운서|맛집|레시피|여행지|"
                    r"청년.{0,6}(?:지원|아카데미)|K뉴딜|오세훈|지자체|시의회|도의회|구청|군수|시장 후보|"
                    r"로또|당첨금|췌장암|암 신호|건강검진|"
                    r"(?:아파트|오피스텔).{0,8}\d[\d,]*\s?(?:가구|세대)|노조|파업|경기도|서울시|부산시|대구시|충북|충남|전북|경남|경북|국가계획")
# 기사 성격이 투자와 무관한 것: 운세·칼럼·서평·미담·기부·국내 통상 일정·소비 트렌드 등
_JUNK = re.compile(r"올리브영|K뷰티|매장 오픈|오늘의 운세|운세|띠별|별자리|북스&|책마을|토요칼럼|경제읽기|호모 인베스티쿠스|[가-힣]{2,4}의 [가-힣]+ 칼럼|\d면\b|조간|"
                   r"광복회|온기|나눔터|기부|후원|성금|봉사|전달식|독도|영유권|브렉시트|빅뱅|우주론|"
                   r"비관세장벽|통상본부장|무역협정|\bFTA\b|암참|한미 관세|대미투자 1호|"
                   r"에브리타임|냉동김밥|정관장|풀무원|동탄百|명품매출|백화점|코스트코|맛집|"
                   r"국민연금 왜|재경부|한은 반발|공공 AI인프라|AI 실험실|피지컬AI 밸리|SNS 무한 스크롤")
_US = re.compile(r"美|미국|뉴욕|월가|나스닥|다우|S&P|필라델피아|연준|FOMC|파월|베선트|러트닉|트럼프|국채|달러|"
                 r"엔비디아|애플|마이크론|테슬라|구글|알파벳|아마존|메타\b|마이크로소프트|MS\b|오픈AI|앤트로픽|팔란티어|브로드컴|AMD|인텔|오라클|퀄컴|넷플릭스|스페이스X|TSMC|버핏|버리|젠슨 황|CES")
_MINE = re.compile(r"예금금리|대출금리|연체율|청약|분양|아파트|검단|집값|전세|월세|주담대|주택담보|특례대출|디딤돌|버팀목|재건축|재개발|부동산|주택|양도세|취득세|종부세|재산세|보유세|상속|증여|"
                   r"세액공제|소득공제|연말정산|ISA|연금저축|퇴직연금|육아휴직|육아|출산|신생아|기준금리|한은|한국은행")
_DOMESTIC = re.compile(r"코스피|코스닥|韓|한국|국내|국산|토종|삼전|닉스|삼성|SK|LG|현대|기아|롯데|한화|포스코|네이버|카카오|두산|HD|GS|CJ|LS|KT|"
                       r"증권|자산운용|운용사|은행|금융지주|금융그룹|신한|우리금융|하나금융|KB|농협|보험|카드사|저축은행|새마을금고|금감원|금융위|공정위|개미|동학")
_POLITICS = re.compile(r"탄핵|국힘|국민의힘|민주당|與|野|특검|검찰|검사|경찰|법원|헌재|국회|총리실|대통령실|靑|의원|장관|선거|시국선언")
_GLOBAL = re.compile(r"반도체|D램|HBM|낸드|파운드리|AI|인공지능|데이터센터|로봇|휴머노이드|원전|원자력|SMR|전력|전력망|양자|우주|위성|배터리|전기차|자율주행|"
                     r"환율|엔화|위안|유가|원유|금값|구리|원자재|금리|물가|인플레|고용|관세|수출|무역|中|중국|日|일본|유럽|EU|대만|ETF|비트코인|증시|IPO|빅테크")


# 2026-12-22: 직접적인 미국 주식 기사만 남긴다. 한국은행·청약·부동산·세금·국내 종목/정책은 제외.
_US_STRONG = re.compile(r"뉴욕|월가|나스닥|다우|S&P|필라델피아|연준|FOMC|파월|베선트|"
                        r"엔비디아|애플|마이크론|테슬라|구글|알파벳|아마존|메타\b|마이크로소프트|MS\b|오픈AI|앤트로픽|팔란티어|브로드컴|AMD|인텔|오라클|퀄컴|넷플릭스|스페이스X|TSMC|버핏|젠슨 황|CES|"
                        r"미국 (?:증시|주식|국채|금리|물가|고용|CPI|PCE|상원|하원)|美 (?:증시|주식|국채|금리|물가|고용|CPI|PCE|상원|하원)|국채금리|PCE|CPI")
_US_WEAK = re.compile(r"美|미국|트럼프|러트닉|달러|국채")


def is_relevant(title: str) -> bool:
    if _ALWAYS_DROP.search(title) or _NOISE.search(title) or _JUNK.search(title) or _MINE.search(title):
        return False
    if _US_STRONG.search(title):
        return True
    # 약한 단서(美·미국·달러…)는 국내 종목·정치 기사가 아닐 때만
    if _US_WEAK.search(title):
        return not (_DOMESTIC.search(title) or _POLITICS.search(title))
    return False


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


CROSS = 0.20
THRESHOLD = 0.20   # 0.30→0.20: 같은 사건을 다르게 쓴 제목도 한 묶음으로 (오늘 데이터 기준 227→약 190묶음)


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


# 텔레그램 '소중한추억.' 채널의 라벨형 제목(예: '은행 / 산업분석'): 국내 종목·업종·국내 증권사 일일 라벨만 제외하고 글로벌·미국·환율·채권 등은 남긴다
_LABEL_DROP = re.compile(r"한미글로벌|053690|HL D&I|KB금융|^SK\b|하이트진로|쏘카|제주항공|이노뎁|대성산업|삼성전자|바오산|"
                         r"보험|건설|부동산|기계|인터넷|게임|SW|유진투자증권|KB증권|국내증시|외국인 \d+일|^(?:은행)\b")
# 국내 증권사 PDF 중 국내 업종·시황·종목 리포트 (제목에 미국 단서가 있으면 남긴다)
_PDF_DROP = re.compile(r"국내|KOSPI|코스피|코스닥|KRX|마감\s?시황|Morning|모닝|Daily|데일리|일일 리포트|보험|은행|여전채|국고|건설|철강|조선|자동차|담배|음식료|"
                       r"화장품|미용|엔터|인터넷|게임|통신|지주|고용동향|기업경영분석|외국인|ELW|리츠|REIT|플랫폼산업|한미글로벌|한화|KB금융|HD현대|LS|자화전자|디앤디파마텍")


# 채권·신흥국 위주 텔레그램 (미국 주식 투자와 거리가 먼 것). 국채금리·10년물 같은 거시 지표는 남긴다
_BOND_EM = re.compile(r"채권|회사채|하이일드|크레딧|FICC|고정소득|신흥|이머징|\bEM\b|브라질|인도(?![가-힣]*[을를에서])|인도네시아|멕시코|터키|남아공|베트남|중남미|아르헨티나")


# 소중한추억. 라벨 중 국내 개별종목·국내 업종·국내 시황·쇼핑 라벨
_DOM_SECTOR = (r"자동차|건설|철강|조선|보험|은행|증권|인터넷|게임|통신|유틸리티|음식료|담배|엔터|화장품|미용|플랫폼|제약|바이오|지주|상사|"
               r"스몰캡|방위산업|이차전지|IT중소형주|농자재|산업재|자본재|화학|전력기기|부품|전지|소프트웨어|디지털 트윈|방사성|전기전자\]|IBKS|NH투자|키움 모닝|"
               r"비상장|ETP|기업경영분석|고용동향|국내|한국|대한민국|KOSPI|KRX|코스피|코스닥|마감 ?시황|쿠팡|핫딜|VAULT|웹사이트")
_GLOBAL_CUE = re.compile(r"글로벌|해외|미국|\bUS\b|Global|GLOBAL|월가|매크로|FX|외환|원자재|유가|중국|CES|ESS|Tesla|반도체|AI|데이터센터|Nasdaq|S&P")
_DOM_LABEL = re.compile(_DOM_SECTOR + r"|\b\d{6}\b")


# 원자재(금 제외) 텔레그램
_COMMOD = re.compile(r"원자재|비철금속|에너지 선물|국제유가|유가|원유|WTI|브렌트|천연가스|구리|니켈|알루미늄|철광석|곡물|농산물|원당|커피 선물|리튬 가격|은 (?:가격|시세)|백금|팔라듐")
_GOLD = re.compile(r"금(?![가-힣])|골드|\bGold\b|\bGOLD\b|금값|금 ?(?:시세|가격)|XAU")


def _dom_label(title: str) -> bool:
    """국내 주식·업종 라벨이면 True. 글로벌 단서(미국·글로벌·반도체 등)가 있으면 국내 키워드가 있어도 남긴다."""
    t = title.strip()
    if _GLOBAL_CUE.search(t):
        return bool(re.search(r"\b\d{6}\b|KOSPI|KRX|코스피|국내|한국 시장|한화 주간|마감 ?시황", t)) and not re.search(r"글로벌|해외|미국|US ", t)
    if _DOM_LABEL.search(t):
        return True
    # 슬래시 없이 괄호 하나만 있는 종목명 라벨 (예: [LG이노텍], [금호석유화학])
    return bool(re.fullmatch(r"\[[^\]/]+\]", t))


def _keep_other(r: dict) -> bool:
    """뉴스 외 구분의 국내 위주 항목을 거른다. True 면 남긴다."""
    kind, src, title = r["구분"], r.get("출처", ""), r["제목"]
    if kind == "텔레그램" and src == "소중한추억.":
        return not (_LABEL_DROP.search(title) or _BOND_EM.search(title) or _dom_label(title)
                    or (_COMMOD.search(title) and not _GOLD.search(title)))
    if kind == "텔레그램" and src == "한국경제":
        return False   # 한국경제 기사 링크 채널: 뉴스 수집(기사_리서치)과 겹치고 국내 종목이 대부분이라 노션 업로드에서 뺀다
    if kind == "PDF":
        if _BOND_EM.search(title) or (_COMMOD.search(title) and not _GOLD.search(title)):
            return False
        return bool(_US.search(title)) or not _PDF_DROP.search(title)
    if kind == "영상":
        if _NOISE.search(title) or _BOND_EM.search(title) or (_COMMOD.search(title) and not _GOLD.search(title)):
            return False
        return is_relevant(title)
    if kind in ("영상", "텔레그램") and (_NOISE.search(title) or _JUNK.search(title)):
        return False
    if kind == "텔레그램" and _BOND_EM.search(title):
        return False
    if kind == "텔레그램" and _COMMOD.search(title) and not _GOLD.search(title):
        return False
    return True


def refine(rows: list[dict]) -> tuple[list[dict], str]:
    """뉴스 행만 거르고 묶는다. 대표 행에 '보도수'(언론사 수)를 붙이고, 보도가 많은 순으로 앞에 둔다."""
    news = [r for r in rows if r["구분"] == "뉴스"]
    others_all = [r for r in rows if r["구분"] != "뉴스"]
    others = [r for r in others_all if _keep_other(r)]
    # PDF·영상: 같은 주제는 한 건만 남긴다 (제목이 비슷한 것끼리 묶어 대표 하나)
    dup = 0
    for kind in ("PDF", "영상"):
        sub = [r for r in others if r["구분"] == kind]
        if len(sub) > 1:
            reps = [g[0] for g in cluster(sub, 0.2 if kind == "영상" else 0.35)]
            dup += len(sub) - len(reps)
            keep_ids = {id(r) for r in reps}
            others = [r for r in others if r["구분"] != kind or id(r) in keep_ids]
    kept = [r for r in news if is_relevant(r["제목"])]
    reps = []
    def _rel(r):
        return {"구분": r["구분"], "출처": r.get("출처", ""), "제목": r["제목"], "링크": r.get("링크", "")}
    for group in cluster(kept):
        reps.append({**group[0], "보도수": len({_outlet(r) for r in group}),
                     "관련": [_rel(r) for r in group[1:] if r.get("링크")]})
    # 뉴스·텔레그램·영상 사이 같은 사건: 뉴스(없으면 가장 본문 긴 것) 한 건으로 합치고 '함께'에 나온 곳을 남긴다
    # '소중한추억.' 채널은 제목이 '매크로 / 산업전략' 같은 라벨뿐이라 제목으로는 같은 사건을 알 수 없어 합치지 않는다
    mergeable = lambda r: r["구분"] == "텔레그램" and r["출처"] != "소중한추억."   # 영상은 유튜브 탭에서 따로 본다
    pool = reps + [r for r in others if mergeable(r)]
    merged, absorbed = [], 0
    for group in cluster(pool, CROSS):
        news_in = [r for r in group if r["구분"] == "뉴스"]
        lead = max(news_in, key=lambda r: len(r.get("본문") or "")) if news_in else group[0]
        if news_in and len(lead.get("본문") or "") < 200:   # 대표 기사 본문을 못 받았으면 같은 사건을 다룬 다른 기사 본문을 쓴다
            alt = max((r for r in group if r is not lead and len(r.get("본문") or "") >= 200), key=lambda r: len(r["본문"]), default=None)
            if alt:
                lead = {**lead, "본문": alt["본문"], "본문출처": "다른 기사", "본문MD": alt.get("본문MD")}
        rest = [r for r in group if r is not lead]
        if rest:
            absorbed += len(rest)
            rel = list(lead.get("관련", []))
            for r in rest:
                if r["구분"] == "뉴스":
                    rel.append(_rel(r))
                    rel.extend(r.get("관련", []))
                elif r.get("링크"):
                    rel.append(_rel(r))
            seen_l, uniq = {lead.get("링크", "")}, []
            for x in rel:
                if x["링크"] and x["링크"] not in seen_l:
                    seen_l.add(x["링크"])
                    uniq.append(x)
            lead = {**lead, "함께": [(r["구분"], r["출처"]) for r in rest],
                    "관련": uniq[:12],
                    "보도수": (lead.get("보도수") or 1) + len({_outlet(r) for r in rest})}
        merged.append(lead)
    others = [r for r in others if not mergeable(r)] + [r for r in merged if r["구분"] in ("텔레그램", "영상")]
    reps = [r for r in merged if r["구분"] == "뉴스"]
    reps.sort(key=lambda r: -r["보도수"])
    note = (f"뉴스 {len(news)}건 → 관심 밖 {len(news) - len(kept)}건 제외 → 비슷한 기사 묶어 {len(reps)}건"
            f" / 텔레그램·PDF·영상 {len(others_all)}건 중 관심 밖·중복 {len(others_all) - len(others)}건 제외(같은 주제 {dup}건 포함)"
            f" / 뉴스·텔레그램·영상 같은 사건 {absorbed}건 합침")
    return reps + others, note


def export_rules(path="filter_rules.json"):
    """관심 밖 규칙의 원본(이 파일)을 JSON 으로 내보낸다. 대시보드는 sync_rules.py 로 이 값을 받아 쓴다."""
    import json
    d = {"drop": _ALWAYS_DROP, "noise": _NOISE, "junk": _JUNK, "mine": _MINE, "us_strong": _US_STRONG,
         "us_weak": _US_WEAK, "domestic": _DOMESTIC, "politics": _POLITICS}
    json.dump({k: v.pattern for k, v in d.items()}, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    export_rules()
