"""One-off DataForSEO spot checks. Usage: SPEC=spotchecks/<name>.json python spotcheck.py
Writes spotchecks/<name>_results.json. Does not touch the radar's data."""
import json, os, sys, datetime as dt
from pathlib import Path
import radar

spec_path = Path(os.environ.get("SPEC", "spotchecks/banking_newcomers.json"))
spec = json.loads(spec_path.read_text(encoding="utf-8"))
client = radar.Client({}, budget=10)
date_from = (dt.date.today().replace(day=1) - dt.timedelta(days=730)).replace(day=1).isoformat()
out = {"name": spec["name"], "run": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"), "blocks": {}}

def rows(res):
    r = []
    for it in res:
        ms = sorted(it.get("monthly_searches") or [], key=lambda m: (m["year"], m["month"]))
        r.append({"keyword": it.get("keyword"), "volume": it.get("search_volume"), "cpc": it.get("cpc"),
                  "competition_index": it.get("competition_index"),
                  "monthly": [m.get("search_volume") for m in ms][-24:], "growth": radar.growth_of(ms)})
    return r

for b in spec["blocks"]:
    base = {"location_code": b["location_code"], "language_code": b["language_code"], "date_from": date_from}
    try:
        if b["type"] == "volume":
            res = client.call("POST", "/keywords_data/google_ads/search_volume/live", [{**base, "keywords": b["keywords"]}])
            data = sorted(rows(res), key=lambda r: -(r["volume"] or 0))
        else:
            res = client.call("POST", "/keywords_data/google_ads/keywords_for_keywords/live",
                              [{**base, "keywords": b["keywords"], "sort_by": "search_volume"}])
            data = [r for r in sorted(rows(res), key=lambda r: -(r["volume"] or 0)) if (r["volume"] or 0) > 0][:150]
        out["blocks"][b["id"]] = {"ok": True, "rows": data}
        print(f"{b['id']}: {len(data)} rows", flush=True)
    except Exception as e:
        out["blocks"][b["id"]] = {"ok": False, "error": str(e)}
        print(f"{b['id']}: ERROR {e}", flush=True)

out["cost"] = round(client.run_cost, 4)
dest = spec_path.with_name(spec["name"] + "_results.json")
dest.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
print(f"saved {dest}, cost ${out['cost']}")
