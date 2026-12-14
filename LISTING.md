# Seller Toolkit API: launch guide

## 1. Deploy (free/cheap)
Render / Railway / Fly.io -> deploy the Dockerfile.
Env vars: `RAPIDAPI_PROXY_SECRET` (from RapidAPI dashboard) and/or `GATEWAY_SECRET` (any random string; add it as a header at api.market gateway). Without them the API is open.
Check: `GET /health`, docs at `/docs`, spec at `/openapi.json`.

## 2. Publish
- **RapidAPI**: Add New API -> import `/openapi.json` -> set base URL -> add the proxy secret.
- **api.market**: Submit API -> upload OpenAPI spec -> set base URL.

## 3. Listing copy
**Name:** Seller Toolkit: Ecommerce Profit, VAT, Barcode, Shipping & Fraud
**Tagline:** 6 ecommerce tools, 1 API key. Calculate profit, tax, shipping weight, validate barcodes and score risky orders.
**Description:**
Everything an online seller or ecommerce dev keeps rebuilding, in one fast API.
- Profit & fee calculator (Amazon, eBay, Etsy, Walmart, Shopify, TikTok Shop) with target-margin pricing and .99 charm prices
- VAT/GST calculator for 40+ countries (add or remove tax)
- UPC / EAN / GTIN / ISBN validator + check digit generator
- Dimensional weight & billable weight (UPS, FedEx, DHL, USPS)
- Order fraud risk score with reasons and recommended action
- SEO slug + SKU generator
**Tags:** ecommerce, shopify, amazon, vat, tax, barcode, shipping, fraud, pricing, dropshipping

## 4. Pricing (suggested)
| Plan | Price | Requests/mo | Rate |
|---|---|---|---|
| Basic | $0 | 100 | 1/sec |
| Pro | $9.99 | 5,000 | 5/sec |
| Ultra | $29.99 | 50,000 | 10/sec |
| Mega | $79.99 | 250,000 | 25/sec |

## 5. Keep it fresh
- Marketplace fees in `MARKETS` and rates in `VAT` are defaults: review them every quarter and mention "last updated" in the listing.
- Add a "disclaimer: estimates only, not tax/legal advice" line to the description.
