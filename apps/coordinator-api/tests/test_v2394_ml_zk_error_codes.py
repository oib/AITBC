import pytest

from coordinator_api.contexts.zk_applications.services.zk_proofs import zk_proof_service


@pytest.mark.parametrize("name", ["ml_inference_verification", "ml_training_verification", "modular_ml_components"])
def test_retired_ml_circuits_cannot_be_reached_via_generic_api(client, name):
    assert name not in zk_proof_service.circuits
    assert name not in client.get("/v1/zk/info").json()["available_circuits"]
    prove = client.post("/v1/zk/generate", json={"circuit_name": name, "inputs": {}})
    assert prove.status_code == 400, prove.text
    verify = client.post("/v1/zk/verify", json={"circuit_name": name, "proof": {}, "public_signals": ["1"]})
    assert verify.status_code == 200, verify.text
    assert verify.json()["verified"] is False
    assert verify.json()["computation_correct"] is False
