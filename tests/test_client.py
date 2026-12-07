import httpx
import pytest

from config import Config
from database.repository import Repository
from database.sqlite import connect
from providers.tsetmc.client import TsetmcClient
from providers.tsetmc.models import HttpError


def make(handler, tmp_path, **cfgkw):
    cfg = Config(min_interval_s=0.0, max_retries=3, backoff_base_s=0.5, **cfgkw)
    repo = Repository(connect(tmp_path / "c.sqlite"))
    sleeps = []
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(handler), sleep=sleeps.append, rng=lambda: 1.0)
    return client, repo, sleeps


def test_retry_with_exponential_backoff_then_success(tmp_path):
    seq = iter([503, 429, 200])

    def h(req):
        s = next(seq)
        return httpx.Response(s, text='{"a":1}', headers={"Retry-After": "0"})

    client, repo, sleeps = make(h, tmp_path)
    r = client.get("https://x/api/a", endpoint="t")
    assert r.found and r.retries == 2 and client.network_requests == 3
    assert [round(s, 2) for s in sleeps if s > 0] == [0.5, 1.0]        # 0.5*2^0, 0.5*2^1
    log = repo.conn.execute("SELECT outcome, retry_count FROM fetch_log").fetchall()
    assert (log[0]["outcome"], log[0]["retry_count"]) == ("ok", 2)


def test_gives_up_and_logs_error(tmp_path):
    client, repo, _ = make(lambda req: httpx.Response(500, text="x"), tmp_path)
    with pytest.raises(HttpError):
        client.get("https://x/api/a", endpoint="t", ins_code="1")
    row = repo.conn.execute("SELECT outcome, retry_count, error FROM fetch_log").fetchone()
    assert row["outcome"] == "error" and row["retry_count"] == 3
    assert client.network_requests == 4


def test_404_is_not_retried_and_returns_not_found(tmp_path):
    client, repo, _ = make(lambda req: httpx.Response(404), tmp_path)
    r = client.get("https://x/api/a", endpoint="t")
    assert not r.found and client.network_requests == 1


def test_other_4xx_not_retried(tmp_path):
    client, _, _ = make(lambda req: httpx.Response(400, text="bad"), tmp_path)
    with pytest.raises(HttpError):
        client.get("https://x/api/a", endpoint="t")
    assert client.network_requests == 1


def test_html_block_page_is_retried_as_invalid_json(tmp_path):
    seq = iter(["<html>blocked</html>", '{"ok":true}'])
    client, _, _ = make(lambda req: httpx.Response(200, text=next(seq)), tmp_path)
    assert client.get("https://x/api/a", endpoint="t").body == '{"ok":true}'


def test_cache_hit_sends_no_request_and_force_refresh_bypasses(tmp_path):
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(200, text='{"n":%d}' % len(calls))

    client, repo, _ = make(h, tmp_path)
    assert client.get("https://x/api/a", endpoint="t", cache="forever").from_cache is False
    second = client.get("https://x/api/a", endpoint="t", cache="forever")
    assert second.from_cache and len(calls) == 1
    client.cfg.force_refresh = True
    third = client.get("https://x/api/a", endpoint="t", cache="forever")
    assert not third.from_cache and len(calls) == 2 and third.body == '{"n":2}'


def test_cache_none_never_stores(tmp_path):
    client, repo, _ = make(lambda req: httpx.Response(200, text="{}"), tmp_path)
    client.get("https://x/api/a", endpoint="t", cache="none")
    assert repo.cache_get("https://x/api/a") is None


def test_throttle_spaces_requests(tmp_path):
    clock = [0.0]
    sleeps = []
    cfg = Config(min_interval_s=1.0, max_retries=0)
    repo = Repository(connect(tmp_path / "c.sqlite"))
    client = TsetmcClient(cfg, repo, transport=httpx.MockTransport(lambda r: httpx.Response(200, text="{}")),
                          sleep=lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)),
                          monotonic=lambda: clock[0], rng=lambda: 0.5)
    client.get("https://x/api/1", endpoint="t", cache="none")
    client.get("https://x/api/2", endpoint="t", cache="none")
    assert sleeps and abs(sum(sleeps) - 1.0) < 1e-9


def test_full_url_is_cache_identity_for_adjacent_pagination_pages(tmp_path):
    calls = []

    def handler(req):
        calls.append(str(req.url))
        page = req.url.params["PageNumber"]
        return httpx.Response(200, text='{"page":%s}' % page)

    client, repo, _ = make(handler, tmp_path)
    try:
        page1 = "https://search.codal.ir/api/search/v2/q?Symbol=TEST&PageNumber=1"
        page2 = "https://search.codal.ir/api/search/v2/q?Symbol=TEST&PageNumber=2"
        first_page1 = client.get(page1, endpoint="codal", cache="ttl")
        first_page2 = client.get(page2, endpoint="codal", cache="ttl")
        cached_page1 = client.get(page1, endpoint="codal", cache="ttl")
        assert first_page1.body == '{"page":1}'
        assert first_page2.body == '{"page":2}'
        assert cached_page1.from_cache is True
        assert cached_page1.body == '{"page":1}'
        assert calls == [page1, page2]
        assert repo.cache_get(page1)[1] != repo.cache_get(page2)[1]
    finally:
        client.close()


def test_http_ttl_expiration_refetches_cached_page(tmp_path):
    import datetime as dt

    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(200, text='{"attempt":%d}' % len(calls))

    client, repo, _ = make(handler, tmp_path, cache_ttl_s=1)
    url = "https://search.codal.ir/api/search/v2/q?Symbol=TEST&PageNumber=2"
    try:
        first = client.get(url, endpoint="codal", cache="ttl")
        assert first.from_cache is False
        # Move only the cache timestamp beyond the configured TTL.
        expired = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        repo.conn.execute("UPDATE http_cache SET fetched_at=? WHERE url=?", (expired, url))
        repo.conn.commit()
        second = client.get(url, endpoint="codal", cache="ttl")
        assert second.from_cache is False
        assert second.body == '{"attempt":2}'
        assert len(calls) == 2
    finally:
        client.close()
