"""#4144 pin: the container vhost example must pass a real ``nginx -t``.

``examples/nginx/nginx-aitbc.conf.example`` is an http-context fragment
that references eight names it cannot define itself: seven ``limit_req``
zones plus the ``exchange_api_cache`` ``proxy_cache_path``. They used to
exist only as comments at the file's tail, so the repo's own
``install-nginx-node.sh`` exited 1 on the example it ships.

The fix ships the http-context directives as real files under
``examples/nginx/conf.d/`` and has the installer place them into
``/etc/nginx/conf.d`` before testing/installing the site.

Pins:

- every zone/cache name the vhost references is defined by a shipped
  snippet (static — always runs);
- the installer copies the snippets into ``NGINX_CONF_D`` before the
  site (scratch tree, stub nginx — always runs);
- a real ``nginx -t`` over the vhost plus the snippets passes, and fails
  without them (skipped where nginx is absent; the snippet's
  ``proxy_cache_path`` is rendered into the scratch dir, so ``nginx -t``
  never touches ``/var/cache/nginx`` — #4242).
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
VHOST = REPO / "examples/nginx/nginx-aitbc.conf.example"
SNIPPETS = REPO / "examples/nginx/conf.d"
INSTALLER = REPO / "scripts/setup/install-nginx-node.sh"

_ZONE_RE = re.compile(r"zone=([A-Za-z0-9_]+)")
_CACHE_RE = re.compile(r"(?<![A-Za-z_])proxy_cache\s+([A-Za-z0-9_]+)")


def _referenced_names() -> set[str]:
    text = VHOST.read_text()
    names = set(_ZONE_RE.findall(text))
    names |= set(_CACHE_RE.findall(text))
    # aitbc_csp_reports is defined inside the vhost itself; "off" is not a
    # cache name.
    names -= {"aitbc_csp_reports", "off"}
    return names


def _defined_names() -> set[str]:
    defined = set()
    for f in SNIPPETS.glob("*.conf"):
        text = f.read_text()
        defined |= set(_ZONE_RE.findall(text))
        defined |= set(re.findall(r"keys_zone=([A-Za-z0-9_]+)", text))
    return defined


def test_every_referenced_zone_is_defined_by_a_shipped_snippet():
    missing = _referenced_names() - _defined_names()
    assert not missing, f"vhost references zones with no conf.d definition: {sorted(missing)}"


def test_installer_places_snippets_before_the_site(tmp_path):
    # The scratch root must not contain an `/etc/` path component: the
    # installer's `*/etc/*` rule then picks `sudo -n` and the test only
    # passes as root (#4240). `sysroot` keeps the nginx/ layout without
    # tripping it.
    sysroot = tmp_path / "sysroot"
    (sysroot / "nginx/sites-available").mkdir(parents=True)
    (sysroot / "nginx/sites-enabled").mkdir(parents=True)
    conf_d = sysroot / "nginx/conf.d"
    conf_d.mkdir(parents=True)

    # #4241: the stub is not `exit 0` — on `-t` it verifies every shipped
    # snippet already sits in NGINX_CONF_D, so an installer that tests
    # before installing the http-context files (the original #4144
    # failure) goes red here instead of passing vacuously.
    stub = tmp_path / "nginx"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'for a in "$@"; do [ "$a" = "-t" ] && t=1; done\n'
        '[ -z "${t:-}" ] && exit 0\n'
        'for f in "$NGINX_SNIPPETS_SRC"/*.conf; do\n'
        '    n="$(basename "$f")"\n'
        '    [ -f "$NGINX_CONF_D/$n" ] || { echo "stub nginx -t: $n not yet in NGINX_CONF_D" >&2; exit 1; }\n'
        "done\n"
        "exit 0\n"
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)

    env = dict(os.environ)
    env.update(
        {
            "NGINX_SITES_AVAILABLE": str(sysroot / "nginx/sites-available/aitbc"),
            "NGINX_SITES_ENABLED": str(sysroot / "nginx/sites-enabled/aitbc"),
            "NGINX_OVERRIDE": str(conf_d / "aitbc-hostname.conf"),
            "NGINX_CONF_D": str(conf_d),
            "NGINX_SNIPPETS_SRC": str(SNIPPETS),
            "NGINX_BIN": str(stub),
            "NGINX_RELOAD": "0",
        }
    )
    res = subprocess.run(["bash", str(INSTALLER)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr + res.stdout

    installed = {p.name for p in conf_d.glob("aitbc-*.conf")}
    shipped = {p.name for p in SNIPPETS.glob("*.conf")}
    assert shipped <= installed, f"snippets not installed: {sorted(shipped - installed)}"


def _nginx_t(workdir: Path, include_snippets: bool) -> subprocess.CompletedProcess:
    # nginx -t binds the listen sockets, so the shipped :80 lines are
    # rendered onto a high loopback port in a scratch copy — every zone,
    # cache and location reference stays byte-identical. The snippet's
    # proxy_cache_path gets the same treatment: /var/cache/nginx is
    # rendered into the scratch dir so `nginx -t` never touches the host
    # (#4242).
    vhost = workdir / "vhost.conf"
    vhost.write_text(
        VHOST.read_text().replace("    listen 80;", "    listen 127.0.0.1:18080;").replace("    listen [::]:80;", "")
    )
    includes = ""
    if include_snippets:
        snippets = workdir / "snippets"
        snippets.mkdir()
        # nginx creates the proxy_cache_path leaf but not its parents.
        (workdir / "cache").mkdir()
        for src in SNIPPETS.glob("*.conf"):
            (snippets / src.name).write_text(src.read_text().replace("/var/cache/nginx", str(workdir / "cache")))
        includes = f"    include {snippets}/*.conf;\n"
    # #4421: the *_temp_path directives keep `nginx -t` off the host's
    # /var/lib/nginx temp dirs — as root it re-owns them to nobody (#4413).
    temp_paths = "".join(
        f"    {name}_temp_path {workdir}/{name};\n" for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
    )
    wrapper = workdir / "wrap.conf"
    wrapper.write_text(f"events {{}}\nhttp {{\n    access_log off;\n{temp_paths}{includes}    include {vhost};\n}}\n")
    return subprocess.run(
        [
            "nginx",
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


def test_real_nginx_t_passes_with_snippets(tmp_path):
    nginx = shutil.which("nginx")
    if nginx is None:
        import pytest

        pytest.skip("nginx binary not installed")

    ok = _nginx_t(tmp_path, include_snippets=True)
    assert ok.returncode == 0, ok.stderr + ok.stdout

    # Negative control: without the snippets the same vhost must fail —
    # proves the pass above is not vacuous.
    bad = _nginx_t(tmp_path, include_snippets=False)
    assert bad.returncode != 0
