// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/security/Pausable.sol";
import "./ZKReceiptVerifier.sol";
import "./Groth16Verifier.sol";
import "./AIPowerRental.sol";

/**
 * @title Performance Verifier
 * @dev Advanced performance verification contract with ZK proofs and oracle integration
 * @notice Verifies AI service performance metrics and enforces SLA compliance
 */
contract PerformanceVerifier is Ownable, ReentrancyGuard, Pausable {

    // State variables
    ZKReceiptVerifier public zkVerifier;
    Groth16Verifier public groth16Verifier;
    AIPowerRental public aiPowerRental;

    uint256 public verificationCounter;
    uint256 public minResponseTime = 100; // 100ms minimum
    // #3555: maxResponseTime is an SLA threshold (with per-agreement
    // overrides), NOT a submission bound — submissions are sanity-bounded
    // by maxSubmittableResponseTime so an SLA-violating response can still
    // be recorded and penalised.
    uint256 public maxResponseTime = 5000; // 5 seconds SLA default
    uint256 public maxSubmittableResponseTime = 60000; // 60s submission sanity bound
    uint256 public minAccuracy = 90; // 90% minimum accuracy
    uint256 public minAvailability = 95; // 95% minimum availability
    uint256 public verificationWindow = 3600; // 1 hour verification window
    uint256 public penaltyPercentage = 500; // 5% penalty in basis points
    uint256 public rewardPercentage = 200; // 2% reward in basis points

    // Optimistic Rollup / Dispute variables
    uint256 public disputeWindow = 3600; // 1 hour dispute window before execution is final
    mapping(uint256 => uint256) public verificationFinalizedAt;


    // Structs
    struct PerformanceMetrics {
        uint256 verificationId;
        uint256 agreementId;
        address provider;
        uint256 responseTime;
        uint256 accuracy;
        uint256 availability;
        uint256 computePower;
        uint256 throughput;
        uint256 memoryUsage;
        uint256 energyEfficiency;
        uint256 score;
        bool withinSLA;
        uint256 timestamp;
        bytes32 zkProof;
        bytes32 groth16Proof;
        VerificationStatus status;
        uint256 penaltyAmount;
        uint256 rewardAmount;
        // #3554: finalize is one-shot — set when the dispute window closes
        // and rewards/penalties are applied.
        bool finalized;
    }

    struct SLAParameters {
        uint256 maxResponseTime;
        uint256 minAccuracy;
        uint256 minAvailability;
        uint256 _newValue;
        uint256 maxMemoryUsage;
        uint256 minEnergyEfficiency;
        bool isActive;
        uint256 lastUpdated;
    }

    struct OracleData {
        address oracleAddress;
        uint256 lastUpdateTime;
        bool isAuthorized;
        uint256 reputationScore;
        uint256 totalReports;
        uint256 accurateReports;
    }

    struct PerformanceHistory {
        uint256 totalVerifications;
        uint256 successfulVerifications;
        uint256 averageResponseTime;
        uint256 averageAccuracy;
        uint256 averageAvailability;
        uint256 lastVerificationTime;
        uint256 currentStreak;
        uint256 bestStreak;
    }

    // Enums
    enum VerificationStatus {
        Submitted,
        Pending,
        Verified,
        Rejected,
        Expired,
        Disputed
    }

    enum MetricType {
        ResponseTime,
        Accuracy,
        Availability,
        ComputePower,
        Throughput,
        MemoryUsage,
        EnergyEfficiency
    }

    // Mappings
    // internal: the flattened auto-getter exceeds the ABI encoder stack
    // (>=14 return values) without the optimizer; use getPerformanceMetrics().
    mapping(uint256 => PerformanceMetrics) internal performanceMetrics;
    mapping(uint256 => SLAParameters) public slaParameters;
    mapping(address => OracleData) public oracles;
    mapping(address => PerformanceHistory) public providerHistory;
    mapping(uint256 => uint256[]) public agreementVerifications;
    mapping(address => uint256[]) public providerVerifications;
    mapping(bytes32 => uint256) public proofToVerification;

    // Arrays for authorized oracles
    address[] public authorizedOracles;

    // Events
    event PerformanceSubmitted(
        uint256 indexed verificationId,
        uint256 indexed agreementId,
        address indexed provider,
        uint256 responseTime,
        uint256 accuracy,
        uint256 availability
    );

    event PerformanceVerified(
        uint256 indexed verificationId,
        bool withinSLA,
        uint256 penaltyAmount,
        uint256 rewardAmount
    );

    event VerificationFinalized(uint256 indexed verificationId, bool rewarded);

    event PerformanceRejected(
        uint256 indexed verificationId,
        string reason,
        bytes32 invalidProof
    );

    event SLAParametersUpdated(
        uint256 indexed agreementId,
        uint256 maxResponseTime,
        uint256 minAccuracy,
        uint256 minAvailability
    );

    event OracleAuthorized(
        address indexed oracle,
        uint256 reputationScore
    );

    event OracleRevoked(
        address indexed oracle,
        string reason
    );

    event OracleReportSubmitted(
        address indexed oracle,
        uint256 indexed verificationId,
        bool accurate
    );

    event PenaltyApplied(
        uint256 indexed agreementId,
        address indexed provider,
        uint256 penaltyAmount
    );

    event RewardIssued(
        uint256 indexed agreementId,
        address indexed provider,
        uint256 rewardAmount
    );

    event VerificationChallenged(uint256 indexed verificationId, address indexed challenger, string challengeData);
    event VerificationResolved(uint256 indexed verificationId, bool challengeValid, VerificationStatus outcome);
    event VerificationExpired(uint256 indexed verificationId);
    event PerformanceThresholdUpdated(
        MetricType indexed metricType,
        uint256 oldValue,
        uint256 newValue
    );

    // Modifiers
    modifier onlyAuthorizedOracle() {
        require(oracles[msg.sender].isAuthorized, "Not authorized oracle");
        _;
    }

    modifier verificationExists(uint256 _verificationId) {
        require(_verificationId < verificationCounter, "Verification does not exist");
        _;
    }

    modifier validStatus(uint256 _verificationId, VerificationStatus _requiredStatus) {
        require(performanceMetrics[_verificationId].status == _requiredStatus, "Invalid verification status");
        _;
    }

    modifier withinVerificationWindow(uint256 _timestamp) {
        require(block.timestamp - _timestamp <= verificationWindow, "Verification window expired");
        _;
    }

    // Constructor
    constructor(
        address _zkVerifier,
        address _groth16Verifier,
        address _aiPowerRental
    ) {
        zkVerifier = ZKReceiptVerifier(_zkVerifier);
        groth16Verifier = Groth16Verifier(_groth16Verifier);
        aiPowerRental = AIPowerRental(_aiPowerRental);
        verificationCounter = 0;
    }

    /**
     * @dev Submits performance metrics for verification
     * @param _agreementId ID of the rental agreement
     * @param _responseTime Response time in milliseconds
     * @param _accuracy Accuracy percentage (0-100)
     * @param _availability Availability percentage (0-100)
     * @param _computePower Compute power utilized
     * @param _throughput Throughput in requests per second
     * @param _memoryUsage Memory usage in MB
     * @param _energyEfficiency Energy efficiency score
     * @param _zkProof Zero-knowledge proof for performance verification
     * @param _groth16Proof Groth16 proof for additional verification
     */
    function submitPerformance(
        uint256 _agreementId,
        uint256 _responseTime,
        uint256 _accuracy,
        uint256 _availability,
        uint256 _computePower,
        uint256 _throughput,
        uint256 _memoryUsage,
        uint256 _energyEfficiency,
        bytes memory _zkProof,
        bytes memory _groth16Proof
    ) external nonReentrant whenNotPaused returns (uint256) {
        require(_responseTime >= minResponseTime && _responseTime <= maxSubmittableResponseTime, "Invalid response time");
        require(_accuracy <= 100, "Invalid accuracy");
        require(_availability <= 100, "Invalid availability");

        // Get agreement details
        (, address agreementProvider, , , , , , , , , , ) = aiPowerRental.getRentalAgreement(_agreementId);
        require(agreementProvider != address(0), "Invalid agreement");
        // #3556: anyone could previously submit metrics for any agreement —
        // the record's provider is taken from the agreement, so a third
        // party could mint "Verified" history for a provider that never
        // reported. Only the agreement's provider or an authorized oracle
        // may submit.
        require(
            msg.sender == agreementProvider || oracles[msg.sender].isAuthorized,
            "Only agreement provider or authorized oracle may submit"
        );

        uint256 verificationId = verificationCounter++;

        performanceMetrics[verificationId] = PerformanceMetrics({
            verificationId: verificationId,
            agreementId: _agreementId,
            provider: agreementProvider,
            responseTime: _responseTime,
            accuracy: _accuracy,
            availability: _availability,
            computePower: _computePower,
            throughput: _throughput,
            memoryUsage: _memoryUsage,
            energyEfficiency: _energyEfficiency,
            score: 0,
            withinSLA: false,
            timestamp: block.timestamp,
            zkProof: keccak256(_zkProof),
            groth16Proof: keccak256(_groth16Proof),
            status: VerificationStatus.Submitted,
            penaltyAmount: 0,
            rewardAmount: 0,
            finalized: false
        });

        agreementVerifications[_agreementId].push(verificationId);
        providerVerifications[agreementProvider].push(verificationId);
        proofToVerification[keccak256(_zkProof)] = verificationId;

        emit PerformanceSubmitted(
            verificationId,
            _agreementId,
            agreementProvider,
            _responseTime,
            _accuracy,
            _availability
        );

        // Auto-verify if proofs are valid
        if (_verifyProofs(_zkProof, _groth16Proof, verificationId)) {
            _verifyPerformance(verificationId);
        } else {
            performanceMetrics[verificationId].status = VerificationStatus.Pending;
        }

        return verificationId;
    }

    /**
     * @dev Verifies performance metrics (oracle verification)
     * @param _verificationId ID of the verification
     * @param _accurate Whether the metrics are accurate
     * @param _additionalData Additional verification data
     */
    function verifyPerformance(
        uint256 _verificationId,
        bool _accurate,
        string memory _additionalData
    ) external onlyAuthorizedOracle verificationExists(_verificationId) validStatus(_verificationId, VerificationStatus.Pending) {
        PerformanceMetrics storage metrics = performanceMetrics[_verificationId];

        require(block.timestamp - metrics.timestamp <= verificationWindow, "Verification window expired");

        // Update oracle statistics
        OracleData storage oracle = oracles[msg.sender];
        oracle.totalReports++;
        if (_accurate) {
            oracle.accurateReports++;
        }
        oracle.lastUpdateTime = block.timestamp;

        if (_accurate) {
            _verifyPerformance(_verificationId);
        } else {
            metrics.status = VerificationStatus.Rejected;
            emit PerformanceRejected(_verificationId, _additionalData, metrics.zkProof);
        }

        emit OracleReportSubmitted(msg.sender, _verificationId, _accurate);
    }

    /**
     * @dev Sets SLA parameters for an agreement
     * @param _agreementId ID of the agreement
     * @param _maxResponseTime Maximum allowed response time
     * @param _minAccuracy Minimum required accuracy
     * @param _minAvailability Minimum required availability
     * @param __newValue Minimum required compute power
     * @param _maxMemoryUsage Maximum allowed memory usage
     * @param _minEnergyEfficiency Minimum energy efficiency
     */
    function setSLAParameters(
        uint256 _agreementId,
        uint256 _maxResponseTime,
        uint256 _minAccuracy,
        uint256 _minAvailability,
        uint256 __newValue,
        uint256 _maxMemoryUsage,
        uint256 _minEnergyEfficiency
    ) external onlyOwner {
        slaParameters[_agreementId] = SLAParameters({
            maxResponseTime: _maxResponseTime,
            minAccuracy: _minAccuracy,
            minAvailability: _minAvailability,
            _newValue: __newValue,
            maxMemoryUsage: _maxMemoryUsage,
            minEnergyEfficiency: _minEnergyEfficiency,
            isActive: true,
            lastUpdated: block.timestamp
        });

        emit SLAParametersUpdated(
            _agreementId,
            _maxResponseTime,
            _minAccuracy,
            _minAvailability
        );
    }

    /**
     * @dev Authorizes an oracle
     * @param _oracle Address of the oracle
     * @param _reputationScore Initial reputation score
     */
    function authorizeOracle(address _oracle, uint256 _reputationScore) external onlyOwner {
        require(_oracle != address(0), "Invalid oracle address");
        require(!oracles[_oracle].isAuthorized, "Oracle already authorized");

        oracles[_oracle] = OracleData({
            oracleAddress: _oracle,
            lastUpdateTime: block.timestamp,
            isAuthorized: true,
            reputationScore: _reputationScore,
            totalReports: 0,
            accurateReports: 0
        });

        // Re-authorization after a revoke must not list the address twice:
        // getAuthorizedOracles filters on isAuthorized, so a duplicate
        // entry would pass the filter and be returned twice (#3557).
        bool alreadyListed;
        for (uint256 i = 0; i < authorizedOracles.length; i++) {
            if (authorizedOracles[i] == _oracle) {
                alreadyListed = true;
                break;
            }
        }
        if (!alreadyListed) {
            authorizedOracles.push(_oracle);
        }

        emit OracleAuthorized(_oracle, _reputationScore);
    }

    /**
     * @dev Revokes oracle authorization
     * @param _oracle Address of the oracle
     * @param _reason Reason for revocation
     */
    function revokeOracle(address _oracle, string memory _reason) external onlyOwner {
        require(oracles[_oracle].isAuthorized, "Oracle not authorized");

        oracles[_oracle].isAuthorized = false;

        emit OracleRevoked(_oracle, _reason);
    }

    /**
     * @dev Updates performance thresholds
     * @param _metricType Type of metric
     * @param _newValue New threshold value
     */
    function updatePerformanceThreshold(MetricType _metricType, uint256 _newValue) external onlyOwner {
        uint256 oldValue;

        if (_metricType == MetricType.ResponseTime) {
            oldValue = maxResponseTime;
            maxResponseTime = _newValue;
        } else if (_metricType == MetricType.Accuracy) {
            oldValue = minAccuracy;
            minAccuracy = _newValue;
        } else if (_metricType == MetricType.Availability) {
            oldValue = minAvailability;
            minAvailability = _newValue;
        } else {
            revert("Invalid metric type");
        }

        emit PerformanceThresholdUpdated(_metricType, oldValue, _newValue);
    }

    /**
     * @dev Calculates penalty for SLA violation
     * @param _verificationId ID of the verification
     */
    function calculatePenalty(uint256 _verificationId)
        external
        view
        verificationExists(_verificationId)
        returns (uint256)
    {
        PerformanceMetrics memory metrics = performanceMetrics[_verificationId];
        return _calcPenalty(metrics, _effectiveSLA(metrics.agreementId));
    }

    /**
     * @dev Calculates reward for exceeding SLA
     * @param _verificationId ID of the verification
     */
    function calculateReward(uint256 _verificationId)
        external
        view
        verificationExists(_verificationId)
        returns (uint256)
    {
        PerformanceMetrics memory metrics = performanceMetrics[_verificationId];
        return _calcReward(metrics, _effectiveSLA(metrics.agreementId));
    }

    /**
     * @dev Returns the performance metrics record for a verification (core fields).
     * @param _verificationId The verification ID
     *
     * §5.6: PerformanceMetrics has 17 fields, exceeding the EVM stack depth
     * in coverage mode (no via_ir). Split into two view functions.
     */
    function getPerformanceMetrics(uint256 _verificationId)
        external
        view
        returns (
            uint256 verificationId,
            uint256 agreementId,
            address provider,
            uint256 responseTime,
            uint256 accuracy,
            uint256 availability,
            uint256 computePower,
            uint256 throughput,
            uint256 memoryUsage,
            uint256 energyEfficiency,
            uint256 score,
            bool withinSLA
        )
    {
        PerformanceMetrics storage m = performanceMetrics[_verificationId];
        return (
            m.verificationId,
            m.agreementId,
            m.provider,
            m.responseTime,
            m.accuracy,
            m.availability,
            m.computePower,
            m.throughput,
            m.memoryUsage,
            m.energyEfficiency,
            m.score,
            m.withinSLA
        );
    }

    /**
     * @dev Returns the proof/status/amount fields of a performance verification.
     * @param _verificationId The verification ID
     */
    function getPerformanceMetricsStatus(uint256 _verificationId)
        external
        view
        returns (
            uint256 timestamp,
            bytes32 zkProof,
            bytes32 groth16Proof,
            VerificationStatus status,
            uint256 penaltyAmount,
            uint256 rewardAmount
        )
    {
        PerformanceMetrics storage m = performanceMetrics[_verificationId];
        return (
            m.timestamp,
            m.zkProof,
            m.groth16Proof,
            m.status,
            m.penaltyAmount,
            m.rewardAmount
        );
    }

    /**
     * @dev Gets performance history for a provider
     * @param _provider Address of the provider
     */
    function getProviderHistory(address _provider)
        external
        view
        returns (PerformanceHistory memory)
    {
        return providerHistory[_provider];
    }

    /**
     * @dev Gets all verifications for an agreement
     * @param _agreementId ID of the agreement
     */
    function getAgreementVerifications(uint256 _agreementId)
        external
        view
        returns (uint256[] memory)
    {
        return agreementVerifications[_agreementId];
    }

    /**
     * @dev Gets all verifications for a agreement.provider
     * @param _provider Address of the provider
     */
    function getProviderVerifications(address _provider)
        external
        view
        returns (uint256[] memory)
    {
        return providerVerifications[_provider];
    }

    /**
     * @dev Gets oracle information
     * @param _oracle Address of the oracle
     */
    function getOracleInfo(address _oracle)
        external
        view
        returns (OracleData memory)
    {
        return oracles[_oracle];
    }

    /**
     * @dev Gets all authorized oracles
     */
    function getAuthorizedOracles()
        external
        view
        returns (address[] memory)
    {
        address[] memory activeOracles = new address[](authorizedOracles.length);
        uint256 activeCount = 0;

        for (uint256 i = 0; i < authorizedOracles.length; i++) {
            if (oracles[authorizedOracles[i]].isAuthorized) {
                activeOracles[activeCount] = authorizedOracles[i];
                activeCount++;
            }
        }

        // Create correctly sized array and copy elements
        address[] memory result = new address[](activeCount);
        for (uint256 i = 0; i < activeCount; i++) {
            result[i] = activeOracles[i];
        }

        return result;
    }

    // Internal functions

    function _verifyProofs(
        bytes memory _zkProof,
        bytes memory _groth16Proof,
        uint256 _verificationId
    ) internal view returns (bool) {
        PerformanceMetrics memory metrics = performanceMetrics[_verificationId];

        // The ZK stub reverts unconditionally (#1100) — catch it into
        // false so submissions land Pending rather than reverting the
        // caller. The old groth16Valid=true placeholder is gone; nothing
        // on this path can produce true.
        // #3522: try/catch does not catch return-data decode failures —
        // empty/short returndata would revert the caller. Low-level
        // staticcall + length check treats malformed returndata as false.
        (bool callOk, bytes memory ret) = address(zkVerifier).staticcall(
            abi.encodeWithSignature(
                "verifyPerformanceProof(uint256,uint256,uint256,uint256,uint256,bytes)",
                metrics.agreementId,
                metrics.responseTime,
                metrics.accuracy,
                metrics.availability,
                metrics.computePower,
                _zkProof
            )
        );
        // Raw-word compare, not abi.decode(bool): a malformed word that is
        // neither 0 nor 1 would make the decode itself revert. Only the
        // canonical true encoding counts.
        return callOk && ret.length >= 32 && abi.decode(ret, (bytes32)) == bytes32(uint256(1));
    }

function verifyPerformanceProof(
        uint256 agreementId,
        uint256 responseTime,
        uint256 accuracy,
        uint256 availability,
        uint256 computePower,
        bytes memory zkProof
    ) external pure returns (bool valid) {
        // No performance-proof circuit exists (#1100) — revert so no gate
        // can treat arbitrary bytes as verified.
        revert("performance proof verifier not implemented");
    }

    /// @dev The SLA in force for an agreement: per-agreement parameters when
    ///      setSLAParameters marked them active (zero fields fall back to the
    ///      globals — a partially written record must not zero the bar),
    ///      otherwise the contract-wide thresholds (#3555).
    struct EffectiveSLA {
        uint256 maxResponseTime;
        uint256 minAccuracy;
        uint256 minAvailability;
        uint256 maxMemoryUsage;
        uint256 minEnergyEfficiency;
    }

    function _effectiveSLA(uint256 _agreementId) internal view returns (EffectiveSLA memory s) {
        SLAParameters storage p = slaParameters[_agreementId];
        s.maxResponseTime = p.isActive && p.maxResponseTime != 0 ? p.maxResponseTime : maxResponseTime;
        s.minAccuracy = p.isActive && p.minAccuracy != 0 ? p.minAccuracy : minAccuracy;
        s.minAvailability = p.isActive && p.minAvailability != 0 ? p.minAvailability : minAvailability;
        s.maxMemoryUsage = p.isActive ? p.maxMemoryUsage : 0;
        s.minEnergyEfficiency = p.isActive ? p.minEnergyEfficiency : 0;
    }

    function _metricsWithinSLA(PerformanceMetrics memory m, EffectiveSLA memory sla) internal pure returns (bool) {
        if (m.responseTime > sla.maxResponseTime) return false;
        if (m.accuracy < sla.minAccuracy) return false;
        if (m.availability < sla.minAvailability) return false;
        if (sla.maxMemoryUsage != 0 && m.memoryUsage > sla.maxMemoryUsage) return false;
        if (sla.minEnergyEfficiency != 0 && m.energyEfficiency < sla.minEnergyEfficiency) return false;
        return true;
    }

    /// @dev Composite 0-100 score: accuracy and availability contribute their
    ///      percent values; response time scores 100 at/below the SLA bound
    ///      and decays linearly to 0 at twice the bound (#3555).
    function _performanceScore(PerformanceMetrics memory m, EffectiveSLA memory sla) internal pure returns (uint256) {
        uint256 rtScore;
        if (sla.maxResponseTime != 0) {
            if (m.responseTime <= sla.maxResponseTime) {
                rtScore = 100;
            } else if (m.responseTime < sla.maxResponseTime * 2) {
                rtScore = 100 - ((m.responseTime - sla.maxResponseTime) * 100) / sla.maxResponseTime;
            }
        }
        return (m.accuracy + m.availability + rtScore) / 3;
    }

    function _calcPenalty(PerformanceMetrics memory metrics, EffectiveSLA memory sla) internal view returns (uint256) {
        if (metrics.withinSLA) {
            return 0;
        }

        // Get agreement details to calculate penalty amount
        (, , , , uint256 agreementPrice, , , , , , , ) = aiPowerRental.getRentalAgreement(metrics.agreementId);

        // Penalty based on severity of violation
        uint256 penaltyAmount = (agreementPrice * penaltyPercentage) / 10000;

        // Additional penalties for severe violations — comparisons are
        // written overflow/underflow-safe (#3555: minAccuracy - 10 used to
        // revert whenever the owner set minAccuracy < 10).
        if (metrics.responseTime > sla.maxResponseTime * 2) {
            penaltyAmount += (agreementPrice * 1000) / 10000; // Additional 10%
        }

        if (metrics.accuracy + 10 < sla.minAccuracy) {
            penaltyAmount += (agreementPrice * 1000) / 10000; // Additional 10%
        }

        return penaltyAmount;
    }

    function _calcReward(PerformanceMetrics memory metrics, EffectiveSLA memory sla) internal view returns (uint256) {
        if (!metrics.withinSLA) {
            return 0;
        }

        // Get agreement details
        (, , , , uint256 agreementPrice, , , , , , , ) = aiPowerRental.getRentalAgreement(metrics.agreementId);

        // Reward based on performance quality
        uint256 rewardAmount = (agreementPrice * rewardPercentage) / 10000;

        // Additional rewards for exceptional performance
        if (metrics.responseTime * 2 < sla.maxResponseTime) {
            rewardAmount += (agreementPrice * 500) / 10000; // Additional 5%
        }

        if (metrics.accuracy > sla.minAccuracy + 5) {
            rewardAmount += (agreementPrice * 500) / 10000; // Additional 5%
        }

        return rewardAmount;
    }

    function _verifyPerformance(uint256 _verificationId) internal {
        PerformanceMetrics storage metrics = performanceMetrics[_verificationId];

        // #3555: actually evaluate the SLA — per-agreement parameters with
        // global fallbacks — and record the score, amounts and provider
        // history the PerformanceVerified event always reported as zero.
        EffectiveSLA memory sla = _effectiveSLA(metrics.agreementId);
        metrics.withinSLA = _metricsWithinSLA(metrics, sla);
        metrics.score = _performanceScore(metrics, sla);
        metrics.penaltyAmount = _calcPenalty(metrics, sla);
        metrics.rewardAmount = _calcReward(metrics, sla);
        _updateProviderHistory(metrics.provider, metrics.withinSLA);

        // Setup optimistic rollup finalization time
        verificationFinalizedAt[_verificationId] = block.timestamp + disputeWindow;

        // #3554: score and SLA verdict are computed once, here, so finalize
        // never compares an unset score — the evaluation above (#3555) is the
        // computation; the legacy inline block it replaced is dropped in this
        // composition.
        metrics.status = VerificationStatus.Verified;

        emit PerformanceVerified(_verificationId, metrics.withinSLA, metrics.penaltyAmount, metrics.rewardAmount);
    }

    /**
     * @dev Finalizes an optimistic verification after the dispute window has passed
     * @param _verificationId ID of the verification
     */
    function finalizeOptimisticVerification(uint256 _verificationId) external verificationExists(_verificationId) whenNotPaused {
        PerformanceMetrics storage metrics = performanceMetrics[_verificationId];
        require(metrics.status == VerificationStatus.Verified, "Verification not in verified status");
        require(!metrics.finalized, "Verification already finalized");
        require(block.timestamp >= verificationFinalizedAt[_verificationId], "Dispute window still open");

        metrics.finalized = true;

        // Get agreement details for reward/penalty
        (, address agreementProvider, , , , , , , , , , ) = aiPowerRental.getRentalAgreement(metrics.agreementId);

        // Branch on the SLA verdict computed at verification time (#3554:
        // one-shot, computed not unset). withinSLA is the authoritative
        // verdict under #3555 — it applies the per-agreement SLA parameters
        // per metric, where the composite score compared against an
        // accuracy-only threshold could reward an accuracy violation whose
        // availability/response-time scores pulled the composite up.
        bool rewarded = metrics.withinSLA;
        if (rewarded) {
            _rewardProvider(agreementProvider, metrics.agreementId);
        } else {
            _penalizeProvider(agreementProvider, metrics.agreementId);
        }
        emit VerificationFinalized(_verificationId, rewarded);
    }

    /**
     * @dev Challenge an optimistic verification within the dispute window
     * @param _verificationId ID of the verification
     * @param _challengeData Evidence of invalid performance
     */
    function challengeVerification(uint256 _verificationId, string memory _challengeData) external verificationExists(_verificationId) {
        PerformanceMetrics storage metrics = performanceMetrics[_verificationId];
        require(metrics.status == VerificationStatus.Verified, "Verification not in verified status");
        require(block.timestamp < verificationFinalizedAt[_verificationId], "Dispute window closed");
        // #3556: anyone could push a Verified record into Disputed — a
        // status with no exit — griefing the provider's finalized rewards.
        // Challenges are restricted to authorized parties (oracles) or the
        // owner; resolveDispute below is the exit.
        require(
            oracles[msg.sender].isAuthorized || msg.sender == owner(),
            "Not authorized to challenge"
        );

        metrics.status = VerificationStatus.Disputed;
        emit VerificationChallenged(_verificationId, msg.sender, _challengeData);
    }

    /**
     * @dev Resolve a disputed verification (#3556). Disputed had no exit:
     * a successful challenge froze the record forever. The owner arbitrates:
     * a valid challenge rejects the record; a dismissed one restores Verified
     * and treats the dispute window as consumed so finalizeOptimisticVerification
     * can run immediately.
     * @param _verificationId ID of the disputed verification
     * @param _challengeValid True if the challenge was upheld
     */
    function resolveDispute(uint256 _verificationId, bool _challengeValid) external onlyOwner verificationExists(_verificationId) {
        PerformanceMetrics storage metrics = performanceMetrics[_verificationId];
        require(metrics.status == VerificationStatus.Disputed, "Verification not disputed");

        if (_challengeValid) {
            metrics.status = VerificationStatus.Rejected;
        } else {
            metrics.status = VerificationStatus.Verified;
            verificationFinalizedAt[_verificationId] = block.timestamp;
        }
        emit VerificationResolved(_verificationId, _challengeValid, metrics.status);
    }

    /**
     * @dev Expire a Pending verification whose review window has elapsed
     * (#3556). Pending records previously sat forever when no oracle ever
     * called verifyPerformance. Permissionless: expiry is a timeout, not a
     * judgement — anyone may trigger it once the window has passed.
     * @param _verificationId ID of the pending verification
     */
    function expireVerification(uint256 _verificationId) external verificationExists(_verificationId) {
        PerformanceMetrics storage metrics = performanceMetrics[_verificationId];
        require(metrics.status == VerificationStatus.Pending, "Verification not pending");
        require(block.timestamp - metrics.timestamp > verificationWindow, "Verification window not elapsed");

        metrics.status = VerificationStatus.Expired;
        emit VerificationExpired(_verificationId);
    }

    function _updateProviderHistory(address _provider, bool _withinSLA) internal {
        PerformanceHistory storage history = providerHistory[_provider];

        history.totalVerifications++;
        if (_withinSLA) {
            history.successfulVerifications++;
            history.currentStreak++;
            if (history.currentStreak > history.bestStreak) {
                history.bestStreak = history.currentStreak;
            }
        } else {
            history.currentStreak = 0;
        }

        history.lastVerificationTime = block.timestamp;

        // Update averages (simplified calculation)
        // In a real implementation, you'd want to maintain running averages
    }

    /**
     * @dev Emergency pause function
     */
    function pause() external onlyOwner {
        _pause();
    }

    function _rewardProvider(address _provider, uint256 _agreementId) internal {
        emit RewardIssued(_agreementId, _provider, 0);
    }

    function _penalizeProvider(address _provider, uint256 _agreementId) internal {
        emit PenaltyApplied(_agreementId, _provider, 0);
    }

    /**
     * @dev Unpause function
     */
    function unpause() external onlyOwner {
        _unpause();
    }
}
