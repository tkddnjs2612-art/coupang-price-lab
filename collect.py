#!/usr/bin/env python3
"""쿠팡 파트너스 상품 수집 + 단위가격 계산.

키 사용법 (키를 코드/채팅에 넣지 마세요):
  export COUPANG_ACCESS_KEY=...
  export COUPANG_SECRET_KEY=...
  python3 collect.py

호출 한도 보호: 키워드 사이 360초 대기(시간당 10회 이하), 결과는 data.json 캐시.
"""
import hashlib, hmac, json, os, re, time, urllib.parse, urllib.request
from datetime import datetime, timezone

ACCESS = os.environ["COUPANG_ACCESS_KEY"]
SECRET = os.environ["COUPANG_SECRET_KEY"]
DOMAIN = "https://api-gateway.coupang.com"
PATH = "/v2/providers/affiliate_open_api/apis/openapi/v1/products/search"

KEYWORDS = ["물티슈 100매", "화장지 30롤", "생수 2L", "세탁세제", "키친타월"]

def signed_get(path, query):
    dt = datetime.now(timezone.utc).strftime("%y%m%dT%H%M%SZ")
    msg = dt + "GET" + path + query
    sig = hmac.new(SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()
    auth = f"CEA algorithm=HmacSHA256, access-key={ACCESS}, signed-date={dt}, signature={sig}"
    req = urllib.request.Request(f"{DOMAIN}{path}?{query}", headers={"Authorization": auth})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())

def parse_unit(name):
    """상품명에서 총량 추출. 모호하면 None (단위가격 비표시)."""
    n = name.replace(",", "").replace(" ", "")
    total = None; unit = None
    m = re.search(r"(\d+(?:\.\d+)?)(ml|l|g|kg)", n, re.I)
    cnt = re.search(r"(\d+)(개|병|롤|매|팩|입)", n)
    mult = re.search(r"[xX×](\d+)", n)
    if m:
        v = float(m.group(1)); u = m.group(2).lower()
        base = v * (1000 if u in ("l", "kg") else 1)
        unit = "ml" if u in ("ml", "l") else "g"
        total = base * (int(mult.group(1)) if mult else 1)
    elif cnt:
        total = int(cnt.group(1)) * (int(mult.group(1)) if mult else 1)
        unit = cnt.group(2)
    if not total:
        return None, None
    return total, unit

def main():
    out = []
    for i, kw in enumerate(KEYWORDS):
        if i: time.sleep(360)
        q = urllib.parse.urlencode({"keyword": kw, "limit": 10})
        data = signed_get(PATH, q)
        for p in data.get("data", {}).get("productData", []):
            total, unit = parse_unit(p.get("productName", ""))
            price = p.get("productPrice")
            out.append({
                "keyword": kw, "name": p.get("productName"), "price": price,
                "image": p.get("productImage"), "url": p.get("productUrl"),
                "rocket": p.get("isRocket"), "total": total, "unit": unit,
                "unit_price": round(price / total, 2) if (price and total) else None,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            })
        print(kw, "done")
    with open(os.path.join(os.path.dirname(__file__), "data.json"), "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"saved {len(out)} products")

if __name__ == "__main__":
    main()
