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
    if request.url.path in OPEN_PATHS:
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
SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "cartlytic.support@gmail.com")
STATUS_URL = os.getenv("STATUS_URL", "")  # public UptimeRobot status page, optional
UPDATED = "December 15, 2026"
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
.fl{display:flex;flex-wrap:wrap;gap:8px 22px;margin-bottom:18px}.fl a{color:var(--mute);text-decoration:none}.fl a:hover{color:var(--ink);text-decoration:underline}
</style></head><body>
<div class="wrap">
<nav><span>Cartlytic <span style="color:var(--mute);font-weight:500">/ Seller Toolkit API</span></span><span><a href="/docs">Docs</a> &nbsp;&nbsp; <a href="#endpoints">Endpoints</a> &nbsp;&nbsp; <a href="#pricing">Pricing</a></span></nav>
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
<footer><div class="fl"><a href="/about">About</a><a href="/faq">FAQ</a><a href="/changelog">Changelog</a><a href="/status">Status</a><a href="/support">Support</a><a href="/terms">Terms</a><a href="/privacy">Privacy</a><a href="/acceptable-use">Acceptable Use</a><a href="/cookies">Cookies</a><a href="/disclaimer">Disclaimer</a></div>
&copy; 2026 Cartlytic &middot; <a href="mailto:__EMAIL__">__EMAIL__</a><br>Estimates only, not tax or legal advice. Marketplace fees and VAT rates are reviewed every quarter.</footer>
</div></body></html>
"""

@app.get("/", include_in_schema=False)
def home(request: Request):
    page = (LANDING.replace("__EMAIL__", SUPPORT_EMAIL).replace("__RAPID__", RAPIDAPI_URL).replace("__MARKET__", APIMARKET_URL)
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

# ---------------------------------------------------------------- INFO & LEGAL PAGES
SHELL = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>__TITLE__ | Cartlytic Seller Toolkit</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:wght@500;700;800&display=swap" rel="stylesheet">
<style>
:root{--bg:#EDF0F6;--ink:#0E1626;--mute:#4F5B73;--line:#C5CEE0;--tape:#2447F5;--paper:#fff}
@media(prefers-color-scheme:dark){:root{--bg:#0B1020;--ink:#E8EDF9;--mute:#9AA7C4;--line:#26314F;--tape:#7C93FF;--paper:#141B30}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.65 "Bricolage Grotesque",system-ui,sans-serif}
.w{max-width:760px;margin:0 auto;padding:0 24px}a{color:var(--tape)}
nav{padding:22px 0;font-weight:700;display:flex;justify-content:space-between}nav a{text-decoration:none;color:inherit}
h1{font-size:clamp(2rem,5vw,3rem);letter-spacing:-.03em;line-height:1.05;margin:24px 0 6px}
h2{font-size:1.25rem;margin:34px 0 6px;letter-spacing:-.01em}.up{color:var(--mute);margin:0 0 28px;font-size:15px}
p,li{color:var(--ink)}ul{padding-left:20px}li{margin:4px 0}
.q{border-top:1px solid var(--line);padding:16px 0}.q h2{margin:0 0 4px;font-size:1.1rem}.q p{margin:0}
.badge{display:inline-block;padding:6px 14px;border-radius:99px;font-weight:700;border:2px solid var(--line)}
.ok{border-color:#1a9d57;color:#1a9d57}.bad{border-color:#d33;color:#d33}
.ver{border-top:1px solid var(--line);padding:18px 0}.ver h2{margin:0 0 4px}
footer{margin:56px 0 48px;padding-top:24px;border-top:1px solid var(--line);color:var(--mute);font-size:14px}
.fl{display:flex;flex-wrap:wrap;gap:8px 20px;margin-bottom:14px}.fl a{color:var(--mute);text-decoration:none}.fl a:hover{text-decoration:underline}
</style></head><body><div class="w">
<nav><a href="/">Cartlytic <span style="font-weight:500;color:var(--mute)">/ Seller Toolkit API</span></a><a href="/">Home</a></nav>
<h1>__TITLE__</h1><p class="up">Last updated: __UPDATED__</p>
__BODY__
<footer><div class="fl"><a href="/about">About</a><a href="/faq">FAQ</a><a href="/changelog">Changelog</a><a href="/status">Status</a><a href="/support">Support</a><a href="/terms">Terms</a><a href="/privacy">Privacy</a><a href="/acceptable-use">Acceptable Use</a><a href="/cookies">Cookies</a><a href="/disclaimer">Disclaimer</a></div>
&copy; 2026 Cartlytic &middot; <a href="mailto:__EMAIL__">__EMAIL__</a></footer></div></body></html>"""

TERMS = """<h2>1. Acceptance</h2><p>By subscribing to or using the Seller Toolkit API (the "API"), you agree to these terms. If you do not agree, do not use the API. The API is provided by Cartlytic ("Cartlytic", "we").</p>
<h2>2. The service</h2><p>The API provides ecommerce calculations and validation tools: profit and fee estimates, VAT/GST calculations, barcode validation, shipping weight calculations, order risk scoring and SKU/slug generation.</p>
<h2>3. Estimates only</h2><p>All outputs are estimates for general information. Marketplace fees, tax rates and carrier rules change often and may differ from what applies to you. Outputs are not tax, legal, financial or fraud-prevention advice. You are responsible for verifying results and for every decision you make using them, including approving or declining orders. See our <a href="/disclaimer">Disclaimer</a>.</p>
<h2>4. Acceptable use</h2><p>You must follow our <a href="/acceptable-use">Acceptable Use Policy</a>.</p>
<h2>5. Plans, limits and fair use</h2><p>Usage is subject to the quotas and rate limits of the plan you choose on the marketplace where you subscribed. Requests over your limit may be rejected or charged under that plan. We may throttle or block usage that harms the service. Billing, refunds and subscriptions are handled by that marketplace.</p>
<h2>6. Availability</h2><p>The API is provided "as is" and "as available". We do not guarantee uninterrupted or error-free service and may change, suspend or discontinue features at any time, including for maintenance. See the <a href="/status">Status page</a>.</p>
<h2>7. Data</h2><p>See our <a href="/privacy">Privacy Policy</a>. Do not send sensitive personal data such as payment card numbers or passwords. If you send customer data such as email addresses to the order risk endpoint, you are responsible for having a lawful basis to do so.</p>
<h2>8. No warranty</h2><p>To the maximum extent permitted by law, we make no warranties, express or implied, including accuracy, merchantability, fitness for a particular purpose and non-infringement.</p>
<h2>9. Limitation of liability</h2><p>To the maximum extent permitted by law, Cartlytic is not liable for indirect, incidental, special or consequential damages, or for lost profits, revenue, data or business arising from your use of the API. Our total liability for any claim is limited to the amount you paid for the API in the three months before the claim arose.</p>
<h2>10. Suspension and termination</h2><p>We may suspend or end access if you breach these terms. You may stop using the API at any time by cancelling your subscription on the marketplace.</p>
<h2>11. Changes</h2><p>We may update these terms from time to time. Continued use after an update means you accept the new terms.</p>
<h2>12. Governing law</h2><p>These terms are governed by the laws of Kenya, without regard to conflict of law rules.</p>
<h2>13. Contact</h2><p><a href="mailto:__EMAIL__">__EMAIL__</a></p>"""

PRIVACY = """<h2>Who we are</h2><p>Cartlytic operates the Seller Toolkit API and this website. Contact: <a href="mailto:__EMAIL__">__EMAIL__</a>.</p>
<h2>What we collect</h2><ul><li><strong>Request data.</strong> The JSON you send is processed to produce a response. We do not intentionally store request or response bodies.</li>
<li><strong>Technical logs.</strong> Our hosting provider may log technical metadata such as IP address, time, endpoint and status code, which we use for security, debugging and abuse prevention.</li>
<li><strong>Support messages.</strong> If you email us, we keep your message and address to reply to you.</li></ul>
<h2>What we do not collect</h2><p>We do not run accounts or take payments ourselves. Subscriptions, billing and account details are handled by the marketplace you subscribe through (for example RapidAPI), under its own privacy policy. We do not sell personal data and do not use advertising trackers.</p>
<h2>Order risk endpoint</h2><p>If you send customer details (such as an email address) to the order risk endpoint, you are the data controller and must have a lawful basis to do so. We process that data only to return a score, and do not keep it.</p>
<h2>Third parties</h2><p>We use a hosting provider to run the API and Google Fonts to display this website. Those providers may receive technical data such as your IP address.</p>
<h2>Retention</h2><p>Server logs are kept only for the period set by our hosting provider. Support emails are kept as long as needed to resolve your request.</p>
<h2>Your rights</h2><p>You can ask us to access, correct or delete personal data we hold about you by emailing <a href="mailto:__EMAIL__">__EMAIL__</a>. We aim to handle personal data in line with applicable law, including Kenya's Data Protection Act, 2019.</p>
<h2>Changes</h2><p>We may update this policy and will change the date above when we do.</p>"""

AUP = """<p>This policy applies to everyone who uses the Seller Toolkit API. Breaking it may lead to throttling, suspension or removal of access.</p>
<h2>You may not</h2><ul><li>Use the API for anything unlawful, fraudulent or deceptive.</li>
<li>Overload or disrupt the service, or try to get around rate limits, quotas or authentication.</li>
<li>Scrape, copy or reverse engineer the API to build a competing product.</li>
<li>Resell or redistribute the API, or its raw output, as a competing API without written permission.</li>
<li>Use the order risk score to unlawfully discriminate against any person or group, or as the only basis for a decision that significantly affects someone.</li>
<li>Send malware, illegal content, payment card numbers, passwords or other sensitive data.</li>
<li>Share or publish API keys, or use someone else's key.</li></ul>
<h2>Reporting abuse</h2><p>Email <a href="mailto:__EMAIL__">__EMAIL__</a>.</p>"""

SUPPORT = """<p>Questions, bugs or feature requests? Email us and we will get back to you.</p>
<h2>Email</h2><p><a href="mailto:__EMAIL__">__EMAIL__</a></p>
<h2>Response time</h2><p>We aim to reply within 2 business days.</p>
<h2>Help us help you</h2><p>Please include the endpoint, the request you sent (without secrets), the response you got, and roughly when it happened.</p>
<h2>Other places</h2><p>Check the <a href="/faq">FAQ</a> and the <a href="/status">Status page</a> first. For billing, refunds or subscription changes, contact the marketplace you bought through.</p>"""

COOKIES = """<h2>Short version</h2><p>This website and the API do not set cookies and we do not use analytics or advertising trackers.</p>
<h2>Fonts</h2><p>Pages load fonts from Google Fonts, so your browser connects to Google's servers, which may receive your IP address.</p>
<h2>Marketplaces</h2><p>If you follow links to RapidAPI or other marketplaces, those sites use their own cookies under their own policies.</p>
<h2>Questions</h2><p><a href="mailto:__EMAIL__">__EMAIL__</a></p>"""

DISCLAIMER = """<p>The Seller Toolkit API gives estimates to help you make decisions. It is not a substitute for professional advice.</p>
<h2>Fees and profit</h2><p>Marketplace fees are default estimates and vary by category, seller plan and region. Override them in your request and check each marketplace's current fee schedule.</p>
<h2>Tax</h2><p>VAT/GST figures use standard rates only. Reduced rates, exemptions, thresholds, US sales tax and local rules are not covered. This is not tax advice, so confirm with a qualified accountant.</p>
<h2>Shipping</h2><p>Dimensional weight uses common carrier divisors. Carriers change their rules, so confirm with your carrier before relying on a figure.</p>
<h2>Barcodes</h2><p>A valid check digit shows that a code is well formed. It does not prove the code is registered or belongs to a given product.</p>
<h2>Order risk score</h2><p>The score is a rule-based guide and can produce false positives and false negatives. Use it to support your own review, not as the only reason to accept or decline an order.</p>
<h2>No guarantee</h2><p>We do our best to keep data current but do not guarantee accuracy, completeness or availability. See our <a href="/terms">Terms of Service</a>.</p>"""

ABOUT = """<p>Seller Toolkit is a set of ecommerce calculators in one API, built by <strong>Cartlytic</strong> for online sellers and the developers who build tools for them.</p>
<h2>Why it exists</h2><p>Every seller tool needs the same small pieces: fee math, VAT, barcode checks, shipping weight, order risk. Most teams rebuild them again and again. We built them once, tested them, and made them available through one API key.</p>
<h2>What is inside</h2><ul><li>Profit and marketplace fee calculator</li><li>VAT/GST calculator for 40+ countries</li><li>UPC, EAN, GTIN and ISBN validator</li><li>Dimensional and billable shipping weight</li><li>Order risk scoring</li><li>SKU and slug generator</li></ul>
<h2>Get in touch</h2><p>Feedback and feature ideas are welcome at <a href="mailto:__EMAIL__">__EMAIL__</a>.</p>"""

CHANGELOG = """<div class="ver"><h2>1.0.0 &mdash; December 15, 2026</h2><p>First public release.</p><ul>
<li>Profit and fee calculator for Amazon, eBay, Etsy, Walmart, Shopify and TikTok Shop</li>
<li>VAT/GST calculator and rates list for 40+ countries</li>
<li>UPC, EAN, GTIN and ISBN validation, plus check digit generator</li>
<li>Dimensional weight and billable weight calculator</li>
<li>Order risk scoring</li><li>SEO slug and SKU generator</li>
<li>Website, support, legal and status pages</li></ul></div>
<p class="up">New versions will be listed here, newest first.</p>"""

FAQ = """<div class="q"><h2>Is there a free plan?</h2><p>Yes. Subscribe to the free Basic plan on the marketplace to test every endpoint with a small monthly quota.</p></div>
<div class="q"><h2>How do I authenticate?</h2><p>Subscribe through a marketplace such as RapidAPI and use the API key it gives you. The marketplace passes your requests to our servers.</p></div>
<div class="q"><h2>How accurate are the fees and VAT rates?</h2><p>They are sensible defaults and reviewed regularly, but they change. Override them in your request when you need exact figures. See the <a href="/disclaimer">Disclaimer</a>.</p></div>
<div class="q"><h2>Which marketplaces and countries are supported?</h2><p>Amazon, eBay, Etsy, Walmart, Shopify and TikTok Shop for fees, and 40+ countries for VAT/GST. Use <code>custom</code> or override values for anything else.</p></div>
<div class="q"><h2>Is the order risk score a fraud guarantee?</h2><p>No. It is a rule-based guide to support your own review.</p></div>
<div class="q"><h2>Do you store my data?</h2><p>We do not intentionally store request or response bodies. See the <a href="/privacy">Privacy Policy</a>.</p></div>
<div class="q"><h2>The first request was slow. Why?</h2><p>If the service has been idle it can take up to a minute to wake up. After that responses are fast.</p></div>
<div class="q"><h2>How do billing and refunds work?</h2><p>Through the marketplace you subscribed on. Contact them for billing questions.</p></div>
<div class="q"><h2>Can I request a feature?</h2><p>Yes, email <a href="mailto:__EMAIL__">__EMAIL__</a>.</p></div>"""

STATUS = """<p><span id="b" class="badge">Checking&hellip;</span></p><p id="t" class="up"></p>
__STATUSLINK__
<p>If the service has been idle, the first request can take up to a minute to wake up. If the badge says unreachable for more than a few minutes, email <a href="mailto:__EMAIL__">__EMAIL__</a>.</p>
<script>
(function(){var b=document.getElementById('b'),t=document.getElementById('t');
function set(x,c){b.textContent=x;b.className='badge '+c;t.textContent='Checked '+new Date().toLocaleString()}
var ctl=new AbortController();setTimeout(function(){ctl.abort()},65000);
fetch('/health',{cache:'no-store',signal:ctl.signal}).then(function(r){return r.ok?r.json():Promise.reject()}).then(function(){set('All systems operational','ok')}).catch(function(){set('Unreachable','bad')});})();
</script>"""

PAGES = {"/terms": ("Terms of Service", TERMS), "/privacy": ("Privacy Policy", PRIVACY),
         "/acceptable-use": ("Acceptable Use Policy", AUP), "/support": ("Support", SUPPORT),
         "/cookies": ("Cookie Policy", COOKIES), "/disclaimer": ("Disclaimer", DISCLAIMER),
         "/about": ("About Seller Toolkit", ABOUT), "/changelog": ("Changelog", CHANGELOG),
         "/faq": ("FAQ", FAQ), "/status": ("Status", STATUS)}
OPEN_PATHS = {"/", "/health", "/docs", *PAGES}

def _register(path, title, body):
    @app.get(path, include_in_schema=False)
    def view():
        link = (f'<p><a href="{STATUS_URL}">View uptime history</a></p>' if STATUS_URL else "")
        html = (SHELL.replace("__BODY__", body).replace("__TITLE__", title)
                .replace("__STATUSLINK__", link).replace("__EMAIL__", SUPPORT_EMAIL).replace("__UPDATED__", UPDATED))
        return HTMLResponse(html)
for _p, (_t, _b) in PAGES.items():
    _register(_p, _t, _b)
