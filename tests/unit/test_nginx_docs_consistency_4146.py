"""#4146 pin: nginx examples docs must describe what the scripts do.

Three drifted claims:

- README said ``setup.sh``/``update.sh`` pick the proxy example
  automatically from ``FRONTEND_NGINX_MODE`` in ``aitbc-frontend.env`` —
  neither the variable nor the file exists. Reality: ``setup.sh`` prints
  a hint at the end of a run, choosing the example via ``get_node_role``
  (``BLOCKCHAIN_MODE``/``MARKET_ROLE``/``HARDWARE_PROFILE``);
  ``update.sh`` only points at the directory.
- README prescribed ``real_ip_header X-Forwarded-For`` while the shipped
  vhost uses ``X-Real-IP``.
- ``setup.sh``'s container-config hint told operators to replace
  ``YOUR_DOMAIN``/``CONTAINER_GATEWAY_IP`` — placeholders the container
  vhost does not have (its real knob is ``set_real_ip_from``).

These tests tie the docs to the shipped files so the claims cannot
drift again.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
README = REPO / "examples/nginx/README.md"
VHOST = REPO / "examples/nginx/nginx-aitbc.conf.example"
SETUP_SH = REPO / "scripts/deployment/setup.sh"
UPDATE_SH = REPO / "scripts/deployment/update.sh"


def test_readme_does_not_claim_frontend_nginx_mode_selection():
    text = README.read_text()
    assert "FRONTEND_NGINX_MODE" not in text
    assert "aitbc-frontend.env" not in text
    # and it now describes the real mechanism
    assert "get_node_role" in text or "BLOCKCHAIN_MODE" in text


def test_readme_real_ip_header_matches_the_shipped_vhost():
    vhost_header = re.search(r"real_ip_header\s+(\S+);", VHOST.read_text())
    assert vhost_header, "vhost has no real_ip_header directive"
    # README wraps lines — collapse whitespace before matching
    readme = re.sub(r"\s+", " ", README.read_text())
    assert f"real_ip_header {vhost_header.group(1)}" in readme
    # the wrong header must not be prescribed for the container side
    wrong = "X-Forwarded-For" if vhost_header.group(1) == "X-Real-IP" else "X-Real-IP"
    assert f"real_ip_header {wrong}" not in readme


def test_setup_hint_names_placeholders_the_container_vhost_has():
    setup = SETUP_SH.read_text()
    # the container-config hint must not name placeholders absent from
    # the vhost
    assert "CONTAINER_GATEWAY_IP" not in setup
    hint_region = setup[setup.index("Container config") : setup.index("Host reverse proxy")]
    for placeholder in ("YOUR_DOMAIN", "CONTAINER_IP", "CONTAINER_GATEWAY_IP"):
        assert placeholder not in hint_region, (
            f"container-config hint names {placeholder}, which nginx-aitbc.conf.example does not contain"
        )


def test_setup_hint_still_names_real_host_proxy_placeholders():
    setup = SETUP_SH.read_text()
    host_region = setup[setup.index("Host reverse proxy") :]
    assert "YOUR_DOMAIN" in host_region and "CONTAINER_IP" in host_region


def test_get_node_role_drives_the_hint_choice():
    setup = SETUP_SH.read_text()
    assert 'case "$_role" in' in setup
    for conf in ("nginx-hub-proxy", "nginx-shop-proxy", "nginx-customer-proxy"):
        assert conf in setup
