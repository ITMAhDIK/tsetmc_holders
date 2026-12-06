# Audit and fixes — symbol زرگر (insCode 16817885126368964)

**Scope of evidence.** The environment that wrote this code cannot reach TSETMC. Everything below is derived from
(a) the workbook of your live run (`زرگر_16817885126368964.xlsx`: 2,242 raw holder observations, run statistics, 164 error rows),
(b) real response samples recorded in the open-source `5j9/tsetmc` test-data (shapes of 11 endpoints), and
(c) the code itself. Nothing was verified live. Items that need a live run are marked **[LIVE]**.

The instrument is an exchange-traded commodity **fund** (ISIN prefix `IRT`, ETF unit counts), not a company. That
changes the meaning of "shares" (fund units that are issued/redeemed) and "capital increase".

## 1. Root causes (with evidence)

| # | Symptom in the workbook | Root cause | Evidence |
|---|---|---|---|
| 1 | `total_company_shares` empty, `total_shares_basis = unavailable` | The only field read was `GetInstrumentIdentity.zTitad`. Recorded identity responses return `zTitad: 0.0` (and `insCode: "0"`): it is a template, not a source. The fallback (share-change feed) returned nothing (#2). Today's count must in any case never be projected backwards. | Recorded identity samples; run stats `share_change_events: 0` |
| 2 | `corporate_actions` empty | Feed answered HTTP 200 and parsed without error but yielded 0 events (`share_change_feed_ok: True`). The old parser treated an unrecognised structure (e.g. `{key: null}` or a dict of scalars) as "zero events", so "genuinely empty" and "parsing failure" were indistinguishable. Events certainly existed: the units implied by `shares / reported %` jump 500 M → 1 B (2025-09-03) → ≈3.0007 B (2025-12-02) → ≈4.5014 B (2026-07-15), at the same dates a holder's balance jumps +1.97 B and +1.49 B. | Workbook (reported %, shares). **[LIVE]** whether the feed is empty for funds or mis-parsed: `python tools/inspect_cache.py 16817885126368964 share_change` shows the raw cached response in your DB |
| 3 | Only 6 snapshot requests, 161 "shareholders", 146 holders with a single row | `snapshot_mode` defaulted to `sparse` (step 60). Holders seen in a snapshot but not in the current list were never followed up. | Metadata `snapshot_mode=sparse`, `snapshot_requests=6` |
| 4 | Ownership > 100 % (150–198 %), "one holder under 937088 and 24082133" | Two different identifier spaces under the same field name. `GetInstrumentShareHolderLast` / `GetShareHolderHistory` use a stable `shareHolderShareID` (6-digit, constant for the whole series). `Shareholder/{insCode}/{dEven}` returns a **record-level** `shareHolderShareID` (8-digit, changes over time; the history endpoint returned *no rows for 146 of 146* of them). The two were never cross-referenced, so the same holder was counted twice. | 94 of 146 dated-list rows match a stable-id row on **identical (date, shares, name)** with **zero** contradictions; where both groups exist the sums are identical (99 + 99, 74.946 + 74.946, 75.166 + 75.166). 161 raw ids → 67 identities |
| 5 | 131 `removed` + 161 `new` rows | Artifact of #3/#4: each record id looked like a new holder that "left" at the next snapshot. A holder missing from a major-holder list is also not evidence of a sale. | Counts per change_type in the old workbook |
| 6 | Notes "date is not a trading day in the price list" (84 rows, 16 dates) | Not a date-conversion or time-zone problem: holder dates are exactly the Sat–Wed exchange weekdays. They are exchange days on which the fund had **no trade**; TSETMC still publishes `pClosing` = the reference price (10 000 in these rows). The old code valued them silently. | Workbook: all 84 rows carry price 10 000 |
| 7 | "No price record" (24 rows, 2026-03-01 and 2026-10-10) | Holder rows exist for dates without any price record: 2026-03-01 (no price record at all) and 2026-10-10. The run was collected on Friday 2026-10-09 ≈ 23:04 Tehran time, yet holder rows were already labelled 2026-10-10: the label denotes the position effective **at the start of that date**. | Metadata timestamps |
| 8 | 267 price records, earliest 2025-08-30 | Most likely the fund's inception (first holder row 2025-08-31, 500 M initial units), **not** truncation — but this is not proven offline. A cross-check against the legacy `InstTradeHistory` endpoint was added. | **[LIVE]** `price_depth_check` in metadata |
| 9 | History "limited" | Not the cause here: with the stable ids the history endpoint returned 99–260 rows starting at the instrument's first day while the parameter was 100000. The exact meaning of the 3rd parameter (days vs. another unit) is **not** proven; a probe and a runtime truncation detector were added. | **[LIVE]** `tools/discover.py` prints rows per parameter value |
| 10 | No shareholder counts | Not implemented, and the public endpoints used expose no total shareholder count. | — |
| 11 | `network_requests: 55182` in a 103-second run | The counter belonged to the HTTP client (whole process), not to the symbol; most likely a batch run. Now reported per symbol. | Metadata |

## 2. What changed

**Schema (v1 → v2, `database/migrations.py`)** — additive only. Before the first migration of an existing database a
backup is written to `data/backups/`; `shareholder_holdings` and `corporate_actions` are copied to `*_v1_archive`.
New tables: `source_observations` (every raw row, raw JSON, unique `(ins, endpoint, scheme, id, date)`), `shareholder_id_xref`,
`company_share_counts`, `collection_coverage` (resume + per-date status), `company_daily`, `reconciliation_items`, `fund_stats`.
New columns on `companies`, `trading_days`, `corporate_actions`, `shareholders`, `shareholder_holdings`.

**Code** — `providers/tsetmc/{endpoints,parser,models}.py` (GetInstrumentInfo, GetInstrumentHistory, GetFundInDetail, legacy trade history;
strict structure diagnostics; case-insensitive id fields), `collectors/total_shares.py` (new), `collectors/corporate_actions.py`
(feed + derived events + discrepancy warnings), `collectors/shareholders.py` and `shareholder_history.py` (every exchange day, resumable,
raw observations), `collectors/prices.py` (depth cross-check), `collectors/fund.py` (new), `collectors/pipeline.py` (build stage reads only persisted
observations), `services/xref.py` (new), `services/history.py`, `services/reconciliation.py`, `services/company_history.py` (new),
`exporters/excel.py` (8 sheets), `tools/{import_workbook,inspect_cache,discover}.py`, `main.py` (new flags, same commands).

**Identity.** `shareholder_id` is always a raw source id. A record id is linked to a stable id only when the same date, the same
share count and the same normalised name coincide, the match is unique, there is no contradicting date, no two record ids of one
date map to the same holder, and (for masked natural persons) at least two dates agree. Status `inferred_exact_match` is deliberately weaker
than `verified_same_source_row`. Unlinked ids stay separate; no change is computed across different ids.

**Changes.** Computed per canonical identity between consecutive observations; gaps are labelled (`change_calculation_status`);
a holder absent from a list gets `change_type = unknown`, `shares = NULL` (never 0, never a sale); the first observation is `first_observed_unconfirmed`.

**Issued shares.** Dated per exchange day via `GetInstrumentHistory/{insCode}/{dEven}` (default `full` up to 600 dates, else adaptive
with bisection; interior dates between equal samples are labelled `bracketed_equal_samples`, never "observed"). The current value
(`GetInstrumentInfo`) is never used for history.

**Valuation.** Price of the *same* date. Exchange days without trades keep the published reference price but are labelled
`reference_price_no_trade_on_date`. Dates without a price record: NULL + `no_price_record_for_date`;
the last traded close is in the separate columns `prev_close_price/prev_close_date`.

## 3. Endpoints and fields

| Endpoint | Status | Fields used |
|---|---|---|
| `Instrument/GetInstrumentInfo/{ins}` | recorded sample | `zTitad`, `etfIssuedUnit`, `etfUnitDeven`, `nav`, `cIsin` |
| `Instrument/GetInstrumentHistory/{ins}/{dEven}` | recorded sample | `zTitad` as of the date |
| `Instrument/GetInstrumentShareChange/{ins}` | documented only (wrapper key unseen) | `dEven`, `numberOfShareOld/New` |
| `Instrument/GetInstrumentIdentity/{ins}` | recorded sample | `zTitad` is always 0 → not used |
| `ClosingPrice/GetClosingPriceDailyList/{ins}/0` | recorded sample | `dEven`, `pClosing`, `pDrCotVal`, `zTotTran` |
| `InstTradeHistory.aspx` (legacy) | recorded sample | price-depth cross-check |
| `Shareholder/GetInstrumentShareHolderLast`, `GetShareHolderHistory`, `Shareholder/{ins}/{dEven}` | recorded samples + your workbook | ids, name, `numberOfShares`, `perOfShares`, `dEven` |
| `Fund/GetFundInDetail/{regNo}` | recorded sample | `units`, `retInvNo/insInvNo` (0 = not provided), `initiationDate`, `stats` — **regNo is not linked to insCode by the source**; supply `--fund-reg-no` |

## 4. Requirements the authoritative source does not satisfy (to the extent verified)

* **Total shareholder count** — not exposed. `total_shareholder_count` is NULL. For funds, `Fund/GetFundInDetail` carries investor counts,
  but they were 0 in every recorded sample and the fund must be identified by `regNo` (no insCode link) — **[LIVE]** with `--fund-reg-no`.
* **Complete shareholder register** — only published (major) holders; the threshold is not published. Reported as such everywhere.
* **Holders that left the current list** have only record ids; the history endpoint rejects them (146/146), so their daily series cannot be fetched;
  they appear only on the dated lists.
* **Announcement date** of a capital event — the feed supplies one date; treated as effective date and labelled so.
* **Type of a capital event** (increase / bonus / split / fund issuance) — not distinguished by the source.
* **Natural vs. legal** — derived from the masked name label `شخص حقیقی`; no source flag.

## 5. Offline report vs. live run

`tools/import_workbook.py` rebuilt `زرگر_16817885126368964_corrected.xlsx` from the 2,242 raw observations of your run, offline. Fixed by it:
duplicate identities (161 → 67), sums over 100 % (max 99 %), fake `removed/new` churn (131/161 → 52 `unknown` + 69 `new`), distinct counts,
valuation labelling, daily-change statuses, reconciliation. **Not obtainable offline**: authoritative issued shares (`total_company_shares` is
NULL on all 262 dates; implied totals appear only in `reconciliation`), the share-change feed, price depth, fund data. The three capital-structure
events in `corporate_actions` are labelled `inferred_from_reported_percent_unverified` and are approximate. Run
`python main.py --symbol 16817885126368964 --force-refresh` to replace them with authoritative values.
