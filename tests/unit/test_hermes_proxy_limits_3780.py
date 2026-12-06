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
    # #4145 ships the whole 443 server block commented until certbot runs, so
    # the block's closing brace is "#     }" and a "\n    }" cut finds nothing.
    # Cut at the next location block instead, then read through the "# "
    # prefix: the pin covers the config the operator gets when they uncomment.
    end = conf.index("location ", start + len("location /hermes/"))
    block = "\n".join(line[1:].lstrip() if line.lstrip().startswith("#") else line for line in conf[start:end].splitlines())
    assert "location /hermes/ {" in block
    assert "client_max_body_size 768k" in block
