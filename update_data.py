# -*- coding: utf-8 -*-
"""
동해시 의료기관 운영현황 데이터 갱신 (GitHub Actions 에서 10분마다 실행)

- er.json        : 응급실 실시간 가용병상 (동해·삼척·강릉 + 원거리 이송: 원주세브란스기독·춘천성심)  → 매 실행
- pharmacy.json  : 약국 목록·운영시간·좌표                  → 하루 1회
- hospital.json  : 병·의원 목록·운영시간·좌표·진료과목       → 하루 1회

인증키: 환경변수 DATA_GO_KR_KEY (공공데이터포털 일반 인증키, Encoding)
사용 API (국립중앙의료원, 공공데이터포털 활용신청 필요)
  - 전국 약국 정보 조회 서비스
  - 전국 병·의원 찾기 서비스
  - 전국 응급의료기관 정보 조회 서비스
표준 라이브러리만 사용합니다.
"""
import http.client
import time
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
# [보안 검토] parse_xml() 에서 DTD/ENTITY 차단 후에만 사용
import xml.etree.ElementTree as ET  # nosec B405
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
KST = timezone(timedelta(hours=9))
NOW = datetime.now(KST)
SIDO = "강원특별자치도"
CITY = "동해시"
ER_CITIES = ["동해시", "삼척시", "강릉시"]      # 응급실은 인근 시까지 함께 표시
# 원거리 이송 병원: 해당 시의 응급실 중 아래 기관만 표시 (hpid: 응급의료기관 기관ID)
ER_EXTRA = {"원주시": {"A2200001": "연세대학교원주세브란스기독병원"},
            "춘천시": {"A2200013": "한림대학교춘천성심병원"}}
HOURS_EVERY_MIN = 60                           # 약국·병의원 운영시간: 60분마다 새로 받음
DAILY_EVERY_HOURS = 20                         # 진료과목·응급실 목록: 하루 1회(20시간 경과 시)

API = "https://apis.data.go.kr/B552657/"
PHARM = API + "ErmctInsttInfoInqireService/getParmacyListInfoInqire"
HOSP = API + "HsptlAsembySearchService/getHsptlMdcncListInfoInqire"
ER_RT = API + "ErmctInfoInqireService/getEmrrmRltmUsefulSckbdInfoInqire"
ER_LIST = API + "ErmctInfoInqireService/getEgytListInfoInqire"
ER_SRS = API + "ErmctInfoInqireService/getSrsillDissAceptncPosblInfoInqire"   # 중증질환자 수용가능 정보(같은 응급의료정보 서비스)
AED = API + "AEDInfoInqireService/getEgytAedManageInfoInqire"   # 활용신청: 국립중앙의료원_전국 자동심장충격기(AED) 정보 조회 서비스
# 공공 API(실시간 가용병상)에 나오지 않는 응급의료시설: E-Gen 누리집 상세 화면의 '실시간 병상정보'를 읽어 표시
#   근로복지공단동해병원은 병상을 입력하지만 '응급의료기관 외의 의료기관(응급의료시설)'이라 API에서 빠짐 (2026. 12. 12. 확인)
EGEN_IDS = {"A2200038"}
EGEN_URL = "https://www.e-gen.or.kr/egen/get_emergency_emog_detail.do"
EGEN_MAP = {"응급실일반병상": "hvec", "수술실": "hvoc", "일반중환자실": "hvicc", "일반입원실": "hvgc",
            "신생아중환자실": "hvncc", "CT": "hvctayn", "MRI": "hvmriayn", "인공호흡기": "hvventiayn",
            "혈관촬영기": "hvangioayn", "인큐베이터": "hvincuayn"}
HIST_KEEP = 36   # 응급실 병상 추이 보관 개수(10분 간격 × 36 = 6시간)

# ── 보안 설정(시큐어코딩) ──
ALLOWED_HOSTS = {"apis.data.go.kr", "www.dh.go.kr", "www.e-gen.or.kr"}   # 접속 허용 주소(그 밖의 주소·file: 등은 거부)
MAX_BYTES = 20 * 1024 * 1024                          # 응답 최대 크기(20MB): 비정상 대용량 응답 차단
MAX_PAGES = 200                                       # 페이지 반복 상한: 끝나지 않는 반복 방지

# 진료과목 코드 (병·의원 찾기 서비스 QD 파라미터)
DEPTS = [("D001", "내과"), ("D002", "소아청소년과"), ("D003", "신경과"), ("D004", "정신건강의학과"),
         ("D005", "피부과"), ("D006", "외과"), ("D008", "정형외과"), ("D009", "신경외과"),
         ("D011", "산부인과"), ("D012", "안과"), ("D013", "이비인후과"), ("D014", "비뇨의학과"),
         ("D016", "재활의학과"), ("D017", "마취통증의학과"), ("D022", "가정의학과"), ("D024", "응급의학과")]


def log(msg):
    print(datetime.now(KST).strftime("%H:%M:%S"), msg, flush=True)


def key():
    k = os.environ.get("DATA_GO_KR_KEY", "").strip()
    if not k and os.path.exists(os.path.join(BASE, "service_key.txt")):
        k = open(os.path.join(BASE, "service_key.txt"), encoding="utf-8").read().strip()
    if not k:
        sys.exit("인증키 없음: DATA_GO_KR_KEY 를 설정하세요.")
    return k if "%" in k else urllib.parse.quote(k, safe="")


KEY = key()


def check_url(url):
    """https 이면서 허용된 주소만 접속(경로 조작·신뢰되지 않은 주소 접속 방지)"""
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or u.hostname not in ALLOWED_HOSTS:
        raise ValueError(f"허용되지 않은 주소: {u.scheme}://{u.hostname}")
    return url


def read_limited(r):
    data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("응답이 너무 큼(20MB 초과)")
    return data


def parse_xml(data):
    """외부 XML 안전 파싱: DTD·엔티티 선언이 있으면 거부(XXE·엔티티 폭탄 방지, 공공 API 응답에는 쓰이지 않음)"""
    head = data[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in data.upper():
        raise ValueError("허용되지 않는 XML(DTD/ENTITY 포함)")
    # [보안 검토] 위에서 DTD/ENTITY 차단 후 파싱
    return ET.fromstring(data)  # nosec B314


T0 = time.monotonic()      # 실행 시작 시각: 공공데이터가 느린 날 10분 제한에 걸려 응급실 갱신까지 끊기지 않게 시간 예산 관리
BUDGET_RETRY = 360        # 6분이 지나면 재시도하지 않음
BUDGET_EXTRA = 240        # 4분이 지나면 선택 기능(공급부족·중증질환·보건소 등)은 건너뜀


def elapsed():
    return time.monotonic() - T0


def call(url, params):
    q = urllib.parse.urlencode(params)
    full = check_url(f"{url}?serviceKey={KEY}&{q}")
    # 공공데이터포털이 연결을 끊거나 늦게 답할 때가 있어 잠깐 쉬고 2번 더 시도(4xx 같은 요청 오류는 바로 중단)
    for n in range(3):
        try:
            # [보안 검토] check_url 로 https·허용 주소만 통과
            with urllib.request.urlopen(full, timeout=20) as r:  # nosec B310
                root = parse_xml(read_limited(r))
            break
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError) as e:
            if n == 2 or elapsed() > BUDGET_RETRY:
                raise
            log(f"  공공데이터 응답 없음, {3 + n * 5}초 뒤 다시 시도({n + 1}/2): {str(e)[:60]}")
            time.sleep(3 + n * 5)
    code = (root.findtext(".//resultCode") or "").strip()
    if code and code != "00":
        raise RuntimeError(f"API 오류 {code}: {root.findtext('.//resultMsg')}")
    total = int(root.findtext(".//totalCount") or 0)
    items = [{c.tag: (c.text or "").strip() for c in it} for it in root.iter("item")]
    return total, items


def call_all(url, params, rows=100):
    items, page, total = [], 1, None
    while True:
        total, got = call(url, dict(params, pageNo=page, numOfRows=rows))
        items += got
        if not got or len(items) >= total:
            break
        page += 1
        if page > MAX_PAGES:
            raise RuntimeError(f"페이지 수 상한({MAX_PAGES}) 초과 — 응답 이상으로 중단")
    if total and len(items) != total:
        raise RuntimeError(f"건수 불일치 totalCount={total}, 수신={len(items)}")
    return items


def read(name):
    try:
        with open(os.path.join(BASE, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def write(name, doc):
    fd, tmp = tempfile.mkstemp(dir=BASE, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, os.path.join(BASE, name))


def stamp():
    return NOW.strftime("%Y-%m-%d %H:%M")


def coord(i, p):
    """좌표는 숫자이고 국내 범위일 때만 저장(잘못된 값 검증)"""
    try:
        lat, lon = float(i["wgs84Lat"]), float(i["wgs84Lon"])
    except (KeyError, ValueError, TypeError):
        return p
    if 33 <= lat <= 39 and 124 <= lon <= 132:
        p["lat"], p["lon"] = round(lat, 6), round(lon, 6)
    return p


def hours(i):
    t = {}
    for k in range(1, 9):
        s, c = i.get(f"dutyTime{k}s"), i.get(f"dutyTime{k}c")
        if s and c and s.isdigit() and c.isdigit() and len(s) <= 4 and len(c) <= 4:   # 시각은 숫자 4자리만
            t[str(k)] = [s.zfill(4), c.zfill(4)]
    return t


def age(name):
    doc = read(name)
    if not doc or not doc.get("items"):
        return None
    try:
        return NOW - datetime.strptime(doc["updated"], "%Y-%m-%d %H:%M").replace(tzinfo=KST)
    except Exception:
        return None


def due_hours(name):
    a = age(name)
    return a is None or a >= timedelta(minutes=HOURS_EVERY_MIN - 5) or "--daily" in sys.argv


def due(name):
    doc = read(name)
    if not doc or not doc.get("items"):
        return True
    try:
        last = datetime.strptime(doc.get("dept_updated", doc["updated"]), "%Y-%m-%d %H:%M").replace(tzinfo=KST)
    except Exception:
        return True
    return NOW - last >= timedelta(hours=DAILY_EVERY_HOURS) or "--daily" in sys.argv


def fetch_list(url):
    for sido in (SIDO, "강원도"):     # 등록 상태에 따라 둘 중 하나로 조회됨
        items = call_all(url, {"Q0": sido, "Q1": CITY})
        if items:
            return items, sido
    return [], SIDO


def update_pharmacy():
    items, _ = fetch_list(PHARM)
    out = [coord(i, {"id": i.get("hpid", ""), "name": i["dutyName"],
                     "addr": " ".join(i.get("dutyAddr", "").split()),
                     "tel": i.get("dutyTel1", ""), "t": hours(i)})
           for i in items if i.get("dutyName")]
    if not out:
        raise RuntimeError("약국 0건")
    out.sort(key=lambda p: p["name"])
    write("pharmacy.json", {"updated": stamp(), "items": out})
    log(f"약국 {len(out)}곳")


def update_hospital():
    items, sido = fetch_list(HOSP)
    if not items:
        raise RuntimeError("병·의원 0건")
    depts = {}
    old = read("hospital.json") or {}
    if not due("hospital.json") and old.get("items"):
        # 진료과목은 하루 1회만 새로 조회 (그 사이에는 이전 결과 재사용)
        depts = {h.get("id"): h.get("d", []) for h in old["items"]}
        prev_day = old.get("dept_updated", old.get("updated", ""))
    else:
        prev_day = None
    for code, name in (DEPTS if prev_day is None else []):
        try:
            for i in call_all(HOSP, {"Q0": sido, "Q1": CITY, "QD": code}):
                depts.setdefault(i.get("hpid"), []).append(name)
        except Exception as e:
            log(f"진료과목 {name} 조회 실패(건너뜀): {e}")
    out = []
    for i in items:
        if not i.get("dutyName"):
            continue
        p = {"id": i.get("hpid", ""), "name": i["dutyName"], "div": i.get("dutyDivNam", ""),
             "addr": " ".join(i.get("dutyAddr", "").split()), "tel": i.get("dutyTel1", ""),
             "t": hours(i), "d": depts.get(i.get("hpid"), [])}
        if i.get("dutyInf"):
            p["inf"] = " ".join(i["dutyInf"].split())[:80]
        if i.get("dutyEryn") == "1":
            p["er"] = 1
        out.append(coord(i, p))
    out.sort(key=lambda p: p["name"])
    write("hospital.json", {"updated": stamp(), "dept_updated": prev_day or stamp(), "items": out})
    log(f"병·의원 {len(out)}곳")


BED_FIELDS = ["hvec", "hvs01", "hvoc", "hvicc", "hvgc", "hvidate",
              "hvctayn", "hvmriayn", "hvangioayn", "hvventiayn", "hvamyn",
              "hv28", "hvncc", "hv10", "hvincuayn"]   # 소아 응급병상, 신생아중환자실, 소아 인공호흡기, 인큐베이터


def parse_egen(html):
    """E-Gen 상세 화면 HTML에서 '실시간 병상정보' 목록만 읽어 API와 같은 항목 이름으로 바꿈. 형식이 다르면 None"""
    i = html.find("실시간 병상정보")
    if i < 0:
        return None
    j = html.find("</ul>", i)
    seg = html[i:j if j > 0 else i + 20000]
    b = {}
    for label, val in re.findall(r"<li>\s*([^<]+?)\s*<span[^>]*>\[([^\]]*)\]</span>", seg):
        k = EGEN_MAP.get(label.strip())
        if not k:
            continue
        if k.endswith("yn"):
            b[k] = "Y" if "이용가능" in val else "N1"
        else:
            m = re.match(r"\s*(-?\d+)\s*병상", val)
            if m:
                b[k] = int(m.group(1))
    if "hvec" not in b:
        return None
    b["src"] = "egen"                                  # 화면 표시: 'E-Gen 기준 HH:MM 확인'
    b["chk"] = datetime.now(KST).strftime("%Y%m%d%H%M%S")
    return b


def egen_beds(h):
    cond = json.dumps({"lat": str(h.get("lat", "")), "lon": str(h.get("lon", "")), "emoggrdcStr": "",
                       "silson24": "N", "emogdesc": "", "radius": "3", "order": "distance",
                       "currentPageNum": 1, "emogcode": h["id"], "fromAddress": None, "searchType": "map"},
                      ensure_ascii=False, separators=(",", ":"))
    full = check_url(EGEN_URL + "?" + urllib.parse.urlencode({"jsonSearchCondition": cond}))
    req = urllib.request.Request(full, headers={"User-Agent": "Mozilla/5.0 (donghae medi)"})
    # [보안 검토] check_url 로 https·허용 주소만 통과, 인증서 검증은 항상 켜 둠
    with urllib.request.urlopen(req, timeout=20, context=egen_ctx()) as r:  # nosec B310
        return parse_egen(read_limited(r).decode("utf-8", "replace"))


_AIA = {}


def egen_ctx():
    return aia_ctx(urllib.parse.urlsplit(EGEN_URL).hostname)


def aia_ctx(host, legacy=False):
    """중간 인증서를 함께 보내지 않는 서버(E-Gen·보건소 누리집)용 접속 설정.
    브라우저처럼 서버 인증서에 적힌 발급기관 주소(AIA)에서 중간 인증서를 받아 신뢰 목록에 '후보'로만 더함.
    최종 검증은 그대로(공인 루트 인증서까지 이어져야 통과) — 검증을 끄지 않음.
    legacy: 구형 암호화만 받는 서버(보건소)용으로 보안수준을 한 단계 낮춤(인증서 검증은 유지)."""
    import socket
    import ssl
    if (host, legacy) in _AIA:
        return _AIA[(host, legacy)]
    ctx = ssl.create_default_context()
    if legacy:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    try:
        # 발급기관 주소를 읽으려고 서버 인증서만 꺼내 봄. 여기서 받은 것은 믿지 않고, 실제 접속은 위 ctx로 정상 검증함
        peek = ssl.create_default_context()
        peek.check_hostname = False
        peek.verify_mode = ssl.CERT_NONE  # 인증서 '읽기'만 하는 연결(데이터 주고받지 않음)
        if legacy:
            peek.set_ciphers("DEFAULT:@SECLEVEL=1")
        with socket.create_connection((host, 443), timeout=20) as sock:
            with peek.wrap_socket(sock, server_hostname=host) as ss:
                der = ss.getpeercert(binary_form=True)
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as t:
            t.write(ssl.DER_cert_to_PEM_cert(der))
        try:
            info = ssl._ssl._test_decode_cert(t.name)  # 표준 라이브러리 내부 함수(인증서 내용 읽기만)
        finally:
            os.unlink(t.name)
        for u in info.get("caIssuers", ())[:2]:
            p = urllib.parse.urlsplit(u)
            if p.scheme not in ("http", "https") or not p.hostname:
                continue
            # [보안 검토] 받은 내용은 인증서로만 해석, 신뢰는 공인 루트로 다시 확인됨
            with urllib.request.urlopen(u, timeout=20) as r:  # nosec B310
                data = read_limited(r)
            ctx.load_verify_locations(cadata=data.decode("ascii") if data.startswith(b"-----BEGIN") else data)
    except (OSError, ValueError, ssl.SSLError) as e:
        log(f"{host} 중간 인증서 준비 실패(기본 설정으로 시도): {e}")
    _AIA[(host, legacy)] = ctx
    return ctx


def update_er(refresh_base):
    old = read("er.json") or {}
    base = {h["id"]: h for h in old.get("items", [])}
    extra_ids = {i for ids in ER_EXTRA.values() for i in ids}
    if any(i not in base or "lat" not in base[i] for i in extra_ids):
        refresh_base = True      # 원거리 이송 병원이 새로 추가된 경우 목록부터 다시 받음
    if refresh_base or not base:
        base = {}
        for city, ids in ER_EXTRA.items():
            try:
                for i in call_all(ER_LIST, {"Q0": SIDO, "Q1": city}):
                    if i.get("hpid") in ids:
                        base[i["hpid"]] = coord(i, {
                            "id": i["hpid"], "name": i.get("dutyName", ""), "city": city, "far": 1,
                            "cls": i.get("dutyEmclsName", ""), "addr": " ".join(i.get("dutyAddr", "").split()),
                            "tel": i.get("dutyTel3") or i.get("dutyTel1", "")})
            except Exception as e:      # 원거리 병원 조회 실패는 동해 인근 응급실 갱신에 영향 없음
                log(f"{city} 응급실 목록 실패(건너뜀): {e}")
        for city in ER_CITIES:
            for i in call_all(ER_LIST, {"Q0": SIDO, "Q1": city}):
                base[i.get("hpid")] = coord(i, {
                    "id": i.get("hpid"), "name": i.get("dutyName", ""), "city": city,
                    "cls": i.get("dutyEmclsName", ""), "addr": " ".join(i.get("dutyAddr", "").split()),
                    "tel": i.get("dutyTel3") or i.get("dutyTel1", "")})
    beds = {}
    for city in ER_CITIES:
        for i in call_all(ER_RT, {"STAGE1": SIDO, "STAGE2": city}):
            beds[i.get("hpid")] = ({k: i[k] for k in BED_FIELDS if i.get(k, "") != ""}, city, i)
    for city, ids in ER_EXTRA.items():
        try:
            for i in call_all(ER_RT, {"STAGE1": SIDO, "STAGE2": city}):
                if i.get("hpid") in ids:
                    beds[i["hpid"]] = ({k: i[k] for k in BED_FIELDS if i.get(k, "") != ""}, city, i)
        except Exception as e:
            log(f"{city} 응급실 병상 실패(건너뜀): {e}")
    for hpid in EGEN_IDS:
        if hpid in base and hpid not in beds:
            try:
                b = egen_beds(base[hpid])
                if b:
                    beds[hpid] = (b, base[hpid].get("city", CITY), {"dutyName": base[hpid].get("name", "")})
                    log(f"{base[hpid].get('name')} 병상: E-Gen 누리집 기준")
            except Exception as e:      # 실패하면 지금처럼 '실시간 병상 미제공'으로 표시
                log(f"E-Gen 병상 조회 실패(건너뜀): {e}")
    out = []
    # 실시간 병상을 입력하지 않는 응급실(응급실운영신고기관 등)도 목록에 포함
    for hpid, h in base.items():
        if hpid not in beds:
            out.append(dict(h, b={}, nort=1))
    for hpid, (b, city, raw) in beds.items():
        h = dict(base.get(hpid) or {"id": hpid, "name": raw.get("dutyName", ""), "city": city,
                                    "tel": raw.get("dutyTel3", "")})
        h.pop("nort", None)      # 이번 주기에 병상이 들어왔으면 이전 '미제공' 표시 해제
        for k in ("hvec", "hvs01", "hvoc", "hvicc", "hvgc", "hv28", "hvncc"):
            if k in b:
                try:
                    b[k] = int(b[k])
                except ValueError:
                    b.pop(k)
        h["b"] = b
        if hpid in extra_ids:
            h["far"] = 1
        out.append(h)
    if not out:
        raise RuntimeError("응급실 0건")
    order = {c: n for n, c in enumerate(ER_CITIES + list(ER_EXTRA))}
    out.sort(key=lambda h: (order.get(h.get("city"), 9), h["name"]))
    write("er.json", {"updated": stamp(), "items": out})
    # 병상 추이 기록 (화면의 작은 그래프용)
    hist = read("er_history.json") or {}
    hm = NOW.strftime("%H:%M")
    for h in out:
        v = h.get("b", {}).get("hvec")
        if v is None:
            continue
        arr = hist.get(h["id"], [])
        if not arr or arr[-1][0] != hm:
            arr.append([hm, v])
        hist[h["id"]] = arr[-HIST_KEEP:]
    write("er_history.json", hist)
    log(f"응급실 {len(out)}곳")


def update_aed():
    """자동심장충격기(AED) 위치. API 활용신청 전이면 실패하고 건너뜀."""
    items, _ = fetch_list(AED)
    out = []
    for i in items:
        name = i.get("org") or i.get("buildPlace") or ""
        if not name:
            continue
        p = {"name": name, "place": i.get("buildPlace", ""),
             "addr": " ".join((i.get("buildAddress") or "").split()),
             "tel": i.get("clerkTel") or i.get("managerTel") or ""}
        out.append(coord(i, p))
    if not out:
        raise RuntimeError("AED 0건")
    out.sort(key=lambda p: p["name"])
    write("aed.json", {"updated": stamp(), "items": out})
    log(f"AED {len(out)}곳")


NOTICE_URL = "https://www.dh.go.kr/health/selectBbsNttList.do?bbsNo=8&key=1918"   # 동해시 보건소 새소식 게시판


def dh_get(url):
    """보건소 누리집 읽기. 기본(안전한) 설정 → 안 되면 구형 암호화 + 중간 인증서 보완(인증서 검증은 항상 유지)."""
    import ssl
    req = urllib.request.Request(check_url(url), headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "ko"})
    try:
        # [보안 검토] check_url 통과
        with urllib.request.urlopen(req, timeout=20, context=ssl.create_default_context()) as r:  # nosec B310
            return read_limited(r)
    except (ssl.SSLError, urllib.error.URLError) as e:
        if isinstance(e, urllib.error.URLError) and not isinstance(e.reason, ssl.SSLError):
            raise
    # [보안 검토] check_url 통과, 공개 게시판 읽기 전용
    with urllib.request.urlopen(req, timeout=30, context=aia_ctx(urllib.parse.urlsplit(url).hostname, legacy=True)) as r:  # nosec B310
        return read_limited(r)


def update_notice():
    """보건소 새소식 게시판 최신 글 목록(제목·날짜·링크). 1시간에 한 번, 실패해도 무시."""
    import html as _html
    import re
    import ssl
    path = os.path.join(BASE, "notice.json")
    if os.path.exists(path):
        try:
            old = json.load(open(path, encoding="utf-8"))
            last = datetime.strptime(old["checked"], "%Y-%m-%d %H:%M").replace(tzinfo=KST)
            if NOW - last < timedelta(minutes=55):
                return
        except (KeyError, ValueError, OSError) as e:
            log(f"새소식 이전 기록 읽기 실패(새로 받음): {e}")
    raw = dh_get(NOTICE_URL)
    try:
        page = raw.decode("utf-8")
    except UnicodeDecodeError:
        page = raw.decode("euc-kr", "replace")
    items, seen = [], set()
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        m = re.search(r"<a[^>]+href=[\"']([^\"']*nttNo=(\d+)[^\"']*)[\"'][^>]*>(.*?)</a>", row, re.S | re.I)
        if not m or m.group(2) in seen:
            continue
        seen.add(m.group(2))
        title = " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", m.group(3))).split())
        title = re.sub(r"\s*(새글|새 글|NEW|첨부파일.*)$", "", title).strip()
        d = re.search(r"(20\d{2})[-./](\d{1,2})[-./](\d{1,2})", re.sub(r"<[^>]+>", " ", row[m.end():]))
        if not title:
            continue
        items.append({"no": int(m.group(2)), "title": title,
                      "date": "%s-%02d-%02d" % (d.group(1), int(d.group(2)), int(d.group(3))) if d else "",
                      # 세션값(;JSESSIONID=…)이 붙은 주소는 시간이 지나면 오류가 나므로 글 번호로 깨끗한 주소를 만듦
                      "url": "https://www.dh.go.kr/health/selectBbsNttView.do?key=1918&bbsNo=8&nttNo=" + m.group(2)})
    if not items:
        raise RuntimeError("게시글 0건(페이지 구조 변경 또는 접속 차단)")
    items.sort(key=lambda x: (x["date"], x["no"]), reverse=True)
    write("notice.json", {"checked": NOW.strftime("%Y-%m-%d %H:%M"), "board": NOTICE_URL, "items": items[:8]})
    log(f"보건소 새소식 {len(items)}건")


# ── 보건소 공지 자동 반영(휴일지킴이·심야약국 반기 명단, 보건소 내과 휴진) ─────────────────────────────
# 새 글이 올라오면 본문·첨부(한글 파일)를 읽어 duty.json에 넣음. 이름이 안 맞거나 읽기 애매하면 넣지 않고 건너뜀
# (그 경우 매일 아침 「보건소 새소식 반영 알림」이 담당자에게 알림). 처리한 글 번호는 duty.json auto_applied에 기록.
DAYMAP = {"월": 1, "화": 2, "수": 3, "목": 4, "금": 5, "토": 6, "일": 7}


def _days(txt):
    """'월요일 ~ 토요일', '월,화,수,목,금,일' → [1..7]"""
    m = re.search(r"([월화수목금토일])요?일?\s*[~∼\-]\s*([월화수목금토일])요?일?", txt)
    if m:
        a, b = DAYMAP[m.group(1)], DAYMAP[m.group(2)]
        return list(range(a, b + 1)) if a <= b else []
    seg = re.split(r"\d", txt, maxsplit=1)[0]
    return sorted({DAYMAP[c] for c in re.findall(r"([월화수목금토일])(?:요일)?\s*[,·]?", seg)})


def _times(txt):
    m = re.search(r"(\d{1,2}):(\d{2})\s*[~∼\-]\s*(\d{1,2}):(\d{2})", txt)
    return ("%02d:%s" % (int(m.group(1)), m.group(2)), "%02d:%s" % (int(m.group(3)), m.group(4))) if m else None


def _cells(row):
    return [" ".join(re.sub(r"<[^>]+>", " ", c).replace("\\", "").split()) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]


def parse_pharm_md(md, title, posted):
    """반기 명단(한글 파일을 글자로 바꾼 것) → (기간, hours 목록, badges 목록). 읽기 애매하면 ValueError."""
    md = md.replace("\\~", "~")
    m = re.search(r"\(\s*(20\d\d)\.\s*(\d{1,2})\.\s*(\d{1,2})\.?\s*~\s*(20\d\d)\.\s*(\d{1,2})\.\s*(\d{1,2})\.?\s*\)", md)
    if m:
        fr = "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3)))
        to = "%s-%02d-%02d" % (m.group(4), int(m.group(5)), int(m.group(6)))
    else:
        h = re.search(r"(20\d\d)년\s*(상|하)반기", title + " " + md)
        if not h:
            raise ValueError("적용 기간을 못 찾음")
        fr, to = (h.group(1) + "-01-01", h.group(1) + "-06-30") if h.group(2) == "상" else (h.group(1) + "-07-01", h.group(1) + "-12-31")
    half = "상반기" if fr[5:7] <= "06" else "하반기"
    yr = fr[:4]
    tag = "보건소 공지 " + posted
    hours, badges = [], []
    # 1) 일요일 휴일지킴이 표(HTML 표, 주차별 시간)
    t = re.search(r"휴일지킴이.*?<table>(.*?)</table>", md, re.S)
    if t:
        for row in re.findall(r"<tr>(.*?)</tr>", t.group(1), re.S):
            c = _cells(row)
            if len(c) < 4 or not c[0].endswith("약국"):
                continue
            weeks = {}
            for w, cell in enumerate(c[3:8], 1):
                tm = _times(cell)
                if tm:
                    weeks.setdefault(tm, []).append(w)
            if not weeks:
                raise ValueError(f"{c[0]} 일요일 시간을 못 읽음")
            for (op, cl), ws in weeks.items():
                e = {"name": c[0], "days": [7], "open": op, "close": cl, "memo": f"{yr} {half} 휴일지킴이(일요일) · {tag}", "from": fr, "to": to}
                if len(ws) < 5:
                    e["weeks"] = ws
                hours.append(e)
            badges.append({"name": c[0], "label": "휴일지킴이(일요일)", "from": fr, "to": to})
    # 2) 평일·토요일 연장 운영, 심야약국 표(마크다운 표: 약국명 | 소재지 | 전화 | 근무시간)
    for sec in re.split(r"\n(?=\*\*20\d\d년)", md):
        night = "심야" in sec[:80]
        late = ("평일" in sec[:80]) and not night
        if not (night or late):
            continue
        for line in sec.splitlines():
            c = [x.strip() for x in line.strip().strip("|").split("|")]
            if len(c) < 4 or not c[0].endswith("약국"):
                continue
            days, tm = _days(c[3]), _times(c[3])
            if not days or not tm:
                raise ValueError(f"{c[0]} 근무시간을 못 읽음: {c[3]}")
            op, cl = tm
            if night:
                wk = [x for x in days if x <= 6]
                if wk:
                    hours.append({"name": c[0], "days": wk, "mode": "add", "open": op, "close": cl, "memo": f"{yr} 심야약국 · {tag}", "from": fr, "to": to})
                if 7 in days:
                    hours.append({"name": c[0], "days": [7], "open": op, "close": cl, "memo": f"{yr} 심야약국(일요일) · {tag}", "from": fr, "to": to})
                badges.append({"name": c[0], "label": f"심야약국 {int(op[:2])}~{int(cl[:2])}시", "from": fr, "to": to})
            else:
                sat = 6 in days
                hours.append({"name": c[0], "days": days, "open": op, "close": cl, "memo": f"{yr} 평일{'·토요일' if sat else ''} 야간 운영 · {tag}", "from": fr, "to": to})
                badges.append({"name": c[0], "label": f"{'평일·토' if sat else '평일'} {int(cl[:2])}시까지", "from": fr, "to": to})
    if not hours:
        raise ValueError("명단 표를 못 찾음")
    return fr, to, hours, badges


def parse_closure(text, title, posted):
    """보건소 내과 휴진 안내 본문 → notes 1줄. 날짜를 못 찾으면 ValueError."""
    m = re.search(r"(20\d\d)년\s*(\d{1,2})월", title)
    if not m:
        raise ValueError("제목에 연·월이 없음")
    y, mo = int(m.group(1)), int(m.group(2))
    days, cur = [], mo
    # 「1월 8일(금)」「8일(금)」「2027. 1. 8.(금)」「1. 8.(금)」 모두 읽고, 다른 달 날짜는 뺌
    pat = r"(?:(?:20\d\d\.\s*)?(\d{1,2})\.\s*(\d{1,2})\.?|(?:(\d{1,2})월\s*)?(?<!\d)(\d{1,2})일)\s*\(\s*([월화수목금토일])\s*\)"
    for a, b, c, e, w in re.findall(pat, text):
        mm, dd = (int(a), int(b)) if a else (int(c) if c else cur, int(e))
        cur = mm
        if mm == mo and 1 <= dd <= 31 and (dd, w) not in days:
            days.append((dd, w))
    if not days:
        raise ValueError("휴진 날짜를 못 찾음")
    rng = re.search(r"(\d{1,2})일\s*\([월화수목금토일]\)\s*[~∼\-]\s*(?:\d{1,2}월\s*)?(\d{1,2})일\s*\([월화수목금토일]\)", text)
    shown = f"{days[0][0]}일({days[0][1]})~{days[-1][0]}일({days[-1][1]})" if rng and len(days) == 2 else "·".join(f"{d}일({w})" for d, w in days)
    last = max(d for d, _ in days)
    return {"name": "동해시보건소", "tab": "hp", "to": "%d-%02d-%02d" % (y, mo, last),
            "text": f"{mo}월 내과 휴진: {shown} — 휴진일에는 내과 진료·검사 및 예방접종이 어렵습니다. "
                    f"자세한 내용은 보건소 공지({posted})를 확인하세요. 문의: 보건소 민원실 033-530-2417"}


def _detail(page, url):
    """글 본문(글자)과 첨부 파일 주소 목록"""
    import html as _html
    text = " ".join(_html.unescape(re.sub(r"<(script|style)[^>]*>.*?</\1>|<[^>]+>", " ", page, flags=re.S | re.I)).split())
    files = []
    for href, label in re.findall(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", page, re.S | re.I):
        lab = " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", label)).split())
        href = _html.unescape(href)
        if href.startswith("javascript") or not re.search(r"\.(hwpx?|pdf)\b", lab + " " + href, re.I):
            continue
        if not re.search(r"down|file|atch", href, re.I):
            continue
        files.append((urllib.parse.urljoin(url, href), lab))
    return text, files


def _to_md(data, name):
    """첨부(한글·PDF)를 글자로 변환(kordoc, 깃허브 서버에서만 실행)"""
    # 고정된 변환 도구(kordoc)만 실행, 셸 사용 안 함
    import subprocess  # nosec B404
    m = re.search(r"\.(hwpx|hwp|pdf)\b", name, re.I)
    ext = m.group(1).lower() if m else "hwp"
    with tempfile.TemporaryDirectory() as d:
        src, out = os.path.join(d, "a." + ext), os.path.join(d, "a.md")
        with open(src, "wb") as f:
            f.write(data)
        subprocess.run(["npx", "-y", "kordoc@4.22.13", src, "-o", out], check=True, capture_output=True, timeout=240)  # nosec B603 B607
        with open(out, encoding="utf-8") as f:
            return f.read()


def auto_notice():
    n, d = read("notice.json"), read("duty.json")
    if not n or not d:
        return
    done = set(d.get("auto_applied", []))
    names = {p["name"] for p in (read("pharmacy.json") or {}).get("items", [])}
    today = NOW.strftime("%Y-%m-%d")
    changed = False
    for it in n.get("items", []):
        t, no, posted = it.get("title", ""), it.get("no"), it.get("date", "")
        pharm = re.search(r"휴일지정약국|휴일지킴이|심야약국", t)
        close = "휴진" in t and "보건소" in t
        if no in done or not (pharm or close) or not posted:
            continue
        if (NOW - datetime.strptime(posted, "%Y-%m-%d").replace(tzinfo=KST)).days > 45:
            continue
        try:
            raw = dh_get(it["url"])
            page = raw.decode("utf-8", "replace")
            text, files = _detail(page, it["url"])
            if pharm:
                if not files:
                    raise ValueError("첨부 파일을 못 찾음")
                res = None
                for fu, lab in files[:3]:
                    md = _to_md(dh_get(fu), lab or fu)
                    if "약국" in md and ("휴일지킴이" in md or "심야" in md):
                        res = parse_pharm_md(md, t, posted)
                        break
                if not res:
                    raise ValueError("첨부에서 약국 명단을 못 찾음")
                fr, to, hours, badges = res
                if to < today:
                    raise ValueError("이미 지난 기간")
                miss = sorted({e["name"] for e in hours} - names)
                if miss:
                    raise ValueError("공공데이터에 없는 약국 이름: " + ", ".join(miss))
                if any(h.get("from") == fr and h["name"] in {e["name"] for e in hours} for h in d["hours"]):
                    log(f"공지 자동 반영: 이미 같은 기간 항목이 있어 건너뜀 — {t}")
                else:
                    d["hours"].extend(hours)
                    d["badges"].extend(badges)
                    log(f"공지 자동 반영: {t} → 운영시간 {len(hours)}건, 표시 {len(badges)}건 ({fr}~{to})")
            else:
                i = text.find(t[-12:])
                note = parse_closure(text[i:i + 3000] if i >= 0 else text, t, posted)
                if note["to"] < today:
                    raise ValueError("이미 지난 달")
                mo = note["text"].split("월", 1)[0]
                if any(x.get("name") == "동해시보건소" and re.match(mo + "월 내과 휴진", x.get("text", "")) for x in d["notes"]):
                    log(f"공지 자동 반영: 이미 반영된 휴진 안내 — {t}")
                else:
                    d["notes"].append(note)
                    log(f"공지 자동 반영: {t} → {note['text'][:40]}")
        except Exception as e:  # 읽기 애매하면 넣지 않음(아침 알림으로 담당자 확인)
            log(f"공지 자동 반영 건너뜀(담당자 확인 필요) — {t}: {e}")
            continue
        d.setdefault("auto_applied", []).append(no)
        d["안내_auto_applied"] = "auto_applied: 보건소 새소식 중 자동으로 반영한 글 번호(같은 글을 두 번 넣지 않기 위함). 지우면 다시 반영을 시도합니다."
        changed = True
    if changed:
        fd, tmp = tempfile.mkstemp(dir=BASE, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(d, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp, os.path.join(BASE, "duty.json"))


SHORT = "https://apis.data.go.kr/1471000/MdcinSuplyLackService03/"
SHORT_OPS = ["getMdcinSuplyLackList01", "getMdcinSuplyLackList03", "getMdcinSuplyLackInq03", "getMdcinSuplyLackInfoList03", "getMdcinSuplyLackInfo03",
             "getMdcinSuplyLackList", "getMdcinSuplyLackInq", "getMdcinSuplyLackInfoInq03", "getMdcinSuplyLackDtlList03"]


def update_shortage():
    """식약처 의약품 공급부족 정보(전국). 6시간마다, 실패해도 무시. 기능 이름을 모르는 경우 후보를 차례로 시도."""
    old = read("shortage.json") or {}
    if old.get("updated") and "total" in old:   # 예전 형식 파일이면 바로 새로 받음
        try:
            last = datetime.strptime(old["updated"], "%Y-%m-%d %H:%M").replace(tzinfo=KST)
            if NOW - last < timedelta(hours=6):
                return
        except ValueError as e:
            log(f"공급부족 이전 기록 시각 형식 오류(새로 받음): {e}")
    ops = ([old["op"]] if old.get("op") else []) + [o for o in SHORT_OPS if o != old.get("op")]
    errs = []
    for op in ops:
        try:
            items = call_all(SHORT + op, {})
        except Exception as e:
            errs.append(f"{op}: {str(e)[:80]}")
            continue
        today = NOW.strftime("%Y%m%d")
        since = (NOW - timedelta(days=730)).strftime("%Y%m%d")
        cur = []
        for i in items:
            if i.get("REPORT_PGS_CODE") in ("삭제", "취하"):
                continue
            plan = (i.get("SUPPLY_PLAN_DATE") or "").strip()
            if (i.get("REPORT_DATE") or "") < since or (plan and plan < today):
                continue          # 오래된 신고·이미 정상화 예정일이 지난 건은 제외
            cur.append({"item": i.get("ITEM_NAME", ""), "entp": i.get("ENTP_NAME", ""), "short": i.get("SHORT_SUPPLY_EXPT_DATE", ""),
                        "plan": plan, "reason": (i.get("SHORT_SUPPLY_REASON") or "")[:300], "alt": (i.get("TREATMENT_INFU") or "")[:300],
                        "report": i.get("REPORT_DATE", "")})
        cur.sort(key=lambda x: x["report"], reverse=True)
        write("shortage.json", {"updated": stamp(), "op": op, "total": len(items), "items": cur})
        log(f"의약품 공급부족 현재 {len(cur)}건 / 전체 {len(items)}건 ({op})")
        return
    raise RuntimeError("모든 후보 실패 " + " | ".join(errs)[:400])


def update_srsill():
    """응급실별 중증질환 수용 가능 여부. 받은 항목을 그대로 저장(화면 반영 전 항목 확인용). 실패해도 무시."""
    out, errs = {}, []
    cities = list(ER_CITIES) + list(ER_EXTRA)
    for city in cities:
        try:
            for i in call_all(ER_SRS, {"STAGE1": SIDO, "STAGE2": city}):
                hid = i.get("hpid") or i.get("dutyName")
                if city in ER_EXTRA and i.get("hpid") not in ER_EXTRA[city]:
                    continue
                if hid:
                    out[hid] = dict(i, city=city)
        except Exception as e:
            errs.append(f"{city}: {e}")
    if not out:
        raise RuntimeError("중증질환 수용가능 0건 " + "; ".join(errs)[:300])
    write("srsill.json", {"updated": stamp(), "items": list(out.values()), "errors": errs})
    log(f"중증질환 수용가능 {len(out)}곳")


def main():
    ok, fail = 0, 0
    daily = due("hospital.json") or due("pharmacy.json")
    er_failed = False
    # 응급실 가용병상을 가장 먼저 받음(공공데이터가 느려도 응급실 정보는 갱신되도록)
    try:
        update_er(daily)
        ok += 1
    except Exception as e:  # 실패하면 기존 파일 유지
        fail += 1
        er_failed = True
        log(f"응급실 실패, 기존 파일 유지: {e}")
    jobs = []
    if due_hours("pharmacy.json"):
        jobs.append(("약국", update_pharmacy))
    if due_hours("hospital.json"):
        jobs.append(("병·의원", update_hospital))
    for name, fn in jobs:
        try:
            fn()
            ok += 1
        except Exception as e:  # 실패한 항목은 기존 파일 유지
            fail += 1
            log(f"{name} 실패, 기존 파일 유지: {e}")
    extras = [("의약품 공급부족", update_shortage), ("중증질환 수용가능", update_srsill),
              ("보건소 새소식", update_notice), ("보건소 공지 자동 반영", auto_notice)]
    if daily:
        extras.insert(0, ("AED", update_aed))
    for name, fn in extras:
        if elapsed() > BUDGET_EXTRA:
            log(f"{name} 건너뜀: 시간 예산 초과({int(elapsed())}초) — 다음 실행 때 다시 시도")
            continue
        try:
            fn()
        except Exception as e:  # 선택 기능: 실패해도 영향 없음
            log(f"{name} 건너뜀: {e}")
    # 응급실 갱신 실패 또는 전체 실패 시 실행을 '실패'로 끝내 GitHub 실패 알림(메일)이 가도록 함(보안 로깅·경보)
    # 성공한 다른 항목은 다음 단계에서 그대로 저장됨
    if ok == 0 or er_failed:
        sys.exit(1)

if __name__ == "__main__":
    main()
