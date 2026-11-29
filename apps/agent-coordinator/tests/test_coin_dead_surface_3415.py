"""#3415 pin: the retired coin-path helpers must stay deleted.

The row removed dead code — ``ws_budget_allows``/``agent_db_granted_since``
(no production caller; the latter also failed OPEN returning 0 on an
unreadable ledger), the test-only ``_record_coin_request``/
``_record_claiming_coin_request`` writers, the unused ``TRANSACTION_FEE``
constant, and their ``agent_stream`` re-exports. A plain deletion is
mutation-negative: restoring the names changes no asserted behavior, which
is exactly what the Validator bounced. These pins fail while any retired
name still exists on the module surface, so the deletion itself is covered.
"""

from agent_app.services import coin_request_policy
from agent_app.websocket import agent_stream, agent_stream_coins


def test_retired_policy_helpers_stay_deleted():
    assert not hasattr(coin_request_policy, "ws_budget_allows")
    assert not hasattr(coin_request_policy, "agent_db_granted_since")


def test_retired_ws_writers_and_fee_constant_stay_deleted():
    for module in (agent_stream_coins, agent_stream):
        assert not hasattr(module, "_record_coin_request")
        assert not hasattr(module, "_record_claiming_coin_request")
        assert not hasattr(module, "TRANSACTION_FEE")
