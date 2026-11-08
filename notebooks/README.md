# Notebooks

One notebook per analysis question, numbered in the order they were asked.
Nothing here yet: Phase 0 is the data foundation and no analysis has been run.

Read the analysis layer, not the raw tables:

```python
import duckdb
con = duckdb.connect("../data/cs2skins.duckdb", read_only=True)

# Every feasible pool's outcomes with the latest fair value attached.
outcomes = con.execute("SELECT * FROM v_contract_outcomes").fetch_df()

# How much of the pricing universe actually has a usable price.
con.execute("SELECT * FROM v_price_coverage").fetch_df()
```

Open the database read-only. DuckDB allows a single writer, so a notebook
holding a write connection will block the pipeline.

Alternatively read the parquet dumps that `cs2skins export` writes to
`data/export/`, which do not take a lock at all.

Before building anything on a price, filter on the quality flags. A row exists
for every name the pipeline could price at all, including ones it does not
trust:

- `confidence` in (`high`, `medium`, `low`)
- `thin_volume` - fewer recent sales than `fair_value.min_sale_count` in fees.yaml
- `used_listing` - no completed sale was available, so an ask stood in
- `phase_ambiguous` - the name blends Doppler phases and is not a variant price
- `fee_confirmed` - false until the venue fee is checked against its own page

`v_contract_outcomes` has one row per (pool, outcome skin, variant, wear). An
outcome skin fans out across its wears and across normal and StatTrak, because
which wear a contract actually produces depends on its input floats and that is
Phase 1's job. Filter on `variant` and `wear` before aggregating, or the
probabilities will double count.
