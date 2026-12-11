"""국민연금으로 걸러낸 기업을 DART와 매칭해 재무·지분·퇴직연금·거래 금융기관 정보를 붙인다.

- 상장사: OpenDART 구조화 API(재무, 직원, 최대주주, 임원, 배당) + 사업보고서 본문 텍스트
- 비상장 외감: 최신 감사보고서 본문을 받아 재무제표·주석을 자동 추출 (검증 필요 표시)
- 결과는 work/cache 에 쌓아 두고 다음 실행 때 재사용 (DART 하루 호출 한도 보호)
입력: work/nps_filtered.json  출력: work/enriched.json
"""
import datetime as dt
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
import config  # noqa: E402
from nps import norm_name  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "work"
CACHE = WORK / "cache"
API = "https://opendart.fss.or.kr/api"
TODAY = dt.date.today()
DAY = 86400


class LimitExceeded(Exception):
    pass


class Dart:
    def __init__(self, key, budget):
        self.key, self.budget, self.calls = key, budget, 0
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "Mozilla/5.0 (corp-prospects)"

    def _get(self, ep, params, raw=False):
        if self.calls >= self.budget:
            raise LimitExceeded("이번 실행 호출 예산 소진")
        self.calls += 1
        p = {"crtfc_key": self.key, **params}
        for attempt in range(4):
            try:
                r = self.s.get(f"{API}/{ep}", params=p, timeout=90)
                time.sleep(0.12)
                if raw:
                    if r.content[:2] == b"PK":
                        return r.content
                    try:
                        j = r.json()
                    except ValueError:
                        return None
                    if j.get("status") == "020":
                        raise LimitExceeded(j.get("message"))
                    return None
                j = r.json()
                st = j.get("status")
                if st == "000":
                    return j
                if st == "020":
                    raise LimitExceeded(j.get("message"))
                if st in ("013", "014"):  # 데이터 없음 / 파일 없음
                    return None
                if st in ("010", "011", "012", "901"):
                    sys.exit(f"DART 인증키 오류: {j}")
                print(f"  [dart] {ep} {st} {j.get('message')}")
                return None
            except (requests.RequestException, ValueError) as e:
                time.sleep(3 * (attempt + 1))
                last = e
        print(f"  [dart] {ep} 실패: {last}")
        return None

    def cached(self, name, ttl_days, fn):
        f = CACHE / f"{name}.json"
        if f.exists():
            d = json.loads(f.read_text(encoding="utf-8"))
            if ttl_days is None or time.time() - d.get("_t", 0) < ttl_days * DAY:
                return d.get("v")
        v = fn()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"_t": time.time(), "v": v}, ensure_ascii=False), encoding="utf-8")
        return v

    # ── 엔드포인트 ─────────────────────────
    def corp_codes(self):
        def load():
            z = self._get("corpCode.xml", {}, raw=True)
            if not z:
                sys.exit("corpCode.xml 다운로드 실패")
            with zipfile.ZipFile(io.BytesIO(z)) as zf:
                xml = zf.read(zf.namelist()[0])
            out = []
            for el in ET.fromstring(xml).iter("list"):
                out.append({
                    "corp_code": el.findtext("corp_code", "").strip(),
                    "corp_name": el.findtext("corp_name", "").strip(),
                    "stock_code": el.findtext("stock_code", "").strip(),
                })
            return out
        return self.cached("corpcodes", 7, load)

    def company(self, cc):
        return self.cached(f"company/{cc}", 60, lambda: self._get("company.json", {"corp_code": cc}))

    def filings(self, cc, ty, days):
        bgn = (TODAY - dt.timedelta(days=days)).strftime("%Y%m%d")
        def load():
            j = self._get("list.json", {"corp_code": cc, "bgn_de": bgn, "pblntf_ty": ty,
                                        "last_reprt_at": "Y", "page_count": 100})
            return (j or {}).get("list", [])
        return self.cached(f"list/{cc}_{ty}", 7, load)

    def periodic(self, ep, cc, year):
        return self.cached(f"{ep}/{cc}_{year}", 30, lambda: (self._get(
            f"{ep}.json", {"corp_code": cc, "bsns_year": str(year), "reprt_code": "11011"}) or {}).get("list"))

    def fin_all(self, cc, year, div):
        return self.cached(f"finall/{cc}_{year}_{div}", 30, lambda: (self._get(
            "fnlttSinglAcntAll.json", {"corp_code": cc, "bsns_year": str(year),
                                       "reprt_code": "11011", "fs_div": div}) or {}).get("list"))

    def document(self, rcept_no, want_fin, want_holders=True):
        def load():
            z = self._get("document.xml", {"rcept_no": rcept_no}, raw=True)
            if not z:
                return None
            try:
                zf = zipfile.ZipFile(io.BytesIO(z))
            except zipfile.BadZipFile:
                return None
            parts = []
            for n in zf.namelist():
                b = zf.read(n)
                for enc in ("utf-8", "euc-kr", "cp949"):
                    try:
                        parts.append(b.decode(enc))
                        break
                    except UnicodeDecodeError:
                        continue
            return parse_doc("\n".join(parts), want_fin, want_holders)
        return self.cached(f"doc/{rcept_no}_{int(want_fin)}", None, load)


# ── 본문 파싱 ────────────────────────────────
TAG = re.compile(r"<[^>]+>")
TABLE = re.compile(r"<TABLE\b[^>]*>(.*?)</TABLE>", re.S | re.I)
TR = re.compile(r"<TR\b[^>]*>(.*?)</TR>", re.S | re.I)
CELL = re.compile(r"<(TD|TH|TE|TU)\b[^>]*>(.*?)</\1>", re.S | re.I)
UNIT = re.compile(r"단위\s*[:：]?\s*(백만원|천원|원)")
MONEY = re.compile(r"^[\(\-△▽]?\s*\d{1,3}(,\d{3})+\s*\)?$|^[\(\-△▽]?\d{4,}\)?$")


def clean(s):
    s = TAG.sub("", s)
    return re.sub(r"\s+", " ", s.replace("&nbsp;", " ").replace("&amp;", "&")).strip()


def lnorm(label):
    s = label.strip()
    s = re.sub(r"^([IVX]+|[Ⅰ-Ⅹ]+|\d+|[가-하])\s*[\.\)]\s*", "", s)
    s = re.sub(r"[\sⅠ-Ⅹ\(\)（）\[\]·ㆍ\-,\.:]", "", s)
    s = re.sub(r"주석\d*", "", s)
    return s


def money(cell):
    c = cell.replace(" ", "")
    if c in ("-", "—", "–"):
        return 0
    if not MONEY.match(c):
        return None
    neg = c[0] in "(-△▽"
    v = int(re.sub(r"\D", "", c))
    return -v if neg else v


FIN_RULES = {
    "revenue": lambda l: l in ("매출액", "매출", "수익매출액", "영업수익", "매출수익", "매출액수익", "수익"),
    "op": lambda l: l.startswith(("영업이익", "영업손실", "영업손익")),
    "net": lambda l: l.startswith(("당기순이익", "당기순손실", "당기순손익")),
    "cash": lambda l: l.startswith("현금및현금성자산"),
    "st_fin": lambda l: l.startswith(("단기금융상품", "단기금융자산", "단기투자자산", "기타유동금융자산")),
    "fvpl": lambda l: "당기손익" in l and "금융자산" in l,
    "assets": lambda l: l == "자산총계",
    "liab": lambda l: l == "부채총계",
    "equity": lambda l: l == "자본총계",
    "retained": lambda l: l.startswith(("이익잉여금", "미처분이익잉여금")),
    "debt_st": lambda l: l.startswith("단기차입금"),
    "debt_lt": lambda l: l.startswith("장기차입금"),
    "debt_cur": lambda l: l.startswith(("유동성장기차입금", "유동성장기부채")),
    "bonds": lambda l: l in ("사채", "전환사채", "유동성사채"),
}
NEG_LABEL = ("영업손실", "당기순손실")


def tables(markup):
    for m in TABLE.finditer(markup):
        rows = [[clean(c[1]) for c in CELL.findall(tr)] for tr in TR.findall(m.group(1))]
        yield m.start(), [r for r in rows if r]


def unit_before(markup, pos, rows):
    head = " ".join(" ".join(r) for r in rows[:2])
    m = UNIT.search(head) or None
    if not m:
        window = clean(markup[max(0, pos - 3000):pos])
        ms = list(UNIT.finditer(window))
        m = ms[-1] if ms else None
    return {"백만원": 1_000_000, "천원": 1000, "원": 1}.get(m.group(1) if m else "원", 1)


def extract_fin(markup):
    found = {}
    for pos, rows in tables(markup):
        if len(found) == len(FIN_RULES):
            break
        unit = None
        for r in rows:
            label = lnorm(r[0])
            if not label:
                continue
            for k, rule in FIN_RULES.items():
                if k in found or not rule(label):
                    continue
                vals = [money(c) for c in r[1:]]
                vals = [v for v in vals if v is not None]
                if not vals:
                    continue
                if unit is None:
                    unit = unit_before(markup, pos, rows)
                v = vals[0] * unit
                if label.startswith(NEG_LABEL) and v > 0:
                    v = -v
                found[k] = v
                break
    return finalize_fin(found)


def finalize_fin(f):
    if not f:
        return None
    debt = sum(f.get(k, 0) or 0 for k in ("debt_st", "debt_lt", "debt_cur", "bonds"))
    liquid = sum(f.get(k, 0) or 0 for k in ("cash", "st_fin", "fvpl"))
    out = {k: f.get(k) for k in ("revenue", "op", "net", "cash", "assets", "liab", "equity", "retained")}
    out["liquid"] = liquid if any(k in f for k in ("cash", "st_fin", "fvpl")) else None
    out["debt"] = debt
    out["net_cash"] = (liquid - debt) if out["liquid"] is not None else None
    return out


def windows(text, keys, width=260):
    """키워드가 들어간 문장(앞뒤 마침표 사이, 최대 width자)만 잘라낸다."""
    for k in keys:
        for m in re.finditer(re.escape(k), text):
            a = max(text.rfind(".", max(0, m.start() - width), m.start()), m.start() - width, 0)
            b = text.find(".", m.end(), m.end() + width)
            yield text[a: (b if b != -1 else m.end() + width)]


def fin_names(chunks):
    hit = set()
    for ch in chunks:
        for name, aliases in config.ALL_FIN.items():
            if any(a in ch for a in aliases):
                hit.add(name)
    return sorted(hit)


def extract_holders(markup):
    for pos, rows in tables(markup):
        hdr_i = next((i for i, r in enumerate(rows[:3])
                      if any(("지분율" in c or "지분비율" in c or "소유비율" in c) for c in r)), None)
        if hdr_i is None:
            continue
        hdr = rows[hdr_i]
        before = clean(markup[max(0, pos - 1200):pos])
        is_holder = any(("주주" in c or "성명" in c) for c in hdr) or (
            "주주" in before[-500:] and "종속기업" not in before[-500:] and "관계기업" not in before[-500:])
        if not is_holder:
            continue
        pi = next(i for i, c in enumerate(hdr) if ("지분율" in c or "지분비율" in c or "소유비율" in c))
        out = []
        for r in rows[hdr_i + 1:]:
            if len(r) <= pi or not r[0] or r[0].replace(" ", "") in ("합계", "계", "소계", "총계"):
                continue
            off = len(r) - len(hdr)  # 병합 셀로 칸 수가 다르면 뒤에서 맞춘다
            cell = r[pi + off] if 0 <= pi + off < len(r) else r[pi]
            m = re.search(r"(\d{1,3}(?:\.\d+)?)", cell)
            if m and float(m.group(1)) <= 100 and not re.match(r"^[\d,\.\s%]+$", r[0]):
                out.append({"nm": r[0][:30], "pct": float(m.group(1))})
        if out:
            return sorted(out, key=lambda x: -x["pct"])[:5]
    return None


def parse_doc(markup, want_fin, want_holders=True):
    text = clean(markup)
    so = [m.start() for m in re.finditer("주식매수선택권", text)]
    so_real = any(not re.search(r"해당\s*사항\s*(이\s*)?없|부여(한|된)\s*(내역|사항)이?\s*없|없습니다",
                                text[p:p + 120]) for p in so)
    out = {
        "retire_db": "확정급여" in text,
        "retire_dc": "확정기여" in text,
        "retire_fin": fin_names(windows(text, ["퇴직연금", "사외적립자산", "퇴직보험"])),
        "deal_fin": fin_names(windows(text, ["차입금", "약정", "담보", "당좌", "한도", "사용제한", "예금"], 200)),
        "stock_option": so_real,
        "samsung": text.count("삼성전자"),
        "hynix": text.count("하이닉스"),
        "pledge": [],
    }
    if want_fin:
        out["fin"] = extract_fin(markup)
    if want_holders:
        out["holders"] = extract_holders(markup)
    return out


def parse_pledge(markup):
    text = clean(markup)
    return fin_names(windows(text, ["담보"], 150))


# ── 상장사 구조화 데이터 ───────────────────────
def num(x):
    try:
        s = str(x).replace(",", "").strip()
        return int(float(s)) if s not in ("", "-") else None
    except ValueError:
        return None


def listed_fin(d, cc):
    for year in (TODAY.year - 1, TODAY.year - 2):
        for div, lab in (("CFS", "API(연결)"), ("OFS", "API(별도)")):
            rows = d.fin_all(cc, year, div)
            if not rows:
                continue
            found = {}
            for r in rows:
                if r.get("sj_div") not in ("BS", "IS", "CIS"):
                    continue
                l = lnorm(r.get("account_nm", ""))
                for k, rule in FIN_RULES.items():
                    if k not in found and rule(l):
                        v = num(r.get("thstrm_amount"))
                        if v is not None:
                            found[k] = -abs(v) if l.startswith(NEG_LABEL) and v > 0 else v
            f = finalize_fin(found)
            if f and f.get("revenue") is not None:
                f.update({"src": lab, "year": year})
                return f
    return None


def listed_people(d, cc):
    for year in (TODAY.year - 1, TODAY.year - 2):
        emp = d.periodic("empSttus", cc, year)
        if emp:
            break
    res = {"year": year}
    if emp:
        tot = [r for r in emp if "합계" in (r.get("fo_bbm", "") + r.get("sexdstn", ""))]
        rows = tot or emp
        n = sum(num(r.get("sm")) or 0 for r in rows)
        pay = sum(num(r.get("fyer_salary_totamt")) or 0 for r in rows)
        res["emp"] = n or None
        res["avg_pay"] = round(pay / n) if n and pay else None
    hys = d.periodic("hyslrSttus", cc, year) or []
    exc = d.periodic("exctvSttus", cc, year) or []
    births = {e.get("nm", "").strip(): e.get("birth_ym", "") for e in exc}
    holders = []
    for h in hys:
        nm = (h.get("nm") or "").strip()
        if not nm or nm in ("계", "합계") or (h.get("stock_knd") or "").startswith("우선"):
            continue
        try:
            pct = float(str(h.get("trmend_posesn_stock_qota_rt", "")).replace(",", ""))
        except ValueError:
            continue
        holders.append({"nm": nm, "pct": pct, "rel": h.get("relate", ""), "birth": births.get(nm, "")})
    res["holders"] = sorted(holders, key=lambda x: -x["pct"])[:5] or None
    alot = d.periodic("alotMatter", cc, year) or []
    for a in alot:
        if "현금배당금총액" in (a.get("se") or ""):
            v = num(a.get("thstrm"))
            res["dividend"] = v * 1_000_000 if v is not None else None
            break
    return res


# ── 매칭 ────────────────────────────────────
def match(d, rec, by_name):
    cands = by_name.get(rec["norm"], [])
    best = None
    for c in cands[:6]:
        info = d.company(c["corp_code"])
        if not info:
            continue
        bz = re.sub(r"\D", "", info.get("bizr_no", ""))
        if rec["biz6"] and bz[:6] == rec["biz6"]:
            return info, "사업자번호"
        if best is None and any(x in info.get("adres", "") for x in ("성남", "용인", "수원")):
            best = info
    if best and (not rec["biz6"] or len(cands) == 1):
        return best, "이름+주소"
    return None, None


def size_class(fin, emp):
    rev = (fin or {}).get("revenue")
    assets = (fin or {}).get("assets")
    if rev is not None:
        if rev >= 1e12 or (assets or 0) >= 5e12:
            return "대기업급(추정)"
        if rev >= 1e11 or (assets or 0) >= 5e11:
            return "중견(추정)"
        return "중소(추정)"
    if emp is None:
        return ""
    return "대기업급(추정)" if emp >= 1000 else "중견(추정)" if emp >= 300 else "중소(추정)"


def enrich(d, rec, by_name):
    info, how = match(d, rec, by_name)
    if not info:
        return rec
    cc = info["corp_code"]
    cls = info.get("corp_cls", "")
    rec["dart"] = {
        "corp_code": cc, "corp_name": info.get("corp_name"), "cls": cls,
        "stock_code": info.get("stock_code", ""), "ceo": info.get("ceo_nm", ""),
        "est": info.get("est_dt", ""), "url": info.get("hm_url", ""), "adres": info.get("adres", ""),
        "acc_mt": info.get("acc_mt", ""), "match": how,
    }
    listed = cls in ("Y", "K", "N")
    if listed:
        rec["fin"] = listed_fin(d, cc)
        rec.update({f"d_{k}": v for k, v in listed_people(d, cc).items() if k != "year"})
        reps = [f for f in d.filings(cc, "A", 500) if "사업보고서" in f.get("report_nm", "")]
        if reps:
            doc = d.document(reps[0]["rcept_no"], want_fin=False, want_holders=False)
            if doc:
                rec["doc"] = {k: v for k, v in doc.items() if k not in ("fin", "holders")}
                rec["report"] = {"rcept_no": reps[0]["rcept_no"], "nm": reps[0]["report_nm"], "dt": reps[0]["rcept_dt"]}
        pledges = set()
        for f in [f for f in d.filings(cc, "D", 365)
                  if any(k in f.get("report_nm", "") for k in ("대량보유", "임원ㆍ주요주주", "임원·주요주주"))][:3]:
            def load(rn=f["rcept_no"]):
                z = d._get("document.xml", {"rcept_no": rn}, raw=True)
                if not z:
                    return []
                try:
                    zf = zipfile.ZipFile(io.BytesIO(z))
                    return parse_pledge("\n".join(zf.read(n).decode("utf-8", "replace") for n in zf.namelist()))
                except zipfile.BadZipFile:
                    return []
            pledges.update(d.cached(f"pledge/{f['rcept_no']}", None, load) or [])
        rec["pledge"] = sorted(pledges)
    else:
        aud = d.filings(cc, "F", 800)
        pick = next((f for f in aud if "감사보고서" in f["report_nm"] and "연결" not in f["report_nm"]), None) \
            or next((f for f in aud if "감사보고서" in f["report_nm"]), None)
        if pick:
            doc = d.document(pick["rcept_no"], want_fin=True)
            if doc:
                fin = doc.pop("fin", None)
                if fin:
                    ym = re.search(r"\((\d{4})\.", pick["report_nm"])
                    fin.update({"src": "감사보고서 자동추출", "year": ym.group(1) if ym else pick["rcept_dt"][:4]})
                rec["fin"] = fin
                rec["d_holders"] = doc.pop("holders", None)
                rec["doc"] = doc
                rec["report"] = {"rcept_no": pick["rcept_no"], "nm": pick["report_nm"], "dt": pick["rcept_dt"]}
    return rec


def main():
    key = os.environ.get("DART_API_KEY")
    src = json.loads((WORK / "nps_filtered.json").read_text(encoding="utf-8"))
    rows = src["rows"]
    if not key:
        print("[dart] DART_API_KEY 없음 → 국민연금 데이터만으로 진행")
    else:
        d = Dart(key, int(os.environ.get("DART_MAX_CALLS", "18000")))
        by_name = {}
        for c in d.corp_codes():
            by_name.setdefault(norm_name(c["corp_name"]), []).append(c)
        done = 0
        try:
            for i, rec in enumerate(rows):
                enrich(d, rec, by_name)
                done = i + 1
                if done % 100 == 0:
                    print(f"[dart] {done}/{len(rows)} (호출 {d.calls})")
        except LimitExceeded as e:
            print(f"[dart] 한도 도달({e}) — {done}개까지 반영, 나머지는 다음 실행에 이어서")
        matched = sum(1 for r in rows if r.get("dart"))
        print(f"[dart] 매칭 {matched}/{len(rows)}, 호출 {d.calls}")
    for r in rows:
        r["size"] = size_class(r.get("fin"), r.get("d_emp") or r.get("emp"))
    (WORK / "enriched.json").write_text(json.dumps(src, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
