import pytest

from epo_ops_mcp.cache import TTLCache
from epo_ops_mcp.cursor import CursorCodec, CursorError, _b64e

STATE = {"ci": 1, "win": [["2026-10-01", "2026-10-15"]], "names": ["陕西科技大学"]}


def test_roundtrip_with_cjk():
    codec = CursorCodec("s3cret-value")
    token = codec.encode(STATE)
    assert token.isascii()
    assert codec.decode(token) == {**STATE, "v": 1}


def test_tampered_body_rejected():
    codec = CursorCodec("s3cret-value")
    body, sig = codec.encode(STATE).split(".")
    forged = codec.encode({**STATE, "ci": 9}).split(".")[0]
    with pytest.raises(CursorError, match="signature"):
        codec.decode(f"{forged}.{sig}")
    with pytest.raises(CursorError, match="signature"):
        codec.decode(f"{body}.{sig[:-2]}AA")


def test_other_secret_rejected():
    token = CursorCodec("secret-one").encode(STATE)
    with pytest.raises(CursorError):
        CursorCodec("secret-two").decode(token)


@pytest.mark.parametrize("bad", ["", "abc", "a.b.c", "é.x", "x" * 70_000])
def test_malformed_rejected(bad):
    with pytest.raises(CursorError):
        CursorCodec("k").decode(bad)


def test_signed_garbage_and_old_version_rejected():
    codec = CursorCodec("k")
    body = _b64e(b"not zlib")
    with pytest.raises(CursorError, match="malformed"):
        codec.decode(f"{body}.{codec._sign(body)}")
    import json
    import zlib

    body = _b64e(zlib.compress(json.dumps({"v": 0}).encode()))
    with pytest.raises(CursorError, match="version"):
        codec.decode(f"{body}.{codec._sign(body)}")


def test_ephemeral_secret_when_unset():
    a, b = CursorCodec(None), CursorCodec("")
    assert a.ephemeral and b.ephemeral
    with pytest.raises(CursorError):
        b.decode(a.encode(STATE))


def test_cache_ttl_and_lru(clock):
    cache = TTLCache(maxsize=2, ttl_s=10, clock=clock)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == 1  # a is now most recent
    cache.set("c", 3)  # evicts b
    assert cache.get("b") is None
    assert len(cache) == 2
    clock.advance(10)
    assert cache.get("a") is None
    assert len(cache) == 0
    assert cache.stats()["hits"] == 1


def test_cache_disabled(clock):
    cache = TTLCache(maxsize=0, ttl_s=10, clock=clock)
    cache.set("a", 1)
    assert cache.get("a") is None
