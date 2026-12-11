"""국민연금 가입 사업장 CSV(공공데이터포털 15083277)를 받아 지역·업종으로 거른다.

- 인증키 불필요. 파일 ID가 매월 바뀌므로 상세 페이지에서 현재 ID를 찾는다.
- 환경변수 NPS_CSV_URL 이 있으면 그 주소를, NPS_CSV_PATH 가 있으면 그 파일을 쓴다.
출력: work/nps_filtered.json
"""
import csv
import io
import json
import os
import re
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
import config  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "work"
CSV_CACHE = WORK / "nps.csv"
PAGE = "https://www.data.go.kr/data/15083277/fileData.do"
DOWNLOAD = "https://www.data.go.kr/cmm/cmm/fileDownload.do"
UA = {"User-Agent": "Mozilla/5.0 (corp-prospects)"}


PK = "15083277"
RESOLVE = "https://www.data.go.kr/tcs/dss/selectFileDataDownload.do"


def resolve_url(s: requests.Session) -> str:
    """포털 JS와 같은 순서: 상세페이지 → uddi 키 → atchFileId 조회 → 다운로드 URL."""
    r = s.get(PAGE, timeout=60)
    print(f"[nps] 상세페이지 HTTP {r.status_code}, {len(r.text):,}자")
    r.raise_for_status()
    page = r.text
    m = re.search(r"(FILE_[0-9A-Z]{8,})", page)
    if m:  # 예전 구조: 페이지에 파일 ID가 바로 있음
        return f"{DOWNLOAD}?atchFileId={m.group(1)}&fileDetailSn=1"
    m = re.search(r"fn_fileDataDown\(\s*'" + PK + r"'\s*,\s*'(uddi:[^']+)'", page) \
        or re.search(r"(uddi:[0-9a-fA-F\-]{20,})", page)
    if not m:
        print("[nps] 페이지 일부:", re.sub(r"\s+", " ", page)[:600])
        sys.exit("다운로드 키(uddi)를 찾지 못했습니다. 포털 구조가 바뀐 것 같습니다. "
                 "NPS_CSV_URL 시크릿에 직접 다운로드 주소를 넣어주세요.")
    uddi = m.group(1)
    fields = {"publicDataPk": PK, "publicDataDetailPk": uddi, "atchFileId": "",
              "fileDetailSn": "1", "publicDataTyCode": "PR0051"}
    j = None
    for method in ("post", "get"):
        try:
            rr = s.post(RESOLVE, data=fields, timeout=60) if method == "post" \
                else s.get(RESOLVE, params=fields, timeout=60)
            j = rr.json()
            if j.get("atchFileId"):
                break
            print(f"[nps] 파일 조회({method}) 응답: {str(j)[:300]}")
        except ValueError:
            print(f"[nps] 파일 조회({method}) JSON 아님: HTTP {rr.status_code} {rr.text[:200]}")
    if not j or not j.get("atchFileId"):
        sys.exit("파일 ID 조회에 실패했습니다(포털 응답 이상). 로그를 확인해 주세요.")
    return f"{DOWNLOAD}?atchFileId={j['atchFileId']}&fileDetailSn={j.get('fileDetailSn') or 1}"


def download() -> Path:
    if os.environ.get("NPS_CSV_PATH"):
        return Path(os.environ["NPS_CSV_PATH"])
    s = requests.Session()
    s.headers.update({**UA, "Referer": PAGE, "Accept-Language": "ko-KR,ko;q=0.9"})
    url = os.environ.get("NPS_CSV_URL") or resolve_url(s)
    print(f"[nps] 다운로드: {url}")
    WORK.mkdir(exist_ok=True)
    with s.get(url, timeout=900, stream=True) as r:
        r.raise_for_status()
        with open(CSV_CACHE, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    size = CSV_CACHE.stat().st_size
    print(f"[nps] {size/1e6:.0f}MB 저장")
    if size < 1_000_000:
        print("[nps] 응답 일부:", CSV_CACHE.read_bytes()[:300])
        sys.exit("받은 파일이 너무 작습니다(포털 응답 이상).")
    head = CSV_CACHE.read_bytes()[:2]
    if head == b"PK":  # zip이면 안의 csv를 꺼낸다
        import zipfile
        with zipfile.ZipFile(CSV_CACHE) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
            data = z.read(name)
        CSV_CACHE.write_bytes(data)
        print(f"[nps] zip 해제: {name}")
    return CSV_CACHE


def open_text(path: Path):
    raw = path.read_bytes()[:4096]
    for enc in ("utf-8-sig", "cp949"):
        try:
            raw.decode(enc)
            return open(path, encoding=enc, errors="replace", newline="")
        except UnicodeDecodeError:
            continue
    return open(path, encoding="cp949", errors="replace", newline="")


def colmap(header):
    """컬럼명 뒤에 설명이 붙는 경우가 있어 접두어로 찾는다."""
    want = ["자료생성년월", "사업장명", "사업자등록번호", "사업장가입상태코드", "사업장지번상세주소",
            "사업장도로명상세주소", "사업장형태구분코드", "사업장업종코드명", "사업장업종코드", "적용일자",
            "가입자수", "당월고지금액", "신규취득자수", "상실가입자수", "고객법정동주소코드"]
    m = {}
    for w in want:
        for i, h in enumerate(header):
            h = (h or "").strip()
            if h.startswith(w) and not (w == "사업장업종코드" and h.startswith("사업장업종코드명")):
                m[w] = i
                break
    return m


def dongs_of(addr: str):
    return re.findall(r"(\S+?(?:동|가|읍|면|리))(?=\s|$)", addr or "")


def region_of(addr: str):
    if not addr:
        return None
    ds = dongs_of(addr)
    for r in config.REGIONS:
        if r["must"] not in addr:
            continue
        if r["only_dongs"] and not any(d in r["only_dongs"] for d in ds):
            continue
        if any(d in r["exclude_dongs"] for d in ds):
            continue
        return r["label"]
    return None


def industry_of(name: str):
    if not name or any(x in name for x in config.INDUSTRY_EXCLUDE):
        return None
    for tag, kws in config.INDUSTRY_TAGS:
        if any(k in name for k in kws):
            return tag
    return None


def norm_name(s: str) -> str:
    s = s or ""
    s = re.sub(r"\(주\)|㈜|주식회사|\(유\)|유한회사|\(재\)|재단법인|\(사\)|사단법인|\(유한\)|유한책임회사", "", s)
    s = re.sub(r"[\s\.\,\-\(\)\[\]&·'\"]", "", s)
    return s.lower()


def to_int(x):
    try:
        return int(str(x).replace(",", "").strip() or 0)
    except ValueError:
        return 0


def main():
    path = download()
    out = {}
    ym_seen = ""
    n_rows = 0
    with open_text(path) as f:
        reader = csv.reader(f)
        header = next(reader)
        c = colmap(header)
        missing = [k for k in ("사업장명", "사업장지번상세주소", "가입자수", "당월고지금액") if k not in c]
        if missing:
            sys.exit(f"CSV 컬럼을 못 찾음: {missing} / 헤더: {header[:25]}")
        g = lambda row, k: (row[c[k]].strip() if k in c and c[k] < len(row) else "")  # noqa: E731
        for row in reader:
            n_rows += 1
            if g(row, "사업장가입상태코드") == "2":
                continue
            if config.ONLY_CORPORATE and g(row, "사업장형태구분코드") not in ("1", ""):
                continue
            addr = g(row, "사업장지번상세주소") or g(row, "사업장도로명상세주소")
            reg = region_of(addr)
            if not reg:
                continue
            ind_nm = g(row, "사업장업종코드명")
            tag = industry_of(ind_nm)
            if not tag:
                continue
            name = g(row, "사업장명")
            biz6 = re.sub(r"\D", "", g(row, "사업자등록번호"))[:6]
            key = f"{norm_name(name)}|{biz6}"
            ym = g(row, "자료생성년월")
            ym_seen = max(ym_seen, ym)
            cnt, amt = to_int(g(row, "가입자수")), to_int(g(row, "당월고지금액"))
            rec = out.get(key)
            if rec is None:
                rec = out[key] = {
                    "name": name, "norm": norm_name(name), "biz6": biz6, "region": reg,
                    "industry": tag, "industry_nm": ind_nm, "industry_cd": g(row, "사업장업종코드"),
                    "addr": addr, "road_addr": g(row, "사업장도로명상세주소"), "sites": 0,
                    "emp": 0, "notice": 0, "hired": 0, "lost": 0, "since": g(row, "적용일자"), "ym": ym,
                }
            rec["sites"] += 1
            rec["emp"] += cnt
            rec["notice"] += amt
            rec["hired"] += to_int(g(row, "신규취득자수"))
            rec["lost"] += to_int(g(row, "상실가입자수"))
    year = int(ym_seen[:4]) if ym_seen[:4].isdigit() else 2026
    rate = config.pension_rate(year)
    for r in out.values():
        if r["emp"] and r["notice"]:
            est = r["notice"] / r["emp"] / rate
            r["salary_m"] = round(est)
            r["salary_capped"] = est >= config.INCOME_CEILING * 0.95
    rows = sorted(out.values(), key=lambda r: -r["emp"])
    WORK.mkdir(exist_ok=True)
    (WORK / "nps_filtered.json").write_text(
        json.dumps({"ym": ym_seen, "rate": rate, "rows": rows}, ensure_ascii=False), encoding="utf-8")
    by = {}
    for r in rows:
        by[(r["region"], r["industry"])] = by.get((r["region"], r["industry"]), 0) + 1
    print(f"[nps] 전체 {n_rows:,}행 → 대상 {len(rows):,}개 기업 (자료 {ym_seen}, 요율 {rate})")
    for k, v in sorted(by.items()):
        print(f"   {k[0]} / {k[1]}: {v}")


if __name__ == "__main__":
    main()
