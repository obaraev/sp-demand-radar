"""SP Demand Radar — daily scan of São Paulo search demand vs. local supply.

Each run:
  1. picks today's category (rotates by weekday),
  2. expands its seed terms into real search queries with São Paulo city volume, CPC and
     24 months of history (DataForSEO Google Ads keywords_for_keywords),
  3. checks supply on Google Maps for the most promising queries,
  4. scores every query: demand x value x growth x gap,
  5. saves everything to docs/data/ for the dashboard and remembers it across runs.

Env: DATAFORSEO_LOGIN, DATAFORSEO_PASSWORD. MOCK=1 runs offline with fake data.
Optional: CATEGORY=<key> to force a category.
"""
import base64
import datetime as dt
import json
import math
import os
import random
import statistics
import sys
import time
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "docs" / "data"
API = "https://api.dataforseo.com/v3"
MOCK = os.environ.get("MOCK") == "1"
TODAY = dt.date.today()


# ---------------------------------------------------------------- storage

def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def save_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- API

class Budget(Exception):
    pass


class Client:
    def __init__(self, state, budget):
        self.state = state
        self.budget = budget
        login = os.environ.get("DATAFORSEO_LOGIN", "")
        pw = os.environ.get("DATAFORSEO_PASSWORD", "")
        combo = os.environ.get("DATAFORSEO", "").strip()  # one secret: "login:password" or its Base64
        if login and pw:
            self.auth = base64.b64encode(f"{login}:{pw}".encode()).decode()
        elif ":" in combo:
            self.auth = base64.b64encode(combo.encode()).decode()
        else:
            self.auth = combo
        self.missing = not MOCK and not self.auth
        self.run_cost = 0.0
        self.lock = threading.Lock()

    def month_spend(self):
        return self.state.setdefault("spend", {}).get(TODAY.strftime("%Y-%m"), 0.0)

    def _add_cost(self, cost):
        with self.lock:
            self._add_cost_unlocked(cost)

    def _add_cost_unlocked(self, cost):
        cost = float(cost or 0)
        self.run_cost += cost
        key = TODAY.strftime("%Y-%m")
        spend = self.state.setdefault("spend", {})
        spend[key] = round(spend.get(key, 0.0) + cost, 4)

    def call(self, method, path, body=None):
        if self.missing:
            raise RuntimeError("DataForSEO key not found: set secret DATAFORSEO (login:password or Base64), or DATAFORSEO_LOGIN + DATAFORSEO_PASSWORD")
        if self.month_spend() >= self.budget:
            raise Budget(f"monthly budget ${self.budget} reached")
        if MOCK:
            return mock_response(path, body)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(API + path, data=data, method=method, headers={
            "Authorization": "Basic " + self.auth, "Content-Type": "application/json"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    resp = json.loads(r.read().decode())
                break
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt == 2:
                    raise
                time.sleep(10 * (attempt + 1))
        self._add_cost(resp.get("cost"))
        if resp.get("status_code") != 20000:
            raise RuntimeError(f"API error {resp.get('status_code')}: {resp.get('status_message')}")
        task = resp["tasks"][0]
        if task.get("status_code") != 20000:
            raise RuntimeError(f"Task error {task.get('status_code')}: {task.get('status_message')}")
        return task.get("result") or []


# ---------------------------------------------------------------- steps

def resolve_location(client, cfg, state, log):
    if state.get("location_code"):
        return state["location_code"]
    code = cfg["fallback_location_code"]
    try:
        locs = client.call("GET", "/keywords_data/google_ads/locations/br")
        target = cfg["city_search"].lower()
        cities = [l for l in locs if (l.get("location_type") or "").lower() == "city"
                  and l.get("location_name", "").lower().startswith(target + ",")]
        if cities:
            code = cities[0]["location_code"]
            state["location_code"] = code  # cache only a real match
            log.append(f"location resolved: {cities[0]['location_name']} = {code}")
        else:
            log.append("WARNING: São Paulo city not found, using Brazil-wide volumes")
    except Exception as e:
        if getattr(client, "missing", False):
            raise
        log.append(f"WARNING: location lookup failed ({e}); using fallback {code}")
    return code


def growth_of(monthly):
    """Last 3 months vs same 3 months a year earlier. Returns ratio or None."""
    pts = sorted((m["year"], m["month"], m.get("search_volume") or 0) for m in monthly or [])
    if len(pts) < 15:
        return None
    recent = sum(p[2] for p in pts[-3:])
    prior = sum(p[2] for p in pts[-15:-12])
    if prior <= 0:
        return None
    return round(recent / prior, 2)


def expand_demand(client, cfg, category, seeds, loc, log):
    date_from = (TODAY.replace(day=1) - dt.timedelta(days=730)).replace(day=1).isoformat()
    res = client.call("POST", "/keywords_data/google_ads/keywords_for_keywords/live", [{
        "keywords": seeds[:20], "location_code": loc, "language_code": cfg["language_code"],
        "date_from": date_from, "sort_by": "search_volume"}])
    excl = [t.lower() for t in cfg["exclude_terms"]]
    kept, unadv = [], []
    for it in res:
        kw = (it.get("keyword") or "").strip().lower()
        vol = it.get("search_volume") or 0
        cpc = it.get("cpc") or 0
        if not kw or any(t in kw for t in excl):
            continue
        ci = it.get("competition_index")
        concepts = ((it.get("keyword_annotations") or {}).get("concepts") or [])
        if (vol >= cfg["unadvertised_min_volume"] and cpc < cfg["unadvertised_max_cpc_usd"]
                and (ci is None or ci <= cfg["unadvertised_max_competition"])
                and not any(((c.get("concept_group") or {}).get("type") or "").lower() == "brand" for c in concepts)):
            monthly = sorted(it.get("monthly_searches") or [], key=lambda m: (m["year"], m["month"]))
            unadv.append({"keyword": kw, "volume": vol, "cpc": round(cpc, 2), "competition_index": ci,
                          "monthly": [m.get("search_volume") or 0 for m in monthly][-24:],
                          "growth": growth_of(monthly)})
        if vol < cfg["min_volume"] or cpc < cfg["min_cpc_usd"]:
            continue
        monthly = sorted(it.get("monthly_searches") or [], key=lambda m: (m["year"], m["month"]))
        concepts = ((it.get("keyword_annotations") or {}).get("concepts") or [])
        brand = any(((c.get("concept_group") or {}).get("type") or "").lower() == "brand" for c in concepts)
        kept.append({
            "keyword": kw, "volume": vol, "cpc": round(cpc, 2), "brand": brand,
            "competition_index": it.get("competition_index"),
            "monthly": [m.get("search_volume") or 0 for m in monthly][-24:],
            "growth": growth_of(monthly),
        })
    kept.sort(key=lambda k: k["volume"] * k["cpc"], reverse=True)
    kept = kept[:cfg["max_keywords_kept_per_run"]]
    log.append(f"{category}: {len(res)} suggestions, {len(kept)} kept after filters, {len(unadv)} unadvertised")
    print(log[-1], flush=True)
    return kept, unadv


def _safe_supply(client, cfg, keyword):
    try:
        return check_supply(client, cfg, keyword)
    except Budget:
        return None
    except Exception:
        return None


def check_supply(client, cfg, keyword):
    res = client.call("POST", "/serp/google/maps/live/advanced", [{
        "keyword": keyword, "location_coordinate": cfg["maps_coordinate"],
        "language_code": cfg["language_code"], "depth": cfg["maps_depth"]}])
    items = []
    for r in res:
        items += [i for i in (r.get("items") or []) if i.get("type") == "maps_search"]
    places = []
    for i in items:
        rt = i.get("rating") or {}
        places.append({"title": i.get("title"), "category": i.get("category"),
                       "rating": rt.get("value"), "votes": rt.get("votes_count") or 0,
                       "url": i.get("url") or (f"https://{i['domain']}" if i.get("domain") else None)})
    rated = [p for p in places if p["rating"]]
    strong = [p for p in rated if p["rating"] >= 4.6 and p["votes"] >= 100]
    return {
        "checked": TODAY.isoformat(),
        "results": len(places),
        "strong": len(strong),
        "avg_rating": round(statistics.mean(p["rating"] for p in rated), 2) if rated else None,
        "median_votes": int(statistics.median(p["votes"] for p in places)) if places else 0,
        "top": places[:6],
    }


# ---------------------------------------------------------------- grouping

import unicodedata

FILLER = {"perto", "de", "mim", "proximo", "proxima", "a", "o", "da", "do", "das", "dos", "para", "em",
          "sao", "paulo", "sp", "no", "na", "e", "com", "aqui", "regiao", "zona", "melhor", "melhores"}


def cluster_key(kw):
    """Same need, different spelling: strip accents, filler words, plurals, word order."""
    t = unicodedata.normalize("NFKD", kw).encode("ascii", "ignore").decode().lower()
    words = [w for w in "".join(c if c.isalnum() else " " for c in t).split() if w not in FILLER]
    stems = []
    for w in words:
        if len(w) > 4 and w.endswith("oes"):
            w = w[:-3] + "ao"
        elif len(w) > 3 and w.endswith("s"):
            w = w[:-1]
        stems.append(w)
    return " ".join(sorted(set(stems))) or t


# ---------------------------------------------------------------- scoring

def clip(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def is_navigational(rec):
    """Someone looking for one specific place or brand, not an open need."""
    s = rec.get("supply")
    if rec.get("brand"):
        return True
    if not s:
        return False
    if s["results"] <= 3:
        return True
    if s["results"] < 10 and s["top"]:
        title = " " + cluster_key(s["top"][0].get("title") or "") + " "
        words = cluster_key(rec["keyword"]).split()
        return bool(words) and all(f" {w} " in title for w in words)
    return False


def components(rec):
    demand = clip((math.log10(max(rec["volume"], 1)) - math.log10(50)) / (math.log10(20000) - math.log10(50)))
    value = clip(math.log10(max(rec["cpc"], 0.01) / 0.6) / math.log10(8 / 0.6))
    g = rec.get("growth")
    growth = 0.5 if g is None else clip(0.5 + math.log2(max(g, 0.01)) / 2)
    s = rec.get("supply")
    if not s:
        gap = None
    elif s["results"] < 5:
        gap = 1.0
    else:
        gap = 1 / (1 + s["strong"] / 3)  # 0 strong -> 1.0, 3 -> 0.5, 6 -> 0.33, 12 -> 0.2
    return {"demand": round(demand, 2), "value": round(value, 2), "growth": round(growth, 2),
            "gap": None if gap is None else round(gap, 2)}


def score(c):
    base = 0.35 * c["demand"] + 0.45 * c["value"] + 0.20 * c["growth"]
    if c["gap"] is None:
        return None, round(100 * base, 1)  # (final, pre-score)
    return round(100 * base * c["gap"], 1), round(100 * base, 1)


def weeks_seen(dates):
    return len({dt.date.fromisoformat(d).isocalendar()[:2] for d in dates})


# ---------------------------------------------------------------- main

def main():
    cfg = load_json(ROOT / "config.json", None)
    state = load_json(DATA / "state.json", {})
    db = load_json(DATA / "keywords.json", {})
    if not MOCK and load_json(DATA / "meta.json", {}).get("mock"):
        state, db = {}, {}  # first live run: throw away the test data
    log = [f"run {dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec='seconds')}Z{' (MOCK)' if MOCK else ''}"]
    client = Client(state, cfg["monthly_budget_usd"])
    status = "ok"
    cats = sorted(cfg["categories"])
    category = os.environ.get("CATEGORY") or cats[TODAY.toordinal() % len(cats)]

    todo = cats if category == "all" else [category]
    try:
        loc = resolve_location(client, cfg, state, log)
        for category in todo:
            run_category(client, cfg, category, loc, db, log)
            save_json(DATA / "keywords.json", db)  # keep progress if the job is cut short
            save_json(DATA / "state.json", state)
    except Budget as e:
        status = "budget"
        log.append(f"STOPPED: {e}")
    except Exception as e:
        status = "error"
        log.append("ERROR: " + "".join(traceback.format_exception_only(type(e), e)).strip())
        traceback.print_exc()
    category = "all" if len(todo) > 1 else todo[0]
    finish(cfg, state, db, client, log, status, category, cats)
    return 0 if status in ("ok", "budget") else 1


def run_category(client, cfg, category, loc, db, log):
    if True:
        kept, unadv = expand_demand(client, cfg, category, cfg["categories"][category], loc, log)
        udb = load_json(DATA / "unadv_db.json", {})
        for u in unadv:
            rec = udb.get(u["keyword"]) or {"keyword": u["keyword"], "category": category,
                                            "first_seen": TODAY.isoformat(), "seen": []}
            rec.update(u)
            if TODAY.isoformat() not in rec["seen"]:
                rec["seen"].append(TODAY.isoformat())
            rec["last_seen"] = TODAY.isoformat()
            udb[u["keyword"]] = rec
        # Maps check on the biggest unadvertised groups, to weed out searches for one named place
        stale_before = (TODAY - dt.timedelta(days=cfg["supply_recheck_days"])).isoformat()
        ugroups = {}
        for r in udb.values():
            if r["category"] == category:
                ugroups.setdefault(cluster_key(r["keyword"]), []).append(r)
        todo = []
        for g, rs in ugroups.items():
            if any(r.get("supply") and r["supply"]["checked"] >= stale_before for r in rs):
                continue
            todo.append(max(rs, key=lambda r: r["volume"]))
        todo.sort(key=lambda r: r["volume"], reverse=True)
        with ThreadPoolExecutor(max_workers=6) as pool:
            for rec, sup in pool.map(lambda r: (r, _safe_supply(client, cfg, r["keyword"])),
                                     todo[:cfg["unadvertised_checks_per_run"]]):
                if sup:
                    for r in ugroups[cluster_key(rec["keyword"])]:
                        r["supply"] = sup
        save_json(DATA / "unadv_db.json", udb)
        for k in kept:
            rec = db.get(k["keyword"]) or {"keyword": k["keyword"], "category": category,
                                            "first_seen": TODAY.isoformat(), "seen": []}
            rec.update(k)
            if TODAY.isoformat() not in rec["seen"]:
                rec["seen"].append(TODAY.isoformat())
            rec["last_seen"] = TODAY.isoformat()
            db[k["keyword"]] = rec

        # pick supply checks: one per group of variants, best pre-score first, skipping fresh groups
        stale_before = (TODAY - dt.timedelta(days=cfg["supply_recheck_days"])).isoformat()
        groups = {}
        for r in db.values():
            groups.setdefault(cluster_key(r["keyword"]), []).append(r)
        fresh = {g for g, rs in groups.items()
                 if any(r.get("supply") and r["supply"]["checked"] >= stale_before for r in rs)}
        best = {}
        for k in kept:
            r = db[k["keyword"]]
            g = cluster_key(r["keyword"])
            if g in fresh or r.get("brand"):
                continue
            if g not in best or score(components(r))[1] > score(components(best[g]))[1]:
                best[g] = r
        cands = sorted(best.values(), key=lambda r: score(components(r))[1], reverse=True)
        picks = cands[:cfg["supply_checks_per_run"]]

        def one(rec):
            try:
                return rec, check_supply(client, cfg, rec["keyword"]), None
            except Exception as e:
                return rec, None, e

        checked, budget_hit = 0, None
        with ThreadPoolExecutor(max_workers=6) as pool:
            for rec, sup, err in pool.map(one, picks):
                if sup:
                    rec["supply"] = sup
                    checked += 1
                elif isinstance(err, Budget):
                    budget_hit = err
                else:
                    log.append(f"supply check failed for '{rec['keyword']}': {err}")
        log.append(f"{category}: supply checks done: {checked}")
        print(log[-1], flush=True)
        if budget_hit:
            raise budget_hit


def finish(cfg, state, db, client, log, status, category, cats):
    # group variants: same normalised words, OR identical Google stats (Google reports close
    # variants like "psicopedagoga"/"psicopedagogia" with exactly the same numbers)
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_sig = {}
    for r in db.values():
        ck = cluster_key(r["keyword"])
        find(ck)
        if len(r.get("monthly") or []) >= 12:
            sig = (r["volume"], r["cpc"], r.get("competition_index"), tuple(r["monthly"]))
            if sig in by_sig:
                a, b = find(ck), find(by_sig[sig])
                if a != b:
                    parent[max(a, b)] = min(a, b)
            else:
                by_sig[sig] = ck
    groups = {}
    for r in db.values():
        r["group"] = find(cluster_key(r["keyword"]))
        groups.setdefault(r["group"], []).append(r)

    # share the newest supply check across each group of variants
    for rs in groups.values():
        sup = max((r["supply"] for r in rs if r.get("supply")), key=lambda x: x["checked"], default=None)
        if sup:
            for r in rs:
                r["supply"] = sup

    # rescore everything
    for rec in db.values():
        c = components(rec)
        rec["components"] = c
        rec["score"], rec["pre_score"] = score(c)
        rec["weeks_seen"] = weeks_seen(rec["seen"])

    def collapse(recs, key):
        """One row per group: the best-scoring variant, listing the others."""
        out = {}
        for r in recs:
            g = r["group"]
            if g not in out or r[key] > out[g][key]:
                out[g] = r
        rows = []
        for g, r in out.items():
            row = dict(r)
            row["variants"] = sorted(x["keyword"] for x in groups[g] if x["keyword"] != r["keyword"])
            rows.append(row)
        return sorted(rows, key=lambda r: r[key], reverse=True)

    open_needs = [r for r in db.values() if not is_navigational(r) and r["cpc"] >= cfg["min_cpc_usd"]]
    leads = collapse([r for r in open_needs if r.get("score") is not None], "score")[:500]
    pending = collapse([r for r in open_needs if r.get("score") is None], "pre_score")[:150]
    brands = sorted((r for r in db.values() if is_navigational(r)), key=lambda r: r["volume"], reverse=True)[:150]

    # history: one point per lead group per day it was touched
    hist = load_json(DATA / "history.json", {})
    today = TODAY.isoformat()
    for r in leads:
        if r["last_seen"] != today and (r.get("supply") or {}).get("checked") != today:
            continue
        pts = hist.setdefault(r["group"], [])
        pt = [today, r["score"], r["volume"], r["cpc"], r["supply"]["strong"], r["supply"]["results"]]
        if pts and pts[-1][0] == today:
            pts[-1] = pt
        else:
            pts.append(pt)
    save_json(DATA / "history.json", hist)

    # unadvertised demand: one row per group, biggest volume first
    udb = load_json(DATA / "unadv_db.json", {})
    ugroups = {}
    for r in udb.values():
        if not r.get("supply") or is_navigational(r):
            continue  # only show queries Maps confirmed as open needs, not one named place
        g = cluster_key(r["keyword"])
        if g not in ugroups or r["volume"] > ugroups[g]["volume"]:
            ugroups[g] = r
    unadvertised = []
    for g, r in ugroups.items():
        row = dict(r)
        row["variants"] = sorted(x["keyword"] for x in udb.values()
                                 if cluster_key(x["keyword"]) == g and x["keyword"] != r["keyword"])[:12]
        row["weeks_seen"] = weeks_seen(r["seen"])
        unadvertised.append(row)
    unadvertised.sort(key=lambda r: r["volume"], reverse=True)
    save_json(DATA / "unadvertised.json", unadvertised[:400])
    save_json(DATA / "brands.json", [{"keyword": r["keyword"], "category": r["category"], "volume": r["volume"],
                                      "cpc": r["cpc"], "growth": r.get("growth")} for r in brands])
    runs = state.setdefault("runs", [])
    runs.append({"date": TODAY.isoformat(), "category": category, "status": status,
                 "cost": round(client.run_cost, 4), "log": log})
    state["runs"] = runs[-120:]
    meta = {
        "updated": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec="minutes") + "Z",
        "mock": MOCK,
        "category_today": category,
        "status": status,
        "keywords_tracked": len(db),
        "supply_checked": sum(1 for r in db.values() if r.get("supply")),
        "spend_month": round(client.month_spend(), 2),
        "budget_month": cfg["monthly_budget_usd"],
        "spend_by_month": state.get("spend", {}),
        "categories": cats,
        "recent_runs": state["runs"][-14:],
    }
    save_json(DATA / "keywords.json", db)
    save_json(DATA / "state.json", state)
    save_json(DATA / "leads.json", leads)
    save_json(DATA / "pending.json", pending)
    save_json(DATA / "meta.json", meta)
    print("\n".join(log))
    print(f"status={status} cost=${client.run_cost:.4f} tracked={len(db)} leads={len(leads)}")


# ---------------------------------------------------------------- mock

def mock_response(path, body):
    rnd = random.Random(json.dumps(body, sort_keys=True) if body else path)
    if "locations" in path:
        return [{"location_code": 1001773, "location_name": "Sao Paulo,State of Sao Paulo,Brazil",
                 "location_type": "City"}]
    if "keywords_for_keywords" in path:
        seeds = body[0]["keywords"]
        out = []
        for s in seeds:
            for suffix in ["", " perto de mim", " zona sul", " preço", " 24h", " pinheiros", " moema", " itaim"]:
                months = []
                base = rnd.randint(30, 9000)
                trend = rnd.uniform(0.7, 1.8)
                for i in range(24):
                    d = TODAY.replace(day=1) - dt.timedelta(days=30 * (24 - i))
                    months.append({"year": d.year, "month": d.month,
                                   "search_volume": int(base * (1 + (trend - 1) * i / 23) * rnd.uniform(0.85, 1.15))})
                out.append({"keyword": s + suffix, "search_volume": base, "cpc": round(rnd.uniform(0.1, 6), 2),
                            "competition_index": rnd.randint(0, 100), "monthly_searches": months})
        return out
    if "maps" in path:
        n = rnd.choice([2, 4, 8, 12, 20])
        return [{"items": [{"type": "maps_search", "title": f"Negócio {i+1} — {body[0]['keyword']}",
                            "category": "Serviço", "domain": None,
                            "rating": {"value": round(rnd.uniform(3.4, 5.0), 1), "votes_count": rnd.randint(0, 900)}}
                           for i in range(n)]}]
    return []


if __name__ == "__main__":
    sys.exit(main())
