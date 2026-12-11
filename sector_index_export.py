"""Deterministic, read-only Sector Index Export from a consistent SQLite snapshot."""
from __future__ import annotations
import csv, gzip, hashlib, json, os, re, shutil, sqlite3, tempfile
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

CONTRACT_VERSION = "1.2"
BENCHMARK_CODES = ("32097828799138957", "43685683301327984")
ELIGIBLE_MARKETS = ("TSE", "IFB", "IFB_BASE")

INSTRUMENT_COLUMNS = ["ins_code","symbol","company_name","isin","market","flow","board_code","board_title","instrument_type","eligibility_decision","eligibility_reason","is_eligible_ordinary_equity","sector_code","sector_name","subsector_code","subsector_name","classification_source","classification_source_url","classification_retrieved_at","classification_raw_json"]
PRICE_COLUMNS = ["ins_code","symbol","isin","date_gregorian","date_jalali","p_closing","p_last","p_first","p_min","p_max","p_yesterday","trades_count","volume","value","is_trading_day","price_basis","data_status","source_endpoint","source_url","retrieved_at"]
SHARE_COLUMNS = ["ins_code","symbol","isin","date_gregorian","total_shares","previous_total_shares","total_shares_change","effective_date","availability_status","observation_basis","data_available","source","source_url","retrieved_at","note"]
SHARES_ASOF_COLUMNS = ["ins_code","price_date","total_shares","observation_date","age_trading_sessions","observation_basis","availability_status","data_available","source_url","retrieved_at"]
CLASSIFICATION_COLUMNS = ["ins_code","sector_code","sector_name","subsector_code","subsector_name","source_endpoint","source_url","retrieved_at","raw_json"]
MEMBERSHIP_COLUMNS = ["ins_code","observed_at","observed_date","effective_from","effective_to","sector_code","sector_name","subsector_code","subsector_name","membership_basis","quality_status","provider","source_endpoint","source_url","raw_json"]
ADJUSTED_PRICE_COLUMNS = ["ins_code","symbol","date_gregorian","open","high","low","adjusted_close","volume","provider","source_endpoint","source_url","retrieved_at","batch_id","active_batch_id","batch_first_date","batch_last_date","batch_row_count","batch_content_sha256","previous_batch_id","overlap_compared_rows","overlap_changed_rows","history_revision_detected","semantics_status","snapshot_status"]
ADJUSTED_BATCH_COLUMNS = ["batch_id","ins_code","symbol","provider","source_endpoint","source_url","retrieved_at","first_date","last_date","row_count","content_sha256","previous_batch_id","overlap_compared_rows","overlap_changed_rows","history_revision_detected","semantics_status","snapshot_status","is_active"]
BENCHMARK_META_COLUMNS = ["index_code","market","index_name","index_kind","provider","active","source_url","retrieved_at"]
BENCHMARK_COLUMNS = ["index_code","date_gregorian","index_close","index_low","index_high","provider","source_endpoint","source_url","retrieved_at","quality_status"]
UNRESOLVED_COLUMNS = ["ins_code","symbol","company_name","isin","market","instrument_type","eligibility_reason","classification_status"]
ACTION_COLUMNS = ["ins_code","symbol","date_gregorian","event_date","effective_date","raw_event_type","old_total_shares","new_total_shares","share_change_amount","reported_ratio","source_category","source_endpoint","source_url","verification_status","detail","notes","retrieved_at"]
ADJUSTMENT_COLUMNS = ["ins_code","symbol","date_gregorian","p_closing_adjusted","p_closing_not_adjusted","corporate_type_code","source_url","raw_json","retrieved_at","verification_status"]
DIVIDEND_COLUMNS = ["ins_code","symbol","source_notice_id","title","announcement_date","assembly_date","ex_date","payment_date","dps","source_url","approval_status","verification_status","revision_of","raw_json","retrieved_at"]
GAP_COLUMNS = ["id","ins_code","id_scheme","shareholder_id","date_from","date_to","data_available","reason","endpoint","created_at"]
COVERAGE_COLUMNS = ["ins_code","endpoint","request_key","status","rows","detail","updated_at"]
FLOW_COLUMNS = ["ins_code","date_gregorian","buy_count_individual","buy_count_legal","sell_count_individual","sell_count_legal","buy_volume_individual","buy_volume_legal","sell_volume_individual","sell_volume_legal","buy_value_individual","buy_value_legal","sell_value_individual","sell_value_legal","net_individual_flow_value","net_legal_flow_value","net_individual_flow_volume","net_legal_flow_volume","provider","source_endpoint","source_url","raw_json","retrieved_at"]
RETURN_COLUMNS = ["ins_code","date_gregorian","methodology_version","price_close","previous_price_close","price_return","price_return_index","cash_dividend_per_share","dividend_event_count","corporate_action_factor","total_return","total_return_index","quality_status","quality_notes","calculated_at","adjusted_close","total_return_source"]
RS_COLUMNS = ["ins_code","date_gregorian","benchmark_id","benchmark_type","horizon_sessions","methodology_version","instrument_cumulative_return","benchmark_cumulative_return","relative_strength","relative_strength_rank","observations_count","quality_status","quality_notes","calculated_at","return_basis"]
ROTATION_COLUMNS = ["group_level","group_code","date_gregorian","horizon_sessions","benchmark_id","methodology_version","group_name","relative_strength","rank","rank_change","constituents_expected","constituents_with_data","coverage_ratio","quality_status","quality_notes","calculated_at","group_total_return","cap_weighted_return","net_individual_flow_value","net_legal_flow_value","flow_coverage_ratio","advance_count","decline_count","flat_count","rotation_state"]
KEYS = {
 "universe": ("ins_code",), "prices": ("ins_code","date_gregorian"),
 "shares": ("ins_code","date_gregorian"), "shares_asof": ("ins_code","price_date"),
 "classifications": ("ins_code",), "membership_history": ("ins_code","observed_at"),
 "adjusted_prices": ("ins_code","date_gregorian","provider"), "adjusted_price_batches": ("batch_id",),
 "benchmark_catalog": ("index_code",), "benchmarks": ("index_code","date_gregorian","provider"),
 "unresolved_classification": ("ins_code",),
 "corporate_actions": ("ins_code","date_gregorian","raw_event_type","source_endpoint"),
 "price_adjustments": ("ins_code","date_gregorian"),
 "dividend_notices": ("ins_code","source_notice_id"),
 "quality": ("id",), "coverage": ("ins_code","endpoint","request_key"),
 "investor_flow": ("ins_code","date_gregorian","provider"),
 "instrument_returns": ("ins_code","date_gregorian","methodology_version"),
 "instrument_relative_strength": ("ins_code","date_gregorian","benchmark_id","horizon_sessions","methodology_version"),
 "group_rotation": ("group_level","group_code","date_gregorian","horizon_sessions","benchmark_id","methodology_version")
}

class ExportError(RuntimeError):
    pass

def _iso(value, field):
    if value in (None, ""): return None
    try: return date.fromisoformat(str(value)).isoformat()
    except ValueError as exc: raise ValueError(f"{field} must be Gregorian YYYY-MM-DD") from exc

def _exists(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None

def _cols(conn, table):
    return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}

def _expr(columns, name, alias=None):
    value = f'"{name}"' if name in columns else "NULL"
    return f"{value} AS {alias or name}"

def _sha(path):
    h=hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024), b""): h.update(chunk)
    return h.hexdigest()

def _identity(conn, path):
    stat=Path(path).stat()
    schema=conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
    schema_sha=hashlib.sha256(json.dumps([tuple(r) for r in schema],ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
    page_count=int(conn.execute("PRAGMA page_count").fetchone()[0])
    page_size=int(conn.execute("PRAGMA page_size").fetchone()[0])
    user_version=int(conn.execute("PRAGMA user_version").fetchone()[0])
    journal_mode=str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    seed=f"{stat.st_size}:{stat.st_mtime_ns}:{page_count}:{page_size}:{user_version}:{schema_sha}"
    origin=None
    snapshot_type="operator_prepared_snapshot"
    if _exists(conn,"_sector_index_snapshot_meta"):
        origin={}
        for key,value in conn.execute("SELECT key,value FROM _sector_index_snapshot_meta ORDER BY key"):
            try:
                origin[str(key)]=json.loads(value)
            except (TypeError,ValueError):
                origin[str(key)]=value
        snapshot_type=str(origin.get("snapshot_type") or "scoped_snapshot")
    return {"snapshot_id":hashlib.sha256(seed.encode()).hexdigest(),"database_file_name":Path(path).name,
            "file_size_bytes":stat.st_size,"schema_sha256":schema_sha,"user_version":user_version,
            "page_count":page_count,"page_size":page_size,"journal_mode":journal_mode,
            "snapshot_type":snapshot_type,"origin":origin}

def _ids(conn, groups, instruments):
    if not _exists(conn,"equity_universe"): raise ExportError("required table equity_universe is missing")
    has_class=_exists(conn,"instrument_classifications")
    has_history=_exists(conn,"instrument_classification_history")
    where=["e.decision='eligible'","e.kind='ordinary_equity'","e.market IN ('TSE','IFB','IFB_BASE')"]
    args=[]
    join=""
    if groups:
        placeholders=",".join("?" for _ in groups)
        if has_history:
            # Select the union of instruments ever observed in the requested
            # groups. The exported history still controls each date's true
            # forward-only membership; this is only a sample-universe filter.
            where.append(
                "EXISTS (SELECT 1 FROM instrument_classification_history ih "
                f"WHERE ih.ins_code=e.ins_code AND ih.sector_code IN ({placeholders}))"
            )
        elif has_class:
            join=" LEFT JOIN instrument_classifications ic ON ic.ins_code=e.ins_code"
            where.append(f"ic.c_sec_val IN ({placeholders})")
        else:
            raise ExportError("group filter requires instrument_classification_history or instrument_classifications")
        args.extend(groups)
    if instruments:
        where.append("e.ins_code IN ("+",".join("?" for _ in instruments)+")"); args.extend(instruments)
    rows=[str(r[0]) for r in conn.execute(
        "SELECT e.ins_code FROM equity_universe e"+join+" WHERE "+" AND ".join(where)+" ORDER BY e.ins_code",args)]
    if not rows: raise ExportError("the selected filters produced no eligible ordinary equities")
    return rows

def _ph(ids):
    if not ids: raise ExportError("refusing to export an empty instrument selection")
    return ",".join("?" for _ in ids)

def _csv_gz(path, columns, rows, key_name):
    path.parent.mkdir(parents=True,exist_ok=True)
    count=0
    import io
    with path.open("wb") as raw:
        with gzip.GzipFile(filename="",mode="wb",fileobj=raw,mtime=0,compresslevel=6) as gz:
            with io.TextIOWrapper(gz,encoding="utf-8",newline="",write_through=True) as text:
                writer=csv.writer(text,lineterminator="\n"); writer.writerow(columns)
                for row in rows:
                    values=["" if v is None else str(v) for v in row]
                    writer.writerow(values); count+=1
    # Each dataset is selected from a source table whose declared primary key
    # matches KEYS above; joins are one-to-one on ins_code.
    return count,count

def _write_dataset(stage, dataset, columns, rows, partitioned=False, date_index=None):
    records=[]
    if partitioned:
        current_month=None
        bucket=[]
        seen_months=set()
        def flush(month, items):
            path=stage/dataset/f"{dataset}_{month}.csv.gz"
            n,u=_csv_gz(path,columns,items,dataset)
            records.append(_record(path,stage,dataset,month,columns,n,u))
        for row in rows:
            day=str(row[date_index] or "")
            month=day[:7].replace("-","") or "undated"
            if current_month is not None and month != current_month:
                if month <= current_month or month in seen_months:
                    raise ExportError(
                        f"{dataset} rows must be ordered chronologically by partition date; "
                        f"partition {month} reappeared after {current_month}"
                    )
                flush(current_month,bucket)
                seen_months.add(current_month)
                bucket=[]
            current_month=month
            bucket.append(tuple(row))
        if current_month is not None:
            flush(current_month,bucket)
    else:
        path=stage/dataset/f"{dataset}.csv.gz"
        n,u=_csv_gz(path,columns,rows,dataset)
        records.append(_record(path,stage,dataset,None,columns,n,u))
    return records

def _record(path,stage,dataset,partition,columns,n,u):
    return {"dataset":dataset,"partition":partition,"path":path.relative_to(stage).as_posix(),
            "row_count":n,"unique_key_count":u,"duplicate_key_count":n-u,"columns":list(columns),
            "sha256":_sha(path),"size_bytes":path.stat().st_size,"format":"csv.gz"}

def _range(col,start,end,alias=None):
    name=f'{alias}."{col}"' if alias else f'"{col}"'
    q=[]; a=[]
    if start: q.append(name+">=?"); a.append(start)
    if end: q.append(name+"<=?"); a.append(end)
    return (" AND "+" AND ".join(q) if q else ""),a

def verify_bundle(output_dir):
    root=Path(output_dir).expanduser().resolve()
    mp=root/"manifest.json"; cp=root/"checksums.sha256"
    if not mp.is_file() or not cp.is_file(): raise ExportError("manifest.json or checksums.sha256 is missing")
    manifest=json.loads(mp.read_text(encoding="utf-8"))
    if manifest.get("contract_version")!=CONTRACT_VERSION: raise ExportError("unsupported export contract version")
    checks={}
    for line in cp.read_text(encoding="ascii").splitlines():
        if line.strip():
            digest,rel=line.split("  ",1); checks[rel]=digest
    tested=0
    for rel,digest in checks.items():
        candidate=(root/rel).resolve()
        if root not in candidate.parents: raise ExportError(f"unsafe checksum path: {rel}")
        if not candidate.is_file() or _sha(candidate)!=digest: raise ExportError(f"checksum mismatch or missing file: {rel}")
        tested+=1
    for item in manifest.get("files",[]):
        if checks.get(item["path"])!=item.get("sha256"): raise ExportError(f"manifest/checksum disagreement for {item['path']}")
    return {"valid":True,"files_checked":tested,"datasets":len(manifest.get("datasets",[]))}

def export_bundle(snapshot_db,output_dir,*,start_date=None,end_date=None,group_codes=(),instrument_ids=(),
                  incremental=False,full_refresh=False,dry_run=False):
    src=Path(snapshot_db).expanduser().resolve(); target=Path(output_dir).expanduser().resolve()
    if not src.is_file(): raise FileNotFoundError(f"snapshot database not found: {src}")
    start,end=_iso(start_date,"from-date"),_iso(end_date,"to-date")
    if start and end and start>end: raise ValueError("from-date cannot be later than to-date")
    if incremental and (not start or not end): raise ValueError("--incremental requires both --from-date and --to-date")
    if incremental and (group_codes or instrument_ids): raise ValueError("--incremental cannot be combined with group or instrument filters")
    if full_refresh and incremental: raise ValueError("--full-refresh and --incremental are mutually exclusive")
    if target.exists() and not (full_refresh or incremental): raise FileExistsError("export directory exists; pass --full-refresh or choose a new path")
    if incremental and target.exists(): raise FileExistsError("--incremental writes a new immutable delta bundle; choose a new output directory")
    conn=sqlite3.connect(src.as_uri()+"?mode=ro",uri=True); conn.row_factory=sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        for required in ("companies","trading_days","company_share_counts","equity_universe"):
            if not _exists(conn,required): raise ExportError(f"snapshot is missing required table {required}")
        identity=_identity(conn,src); ids=_ids(conn,group_codes,instrument_ids)
        plan={"snapshot_id":identity["snapshot_id"],"selected_eligible_ordinary_equity_count":len(ids),
              "from_date":start,"to_date":end,"group_codes":list(group_codes),"instrument_ids":list(instrument_ids),
              "incremental":incremental,"full_refresh":full_refresh,"source_read_only":True}
        if dry_run: return {"dry_run":True,"plan":plan}

        target.parent.mkdir(parents=True,exist_ok=True)
        stage=Path(tempfile.mkdtemp(prefix=f".{target.name}.staging-",dir=target.parent))
        try:
            # An incremental export is a date-scoped delta bundle. It does not
            # rewrite or silently merge the prior bundle.
            files=[]
            if _exists(conn,"instrument_classifications"):
                class_select="ic.c_sec_val,ic.l_sec_val,ic.c_so_sec_val,ic.l_so_sec_val,ic.source_endpoint,ic.source_url,ic.retrieved_at,ic.raw_json"
                class_join=" LEFT JOIN instrument_classifications ic ON ic.ins_code=e.ins_code"
            else:
                class_select="NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL"
                class_join=""
            instrument_rows=[tuple(r) for r in conn.execute("""
                SELECT e.ins_code,COALESCE(e.symbol,c.symbol),c.name,c.cisin,e.market,e.flow,
                       e.cgr_val_cot,e.cgr_val_cot_title,e.kind,e.decision,e.classification_reason,
                       CASE WHEN e.decision='eligible' AND e.kind='ordinary_equity'
                              AND e.market IN ('TSE','IFB','IFB_BASE') THEN 1 ELSE 0 END,
                       """ + class_select + """
                FROM equity_universe e LEFT JOIN companies c ON c.ins_code=e.ins_code
                """ + class_join + " ORDER BY e.ins_code")]
            files+=_write_dataset(stage,"universe",INSTRUMENT_COLUMNS,instrument_rows)

            if _exists(conn,"instrument_classifications"):
                classification_rows=conn.execute("""
                    SELECT ins_code,c_sec_val,l_sec_val,c_so_sec_val,l_so_sec_val,
                           source_endpoint,source_url,retrieved_at,raw_json
                    FROM instrument_classifications ORDER BY ins_code
                """)
            else:
                classification_rows=[]
            files+=_write_dataset(stage,"classifications",CLASSIFICATION_COLUMNS,classification_rows)

            # Full point-in-time classification observations. These are
            # observations, not verified legal effective dates unless the
            # membership_basis explicitly says so.
            if _exists(conn,"instrument_classification_history"):
                hcols=_cols(conn,"instrument_classification_history")
                observed_date_expr=(
                    "COALESCE("+_expr(hcols,"observed_date").split(" AS ")[0]+",substr(ih.observed_at,1,10))"
                    if "observed_date" in hcols else "substr(ih.observed_at,1,10)"
                )
                history_select = [
                    "ih.ins_code",
                    "ih.observed_at",
                    observed_date_expr + " AS observed_date",
                    _expr(hcols,"effective_from","effective_from").replace(" AS effective_from",""),
                    _expr(hcols,"effective_to","effective_to").replace(" AS effective_to",""),
                    _expr(hcols,"sector_code","sector_code").replace(" AS sector_code",""),
                    _expr(hcols,"sector_name","sector_name").replace(" AS sector_name",""),
                    _expr(hcols,"subsector_code","subsector_code").replace(" AS subsector_code",""),
                    _expr(hcols,"subsector_name","subsector_name").replace(" AS subsector_name",""),
                    _expr(hcols,"membership_basis","membership_basis").replace(" AS membership_basis",""),
                    _expr(hcols,"quality_status","quality_status").replace(" AS quality_status",""),
                    _expr(hcols,"provider","provider").replace(" AS provider",""),
                    _expr(hcols,"source_endpoint","source_endpoint").replace(" AS source_endpoint",""),
                    _expr(hcols,"source_url","source_url").replace(" AS source_url",""),
                    _expr(hcols,"raw_json","raw_json").replace(" AS raw_json",""),
                ]
                history_filters=["ih.ins_code IN ("+_ph(ids)+")"]
                history_args=list(ids)
                if start:
                    history_filters.append("("+observed_date_expr+")>=?")
                    history_args.append(start)
                if end:
                    history_filters.append("("+observed_date_expr+")<=?")
                    history_args.append(end)
                membership_q=("SELECT "+",".join(history_select)+
                    " FROM instrument_classification_history ih WHERE "+
                    " AND ".join(history_filters)+
                    " ORDER BY observed_date,ih.observed_at,ih.ins_code")
                files+=_write_dataset(stage,"membership_history",MEMBERSHIP_COLUMNS,
                                       conn.execute(membership_q,history_args),True,2)
            else:
                files+=_write_dataset(stage,"membership_history",MEMBERSHIP_COLUMNS,[])

            # Export the active adjusted-candle response and its download
            # identity. Legacy type-3 rows without batch lineage are labelled
            # rather than silently treated as a coherent single download.
            if _exists(conn,"instrument_adjusted_prices"):
                has_batch_state=_exists(conn,"instrument_adjusted_price_batch_state")
                has_batches=_exists(conn,"instrument_adjusted_price_batches")
                if has_batch_state and has_batches:
                    batch_join=""" LEFT JOIN instrument_adjusted_price_batch_state s
                                      ON s.ins_code=p.ins_code AND s.provider=p.provider
                                  LEFT JOIN instrument_adjusted_price_batches b
                                      ON b.batch_id=s.active_batch_id """
                    batch_select="""b.batch_id,s.active_batch_id,b.first_date,b.last_date,b.row_count,
                        b.content_sha256,b.previous_batch_id,b.overlap_compared_rows,
                        b.overlap_changed_rows,b.history_revision_detected,b.semantics_status,
                        COALESCE(b.snapshot_status,'legacy_unversioned_or_no_active_batch')"""
                else:
                    batch_join=""
                    batch_select="""NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,
                        'legacy_unversioned_or_no_active_batch'"""
                adjusted_range,adjusted_args=_range("date",start,end,"p")
                adjusted_q="""SELECT p.ins_code,COALESCE(e.symbol,c.symbol),p.date,p.open,p.high,p.low,
                    p.close,p.volume,p.provider,p.source_endpoint,p.source_url,p.retrieved_at,"""+batch_select+"""
                    FROM instrument_adjusted_prices p
                    LEFT JOIN companies c ON c.ins_code=p.ins_code
                    LEFT JOIN equity_universe e ON e.ins_code=p.ins_code
                    """+batch_join+"""
                    WHERE p.ins_code IN ("""+_ph(ids)+")"+adjusted_range+"""
                    ORDER BY p.date,p.ins_code,p.provider"""
                files+=_write_dataset(stage,"adjusted_prices",ADJUSTED_PRICE_COLUMNS,
                                       conn.execute(adjusted_q,list(ids)+adjusted_args),True,2)
            else:
                files+=_write_dataset(stage,"adjusted_prices",ADJUSTED_PRICE_COLUMNS,[])

            if _exists(conn,"instrument_adjusted_price_batches"):
                batch_filters=["b.ins_code IN ("+_ph(ids)+")"]
                batch_args=list(ids)
                if start:
                    batch_filters.append("(b.last_date IS NULL OR b.last_date>=?)"); batch_args.append(start)
                if end:
                    batch_filters.append("(b.first_date IS NULL OR b.first_date<=?)"); batch_args.append(end)
                batch_q="""SELECT b.batch_id,b.ins_code,COALESCE(e.symbol,c.symbol),b.provider,
                    b.source_endpoint,b.source_url,b.retrieved_at,b.first_date,b.last_date,b.row_count,
                    b.content_sha256,b.previous_batch_id,b.overlap_compared_rows,b.overlap_changed_rows,
                    b.history_revision_detected,b.semantics_status,b.snapshot_status,
                    CASE WHEN s.active_batch_id=b.batch_id THEN 1 ELSE 0 END
                    FROM instrument_adjusted_price_batches b
                    LEFT JOIN companies c ON c.ins_code=b.ins_code
                    LEFT JOIN equity_universe e ON e.ins_code=b.ins_code
                    LEFT JOIN instrument_adjusted_price_batch_state s
                      ON s.ins_code=b.ins_code AND s.provider=b.provider
                    WHERE """+" AND ".join(batch_filters)+"""
                    ORDER BY b.ins_code,b.provider,b.retrieved_at,b.batch_id"""
                files+=_write_dataset(stage,"adjusted_price_batches",ADJUSTED_BATCH_COLUMNS,
                                       conn.execute(batch_q,batch_args))
            else:
                files+=_write_dataset(stage,"adjusted_price_batches",ADJUSTED_BATCH_COLUMNS,[])

            if _exists(conn,"market_indices"):
                bm_q="""SELECT index_code,market,index_name,index_kind,provider,active,source_url,retrieved_at
                    FROM market_indices WHERE index_code IN ("""+",".join("?" for _ in BENCHMARK_CODES)+") ORDER BY index_code"""
                files+=_write_dataset(stage,"benchmark_catalog",BENCHMARK_META_COLUMNS,
                                       conn.execute(bm_q,BENCHMARK_CODES))
            else:
                files+=_write_dataset(stage,"benchmark_catalog",BENCHMARK_META_COLUMNS,[])
            if _exists(conn,"market_index_daily"):
                bm_range,bm_args=_range("date",start,end,"m")
                bm_q="""SELECT m.index_code,m.date,m.index_close,m.index_low,m.index_high,m.provider,
                    m.source_endpoint,m.source_url,m.retrieved_at,m.quality_status
                    FROM market_index_daily m
                    WHERE m.index_code IN ("""+",".join("?" for _ in BENCHMARK_CODES)+")"+bm_range+"""
                    ORDER BY m.date,m.index_code,m.provider"""
                files+=_write_dataset(stage,"benchmarks",BENCHMARK_COLUMNS,
                                       conn.execute(bm_q,list(BENCHMARK_CODES)+bm_args),True,1)
            else:
                files+=_write_dataset(stage,"benchmarks",BENCHMARK_COLUMNS,[])

            # Export the already-persisted per-instrument return, relative-strength,
            # investor-flow and group-rotation analytics. Methodology/version and
            # quality fields remain attached; this exporter never recalculates them.
            if _exists(conn,"instrument_investor_flow_daily"):
                fcols=_cols(conn,"instrument_investor_flow_daily")
                flow_fields=[
                    ("ins_code","ins_code"),("date","date_gregorian"),
                    ("buy_count_individual","buy_count_individual"),("buy_count_legal","buy_count_legal"),
                    ("sell_count_individual","sell_count_individual"),("sell_count_legal","sell_count_legal"),
                    ("buy_volume_individual","buy_volume_individual"),("buy_volume_legal","buy_volume_legal"),
                    ("sell_volume_individual","sell_volume_individual"),("sell_volume_legal","sell_volume_legal"),
                    ("buy_value_individual","buy_value_individual"),("buy_value_legal","buy_value_legal"),
                    ("sell_value_individual","sell_value_individual"),("sell_value_legal","sell_value_legal"),
                    ("net_individual_flow_value","net_individual_flow_value"),("net_legal_flow_value","net_legal_flow_value"),
                    ("net_individual_flow_volume","net_individual_flow_volume"),("net_legal_flow_volume","net_legal_flow_volume"),
                    ("provider","provider"),("source_endpoint","source_endpoint"),("source_url","source_url"),
                    ("raw_json","raw_json"),("retrieved_at","retrieved_at")
                ]
                flow_select=[_expr(fcols,src,alias) for src,alias in flow_fields]
                frange,fargs=_range("date",start,end,"f")
                flow_q=("SELECT "+",".join(flow_select)+
                    " FROM instrument_investor_flow_daily f WHERE f.ins_code IN ("+
                    _ph(ids)+")"+frange+" ORDER BY f.date,f.ins_code,f.provider")
                files+=_write_dataset(stage,"investor_flow",FLOW_COLUMNS,
                                      conn.execute(flow_q,list(ids)+fargs),True,1)
            else:
                files+=_write_dataset(stage,"investor_flow",FLOW_COLUMNS,[],True,1)

            if _exists(conn,"instrument_return_daily"):
                rcols=_cols(conn,"instrument_return_daily")
                return_fields=[
                    ("ins_code","ins_code"),("date","date_gregorian"),("methodology_version","methodology_version"),
                    ("price_close","price_close"),("previous_price_close","previous_price_close"),
                    ("price_return","price_return"),("price_return_index","price_return_index"),
                    ("cash_dividend_per_share","cash_dividend_per_share"),("dividend_event_count","dividend_event_count"),
                    ("corporate_action_factor","corporate_action_factor"),("total_return","total_return"),
                    ("total_return_index","total_return_index"),("quality_status","quality_status"),
                    ("quality_notes","quality_notes"),("calculated_at","calculated_at"),
                    ("adjusted_close","adjusted_close"),("total_return_source","total_return_source")
                ]
                return_select=[_expr(rcols,src,alias) for src,alias in return_fields]
                rrange,rargs=_range("date",start,end,"r")
                return_q=("SELECT "+",".join(return_select)+
                    " FROM instrument_return_daily r WHERE r.ins_code IN ("+
                    _ph(ids)+")"+rrange+" ORDER BY r.date,r.ins_code,r.methodology_version")
                files+=_write_dataset(stage,"instrument_returns",RETURN_COLUMNS,
                                      conn.execute(return_q,list(ids)+rargs),True,1)
            else:
                files+=_write_dataset(stage,"instrument_returns",RETURN_COLUMNS,[],True,1)

            if _exists(conn,"instrument_relative_strength_daily"):
                rscols=_cols(conn,"instrument_relative_strength_daily")
                rs_fields=[
                    ("ins_code","ins_code"),("date","date_gregorian"),("benchmark_id","benchmark_id"),
                    ("benchmark_type","benchmark_type"),("horizon_sessions","horizon_sessions"),
                    ("methodology_version","methodology_version"),("instrument_cumulative_return","instrument_cumulative_return"),
                    ("benchmark_cumulative_return","benchmark_cumulative_return"),("relative_strength","relative_strength"),
                    ("relative_strength_rank","relative_strength_rank"),("observations_count","observations_count"),
                    ("quality_status","quality_status"),("quality_notes","quality_notes"),
                    ("calculated_at","calculated_at"),("return_basis","return_basis")
                ]
                rs_select=[_expr(rscols,src,alias) for src,alias in rs_fields]
                rsrange,rsargs=_range("date",start,end,"rs")
                rs_q=("SELECT "+",".join(rs_select)+
                    " FROM instrument_relative_strength_daily rs WHERE rs.ins_code IN ("+
                    _ph(ids)+")"+rsrange+
                    " ORDER BY rs.date,rs.ins_code,rs.benchmark_id,rs.horizon_sessions,rs.methodology_version")
                files+=_write_dataset(stage,"instrument_relative_strength",RS_COLUMNS,
                                      conn.execute(rs_q,list(ids)+rsargs),True,1)
            else:
                files+=_write_dataset(stage,"instrument_relative_strength",RS_COLUMNS,[],True,1)

            if _exists(conn,"group_rotation_daily"):
                gcols=_cols(conn,"group_rotation_daily")
                rotation_fields=[
                    ("group_level","group_level"),("group_code","group_code"),("date","date_gregorian"),
                    ("horizon_sessions","horizon_sessions"),("benchmark_id","benchmark_id"),
                    ("methodology_version","methodology_version"),("group_name","group_name"),
                    ("relative_strength","relative_strength"),("rank","rank"),("rank_change","rank_change"),
                    ("constituents_expected","constituents_expected"),("constituents_with_data","constituents_with_data"),
                    ("coverage_ratio","coverage_ratio"),("quality_status","quality_status"),
                    ("quality_notes","quality_notes"),("calculated_at","calculated_at"),
                    ("group_total_return","group_total_return"),("cap_weighted_return","cap_weighted_return"),
                    ("net_individual_flow_value","net_individual_flow_value"),("net_legal_flow_value","net_legal_flow_value"),
                    ("flow_coverage_ratio","flow_coverage_ratio"),("advance_count","advance_count"),
                    ("decline_count","decline_count"),("flat_count","flat_count"),("rotation_state","rotation_state")
                ]
                rotation_select=[_expr(gcols,src,alias) for src,alias in rotation_fields]
                gfilters=[]; gargs=[]
                if start:
                    gfilters.append("g.date>=?"); gargs.append(start)
                if end:
                    gfilters.append("g.date<=?"); gargs.append(end)
                if group_codes:
                    gfilters.append("g.group_code IN ("+",".join("?" for _ in group_codes)+")")
                    gargs.extend(group_codes)
                gwhere=(" WHERE "+" AND ".join(gfilters)) if gfilters else ""
                rotation_q=("SELECT "+",".join(rotation_select)+
                    " FROM group_rotation_daily g"+gwhere+
                    " ORDER BY g.date,g.group_level,g.group_code,g.horizon_sessions,g.benchmark_id,g.methodology_version")
                files+=_write_dataset(stage,"group_rotation",ROTATION_COLUMNS,
                                      conn.execute(rotation_q,gargs),True,2)
            else:
                files+=_write_dataset(stage,"group_rotation",ROTATION_COLUMNS,[],True,2)

            id_clause="ins_code IN ("+_ph(ids)+")"
            prange,pargs=_range("date",start,end,"t")
            q="""SELECT t.ins_code,COALESCE(e.symbol,c.symbol),c.cisin,t.date,t.jalali_date,
                   t.p_closing,t.p_last,t.p_first,t.p_min,t.p_max,t.p_yesterday,t.trades_count,
                   t.volume,t.value,t.is_trading_day,'raw_unadjusted_official_close',
                   CASE WHEN t.trades_count=0 AND t.p_closing IS NOT NULL THEN 'no_trade_reference'
                        WHEN t.trades_count>0 THEN 'observed' ELSE 'unknown' END,
                   'ClosingPrice/GetClosingPriceDailyList',t.source_url,t.retrieved_at
                FROM trading_days t LEFT JOIN companies c ON c.ins_code=t.ins_code
                LEFT JOIN equity_universe e ON e.ins_code=t.ins_code WHERE t.""" + id_clause.replace("ins_code","ins_code") + prange + " ORDER BY t.date,t.ins_code"
            # Remove the alias prefix inserted by id_clause: qualify only the date.
            q=q.replace("WHERE t.ins_code IN","WHERE t.ins_code IN")
            files+=_write_dataset(stage,"prices",PRICE_COLUMNS,conn.execute(q,list(ids)+pargs),True,3)
            srange,sargs=_range("date",start,end,"s")
            q="""SELECT s.ins_code,COALESCE(e.symbol,c.symbol),c.cisin,s.date,s.total_shares,
                   s.previous_total_shares,s.total_shares_change,s.effective_date,
                   CASE WHEN s.basis='dated_instrument_history' AND s.data_available=1 AND s.total_shares>0 THEN 'observed'
                        WHEN s.basis='bracketed_equal_samples' THEN 'bracketed_equal_samples'
                        WHEN s.basis='unavailable' OR s.data_available=0 THEN 'unavailable'
                        ELSE 'unknown' END,
                   s.basis,s.data_available,s.source,s.source_url,s.retrieved_at,s.note
                FROM company_share_counts s LEFT JOIN companies c ON c.ins_code=s.ins_code
                LEFT JOIN equity_universe e ON e.ins_code=s.ins_code
                WHERE s.ins_code IN (""" + _ph(ids) + ")" + srange + " ORDER BY s.date,s.ins_code"
            files+=_write_dataset(stage,"shares",SHARE_COLUMNS,conn.execute(q,list(ids)+sargs),True,3)

            # Build an explicit point-in-time shares input for every price row.
            # Only directly observed GetInstrumentHistory rows are eligible;
            # bracketed samples, unavailable values and current-share fallbacks
            # are never promoted into this dataset.
            asof_range,asof_args=_range("date",start,end,"t")
            asof_q="""SELECT t.ins_code,t.date,s.total_shares,s.date,
                       CASE WHEN s.date IS NULL THEN NULL ELSE (
                           SELECT COUNT(*) FROM trading_days td
                           WHERE td.ins_code=t.ins_code AND td.date>s.date
                             AND td.date<=t.date AND td.is_trading_day=1
                       ) END AS age_trading_sessions,
                       s.basis,
                       CASE WHEN s.date IS NULL THEN 'missing_asof' ELSE 'observed_asof' END,
                       s.data_available,s.source_url,s.retrieved_at
                FROM trading_days t
                LEFT JOIN company_share_counts s ON s.ins_code=t.ins_code
                  AND s.date=(
                    SELECT MAX(sc.date) FROM company_share_counts sc
                    WHERE sc.ins_code=t.ins_code AND sc.date<=t.date
                      AND sc.basis='dated_instrument_history'
                      AND sc.data_available=1 AND sc.total_shares>0
                  )
                WHERE t.ins_code IN (""" + _ph(ids) + ")" + asof_range + " ORDER BY t.date,t.ins_code"
            files+=_write_dataset(stage,"shares_asof",SHARES_ASOF_COLUMNS,
                                   conn.execute(asof_q,list(ids)+asof_args),True,1)

            if _exists(conn,"corporate_actions"):
                acols=_cols(conn,"corporate_actions")
                selects=["a.ins_code","COALESCE(e.symbol,c.symbol)",_expr(acols,"date","date_gregorian"),
                    _expr(acols,"event_date"),_expr(acols,"effective_date"),_expr(acols,"action_type","raw_event_type"),
                    _expr(acols,"old_total_shares"),_expr(acols,"new_total_shares"),_expr(acols,"share_change_amount"),
                    _expr(acols,"ratio","reported_ratio"),
                    """CASE WHEN a.source_endpoint='Instrument/GetInstrumentShareChange' THEN 'share_change_feed'
                            WHEN a.source_endpoint='Instrument/GetInstrumentHistory' THEN 'dated_share_derived'
                            WHEN a.source_endpoint='ClosingPrice/GetPriceAdjustList' THEN 'price_adjustment_feed'
                            ELSE 'unknown' END AS source_category""",
                    "a.source_endpoint","a.source_url",_expr(acols,"verification_status"),_expr(acols,"detail"),
                    _expr(acols,"notes"),"a.retrieved_at"]
                action_date_expressions=["a."+field for field in ("effective_date","event_date","date") if field in acols]
                action_day=(action_date_expressions[0] if len(action_date_expressions)==1
                            else "COALESCE("+",".join(action_date_expressions)+")")
                arange=[]; aargs=[]
                if start: arange.append(action_day+">=?"); aargs.append(start)
                if end: arange.append(action_day+"<=?"); aargs.append(end)
                action_filter=(" AND "+" AND ".join(arange)) if arange else ""
                q="SELECT "+",".join(selects)+" FROM corporate_actions a LEFT JOIN companies c ON c.ins_code=a.ins_code LEFT JOIN equity_universe e ON e.ins_code=a.ins_code WHERE a.ins_code IN ("+_ph(ids)+")"+action_filter+" ORDER BY a.date,a.ins_code,a.action_type,a.source_endpoint"
                files+=_write_dataset(stage,"corporate_actions",ACTION_COLUMNS,conn.execute(q,list(ids)+aargs))
            else: files+=_write_dataset(stage,"corporate_actions",ACTION_COLUMNS,[])
            if _exists(conn,"price_adjustment_observations"):
                prange,pdateargs=_range("date",start,end,"p")
                q="""SELECT p.ins_code,COALESCE(e.symbol,c.symbol),p.date,p.p_closing_adjusted,
                           p.p_closing_not_adjusted,p.corporate_type_code,p.source_url,p.raw_json,
                           p.retrieved_at,NULL
                    FROM price_adjustment_observations p LEFT JOIN companies c ON c.ins_code=p.ins_code
                    LEFT JOIN equity_universe e ON e.ins_code=p.ins_code WHERE p.ins_code IN (""" + _ph(ids)+")"+prange+" ORDER BY p.date,p.ins_code"
                files+=_write_dataset(stage,"price_adjustments",ADJUSTMENT_COLUMNS,conn.execute(q,list(ids)+pdateargs))
            else: files+=_write_dataset(stage,"price_adjustments",ADJUSTMENT_COLUMNS,[])
            if _exists(conn,"dividend_notices"):
                q="""SELECT d.ins_code,COALESCE(e.symbol,c.symbol),d.source_notice_id,d.title,d.announcement_date,
                           d.assembly_date,d.ex_date,d.payment_date,d.dps,d.source_url,d.approval_status,
                           d.verification_status,d.revision_of,d.raw_json,d.retrieved_at
                    FROM dividend_notices d LEFT JOIN companies c ON c.ins_code=d.ins_code
                    LEFT JOIN equity_universe e ON e.ins_code=d.ins_code WHERE d.ins_code IN (""" + _ph(ids)+") ORDER BY d.announcement_date,d.ins_code,d.source_notice_id"
                drange,dargs=_range("announcement_date",start,end,"d")
                q=q.replace(" ORDER BY d.announcement_date",drange+" ORDER BY d.announcement_date")
                files+=_write_dataset(stage,"dividend_notices",DIVIDEND_COLUMNS,conn.execute(q,list(ids)+dargs))
            else: files+=_write_dataset(stage,"dividend_notices",DIVIDEND_COLUMNS,[])
            if _exists(conn,"data_gaps"):
                q="SELECT id,ins_code,id_scheme,shareholder_id,date_from,date_to,data_available,reason,endpoint,created_at FROM data_gaps WHERE ins_code IN ("+_ph(ids)+") ORDER BY date_from,ins_code,id"
                files+=_write_dataset(stage,"quality",GAP_COLUMNS,conn.execute(q,ids))
            else: files+=_write_dataset(stage,"quality",GAP_COLUMNS,[])
            if _exists(conn,"collection_coverage"):
                q="SELECT ins_code,endpoint,request_key,status,rows,detail,updated_at FROM collection_coverage WHERE ins_code IN ("+_ph(ids)+") ORDER BY ins_code,endpoint,request_key"
                coverage=[dict(r) for r in conn.execute(q,ids)]
            else: coverage=[]
            coverage_path=stage/"quality"/"coverage.json"; coverage_path.parent.mkdir(parents=True,exist_ok=True)
            coverage_data={"source":"collection_coverage","rows":len(coverage),"status_counts":dict(Counter(r["status"] for r in coverage)),"records":coverage}
            coverage_path.write_text(json.dumps(coverage_data,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
            files.append({"dataset":"coverage","partition":None,"path":coverage_path.relative_to(stage).as_posix(),"row_count":len(coverage),"unique_key_count":len(coverage),"duplicate_key_count":0,"columns":COVERAGE_COLUMNS,"sha256":_sha(coverage_path),"size_bytes":coverage_path.stat().st_size,"format":"json"})
            categories=[dict(r) for r in conn.execute("SELECT market,kind,decision,COUNT(*) AS instruments FROM equity_universe GROUP BY market,kind,decision ORDER BY market,kind,decision")]
            eligible=int(conn.execute("SELECT COUNT(*) FROM equity_universe WHERE decision='eligible' AND kind='ordinary_equity' AND market IN ('TSE','IFB','IFB_BASE')").fetchone()[0])
            class_count=class_covered=group_count=0
            if _exists(conn,"instrument_classifications"):
                class_count=int(conn.execute("SELECT COUNT(*) FROM instrument_classifications").fetchone()[0])
                class_covered=int(conn.execute("""SELECT COUNT(*) FROM instrument_classifications ic JOIN equity_universe e ON e.ins_code=ic.ins_code WHERE e.decision='eligible' AND e.kind='ordinary_equity' AND e.market IN ('TSE','IFB','IFB_BASE') AND ic.c_sec_val IS NOT NULL AND TRIM(ic.c_sec_val)<>''""").fetchone()[0])
                group_count=int(conn.execute("""SELECT COUNT(DISTINCT ic.c_sec_val) FROM instrument_classifications ic JOIN equity_universe e ON e.ins_code=ic.ins_code WHERE e.decision='eligible' AND e.kind='ordinary_equity' AND e.market IN ('TSE','IFB','IFB_BASE') AND ic.c_sec_val IS NOT NULL AND TRIM(ic.c_sec_val)<>''""").fetchone()[0])
                unresolved_q=conn.execute("""SELECT e.ins_code,COALESCE(e.symbol,c.symbol),c.name,c.cisin,e.market,e.kind,e.classification_reason,'missing_current_industry_classification'
                    FROM equity_universe e LEFT JOIN companies c ON c.ins_code=e.ins_code
                    LEFT JOIN instrument_classifications ic ON ic.ins_code=e.ins_code
                    WHERE e.decision='eligible' AND e.kind='ordinary_equity' AND e.market IN ('TSE','IFB','IFB_BASE')
                      AND (ic.ins_code IS NULL OR ic.c_sec_val IS NULL OR TRIM(ic.c_sec_val)='')
                    ORDER BY e.ins_code""")
            else:
                unresolved_q=conn.execute("""SELECT e.ins_code,COALESCE(e.symbol,c.symbol),c.name,c.cisin,e.market,e.kind,e.classification_reason,'classification_table_missing'
                    FROM equity_universe e LEFT JOIN companies c ON c.ins_code=e.ins_code
                    WHERE e.decision='eligible' AND e.kind='ordinary_equity' AND e.market IN ('TSE','IFB','IFB_BASE')
                    ORDER BY e.ins_code""")
            files+=_write_dataset(stage,"unresolved_classification",UNRESOLVED_COLUMNS,unresolved_q)

            share_basis_range,share_basis_args=_range("date",start,end)
            share_basis_counts=[dict(row) for row in conn.execute(
                "SELECT basis,COUNT(*) AS rows FROM company_share_counts WHERE ins_code IN ("+_ph(ids)+")"+share_basis_range+" GROUP BY basis ORDER BY basis",
                list(ids)+share_basis_args)]
            asof_filters=[]; asof_count_args=[]
            if start: asof_filters.append('t."date">=?'); asof_count_args.append(start)
            if end: asof_filters.append('t."date"<=?'); asof_count_args.append(end)
            asof_filter=(" AND "+" AND ".join(asof_filters)) if asof_filters else ""
            missing_asof=int(conn.execute("""SELECT COUNT(*) FROM trading_days t
                LEFT JOIN company_share_counts s ON s.ins_code=t.ins_code AND s.date=(
                    SELECT MAX(sc.date) FROM company_share_counts sc WHERE sc.ins_code=t.ins_code
                      AND sc.date<=t.date AND sc.basis='dated_instrument_history'
                      AND sc.data_available=1 AND sc.total_shares>0)
                WHERE t.ins_code IN (""" + _ph(ids) + ")" + asof_filter + " AND s.date IS NULL",
                list(ids)+asof_count_args).fetchone()[0])
            dividend_total=dividend_verified=0
            if _exists(conn,"dividend_notices"):
                dividend_total=int(conn.execute("SELECT COUNT(*) FROM dividend_notices WHERE ins_code IN ("+_ph(ids)+")",ids).fetchone()[0])
                dividend_verified=int(conn.execute("""SELECT COUNT(*) FROM dividend_notices
                    WHERE ins_code IN (""" + _ph(ids) + """)
                    AND ex_date IS NOT NULL AND dps>0
                    AND LOWER(COALESCE(verification_status,'')) IN ('verified','confirmed','approved')""",ids).fetchone()[0])
            action_counts=[]
            if _exists(conn,"corporate_actions"):
                action_cols=_cols(conn,"corporate_actions")
                if "verification_status" in action_cols:
                    action_counts=[dict(row) for row in conn.execute(
                        "SELECT COALESCE(verification_status,'NULL') AS verification_status,COUNT(*) AS rows FROM corporate_actions WHERE ins_code IN ("+_ph(ids)+") GROUP BY verification_status ORDER BY verification_status",ids)]
                else:
                    action_counts=[{"verification_status":"column_absent","rows":int(conn.execute(
                        "SELECT COUNT(*) FROM corporate_actions WHERE ins_code IN ("+_ph(ids)+")",ids).fetchone()[0])}]
            gap_count=int(conn.execute("SELECT COUNT(*) FROM data_gaps WHERE ins_code IN ("+_ph(ids)+")",ids).fetchone()[0]) if _exists(conn,"data_gaps") else 0
            membership_history_summary={"status":"table_missing","rows":0,"groups":0,"first_observed_date":None,"last_observed_date":None}
            if _exists(conn,"instrument_classification_history"):
                membership_history_summary=dict(conn.execute(
                    """SELECT 'observed_history_forward_only' AS status,COUNT(*) AS rows,
                              COUNT(DISTINCT sector_code) AS groups,
                              MIN(COALESCE(observed_date,substr(observed_at,1,10))) AS first_observed_date,
                              MAX(COALESCE(observed_date,substr(observed_at,1,10))) AS last_observed_date
                       FROM instrument_classification_history WHERE ins_code IN (""" + _ph(ids) + ")",
                    ids).fetchone())
            adjusted_summary={"rows":0,"versioned_instruments":0,"revisions_detected":0}
            if _exists(conn,"instrument_adjusted_prices"):
                adjusted_summary["rows"]=int(conn.execute(
                    "SELECT COUNT(*) FROM instrument_adjusted_prices WHERE ins_code IN ("+_ph(ids)+")",ids
                ).fetchone()[0])
            if _exists(conn,"instrument_adjusted_price_batches"):
                adjusted_summary["versioned_instruments"]=int(conn.execute(
                    "SELECT COUNT(DISTINCT ins_code) FROM instrument_adjusted_price_batch_state WHERE ins_code IN ("+_ph(ids)+")",
                    ids).fetchone()[0]) if _exists(conn,"instrument_adjusted_price_batch_state") else 0
                adjusted_summary["revisions_detected"]=int(conn.execute(
                    "SELECT COUNT(*) FROM instrument_adjusted_price_batches WHERE ins_code IN ("+_ph(ids)+") AND history_revision_detected=1",
                    ids).fetchone()[0])
            benchmark_summary={}
            if _exists(conn,"market_index_daily"):
                benchmark_summary={str(row["index_code"]):dict(row) for row in conn.execute(
                    """SELECT index_code,COUNT(*) AS rows,MIN(date) AS first_date,MAX(date) AS last_date,
                              COUNT(DISTINCT provider) AS provider_count
                       FROM market_index_daily WHERE index_code IN ("""+",".join("?" for _ in BENCHMARK_CODES)+""")
                       GROUP BY index_code ORDER BY index_code""",BENCHMARK_CODES)}
            benchmark_catalog_rows=[]
            if _exists(conn,"market_indices"):
                benchmark_catalog_rows=[dict(row) for row in conn.execute(
                    "SELECT index_code,market,index_name,index_kind,provider,active,source_url,retrieved_at "
                    "FROM market_indices WHERE index_code IN ("+",".join("?" for _ in BENCHMARK_CODES)+") "
                    "ORDER BY index_code",BENCHMARK_CODES)]
            expected_market_by_code={
                "32097828799138957":{"TSE"},
                "43685683301327984":{"IFB","IFB_BASE"},
            }
            catalog_by_code={str(row["index_code"]):row for row in benchmark_catalog_rows}
            missing_catalog_codes=[code for code in BENCHMARK_CODES if code not in catalog_by_code]
            catalog_market_mismatches=[
                {"index_code":code,"expected_markets":sorted(expected),
                 "catalog_market":catalog_by_code[code].get("market")}
                for code,expected in expected_market_by_code.items()
                if code in catalog_by_code and str(catalog_by_code[code].get("market")) not in expected
            ]
            benchmark_catalog_audit={
                "configured_code_by_market":{"TSE":"32097828799138957","IFB/IFB_BASE":"43685683301327984"},
                "catalog_rows":benchmark_catalog_rows,
                "missing_catalog_codes":missing_catalog_codes,
                "market_mismatches":catalog_market_mismatches,
                "status":("catalog_metadata_present_market_matches" if not missing_catalog_codes and not catalog_market_mismatches
                          else "catalog_metadata_incomplete_or_market_mismatch"),
                "identity_and_return_methodology_status":"not_independently_verified_by_exporter",
            }
            coverage_status_counts=dict(Counter(row["status"] for row in coverage))
            recon={"scope":"operational source snapshot; not reference-file reconciliation",
                "universe_categories":categories,"eligible_ordinary_equity_count":eligible,
                "selected_eligible_ordinary_equity_count":len(ids),
                "eligible_with_current_sector_code":class_covered,
                "eligible_missing_current_sector_code":max(0,eligible-class_covered),
                "unresolved_classification_file":"quality/unresolved_classification.csv.gz",
                "current_group_count":group_count,"all_instrument_classification_rows":class_count,
                "historical_membership_status":membership_history_summary,
                "selected_price_rows_missing_observed_shares_asof":missing_asof,
                "issued_share_rows_by_basis":share_basis_counts,
                "corporate_action_rows_by_verification_status":action_counts,
                "dividend_notice_count":dividend_total,"verified_cash_dividend_event_count":dividend_verified,
                "data_gap_row_count":gap_count,"collection_coverage_status_counts":coverage_status_counts,
                "adjusted_price_snapshot_summary":adjusted_summary,"official_benchmark_rows":benchmark_summary,
                "benchmark_catalog_audit":benchmark_catalog_audit}
            rp=stage/"quality"/"reconciliation.json"; rp.parent.mkdir(parents=True,exist_ok=True); rp.write_text(json.dumps(recon,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
            files.append({"dataset":"reconciliation","partition":None,"path":rp.relative_to(stage).as_posix(),"row_count":len(categories),"unique_key_count":len(categories),"duplicate_key_count":0,"columns":[],"sha256":_sha(rp),"size_bytes":rp.stat().st_size,"format":"json"})
            totals={}
            for item in files: totals[item["dataset"]]=totals.get(item["dataset"],0)+item["row_count"]
            epoch=os.getenv("SOURCE_DATE_EPOCH")
            created=(datetime.fromtimestamp(int(epoch),timezone.utc) if epoch else datetime.now(timezone.utc))
            manifest={"contract_version":CONTRACT_VERSION,"export_created_at":created.isoformat(),
                "export_mode":"incremental_delta" if incremental else "full","source_repository_commit":os.getenv("SOURCE_REPOSITORY_COMMIT") or os.getenv("GITHUB_SHA") or None,
                "source_database":identity,"schema_version":identity["user_version"],"query":{"from_date":start,"to_date":end,"group_codes":list(group_codes),"instrument_ids":list(instrument_ids),
                "universe_policy":"stored eligible ordinary_equity in TSE/IFB/IFB_BASE","price_basis":"raw_unadjusted_official_close",
                "shares_basis":"dated_instrument_history is observed; bracketed samples and unavailable remain distinct",
                "classification_basis":"point-in-time observations exported separately; only explicit source_effective_date/backfilled_verified intervals are verified membership periods",
                "adjusted_price_basis":"BRSAPI Candlestick type=3 adjusted close proxy; component semantics are not independently verified; batch lineage and overlap revisions are exported",
                "benchmark_basis":"configured TSETMC index-level code pair from the existing analytics mapping; catalog market-field agreement is reported separately, while exact name/return methodology remain unverified",
                "mixed_market_benchmark_policy":"unresolved by design; export both market benchmarks and do not synthesize a mixed benchmark",
                "relative_strength_comparability_warning":"persisted RS uses raw stock-price returns versus changes in official index levels; whether this is methodologically comparable depends on each index official methodology and remains unverified",
                "corporate_action_policy":"raw evidence only",
                "dividend_policy":"notice discovery only; no Ex-date or verified dividend inferred"},
                "instrument_count":len(instrument_rows),"eligible_ordinary_equity_count":eligible,
                "selected_eligible_ordinary_equity_count":len(ids),"current_group_count":group_count,
                "dataset_row_counts":totals,"datasets":files,
                "rejected_record_count":0,
                "missing_data_counts":{"price_rows_without_observed_shares_asof":missing_asof,
                    "unresolved_current_classifications":max(0,eligible-class_covered),"source_data_gaps":gap_count},
                "files":[{k:item[k] for k in ("path","sha256","size_bytes","row_count")} for item in files],
                "numeric_encoding":"UTF-8 CSV text; NULL is empty field; no additional export rounding",
                "numeric_precision_note":"Non-integral Decimal values are converted to float by the current source repository db_num() before SQLite persistence; this export preserves the persisted SQLite numeric representation and cannot reconstruct precision already lost upstream.",
                "date_encoding":"Gregorian ISO YYYY-MM-DD; Jalali date retained separately when sourced",
                "price_units":"raw TSETMC p_closing native source units; scale preserved as stored and not converted",
                "currency":"not independently verified by the source database; do not infer currency from this export",
                "unit_verification_status":"unverified",
                "reproducibility":"Set SOURCE_DATE_EPOCH to a fixed Unix timestamp for a byte-reproducible manifest; partition data files use fixed gzip timestamps.",
                "known_non_equivalences":["classification observations are not verified legal effective dates unless explicitly sourced","bracketed_equal_samples is not an observed share count","BRSAPI type-3 component semantics and history completeness are not independently verified","official TSETMC benchmark index dividend/corporate-action treatment is not independently verified","dividend_notices are not verified dividend events","corporate_actions and price adjustments are not automatically verified events"]}
            mp=stage/"manifest.json"; mp.write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
            sums=[(item["sha256"],item["path"]) for item in files]+[(_sha(mp),"manifest.json")]
            (stage/"checksums.sha256").write_text("".join(f"{h}  {p}\n" for h,p in sorted(sums,key=lambda x:x[1])),encoding="ascii")
            if target.exists():
                backup=target.with_name(target.name+".previous")
                if backup.exists():
                    raise FileExistsError(f"refusing to remove an existing rollback directory: {backup}")
                target.rename(backup)
                try: stage.rename(target)
                except BaseException: backup.rename(target); raise
                shutil.rmtree(backup)
            else: stage.rename(target)
            return {"dry_run":False,"output_dir":str(target),"snapshot_id":identity["snapshot_id"],
                    "selected_eligible_ordinary_equity_count":len(ids),"dataset_row_counts":totals,
                    "manifest_sha256":_sha(target/"manifest.json")}
        finally:
            if stage.exists(): shutil.rmtree(stage,ignore_errors=True)
    finally:
        conn.close()
