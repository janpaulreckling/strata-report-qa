"""Regenerate the synthetic campaign exports and keep the datasets reproducible.

Fictional agency (Arbor Growth) and fictional clients only. Fixed random seed:
running this script twice produces byte-identical CSVs.

Usage (from the repo root):
    python scripts/generate_synthetic_data.py

The draft_report.md files are written by hand, not by this script. Their numbers
are the engine's ground truth, rounded to two decimals (see README).
"""
import csv
import datetime as dt
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "data" / "synthetic"
PRIOR = [dt.date(2026, 11, 23) + dt.timedelta(i) for i in range(7)]   # 11-23 .. 11-29
CURR = [dt.date(2026, 11, 30) + dt.timedelta(i) for i in range(7)]    # 11-30 .. 12-06
rng = random.Random(20261206)


def jit(x, pct):
    return x * (1 + rng.uniform(-pct, pct))


def ads_day(spend, impr, ctr, cvr, aov, scale=1.0):
    s = round(jit(spend * scale, 0.10), 2)
    im = int(round(jit(impr * scale, 0.10)))
    clicks = int(round(im * ctr * (1 + rng.uniform(-0.08, 0.08))))
    conv = int(round(clicks * cvr * (1 + rng.uniform(-0.12, 0.12))))
    rev = round(conv * aov * (1 + rng.uniform(-0.08, 0.08)), 2)
    return s, im, clicks, conv, rev


def write(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


# ---------------- VoltGear (USD e-commerce, platform-reported conversions)
VG_FILES = {"google_ads": "google_ads.csv", "meta_ads": "meta_ads.csv", "amazon_retail": "amazon_retail.csv"}
VG_HDR = ["date", "channel", "campaign_id", "campaign_name", "spend", "impressions",
          "clicks", "conversions", "revenue", "currency", "deduplicated"]
VG = {
    "google_ads": [
        ("G-SHOP-01", "Shopping - Core", 150, 30000, 0.021, 0.035, 78, 1.06),
        ("G-SHOP-02", "Non-brand Search", 180, 22000, 0.025, 0.040, 64, 1.06),
        ("G-SHOP-03", "Brand Search", 110, 9000, 0.045, 0.080, 72, 1.06),
    ],
    "meta_ads": [
        ("M-PROSP-01", "Prospecting Video", 210, 60000, 0.012, 0.025, 58, 1.0),
        ("M-RETARG-02", "Retargeting Catalog", 90, 14000, 0.020, 0.050, 66, 1.0),
    ],
    "amazon_retail": [
        ("A-SP-01", "Sponsored Products", 160, 26000, 0.030, 0.090, 42, 1.0),
        ("A-SB-02", "Sponsored Brands", 90, 12000, 0.025, 0.070, 55, 1.0),
    ],
}
MISSING_AMAZON_DAY = dt.date(2026, 12, 3)
for channel, camps in VG.items():
    rows = []
    for d in PRIOR + CURR:
        for cid, name, spend, impr, ctr, cvr, aov, cur_scale in camps:
            if channel == "amazon_retail" and d == MISSING_AMAZON_DAY:
                continue  # planted: one missing day
            scale = cur_scale if d in CURR else 1.0
            s, im, cl, cv, rv = ads_day(spend, impr, ctr, cvr, aov, scale)
            rows.append([d.isoformat(), channel, cid, name, f"{s:.2f}", im, cl, cv, f"{rv:.2f}", "USD", "false"])
    if channel == "meta_ads":
        # planted: one exact duplicate row inside the current week
        dup_idx = next(i for i, r in enumerate(rows) if r[0] == CURR[3].isoformat() and r[2] == "M-PROSP-01")
        rows.insert(dup_idx + 1, list(rows[dup_idx]))
    write(ROOT / "voltgear" / VG_FILES[channel], VG_HDR, rows)

# ---------------- PanelVerse (subscription; prior comparison period has only 3 days)
PV_HDR = ["date", "channel", "campaign_id", "campaign_name", "spend", "impressions",
          "clicks", "conversions", "revenue", "new_customers", "currency", "deduplicated"]
PV = {
    "paid_social": ("paid_social.csv", [
        ("PS-TRIAL-01", "Free Trial - Prospecting", 300, 24000, 0.010, 0.030, 39, 1.0),
        ("PS-TRIAL-02", "Free Trial - Lookalike", 170, 15000, 0.008, 0.028, 39, 1.0),
    ]),
    "paid_search": ("paid_search.csv", [
        ("PSR-BRAND-01", "Brand Terms", 120, 6000, 0.060, 0.060, 39, 1.0),
        ("PSR-GEN-02", "Generic Subscription Terms", 260, 18000, 0.018, 0.035, 39, 1.0),
    ]),
}
for channel, (fname, camps) in PV.items():
    rows = []
    for d in PRIOR[4:] + CURR:  # prior period: only 11-27..11-29 exists
        for cid, name, spend, impr, ctr, cvr, aov, _ in camps:
            cur = d in CURR
            # Current week: cost per trial rises (conversion rate softens, spend up)
            scale = 1.12 if (cur and channel == "paid_social") else 1.0
            s, im, cl, cv, rv = ads_day(spend, impr, ctr, cvr * (0.82 if cur and channel == "paid_social" else 1.0), aov, scale)
            if channel == "paid_social" and cur:
                cv = max(1, cv)
            new_c = max(0, cv - rng.randint(0, 1))
            rows.append([d.isoformat(), channel, cid, name, f"{s:.2f}", im, cl, cv, f"{rv:.2f}", new_c, "USD", "false"])
    write(ROOT / "panelverse" / fname, PV_HDR, rows)

# ---------------- Kestrel Cloud (B2B SaaS, CRM-deduplicated, clean data)
KS_HDR = ["date", "channel", "campaign_id", "campaign_name", "spend", "impressions",
          "clicks", "conversions", "revenue", "new_customers", "sqls", "pipeline_usd", "currency", "deduplicated"]
KS = {
    "linkedin_ads": ("linkedin_ads.csv", [
        ("LI-ABM-01", "ABM Accounts - Demo", 420, 38000, 0.006, 0.030, 0, 0.36, 3000),
        ("LI-LEADGEN-02", "Lead Gen - Ops Leaders", 260, 30000, 0.004, 0.025, 0, 0.30, 1800),
    ]),
    "google_search": ("google_search.csv", [
        ("GS-BRAND-01", "Brand Terms", 180, 12000, 0.050, 0.060, 0, 0.45, 2600),
        ("GS-NONBRAND-02", "Generic Revenue Ops Terms", 340, 52000, 0.020, 0.030, 0, 0.30, 2200),
    ]),
}
for channel, (fname, camps) in KS.items():
    rows = []
    for d in PRIOR + CURR:
        cur = d in CURR
        for cid, name, spend, impr, ctr, cvr, _, nc_rate, pipe in camps:
            s, im, cl, cv, _ = ads_day(spend, impr, ctr, cvr, 0, 1.0)
            # Current week: spend +5%, new customers slightly lower -> CAC rises
            if cur:
                s = round(s * 1.05, 2)
            nc = sum(1 for _ in range(cv) if rng.random() < nc_rate)
            if cur:
                nc = max(0, nc - (1 if rng.random() < 0.5 else 0))
            sqls = max(0, round(nc * 2.2 + rng.uniform(-1, 1)))
            pl = round(jit(pipe * (1.05 if cur else 1.0), 0.15), 2)
            rows.append([d.isoformat(), channel, cid, name, f"{s:.2f}", im, cl, cv, "0.00", nc, sqls, f"{pl:.2f}", "USD", "true"])
    write(ROOT / "kestrel" / fname, KS_HDR, rows)
print("ok")
