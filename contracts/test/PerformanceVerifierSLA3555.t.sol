// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract PV3555Token is ERC20 {
    constructor() ERC20("T", "T") { _mint(msg.sender, 1e24); }
}

/// Minimal AIPowerRental stand-in: PerformanceVerifier only ever calls
/// getRentalAgreement, needing provider + price.
contract PV3555MockRental {
    address public immutable provider;
    uint256 public immutable price;

    constructor(address _provider, uint256 _price) {
        provider = _provider;
        price = _price;
    }

    function getRentalAgreement(uint256)
        external
        view
        returns (
            uint256, address, address, uint256, uint256, uint256, uint256,
            uint256, uint8, string memory, uint256, bytes32
        )
    {
        return (0, provider, address(0), 0, price, 0, 0, 0, 0, "", 0, bytes32(0));
    }
}

/// #3555 pins: PerformanceVerifier never evaluated the SLA — withinSLA and
/// score stayed false/0 forever, calculateReward always returned 0,
/// calculatePenalty always charged, SLA-violating response times could not
/// even be submitted, per-agreement slaParameters were never read, and
/// _updateProviderHistory was never called.
contract PerformanceVerifierSLA3555Test is Test {
    PV3555Token token;
    ZKReceiptVerifier zk;
    PerformanceVerifier pv;
    PV3555MockRental rental;
    address provider = makeAddr("provider");
    address oracle = makeAddr("oracle");

    uint256 constant PRICE = 100e18;

    function setUp() public {
        token = new PV3555Token();
        zk = new ZKReceiptVerifier();
        rental = new PV3555MockRental(provider, PRICE);
        pv = new PerformanceVerifier(address(zk), address(new Groth16Verifier()), address(rental));
        pv.authorizeOracle(oracle, 100);
    }

    function _submitAndVerify(
        uint256 agreementId,
        uint256 rt,
        uint256 acc,
        uint256 avail
    ) internal returns (uint256 id) {
        vm.prank(provider);
        id = pv.submitPerformance(
            agreementId, rt, acc, avail, 1, 1, 1, 1, "zk", "g16"
        );
        // The ZK stub always reverts -> Pending; the oracle attests accuracy.
        (,,, PerformanceVerifier.VerificationStatus st,,) = pv.getPerformanceMetricsStatus(id);
        assertTrue(st == PerformanceVerifier.VerificationStatus.Pending);
        vm.prank(oracle);
        pv.verifyPerformance(id, true, "ok");
    }

    function _withinSLA(uint256 id) internal view returns (bool v) {
        (,,,,,,,,,,, bool w) = pv.getPerformanceMetrics(id);
        v = w;
    }

    function _score(uint256 id) internal view returns (uint256 v) {
        (,,,,,,,,,, uint256 s, bool w) = pv.getPerformanceMetrics(id);
        v = s;
    }

    // Globals: maxResponseTime 5000, minAccuracy 90, minAvailability 95.

    function test_SlaCompliantVerificationScoresAndRewards() public {
        uint256 id = _submitAndVerify(1, 1000, 95, 97);

        assertTrue(_withinSLA(id), "compliant metrics must verify within SLA");
        // score = (95 + 97 + 100) / 3 = 97 (rt <= bound -> rtScore 100)
        assertEq(_score(id), 97);

        // reward = 2% of price + 5% rt bonus (1000*2 < 5000); acc 95 is not > 95
        assertEq(pv.calculateReward(id), (PRICE * 200) / 10000 + (PRICE * 500) / 10000);
        assertEq(pv.calculatePenalty(id), 0);

        // Stored amounts match the views and provider history was updated.
        (,,, PerformanceVerifier.VerificationStatus st, uint256 pen, uint256 rew) = pv.getPerformanceMetricsStatus(id);
        assertTrue(st == PerformanceVerifier.VerificationStatus.Verified);
        assertEq(pen, 0);
        assertEq(rew, pv.calculateReward(id));

        PerformanceVerifier.PerformanceHistory memory h = pv.getProviderHistory(provider);
        assertEq(h.totalVerifications, 1);
        assertEq(h.successfulVerifications, 1);
        assertEq(h.currentStreak, 1);
        assertEq(h.bestStreak, 1);
    }

    function test_SlaViolatingVerificationPenalizes() public {
        // accuracy 50 < 90 -> violation; rt 4000 in bounds.
        uint256 id = _submitAndVerify(1, 4000, 50, 99);

        assertFalse(_withinSLA(id));
        assertEq(pv.calculateReward(id), 0);

        // base 5% + severe-accuracy 10% (50 + 10 < 90)
        assertEq(pv.calculatePenalty(id), (PRICE * 500) / 10000 + (PRICE * 1000) / 10000);

        PerformanceVerifier.PerformanceHistory memory h = pv.getProviderHistory(provider);
        assertEq(h.totalVerifications, 1);
        assertEq(h.successfulVerifications, 0);
        assertEq(h.currentStreak, 0);
    }

    /// Headline: an SLA-violating (but submittable) response time must be
    /// recordable — the old code used maxResponseTime as BOTH the SLA
    /// threshold and the submission bound, so 8000ms reverted outright.
    function test_SlaViolatingResponseTimeIsSubmittable() public {
        uint256 id = _submitAndVerify(1, 8000, 95, 97);

        assertFalse(_withinSLA(id), "8000ms exceeds the 5000ms SLA bound");
        // severe-response penalty only above 2x the bound (10000ms)
        assertEq(pv.calculatePenalty(id), (PRICE * 500) / 10000);
        assertEq(pv.calculateReward(id), 0);
    }

    /// Per-agreement slaParameters must actually be read: agreement 2 gets
    /// minAccuracy 80 — metrics that fail the global 90 bar but pass the
    /// agreement bar verify within SLA.
    function test_PerAgreementSlaOverridesGlobals() public {
        pv.setSLAParameters(2, 5000, 80, 90, 0, 0, 0);
        uint256 id = _submitAndVerify(2, 1500, 85, 92);

        assertTrue(_withinSLA(id), "agreement SLA (acc>=80) must beat the global 90");
        assertGt(pv.calculateReward(id), 0);
    }

    /// Owner sets minAccuracy below 10: the old `minAccuracy - 10` underflow
    /// made calculatePenalty revert instead of returning a penalty. The
    /// violation here comes from availability (50 < 95) so the record is
    /// still SLA-failing under the lowered accuracy bar.
    function test_LowMinAccuracyDoesNotUnderflowPenalty() public {
        pv.updatePerformanceThreshold(PerformanceVerifier.MetricType.Accuracy, 5);
        uint256 id = _submitAndVerify(1, 4000, 50, 50);
        assertFalse(_withinSLA(id));
        // Must not revert; base penalty only (rt/acc add no severe bonus).
        assertEq(pv.calculatePenalty(id), (PRICE * 500) / 10000);
    }
}
