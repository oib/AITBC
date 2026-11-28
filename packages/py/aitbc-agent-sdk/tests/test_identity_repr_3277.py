"""#3277: AgentIdentity's default repr must not leak the private key.

``AgentIdentity.private_key`` holds the unencrypted RSA private-key PEM.
The dataclass's generated ``__repr__`` included every field, so ``print``/
``logging`` of an identity — or of anything displaying it — wrote the key
to scrollback, journals, and log aggregation. The field is now
``repr=False``; ``Agent.to_dict`` already whitelists fields and never
serialises the key, and these pins keep both properties honest.
"""

from __future__ import annotations

import dataclasses
import json

from aitbc_agent.agent import AgentIdentity


def _identity() -> AgentIdentity:
    return AgentIdentity(
        id="agent-1",
        name="test-agent",
        address="0xabc",
        public_key="-----BEGIN PUBLIC KEY-----\nfake\n-----END PUBLIC KEY-----\n",
        private_key="-----BEGIN PRIVATE KEY-----\nZmFrZS1rZXk=\n-----END PRIVATE KEY-----\n",
    )


def test_repr_does_not_contain_private_key() -> None:
    text = repr(_identity())
    assert "PRIVATE KEY" not in text
    assert "ZmFrZS1rZXk=" not in text
    # The non-secret fields still show — repr=False hides only the key.
    assert "agent-1" in text and "test-agent" in text


def test_str_and_format_also_hide_the_key() -> None:
    identity = _identity()
    assert "PRIVATE KEY" not in str(identity)
    assert "PRIVATE KEY" not in f"{identity}"


def test_dataclass_fields_still_carry_the_key() -> None:
    # repr=False is display-only — the real value stays on the instance and
    # signing still works (real-key coverage lives in test_agent_sdk.py).
    from aitbc_agent.agent import Agent

    agent = Agent.create(
        name="repr-pin",
        agent_type="general",
        capabilities={"compute_type": "inference"},
    )
    assert agent.identity.private_key.startswith("-----BEGIN PRIVATE KEY-----")
    assert agent.identity.sign_message({"ping": 1})


def test_agent_to_dict_never_serialises_the_key() -> None:
    """The blessed serialisation path stays clean: Agent.to_dict whitelists
    fields and must never grow a private_key entry — pin it against the
    real PEM the identity carries."""
    from aitbc_agent.agent import Agent

    agent = Agent.create(
        name="repr-pin",
        agent_type="general",
        capabilities={"compute_type": "inference"},
    )
    assert "PRIVATE KEY" in agent.identity.private_key  # sanity: real PEM present
    d = agent.to_dict()
    assert "private_key" not in d
    assert "PRIVATE KEY" not in json.dumps(d)
    # And the dataclass field itself declares repr=False.
    field_obj = next(f for f in dataclasses.fields(AgentIdentity) if f.name == "private_key")
    assert field_obj.repr is False
