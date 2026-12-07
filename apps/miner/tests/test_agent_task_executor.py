"""Unit tests for the provider-side agent task executor (A2A paid delegation)."""

import json
import time
from unittest.mock import Mock

import agent_task_executor as ate
import pytest
import requests

PROVIDER = "0x4A5b3bf95aa06072c568Cfcb7392b4e86608B5D2"
BUYER = "buyer-node0"

PRICE_TABLE = {
    "whisper": {"service_type": "whisper", "model": "base", "price": "0.02"},
    "ollama": {"service_type": "ollama", "model": "llama3.2:3b", "price": "0.001"},
    "ipfs": {"service_type": "ipfs", "model": "ipfs-host", "price": "0.01"},
}


def _resp(json_data=None, status=200, content=b"", text=None):
    r = Mock()
    r.status_code = status
    r.json.return_value = json_data if json_data is not None else {}
    r.content = content
    r.text = text if text is not None else ""
    r.iter_content = lambda n=8192, *a, **k: iter([content] if content else [b""])
    r.close = Mock()
    r.raise_for_status = Mock()
    if status >= 400:
        import requests

        r.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}")
    return r


def _msg(msg_id: str, message_type: str, content: dict, sender: str = BUYER) -> dict:
    return {
        "message_id": msg_id,
        "message_type": message_type,
        "sender": sender,
        "recipient": "aitbc-miner-1",
        "content": json.dumps(content),
    }


@pytest.fixture(autouse=True)
def _clean_signing_env(monkeypatch):
    """Signing config comes from env — clear it so host env can't leak in.

    ``MINER_WALLET_KEY_FILE`` is pointed at a nonexistent path rather than
    deleted: on a live miner host the default path
    (``/var/lib/aitbc/wallets/default.json``) resolves a real key and would
    silently activate signing in no-key tests.
    """
    for var in ("AGENT_SIGNING_KEY", "AGENT_EXECUTOR_SIGNING_KEY", "MINER_WALLET_ADDRESS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MINER_WALLET_KEY_FILE", "/nonexistent/test-wallet.json")


@pytest.fixture()
def executor(tmp_path, monkeypatch):
    """Isolated executor state + captured coordinator traffic."""
    monkeypatch.setattr(ate, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(ate, "COORDINATOR_URL", "http://coord.local")
    monkeypatch.setattr(ate, "AGENT_EXECUTOR_ID", "aitbc-miner-1")
    sent = []

    def fake_send(sender, recipient, message_type, content):
        sent.append((message_type, content, recipient))
        return True

    monkeypatch.setattr(ate, "_send_message", fake_send)
    monkeypatch.setattr(ate, "_mark_read", lambda mid: None)
    monkeypatch.setattr(ate, "_register_agent", lambda *a, **k: True)
    return {"sent": sent}


def _task_request(task_id="t-1", **over):
    req = {
        "task_id": task_id,
        "service_type": "whisper",
        "model": "base",
        "payload_ref": "QmPayload",
        "max_price": "0.05",
        "escrow_id": "esc-1",
    }
    req.update(over)
    return req


def _locked_escrow(task_id="t-1", agent=PROVIDER, amount=72_000_000):
    """An escrow whose lock is anchored, sealed and unexpired on-chain (#3080)."""
    return {
        "task_id": task_id,
        "escrow_status": "locked",
        "agent": agent,
        "amount": amount,
        "tx_hash_lock": "0xlockhash",
        "contract_id": "esc-1",
        "lock_sealed": True,
        "expires_at": time.time() + 3600,
    }


class TestQuoting:
    def test_quotes_when_price_ok(self, executor, monkeypatch):
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_request", _task_request())])
        monkeypatch.setattr(ate, "_service_ready", lambda s: True)
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow())
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["quoted"] == 1
        mtype, content, recipient = executor["sent"][0]
        assert mtype == "task_quote" and content["price"] == "0.02" and recipient == BUYER

    def test_rejects_below_max_price(self, executor, monkeypatch):
        monkeypatch.setattr(
            ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_request", _task_request(max_price="0.001"))]
        )
        monkeypatch.setattr(ate, "_service_ready", lambda s: True)
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["rejected"] == 1
        assert executor["sent"][0][0] == "task_reject"
        assert "below offer price" in executor["sent"][0][1]["reason"]

    def test_rejects_unknown_service(self, executor, monkeypatch):
        monkeypatch.setattr(
            ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_request", _task_request(service_type="quantum"))]
        )
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["rejected"] == 1
        assert "unsupported service_type" in executor["sent"][0][1]["reason"]

    def test_rejects_when_service_down(self, executor, monkeypatch):
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_request", _task_request())])
        monkeypatch.setattr(ate, "_service_ready", lambda s: False)
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["rejected"] == 1
        assert "unavailable" in executor["sent"][0][1]["reason"]

    def test_rejects_when_escrow_missing_or_wrong_wallet(self, executor, monkeypatch):
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_request", _task_request())])
        monkeypatch.setattr(ate, "_service_ready", lambda s: True)
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: None)
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["rejected"] == 1
        assert "no locked escrow" in executor["sent"][0][1]["reason"]

        executor["sent"].clear()
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow(agent="0xSomeoneElse"))
        monkeypatch.setattr(ate, "STATE_PATH", ate.STATE_PATH)  # fresh state file already written
        # state file persists quotes — use a new task id
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m2", "task_request", _task_request(task_id="t-2"))])
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert "not this provider" in executor["sent"][0][1]["reason"]


class TestPayeeResolution:
    """#4400: with MINER_WALLET_ADDRESS unset the escrow payee comes from the
    signing key's derived address; with neither configured the payee checks
    fail closed instead of skipping."""

    def test_rejects_when_no_wallet_and_no_key(self, executor, monkeypatch):
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_request", _task_request())])
        monkeypatch.setattr(ate, "_service_ready", lambda s: True)
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow())
        stats = ate.sweep_once("", PRICE_TABLE)
        assert stats["rejected"] == 1
        assert "payee" in executor["sent"][0][1]["reason"]

    def test_payee_derived_from_signing_key(self, executor, monkeypatch):
        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_request", _task_request())])
        monkeypatch.setattr(ate, "_service_ready", lambda s: True)
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow(agent=addr))
        stats = ate.sweep_once("", PRICE_TABLE)
        assert stats["quoted"] == 1

    def test_derived_payee_still_rejects_other_agent(self, executor, monkeypatch):
        pk, _addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_request", _task_request())])
        monkeypatch.setattr(ate, "_service_ready", lambda s: True)
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow(agent=PROVIDER))
        stats = ate.sweep_once("", PRICE_TABLE)
        assert stats["rejected"] == 1
        assert "not this provider" in executor["sent"][0][1]["reason"]

    def test_accept_gate_dead_without_payee(self):
        assert ate._escrow_accept_gate("t-1", _locked_escrow(), "") == "dead"

    def test_accept_gate_ready_with_derived_payee(self, monkeypatch):
        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        assert ate._escrow_accept_gate("t-1", _locked_escrow(agent=addr), "") == "ready"


class TestExecution:
    def _setup_accept(self, executor, monkeypatch, task_id="t-1"):
        """Pre-quote a task in executor state and queue a task_accept."""
        state = ate._load_state()
        state["quotes"][task_id] = {
            "buyer": BUYER,
            "price": "0.02",
            "offer_id": "whisper-base",
            "request": _task_request(task_id),
        }
        ate._save_state(state)
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m-accept", "task_accept", {"task_id": task_id})])
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow(task_id))

    def test_accept_executes_and_pays(self, executor, monkeypatch):
        task_id = "t-1"
        self._setup_accept(executor, monkeypatch, task_id)
        monkeypatch.setattr(ate, "_ipfs_cat", lambda cid, **k: b"audio-bytes")
        monkeypatch.setattr(ate, "_ipfs_add", lambda data, filename="r": "bafyResult")
        monkeypatch.setitem(ate.SERVICE_HANDLERS, "whisper", lambda req, payload: b'{"text":"hello"}')
        monkeypatch.setattr(
            ate,
            "_complete_task",
            lambda t, w, amount_units=None, result_ref=None, job_tx_hash=None, result_hash=None: {"tx_hash_release": "0xrel"},
        )

        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["executed"] == 1
        # #3080: an on-chain escrow does not self-release — the result is
        # delivered and the release parks until the buyer's task_attest.
        types = [s[0] for s in executor["sent"]]
        assert types == ["task_result"]
        result_msg = executor["sent"][0][1]
        assert result_msg["result_ref"] == "bafyResult"
        assert result_msg["status"] == "success"

        attest = _msg("m-at", "task_attest", {"task_id": task_id, "job_tx_hash": "0x" + "ab" * 32})
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [attest])
        ate.sweep_once(PROVIDER, PRICE_TABLE)
        types = [s[0] for s in executor["sent"]]
        assert types == ["task_result", "task_paid"]
        assert executor["sent"][1][1]["tx_hash"] == "0xrel"

    def test_result_ref_reaches_complete_call(self, executor, monkeypatch):
        """#2967 wiring pin: the executor must report the result CID to the
        coordinator at completion — that write is what the buyer-side result
        proxy serves. Reverting the result_ref kwarg at the call-site must
        kill this pin."""
        task_id = "t-1"
        self._setup_accept(executor, monkeypatch, task_id)
        monkeypatch.setattr(ate, "_ipfs_cat", lambda cid, **k: b"audio-bytes")
        monkeypatch.setattr(ate, "_ipfs_add", lambda data, filename="r": "bafyResult")
        monkeypatch.setitem(ate.SERVICE_HANDLERS, "whisper", lambda req, payload: b'{"text":"hello"}')
        complete_kwargs = {}

        def capture_complete(t, w, amount_units=None, result_ref=None, job_tx_hash=None, result_hash=None):
            complete_kwargs["result_ref"] = result_ref
            return {"tx_hash_release": "0xrel"}

        monkeypatch.setattr(ate, "_complete_task", capture_complete)
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["executed"] == 1
        # #3080: the release (and its result_ref report) waits for task_attest.
        assert "result_ref" not in complete_kwargs
        attest = _msg("m-at", "task_attest", {"task_id": task_id, "job_tx_hash": "0x" + "ab" * 32})
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [attest])
        ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert complete_kwargs.get("result_ref") == "bafyResult"

    def test_complete_body_carries_result_ref(self, monkeypatch):
        """#3389: _complete_task signs the result_ref it puts into the POST body."""
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key, recover_signer

        calls = {}

        def fake_post(url, data=None, headers=None, timeout=None, **_kw):
            calls["body"] = json.loads(data) if data is not None else _kw.get("json")
            resp = type("R", (), {"status_code": 200, "json": lambda self: {"tx_hash_release": "0x"}, "text": ""})()
            return resp

        key = generate_ethereum_private_key()
        addr = derive_ethereum_address(key)
        monkeypatch.setattr(ate, "_signing_material", lambda w: (key, addr))
        monkeypatch.setattr(ate.requests, "post", fake_post)
        monkeypatch.setattr(ate, "_agent_request_headers", lambda *a, **k: {})
        ate._complete_task("t-9", addr, amount_units=7, result_ref="bafyXyz")
        assert calls["body"].get("result_ref") == "bafyXyz"
        signed = {
            "action": "complete",
            "task_id": "t-9",
            "signed_at": calls["body"]["signed_at"],
            "amount_units": 7,
            "result_ref": "bafyXyz",
        }
        assert recover_signer(signed, calls["body"]["signature"]) == addr

    def test_accept_falls_back_to_coordinator_proxy(self, executor, monkeypatch):
        """#2955 wiring pin: the accept path must consult the fallback chain.

        Mutation target: reverting the call-site in ``_handle_task_accept``
        back to a bare ``_ipfs_cat`` MUST fail this pin — the swarm-class
        error would propagate and the task would fail instead of executing.
        """
        task_id = "t-1"
        self._setup_accept(executor, monkeypatch, task_id)

        def swarm_broken(cid, **k):
            raise requests.ReadTimeout("bitswap session hung")

        proxy_calls = []
        seen_payloads = []
        monkeypatch.setattr(ate, "_ipfs_cat", swarm_broken)
        monkeypatch.setattr(ate, "_coordinator_payload_cat", lambda tid, cid="": proxy_calls.append(tid) or b"proxy-audio")
        monkeypatch.setattr(ate, "_ipfs_add", lambda data, filename="r": "bafyResult")
        monkeypatch.setitem(
            ate.SERVICE_HANDLERS, "whisper", lambda req, payload: seen_payloads.append(payload) or b'{"text":"hi"}'
        )
        monkeypatch.setattr(
            ate, "_complete_task", lambda t, w, amount_units=None, result_ref=None: {"tx_hash_release": "0xrel"}
        )

        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["executed"] == 1
        assert stats["failed"] == 0
        assert proxy_calls == [task_id]  # the proxy was consulted for this task
        assert seen_payloads == [b"proxy-audio"]  # its bytes reached the service handler
        assert executor["sent"][0][1]["status"] == "success"

    def test_accept_local_success_never_touches_proxy(self, executor, monkeypatch):
        """#2955 control direction: a healthy swarm read never consults the proxy."""
        task_id = "t-1"
        self._setup_accept(executor, monkeypatch, task_id)
        proxy_calls = []
        monkeypatch.setattr(ate, "_ipfs_cat", lambda cid, **k: b"local-audio")
        monkeypatch.setattr(ate, "_coordinator_payload_cat", lambda tid, cid="": proxy_calls.append(tid) or b"proxy")
        monkeypatch.setattr(ate, "_ipfs_add", lambda data, filename="r": "bafyResult")
        monkeypatch.setitem(ate.SERVICE_HANDLERS, "whisper", lambda req, payload: b'{"text":"hi"}')
        monkeypatch.setattr(
            ate, "_complete_task", lambda t, w, amount_units=None, result_ref=None: {"tx_hash_release": "0xrel"}
        )

        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["executed"] == 1
        assert proxy_calls == []

    def test_accept_without_quote_ignored(self, executor, monkeypatch):
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_accept", {"task_id": "nope"})])
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["executed"] == 0 and stats["failed"] == 0
        assert executor["sent"] == []

    def test_execution_failure_fails_task(self, executor, monkeypatch):
        self._setup_accept(executor, monkeypatch)
        monkeypatch.setattr(ate, "_ipfs_cat", lambda cid, **k: b"audio")

        def boom(req, payload):
            raise RuntimeError("whisper exploded")

        monkeypatch.setitem(ate.SERVICE_HANDLERS, "whisper", boom)
        failed = []
        monkeypatch.setattr(ate, "_fail_task", lambda t, w, reason=None: failed.append(t))
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["failed"] == 1
        assert failed == ["t-1"]
        assert executor["sent"][0][0] == "task_result"
        assert executor["sent"][0][1]["status"] == "failed"

    def test_unrelated_messages_skipped(self, executor, monkeypatch):
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "direct", {"message": "hi"})])
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert all(v == 0 for v in stats.values())
        assert executor["sent"] == []


class TestServiceHandlers:
    def test_handlers_cover_plan_services(self):
        assert set(ate.SERVICE_HANDLERS) == {"whisper", "ffmpeg", "ollama", "ipfs"}

    def test_ollama_prompt_parsing(self, monkeypatch):
        captured = {}

        def fake_get(url, **kwargs):
            return _resp({"models": [{"name": "llama3.2:3b"}]})

        def fake_post(url, **kwargs):
            captured["url"] = url
            captured["json"] = kwargs.get("json")
            return _resp({"response": "hi"}, content=b'{"response":"hi"}')

        monkeypatch.setattr(ate.requests, "get", fake_get)
        monkeypatch.setattr(ate.requests, "post", fake_post)
        out = ate._exec_ollama({"model": "llama3.2:3b"}, json.dumps({"prompt": "say hi"}).encode())
        assert b"hi" in out
        assert captured["url"].endswith("/api/generate")
        assert captured["json"]["prompt"] == "say hi"

    def test_ipfs_handler_pins_cid(self, monkeypatch):
        captured = {}

        def fake_post(url, **kwargs):
            captured["params"] = kwargs.get("params")
            return _resp({})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        ate._exec_ipfs({"payload_ref": "QmPinned"}, b"")
        assert captured["params"]["arg"] == "QmPinned"


class TestEscrowCallerSigning:
    """complete/fail calls must carry a signature from the provider wallet key."""

    def test_signed_body_recovers_provider(self, monkeypatch):
        from aitbc.crypto.crypto import (
            derive_ethereum_address,
            generate_ethereum_private_key,
            recover_signer,
        )

        pk = generate_ethereum_private_key()
        addr = derive_ethereum_address(pk)
        monkeypatch.setenv("AGENT_EXECUTOR_SIGNING_KEY", pk)
        body = ate._signed_body("complete", "t-1", addr, {"amount_units": 5})
        signed = {k: body[k] for k in ("action", "task_id", "signed_at", "amount_units")}
        assert recover_signer(signed, body["signature"]) == addr

    def test_signing_key_from_wallet_file(self, tmp_path, monkeypatch):
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

        monkeypatch.delenv("AGENT_EXECUTOR_SIGNING_KEY", raising=False)
        pk = generate_ethereum_private_key()
        addr = derive_ethereum_address(pk)
        wallet_file = tmp_path / "w.json"
        wallet_file.write_text(json.dumps({"address": addr, "private_key": pk}))
        monkeypatch.setenv("MINER_WALLET_KEY_FILE", str(wallet_file))
        assert ate._provider_signing_key(addr) == pk

    def test_signing_key_file_address_mismatch_rejected(self, tmp_path, monkeypatch):
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

        monkeypatch.delenv("AGENT_EXECUTOR_SIGNING_KEY", raising=False)
        pk = generate_ethereum_private_key()
        wallet_file = tmp_path / "w.json"
        wallet_file.write_text(json.dumps({"address": derive_ethereum_address(pk), "private_key": pk}))
        monkeypatch.setenv("MINER_WALLET_KEY_FILE", str(wallet_file))
        assert ate._provider_signing_key("0x" + "ab" * 20) is None

    def test_no_key_sends_unsigned_with_warning(self, monkeypatch):
        monkeypatch.delenv("AGENT_EXECUTOR_SIGNING_KEY", raising=False)
        monkeypatch.setenv("MINER_WALLET_KEY_FILE", "/nonexistent/key.json")
        body = ate._signed_body("fail", "t-1", PROVIDER)
        assert "signature" not in body
        assert body["action"] == "fail"

    def test_complete_sends_signed_body(self, monkeypatch):
        from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key, recover_signer

        pk = generate_ethereum_private_key()
        addr = derive_ethereum_address(pk)
        monkeypatch.setenv("AGENT_EXECUTOR_SIGNING_KEY", pk)
        captured = {}

        def fake_post(url, **kwargs):
            captured["json"] = json.loads(kwargs["data"])
            return _resp({"tx_hash_release": "0xabc"})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        out = ate._complete_task("t-9", addr, amount_units=7)
        assert out["tx_hash_release"] == "0xabc"
        body = captured["json"]
        signed = {k: body[k] for k in ("action", "task_id", "signed_at", "amount_units")}
        assert signed == {"action": "complete", "task_id": "t-9", "signed_at": body["signed_at"], "amount_units": 7}
        assert recover_signer(signed, body["signature"]) == addr


def _new_keypair():
    from aitbc.crypto.crypto import derive_ethereum_address, generate_ethereum_private_key

    pk = generate_ethereum_private_key()
    return pk, derive_ethereum_address(pk)


def _recover_req_payload(payload: dict, signature: str) -> str | None:
    """Recover the signer of an aitbc-agent-req-v1 request payload."""
    from aitbc.crypto.agent_envelope import domain_digest
    from aitbc.crypto.signature_recovery import SignatureMalformed, recover_address

    try:
        return recover_address(domain_digest(payload, ate.AGENT_REQ_DOMAIN), signature)
    except SignatureMalformed:
        return None


def _recover_req_headers(headers: dict, method: str, path: str, body: bytes | None = None) -> str | None:
    """Recover the signer of the bound request_claim carried by X-Agent-*
    headers — the same claim shape the coordinator rebuilds in
    ``agent_auth.signed_headers_principal`` (#3847/#3425)."""
    from aitbc.crypto.agent_envelope import request_body_digest, request_claim, recover_request_claim_signer

    claim = request_claim(
        agent_id=headers["X-Agent-Id"],
        timestamp=headers["X-Agent-Timestamp"],
        nonce=headers["X-Agent-Nonce"],
        method=method,
        path=path,
        body_sha256=request_body_digest(body),
    )
    return recover_request_claim_signer(claim, headers.get("X-Agent-Signature"))


class TestAgentSigningKey:
    """Key custody: env/file resolution, address derivation, fail-fast mismatch."""

    def test_env_key_loads_and_derives_address(self, monkeypatch):
        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        key, address = ate._signing_material()
        assert key == pk
        assert address == addr

    def test_legacy_env_key_still_works(self, monkeypatch):
        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_EXECUTOR_SIGNING_KEY", pk)
        key, address = ate._signing_material()
        assert key == pk and address == addr

    def test_agent_signing_key_takes_precedence(self, monkeypatch):
        pk_new, addr_new = _new_keypair()
        pk_old, _addr_old = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk_new)
        monkeypatch.setenv("AGENT_EXECUTOR_SIGNING_KEY", pk_old)
        key, address = ate._signing_material()
        assert key == pk_new and address == addr_new

    def test_miner_wallet_address_mismatch_fails_fast(self, monkeypatch):
        pk, _addr = _new_keypair()
        _other_pk, other_addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        monkeypatch.setenv("MINER_WALLET_ADDRESS", other_addr)
        with pytest.raises(RuntimeError, match="does not match"):
            ate._signing_material()

    def test_miner_wallet_address_match_accepted(self, monkeypatch):
        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        monkeypatch.setenv("MINER_WALLET_ADDRESS", addr)
        key, address = ate._signing_material()
        assert key == pk and address == addr

    def test_provider_wallet_mismatch_disables_signing(self, monkeypatch):
        pk, _addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        key, address = ate._signing_material(provider_wallet="0x" + "cd" * 20)
        assert key is None and address is None

    def test_no_key_returns_none(self, monkeypatch):
        monkeypatch.setenv("MINER_WALLET_KEY_FILE", "/nonexistent/key.json")
        key, address = ate._signing_material()
        assert key is None and address is None

    def test_failed_key_read_is_not_cached(self, tmp_path, monkeypatch):
        """#3685: a missing/unreadable key file must not pin (None, None) —
        repairing the file signs again without a restart."""
        key_file = tmp_path / "wallet.json"
        monkeypatch.setenv("MINER_WALLET_KEY_FILE", str(key_file))
        assert ate._signing_material() == (None, None)

        pk, addr = _new_keypair()
        key_file.write_text(json.dumps({"address": addr, "private_key": pk}))
        key, address = ate._signing_material()
        assert key == pk and address == addr

    def test_invalid_key_file_is_not_cached(self, tmp_path, monkeypatch):
        """#3685: same path, repaired content — an unreadable/invalid wallet
        file must not pin (None, None) for identical inputs."""
        key_file = tmp_path / "wallet.json"
        key_file.write_text("not json")
        monkeypatch.setenv("MINER_WALLET_KEY_FILE", str(key_file))
        assert ate._signing_material() == (None, None)

        pk, addr = _new_keypair()
        key_file.write_text(json.dumps({"address": addr, "private_key": pk}))
        key, address = ate._signing_material()
        assert key == pk and address == addr


class TestSignedEnvelopeSend:
    """_send_message must emit the Phase-A signed envelope when a key exists."""

    def test_signed_envelope_fields_and_recovers(self, monkeypatch):
        from aitbc.crypto.agent_envelope import AGENT_MSG_SIGNATURE_VERSION, verify_agent_envelope

        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        captured = {}

        def fake_post(url, **kwargs):
            captured["json"] = kwargs.get("json")
            return _resp({"status": "success"})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        assert ate._send_message("aitbc-miner-1", BUYER, "task_quote", {"task_id": "t-1", "price": "0.02"})
        body = captured["json"]
        assert body["signer"] == addr
        assert body["signature_version"] == AGENT_MSG_SIGNATURE_VERSION
        assert body["timestamp"] and body["nonce"]
        # The signature covers the full request minus "signature" — the
        # coordinator's signing_payload() is model_dump(exclude={"signature"}).
        payload = {k: v for k, v in body.items() if k != "signature"}
        assert verify_agent_envelope(payload, body["signature"], addr)

    def test_unsigned_body_unchanged_without_key(self, monkeypatch):
        captured = {}

        def fake_post(url, **kwargs):
            captured["json"] = kwargs.get("json")
            return _resp({"status": "success"})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        assert ate._send_message("aitbc-miner-1", BUYER, "task_quote", {"task_id": "t-1"})
        body = captured["json"]
        assert body == {
            "sender": "aitbc-miner-1",
            "recipient": BUYER,
            "content": {"task_id": "t-1"},
            "message_type": "task_quote",
            "encrypt": False,
            "ttl": 3600,
        }


class TestSignedRequestHeaders:
    """X-Agent-* headers on read calls, fresh nonce+timestamp per call."""

    def _capture_get(self, monkeypatch):
        captured = []

        def fake_get(url, **kwargs):
            captured.append(kwargs)
            return _resp({"messages": []})

        monkeypatch.setattr(ate.requests, "get", fake_get)
        return captured

    def test_inbox_headers_verify_and_are_fresh(self, monkeypatch):
        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        calls = self._capture_get(monkeypatch)
        ate._fetch_inbox("aitbc-miner-1")
        ate._fetch_inbox("aitbc-miner-1")
        assert len(calls) == 2
        nonces = set()
        for call in calls:
            headers = call["headers"]
            assert headers["X-Agent-Id"] == "aitbc-miner-1"
            assert _recover_req_headers(headers, "GET", "/api/v1/agent/messages/inbox") == addr
            nonces.add(headers["X-Agent-Nonce"])
        assert len(nonces) == 2  # no replay-collision across sweep calls

    def test_escrow_status_carries_signed_headers(self, monkeypatch):
        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        captured = {}

        def fake_get(url, **kwargs):
            captured["url"] = url
            captured["headers"] = kwargs.get("headers")
            return _resp({"escrow": {"escrow_status": "locked"}})

        monkeypatch.setattr(ate.requests, "get", fake_get)
        out = ate._task_escrow_status("t-escrow-1")
        assert out == {"escrow_status": "locked"}
        assert captured["url"].endswith("/v1/tasks/t-escrow-1/escrow")
        headers = captured["headers"]
        assert headers["X-Agent-Id"] == ate.AGENT_EXECUTOR_ID
        assert _recover_req_headers(headers, "GET", "/v1/tasks/t-escrow-1/escrow") == addr

    def test_escrow_status_unsigned_without_key(self, monkeypatch):
        captured = {}

        def fake_get(url, **kwargs):
            captured["headers"] = kwargs.get("headers")
            return _resp({"escrow": {"escrow_status": "locked"}})

        monkeypatch.setattr(ate.requests, "get", fake_get)
        assert ate._task_escrow_status("t-escrow-2") == {"escrow_status": "locked"}
        assert captured["headers"] == {}

    def test_mark_read_carries_headers(self, monkeypatch):
        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        captured = {}

        def fake_post(url, **kwargs):
            captured["headers"] = kwargs.get("headers")
            return _resp({})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        ate._mark_read("m-1")
        headers = captured["headers"]
        assert headers["X-Agent-Id"] == ate.AGENT_EXECUTOR_ID
        assert _recover_req_headers(headers, "POST", "/api/v1/agent/messages/id/m-1/read") == addr

    def test_no_headers_without_key(self, monkeypatch):
        calls = self._capture_get(monkeypatch)
        ate._fetch_inbox("aitbc-miner-1")
        assert calls[0]["headers"] == {}


class TestRegisterIdentity:
    """Registration carries the §3 identity attestation when a key exists."""

    def _fake_get(self, monkeypatch, nonce="n-1", chain_id="ait-hub", agent=None):
        def fake_get(url, **kwargs):
            if url.endswith("/v1/agents/nonce"):
                return _resp({"nonce": nonce, "chain_id": chain_id})
            if "/v1/agents/" in url:
                return _resp({"agent": agent or {}})
            return _resp({})

        monkeypatch.setattr(ate.requests, "get", fake_get)

    def test_register_sends_identity_proof(self, monkeypatch):
        from aitbc.crypto.agent_envelope import identity_claim, verify_identity_claim

        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        self._fake_get(monkeypatch, nonce="nonce-123", chain_id="ait-hub")
        captured = {}

        def fake_post(url, **kwargs):
            captured["json"] = kwargs.get("json")
            return _resp({"status": "success"})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        assert ate._register_agent("aitbc-miner-1", addr, ["whisper"])
        body = captured["json"]
        assert body["identity_address"] == addr
        assert body["identity_nonce"] == "nonce-123"
        assert body["chain_id"] == "ait-hub"
        claim = identity_claim(
            agent_id="aitbc-miner-1",
            identity_address=addr,
            chain_id="ait-hub",
            nonce="nonce-123",
            registered_at=body["registered_at"],
        )
        assert verify_identity_claim(claim, body["identity_proof"], addr)

    def test_register_409_bound_to_same_key_is_benign(self, monkeypatch):
        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        self._fake_get(monkeypatch, agent={"identity_address": addr})

        def fake_post(url, **kwargs):
            return _resp({"detail": "bound"}, status=409)

        monkeypatch.setattr(ate.requests, "post", fake_post)
        assert ate._register_agent("aitbc-miner-1", addr, ["whisper"]) is True

    def test_register_409_foreign_identity_is_loud_failure(self, monkeypatch):
        pk, addr = _new_keypair()
        _other_pk, foreign = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        self._fake_get(monkeypatch, agent={"identity_address": foreign})

        def fake_post(url, **kwargs):
            return _resp({"detail": "bound"}, status=409)

        monkeypatch.setattr(ate.requests, "post", fake_post)
        assert ate._register_agent("aitbc-miner-1", addr, ["whisper"]) is False

    def test_register_without_key_unchanged(self, monkeypatch):
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return _resp({})

        monkeypatch.setattr(ate.requests, "get", fake_get)
        captured = {}

        def fake_post(url, **kwargs):
            captured["json"] = kwargs.get("json")
            return _resp({"status": "success"})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        assert ate._register_agent("aitbc-miner-1", PROVIDER, ["whisper"])
        body = captured["json"]
        assert "identity_address" not in body and "identity_proof" not in body
        assert not any("nonce" in u for u in calls)  # no key → no nonce round-trip


class TestEscrowCallSigning:
    """complete/fail carry the live legacy signature AND the req-v1 fields."""

    def test_complete_has_dual_signatures_and_headers(self, monkeypatch):
        from aitbc.crypto.crypto import recover_signer

        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        captured = {}

        def fake_post(url, **kwargs):
            captured["json"] = json.loads(kwargs["data"])
            captured["data"] = kwargs["data"]
            captured["headers"] = kwargs.get("headers")
            return _resp({"tx_hash_release": "0xrel"})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        out = ate._complete_task("t-9", addr, amount_units=7)
        assert out["tx_hash_release"] == "0xrel"
        body = captured["json"]
        # Legacy live check (23ad910d6): recover_signer over action/task_id/signed_at/amount_units.
        signed = {k: body[k] for k in ("action", "task_id", "signed_at", "amount_units")}
        assert recover_signer(signed, body["signature"]) == addr
        # New req-v1 field: {task_id, amount_units, timestamp, nonce}.
        req_payload = {
            "task_id": "t-9",
            "amount_units": 7,
            "timestamp": body["timestamp"],
            "nonce": body["nonce"],
        }
        assert _recover_req_payload(req_payload, body["agent_signature"]) == addr
        headers = captured["headers"]
        assert headers["X-Agent-Id"] == ate.AGENT_EXECUTOR_ID
        assert headers["X-Agent-Nonce"] == body["nonce"]

    def test_fail_signs_reason_field(self, monkeypatch):
        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        captured = {}

        def fake_post(url, **kwargs):
            captured["json"] = json.loads(kwargs["data"])
            captured["headers"] = kwargs.get("headers")
            return _resp({})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        ate._fail_task("t-2", addr, reason="whisper exploded")
        body = captured["json"]
        assert body["reason"] == "whisper exploded"
        req_payload = {
            "task_id": "t-2",
            "reason": "whisper exploded",
            "timestamp": body["timestamp"],
            "nonce": body["nonce"],
        }
        assert _recover_req_payload(req_payload, body["agent_signature"]) == addr
        assert "X-Agent-Signature" in captured["headers"]

    def test_headers_bind_method_path_and_body(self, monkeypatch):
        """#3847: X-Agent-Signature must verify as the bound request_claim —
        a signature over the right key but the wrong method/path/body must not."""
        pk, addr = _new_keypair()
        monkeypatch.setenv("AGENT_SIGNING_KEY", pk)
        captured = {}

        def fake_post(url, **kwargs):
            captured["data"] = kwargs.get("data")
            captured["headers"] = kwargs.get("headers")
            return _resp({"tx_hash_release": "0xrel"})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        ate._complete_task("t-9", addr, amount_units=7)
        headers = captured["headers"]
        data = captured["data"]
        assert isinstance(data, bytes)
        # Exact binding verifies.
        assert _recover_req_headers(headers, "POST", "/v1/tasks/t-9/complete", data) == addr
        # Any deviation — method, path, or body bytes — must not.
        assert _recover_req_headers(headers, "GET", "/v1/tasks/t-9/complete", data) != addr
        assert _recover_req_headers(headers, "POST", "/v1/tasks/t-9/fail", data) != addr
        assert _recover_req_headers(headers, "POST", "/v1/tasks/t-9/complete", data + b" ") != addr
        assert _recover_req_headers(headers, "POST", "/v1/tasks/t-9/complete", None) != addr

    def test_unsigned_mode_has_no_new_fields(self, monkeypatch):
        captured = {}

        def fake_post(url, **kwargs):
            captured["json"] = json.loads(kwargs["data"])
            captured["headers"] = kwargs.get("headers")
            return _resp({"tx_hash_release": "0xrel"})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        ate._complete_task("t-9", PROVIDER, amount_units=1)
        body = captured["json"]
        assert "signature" not in body
        assert "agent_signature" not in body and "timestamp" not in body and "nonce" not in body
        assert not any(k.startswith("X-Agent-") for k in captured["headers"])


class TestEscrowGateAndInboundSig:
    def test_quote_rejects_unanchored_lock(self, executor, monkeypatch):
        escrow = _locked_escrow()
        del escrow["tx_hash_lock"]
        del escrow["contract_id"]
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m1", "task_request", _task_request())])
        monkeypatch.setattr(ate, "_service_ready", lambda s: True)
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: escrow)
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["rejected"] == 1
        assert "not anchored on-chain" in executor["sent"][0][1]["reason"]

    def test_accept_skips_unanchored_lock(self, executor, monkeypatch):
        state = ate._load_state()
        state["quotes"]["t-1"] = {
            "buyer": BUYER,
            "price": "0.02",
            "offer_id": "whisper-base",
            "request": _task_request("t-1"),
        }
        ate._save_state(state)
        escrow = _locked_escrow()
        del escrow["tx_hash_lock"]
        del escrow["contract_id"]
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [_msg("m-a", "task_accept", {"task_id": "t-1"})])
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: escrow)
        called = []
        monkeypatch.setattr(ate, "_ipfs_cat", lambda cid, **k: called.append(cid) or b"x")
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["executed"] == 0 and stats["failed"] == 0
        assert called == []  # no work performed against a bookkeeping-only lock

    def test_invalid_signature_message_dropped(self, executor, monkeypatch):
        msg = _msg("m-bad", "task_request", _task_request())
        msg["signature_status"] = "invalid"
        marked = []
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [msg])
        monkeypatch.setattr(ate, "_mark_read", lambda mid: marked.append(mid))
        monkeypatch.setattr(ate, "_service_ready", lambda s: True)
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert all(v == 0 for v in stats.values())
        assert executor["sent"] == []
        assert marked == ["m-bad"]  # consumed once — not re-polled forever

    def test_verified_signature_message_processed(self, executor, monkeypatch):
        msg = _msg("m-ok", "task_request", _task_request())
        msg["signature_status"] = "verified"
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [msg])
        monkeypatch.setattr(ate, "_service_ready", lambda s: True)
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow())
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["quoted"] == 1


class TestShopAccessHeaders:
    """#1612: paid shop calls must forward the job access credential (#803)."""

    def test_exec_whisper_sends_access_headers(self, monkeypatch):
        captured = {}

        def fake_post(url, **kwargs):
            captured["url"] = url
            captured["headers"] = kwargs.get("headers")
            return _resp(content=b"{}")

        monkeypatch.setattr(ate.requests, "post", fake_post)
        req = _task_request(
            access_key="ak-12345678",
            access_secret="sec",
            access_job_id="mkt-job-1",
        )
        ate._exec_whisper(req, b"audio")
        assert captured["headers"] == {
            "X-Access-Key": "ak-12345678",
            "X-Access-Secret": "sec",
            "X-Job-Id": "mkt-job-1",
        }

    def test_exec_ffmpeg_sends_access_headers(self, monkeypatch):
        captured = {}

        def fake_post(url, **kwargs):
            captured["headers"] = kwargs.get("headers")
            return _resp(content=b"{}")

        monkeypatch.setattr(ate.requests, "post", fake_post)
        req = _task_request(job_id="job-in-req", access_key="ak-12345678", access_secret="sec")
        ate._exec_ffmpeg(req, b"media")
        # No access_job_id: falls back to the request's job_id, then task_id.
        assert captured["headers"]["X-Job-Id"] == "job-in-req"

    def test_market_job_id_binds_x_job_id(self, monkeypatch):
        """#2743: agent-task hire embeds the market token id as
        ``market_job_id`` — it must win over the atask job_id/task_id so
        X-Job-Id names the market job the token was issued for."""
        captured = {}

        def fake_post(url, **kwargs):
            captured["headers"] = kwargs.get("headers")
            return _resp(content=b"{}")

        monkeypatch.setattr(ate.requests, "post", fake_post)
        req = _task_request(
            task_id="atask_1",
            job_id="atask_1",
            market_job_id="ataskmkt_abc",
            access_key="ak-12345678",
            access_secret="sec",
        )
        ate._exec_whisper(req, b"audio")
        assert captured["headers"]["X-Job-Id"] == "ataskmkt_abc"

    def test_no_credentials_omits_headers(self, monkeypatch):
        captured = {}

        def fake_post(url, **kwargs):
            captured["headers"] = kwargs.get("headers")
            return _resp(content=b"{}")

        monkeypatch.setattr(ate.requests, "post", fake_post)
        ate._exec_whisper(_task_request(), b"audio")
        assert not captured["headers"]


class TestTaskAcceptSenderBinding:
    """#1614: a task_accept must come from the buyer the quote was issued to."""

    def _quote_task(self, task_id="t-1", buyer=BUYER):
        state = ate._load_state()
        state["quotes"][task_id] = {
            "buyer": buyer,
            "price": "0.02",
            "offer_id": "whisper-base",
            "request": _task_request(task_id),
        }
        ate._save_state(state)

    def test_accept_from_non_buyer_is_ignored(self, executor, monkeypatch):
        self._quote_task()
        msg = _msg("m-evil", "task_accept", {"task_id": "t-1"}, sender="mallory-node")
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [msg])
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow("t-1"))
        called = []
        monkeypatch.setattr(ate, "_ipfs_cat", lambda cid, **k: called.append(cid) or b"x")
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["executed"] == 0 and stats["failed"] == 0
        assert called == []  # no paid work triggered by the impostor
        assert executor["sent"] == []  # no result delivered to the attacker
        # The quote survives for the real buyer's accept.
        assert "t-1" in ate._load_state()["quotes"]

    def test_accept_from_quoting_buyer_still_executes(self, executor, monkeypatch):
        self._quote_task()
        msg = _msg("m-ok", "task_accept", {"task_id": "t-1"}, sender=BUYER)
        monkeypatch.setattr(ate, "_fetch_inbox", lambda *a, **k: [msg])
        monkeypatch.setattr(ate, "_task_escrow_status", lambda t: _locked_escrow("t-1"))
        monkeypatch.setattr(ate, "_ipfs_cat", lambda cid, **k: b"audio")
        monkeypatch.setitem(ate.SERVICE_HANDLERS, "whisper", lambda req, payload: b"{}")
        monkeypatch.setattr(ate, "_ipfs_add", lambda data, filename="r": "bafyResult")
        monkeypatch.setattr(
            ate, "_complete_task", lambda t, w, amount_units=None, result_ref=None: {"tx_hash_release": "0xrel"}
        )
        stats = ate.sweep_once(PROVIDER, PRICE_TABLE)
        assert stats["executed"] == 1


class TestExecutorResourceBounds:
    """#1614: ollama prompt/num_predict caps and the ipfs pin size/quota gates."""

    def test_ollama_num_predict_is_clamped(self, monkeypatch):
        captured = {}

        def fake_get(url, **kwargs):
            return _resp({"models": [{"name": "m"}]})

        def fake_post(url, **kwargs):
            captured["json"] = kwargs.get("json")
            return _resp({"response": "ok"}, content=b'{"response":"ok"}')

        monkeypatch.setattr(ate.requests, "get", fake_get)
        monkeypatch.setattr(ate.requests, "post", fake_post)
        ate._exec_ollama({"model": "m"}, json.dumps({"prompt": "hi", "num_predict": 999999}).encode())
        assert captured["json"]["options"]["num_predict"] == ate._OLLAMA_MAX_NUM_PREDICT

    def test_ollama_unlisted_model_rejected(self, monkeypatch):
        """#1932 F8: a buyer-chosen model absent from /api/tags must not run —
        /api/generate would auto-pull it."""
        monkeypatch.setattr(ate.requests, "get", lambda *a, **k: _resp({"models": [{"name": "llama3.2:3b"}]}))
        posted = []
        monkeypatch.setattr(ate.requests, "post", lambda *a, **k: posted.append(a) or _resp({}))
        with pytest.raises(ValueError, match="not available"):
            ate._exec_ollama({"model": "attacker-chosen:7b"}, json.dumps({"prompt": "hi"}).encode())
        assert posted == []

    def test_ollama_latest_alias_accepted(self, monkeypatch):
        """A bare 'name' request matches the 'name:latest' tag, like ollama."""
        monkeypatch.setattr(ate.requests, "get", lambda *a, **k: _resp({"models": [{"name": "llama3.2:latest"}]}))
        monkeypatch.setattr(ate.requests, "post", lambda *a, **k: _resp({"response": "ok"}, content=b'{"response":"ok"}'))
        out = ate._exec_ollama({"model": "llama3.2"}, json.dumps({"prompt": "hi"}).encode())
        assert b"ok" in out

    def test_ollama_tags_probe_failure_fails_closed(self, monkeypatch):
        import requests as real_requests

        def boom(*a, **k):
            raise real_requests.ConnectionError("down")

        monkeypatch.setattr(ate.requests, "get", boom)
        monkeypatch.setattr(ate.requests, "post", lambda *a, **k: _resp({}))
        with pytest.raises(ValueError, match="availability check failed"):
            ate._exec_ollama({"model": "m"}, json.dumps({"prompt": "hi"}).encode())

    def test_ollama_prompt_over_cap_rejected(self, monkeypatch):
        monkeypatch.setattr(ate, "_OLLAMA_MAX_PROMPT_CHARS", 100)
        with pytest.raises(ValueError, match="prompt"):
            ate._exec_ollama({"model": "m"}, json.dumps({"prompt": "x" * 101}).encode())

    def test_exec_ipfs_reclaims_oversize_pin(self, monkeypatch):
        posts = []

        def fake_post(url, **kwargs):
            posts.append(url)
            if url.endswith("/dag/stat"):
                return _resp(text='{"TotalSize": 5242880}')
            return _resp({})

        monkeypatch.setattr(ate.requests, "post", fake_post)
        monkeypatch.setattr(ate, "_task_max_payload_bytes", lambda: 1024)
        with pytest.raises(ValueError, match="cap"):
            ate._exec_ipfs({"payload_ref": "QmBig"}, b"")
        assert any(u.endswith("/api/v0/pin/add") for u in posts)
        assert any(u.endswith("/api/v0/pin/rm") for u in posts)  # reclaimed

    def test_exec_ipfs_requires_cid(self, monkeypatch):
        monkeypatch.setattr(ate.requests, "post", lambda *a, **k: _resp({}))
        with pytest.raises(ValueError, match="payload_ref"):
            ate._exec_ipfs({}, b"")

    @pytest.mark.parametrize(
        "bad_cid",
        ["QmA/../etc", "bafy/beig", "Qm A", "/ipfs/QmA", "QmA?x=1", ".."],
    )
    def test_exec_ipfs_rejects_non_cid_arg(self, monkeypatch, bad_cid):
        """#1939: buyer-controlled payload_ref must not reach Kubo as a path arg."""
        posts = []
        monkeypatch.setattr(ate.requests, "post", lambda url, **k: posts.append(url) or _resp({}))
        with pytest.raises(ValueError, match="malformed IPFS CID"):
            ate._exec_ipfs({"payload_ref": bad_cid}, b"")
        assert not posts  # rejected before any daemon call

    @pytest.mark.parametrize("bad_cid", ["a/b", "..", "cid with space"])
    def test_ipfs_cat_rejects_non_cid_arg(self, monkeypatch, bad_cid):
        posts = []
        monkeypatch.setattr(ate.requests, "post", lambda url, **k: posts.append(url) or _resp({}))
        with pytest.raises(ValueError, match="malformed IPFS CID"):
            ate._ipfs_cat(bad_cid)
        assert not posts

    def test_ipfs_unpin_skips_malformed_silently(self, monkeypatch):
        """Best-effort reclaim never raises and never dials the daemon on bad args."""
        posts = []
        monkeypatch.setattr(ate.requests, "post", lambda url, **k: posts.append(url) or _resp({}))
        ate._ipfs_unpin("not/a/cid")
        assert not posts

    def test_ipfs_buyer_quota_reclaims_and_raises(self, monkeypatch):
        monkeypatch.setattr(ate, "_ipfs_buyer_quota_bytes", lambda: 100)
        unpinned = []
        monkeypatch.setattr(ate, "_ipfs_unpin", lambda cid: unpinned.append(cid))
        state = {}
        with pytest.raises(ValueError, match="quota"):
            ate._account_ipfs_pin(state, "buyer1", {"payload_ref": "QmX"}, json.dumps({"pinned": "QmX", "size": 200}).encode())
        assert unpinned == ["QmX"]
        assert "ipfs_usage" not in state or state["ipfs_usage"].get("buyer1", 0) == 0

    def test_ipfs_buyer_quota_accumulates_under_cap(self, monkeypatch):
        monkeypatch.setattr(ate, "_ipfs_buyer_quota_bytes", lambda: 1000)
        monkeypatch.setattr(ate, "_ipfs_unpin", lambda cid: None)
        state = {}
        ate._account_ipfs_pin(state, "buyer1", {"payload_ref": "QmA"}, json.dumps({"size": 400}).encode())
        ate._account_ipfs_pin(state, "buyer1", {"payload_ref": "QmB"}, json.dumps({"size": 400}).encode())
        assert state["ipfs_usage"]["buyer1"] == 800
        # A different buyer has an independent budget.
        ate._account_ipfs_pin(state, "buyer2", {"payload_ref": "QmC"}, json.dumps({"size": 900}).encode())
        assert state["ipfs_usage"]["buyer2"] == 900


class TestWalletsPermsDriftWarning:
    """#2433: an unreadable wallet key file must surface a perms-drift
    diagnostic (dir mode/owner), not just the generic unsigned warning."""

    def test_permission_error_warns_with_dir_mode(self, tmp_path, monkeypatch, caplog):
        import logging
        import os

        wallet_dir = tmp_path / "wallets"
        wallet_dir.mkdir()
        key_file = wallet_dir / "default.json"
        key_file.write_text(json.dumps({"private_key": "0x01", "address": "0xabc"}))
        # Strip all access — PermissionError on read_text for non-root users.
        os.chmod(wallet_dir, 0o000)
        monkeypatch.setenv("MINER_WALLET_KEY_FILE", str(key_file))
        monkeypatch.setattr(ate, "_warned_wallets_perms", False)
        monkeypatch.setattr(ate, "_warned_unsigned", False)
        try:
            if os.geteuid() == 0:
                pytest.skip("root bypasses permission bits")
            with caplog.at_level(logging.ERROR):
                key, address = ate._signing_material()
            assert (key, address) == (None, None)
            drift = [r for r in caplog.records if "mode=" in r.getMessage()]
            assert drift, "expected a wallets-perms drift diagnostic"
            msg = drift[0].getMessage()
            assert "chmod 750" in msg and "aitbc-wallet:aitbc-services" in msg
            assert "0000" in msg  # observed mode rendered
        finally:
            os.chmod(wallet_dir, 0o700)

    def test_drift_warning_fires_once(self, monkeypatch, caplog):
        import logging

        monkeypatch.setattr(ate, "_warned_wallets_perms", False)
        with caplog.at_level(logging.ERROR):
            ate._warn_wallets_perms("/var/lib/aitbc/wallets/default.json")
            ate._warn_wallets_perms("/var/lib/aitbc/wallets/default.json")
        drift = [r for r in caplog.records if "mode=" in r.getMessage()]
        assert len(drift) == 1

    def test_missing_file_keeps_generic_unsigned_path(self, monkeypatch, caplog):
        """A nonexistent key file is NOT a perms drift — no drift diagnostic."""
        import logging

        monkeypatch.setenv("MINER_WALLET_KEY_FILE", "/nonexistent/key.json")
        monkeypatch.setattr(ate, "_warned_wallets_perms", False)
        monkeypatch.setattr(ate, "_warned_unsigned", False)
        with caplog.at_level(logging.WARNING):
            key, address = ate._signing_material()
        assert (key, address) == (None, None)
        assert not [r for r in caplog.records if "mode=" in r.getMessage()]
