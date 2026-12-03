"""MEM-BRIDGE-METRICS-RESIDUAL (#3915): the "other" balance bucket must sum.

``_update_bridge_metrics`` built ``balances`` with a dict comprehension
keyed by ``metric_chain_label(chain_id)`` — two or more unconfigured
chain ids collapsed to ``"other"`` with last-write-wins, so the
``bridge_total_locked_amount{chain_id="other"}`` gauge under-reported
total locked funds. The pending-count path two lines up already summed
via ``.get()+1``; the balance path now does the same.
"""

from __future__ import annotations

from aitbc_chain.metrics import bridge_total_locked_amount
from aitbc_chain.rpc.bridge import _update_bridge_metrics


class _StubTransfer:
    source_chain = "bc-2.test"


class _StubBridge:
    def list_pending_transfers(self):
        return []

    def get_bridge_balance(self):
        # Two distinct unconfigured chains must aggregate into "other",
        # not overwrite each other.
        return {"bc-2.test": 5, "attacker-chain-a": 3, "attacker-chain-b": 4}


def test_other_balance_bucket_sums_unconfigured_chains() -> None:
    _update_bridge_metrics(_StubBridge())

    assert bridge_total_locked_amount.labels(chain_id="bc-2.test", token="default")._value.get() == 5.0
    assert bridge_total_locked_amount.labels(chain_id="other", token="default")._value.get() == 7.0
    # No series may exist under the raw attacker strings.
    assert bridge_total_locked_amount.labels(chain_id="attacker-chain-a", token="default")._value.get() == 0.0
    assert bridge_total_locked_amount.labels(chain_id="attacker-chain-b", token="default")._value.get() == 0.0
