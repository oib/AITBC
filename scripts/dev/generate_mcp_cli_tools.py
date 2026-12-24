#!/usr/bin/env python3
"""Generate typed MCP tools from the aitbc CLI command tree.

The script walks all Click commands, extracts options and positional arguments,
classifies commands as read-only or safeguarded, and writes a Python module with
one ``@mcp.tool`` wrapper per command.  Read-only tools call
``_aitbc_cli_read_tool`` directly; safeguarded tools add ``dry_run`` and
``confirm`` guards.

Usage:

    python scripts/dev/generate_mcp_cli_tools.py --output mcp-server/aitbc_mcp_cli_tools_generated.py

Modes:
    safe          Read-only commands only (default).
    safeguarded   Read-only + mutating commands with dry_run/confirm guards.
    all           Every command except an explicit skip list.

"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_ROOT = REPO_ROOT / "cli"
MCP_ROOT = REPO_ROOT / "mcp-server"

# Repo root, cli/, and every packages/py/*/src must win over the venv's .pth
# entries: on a linked worktree those point at the primary checkout
# (/opt/aitbc), so ``aitbc``, ``aitbc_cli`` and the ``aitbc_*`` distributions
# would otherwise resolve to stale code (#2648; same dance as
# scripts/docs/gen_cli_command_docs.py).
_path_roots = [CLI_ROOT, REPO_ROOT, *sorted((REPO_ROOT / "packages" / "py").glob("*/src"))]
for _p in _path_roots:
    _s = str(_p)
    if _s in sys.path:
        sys.path.remove(_s)
    sys.path.insert(0, _s)

import click

from aitbc_cli.core.main import cli
from aitbc_cli.utils.help_quality import walk_commands


# Tokens that, when present anywhere in a command path, mark the command as
# potentially mutating.  A command is only classified as "read-only" when no
# token appears in this set and its leaf token is in SAFE_LEAF_TOKENS.
DESTRUCTIVE_TOKENS = {
    "submit",
    "cancel",
    "refund",
    "accept",
    "create",
    "delete",
    "send",
    "spend",
    "stake",
    "unstake",
    "fund",
    "import-wallet",
    "restore",
    "backup",
    "propose",
    "vote",
    "execute",
    "start",
    "stop",
    "restart",
    "offer",
    "process",
    "run",
    "transcribe",
    "buy",
    "sell",
    "trade",
    "order",
    "deposit",
    "withdraw",
    "deploy",
    "update",
    "multisig-propose",
    "multisig-sign",
    "liquidity-stake",
    "liquidity-unstake",
    "rate",
    "publish",
    "register",
    "unregister",
    "bind",
    "escrow",
    "appeal",
    "lock",
    "release",
    "slash",
    "top-up",
    "batch",
    "login",
    "logout",
    "mint-ait",
    "withdraw-eth",
    "sync-ratings",
    "offer-disable",
    "set",
    "edit",
    "reset",
    "unset",
    "import-config",
    "export",
    "switch",
    "remove",
    "deregister",
    "claim",
    "redeem",
    "burn",
    "mint",
    "run-script",
    "force-sync",
    "sync",
    "add",
    "migrate",
    "destroy",
    "host",
    "pin",
    "unpin",
    "upload",
    "download",
    "add-peer",
    "remove-peer",
    "reboot",
    "shutdown",
    "clear-cache",
    "purge",
    "replace",
}

# Leaf tokens that are considered safe *when none of the path tokens are
# destructive*.  This is conservative: a leaf token alone does not make a
# command read-only, it only allows classification if the rest of the path is
# non-destructive and no force override applies.
SAFE_LEAF_TOKENS = {
    "active",
    "address",
    "addresses",
    "agents",
    "all",
    "alerts",
    "allocation",
    "allocations",
    "architect",
    "audit",
    "balance",
    "benchmark",
    "block",
    "blocks",
    "block-by-hash",
    "blocks-by-address",
    "bridge-status",
    "campaign",
    "campaigns",
    "campaign-stats",
    "cat",
    "chain-head",
    "check",
    "checks",
    "circuits",
    "config",
    "configs",
    "cron",
    "dashboard",
    "delegates",
    "delegations",
    "describe",
    "difficulty",
    "discover",
    "distribution-stats",
    "env",
    "environment",
    "estimate",
    "estimate-fee",
    "examples",
    "explorer",
    "fee",
    "file",
    "gas",
    "get",
    "hash",
    "health",
    "height",
    "help",
    "history",
    "info",
    "inbox",
    "island",
    "island-info",
    "islands",
    "job",
    "jobs",
    "latest",
    "latest-blocks",
    "leaderboard",
    "list",
    "list-deposits",
    "list-gpus",
    "list-islands",
    "log",
    "logs",
    "match",
    "metrics",
    "model",
    "models",
    "monitor",
    "network",
    "network-stats",
    "non-empty-blocks",
    "offer",
    "offers",
    "operator",
    "operators",
    "oracle",
    "orderbook",
    "orders",
    "path",
    "paths",
    "peers",
    "pending",
    "pool",
    "pools",
    "predict",
    "price",
    "profile",
    "profiles",
    "provider",
    "providers",
    "proposals",
    "query",
    "quote",
    "rate",
    "rates",
    "ratings",
    "read",
    "receipt",
    "receipts",
    "results",
    "rewards",
    "rich",
    "richest",
    "scan",
    "search",
    "security",
    "security-status",
    "service",
    "service-list",
    "service-status",
    "services",
    "show",
    "simulate",
    "size",
    "sla",
    "state",
    "status",
    "stat",
    "statistics",
    "stats",
    "staking-info",
    "summary",
    "supply",
    "swaps",
    "swarm-key",
    "sync-status",
    "top",
    "top-addresses",
    "transaction",
    "transactions",
    "transaction-by-hash",
    "trust",
    "trust-score",
    "usage",
    "validate",
    "validation",
    "validators",
    "version",
    "view",
    "vote",
    "votes",
    "voters",
    "wallet",
    "wallets",
}

# Explicit overrides for commands where the token heuristic is wrong.
FORCE_READ_ONLY_PATHS: set[tuple[str, ...]] = {
    # energy floor is a GET floor-price quote (#849 respin): it computes, never mutates.
    ("energy", "floor"),
    ("market", "match"),
    ("market", "list"),
    ("market", "status"),
    # hosting-status reads the provider pin attestation; --wait only polls.
    ("market", "hosting-status"),
    ("market", "providers"),
    ("market", "ratings"),
    ("wallet", "rewards"),
    ("wallet", "staking-info"),
    # eth-balance is a pure read (no signing/decryption) — the leaf token
    # "eth_balance" is not in SAFE_LEAF_TOKENS, so force it read-only.
    ("wallet", "eth-balance"),
    ("wallet", "transactions"),
    ("wallet", "address"),
    ("wallet", "info"),
    ("ai", "stats"),
    ("ai", "distribution-stats"),
    ("ai", "service", "list"),
    ("ai", "service", "service-status"),
    ("blockchain", "sync-status"),
    ("blockchain", "monitor"),
    ("node", "list"),
    ("node", "info"),
    # messaging subscribe is cursor polling on read routes — unlike
    # `agent subscribe`, which mutates coordinator subscription state.
    ("messaging", "subscribe"),
    ("node", "monitor"),
    ("system", "status"),
    ("system", "show"),
    ("system", "logs"),
    ("system", "cron"),
    ("system", "config"),
    ("system", "file"),
    ("system", "file-info"),
    ("system", "env-names"),
    ("exchange", "verify"),
    ("wallet", "bridge", "float"),
    # NOT ("eth", "transfers"): `aitbc eth transfers` appends rows to a
    # caller-named JSONL log (default ~/.aitbc/eth-transfers.jsonl, parent
    # dirs created) — a read_only_hint tool would let any caller have the
    # node write arbitrary paths with no confirm gate (#4178). It falls
    # through to safeguarded (dry_run/confirm) instead.
    ("explorer", "block"),
    ("explorer", "transaction"),
    ("explorer", "chain-head"),
    ("explorer", "latest-blocks"),
    ("governance", "list"),
    ("governance", "status"),
    ("governance", "get"),
    ("ipfs", "list"),
    ("bridge", "status"),
    ("reputation", "leaderboard"),
    ("monitor", "dashboard"),
    ("monitor", "metrics"),
    ("analytics", "summary"),
    ("analytics", "dashboard"),
    ("crosschain", "status"),
    ("crosschain", "swaps"),
    ("crosschain", "rates"),
    ("crosschain", "pools"),
    # Raw /metrics read of one named metric — pure read of the node's own
    # loopback exposition endpoint.
    ("prometheus", "metric"),
    # Pure reads: a local log file (alert-history) or Prometheus GET
    # endpoints (query/rules/series/targets). None of these paths carry a
    # mutating option, so the dry_run/confirm gate only hid them from the
    # reset-day watcher that needs to call them freely.
    ("prometheus", "alert-history"),
    ("prometheus", "query"),
    ("prometheus", "rules"),
    ("prometheus", "series"),
    ("prometheus", "targets"),
    # Read leaves whose tokens cannot be expressed safely at token level:
    # `escrow` is a destructive parent token gating the whole group, and
    # `customer`/`shop` are role names rather than read-verbs — force the
    # exact paths instead of widening SAFE_LEAF_TOKENS.
    ("market", "escrow", "status"),
    ("dashboard", "customer"),
    ("dashboard", "shop"),
    # POST /bonds/challenge issues a coordinator nonce for the provider to
    # sign offline — no wallet, bond ledger, or on-chain mutation from the CLI.
    ("bond", "challenge"),
}

FORCE_DESTRUCTIVE_PATHS: set[tuple[str, ...]] = {
    ("trade", "match"),
    ("trade", "get"),
    ("http", "call"),
    ("dispute", "file"),
    ("agent-msg", "send"),
    ("agent-comm", "collaborate"),
    ("monitor", "alerts"),
    ("monitor", "webhooks"),
    ("dispute", "resolve"),
    ("reputation", "feedback"),
    ("energy", "provider", "rate"),
    ("market", "gpu", "buy"),
    ("market", "gpu", "quote"),
    ("market", "gpu", "refund"),
    ("market", "gpu", "release"),
    ("market", "gpu", "status"),
    # Signs an authorization challenge with the wallet key, POSTs it to the
    # coordinator, and can write swarm.key via --output.  The safe-leaf token
    # "swarm-key" must not promote it — keep it behind dry_run/confirm.
    ("ipfs", "island", "swarm-key"),
    # ``aitbc health`` requires ``--host`` — an arbitrary remote probe target.
    # The option-key gate reads "host" as a destructive verb and refuses every
    # read-tool call, so the tool was 100% dead; probing a caller-named host
    # from the node's network position is confirm-worthy anyway (#4160).
    ("health",),
}

# Commands we never generate a dedicated tool for, even in safeguarded/all mode.
# They are either too dangerous, too operator-specific, or covered by explicit
# tools elsewhere.
FORCE_SKIP_PATHS: set[tuple[str, ...]] = {
    ("genesis", "reset"),
    ("wallet", "delete"),
    ("wallet", "import-wallet"),
    ("config", "reset"),
    # ("blockchain", "destroy") removed #4181 — the command is `blockchain
    # delete` now; the stale entry matched nothing.
    # ("node"/"system", "reboot"|"shutdown") entries removed #4181 — those
    # commands no longer exist; dead skips are now pinned against.
    ("operations",),  # deprecated alias group — prefix-skips all 11 leaves (#4181)
}


def _is_force_skipped(path: tuple[str, ...]) -> bool:
    """True when ``path`` matches a FORCE_SKIP_PATHS entry exactly or by prefix.

    Entries may name a whole group (``("operations",)``) to skip its entire
    subtree — exact-match-only silently emitted all 11 deprecated
    ``aitbc operations`` leaves (#4181). Click leaves have no children, so a
    leaf entry can only prefix-match itself.
    """
    return any(path[: len(entry)] == entry for entry in FORCE_SKIP_PATHS)


# Tokens that identify a quantity of money.  Options whose name contains one
# of these tokens and whose CLI type is float are emitted as `Decimal` so the
# generated tools comply with the repo's no-float-money rule.
MONEY_TOKENS = {
    "amount",
    "amounts",
    "balance",
    "balances",
    "budget",
    "budgets",
    "price",
    "prices",
    "fee",
    "fees",
    "cost",
    "costs",
    "earnings",
    "reward",
    "rewards",
    "payout",
    "payouts",
    "payment",
    "payments",
    "funding",
    "funds",
    "revenue",
    "spend",
    "spending",
    "spent",
    "subtotal",
    "deposit",
    "deposits",
    "withdrawal",
    "withdrawals",
    "wei",
    "satoshi",
    "tip",
    "value",
    "total",
}

# ``password``/``password_stdin`` are excluded on purpose: a secret in MCP call
# arguments would land in transcripts/logs, and a CLI child spawned by the MCP
# server must never read the server's own stdio transport stream (the runner
# also passes stdin=DEVNULL). Agents use ``password_file`` instead.
#
# ``format``/``output``/``output_format`` are intentionally NOT skipped: they
# are real leaf-level output-format options the scenarios pass (SM-08). The
# generated tool forwards them verbatim; the global ``--output=json`` stays the
# default where the leaf defers to it.
SKIP_OPTION_NAMES = {
    "help",
    "password",
    "password_stdin",
    # ``allow_remote``/``allow-remote`` (e.g. `prometheus metric`) lifts a
    # loopback-only guard: an MCP-callable switch would let an agent scrape a
    # raw metrics endpoint off-node. The CLI flag stays for local root use.
    "allow_remote",
    "allow-remote",
}

# MCP-SECRETS-1 (SM-03): an option whose normalized name matches this pattern
# carries a secret *value* — a raw key, password or token that would land in
# the agent transcript, the MCP client log, the local ssh argv and the remote
# process list. Exact-name skips (SKIP_OPTION_NAMES) cannot keep up with names
# like ``wallet_password`` or ``admin_private_key``, so the exclusion is
# pattern-based. Deliberately NOT matched: ``token``/``*_token`` on their own
# (asset symbols, idempotency keys), ``seed``/``*_seed`` (RNG seeds), and
# ``access_key`` (the public identifier half of a key/secret pair).
SECRET_VALUE_RE = re.compile(
    r"private_key|password|passwd|secret|api_key|api_secret|apikey"
    r"|auth_token|access_token|refresh_token|bearer_token|mnemonic|seed_phrase"
    # #4168: ZK proof witnesses are secret material too — a ``private_inputs``
    # or ``witness`` argument carries the same transcript/argv exposure as a
    # private key. ``*_file`` path forms stay exempt via SECRET_PATH_SUFFIXES.
    r"|private_input|witness"
)

# Names that match SECRET_VALUE_RE but denote a *path* to a secret rather than
# the secret itself — the file's content never appears in the transcript.
# ``password_file``/``private_key_file`` are the accepted design.
SECRET_PATH_SUFFIXES = ("_file", "_file_path", "_path", "_dir")

# Explicit exceptions: normalized option names that match SECRET_VALUE_RE and
# are not path forms, kept deliberately. One-line reason per entry — the MCP
# schema test enforces the same list for curated tools.
SECRET_OPTION_ALLOWLIST: dict[str, str] = {}


def is_secret_value_option(name: str) -> bool:
    """Return True when a normalized option name carries a secret value."""
    normalized = name.replace("-", "_")
    if normalized.endswith(SECRET_PATH_SUFFIXES) or normalized in SECRET_OPTION_ALLOWLIST:
        return False
    return SECRET_VALUE_RE.search(normalized) is not None


# Options stripped from specific command paths only. SKIP_OPTION_NAMES is
# global, and names like ``interval`` carry legitimate meaning on other
# commands (agent-comm, analytics, chain, messaging), so the watch/notify
# family on `prometheus alerts` cannot go in there. These options all
# configure a loop/POST/file-write surface that only exists in --watch mode;
# without them the generated tool is a pure one-shot read of /api/v1/alerts.
# The CLI flags themselves stay for the systemd watcher unit.
SKIP_OPTIONS_BY_PATH: dict[tuple[str, ...], frozenset[str]] = {
    # #4168: --body-stdin needs the caller to feed the remote command's stdin,
    # which a generated tool cannot do — emitting it would produce a
    # guaranteed-failing call. The stdin transport is exposed deliberately
    # through ``_run_http(body_stdin=True)`` for curated tools (zk proofs).
    ("http", "call"): frozenset({"body_stdin"}),
    ("prometheus", "alerts"): frozenset(
        {
            "watch",
            "interval",
            "emit",
            "alert_log_path",
            "notify_urls",
            "notify_format",
            "notify_topic",
            "notify_click",
            "notify_min_severity",
            "silence_file",
            "remind_interval",
            "metrics_file",
        }
    ),
    # ``env-names --process`` reads /proc/<pid>/environ — the "process" flag
    # trips the read gate's destructive-verb match, so the params were dead on
    # the read tool.  File-declared env names stay readable; the /proc mode
    # remains on the CLI (#4160).
    ("system", "env-names"): frozenset({"process_env", "value_name"}),
}

# Extra ``Field`` kwargs for leaf options whose Click type cannot express the
# bound the coordinator enforces (#4153).  Keyed by ``(command path, flag)``
# where ``flag`` is the dashless spelling ``get_flag_name`` returns; the value
# is appended verbatim after ``description=`` in the
# emitted ``Field(...)``.  Only add an entry when the same bound exists
# server-side — the schema must not promise a constraint nothing enforces.
FIELD_EXTRA_CONSTRAINTS: dict[tuple[tuple[str, ...], str], str] = {
    (("governance", "profile", "init"), "voting-power"): ", ge=0, allow_inf_nan=False",
    (("governance", "profile", "power"), "voting-power"): ", ge=0, allow_inf_nan=False",
}

# Names we already use for MCP routing/safety parameters in every generated tool.
RESERVED_PY_NAMES = {"role", "host", "timeout", "dry_run", "confirm"}

# ``classify_command`` compares ``-``→``_``-normalized path tokens against the
# token sets.  The set literals above keep CLI spellings ("import-wallet",
# "trust-score"), which without normalization could never match a normalized
# token — every hyphenated entry was dead, e.g. leaf ``trust_score`` missed
# "trust-score" and fell through to safeguarded.  Normalized copies fix the
# comparison once for both sets.
_NORMALIZED_DESTRUCTIVE_TOKENS = {t.replace("-", "_") for t in DESTRUCTIVE_TOKENS}
_NORMALIZED_SAFE_LEAF_TOKENS = {t.replace("-", "_") for t in SAFE_LEAF_TOKENS}


def existing_tool_names(files: list[Path] | None = None) -> set[str]:
    """Return all existing @mcp.tool function names."""
    if files is None:
        files = [
            MCP_ROOT / "aitbc_mcp_server.py",
            MCP_ROOT / "aitbc_mcp_rpc_tools.py",
            MCP_ROOT / "aitbc_mcp_cli_tools.py",
            MCP_ROOT / "aitbc_mcp_liquidity_tools.py",
            MCP_ROOT / "aitbc_mcp_zk_tools.py",
        ]
    names: set[str] = set()
    for f in files:
        if not f.exists():
            continue
        text = f.read_text()
        for match in re.finditer(r"@mcp\.tool", text):
            nxt = re.search(r"def\s+(\w+)\s*\(", text[match.end() :])
            if nxt:
                names.add(nxt.group(1))
    return names


def path_to_func_name(path: tuple[str, ...]) -> str:
    return "aitbc_" + "_".join(p.replace("-", "_") for p in path)


def path_to_cli_name(path: tuple[str, ...]) -> str:
    return " ".join(path)


def get_flag_name(param: click.Option) -> str | None:
    # Prefer the first-declared long option: it is the canonical spelling the
    # command's help and scenarios use. (`crosschain bridge-status` declares
    # ``--bridge-id`` first with ``--transfer-id`` as the alias; picking the
    # longest emitted the alias instead — SM-10.)
    long = [o for o in param.opts if o.startswith("--")]
    if long:
        return long[0].lstrip("-")
    short = [o for o in param.opts if o.startswith("-") and len(o) == 2]
    if short:
        return short[0].lstrip("-")
    return None


def py_type(param: click.Parameter, choices: list[str] | None = None) -> str:
    if choices:
        # Limit literal size and avoid unreadable docstrings.
        display = choices[:32]
        if len(choices) > 32:
            return "str"
        return "Literal[" + ", ".join(repr(c) for c in display) + "]"
    tname = type(param.type).__name__
    if tname in {"IntParamType", "IntRange"}:
        return "int"
    if tname in {"FloatParamType", "FloatRange"}:
        return "float"
    if tname == "BoolParamType":
        return "bool"
    if tname == "Path":
        return "str"
    if tname == "FuncParamType":
        return "str"
    return "str"


def quote(s: str | None) -> str:
    if s is None:
        return '""'
    out = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{out}"'


def classify_command(path: tuple[str, ...]) -> str:
    """Return 'read_only', 'safeguarded', or 'skip' for a command path."""
    if _is_force_skipped(path):
        return "skip"
    if path in FORCE_READ_ONLY_PATHS:
        return "read_only"
    if path in FORCE_DESTRUCTIVE_PATHS:
        return "safeguarded"

    normalized = [p.replace("-", "_") for p in path]
    for p in normalized:
        if p in _NORMALIZED_DESTRUCTIVE_TOKENS:
            return "safeguarded"

    leaf = path[-1].replace("-", "_")
    if leaf in _NORMALIZED_SAFE_LEAF_TOKENS and not any(p in _NORMALIZED_DESTRUCTIVE_TOKENS for p in normalized):
        return "read_only"

    return "safeguarded"


def is_excluded_option(param: click.Option) -> bool:
    name = (param.name or "").replace("-", "_")
    return name in SKIP_OPTION_NAMES or is_secret_value_option(name) or (param.hidden is True)


def is_url_retarget_flag(flag: str) -> bool:
    """``*-url`` spellings the #2788 read gate refuses as mutation-class.

    Read tools cannot confirm, so a URL-retarget option would silently
    repoint credential-bearing CLI clients — the params are dead on read
    leaves (every call is refused) and are excluded at generation time
    (#4160).  Mutating leaves keep them behind the confirm gate.
    """
    normalized = flag.strip().lower().lstrip("-")
    return normalized == "url" or normalized.endswith(("-url", "_url", "-urls", "_urls"))


def _unique_py_name(base: str, reserved_suffix: str, seen: set[str]) -> str:
    """Return a collision-free, non-reserved parameter name and record it.

    ``base`` is deduplicated against ``seen`` with a ``_N`` suffix; when the
    result collides with a reserved MCP routing/safety name it becomes
    ``{base}_{reserved_suffix}`` padded with ``_`` until unique.
    """
    py_name = base
    if py_name in seen:
        suffix = 2
        while f"{py_name}_{suffix}" in seen:
            suffix += 1
        py_name = f"{py_name}_{suffix}"
    if py_name in RESERVED_PY_NAMES:
        py_name = f"{py_name}_{reserved_suffix}"
        while py_name in seen:
            py_name = f"{py_name}_"
    seen.add(py_name)
    return py_name


def _json_aware_type(ptype: str, help_text: str) -> str:
    """Widen JSON-string options to also accept a dict (#2404).

    MCP clients coerce a JSON object argument into a dict before it reaches
    the tool; a bare ``str`` annotation rejects it. ``_collect_options``
    re-encodes dict values with ``json.dumps`` for the CLI.
    """
    if "json" in help_text.lower() and ptype == "str":
        return "str | dict[str, Any]"
    return ptype


def _parse_option(param: click.Option, order: int, seen_names: set[str]) -> dict[str, Any] | None:
    """Extract one Click option into a param spec, or None when it is skipped."""
    if is_excluded_option(param):
        return None
    flag = get_flag_name(param)
    if not flag:
        return None
    is_flag = getattr(param, "is_flag", False) and type(param.type).__name__ == "BoolParamType"
    multiple = getattr(param, "multiple", False) or getattr(param, "nargs", 1) != 1
    choices = None
    if isinstance(param.type, click.Choice):
        choices = list(param.type.choices)
    ptype = py_type(param, choices)
    if multiple:
        ptype = f"list[{ptype}]" if choices else "list[str]"
    required = bool(param.required) and not is_flag
    help_text = (param.help or "").strip()
    if not help_text:
        help_text = f"{flag} option"
    ptype = _json_aware_type(ptype, help_text)
    base = param.name.replace("-", "_") if param.name else flag.replace("-", "_")
    if base in SKIP_OPTION_NAMES or is_secret_value_option(base) or is_secret_value_option(flag):
        return None
    py_name = _unique_py_name(base, "opt", seen_names)
    if ptype == "float" and any(t in MONEY_TOKENS for t in py_name.split("_")):
        ptype = "Decimal"
    neg_flag = None
    if is_flag:
        # Dual flag pairs (``--wait``/``--no-wait``): ``secondary_opts`` carries
        # the spelling Click uses for the False side. Without forwarding it the
        # generated tool can only emit the positive spelling — ``False``
        # collapses to "omit" and the CLI default silently wins, which for
        # ``--wait``-style flags (default True) makes the negative side
        # unreachable (MCP-OPTION-PARITY-1).
        secondary_long = [o for o in (param.secondary_opts or []) if o.startswith("--")]
        if secondary_long:
            neg_flag = secondary_long[0].lstrip("-")
    return {
        "py_name": py_name,
        "flag": flag,
        "neg_flag": neg_flag,
        "type": ptype,
        "is_flag": is_flag,
        "multiple": multiple,
        "required": required,
        "help": help_text,
        "order": order,
    }


def _parse_argument(param: click.Argument, order: int, seen_names: set[str]) -> dict[str, Any] | None:
    """Extract one Click positional argument into a param spec."""
    arg_name = (param.name or "arg").replace("-", "_")
    if is_secret_value_option(arg_name):
        # A positional secret value is skipped like a secret option; no such
        # argument exists today, but a future one must not leak either.
        return None
    py_name = _unique_py_name(arg_name, "arg", seen_names)
    nargs = getattr(param, "nargs", 1)
    multiple = nargs == -1 or nargs > 1
    ptype = "list[str]" if multiple else "str"
    required = bool(getattr(param, "required", True)) and not multiple
    if multiple:
        required = False
    return {
        "py_name": py_name,
        "type": ptype,
        "multiple": multiple,
        "required": required,
        "help": f"Positional argument: {param.name}",
        "order": order,
    }


def _option_would_be_skipped(param: click.Option) -> bool:
    """Mirror ``_parse_option``'s early-None conditions without emitting.

    Used to detect required options the generator drops (secret values,
    hidden flags, skip-names) — a tool missing a required CLI option can
    never succeed (#4177).
    """
    if is_excluded_option(param):
        return True
    flag = get_flag_name(param)
    if not flag:
        return True
    base = param.name.replace("-", "_") if param.name else flag.replace("-", "_")
    return base in SKIP_OPTION_NAMES or is_secret_value_option(base) or is_secret_value_option(flag)


def _dropped_required_names(param: click.Parameter) -> list[str]:
    """Flag/name of a required param that yields no emitted tool parameter.

    Only call for params already known to be dropped (``_parse_option`` /
    ``_parse_argument`` returned None, or a path-scoped skip) — the
    ``--format``/``--output`` dedup and ``*_override`` group hoisting (#2938)
    never reach here because they leave an equivalent spelling emitted.
    """
    if not getattr(param, "required", False):
        return []
    if isinstance(param, click.Option):
        if _option_would_be_skipped(param):
            return [get_flag_name(param) or (param.name or "?")]
    elif isinstance(param, click.Argument):
        if is_secret_value_option((param.name or "").replace("-", "_")):
            return [param.name or "?"]
    return []


def _choose_format_options(cmd: click.Command) -> dict[str, click.Option]:
    """Deduplicate twin --format/--output options sharing one param name.

    OUTPUT_FORMAT_OPTION (cli/aitbc_cli/utils/output.py) attaches ``--format``
    and ``--output`` as two click.Option objects on 18 commands. Emit a single
    tool parameter per param name, preferring the ``--format`` spelling — the
    leaf accepts both and ``--format`` is the spelling the scenarios use."""
    chosen: dict[str, click.Option] = {}
    for param in cmd.params:
        if not isinstance(param, click.Option):
            continue
        key = param.name or ""
        if key not in chosen or "--format" in param.opts:
            chosen[key] = param
    return chosen


def _top_group_option_flags(path: tuple[str, ...]) -> set[str]:
    """Long/short flag spellings declared on the leaf's top-level Click group.

    A leaf that redeclares a group flag (``wallet send --wallet-name``,
    added by #2736) must NOT keep it as a leaf option in the MCP tool: the
    group spelling is the canonical one every sibling command uses and it
    is the only placement Click accepts between the group token and the
    subcommand path. The group parameter is hoisted instead (#2938).
    """
    top_group = cli.commands.get(path[0]) if len(path) >= 2 else None
    if not isinstance(top_group, click.Group):
        return set()
    flags: set[str] = set()
    for param in top_group.params:
        if isinstance(param, click.Option):
            flag = get_flag_name(param)
            if flag:
                flags.add(flag)
    return flags


def _group_options(path: tuple[str, ...], options: list[dict[str, Any]], seen_names: set[str]) -> list[dict[str, Any]]:
    """Hoist non-secret options declared on the leaf's top-level Click group.

    They are part of the leaf's real CLI surface: Click accepts them between
    the group token and the subcommand path (`aitbc wallet --wallet-name
    genesis send …`). Dropping them produced MCP tools that could not select
    a wallet and silently used the ACTIVE wallet for spends (PLAY3
    option-missing). Kept separate from the leaf ``options`` so the wrapper
    emits them ahead of the subcommand tokens — merging would place them
    after the leaf, where Click rejects group flags. Only the top-level
    group is hoisted: deeper intermediate groups could not be placed
    correctly and none declare options today.
    """
    group_options: list[dict[str, Any]] = []
    top_group = cli.commands.get(path[0]) if len(path) >= 2 else None
    if not isinstance(top_group, click.Group):
        return group_options
    leaf_flags = {o["flag"] for o in options}
    for j, param in enumerate(top_group.params):
        if not isinstance(param, click.Option):
            continue
        flag = get_flag_name(param)
        if flag and flag in leaf_flags:
            # The leaf redeclares the same flag — the leaf parameter already
            # covers it, so a second parameter would only alias it.
            continue
        option = _parse_option(param, 10_000 + j, seen_names)
        if option is not None:
            group_options.append(option)
            leaf_flags.add(option["flag"])
    return group_options


def _apply_field_constraints(path: tuple[str, ...], params: list[dict[str, Any]]) -> None:
    """Stamp ``field_extras`` on options named by FIELD_EXTRA_CONSTRAINTS."""
    for opt in params:
        extra = FIELD_EXTRA_CONSTRAINTS.get((path, opt["flag"]))
        if extra:
            opt["field_extras"] = extra


def _choice_flag_sets(cmd: click.Command) -> dict[str, list[click.Option]]:
    """Group same-name option sets where every member is a flag_value switch (#5235).

    Click's idiom for a choice between bare spellings::

        @click.option("--pay", "resolution", flag_value="pay")
        @click.option("--refund", "resolution", flag_value="refund")

    exposes one Option per spelling, all sharing the parameter name, each
    ``is_flag`` with a non-bool ``flag_value``. Treated as ordinary options
    the first spelling lands in the values map and emits ``--pay=pay`` —
    which Click rejects ("does not take a value"), making the generated
    tool unusable for every resolution. The ``--format``/``--output`` twins
    do not match this predicate (they are ordinary value options), so the
    existing dedupe is undisturbed.
    """
    by_name: dict[str, list[click.Option]] = {}
    for param in cmd.params:
        if isinstance(param, click.Option):
            by_name.setdefault(param.name or "", []).append(param)
    out: dict[str, list[click.Option]] = {}
    for name, members in by_name.items():
        if len(members) < 2 or not name:
            continue
        if all(
            getattr(m, "is_flag", False)
            and getattr(m, "flag_value", None) is not None
            and not isinstance(getattr(m, "flag_value", None), bool)
            for m in members
        ):
            out[name] = members
    return out


def _parse_choice_flag_set(name: str, members: list[click.Option], order: int, seen_names: set[str]) -> dict[str, Any] | None:
    """Merge one choice-flag set into a single choice-typed parameter spec.

    The parameter carries the member flag_values as a Literal choice and a
    ``choice_flags`` map value → dashless spelling; emission is the bare
    chosen spelling (see ``_collect_options``).
    """
    specs = []
    for m in members:
        flag = get_flag_name(m)
        value = getattr(m, "flag_value", None)
        if not flag or value is None:
            return None
        specs.append((str(value), flag))
    if is_excluded_option(members[0]):
        return None
    base = name.replace("-", "_")
    if base in SKIP_OPTION_NAMES or is_secret_value_option(base):
        return None
    py_name = _unique_py_name(base, "opt", seen_names)
    values = [v for v, _f in specs]
    ptype = "Literal[" + ", ".join(repr(v) for v in values) + "]"
    help_text = (members[0].help or "").strip() or f"{name} choice"
    return {
        "py_name": py_name,
        "flag": specs[0][1],
        "neg_flag": None,
        "type": ptype,
        "is_flag": False,
        "multiple": False,
        "required": False,
        "help": help_text,
        "order": order,
        "choice_flags": dict(specs),
    }


def _parse_leaf_option(
    param: click.Option,
    i: int,
    seen_names: set[str],
    *,
    chosen: dict[str, click.Option],
    path_skips: frozenset[str],
    group_flags: set[str],
    is_read_only: bool,
) -> dict[str, Any] | None:
    """Parse one leaf option, or None when generation must skip it."""
    if chosen.get(param.name or "") is not param:
        return None
    if (param.name or "").replace("-", "_") in path_skips:
        return None
    # A leaf option explicitly named ``*_override`` is a documented
    # alias of the group-level value — the command body rebinds
    # through the group callback (ctx.invoke / _rebind_*), so the
    # group spelling is equivalent AND is the only placement Click
    # accepts ahead of the subcommand. Emit it hoisted as a group
    # option with the group's parameter names (#2938). Leaf params
    # that merely share a flag spelling but are read independently
    # (e.g. market escrow's --wallet) must stay leaf options — the
    # group value never reaches them.
    leaf_flag = get_flag_name(param)
    if leaf_flag and leaf_flag in group_flags and (param.name or "").endswith("_override"):
        return None
    if is_read_only and leaf_flag and is_url_retarget_flag(leaf_flag):
        return None
    return _parse_option(param, i, seen_names)


def parse_command(cmd: click.Command, path: tuple[str, ...]) -> dict[str, Any]:
    """Extract parameters for one command."""
    options: list[dict[str, Any]] = []
    positional: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    path_skips = SKIP_OPTIONS_BY_PATH.get(path, frozenset())
    is_read_only = classify_command(path) == "read_only"
    dropped_required: list[str] = []

    chosen = _choose_format_options(cmd)
    group_flags = _top_group_option_flags(path)
    choice_sets = _choice_flag_sets(cmd)
    choice_sets_done: set[str] = set()

    for i, param in enumerate(cmd.params):
        if isinstance(param, click.Option):
            pname = param.name or ""
            if pname in choice_sets:
                if pname in choice_sets_done:
                    continue  # later spellings merge into the first member's spec
                choice_sets_done.add(pname)
                option = _parse_choice_flag_set(pname, choice_sets[pname], i, seen_names)
                if option is not None:
                    options.append(option)
                continue
            option = _parse_leaf_option(
                param,
                i,
                seen_names,
                chosen=chosen,
                path_skips=path_skips,
                group_flags=group_flags,
                is_read_only=is_read_only,
            )
            if option is not None:
                options.append(option)
            else:
                dropped_required.extend(_dropped_required_names(param))
        elif isinstance(param, click.Argument):
            argument = _parse_argument(param, i, seen_names)
            if argument is not None:
                positional.append(argument)
            else:
                dropped_required.extend(_dropped_required_names(param))

    group_options = _group_options(path, options, seen_names)
    if is_read_only:
        group_options = [o for o in group_options if not is_url_retarget_flag(str(o["flag"]))]
    _apply_field_constraints(path, options + group_options)

    return {
        "path": path,
        "command": cmd,
        "options": options,
        "group_options": group_options,
        "positional": positional,
        "dropped_required": sorted(set(dropped_required)),
        "help": (cmd.help or "").strip(),
        "callback": cmd.callback,
    }


def build_param_schema(params: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort required first, then by declaration order."""
    return sorted(params, key=lambda p: (not p["required"], p["order"]))


def render_field(param: dict[str, Any], *, is_timeout: bool = False) -> str:
    extras = param.get("field_extras", "")
    if is_timeout:
        extras += ", ge=5, le=600"
    return f"Field(description={quote(param['help'])}{extras})"


def _render_signature(spec: dict[str, Any], func_name: str, read_only: bool) -> list[str]:
    """Emit the def line, parameter list and docstring of one tool."""
    all_params = build_param_schema(spec["positional"] + spec["options"] + spec.get("group_options", []))

    lines: list[str] = [f"def {func_name}("]
    for param in all_params:
        ptype = param["type"]
        default = ""
        if not param["required"]:
            ptype = f"{ptype} | None"
            default = " = None"
        lines.append(f"    {param['py_name']}: Annotated[{ptype}, {render_field(param)}]{default},")
    lines.append('    role: Annotated[NodeRole | None, Field(description="Node role to query.")] = None,')
    lines.append('    host: Annotated[str | None, Field(description="Override the host for this call.")] = None,')
    lines.append('    timeout: Annotated[int, Field(description="Timeout in seconds.", ge=5, le=600)] = 120,')
    if not read_only:
        lines.append('    dry_run: Annotated[bool, Field(description="Show the command without executing it.")] = True,')
        lines.append('    confirm: Annotated[bool, Field(description="Confirm the action.")] = False,')
    lines.append(") -> str:")

    # Docstring
    path = spec["path"]
    short_help = spec["help"].split("\n")[0] if spec["help"] else f"Run `aitbc {path_to_cli_name(path)}`."
    lines.append(f'    """{short_help.rstrip(".")}."""')
    return lines


def _render_str_map(mapping: dict[str, str]) -> str:
    """Render a ``dict[str, str]`` literal with double-quoted keys and values."""
    return "{" + ", ".join(f"{quote(k)}: {quote(v)}" for k, v in mapping.items()) + "}"


def _render_choice_map(mapping: dict[str, dict[str, str]]) -> str:
    """Render ``{py_name: {value: flag}}`` literals for choice-flag sets (#5235)."""
    inner = []
    for k, sub in mapping.items():
        inner.append(f"{quote(k)}: {{{', '.join(f'{quote(v)}: {quote(f)}' for v, f in sub.items())}}}")
    return "{" + ", ".join(inner) + "}"


def _render_dual_map(mapping: dict[str, tuple[str, str]]) -> str:
    """Render ``{py_name: ("positive-flag", "negative-flag")}`` literals."""
    return "{" + ", ".join(f"{quote(k)}: ({quote(pos)}, {quote(neg)})" for k, (pos, neg) in mapping.items()) + "}"


def _render_options_block(spec: dict[str, Any]) -> list[str]:
    """Emit the ``options`` dict via a single ``_collect_options`` call.

    ``locals()`` is passed so the helper can look each parameter up by name;
    the flag/value maps use the python parameter names as keys.
    """
    lines: list[str]
    if not spec["options"]:
        lines = ["    options: dict[str, Any] = {}"]
    else:
        flags = {p["py_name"]: p["flag"] for p in spec["options"] if p["is_flag"] and not p.get("neg_flag")}
        dual = {p["py_name"]: (p["flag"], p["neg_flag"]) for p in spec["options"] if p.get("neg_flag")}
        values = {p["py_name"]: p["flag"] for p in spec["options"] if not p["is_flag"] and not p.get("choice_flags")}
        lines = [
            "    options: dict[str, Any] = _collect_options(",
            "        locals(),",
            f"        flags={_render_str_map(flags)},",
            f"        values={_render_str_map(values)},",
        ]
        choice = {p["py_name"]: p["choice_flags"] for p in spec["options"] if p.get("choice_flags")}
        if dual:
            lines.append(f"        dual_flags={_render_dual_map(dual)},")
        if choice:
            lines.append(f"        choice_flags={_render_choice_map(choice)},")
        lines.append("    )")
    group_params = spec.get("group_options") or []
    if group_params:
        gflags = {p["py_name"]: p["flag"] for p in group_params if p["is_flag"] and not p.get("neg_flag")}
        gdual = {p["py_name"]: (p["flag"], p["neg_flag"]) for p in group_params if p.get("neg_flag")}
        gvalues = {p["py_name"]: p["flag"] for p in group_params if not p["is_flag"]}
        lines += [
            "    group_options: dict[str, Any] = _collect_options(",
            "        locals(),",
            f"        flags={_render_str_map(gflags)},",
            f"        values={_render_str_map(gvalues)},",
        ]
        if gdual:
            lines.append(f"        dual_flags={_render_dual_map(gdual)},")
        lines.append("    )")
    return lines


def _render_args_block(spec: dict[str, Any]) -> list[str]:
    """Emit the ``args`` list built from the positional parameters."""
    positional_names = [p["py_name"] for p in spec["positional"]]
    if not positional_names:
        return ["    args = None"]
    if len(positional_names) == 1:
        p = spec["positional"][0]
        if p["multiple"]:
            return [f"    args = {p['py_name']} or []"]
        return [f"    args = [{p['py_name']}] if {p['py_name']} is not None else []"]
    parts = []
    for p in spec["positional"]:
        if p["multiple"]:
            parts.append(f"({p['py_name']} or [])")
        else:
            parts.append(f"([{p['py_name']}] if {p['py_name']} is not None else [])")
    return ["    args = [] + " + " + ".join(parts)]


def _subcommand_literal(path: tuple[str, ...]) -> str:
    tokens = [quote(p) for p in path[1:]]
    if tokens:
        return "[" + ", ".join(tokens) + "]"
    return "None"


def _render_call_block(spec: dict[str, Any], read_only: bool) -> list[str]:
    """Emit the read-only call or the safeguarded dry_run/confirm call."""
    path = spec["path"]
    group = quote(path[0])
    subcommand = _subcommand_literal(path)
    has_group_options = bool(spec.get("group_options"))
    group_options_line = "        group_options=group_options,"

    if read_only:
        lines = [
            "    return _aitbc_cli_read_tool(",
            "        role,",
            "        host,",
            f"        {group},",
            f"        subcommand={subcommand},",
            "        args=args,",
            "        options=options,",
        ]
        if has_group_options:
            lines.append(group_options_line)
        lines += [
            "        timeout=timeout,",
            "    )",
        ]
        return lines

    lines = [
        "    target = _host_for_role(role, host)",
        "    command = _build_aitbc_cli_command(",
        f"        {group},",
        f"        subcommand={subcommand},",
        "        args=args,",
        "        options=options,",
        '        output_format="json",',
    ]
    if has_group_options:
        lines.append(group_options_line)
    lines += [
        "    )",
        "    if dry_run:",
        '        return _json(_build_dry_run("Set dry_run=false to execute.", command, host=target))',
        "    if not confirm:",
        '        return _json({"error": "Confirmation required", **_execution_context(target), "command": command, "note": "This command may mutate state. Pass dry_run=false and confirm=true to execute."})',
        "    return _json(",
        "        _run_aitbc_cli(",
        "            target,",
        f"            {group},",
        f"            subcommand={subcommand},",
        "            args=args,",
        "            options=options,",
        '            output_format="json",',
        "            timeout=timeout,",
    ]
    if has_group_options:
        lines.append("            group_options=group_options,")
    lines += [
        "        )",
        "    )",
    ]
    return lines


# Commands whose CLI reaches public/open-world endpoints (e.g. the public
# Sepolia JSON-RPC and Blockscout explorer). Their tools get
# ``open_world_hint=True`` — the closed-world hint would be a lie (#4178).
OPEN_WORLD_HINT_PATHS: set[tuple[str, ...]] = {
    ("eth", "transfers"),
}


def render_function(spec: dict[str, Any], mode: str) -> list[str]:
    path = spec["path"]
    func_name = path_to_func_name(path)
    read_only = spec["mode"] == "read_only"
    open_world = path in OPEN_WORLD_HINT_PATHS

    # #4849: exactly one hint flag per tool, derived from the single
    # ``spec["mode"]`` classification — never emit both.
    hint_flag = "read_only_hint" if read_only else "destructive_hint"
    lines = [f"@mcp.tool(annotations=ToolAnnotations({hint_flag}=True, open_world_hint={open_world}))"]

    lines += _render_signature(spec, func_name, read_only)
    lines += _render_options_block(spec)
    lines += _render_args_block(spec)
    lines += _render_call_block(spec, read_only)
    return lines


def build_header(
    mode: str,
    count: int,
    has_read_only: bool,
    has_safeguarded: bool,
    has_decimal: bool,
    has_literal: bool,
    has_options: bool,
) -> list[str]:
    imports = ["    NodeRole,"]
    if has_read_only:
        imports.append("    _aitbc_cli_read_tool,")
    if has_safeguarded:
        imports.extend(
            [
                "    _build_aitbc_cli_command,",
                "    _build_dry_run,",
            ]
        )
    if has_options:
        imports.append("    _collect_options,")
    if has_safeguarded:
        imports.extend(
            [
                "    _execution_context,",
                "    _host_for_role,",
                "    _json,",
                "    _run_aitbc_cli,",
            ]
        )
    imports.append("    mcp,")
    decimal_import = ["from decimal import Decimal", ""] if has_decimal else []
    typing_imports = ["Annotated", "Any"]
    if has_literal:
        typing_imports.append("Literal")
    return [
        "# ---------------------------------------------------------------------------",
        f"# Auto-generated AITBC CLI MCP wrappers ({mode} mode, {count} tools)",
        "# Generated by: scripts/dev/generate_mcp_cli_tools.py",
        "# Do not edit manually; regenerate instead.",
        "# ---------------------------------------------------------------------------",
        "",
        "from __future__ import annotations",
        "",
        *decimal_import,
        f"from typing import {', '.join(typing_imports)}",
        "",
        "from mcp.types import ToolAnnotations",
        "from pydantic import Field",
        "",
        "from aitbc_mcp_server import (",
        *imports,
        ")",
        "",
    ]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        "-o",
        default=str(MCP_ROOT / "aitbc_mcp_cli_tools_generated.py"),
        help="Output file for the generated module.",
    )
    parser.add_argument(
        "--mode",
        choices=["safe", "safeguarded", "all", "read_only"],
        default=None,
        help=(
            "Generation mode. 'safe' emits only read-only commands; "
            "'safeguarded' also emits mutating commands with dry_run/confirm guards; "
            "'all' emits every command except the explicit skip list; "
            "'read_only' is an alias for 'safe'. Defaults to 'safe' when "
            "writing and to 'all' with --check (the committed modules are "
            "generated with --mode all)."
        ),
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help=(
            "Compare the committed generated modules to what the generator would emit "
            "and exit with status 1 if they would change. Verifies the split-by-group "
            "layout — the same artifacts scripts/ci/check-mcp-cli-drift.sh gates on."
        ),
    )
    parser.add_argument(
        "--split-by-group",
        action="store_true",
        help="Write one module per top-level CLI group plus a master import module.",
    )
    return parser


def _collect_specs(mode: str, existing: set[str]) -> list[dict[str, Any]]:
    """Walk the CLI command tree and return the tool specs to emit for ``mode``."""
    results: list[dict[str, Any]] = []
    for result in walk_commands(cli):
        path = tuple(result["path"])
        if not path:
            continue
        if _is_force_skipped(path):
            continue
        if isinstance(result["command"], click.Group):
            continue

        spec = parse_command(result["command"], path)
        spec["mode"] = classify_command(path)

        # #4177: a tool that omits a required CLI option can never succeed —
        # the dry run shows a command Click rejects and a confirmed call
        # ends in "Missing option". Refuse to emit it; the command remains
        # reachable through run_aitbc_cli.
        if spec["dropped_required"]:
            print(
                f"skip {' '.join(path)}: required option(s) dropped by generator: " + ", ".join(spec["dropped_required"]),
                file=sys.stderr,
            )
            continue

        if mode == "safe" and spec["mode"] != "read_only":
            continue
        if mode == "safeguarded" and spec["mode"] == "skip":
            continue

        func_name = path_to_func_name(path)
        if func_name in existing:
            continue

        results.append(spec)

    results.sort(key=lambda r: r["path"])
    return results


def main() -> int:
    args = _build_parser().parse_args()

    if args.mode is None:
        # The committed artifacts are the --mode all --split-by-group modules,
        # which is also what scripts/ci/check-mcp-cli-drift.sh regenerates — a
        # bare --check verifies those. A plain write keeps the 'safe' default.
        args.mode = "all" if args.check else "safe"
    elif args.mode == "read_only":
        args.mode = "safe"

    results = _collect_specs(args.mode, existing_tool_names())

    if args.split_by_group or args.check:
        # The tracked generated files are the split modules; --check always
        # verifies that committed layout, like the drift gate does.
        return write_split_modules(results, args)

    out_path = Path(args.output)
    output = render_module(args.mode, results)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(output)
    _format_written([out_path])
    print(f"Wrote {len(results)} tools to {out_path}")
    return 0


def render_module(mode: str, specs: list[dict[str, Any]]) -> str:
    """Render a single Python module containing the given tool specs."""
    has_read_only = any(spec["mode"] == "read_only" for spec in specs)
    has_safeguarded = any(spec["mode"] == "safeguarded" for spec in specs)
    has_decimal = any(p["type"] == "Decimal" for spec in specs for p in spec["options"] + spec["positional"])
    has_literal = any("Literal[" in p["type"] for spec in specs for p in spec["options"] + spec["positional"])
    has_options = any(spec["options"] or spec.get("group_options") for spec in specs)

    lines = build_header(mode, len(specs), has_read_only, has_safeguarded, has_decimal, has_literal, has_options)
    for spec in specs:
        lines.extend(render_function(spec, mode))
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _write_groups_list_module(
    output_dir: Path,
    master_name: str,
    groups: dict[str, list[dict[str, Any]]],
    args: argparse.Namespace,
    written: list[Path],
    module_groups: dict[str, str],
) -> int:
    """Emit the <master>_groups.py metadata module carrying GENERATED_AITBC_GROUPS."""
    groups_list_path = output_dir / f"{master_name}_groups.py"
    groups_list_output = "\n".join(
        [
            f"# Auto-generated AITBC CLI group list ({args.mode} mode).",
            "# Generated by: scripts/dev/generate_mcp_cli_tools.py --split-by-group.",
            "# Do not edit manually; regenerate instead.",
            "",
            "GENERATED_AITBC_GROUPS = frozenset(",
            "    {",
            *(f'        "{name}",' for name in sorted(groups)),
            "    }",
            ")",
            "",
            "# Command paths that carry a typed read tool (read_only_hint=True) — the",
            "# read_aitbc_cli pivot gates on this allowlist (#849): anything not here is",
            "# not presumed safe. Entries are 'group subpath' strings.",
            "GENERATED_READ_ONLY_AITBC_PATHS = frozenset(",
            "    {",
            *(
                f'        "{" ".join(spec["path"])}",'
                for spec in sorted(
                    (s for specs in groups.values() for s in specs if s["mode"] == "read_only"), key=lambda s: s["path"]
                )
            ),
            "    }",
            ")",
            "",
            "# Destructive generated paths — needed so the allowlist can tell a",
            "# positional argument under a read path from a destructive SUBCOMMAND",
            "# nested under it (e.g. 'agent discover agents' vs 'agent discover').",
            "GENERATED_DESTRUCTIVE_AITBC_PATHS = frozenset(",
            "    {",
            *(
                f'        "{" ".join(spec["path"])}",'
                for spec in sorted(
                    (s for specs in groups.values() for s in specs if s["mode"] != "read_only"), key=lambda s: s["path"]
                )
            ),
            "    }",
            ")",
            "",
            "# Module stem -> top-level CLI group.  Oversized groups are emitted as",
            "# '<group>_<sub>' submodules (#1860), so the stem alone no longer",
            "# names the group; consumers that map modules back to groups (the",
            "# ALL_AITBC_GROUPS allow-list test) read this table instead of",
            "# guessing from the filename.",
            "GENERATED_MODULE_GROUPS = {",
            *(f'    "{module}": "{group}",' for module, group in sorted(module_groups.items())),
            "}",
            "",
        ]
    )
    if args.check:
        if not groups_list_path.exists() or not _emitted_matches(groups_list_path, groups_list_output):
            print(f"Generated module would change: {groups_list_path}")
            return 1
    else:
        groups_list_path.write_text(groups_list_output)
        written.append(groups_list_path)
        print(f"Wrote {len(groups)} group names to {groups_list_path}")
    return 0


# A group module whose rendered output exceeds this many lines is split one
# level deeper — by the second command-path token (the CLI subcommand domain)
# — so no generated module grows past the repo's module-size budget (#1860).
# Only oversized groups split; every other group keeps its flat
# ``<master>_<group>`` module name.
MAX_GROUP_MODULE_LINES = 1500


def _emit_split_module(
    output_dir: Path,
    module_name: str,
    specs: list[dict[str, Any]],
    args: argparse.Namespace,
    written: list[Path],
) -> int:
    """Render and check/write one split module; return 0 or 1 on --check drift."""
    module_path = output_dir / f"{module_name}.py"
    module_output = render_module(args.mode, specs)

    if args.check:
        if not module_path.exists() or not _emitted_matches(module_path, module_output):
            print(f"Generated module would change: {module_path}")
            return 1
        return 0

    module_path.parent.mkdir(parents=True, exist_ok=True)
    module_path.write_text(module_output)
    written.append(module_path)
    print(f"Wrote {len(specs)} tools to {module_path}")
    return 0


def _emit_group_or_submodules(
    output_dir: Path,
    master_name: str,
    group: str,
    specs: list[dict[str, Any]],
    args: argparse.Namespace,
    written: list[Path],
    group_modules: list[str],
    module_groups: dict[str, str],
) -> int:
    """Emit one group's module(s); oversized groups split by second path token.

    A group whose rendered module exceeds ``MAX_GROUP_MODULE_LINES`` is bucketed
    by the second command-path token (the CLI subcommand domain) into
    ``<master>_<group>_<sub>`` modules, so e.g. ``wallet bridge *`` lands in
    ``..._wallet_bridge.py``.  A spec at depth 1 (a bare top-level leaf) falls
    into a "root" bucket.
    """
    safe_group = group.replace("-", "_")
    if render_module(args.mode, specs).count("\n") <= MAX_GROUP_MODULE_LINES:
        module_name = f"{master_name}_{safe_group}"
        group_modules.append(module_name)
        module_groups[module_name] = group
        return _emit_split_module(output_dir, module_name, specs, args, written)

    buckets: dict[str, list[dict[str, Any]]] = {}
    for spec in specs:
        sub = spec["path"][1].replace("-", "_") if len(spec["path"]) > 1 else "root"
        buckets.setdefault(sub, []).append(spec)
    for sub, sub_specs in sorted(buckets.items()):
        module_name = f"{master_name}_{safe_group}_{sub}"
        group_modules.append(module_name)
        module_groups[module_name] = group
        rc = _emit_split_module(output_dir, module_name, sub_specs, args, written)
        if rc:
            return rc
    return 0


def write_split_modules(results: list[dict[str, Any]], args: argparse.Namespace) -> int:
    """Write one module per top-level CLI group plus a master import module."""
    out_path = Path(args.output)
    output_dir = out_path.parent
    master_name = out_path.stem

    groups: dict[str, list[dict[str, Any]]] = {}
    for spec in results:
        top = spec["path"][0]
        groups.setdefault(top, []).append(spec)

    if "groups" in groups:
        raise ValueError("a CLI group named 'groups' would collide with the generated group-list module")

    group_modules: list[str] = []
    module_groups: dict[str, str] = {}
    written: list[Path] = []
    for group, specs in sorted(groups.items()):
        rc = _emit_group_or_submodules(output_dir, master_name, group, specs, args, written, group_modules, module_groups)
        if rc:
            return rc

    # Group-list metadata module: the pivot allow-list in aitbc_mcp_server
    # derives from it.  It lives in its own module so importing it does not
    # pull in the tool modules (which import aitbc_mcp_server back).
    rc = _write_groups_list_module(output_dir, master_name, groups, args, written, module_groups)
    if rc:
        return rc

    master_lines = [
        f"# Auto-generated master module for AITBC CLI MCP wrappers ({args.mode} mode).",
        "# This file imports all group-specific modules produced by",
        "# scripts/dev/generate_mcp_cli_tools.py --split-by-group.",
        "# Do not edit manually; regenerate instead.",
        "",
        "from __future__ import annotations",
        "",
    ]
    for module in group_modules:
        master_lines.append(f"import {module}  # noqa: F401")

    master_output = "\n".join(master_lines) + "\n"

    if args.check:
        if not out_path.exists() or not _emitted_matches(out_path, master_output):
            print(f"Generated master module would change: {out_path}")
            return 1
        print("All generated modules are up to date.")
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(master_output)
    written.append(out_path)
    _format_written(written)
    print(f"Wrote master imports for {len(group_modules)} groups to {out_path}")
    return 0


def _format_emitted(text: str) -> str:
    """Return ``text`` as ``ruff format`` would write it.

    The write path runs ``_format_written`` on the emitted files, so the
    committed modules are always ruff-formatted.  ``--check`` must compare
    against the same shape — formatting the emitted text in memory keeps the
    check honest without touching the working tree.  If ruff is unavailable
    or fails, the unformatted text is returned so the check degrades to the
    previous raw comparison rather than crashing.
    """
    try:
        result = subprocess.run(
            [sys.executable, "-m", "ruff", "format", "--quiet", "-"],
            input=text,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        print(f"warning: could not run `python -m ruff format` ({exc}) — comparing unformatted output", file=sys.stderr)
        return text
    if result.returncode != 0:
        print(
            "warning: `python -m ruff format` failed — comparing unformatted output; run with the repo venv",
            file=sys.stderr,
        )
        return text
    return result.stdout


def _emitted_matches(path: Path, emitted_text: str) -> bool:
    """True when ``path`` holds exactly what the write path would produce."""
    return path.read_text() == _format_emitted(emitted_text)


def _format_written(paths: list[Path]) -> None:
    """Format the just-written modules with the running interpreter's ruff.

    The drift check compares formatted copies against the committed modules, so
    emit the same shape the check expects — a plain regen would otherwise look
    like repo-wide drift. Whoever runs the generator gets the ruff version
    their interpreter has installed.
    """
    try:
        result = subprocess.run([sys.executable, "-m", "ruff", "format", "--quiet", *(str(p) for p in paths)])
    except OSError as exc:
        print(f"warning: could not run `python -m ruff format` ({exc}) — output left unformatted", file=sys.stderr)
        return
    if result.returncode != 0:
        print(
            "warning: `python -m ruff format` failed — output left unformatted; run again with the repo venv",
            file=sys.stderr,
        )


if __name__ == "__main__":
    raise SystemExit(main())
