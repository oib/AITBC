"""#4145 pin: edge proxy examples must pass ``nginx -t`` as shipped.

The three edge proxy examples (hub/shop/customer) had ``listen 443 ssl``
active while every ``ssl_certificate`` line was commented — so they
failed ``nginx -t`` even with ``YOUR_DOMAIN``/``CONTAINER_IP`` filled in,
and the README's only TLS step was ``certbot --nginx``.

The fix ships each 443 server block commented out (disabled) with the
enable order documented: install the :80 file, get a certificate, then
uncomment the block and set the cert paths.

Pins:

- static: no *active* ``listen 443``/``ssl_certificate`` lines remain in
  the shipped files (the disabled block is fully commented);
- real ``nginx -t`` passes on each example as shipped (placeholders
  rendered, :80 moved to a high loopback port because ``nginx -t`` binds
  sockets);
- real ``nginx -t`` also passes on the *enabled* form — block
  uncommented, letsencrypt-managed include/dhparam lines dropped, cert
  paths pointed at a throwaway self-signed cert — proving the documented
  enable path actually works.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
EXAMPLES = REPO / "examples/nginx"
EDGE_FILES = [EXAMPLES / f"nginx-{role}-proxy.conf.example" for role in ("hub", "shop", "customer")]

NGINX = shutil.which("nginx")
OPENSSL = shutil.which("openssl")

needs_nginx = pytest.mark.skipif(NGINX is None, reason="nginx binary not installed")


def _render_shipped(path: Path, workdir: Path) -> Path:
    """Placeholder-filled copy with :80 moved off the privileged port."""
    text = (
        path.read_text()
        .replace("CONTAINER_IP", "127.0.0.1")
        .replace("YOUR_DOMAIN", "edge.example.test")
        .replace("    listen 80;", "    listen 127.0.0.1:18080;")
    )
    out = workdir / f"{path.stem}-{len(list(workdir.iterdir()))}.conf"
    out.write_text(text)
    return out


def _nginx_t(workdir: Path, conf: Path) -> subprocess.CompletedProcess:
    wrapper = workdir / f"wrap-{conf.stem}.conf"
    wrapper.write_text(
        "events {}\nhttp {\n    access_log off;\n"
        # the edge examples reference $connection_upgrade; production gets
        # it from /etc/nginx/conf.d/websocket-upgrade.conf. The *_temp_path
        # directives keep `nginx -t` off the host's /var/lib/nginx dirs —
        # as root it re-owns them to nobody (#4413, #4421).
        '    map $http_upgrade $connection_upgrade { default upgrade; "" close; }\n'
        f"    client_body_temp_path {workdir}/client_body;\n"
        f"    proxy_temp_path {workdir}/proxy;\n"
        f"    fastcgi_temp_path {workdir}/fastcgi;\n"
        f"    uwsgi_temp_path {workdir}/uwsgi;\n"
        f"    scgi_temp_path {workdir}/scgi;\n"
        f"    include {conf};\n}}\n"
    )
    return subprocess.run(
        [
            NGINX,
            "-t",
            "-q",
            "-c",
            str(wrapper),
            "-g",
            f"pid {workdir}/nginx.pid; error_log {workdir}/error.log;",
        ],
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("path", EDGE_FILES, ids=lambda p: p.name)
def test_no_active_tls_directives_as_shipped(path):
    for line in path.read_text().splitlines():
        assert not re.match(r"^\s*(listen 443|ssl_certificate)", line), (
            f"{path.name}: active TLS directive as shipped: {line.strip()}"
        )
    assert "DISABLED until a certificate exists" in path.read_text()


@needs_nginx
@pytest.mark.parametrize("path", EDGE_FILES, ids=lambda p: p.name)
def test_nginx_t_passes_as_shipped(path, tmp_path):
    conf = _render_shipped(path, tmp_path)
    res = _nginx_t(tmp_path, conf)
    assert res.returncode == 0, res.stderr + res.stdout


def _render_enabled(path: Path, workdir: Path, cert: Path, key: Path) -> Path:
    """Uncomment the disabled 443 block and point it at a dummy cert."""
    text = path.read_text()
    start = text.index("# server {")
    end = text.index("# HTTP → HTTPS redirect")
    block_lines = text[start:end].splitlines()
    enabled = []
    for line in block_lines:
        if line.startswith("# "):
            line = line[2:]
        elif line == "#":
            line = ""
        if "include /etc/letsencrypt/options-ssl" in line or "ssl_dhparam" in line:
            continue  # letsencrypt-managed extras — not part of the example's contract
        enabled.append(line)
    block = "\n".join(enabled)
    block = (
        block.replace("CONTAINER_IP", "127.0.0.1")
        .replace("YOUR_DOMAIN", "edge.example.test")
        .replace("listen 443 ssl;", "listen 127.0.0.1:1443 ssl;")
        .replace("/etc/letsencrypt/live/edge.example.test/fullchain.pem", str(cert))
        .replace("/etc/letsencrypt/live/edge.example.test/privkey.pem", str(key))
    )
    rest = (
        (text[:start] + block + "\n\n" + text[end:])
        .replace("CONTAINER_IP", "127.0.0.1")
        .replace("YOUR_DOMAIN", "edge.example.test")
    )
    rest = rest.replace("    listen 80;", "    listen 127.0.0.1:18081;")
    out = workdir / f"{path.stem}-enabled.conf"
    out.write_text(rest)
    return out


@needs_nginx
@pytest.mark.skipif(OPENSSL is None, reason="openssl binary not installed")
@pytest.mark.parametrize("path", EDGE_FILES, ids=lambda p: p.name)
def test_nginx_t_passes_with_dummy_cert(path, tmp_path):
    cert = tmp_path / "fullchain.pem"
    key = tmp_path / "privkey.pem"
    subprocess.run(
        [
            OPENSSL,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=edge.example.test",
        ],
        check=True,
        capture_output=True,
    )
    conf = _render_enabled(path, tmp_path, cert, key)
    res = _nginx_t(tmp_path, conf)
    assert res.returncode == 0, res.stderr + res.stdout
