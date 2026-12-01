"""Nginx example pins for the Hermes body-cap hardening (#3780)."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_nginx_example_caps_hermes_body_and_rate_limits():
    conf = (ROOT / "examples/nginx/nginx-aitbc.conf.example").read_text()
    start = conf.index("location /hermes/")
    block = conf[start : conf.index("\n    }", start)]
    assert "client_max_body_size 768k" in block
    assert "limit_req zone=aitbc_edge" in block
    assert "limit_req_status 429" in block


def test_edge_proxy_example_caps_hermes_body():
    conf = (ROOT / "examples/nginx/nginx-shop-proxy.conf.example").read_text()
    start = conf.index("location /hermes/")
    block = conf[start : conf.index("\n    }", start)]
    assert "client_max_body_size 768k" in block
