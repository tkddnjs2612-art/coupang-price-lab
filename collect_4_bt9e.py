#!/usr/bin/env python3
"""쿠팡 파트너스 상품 수집 + 카테고리별 단위가격 계산 (수정본).

기존 문제:
- 무게(g)가 있으면 매수·개수를 무시해 물티슈가 '원/g'으로 계산됨
  (예: 100매 20개 15,160원 -> 1g으로 읽어 15,160원/g)
- 서로 다른 단위(원/ml, 원/개, 원/매)를 한 목록에서 정렬함

수정:
- 키워드마다 비교 단위를 하나로 고정 (물티슈=매, 화장지=m, 생수=L,
  세탁세제=L 또는 kg 중 상품 표기 기준, 키친타월=매)
- 총량을 확정할 수 없으면 단위가격을 비움 (추측 금지)
- 정렬은 index.html에서 카테고리 안에서만 함
"""
import hashlib, hmac, json, os, re, time, urllib.parse, urllib.request
from datetime import datetime, timezone

DOMAIN = "https://api-gateway.coupang.com"
PATH = "/v2/providers/affiliate_open_api/apis/openapi/v1/products/search"
# 검색 API는 한 번에 10개까지, 시간당 10회 제한이라 종류마다 검색어를 나눠
# 호출 간격을 벌리고, 지난 수집분과 누적한다 (같은 상품은 최신 가격만 유지).
QUERIES = [
    ("물티슈", "물티슈 100매"), ("물티슈", "아기물티슈 100매 10개"),
    ("물티슈", "물티슈 100매 20개"),
    ("화장지", "화장지 30롤"), ("화장지", "롤화장지 30m 30롤"),
    ("화장지", "화장지 3겹 30롤"),
    ("생수", "생수 2L"), ("생수", "생수 2L 24개"), ("생수", "무라벨 생수 2L"),
    ("세탁세제", "액체세탁세제 3L"), ("세탁세제", "세탁세제 리필"),
    ("세탁세제", "캡슐세탁세제"),
    ("키친타월", "키친타월"), ("키친타월", "키친타올 250매"),
    ("키친타월", "뽑아쓰는 키친타올"),
]
CALL_GAP_SEC = 400  # 시간당 9회 수준
KEEP_DAYS = 14      # 누적 보관 기간
MAX_CALLS_PER_RUN = 45  # 한 번 실행에 약 5시간 (GitHub Actions 6시간 제한 안)


def _norm(name):
    return (name or "").replace(",", "").replace(" ", "")


def _pack_count(n, exclude_units=()):
    """묶음 개수: x12 / 12개 / 2팩 중 가장 뒤에 나오는 값. 없으면 1."""
    hits = []
    for m in re.finditer(r"[xX×](\d+)", n):
        hits.append((m.start(), int(m.group(1))))
    for m in re.finditer(r"(\d+)(개|팩)(?![입])", n):
        if m.group(2) not in exclude_units:
            hits.append((m.start(), int(m.group(1))))
    return max(hits)[1] if hits else 1


def _extra_packs(n, has_other_count):
    """'12병 x2팩'처럼 개수와 팩이 함께 있으면 팩 수를 곱한다."""
    if not has_other_count:
        return 1
    m = re.search(r"(\d+)팩", n)
    return int(m.group(1)) if m else 1


# 상식 범위 밖 단위가격은 파싱 오류로 보고 비운다 (원/단위)
UNIT_PRICE_RANGE = {
    "물티슈": (1, 100), "화장지": (1, 100), "생수": (50, 5000),
    "세탁세제": (500, 30000), "키친타월": (1, 100),
}


def sane_unit_price(keyword, price, total, unit=None):
    if not price or not total:
        return None
    up = price / total
    if unit == "캡슐":
        return round(up, 2) if 30 <= up <= 1000 else None
    for k, (lo, hi) in UNIT_PRICE_RANGE.items():
        if keyword.startswith(k) and not (lo <= up <= hi):
            return None
    return round(up, 2)


def parse_unit(keyword, name):
    """(총량, 단위) 반환. 확정 불가면 (None, None)."""
    n = _norm(name)

    if keyword.startswith("물티슈"):
        sheets = {int(x) for x in re.findall(r"(\d+)매", n)}
        if len(sheets) > 1:
            return None, None
        if sheets:
            per = sheets.pop()
        else:
            m = re.search(r"(\d+)개입", n)  # 100개입 = 100매입 표기
            if not m:
                return None, None
            per = int(m.group(1))
        return per * _pack_count(n), "매"

    if keyword.startswith("화장지"):
        rolls = re.search(r"(\d+)(?:개입|롤)", n)
        length = re.search(r"(\d+(?:\.\d+)?)m(?![a-z])", n, re.I)
        if not rolls or not length:
            return None, None
        total_m = int(rolls.group(1)) * _pack_count(n) * float(length.group(1))
        return total_m, "m"

    if keyword.startswith("생수"):
        m = re.search(r"(\d+(?:\.\d+)?)(l|ml)", n, re.I)
        if not m:
            return None, None
        v = float(m.group(1)) * (0.001 if m.group(2).lower() == "ml" else 1)
        bottles = re.search(r"(\d+)(?:병|개)", n)
        mult = re.search(r"[xX×](\d+)", n)
        count = int(bottles.group(1)) if bottles else (int(mult.group(1)) if mult else 1)
        count *= _extra_packs(n, bool(bottles))
        return v * count, "L"

    if keyword.startswith("세탁세제"):
        if "캡슐" in n:
            m = re.search(r"(\d+)개입", n)
            if m:
                return int(m.group(1)) * _pack_count(n), "캡슐"
        vols = re.findall(r"(\d+(?:\.\d+)?)(l|ml|kg|g)", n, re.I)
        if not vols:
            return None, None
        units = {"L" if u.lower() in ("l", "ml") else "kg" for _, u in vols}
        if len(units) > 1:
            return None, None
        if len(vols) > 1 and "+" not in n:
            return None, None  # 본품+리필인지 선택 옵션인지 확정 불가
        base = sum(float(v) * (0.001 if u.lower() in ("ml", "g") else 1) for v, u in vols)
        return base * _pack_count(n), units.pop()

    if keyword.startswith("키친타월"):
        sheets = {int(x) for x in re.findall(r"(\d+)매", n)}
        if len(sheets) > 1:
            return None, None
        if sheets:
            per = sheets.pop()
        else:
            m = re.search(r"(\d+)개입", n)
            if not m:
                return None, None
            per = int(m.group(1))
        rolls = re.search(r"(\d+)롤", n)
        pack = _pack_count(n)
        if rolls and pack > 1 and pack != int(rolls.group(1)):
            count = int(rolls.group(1)) * pack  # 140매 X 4롤 7개 = 28롤
        elif rolls:
            count = int(rolls.group(1)) * _extra_packs(n, True)
        else:
            count = pack
        return per * count, "매"

    return None, None


def signed_get(access, secret, path, query):
    dt = datetime.now(timezone.utc).strftime("%y%m%dT%H%M%SZ")
    msg = dt + "GET" + path + query
    sig = hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
    auth = f"CEA algorithm=HmacSHA256, access-key={access}, signed-date={dt}, signature={sig}"
    req = urllib.request.Request(f"{DOMAIN}{path}?{query}", headers={"Authorization": auth})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


CAT_OF = {"물티슈 100매": "물티슈", "화장지 30롤": "화장지", "생수 2L": "생수"}


def _identity(item):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(item.get("url") or "").query)
    key = (q.get("pageKey", [""])[0], q.get("itemId", [""])[0],
           q.get("vendorItemId", [""])[0])
    return key if any(key) else (item.get("keyword"), item.get("name"), item.get("price"))


def _finalize(item):
    """종류 표기를 통일하고 단위가격을 현재 파서로 다시 계산한다."""
    cat = CAT_OF.get(item.get("keyword"), item.get("keyword"))
    item["keyword"] = cat
    total, unit = parse_unit(cat, item.get("name", ""))
    up = sane_unit_price(cat, item.get("price"), total, unit)
    if up is None:
        total, unit = None, None
    item["total"], item["unit"], item["unit_price"] = total, unit, up
    return item


def load_queries():
    """queries.json에 있는 종류는 그 목록을 쓰고, 없는 종류는 기존 검색어를 유지."""
    path = os.path.join(os.path.dirname(__file__), "queries.json")
    if not os.path.exists(path):
        return QUERIES
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    new = [(cat, kw) for cat, kws in data.items() for kw in kws]
    return new + [(cat, kw) for cat, kw in QUERIES if cat not in data]


def save_json(path, obj):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(path + ".tmp", path)


def main():
    queries=load_queries()
    state_path=os.path.join(os.path.dirname(__file__),"state.json")
    metrics_path=os.path.join(os.path.dirname(__file__),"metrics.json")
    state=json.load(open(state_path)) if os.path.exists(state_path) else {"next":0}
    start=state.get("next",0)%max(len(queries),1)
    access = os.environ["COUPANG_ACCESS_KEY"]
    secret = os.environ["COUPANG_SECRET_KEY"]
    out_path = os.path.join(os.path.dirname(__file__), "data.json")
    merged = {}
    if os.path.exists(out_path):  # 지난 수집분 누적 (최신 가격만 유지)
        with open(out_path) as f:
            for item in json.load(f):
                merged[_identity(item)] = item
    new_count=0
    for i, (cat, kw) in enumerate((queries[start:]+queries[:start])[:MAX_CALLS_PER_RUN]):
        time.sleep(CALL_GAP_SEC)  # 첫 검색 전에도 쉼 (앞 실행과 붙어도 안전)
        q = urllib.parse.urlencode({"keyword": kw, "limit": 10})
        try:
            data = signed_get(access, secret, PATH, q)
        except Exception as e:  # 차단·오류면 멈추고, 지금까지 모은 것은 저장
            print("stopped:", kw, e)
            break
        if str(data.get("rCode", "0")) != "0":
            print("stopped:", kw, data.get("rMessage"))
            break
        for p in data.get("data", {}).get("productData", []):
            name = p.get("productName", "")
            if cat == "생수" and "사이다" in name:
                continue  # 키워드 도배 상품 제외
            item = {
                "keyword": cat, "name": name, "price": p.get("productPrice"),
                "image": p.get("productImage"), "url": p.get("productUrl"),
                "rocket": p.get("isRocket"),
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
            key=_identity(item)
            if key not in merged: new_count+=1
            merged[key] = item
        save_json(out_path, list(merged.values()))  # 상품을 먼저 저장
        save_json(state_path, {"next": (start + i + 1) % len(queries)})
        print(kw, "done")
    cutoff = datetime.now(timezone.utc).timestamp() - KEEP_DAYS * 86400
    out = []
    for item in merged.values():
        try:
            ts = datetime.fromisoformat(item["checked_at"]).timestamp()
        except (KeyError, ValueError):
            continue
        if ts >= cutoff:
            out.append(_finalize(item))
    # 같은 이름+가격 중복(옵션 중복 노출) 제거, 최신만 유지
    out.sort(key=lambda x: x["checked_at"], reverse=True)
    seen, deduped = set(), []
    for item in out:
        key = ((item["keyword"], item["name"], item["price"])
               if item["unit_price"] is not None else (item["keyword"], item["name"]))
        if key in seen:
            continue
        seen.add(key); deduped.append(item)
    save_json(out_path, deduped)
    comp = [x for x in deduped if x["unit_price"] is not None]
    best = {}  # 종류·단위별로 따로 (원/매와 원/L는 비교 불가)
    for x in comp:
        k = f'{x["keyword"]} (원/{x["unit"]})'
        best[k] = min(x["unit_price"], best.get(k, x["unit_price"]))
    save_json(metrics_path, {"new": new_count, "best_unit_price": best,
                             "total": len(deduped), "comparable": len(comp)})
    print(f"saved {len(deduped)} products, {len(comp)} comparable, new {new_count}, best {best}")


if __name__ == "__main__":
    main()
