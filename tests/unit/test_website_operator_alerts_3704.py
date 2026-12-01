from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_operator_diagnostics_are_gated_but_public_status_is_not():
    nginx = (ROOT / "examples/nginx/nginx-aitbc.conf.example").read_text(encoding="utf-8")

    def block(header: str) -> str:
        return nginx.partition(f"{header} {{")[2].partition("\n    }")[0]

    diagnostics = block("location ~ ^/explorer-api/api/(?:alerts|journal)(?:/|$)")
    operator = block("location = /operator-alerts.html")
    explorer = block("location /explorer-api/")
    for location in (diagnostics, operator):
        assert 'auth_basic "AITBC Operator Diagnostics"' in location
        assert "auth_basic_user_file /etc/nginx/aitbc-operator-alerts.htpasswd" in location
    assert 'proxy_set_header Authorization ""' in diagnostics
    assert "Access-Control-Allow-Origin" not in diagnostics
    assert "proxy_pass http://blockchain_explorer/" in explorer
    assert "auth_basic" not in explorer
