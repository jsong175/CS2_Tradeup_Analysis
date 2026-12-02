# Notebooks

One notebook per analysis question, numbered in the order they were asked. They
are committed with their outputs, generated against the local database, so they
read as reports. Rerun them after a pricing change instead of editing results.

| Notebook | Question |
| --- | --- |
| `01_one_contract.ipynb` | One ranked contract rebuilt by hand: odds, floats, prices, every metric, the Monte Carlo, and how much rides on the float assumption |
| `02_pricing_validation.ipynb` | Do the venues agree, is CSFloat's median inflated, how many sales make a price (Phase 2) |
| `03_market_dynamics.ipynb` | Coverage, log returns and what a rolling median does to them, AR(1) against naive, how long a contract stays profitable, the event study on placebo dates (Phase 3) |

Setup: `pip install -e ".[notebooks]"`.

Read the analysis layer, not the raw tables, and open the database read-only.
DuckDB allows a single writer, so a notebook holding a write connection blocks
the scheduled refresh:

```python
import duckdb
from cs2skins.config import load_config

con = duckdb.connect(str(load_config().database), read_only=True)
con.execute("SELECT * FROM v_ranked_contracts").fetch_df()      # latest ranking
con.execute("SELECT * FROM v_price_coverage").fetch_df()        # what is priced
```

The parquet dumps that `cs2skins export` writes to `data/export/` take no lock
at all.

Before building anything on a price, filter on the quality flags. A row exists
for every name the pipeline could price at all, including ones it does not
trust:

- `confidence` in (`high`, `medium`, `low`)
- `thin_volume`: fewer recent sales than `fair_value.min_sale_count` in fees.yaml
- `used_listing`: no completed sale was available, so an ask stood in
- `phase_ambiguous`: the name blends Doppler phases and is not a variant price
- `fee_confirmed`: false unless every fee behind the row was checked against the venue's own page

`v_contract_outcomes` has one row per (pool, outcome skin, variant, wear). An
outcome skin fans out across its wears and across normal and StatTrak, because
which wear a contract produces depends on its input floats. Filter on `variant`
and `wear` before aggregating, or the probabilities will double count.
