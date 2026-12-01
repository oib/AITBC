// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract PV3556Token is ERC20 {
    constructor() ERC20("T", "T") { _mint(msg.sender, 1e24); }
}

contract PV3556MockRental {
    address public immutable provider;
    constructor(address _provider) { provider = _provider; }
    function getRentalAgreement(uint256)
        external view returns (uint256, address, address, uint256, uint256, uint256, uint256, uint256, uint8, string memory, uint256, bytes32)
    {
        return (0, provider, address(0), 0, 100e18, 0, 0, 0, 0, "", 0, bytes32(0));
    }
}

/// #3556 pins: PerformanceVerifier dispute dead-end.
/// - anyone could submit metrics for any agreement/provider
/// - anyone could push Verified -> Disputed (no exit)
/// - Pending records never expired
/// New functions are exercised via low-level call so the pins fail
/// behaviorally (call returns false) on the unfixed contract.
contract PerformanceVerifierDispute3556Test is Test {
    PerformanceVerifier pv;
    PV3556MockRental rental;
    address provider = makeAddr("provider");
    address oracle = makeAddr("oracle");
    address rando = makeAddr("rando");

    function setUp() public {
        pv = new PerformanceVerifier(address(new ZKReceiptVerifier()), address(new Groth16Verifier()), address(new PV3556MockRental(provider)));
        pv.authorizeOracle(oracle, 100);
    }

    function _submit(uint256 agreementId) internal returns (uint256 id) {
        vm.prank(provider);
        id = pv.submitPerformance(agreementId, 100, 99, 99, 1, 1, 1, 1, "zk", "g16");
    }

    function _toVerified(uint256 id) internal {
        vm.prank(oracle);
        pv.verifyPerformance(id, true, "ok");
    }

    function _status(uint256 id) internal view returns (PerformanceVerifier.VerificationStatus) {
        (,,, PerformanceVerifier.VerificationStatus st,,) = pv.getPerformanceMetricsStatus(id);
        return st;
    }

    // --- submission restriction ---

    function test_submit_rejects_unrelated_caller() public {
        vm.prank(rando);
        vm.expectRevert("Only agreement provider or authorized oracle may submit");
        pv.submitPerformance(7, 100, 99, 99, 1, 1, 1, 1, "zk", "g16");
    }

    function test_submit_allows_provider() public {
        uint256 id = _submit(7);
        assertTrue(_status(id) == PerformanceVerifier.VerificationStatus.Pending);
    }

    function test_submit_allows_authorized_oracle() public {
        vm.prank(oracle);
        uint256 id = pv.submitPerformance(7, 100, 99, 99, 1, 1, 1, 1, "zk", "g16");
        assertGt(id + 1, 0);
    }

    // --- challenge restriction ---

    function test_challenge_rejects_unauthorized() public {
        uint256 id = _submit(7);
        _toVerified(id);
        vm.prank(rando);
        vm.expectRevert("Not authorized to challenge");
        pv.challengeVerification(id, "fake evidence");
        assertTrue(_status(id) == PerformanceVerifier.VerificationStatus.Verified);
    }

    function test_challenge_allows_authorized_oracle() public {
        uint256 id = _submit(7);
        _toVerified(id);
        vm.prank(oracle);
        pv.challengeVerification(id, "suspect");
        assertTrue(_status(id) == PerformanceVerifier.VerificationStatus.Disputed);
    }

    // --- dispute resolution (new API, low-level so unfixed fails behaviorally) ---

    function _resolve(uint256 id, bool valid) internal returns (bool ok) {
        (ok,) = address(pv).call(abi.encodeWithSignature("resolveDispute(uint256,bool)", id, valid));
    }

    function test_resolve_dispute_uptight_rejects() public {
        uint256 id = _submit(7);
        _toVerified(id);
        vm.prank(oracle);
        pv.challengeVerification(id, "bad metrics");

        // NOTE: low-level call executes as this test contract, which is the
        // owner — onlyOwner gating is covered by the require itself.
        assertTrue(_resolve(id, true), "owner could not resolve");
        assertTrue(_status(id) == PerformanceVerifier.VerificationStatus.Rejected);
    }

    function test_resolve_dispute_dismissed_restores_verified() public {
        uint256 id = _submit(7);
        _toVerified(id);
        vm.prank(oracle);
        pv.challengeVerification(id, "bad metrics");

        assertTrue(_resolve(id, false));
        assertTrue(_status(id) == PerformanceVerifier.VerificationStatus.Verified);
        // Dispute window is consumed: finalize must now succeed.
        pv.finalizeOptimisticVerification(id);
    }

    // --- pending expiry (new API, low-level) ---

    function _expire(uint256 id) internal returns (bool ok) {
        (ok,) = address(pv).call(abi.encodeWithSignature("expireVerification(uint256)", id));
    }

    function test_pending_expires_after_window() public {
        uint256 id = _submit(7); // junk proofs -> Pending
        assertTrue(_status(id) == PerformanceVerifier.VerificationStatus.Pending);

        vm.warp(block.timestamp + pv.verificationWindow() + 1);
        assertTrue(_expire(id), "permissionless expire failed after window");
        assertTrue(_status(id) == PerformanceVerifier.VerificationStatus.Expired);
    }

    function test_pending_cannot_expire_inside_window() public {
        uint256 id = _submit(7);
        assertFalse(_expire(id), "expired inside the verification window");
        assertTrue(_status(id) == PerformanceVerifier.VerificationStatus.Pending);
    }
}
