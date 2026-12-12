# SP Demand Radar

Autonomous daily scan of São Paulo search demand vs. local supply, to surface underserved, higher-value goods and services.

- `radar.py`: the pipeline (DataForSEO Google Ads volumes + Google Maps supply → score)
- `config.json`: seed terms per category, filters, budget cap
- `docs/`: the dashboard (GitHub Pages), with data in `docs/data/`
- `.github/workflows/daily.yml`: runs every morning and commits the results

Secrets needed: `DATAFORSEO_LOGIN`, `DATAFORSEO_PASSWORD`. Test offline with `MOCK=1 python radar.py`.
