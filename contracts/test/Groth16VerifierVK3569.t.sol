// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";

/// #3569 pins: Groth16Verifier.sol embedded a verification key that matches
/// no committed circuit key, so a proof from the receipt_public circuit the
/// coordinator prover actually uses (apps/zk-circuits/receipt_public_0001.zkey)
/// could never verify on-chain. The fixture below is a REAL proof generated
/// with snarkjs groth16 fullProve against that zkey:
///   input  = { receiptHash: poseidon4([11,22,33,44]), receipt: [11,22,33,44] }
///   wasm   = apps/zk-circuits/receipt_public_js/receipt_public.wasm
///   zkey   = apps/zk-circuits/receipt_public_0001.zkey
///   vk     = apps/zk-circuits/receipt_public_js/verification_key.json
/// snarkjs groth16 verify accepts it; the regenerated verifier must too.
contract Groth16VerifierVK3569Test is Test {
    // pi_a (G1)
    uint256 constant PA0 = 13132495123994131102429652801364255828734741013159468643378648770653585996013;
    uint256 constant PA1 = 2764636919982290067697691595193630058355652173558010285176988949533307200535;

    // pi_b (G2) — snarkjs JSON order swapped per the standard
    // snarkjs->solidity recipe (docs/contracts/ZK-VERIFICATION.md).
    uint256 constant PB00 = 625419057414732937107483406367058004513551439752064254018059471067502418346;
    uint256 constant PB01 = 6098448654056649999146965206236240970171224135596591145838902621957864162307;
    uint256 constant PB10 = 4062208864306699558256736541373754451993981288991265055623633984291766461466;
    uint256 constant PB11 = 17039147463649999895525392298813874691232769246766608490178754683410600594554;

    // pi_c (G1)
    uint256 constant PC0 = 5015832792542250702478825561465071270495542867913271432471005856724161589036;
    uint256 constant PC1 = 15886472373678959405299043302732100610561871245021864093257329291366785361585;

    // publicSignals = [receiptHash]
    uint256 constant RECEIPT_HASH = 892186346135591473514326967241417002306161842691218350396912214216622742682;

    function _proof()
        internal
        pure
        returns (
            uint[2] memory a,
            uint[2][2] memory b,
            uint[2] memory c,
            uint[1] memory signals
        )
    {
        a = [PA0, PA1];
        b = [[PB00, PB01], [PB10, PB11]];
        c = [PC0, PC1];
        signals = [RECEIPT_HASH];
    }

    function test_GeneratedVerifierAcceptsRealReceiptProof() public {
        Groth16Verifier verifier = new Groth16Verifier();
        (uint[2] memory a, uint[2][2] memory b, uint[2] memory c, uint[1] memory signals) = _proof();
        assertTrue(
            verifier.verifyProof(a, b, c, signals),
            "receipt_public proof must verify against the regenerated VK"
        );
    }

    function test_ZkReceiptVerifierAcceptsRealReceiptProof() public {
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        (uint[2] memory a, uint[2][2] memory b, uint[2] memory c, uint[1] memory signals) = _proof();
        assertTrue(
            zkv.verifyReceiptProof(a, b, c, signals),
            "ZKReceiptVerifier.verifyReceiptProof must accept the real receipt_public proof"
        );
    }

    function test_RealProofRejectsWrongPublicSignal() public {
        Groth16Verifier verifier = new Groth16Verifier();
        (uint[2] memory a, uint[2][2] memory b, uint[2] memory c,) = _proof();
        uint[1] memory wrongSignals = [uint256(keccak256("not-the-receipt-hash"))];
        assertFalse(
            verifier.verifyProof(a, b, c, wrongSignals),
            "the same proof under a different public signal must not verify"
        );
    }
}
