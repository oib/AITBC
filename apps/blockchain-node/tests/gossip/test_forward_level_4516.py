"""#4516: message_forward journal level is env-gated, defaulting to DEBUG.

Per-message forward chatter was the fleet's largest noise source on the
proposer (1034 lines/2h on hub). INFO had been chosen deliberately for
req-5 cross-node reconstruction — but reconstruction is episodic debugging
while the volume is permanent, so the level is operator-flippable and
quiet by default.
"""

from __future__ import annotations

import aitbc_chain.gossip.backends.mesh as mesh


def test_default_level_is_debug(monkeypatch):
    monkeypatch.delenv("AITBC_GOSSIP_FORWARD_LEVEL", raising=False)
    assert mesh._message_forward_level() == "debug"


def test_env_flips_to_info_for_reconstruction(monkeypatch):
    monkeypatch.setenv("AITBC_GOSSIP_FORWARD_LEVEL", "info")
    assert mesh._message_forward_level() == "info"


def test_emitter_uses_the_gate():
    """The emission site must pass the gated level — regression guard against
    a hardcoded _level creeping back in."""
    import inspect

    src = inspect.getsource(mesh)
    forward_idx = src.index('"message_forward"')
    window = src[forward_idx : forward_idx + 400]
    assert "_level=_message_forward_level()" in window
    # lifecycle events (subscribe_*, peer_publish_*) legitimately keep their
    # hardcoded levels — they are low-frequency by nature
