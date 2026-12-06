"""One consolidated classification workbook for the discovered universe.

Reads only the stored ``equity_universe`` rows (no network, no
re-classification): the classifier in :mod:`services.universe` owns
the decisions, this module only presents them.  Sheet membership is
derived from the stored ``decision``/``kind``/``market`` values, so
the workbook reconciles with the universe table by construction; the
Summary sheet states that reconciliation explicitly.

Sheets: Summary, Eligible_TSE, Eligible_IFB (IFB and IFB Base Market
rows together, distinguished by the Market column), Call_Options,
Put_Options, Funds_ETFs, Debt_Securities, Subscription_Rights,
Other_Excluded (futures, other derivatives, commodity instruments,
other non-equity), Unclassified (every ``review`` row).

The Call/Put sheets carry an ``Underlying`` column: the underlying
asset parsed from the stored option title (e.g. ``اختیارخ
وبملت-2200-1405/10/23`` -> ``وبملت``); it is presentation only and
never feeds eligibility. Other sheets leave it empty.
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

# Same letter/digit normalization as utils.text.normalize_fa, kept local
# so this presentation module stays dependency-free.
_FA_TO_ASCII = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_LETTER_MAP = {"ك": "ک", "ي": "ی", "ى": "ی", "ة": "ه", "ۀ": "ه"}

COLUMNS = ("ins_code", "Symbol", "ISIN", "Full instrument title", "Market", "flow", "flowTitle",
           "cgrValCot", "cgrValCotTitle", "Instrument category", "Eligibility decision",
           "Classification reason", "Evidence / source fields", "Review status", "Underlying")

_SHEET_RULES = (
    ("Eligible_TSE", lambda r: r["decision"] == "eligible" and r["market"] == "TSE"),
    ("Eligible_IFB", lambda r: r["decision"] == "eligible" and r["market"] in ("IFB", "IFB_BASE")),
    ("Call_Options", lambda r: r["kind"] == "call_option"),
    ("Put_Options", lambda r: r["kind"] == "put_option"),
    ("Funds_ETFs", lambda r: r["kind"] == "investment_fund"),
    ("Debt_Securities", lambda r: r["kind"] == "debt_security"),
    ("Subscription_Rights", lambda r: r["kind"] == "subscription_right"),
    ("Other_Excluded", lambda r: r["kind"] in ("future_contract", "other_derivative",
                                                "commodity_instrument", "other_non_equity")),
    ("Unclassified", lambda r: r["decision"] == "review"),
)


def _evidence_text(row: dict) -> str:
    """The stored evidence for one row, exactly as recorded.  Nothing
    is inferred here: a missing value is shown as missing."""
    parts = [
        f"title={row.get('name')!r}",
        f"flowTitle={row.get('flow_title')!r}",
        f"MW flow={row.get('flow')!r}",
        f"cgrValCot={row.get('cgr_val_cot')!r}",
        f"cgrValCotTitle={row.get('cgr_val_cot_title')!r}",
        f"etfIssuedUnit={row.get('etf_issued_units')!r}",
        f"nav={row.get('nav')!r}",
        f"info_status={row.get('info_status')!r}",
    ]
    return "; ".join(parts)


def _option_underlying(title) -> str:
    """Underlying asset of an option contract, parsed from its stored
    TSETMC title.  Titles follow ``اختیارخ <underlying>-<strike>-<date>``
    (or ``اختیارف`` for puts); the underlying is the text between the
    type prefix and the strike.  Stored titles mix Arabic and Persian
    letter forms (``اختيارخ`` vs ``اختیارخ``), so the title is
    normalized to Persian forms first (the same mapping as
    ``utils.text.normalize_fa``); the returned underlying is likewise
    in normalized form.  Returns ``"unknown"`` when the title does not
    follow that shape (missing title included)."""
    if not title:
        return "unknown"
    text = str(title).translate(_FA_TO_ASCII)
    text = "".join(_LETTER_MAP.get(ch, ch) for ch in text).strip()
    for prefix in ("اختیار خرید", "اختیار فروش", "اختیارخ", "اختیارف"):
        if text.startswith(prefix):
            rest = text[len(prefix):].strip()
            m = re.match(r"^(.*?)-(\d+)-([\d/]+)$", rest)
            if m:
                return m.group(1).strip() or "unknown"
            if "-" in rest:
                return rest.split("-", 1)[0].strip() or "unknown"
            return rest or "unknown"
    return "unknown"


def _sheet_row(row: dict) -> tuple:
    return (
        str(row["ins_code"]),
        row.get("symbol"),
        row.get("cisin"),
        row.get("name"),
        row.get("market"),
        row.get("flow"),
        row.get("flow_title"),
        row.get("cgr_val_cot"),
        row.get("cgr_val_cot_title"),
        row.get("kind"),
        row.get("decision"),
        row.get("classification_reason"),
        _evidence_text(row),
        "pending_manual_review" if row["decision"] == "review" else "classified",
        _option_underlying(row.get("name")) if row["kind"] in ("call_option", "put_option") else "",
    )


def classify_rows(rows: list[dict]) -> dict[str, list[dict]]:
    """Partition universe rows into workbook sheets.  A row belongs
    to exactly one sheet: the rules are checked in order and the
    first match wins (eligible sheets first, so an eligible row can
    never also appear in an excluded sheet)."""
    sheets: dict[str, list[dict]] = {name: [] for name, _ in _SHEET_RULES}
    unmatched: list[dict] = []
    for row in rows:
        for name, rule in _SHEET_RULES:
            if rule(row):
                sheets[name].append(row)
                break
        else:
            unmatched.append(row)
    if unmatched:
        raise ValueError(f"{len(unmatched)} universe rows match no workbook sheet "
                         f"(first ins_code: {unmatched[0]['ins_code']})")
    return sheets


def write_classification_workbook(repo, out_path: str | Path) -> dict:
    """Write ``output/instrument_classification.xlsx`` (or ``out_path``)
    from the stored universe.  Returns the Summary counts."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    rows = repo.get_universe()
    sheets = classify_rows(rows)
    by_market = Counter(r["market"] for r in rows)
    by_kind = Counter(r["kind"] for r in rows)
    by_decision = Counter(r["decision"] for r in rows)
    sheet_total = sum(len(v) for v in sheets.values())
    summary = {
        "total_discovered": len(rows),
        "eligible_tse": len(sheets["Eligible_TSE"]),
        "eligible_ifb": sum(1 for r in sheets["Eligible_IFB"] if r["market"] == "IFB"),
        "eligible_ifb_base": sum(1 for r in sheets["Eligible_IFB"] if r["market"] == "IFB_BASE"),
        "eligible_total": len(sheets["Eligible_TSE"]) + len(sheets["Eligible_IFB"]),
        "call_options": len(sheets["Call_Options"]),
        "put_options": len(sheets["Put_Options"]),
        "funds_etfs": len(sheets["Funds_ETFs"]),
        "debt_securities": len(sheets["Debt_Securities"]),
        "subscription_rights": len(sheets["Subscription_Rights"]),
        "other_excluded": len(sheets["Other_Excluded"]),
        "unclassified": len(sheets["Unclassified"]),
        "by_market": dict(by_market),
        "by_kind": dict(by_kind),
        "by_decision": dict(by_decision),
        "sheet_rows_total": sheet_total,
        "reconciled": sheet_total == len(rows),
    }

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    bold = Font(bold=True)
    summary_lines = [
        ("Total unique discovered instruments", summary["total_discovered"]),
        ("Eligible TSE ordinary shares", summary["eligible_tse"]),
        ("Eligible IFB ordinary shares", summary["eligible_ifb"]),
        ("Eligible IFB Base Market shares", summary["eligible_ifb_base"]),
        ("Final total of eligible ordinary equities", summary["eligible_total"]),
        ("Call options", summary["call_options"]),
        ("Put options", summary["put_options"]),
        ("Funds and ETFs", summary["funds_etfs"]),
        ("Debt instruments", summary["debt_securities"]),
        ("Subscription rights", summary["subscription_rights"]),
        ("Other excluded (futures, other derivatives, commodity, other non-equity)",
         summary["other_excluded"]),
        ("Unclassified (manual review)", summary["unclassified"]),
        ("", ""),
        ("Reconciliation: sum of sheet rows", summary["sheet_rows_total"]),
        ("Reconciliation: matches universe total", "YES" if summary["reconciled"] else "NO"),
        ("", ""),
        ("Counts by market", ""),
    ]
    for market, n in sorted(by_market.items(), key=lambda kv: str(kv[0])):
        summary_lines.append((f"  market {market}", n))
    summary_lines.append(("Counts by instrument category", ""))
    for kind, n in sorted(by_kind.items()):
        summary_lines.append((f"  category {kind}", n))
    summary_lines.append(("Counts by eligibility decision", ""))
    for decision, n in sorted(by_decision.items()):
        summary_lines.append((f"  decision {decision}", n))
    for i, (label, value) in enumerate(summary_lines, 1):
        ws.cell(row=i, column=1, value=label)
        ws.cell(row=i, column=2, value=value)
        if i == 1:
            ws.cell(row=i, column=1).font = bold
            ws.cell(row=i, column=2).font = bold
    ws.column_dimensions["A"].width = 72
    ws.column_dimensions["B"].width = 18
    ws.freeze_panes = "A2"

    for name, _ in _SHEET_RULES:
        sheet = wb.create_sheet(name)
        sheet.append(list(COLUMNS))
        for cell in sheet[1]:
            cell.font = bold
        for row in sheets[name]:
            sheet.append(list(_sheet_row(row)))
        sheet.freeze_panes = "A2"
        sheet.column_dimensions["A"].width = 20
        sheet.column_dimensions["B"].width = 18
        sheet.column_dimensions["D"].width = 44
        sheet.column_dimensions["L"].width = 60
        sheet.column_dimensions["M"].width = 90

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return summary
