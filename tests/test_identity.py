from decimal import Decimal

from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.models import HolderRow
from services.history import Observation
from services.identity import SCHEME_HOLDER, SCHEME_SHARE, HolderKey, IdentityService, key_from_row
from services.reconciliation import find_link_candidates
import datetime as dt


def row(hid=0, sid=0, name="x"):
    return HolderRow(hid, sid, name, "IRO1", None, Decimal(10), None, None, None, {"shareHolderName": name})


def fresh():
    repo = Repository(connect(":memory:"))
    return repo, IdentityService(repo, "1", "SYM")


def test_id_is_copied_from_source_never_from_name():
    assert key_from_row(row(27549509, 0)) == HolderKey(SCHEME_HOLDER, 27549509)
    assert key_from_row(row(0, 18259690)) == HolderKey(SCHEME_SHARE, 18259690)
    assert key_from_row(row(27549509, 555001)) == HolderKey(SCHEME_SHARE, 555001)   # both -> share_id wins (history endpoint key)
    assert key_from_row(row(0, 0, "بانک صادرات ایران")) is None                          # no id => no identity


def test_missing_id_is_quarantined_and_logged():
    repo, idt = fresh()
    assert idt.register(row(0, 0, "بانک"), "2020-01-01") is None
    issues = repo.get_issues("1")
    assert issues and issues[0]["code"] == "missing_shareholder_id"
    assert repo.conn.execute("SELECT COUNT(*) FROM shareholders").fetchone()[0] == 0


def test_name_variants_resolve_to_one_identity():
    repo, idt = fresh()
    k1 = idt.register(row(27549509, 0, "بانك صادرات ايران"), "2020-01-01")
    k2 = idt.register(row(27549509, 0, "بانک صادرات ایران"), "2020-02-01")
    k3 = idt.register(row(27549509, 0, "بانک صادرات"), "2020-03-01")
    assert k1 == k2 == k3
    assert repo.conn.execute("SELECT COUNT(*) FROM shareholders").fetchone()[0] == 1
    names = repo.get_shareholder_names(SCHEME_HOLDER, 27549509)
    assert len(names) == 3
    sh = repo.get_shareholder(SCHEME_HOLDER, 27549509)
    assert sh["name"] == "بانک صادرات" and sh["first_seen_date"] == "2020-01-01" and sh["last_seen_date"] == "2020-03-01"
    assert any(i["code"] == "shareholder_name_changed" for i in repo.get_issues("1"))


def test_same_name_different_ids_stay_separate():
    repo, idt = fresh()
    a = idt.register(row(62457, 0, "شخص حقيقي"), "2020-01-01")
    b = idt.register(row(62458, 0, "شخص حقيقي"), "2020-01-01")
    assert a != b
    assert repo.conn.execute("SELECT COUNT(*) FROM shareholders").fetchone()[0] == 2
    assert repo.get_shareholder(SCHEME_HOLDER, 62457)["shareholder_type"] == "individual"


def test_same_numeric_value_in_two_schemes_is_not_collapsed():
    repo, idt = fresh()
    idt.register(row(555, 0, "الف"), None)
    idt.register(row(0, 555, "الف"), None)
    assert repo.conn.execute("SELECT COUNT(*) FROM shareholders").fetchone()[0] == 2


def test_key_from_row_prefers_share_id_when_both_present():
    """share_id is the history-endpoint key; prefer it over holder_id when both appear."""
    assert key_from_row(row(27549509, 555001)) == HolderKey(SCHEME_SHARE, 555001)


def test_share_ids_for_share_key_returns_self_without_link():
    """A SCHEME_SHARE key needs no link to resolve its own history id."""
    repo, idt = fresh()
    # Only share_id present -> key is SCHEME_SHARE, share_ids_for returns it directly
    key = idt.register(row(0, 555001, "بانک"), "2020-01-01")
    assert key == HolderKey(SCHEME_SHARE, 555001)
    assert idt.share_ids_for(key) == [555001]


def test_share_ids_for_holder_key_returns_linked_share_id():
    """When both IDs appear in the same row, a link lets share_ids_for resolve share_id from holder_id."""
    repo, idt = fresh()
    idt.register(row(27549509, 555001, "بانک"), None)
    key = HolderKey(SCHEME_HOLDER, 27549509)
    assert idt.share_ids_for(key) == [555001]


def test_share_ids_for_holder_key_without_link_returns_empty():
    """Holder key with no link to any share_id returns empty -> history cannot be fetched."""
    repo, idt = fresh()
    idt.register(row(27549509, 0, "بانک"), None)   # holder_id only, no share_id
    key = HolderKey(SCHEME_HOLDER, 27549509)
    assert idt.share_ids_for(key) == []


def test_link_only_when_source_row_has_both_ids():
    repo, idt = fresh()
    idt.register(row(27549509, 555001, "بانک"), None)
    assert idt.canonical(HolderKey(SCHEME_SHARE, 555001)) == HolderKey(SCHEME_HOLDER, 27549509)
    assert idt.share_ids_for(HolderKey(SCHEME_HOLDER, 27549509)) == [555001]
    assert repo.get_links("1")[0]["basis"] == "same_source_row"
    idt.register(row(11111, 555001, "بانک"), None)           # contradicts the link
    assert any(i["code"] == "conflicting_id_link" for i in repo.get_issues("1"))
    assert idt.canonical(HolderKey(SCHEME_SHARE, 555001)) == HolderKey(SCHEME_HOLDER, 27549509)


def test_suspected_duplicates_are_only_candidates_never_merged():
    a, b = HolderKey(SCHEME_HOLDER, 1), HolderKey(SCHEME_SHARE, 2)
    series = {a: {"2020-01-01": 10, "2020-01-02": 10}, b: {"2020-01-01": 10, "2020-01-02": 10}}
    names = {a: "شرکت الف", b: "شرکت الف"}
    cands = find_link_candidates(series, names)
    assert len(cands) == 1 and cands[0][2].startswith("same normalised name")
    # masked natural persons carry no information -> never a candidate
    names2 = {a: "شخص حقیقی", b: "شخص حقیقی"}
    assert find_link_candidates(series, names2) == []
