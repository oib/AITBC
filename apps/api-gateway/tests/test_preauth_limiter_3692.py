"""#3692 pins: pre-auth limiter bound is real; IPv6 keys collapse to /64.

Pre-fix, once ``_windows`` held more than ``_MAX_KEYS`` entries inside the
current period, ``check()`` rebuilt the whole dict under its lock on every
request (~10ms at 100k keys) and the dict never shrank while the flood
continued. Keys were also full client addresses, so IPv6 source rotation
minted a fresh window per request. The fix prunes at most once per period,
evicts oldest-inserted windows until the bound holds, and keys IPv6
clients by /64.
"""

from types import SimpleNamespace

import api_gateway.main as gateway


def test_saturated_limiter_stays_bounded():
    """Past the cap the dict must shrink to the bound, not rebuild forever."""
    limiter = gateway._PreAuthIpLimiter()
    limiter._MAX_KEYS = 10
    spec = "1000/minute"
    for i in range(50):
        assert limiter.check(f"10.0.{i // 256}.{i % 256}", spec) is True
    assert len(limiter._windows) <= 10
    # and it stays bounded under continued pressure
    for i in range(50, 120):
        limiter.check(f"10.1.{i // 256}.{i % 256}", spec)
    assert len(limiter._windows) <= 10


def test_prune_runs_at_most_once_per_period():
    """Expired entries are swept at most once per period — the expensive
    rebuild cannot run on every request."""
    limiter = gateway._PreAuthIpLimiter()
    limiter._MAX_KEYS = 5
    limiter._windows = {f"k{i}": (0.0, 1) for i in range(8)}  # all expired
    spec = "1/minute"
    limiter.check("newkey", spec)
    first_prune = limiter._last_prune
    assert first_prune > 0
    # second saturated check inside the same period must not re-prune
    limiter.check("newkey2", spec)
    assert limiter._last_prune == first_prune


def test_ipv6_keys_collapse_to_slash64():
    key = gateway._preauth_bucket_key
    assert key("2001:db8:1:2::1") == key("2001:db8:1:2::dead:beef")
    assert key("2001:db8:1:2::1") != key("2001:db8:1:3::1")
    # IPv4-mapped IPv6 shares the IPv4 bucket
    assert key("::ffff:203.0.113.9") == "203.0.113.9"
    # IPv4 and non-IP hosts pass through
    assert key("203.0.113.9") == "203.0.113.9"
    assert key("not-an-ip") == "not-an-ip"


def test_dependency_passes_slash64_key(monkeypatch):
    """The dependency derives the bucket from request.client.host through
    the /64 collapse."""
    seen: list[str] = []
    monkeypatch.setattr(gateway._PREAUTH_LIMITER, "check", lambda k, spec: seen.append(k) or True)
    request = SimpleNamespace(client=SimpleNamespace(host="2001:db8:4:5::99"))
    gateway.pre_auth_ip_limit(request)  # type: ignore[arg-type]
    assert seen == ["2001:db8:4:5::"]
