"""영업 우선순위 점수를 붙이고, 페이지용 데이터를 비밀번호로 암호화해 site/data.enc.json 에 쓴다.

암호화: PBKDF2-SHA256(25만 회) → AES-256-GCM, 내용은 gzip JSON. 브라우저 WebCrypto로 복호화.
저장소·페이지가 공개여도 비밀번호 없이는 기업 목록을 볼 수 없다.
"""
import base64
import datetime as dt
import gzip
import json
import os
import secrets
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

sys.path.insert(0, str(Path(__file__).parent))
import config  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "work"
SITE = ROOT / "site"
ITER = 250_000


def pct_rank(values):
    xs = sorted(v for v in values if v is not None)
    n = len(xs)
    def f(v):
        if v is None or n == 0:
            return 0.3
        lo = 0
        hi = n
        while lo < hi:
            mid = (lo + hi) // 2
            if xs[mid] < v:
                lo = mid + 1
            else:
                hi = mid
        return lo / max(1, n - 1) if n > 1 else 0.5
    return f


def flat(r):
    fin = r.get("fin") or {}
    doc = r.get("doc") or {}
    dart = r.get("dart") or {}
    holders = r.get("d_holders") or []
    emp = r.get("d_emp") or r.get("emp")
    salary = r.get("d_avg_pay")
    retire = "+".join(x for x, f in (("DB", doc.get("retire_db")), ("DC", doc.get("retire_dc"))) if f)
    cls = {"Y": "코스피", "K": "코스닥", "N": "코넥스", "E": "외감"}.get(dart.get("cls", ""), "")
    allfin = sorted(set(doc.get("retire_fin", []) + doc.get("deal_fin", []) + r.get("pledge", [])))
    return {
        "id": f"{r.get('norm','')}|{r.get('biz6','')}",
        "region": r["region"], "name": dart.get("corp_name") or r["name"], "nps_name": r["name"],
        "ind": r["industry"], "ind_nm": r["industry_nm"], "cls": cls or "DART 미매칭",
        "stock": dart.get("stock_code", ""), "size": r.get("size", ""),
        "emp_nps": r.get("emp"), "emp_dart": r.get("d_emp"), "emp": emp,
        "hired": r.get("hired"), "lost": r.get("lost"), "sites": r.get("sites"),
        "sal_nps": r.get("salary_m"), "sal_cap": r.get("salary_capped", False),
        "pay_dart": salary,
        "rev": fin.get("revenue"), "op": fin.get("op"), "net": fin.get("net"),
        "liquid": fin.get("liquid"), "debt": fin.get("debt"), "net_cash": fin.get("net_cash"),
        "assets": fin.get("assets"), "equity": fin.get("equity"), "retained": fin.get("retained"),
        "fin_src": fin.get("src", ""), "fin_year": fin.get("year", ""),
        "dividend": r.get("d_dividend"),
        "retire": retire, "retire_fin": doc.get("retire_fin", []), "deal_fin": doc.get("deal_fin", []),
        "pledge": r.get("pledge", []), "ours": config.OUR_FIRM in allfin,
        "holders": holders, "top_holder": (f"{holders[0]['nm']} {holders[0]['pct']:.1f}%" if holders else ""),
        "stock_option": doc.get("stock_option", False),
        "samsung": doc.get("samsung", 0), "hynix": doc.get("hynix", 0),
        "ceo": dart.get("ceo", ""), "est": dart.get("est", ""), "url": dart.get("url", ""),
        "addr": r.get("road_addr") or r.get("addr"), "dart_addr": dart.get("adres", ""),
        "match": dart.get("match", ""), "corp_code": dart.get("corp_code", ""),
        "report": r.get("report"), "since": r.get("since", ""),
    }


def score(rows):
    f_emp = pct_rank([r["emp"] for r in rows])
    f_sal = pct_rank([r["pay_dart"] or r["sal_nps"] for r in rows])
    f_cash = pct_rank([r["net_cash"] if r["net_cash"] is not None else r["retained"] for r in rows])
    f_op = pct_rank([r["op"] for r in rows])
    for r in rows:
        bonus = 0.0
        if r["stock_option"]:
            bonus += 0.4
        if r["cls"] in ("코스피", "코스닥", "코넥스"):
            bonus += 0.3
        if (r["retained"] or 0) > 0 and not r["dividend"]:
            bonus += 0.3
        s = (30 * f_emp(r["emp"]) + 20 * f_sal(r["pay_dart"] or r["sal_nps"]) +
             25 * f_cash(r["net_cash"] if r["net_cash"] is not None else r["retained"]) +
             15 * f_op(r["op"]) + 10 * min(1.0, bonus))
        r["score"] = round(s, 1)


def encrypt(payload: bytes, password: str):
    salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITER).derive(password.encode())
    ct = AESGCM(key).encrypt(iv, gzip.compress(payload), None)
    b = lambda x: base64.b64encode(x).decode()  # noqa: E731
    return {"v": 1, "iter": ITER, "salt": b(salt), "iv": b(iv), "ct": b(ct)}


def main():
    pw = os.environ.get("PAGE_PASSWORD")
    if not pw:
        sys.exit("PAGE_PASSWORD 시크릿이 없습니다.")
    src = json.loads((WORK / "enriched.json").read_text(encoding="utf-8"))
    rows = [flat(r) for r in src["rows"]]
    score(rows)
    rows.sort(key=lambda r: -r["score"])
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")
    data = {"updated": now, "nps_ym": src.get("ym"), "rate": src.get("rate"), "rows": rows,
            # 메모 저장용 GitHub 토큰: 데이터와 함께 암호화되므로 비밀번호를 아는 사람만 꺼낼 수 있다
            "memo_token": os.environ.get("MEMO_TOKEN", "")}
    SITE.mkdir(exist_ok=True)
    enc = encrypt(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(), pw)
    (SITE / "data.enc.json").write_text(json.dumps(enc), encoding="utf-8")
    (SITE / "meta.json").write_text(json.dumps({"updated": now}), encoding="utf-8")
    print(f"[build] {len(rows)}개 기업, 암호화 {len(enc['ct'])/1e6:.2f}MB")


if __name__ == "__main__":
    main()
