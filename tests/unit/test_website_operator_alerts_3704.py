from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_operator_diagnostics_are_anonymous_by_operator_policy():
    """#3704 reversal pin: operator diagnostics are intentionally public.

    The 2026-12-02 operator ruling makes every hub page except awstats
    anonymously accessible. Keep the routing split and credential stripping
    pinned so this does not regress into either a hidden page or accidental
    upstream credential forwarding.
    """
    nginx = (ROOT / "examples/nginx/nginx-aitbc.conf.example").read_text(encoding="utf-8")

    def block(header: str) -> str:
        return nginx.partition(f"{header} {{")[2].partition("\n    }")[0]

    diagnostics = block("location ~ ^/explorer-api/api/(?:alerts|journal)(?:/|$)")
    operator = block("location = /operator-alerts.html")
    explorer = block("location /explorer-api/")
    for location in (diagnostics, operator):
        assert "auth_basic" not in location
        assert "aitbc-operator-alerts.htpasswd" not in location
    assert 'proxy_set_header Authorization ""' in diagnostics
    assert "Access-Control-Allow-Origin" not in diagnostics
    assert "proxy_pass http://blockchain_explorer/" in explorer
    assert "auth_basic" not in explorer
