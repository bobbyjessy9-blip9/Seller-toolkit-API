"""Seller Toolkit API - ecommerce utilities in one gateway-ready service."""
import math, os, re
from typing import Optional, Literal
from fastapi import FastAPI, HTTPException, Header, Depends, Query
from pydantic import BaseModel, Field

SECRETS = {os.getenv("RAPIDAPI_PROXY_SECRET"), os.getenv("GATEWAY_SECRET")} - {None, ""}

def guard(x_rapidapi_proxy_secret: Optional[str] = Header(None, include_in_schema=False),
          x_gateway_secret: Optional[str] = Header(None, include_in_schema=False)):
    """If secrets are configured, only the marketplace gateway may call us."""
    if SECRETS and not ({x_rapidapi_proxy_secret, x_gateway_secret} & SECRETS):
        raise HTTPException(403, "Forbidden: call this API through the marketplace gateway.")

app = FastAPI(
    title="Seller Toolkit API",
    version="1.0.0",
    description="Profit & fee calculator, VAT calculator, barcode validator, shipping dimensional weight, "
                "order fraud scoring and SKU/slug generation for ecommerce sellers and developers.",
    dependencies=[Depends(guard)],
)

@app.get("/health", tags=["Meta"], dependencies=[])
def health():
    return {"status": "ok"}

# ---------------------------------------------------------------- PROFIT
# (percentage fee, fixed fee per order). Defaults - override with fee_pct / fixed_fee.
MARKETS = {
    "amazon": (0.15, 0.0), "ebay": (0.1325, 0.30), "etsy": (0.095, 0.45),
    "walmart": (0.15, 0.0), "shopify": (0.029, 0.30), "tiktok_shop": (0.06, 0.30), "custom": (0.0, 0.0),
}

def charm(p: float) -> float:
    return round(math.ceil(p + 0.01) - 0.01, 2)

class ProfitIn(BaseModel):
    marketplace: Literal["amazon", "ebay", "etsy", "walmart", "shopify", "tiktok_shop", "custom"] = "amazon"
    selling_price: Optional[float] = Field(None, gt=0, description="Price per unit. Omit if using target_margin_pct.")
    cost_of_goods: float = Field(..., ge=0)
    shipping_cost: float = Field(0, ge=0, description="Your shipping cost per unit")
    other_costs: float = Field(0, ge=0, description="FBA fees, packaging, ads... per unit")
    quantity: int = Field(1, ge=1, le=1_000_000)
    fee_pct: Optional[float] = Field(None, ge=0, lt=1, description="Override percentage fee, e.g. 0.12")
    fixed_fee: Optional[float] = Field(None, ge=0, description="Override fixed fee per unit")
    target_margin_pct: Optional[float] = Field(None, gt=0, lt=0.95, description="e.g. 0.25 = 25% margin")

@app.post("/v1/profit", tags=["Profit"], summary="Marketplace fee + profit calculator")
def profit(b: ProfitIn):
    pct, fixed = MARKETS[b.marketplace]
    pct = b.fee_pct if b.fee_pct is not None else pct
    fixed = b.fixed_fee if b.fixed_fee is not None else fixed
    costs = b.cost_of_goods + b.shipping_cost + b.other_costs
    out = {"marketplace": b.marketplace, "fee_pct_used": pct, "fixed_fee_used": fixed,
           "break_even_price": round((costs + fixed) / (1 - pct), 2)}
    if b.target_margin_pct:
        d = 1 - pct - b.target_margin_pct
        if d <= 0:
            raise HTTPException(422, "Target margin + fees exceed 100% of price.")
        rec = (costs + fixed) / d
        out["recommended_price"] = round(rec, 2)
        out["recommended_price_charm"] = charm(rec)
    price = b.selling_price or out.get("recommended_price")
    if price is None:
        raise HTTPException(422, "Provide selling_price or target_margin_pct.")
    fees = price * pct + fixed
    net = price - fees - costs
    out.update({
        "selling_price": round(price, 2), "fees_per_unit": round(fees, 2),
        "net_profit_per_unit": round(net, 2), "margin_pct": round(net / price * 100, 2),
        "roi_pct": round(net / costs * 100, 2) if costs else None,
        "total_revenue": round(price * b.quantity, 2), "total_net_profit": round(net * b.quantity, 2),
    })
    return out

# ---------------------------------------------------------------- VAT
VAT = {"AT": 20, "BE": 21, "BG": 20, "HR": 25, "CY": 19, "CZ": 21, "DK": 25, "EE": 24, "FI": 25.5,
       "FR": 20, "DE": 19, "GR": 24, "HU": 27, "IE": 23, "IT": 22, "LV": 21, "LT": 21, "LU": 17,
       "MT": 18, "NL": 21, "PL": 23, "PT": 23, "RO": 21, "SK": 23, "SI": 22, "ES": 21, "SE": 25,
       "GB": 20, "NO": 25, "CH": 8.1, "IS": 24, "TR": 20, "AU": 10, "NZ": 15, "CA": 5, "JP": 10,
       "IN": 18, "ZA": 15, "KE": 16, "NG": 7.5, "AE": 5, "SG": 9}

@app.get("/v1/tax/rates", tags=["Tax"], summary="List standard VAT/GST rates")
def rates():
    return {"rates_pct": VAT, "note": "Standard rates only. Reduced rates and US sales tax not included."}

@app.get("/v1/tax/vat", tags=["Tax"], summary="Add or remove VAT/GST from an amount")
def vat(country: str = Query(..., min_length=2, max_length=2, examples=["DE"]),
        amount: float = Query(..., gt=0),
        mode: Literal["add", "remove"] = "add",
        rate_pct: Optional[float] = Query(None, ge=0, le=100, description="Override the default rate")):
    c = country.upper()
    r = rate_pct if rate_pct is not None else VAT.get(c)
    if r is None:
        raise HTTPException(404, f"No rate for {c}. Pass rate_pct manually.")
    if mode == "add":
        net, gross = amount, amount * (1 + r / 100)
    else:
        net, gross = amount / (1 + r / 100), amount
    return {"country": c, "rate_pct": r, "net": round(net, 2), "vat": round(gross - net, 2), "gross": round(gross, 2)}

# ---------------------------------------------------------------- BARCODE
def gs1_check(body: str) -> int:
    s = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - s % 10) % 10

@app.get("/v1/barcode/validate", tags=["Barcode"], summary="Validate UPC/EAN/GTIN/ISBN")
def barcode(code: str = Query(..., examples=["4006381333931"])):
    c = re.sub(r"[\s-]", "", code).upper()
    if re.fullmatch(r"\d{9}[\dX]", c):
        t = sum((10 - i) * (10 if ch == "X" else int(ch)) for i, ch in enumerate(c))
        return {"code": c, "type": "ISBN-10", "valid": t % 11 == 0}
    types = {8: "EAN-8", 12: "UPC-A", 13: "EAN-13", 14: "GTIN-14"}
    if not c.isdigit() or len(c) not in types:
        return {"code": c, "type": None, "valid": False, "reason": "Must be 8, 12, 13 or 14 digits (or ISBN-10)."}
    expected = gs1_check(c[:-1])
    t = types[len(c)]
    if t == "EAN-13" and c[:3] in ("978", "979"):
        t = "ISBN-13 (EAN-13)"
    return {"code": c, "type": t, "valid": expected == int(c[-1]), "expected_check_digit": expected}

@app.get("/v1/barcode/check-digit", tags=["Barcode"], summary="Generate the check digit for a barcode body")
def check_digit(body: str = Query(..., description="7, 11, 12 or 13 digits without check digit", examples=["400638133393"])):
    if not body.isdigit() or len(body) not in (7, 11, 12, 13):
        raise HTTPException(422, "Body must be 7, 11, 12 or 13 digits.")
    d = gs1_check(body)
    return {"check_digit": d, "full_code": body + str(d)}

# ---------------------------------------------------------------- SHIPPING
class DimIn(BaseModel):
    length: float = Field(..., gt=0); width: float = Field(..., gt=0); height: float = Field(..., gt=0)
    weight: float = Field(..., gt=0, description="Actual weight")
    units: Literal["metric", "imperial"] = "metric"  # metric: cm/kg, imperial: in/lb
    carrier: Literal["generic", "ups", "fedex", "dhl", "usps"] = "generic"
    quantity: int = Field(1, ge=1, le=10000)

@app.post("/v1/shipping/dim-weight", tags=["Shipping"], summary="Dimensional vs actual weight, billable weight")
def dim(b: DimIn):
    div = (166 if b.carrier == "usps" else 139) if b.units == "imperial" else 5000
    vol = b.length * b.width * b.height
    dimw = vol / div
    billable = max(dimw, b.weight)
    return {"divisor": div, "volume": round(vol, 2), "dimensional_weight": round(dimw, 2),
            "actual_weight": b.weight, "billable_weight": round(billable, 2),
            "billed_by": "dimensional" if dimw > b.weight else "actual",
            "total_billable_weight": round(billable * b.quantity, 2),
            "weight_unit": "kg" if b.units == "metric" else "lb"}

# ---------------------------------------------------------------- FRAUD
DISPOSABLE = {"mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "yopmail.com",
              "trashmail.com", "sharklasers.com", "getnada.com", "throwawaymail.com", "dispostable.com",
              "maildrop.cc", "temp-mail.org", "fakeinbox.com"}

class FraudIn(BaseModel):
    email: str
    amount: float = Field(..., gt=0)
    item_count: int = Field(1, ge=1)
    billing_country: str = Field(..., min_length=2, max_length=2)
    shipping_country: str = Field(..., min_length=2, max_length=2)
    ip_country: Optional[str] = Field(None, min_length=2, max_length=2)
    is_first_order: bool = True
    express_shipping: bool = False
    freight_forwarder_address: bool = False

@app.post("/v1/fraud/score", tags=["Fraud"], summary="Rule-based order risk score (0-100)")
def fraud(b: FraudIn):
    s, why = 0, []
    def add(n, msg): nonlocal s; s += n; why.append(msg)
    local, _, dom = b.email.lower().partition("@")
    if not dom or "." not in dom: add(30, "Invalid email format")
    if dom in DISPOSABLE: add(25, "Disposable email domain")
    if sum(ch.isdigit() for ch in local) >= 5: add(5, "Email has many digits")
    if b.amount > 1500: add(25, "Very high order value")
    elif b.amount > 500: add(15, "High order value")
    if b.billing_country.upper() != b.shipping_country.upper(): add(15, "Billing/shipping country mismatch")
    if b.ip_country and b.ip_country.upper() != b.billing_country.upper(): add(20, "IP country differs from billing country")
    if b.is_first_order and b.amount > 300: add(10, "Large first order")
    if b.is_first_order and b.express_shipping: add(10, "First order with express shipping")
    if b.freight_forwarder_address: add(15, "Freight forwarder address")
    if b.item_count >= 5: add(10, "Bulk quantity")
    s = min(s, 100)
    level = "low" if s < 25 else "medium" if s < 55 else "high"
    action = {"low": "approve", "medium": "manual_review", "high": "hold_or_decline"}[level]
    return {"risk_score": s, "risk_level": level, "recommended_action": action, "reasons": why}

# ---------------------------------------------------------------- PRODUCT
class SlugIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    brand: Optional[str] = None
    variant: Optional[str] = Field(None, description="e.g. 'Black / XL'")

def _clean(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-")

@app.post("/v1/product/slug", tags=["Product"], summary="SEO slug + SKU suggestion")
def slug(b: SlugIn):
    words = [w for w in _clean(b.title).split("-") if w]
    sku_parts = [(_clean(b.brand or "")[:3] or "GEN").upper()]
    sku_parts += [w[:3].upper() for w in words[:3]]
    if b.variant:
        sku_parts += [v[:3].upper() for v in _clean(b.variant).split("-") if v][:2]
    return {"slug": "-".join(words[:8]), "sku": "-".join(sku_parts),
            "seo_title": (b.title if len(b.title) <= 60 else b.title[:57] + "...")}
