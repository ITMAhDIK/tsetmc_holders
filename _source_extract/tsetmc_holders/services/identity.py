"""Shareholder identity = (id_scheme, id).  The NAME is never used to identify anyone.

TSETMC exposes two different numeric ids on shareholder rows:

* ``shareHolderID``       -> scheme ``holder_id``
* ``shareHolderShareID``  -> scheme ``share_id``  (the key the history/other-holdings
                             endpoints are called with; a third-party test notes it
                             "may change from time to time")

Both are stored verbatim and kept apart.  They are linked only when the SOURCE puts
both in the same row (basis ``same_source_row``).  Anything else that merely *looks*
like the same holder is written to ``identity_link_candidates`` as ``unconfirmed``.
"""
from __future__ import annotations

from dataclasses import dataclass

from database.repository import Repository
from providers.tsetmc.models import HolderRow
from utils.logging_setup import get_logger

SCHEME_HOLDER = "holder_id"
SCHEME_SHARE = "share_id"
SCHEME_ONDATE = "ondate_share_id"   # shareHolderShareID as returned by Shareholder/{insCode}/{dEven} (record-level)


@dataclass(frozen=True, order=True)
class HolderKey:
    scheme: str
    id: int

    def ref(self) -> str:
        return f"{self.scheme}:{self.id}"


def key_from_row(row: HolderRow, share_scheme: str = SCHEME_SHARE) -> HolderKey | None:
    """Pick the real source id.  Never derived from the name.  ``share_scheme`` says which meaning
    ``shareHolderShareID`` has in the endpoint the row came from (see services/xref.py).

    ``share_id`` is checked first because it is the key accepted by ``GetShareHolderHistory``;
    ``holder_id`` is only used as a fallback when ``share_id`` is absent.
    """
    if row.share_id > 0:
        return HolderKey(share_scheme, row.share_id)
    if row.holder_id > 0:
        return HolderKey(SCHEME_HOLDER, row.holder_id)
    return None


class IdentityService:
    def __init__(self, repo: Repository, ins_code: str, symbol: str):
        self.repo, self.ins_code, self.symbol = repo, ins_code, symbol
        self.log = get_logger()
        self._link: dict[HolderKey, HolderKey] = {}   # share_id key -> holder_id key
        for l in repo.get_links(ins_code):
            self._link[HolderKey(l["scheme_a"], l["id_a"])] = HolderKey(l["scheme_b"], l["id_b"])

    def register(self, row: HolderRow, seen_date: str | None, share_scheme: str = SCHEME_SHARE) -> HolderKey | None:
        key = key_from_row(row, share_scheme)
        if key is None:
            self.repo.add_issue(ins_code=self.ins_code, symbol=self.symbol, date=seen_date, severity="error",
                                code="missing_shareholder_id",
                                message=f"row has neither shareHolderID nor shareHolderShareID (name={row.name!r}); not stored",
                                raw=row.raw)
            return None
        if row.holder_id > 0 and row.share_id > 0:
            a, b = HolderKey(share_scheme, row.share_id), HolderKey(SCHEME_HOLDER, row.holder_id)
            if a in self._link and self._link[a] != b:
                self.repo.add_issue(ins_code=self.ins_code, symbol=self.symbol, date=seen_date, severity="error",
                                    code="conflicting_id_link",
                                    message=f"{a.ref()} already linked to {self._link[a].ref()}, row says {b.ref()}",
                                    raw=row.raw)
            else:
                self._link[a] = b
                self.repo.add_link(self.ins_code, (a.scheme, a.id), (b.scheme, b.id), "same_source_row")
        _, changed_from = self.repo.upsert_shareholder(key.scheme, key.id, row.name, seen_date)
        if changed_from:
            self.repo.add_issue(ins_code=self.ins_code, symbol=self.symbol, scheme=key.scheme, sid=key.id,
                                date=seen_date, severity="info", code="shareholder_name_changed",
                                message=f"name (normalised) changed from {changed_from!r} to {row.name!r}; identity unaffected")
        return key

    def register_key(self, key: HolderKey, name: str | None = None, seen_date: str | None = None) -> None:
        self.repo.upsert_shareholder(key.scheme, key.id, name, seen_date)

    def canonical(self, key: HolderKey) -> HolderKey:
        return self._link.get(key, key)

    def share_ids_for(self, key: HolderKey) -> list[int]:
        """share_id values (history endpoint keys) known for a canonical holder."""
        out = [k.id for k, v in self._link.items() if v == key and k.scheme == SCHEME_SHARE]
        if key.scheme == SCHEME_SHARE:
            out.append(key.id)
        return sorted(set(out))
