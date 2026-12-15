"""Seller Toolkit API - ecommerce utilities in one gateway-ready service."""
import math, os, re
from typing import Optional, Literal
from fastapi import FastAPI, HTTPException, Header, Depends, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

PUBLIC_DOCS = os.getenv("PUBLIC_DOCS", "false").lower() == "true"  # set to true in Render to show /docs + /openapi.json
SECRETS = {os.getenv("RAPIDAPI_PROXY_SECRET"), os.getenv("GATEWAY_SECRET")} - {None, ""}

def guard(request: Request, x_rapidapi_proxy_secret: Optional[str] = Header(None, include_in_schema=False),
          x_gateway_secret: Optional[str] = Header(None, include_in_schema=False)):
    """If secrets are configured, only the marketplace gateway may call us."""
    if request.url.path in ("/", "/health", "/docs"):
        return
    if SECRETS and not ({x_rapidapi_proxy_secret, x_gateway_secret} & SECRETS):
        raise HTTPException(403, "Forbidden: call this API through the marketplace gateway.")

app = FastAPI(
    title="Seller Toolkit API",
    version="1.0.0",
    description="Profit & fee calculator, VAT calculator, barcode validator, shipping dimensional weight, "
                "order fraud scoring and SKU/slug generation for ecommerce sellers and developers.",
    dependencies=[Depends(guard)],
    docs_url=None, redoc_url=None,
    openapi_url="/openapi.json" if PUBLIC_DOCS else None,
)

@app.get("/health", tags=["Meta"])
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

# ---------------------------------------------------------------- LANDING PAGE
RAPIDAPI_URL = os.getenv("RAPIDAPI_URL", "#")   # set these in Render > Environment
APIMARKET_URL = os.getenv("APIMARKET_URL", "#")
LANDING = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Seller Toolkit API: profit, VAT, barcodes, shipping weight, fraud score</title>
<meta name="description" content="Six ecommerce calculators in one API: marketplace profit, VAT, barcode validation, dimensional weight, order risk and SKU slugs.">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:wght@500;700;800&family=IBM+Plex+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
:root{--bg:#EDF0F6;--ink:#0E1626;--mute:#4F5B73;--line:#C5CEE0;--tape:#2447F5;--on-tape:#fff;--paper:#fff;--tag:#FFD23F}
@media(prefers-color-scheme:dark){:root{--bg:#0B1020;--ink:#E8EDF9;--mute:#9AA7C4;--line:#26314F;--tape:#7C93FF;--on-tape:#0B1020;--paper:#141B30}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.55 "Bricolage Grotesque",system-ui,sans-serif}
a{color:inherit}.wrap{max-width:1080px;margin:0 auto;padding:0 24px}
:focus-visible{outline:3px solid var(--tape);outline-offset:3px}
nav{display:flex;justify-content:space-between;align-items:center;padding:22px 0;font-weight:700}
nav a{text-decoration:none;font-weight:500;color:var(--mute)}nav a:hover{color:var(--ink)}
.hero{display:grid;grid-template-columns:1.1fr .9fr;gap:56px;align-items:center;padding:48px 0 72px}
h1{font-size:clamp(2.6rem,6vw,4.6rem);line-height:.98;letter-spacing:-.03em;margin:0 0 20px;font-weight:800}
.lead{font-size:1.2rem;color:var(--mute);max-width:34ch;margin:0 0 30px}
.btns{display:flex;gap:12px;flex-wrap:wrap}
.btn{display:inline-block;padding:13px 22px;border-radius:10px;font-weight:700;text-decoration:none;border:2px solid var(--ink)}
.btn.p{background:var(--tape);border-color:var(--tape);color:var(--on-tape)}
.btn:hover{transform:translateY(-1px)}
.receipt{position:relative;background:var(--paper);padding:26px 26px 34px;font:14.5px/1.9 "IBM Plex Mono",monospace;border:1px solid var(--line);transform:rotate(1.2deg);box-shadow:0 18px 40px -22px rgba(14,22,38,.45)}
.receipt:after{content:"";position:absolute;left:-1px;right:-1px;bottom:-11px;height:12px;background:linear-gradient(-45deg,transparent 7px,var(--paper) 0) 0 0/16px 12px,linear-gradient(45deg,transparent 7px,var(--paper) 0) 0 0/16px 12px}
.receipt h2{font:700 13px "IBM Plex Mono";margin:0 0 12px;color:var(--mute);letter-spacing:.02em}
.row{display:flex;justify-content:space-between;border-bottom:1px dashed var(--line)}
.row.net{border:0;margin-top:10px;font-weight:500;font-size:1.05rem}
.tag{display:inline-block;background:var(--tag);color:#0E1626;padding:2px 10px;font-weight:500;border-radius:3px}
.eq{color:var(--mute);font-size:12.5px;margin-top:14px;line-height:1.5}
section{padding:56px 0;border-top:1px solid var(--line)}
h2.s{font-size:2rem;letter-spacing:-.02em;margin:0 0 8px}
p.sub{color:var(--mute);margin:0 0 28px;max-width:56ch}
table{width:100%;border-collapse:collapse;font-size:16px}
th,td{text-align:left;padding:14px 12px 14px 0;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mute);font-weight:500}
code,pre{font-family:"IBM Plex Mono",monospace}
td code{font-size:13.5px;white-space:nowrap}
.m{font-size:12px;border:1px solid var(--line);border-radius:4px;padding:1px 6px;margin-right:8px;color:var(--mute)}
pre{background:var(--ink);color:var(--bg);padding:22px;border-radius:12px;overflow-x:auto;font-size:13.5px;line-height:1.7;margin:0}
.scroll{overflow-x:auto}
footer{padding:36px 0 56px;color:var(--mute);font-size:14px;border-top:1px solid var(--line)}
@media(max-width:820px){.hero{grid-template-columns:1fr;gap:44px;padding-top:24px}.receipt{transform:none}}
@media(prefers-reduced-motion:no-preference){.receipt{animation:drop .7s cubic-bezier(.2,.8,.2,1) both}@keyframes drop{from{opacity:0;transform:translateY(-18px) rotate(-1deg)}}}
.strip{display:flex;gap:44px;flex-wrap:wrap;padding:26px 0;border-top:1px solid var(--line);color:var(--mute);font-size:15px}
.strip b{color:var(--ink);font-size:1.9rem;display:block;letter-spacing:-.02em;line-height:1.2}
.plans{display:grid;grid-template-columns:repeat(4,1fr);gap:16px}
.plan{background:var(--paper);border:1px solid var(--line);border-radius:14px;padding:22px}
.plan.hot{border:2px solid var(--tape)}.plan h3{margin:0 0 6px;font-size:1.05rem}
.plan .pr{font-size:2.1rem;font-weight:800;letter-spacing:-.02em}.plan .pr small{font-size:.9rem;font-weight:500;color:var(--mute)}
.plan ul{list-style:none;padding:0;margin:14px 0 0;color:var(--mute);font-size:15px}.plan li{padding:3px 0}
@media(max-width:820px){.plans{grid-template-columns:1fr 1fr}}@media(max-width:520px){.plans{grid-template-columns:1fr}}
</style></head><body>
<div class="wrap">
<nav><span>Seller Toolkit API</span><span><a href="/docs">Docs</a> &nbsp;&nbsp; <a href="#endpoints">Endpoints</a> &nbsp;&nbsp; <a href="#pricing">Pricing</a></span></nav>
<header class="hero"><div>
<h1>Seller math, as an API.</h1>
<p class="lead">Profit after marketplace fees, VAT, shipping weight, barcode checks and order risk. Six tools, one key.</p>
<div class="btns"><a class="btn p" href="__RAPID__">Get an API key</a><a class="btn" href="/docs">Try it in the docs</a></div>
</div>
<div class="receipt" role="img" aria-label="Example profit breakdown for an Etsy sale">
<h2>POST /v1/profit &mdash; etsy</h2>
<div class="row"><span>Sale price</span><span>$20.99</span></div>
<div class="row"><span>Etsy fees</span><span>-$2.44</span></div>
<div class="row"><span>Item cost</span><span>-$8.00</span></div>
<div class="row"><span>Shipping</span><span>-$4.00</span></div>
<div class="row net"><span>Net profit</span><span class="tag">$6.55</span></div>
<div class="eq">margin 31.2% &nbsp; roi 54.6% &nbsp; break-even $13.76</div>
</div></header>
<div class="strip"><div><b>6</b>marketplaces covered</div><div><b>40+</b>countries for VAT/GST</div><div><b>9</b>JSON endpoints</div><div><b>1</b>API key for all of it</div></div>
<section id="endpoints"><h2 class="s">What you can call</h2>
<p class="sub">Every endpoint returns plain JSON. Fees and VAT rates are defaults you can override per request.</p>
<div class="scroll"><table>
<tr><th>Endpoint</th><th>What it does</th></tr>
<tr><td><span class="m">POST</span><code>/v1/profit</code></td><td>Marketplace fees, net profit, margin, ROI and a target-margin price for Amazon, eBay, Etsy, Walmart, Shopify and TikTok Shop.</td></tr>
<tr><td><span class="m">GET</span><code>/v1/tax/vat</code></td><td>Add or remove VAT/GST for 40+ countries. <code>/v1/tax/rates</code> lists them all.</td></tr>
<tr><td><span class="m">GET</span><code>/v1/barcode/validate</code></td><td>Validate UPC, EAN, GTIN and ISBN. <code>/v1/barcode/check-digit</code> builds the last digit.</td></tr>
<tr><td><span class="m">POST</span><code>/v1/shipping/dim-weight</code></td><td>Dimensional vs actual weight and the billable weight for UPS, FedEx, DHL and USPS.</td></tr>
<tr><td><span class="m">POST</span><code>/v1/fraud/score</code></td><td>Order risk from 0 to 100 with the reasons and a suggested action.</td></tr>
<tr><td><span class="m">POST</span><code>/v1/product/slug</code></td><td>SEO slug, SKU and trimmed title from a product name, brand and variant.</td></tr>
</table></div></section>
<section><h2 class="s">One request, one answer</h2>
<p class="sub">Send your key in the marketplace headers and you get JSON back in milliseconds.</p>
<pre>curl -X POST "https://__HOST__/v1/profit" \
  -H "Content-Type: application/json" \
  -H "X-RapidAPI-Key: YOUR_KEY" \
  -d '{"marketplace":"etsy","cost_of_goods":8,"shipping_cost":4,"target_margin_pct":0.3}'</pre>
<div class="btns" style="margin-top:26px"><a class="btn p" href="__RAPID__">Subscribe on RapidAPI</a><a class="btn" href="__MARKET__">Find us on api.market</a></div>
</section>
<section id="pricing"><h2 class="s">Simple pricing</h2>
<p class="sub">Start free, upgrade when you ship. Billed through the marketplace you subscribe on.</p>
<div class="plans">
<div class="plan"><h3>Basic</h3><div class="pr">$0</div><ul><li>100 requests / month</li><li>1 request / sec</li><li>All endpoints</li></ul></div>
<div class="plan hot"><h3>Pro</h3><div class="pr">$9.99<small>/mo</small></div><ul><li>5,000 requests / month</li><li>5 requests / sec</li><li>All endpoints</li></ul></div>
<div class="plan"><h3>Ultra</h3><div class="pr">$29.99<small>/mo</small></div><ul><li>50,000 requests / month</li><li>10 requests / sec</li><li>All endpoints</li></ul></div>
<div class="plan"><h3>Mega</h3><div class="pr">$79.99<small>/mo</small></div><ul><li>250,000 requests / month</li><li>25 requests / sec</li><li>All endpoints</li></ul></div>
</div></section>
<footer>Estimates only, not tax or legal advice. Marketplace fees and VAT rates are reviewed every quarter.</footer>
</div></body></html>
"""

@app.get("/", include_in_schema=False)
def home(request: Request):
    page = (LANDING.replace("__RAPID__", RAPIDAPI_URL).replace("__MARKET__", APIMARKET_URL)
            .replace("__HOST__", request.headers.get("host", "your-api.onrender.com")))
    if not PUBLIC_DOCS:
        page = (page.replace('<a href="/docs">Docs</a> &nbsp;&nbsp; ', '')
                    .replace('<a class="btn" href="/docs">Try it in the docs</a>', '<a class="btn" href="#pricing">See pricing</a>'))
    return HTMLResponse(page)

DOCS = """<!doctype html><html><head><meta charset="utf-8"><title>Seller Toolkit API Docs</title>
<meta name="viewport" content="width=device-width, initial-scale=1"></head><body>
<script id="api-reference" data-url="/openapi.json" data-configuration='{"theme":"purple","layout":"modern","defaultHttpClient":{"targetKey":"python","clientKey":"requests"}}'></script>
<script src="https://cdn.jsdelivr.net/npm/@scalar/api-reference"></script></body></html>"""

@app.get("/docs", include_in_schema=False)
def docs():
    if not PUBLIC_DOCS:
        raise HTTPException(404, "Not Found")
    return HTMLResponse(DOCS)
