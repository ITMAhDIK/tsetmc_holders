"""Shareholder ID cross-reference.

TSETMC puts the field ``shareHolderShareID`` in several endpoints, but it does NOT mean the same
thing everywhere.  Evidence from a real extraction (symbol زرگر):

* ``GetInstrumentShareHolderLast`` / ``GetShareHolderHistory``: a key that stays constant for
  months and that the history endpoint accepts  (scheme ``share_id``, "stable").
* ``Shareholder/{insCode}/{dEven}``: a record-level id that changes over time and that the history
  endpoint rejects (scheme ``ondate_share_id``).  94 of 146 such rows matched a stable-id row
  exactly (same date, same shares, same name) with zero contradictions, and on several dates the
  two groups summed to identical percentages (99 + 99, 74.946 + 74.946) - the same holders were
  being counted twice.

A link ``record id -> stable id`` is created only when ALL hold:
  1. the SOURCE rows coincide exactly: same date AND same share count AND same normalised name;
  2. the candidate is unique (exactly one stable id has that (date, shares, name));
  3. no date exists where both ids are observed with different share counts (no contradiction);
  4. no two record ids observed on the same date map to the same stable id;
  5. masked natural persons ("شخص حقیقی") need >= 2 independent matching dates (their name carries
     no information).
Status is ``inferred_exact_match`` - deliberately weaker than ``verified_same_source_row`` (the
source itself placed both ids in one row).  Names are used only as a *consistency check* on top
of exact numeric equality, never alone.  Nothing is ever merged on name similarity.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict

from services.identity import SCHEME_HOLDER, SCHEME_ONDATE, SCHEME_SHARE
from utils.text import INDIVIDUAL_NAME, normalize_fa

STABLE_ENDPOINTS = ("shareholder_history", "legacy_shareholder", "shareholder_last")
RECORD_ENDPOINT = "shareholders_on_date"

STATUS_SELF = "source_id"
STATUS_SAME_ROW = "verified_same_source_row"
STATUS_INFERRED = "inferred_exact_match"
STATUS_UNLINKED = "unlinked_record_id"
STATUS_AMBIGUOUS = "ambiguous_not_linked"


def merge_same_row_links(observations: list[dict], stored_links: list[dict] | None = None,
                         on_conflict=None) -> list[dict]:
    """Merge verified same-source-row links for ``build_xref``.

    Two sources, both held to the same rule that ``IdentityService.register``
    uses: a link exists only when one source row carried both ids.  Stored
    links are accepted only with basis ``same_source_row``; anything else
    (including ``unconfirmed`` candidates, which live in a different table
    and are never passed here) is not promoted to ``verified_same_source_row``.

    Stored observations carry the same evidence in ``raw_holder_id`` /
    ``raw_share_id``.  Re-deriving links from them is what repairs a link
    that a previous run already deleted while skipping a covered snapshot
    date: the observation survives ``clear_run_artifacts`` even when the
    link row did not.  A link is created only when the observation's key
    is exactly its raw share id (``source_id == raw_share_id``) and both
    raw ids are present, so a holder-only observation can never create one,
    and names are never consulted.

    Idempotent and conflict-safe: the same (source, target) pair appears
    once, however many observations or stored rows repeat it.  If two
    sources disagree about one source id, the first target wins and
    ``on_conflict(source, kept, rejected)`` is called; the conflicting
    target is never promoted.  This mirrors ``IdentityService.register``,
    which reports ``conflicting_id_link`` instead of overwriting a link.
    """
    merged: dict[tuple, tuple] = {}
    order: list[tuple] = []

    def _put(a, b):
        if a not in merged:
            merged[a] = b
            order.append(a)

    for l in stored_links or []:
        if l.get("basis") != "same_source_row":
            continue
        _put((l["scheme_a"], l["id_a"]), (l["scheme_b"], l["id_b"]))
    for o in observations:
        # BUG-016: a NULL-dated observation must never create a verified
        # link, even though it may carry both raw ids.  Dated rows are
        # unaffected; build_xref's own matching loop already skips
        # NULL-dated rows, and this closes the same hole here.
        if o.get("row_date") is None:
            continue
        rh, rs = o.get("raw_holder_id"), o.get("raw_share_id")
        if not rh or not rs:
            continue
        if o.get("source_id") != rs:
            continue
        a, b = (o["id_scheme"], o["source_id"]), (SCHEME_HOLDER, rh)
        if a in merged and merged[a] != b:
            if on_conflict is not None:
                on_conflict(a, merged[a], b)
            continue
        _put(a, b)
    return [dict(scheme_a=a[0], id_a=a[1], scheme_b=merged[a][0], id_b=merged[a][1],
                 basis="same_source_row") for a in order]


def build_xref(observations: list[dict], names: dict[tuple[str, int], str | None],
               same_row_links: list[dict] | None = None, min_evidence: int = 1) -> tuple[list[dict], list[dict]]:
    """Return (xref rows, findings).  ``observations`` are source_observations rows.

    One row per source identity (BUG-002A): a source with a valid verified
    same-row link gets exactly that row.  Any earlier inferred, ambiguous
    or unlinked row for the same source is a contradictory duplicate, not
    additional evidence, so it is removed -- verified evidence is strictly
    stronger than an inference (see the module docstring).  This also makes
    ``Canonicalizer`` and ``get_xref`` deterministic for that source: with
    one row there is no last-wins ordering to depend on.
    """
    stable_idx: dict[tuple, set] = defaultdict(set)         # (date, shares) -> {(scheme,id)}
    stable_obs: dict[tuple, dict] = defaultdict(dict)       # (scheme,id) -> {date: shares}
    record_obs: dict[tuple, dict] = defaultdict(dict)
    record_names: dict[tuple, str] = {}
    for o in observations:
        key = (o["id_scheme"], o["source_id"])
        if o["shares"] is None or o["row_date"] is None:
            continue
        if o["endpoint"] in STABLE_ENDPOINTS:
            stable_idx[(o["row_date"], o["shares"])].add(key)
            stable_obs[key][o["row_date"]] = o["shares"]
        elif o["endpoint"] == RECORD_ENDPOINT and o["id_scheme"] == SCHEME_ONDATE:
            record_obs[key][o["row_date"]] = o["shares"]
            if o.get("name"):
                record_names[key] = normalize_fa(o["name"])
    findings: list[dict] = []
    rows: list[dict] = []
    proposals: dict[tuple, tuple] = {}                      # record key -> (stable key, evidence list)

    for rkey, obs in record_obs.items():
        rname = record_names.get(rkey, "")
        masked = rname == INDIVIDUAL_NAME
        votes: Counter = Counter()
        ambiguous = 0
        for day, shares in obs.items():
            cands = [k for k in stable_idx.get((day, shares), ())
                     if (nm := normalize_fa(names.get(k))) and rname and nm == rname]
            if len(cands) == 1:
                votes[cands[0]] += 1
            elif len(cands) > 1:
                ambiguous += 1

        # No cross-date fallback: a name + equal share count on a different
        # date is not identity evidence. This is especially unsafe for the
        # generic masked name "شخص حقیقی". A link requires same-date evidence.
        if not votes:
            if ambiguous:
                findings.append(dict(
                    category="possible_duplicate_identity", severity="warning",
                    id_scheme=rkey[0], shareholder_id=rkey[1],
                    description="record id has multiple exact-date stable-id candidates; not linked"))
                rows.append(_row(rkey, rkey, STATUS_AMBIGUOUS, ambiguous,
                                 {"reason": "multiple exact-date candidates"}))
            continue
        if len(votes) > 1:
            findings.append(dict(category="possible_duplicate_identity", severity="warning", id_scheme=rkey[0],
                                 shareholder_id=rkey[1],
                                 description=f"record id matches several stable ids {sorted(votes)}; not linked"))
            rows.append(_row(rkey, rkey, STATUS_AMBIGUOUS, sum(votes.values()), {"candidates": [list(k) for k in votes]}))
            continue
        (skey, n), = votes.items()
        contradictions = [d for d, sh in obs.items() if d in stable_obs[skey] and stable_obs[skey][d] != sh]
        need = max(min_evidence, 2 if masked else 1)
        if contradictions:
            findings.append(dict(category="possible_duplicate_identity", severity="warning", id_scheme=rkey[0],
                                 shareholder_id=rkey[1],
                                 description=f"candidate {skey} contradicts record on {contradictions[:3]}; not linked"))
            continue
        if n < need or ambiguous:
            continue
        proposals[rkey] = (skey, n, sorted(d for d in obs if stable_obs[skey].get(d) == obs[d]))

    # rule 4: two record ids on the same date must not map to the same stable id
    by_stable: dict[tuple, list] = defaultdict(list)
    for rkey, (skey, n, dates) in proposals.items():
        by_stable[skey].append(rkey)
    accepted: dict[tuple, tuple] = {}
    for skey, rkeys in by_stable.items():
        clash = {rk for i, a in enumerate(rkeys) for b in rkeys[i + 1:]
                 if set(record_obs[a]) & set(record_obs[b]) for rk in (a, b)}
        for rk in rkeys:
            if rk in clash:
                findings.append(dict(category="possible_duplicate_identity", severity="warning", id_scheme=rk[0],
                                     shareholder_id=rk[1],
                                     description=f"two record ids observed on the same date both match stable id {skey}; not linked"))
                rows.append(_row(rk, rk, STATUS_AMBIGUOUS, proposals[rk][1], {"clash_with_stable": list(skey)}))
            else:
                accepted[rk] = proposals[rk]
    for rkey, (skey, n, dates) in accepted.items():
        rows.append(_row(rkey, skey, STATUS_INFERRED, n, {"matching_dates": dates[:20], "matches": n,
                                                          "rule": "same date + same shares + same normalised name, unique, no contradiction"}))
    done = {(r["source_scheme"], r["source_id"]) for r in rows}
    for rkey in record_obs:
        if rkey not in done:
            rows.append(_row(rkey, rkey, STATUS_UNLINKED, 0, {"reason": "no stable id matches; holder not in the current list"}))
    # BUG-002A: collapse same-row links to one verified row per source.
    # Only basis "same_source_row" is ever promoted to verified; any other
    # basis is reported and ignored, never promoted.  Conflicting verified
    # links for one source are never resolved by list order: no verified
    # row is emitted for that source, a finding is recorded, and the
    # earlier inferred/unlinked row (if any) is kept, so the conflict stays
    # visible instead of becoming a false verified link.
    verified: dict[tuple, tuple] = {}
    conflicted: set[tuple] = set()
    for l in same_row_links or []:
        src = (l["scheme_a"], l["id_a"])
        tgt = (l["scheme_b"], l["id_b"])
        if l.get("basis") != "same_source_row":
            findings.append(dict(category="unverified_id_link", severity="warning", id_scheme=src[0],
                                 shareholder_id=src[1],
                                 description=f"same-row link for {src[0]}:{src[1]} has basis {l.get('basis')!r}, "
                                             "not 'same_source_row'; not promoted to verified"))
            continue
        if src in verified and verified[src] != tgt:
            conflicted.add(src)
        elif src not in verified:
            verified[src] = tgt
    for src in sorted(conflicted):
        findings.append(dict(category="conflicting_id_link", severity="error", id_scheme=src[0],
                             shareholder_id=src[1],
                             description=f"conflicting same-source-row links for {src[0]}:{src[1]}; "
                                         "no verified link promoted"))
        verified.pop(src, None)
    if verified:
        rows = [r for r in rows if (r["source_scheme"], r["source_id"]) not in verified]
        for src, tgt in verified.items():
            rows.append(_row(src, tgt, STATUS_SAME_ROW, 1, {"basis": "same_source_row"}))
    linked = {(r["source_scheme"], r["source_id"]) for r in rows}
    for skey in stable_obs:
        if skey not in linked:
            rows.append(_row(skey, skey, STATUS_SELF, 0, None))
    return rows, findings


def _row(src: tuple, canon: tuple, status: str, n: int, evidence) -> dict:
    return dict(source_scheme=src[0], source_id=src[1], canonical_scheme=canon[0], canonical_id=canon[1],
                status=status, evidence_count=n, evidence=json.dumps(evidence) if evidence is not None else None)


class Canonicalizer:
    """canonical(scheme, id) -> (scheme, id, status)."""

    def __init__(self, xref_rows: list[dict]):
        self._m = {(r["source_scheme"], r["source_id"]): (r["canonical_scheme"], r["canonical_id"], r["status"])
                   for r in xref_rows}
        # Reverse index: canonical (scheme,id) -> list of source (scheme,id) that map to it.
        # Built once so sources_of() is O(k) instead of O(n) per call.
        self._reverse: dict[tuple[str, int], list[tuple[str, int]]] = defaultdict(list)
        for (s, i), (cs, ci, _) in self._m.items():
            self._reverse[(cs, ci)].append((s, i))

    def canonical(self, scheme: str, sid: int) -> tuple[str, int, str]:
        hop = self._m.get((scheme, sid))
        if hop is None:
            return scheme, sid, STATUS_SELF
        # one extra hop: record id -> stable id -> holder id (same-source-row link)
        nxt = self._m.get((hop[0], hop[1]))
        if nxt and nxt[:2] != hop[:2] and nxt[2] == STATUS_SAME_ROW:
            return nxt[0], nxt[1], hop[2]
        return hop[0], hop[1], hop[2]

    def sources_of(self, scheme: str, sid: int) -> list[tuple[str, int]]:
        related = self._reverse.get((scheme, sid), [])
        return sorted(set(related) | {(scheme, sid)})
