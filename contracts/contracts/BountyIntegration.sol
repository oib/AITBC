// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "./AgentBounty.sol";
import "./AgentStaking.sol";
import "./PerformanceVerifier.sol";
import "./AIToken.sol";

/**
 * @title Bounty Integration Layer
 * @dev Bridges PerformanceVerifier with bounty and staking contracts
 * @notice Handles automatic bounty completion detection and cross-contract event handling
 */
contract BountyIntegration is Ownable, ReentrancyGuard {

    // State variables
    AgentBounty public agentBounty;
    AgentStaking public agentStaking;
    PerformanceVerifier public performanceVerifier;
    AIToken public paymentToken;

    uint256 public integrationCounter;
    // #3636: batches get their own counter — sharing integrationCounter
    // made batch ids collide with mapping ids (a batch id N satisfied
    // mappingExists(N) and consumed a mapping slot).
    uint256 public batchCounter;
    uint256 public autoVerificationThreshold = 90; // 90% accuracy for auto-verification
    uint256 public batchProcessingLimit = 50;
    uint256 public gasOptimizationThreshold = 100000;

    // Integration status
    enum IntegrationStatus { PENDING, PROCESSING, COMPLETED, FAILED }

    // Performance to bounty mapping
    struct PerformanceMapping {
        uint256 mappingId;
        bytes32 performanceHash;
        uint256 bountyId;
        uint256 submissionId;
        IntegrationStatus status;
        uint256 createdAt;
        uint256 processedAt;
        string errorMessage;
    }

    // Batch processing
    struct BatchRequest {
        uint256 batchId;
        uint256[] bountyIds;
        uint256[] submissionIds;
        bytes32[] performanceHashes;
        uint256[] accuracies;
        uint256[] responseTimes;
        IntegrationStatus status;
        uint256 createdAt;
        uint256 processedAt;
        uint256 successCount;
        uint256 failureCount;
    }

    // Event handlers
    struct EventHandler {
        bytes32 eventType;
        address targetContract;
        bytes4 functionSelector;
        bool isActive;
        uint256 priority;
    }

    // Mappings
    mapping(uint256 => PerformanceMapping) public performanceMappings;
    mapping(bytes32 => uint256) public performanceHashToMapping;
    // mappingId 0 is a valid id, so "is mapped" cannot be derived from
    // performanceHashToMapping alone.
    mapping(bytes32 => bool) public performanceHashMapped;
    mapping(uint256 => BatchRequest) public batchRequests;
    mapping(bytes32 => EventHandler) public eventHandlers;
    mapping(address => bool) public authorizedIntegrators;

    // Arrays
    uint256[] public pendingMappings;
    bytes32[] public performanceHashes;
    address[] public authorizedIntegratorList;

    // Events
    event PerformanceMapped(
        uint256 indexed mappingId,
        bytes32 indexed performanceHash,
        uint256 indexed bountyId,
        uint256 submissionId
    );

    event BountyAutoCompleted(
        uint256 indexed bountyId,
        uint256 indexed submissionId,
        address indexed submitter,
        uint256 rewardAmount
    );

    // #3634: StakingRewardsTriggered/StakingRewardsFailed removed with
    // _triggerStakingRewards — the leg could never pay (the staking
    // contract pulls tokens this contract never holds) and the emitted
    // amount was fabricated.

    event BatchProcessed(
        uint256 indexed batchId,
        uint256 successCount,
        uint256 failureCount,
        uint256 gasUsed
    );

    event IntegrationFailed(
        uint256 indexed mappingId,
        string errorMessage,
        bytes32 indexed performanceHash
    );

    event EventHandlerRegistered(
        bytes32 indexed eventType,
        address indexed targetContract,
        bytes4 functionSelector
    );

    // Modifiers
    modifier mappingExists(uint256 _mappingId) {
        require(_mappingId < integrationCounter, "Mapping does not exist");
        _;
    }

    modifier onlyAuthorizedIntegrator() {
        require(authorizedIntegrators[msg.sender], "Not authorized integrator");
        _;
    }

    modifier validPerformanceHash(bytes32 _performanceHash) {
        require(_performanceHash != bytes32(0), "Invalid performance hash");
        _;
    }

    constructor(
        address _agentBounty,
        address _agentStaking,
        address _performanceVerifier,
        address _paymentToken
    ) {
        agentBounty = AgentBounty(_agentBounty);
        agentStaking = AgentStaking(_agentStaking);
        performanceVerifier = PerformanceVerifier(_performanceVerifier);
        paymentToken = AIToken(_paymentToken);

        // Register default event handlers
        _registerEventHandler(
            keccak256("BOUNTY_COMPLETED"),
            _agentStaking,
            AgentStaking.distributeAgentEarnings.selector
        );

        _registerEventHandler(
            keccak256("PERFORMANCE_VERIFIED"),
            _agentBounty,
            AgentBounty.verifySubmission.selector
        );
    }

    /**
     * @dev Maps performance verification to bounty completion
     * @param _performanceHash Hash of performance metrics
     * @param _bountyId Bounty ID
     * @param _submissionId Submission ID
     */
    function mapPerformanceToBounty(
        bytes32 _performanceHash,
        uint256 _bountyId,
        uint256 _submissionId
    ) external
        onlyAuthorizedIntegrator
        validPerformanceHash(_performanceHash)
        nonReentrant
        returns (uint256)
    {
        require(!performanceHashMapped[_performanceHash], "Performance already mapped");

        uint256 mappingId = integrationCounter++;

        PerformanceMapping storage perfMap = performanceMappings[mappingId];
        perfMap.mappingId = mappingId;
        perfMap.performanceHash = _performanceHash;
        perfMap.bountyId = _bountyId;
        perfMap.submissionId = _submissionId;
        perfMap.status = IntegrationStatus.PENDING;
        perfMap.createdAt = block.timestamp;

        performanceHashToMapping[_performanceHash] = mappingId;
        performanceHashMapped[_performanceHash] = true;
        pendingMappings.push(mappingId);
        performanceHashes.push(_performanceHash);

        emit PerformanceMapped(mappingId, _performanceHash, _bountyId, _submissionId);

        // Attempt auto-processing
        _processMapping(mappingId, msg.sender);

        return mappingId;
    }

    /**
     * @dev Processes a single performance mapping
     * @param _mappingId Mapping ID
     */
    function processMapping(uint256 _mappingId) external
        onlyAuthorizedIntegrator
        mappingExists(_mappingId)
        nonReentrant
    {
        _processMapping(_mappingId, msg.sender);
    }

    /**
     * @dev Processes multiple mappings in a batch
     * @param _mappingIds Array of mapping IDs
     */
    function processBatchMappings(uint256[] calldata _mappingIds) external
        onlyAuthorizedIntegrator
        nonReentrant
    {
        require(_mappingIds.length <= batchProcessingLimit, "Batch too large");

        uint256 batchId = batchCounter++;
        BatchRequest storage batch = batchRequests[batchId];
        batch.batchId = batchId;
        batch.bountyIds = new uint256[](_mappingIds.length);
        batch.submissionIds = new uint256[](_mappingIds.length);
        batch.performanceHashes = new bytes32[](_mappingIds.length);
        batch.accuracies = new uint256[](_mappingIds.length);
        batch.responseTimes = new uint256[](_mappingIds.length);
        batch.status = IntegrationStatus.PROCESSING;
        batch.createdAt = block.timestamp;

        uint256 gasStart = gasleft();
        uint256 successCount = 0;
        uint256 failureCount = 0;

        for (uint256 i = 0; i < _mappingIds.length; i++) {
            uint256 mappingId = _mappingIds[i];
            // #3636: only existing PENDING mappings are processed. An
            // unknown id, or one already settled inline at map time,
            // used to be re-run — re-verifying a paid mapping — or
            // overwritten to FAILED, and processed items stayed in
            // pendingMappings forever.
            if (mappingId >= integrationCounter) {
                continue;
            }
            PerformanceMapping storage perfMap = performanceMappings[mappingId];
            if (perfMap.status != IntegrationStatus.PENDING) {
                continue;
            }
            try this._processMappingInternal(mappingId, msg.sender) {
                perfMap.status = IntegrationStatus.COMPLETED;
                perfMap.processedAt = block.timestamp;
                successCount++;
            } catch {
                perfMap.status = IntegrationStatus.FAILED;
                perfMap.processedAt = block.timestamp;
                failureCount++;
            }
            _removeFromPending(mappingId);
        }

        batch.successCount = successCount;
        batch.failureCount = failureCount;
        batch.processedAt = block.timestamp;
        batch.status = IntegrationStatus.COMPLETED;

        uint256 gasUsed = gasStart - gasleft();

        emit BatchProcessed(batchId, successCount, failureCount, gasUsed);
    }

    /**
     * @dev Auto-verifies bounty submissions based on attested performance
     * @param _bountyId Bounty ID
     * @param _submissionId Submission ID
     * @param _verificationId PerformanceVerifier verification ID — the
     *        accuracy/responseTime are read from the attested record, never
     *        from caller-supplied values (#3621)
     */
    function autoVerifyBountySubmission(
        uint256 _bountyId,
        uint256 _submissionId,
        uint256 _verificationId
    ) external
        onlyAuthorizedIntegrator
        nonReentrant
    {
        // Get bounty details
        (,,,,,, bytes32 performanceCriteria, uint256 minAccuracy,,,,,) = agentBounty.getBounty(_bountyId);

        (uint256 accuracy, uint256 responseTime, address provider) = _attestedPerformance(_verificationId);
        _requireIndependentVerifier(msg.sender, _bountyId, _submissionId);
        (, address submitter,,,,,,) = agentBounty.getSubmission(_submissionId);
        require(provider == submitter, "Attested performance not from submitter");

        // Check if auto-verification conditions are met
        if (accuracy >= autoVerificationThreshold && accuracy >= minAccuracy) {
            // Verify the submission
            agentBounty.verifySubmission(_bountyId, _submissionId, true, address(this));

            // #3634: emit only when the verification actually settled a
            // payout — _completeBounty keys off the STORED submission
            // accuracy, not the attested accuracy, so the event used to fire
            // even when the bounty stayed open. #3625: a winning verification
            // holds the payout for the challenge period (bounty VERIFIED
            // + armed deadline) instead of completing immediately, so an
            // armed payout counts as settled here too.
            (,,,,, AgentBounty.BountyStatus bountyStatus,,,,,,,) = agentBounty.getBounty(_bountyId);
            if (
                bountyStatus == AgentBounty.BountyStatus.COMPLETED ||
                agentBounty.payoutChallengeDeadline(_submissionId) != 0
            ) {
                emit BountyAutoCompleted(_bountyId, _submissionId, submitter, 0);
            }
        }
    }

    /**
     * @dev Handles performance verification events
     * @param _verificationId Performance verification ID — accuracy and
     *        response time come from the attested PerformanceVerifier
     *        record, not caller-supplied values (#3621)
     * @param _performanceHash Hash of performance metrics
     */
    function handlePerformanceVerified(
        uint256 _verificationId,
        bytes32 _performanceHash
    ) external
        onlyAuthorizedIntegrator
        nonReentrant
    {
        // Check if this performance is mapped to any bounties
        uint256 mappingId = performanceHashToMapping[_performanceHash];
        if (performanceHashMapped[_performanceHash]) {
            PerformanceMapping storage perfMap = performanceMappings[mappingId];

            (uint256 accuracy, uint256 responseTime, address provider) = _attestedPerformance(_verificationId);
            (, address submitter,,,,,,) = agentBounty.getSubmission(perfMap.submissionId);
            require(provider == submitter, "Attested performance not from submitter");
            _requireIndependentVerifier(msg.sender, perfMap.bountyId, perfMap.submissionId);

            // Update agent staking metrics — best-effort (#3635): a
            // staking-side revert must not block the auto-verify below.
            try agentStaking.updateAgentPerformance(submitter, accuracy, accuracy >= autoVerificationThreshold) {} catch {}

            // Auto-verify bounty if conditions are met
            _autoVerifyBounty(perfMap.bountyId, perfMap.submissionId, accuracy, responseTime);
        }
    }

    /**
     * @dev Registers an event handler for cross-contract communication
     * @param _eventType Event type identifier
     * @param _targetContract Target contract address
     * @param _functionSelector Function selector to call
     */
    function registerEventHandler(
        bytes32 _eventType,
        address _targetContract,
        bytes4 _functionSelector
    ) external onlyOwner {
        require(_targetContract != address(0), "Invalid target contract");
        require(_functionSelector != bytes4(0), "Invalid function selector");

        eventHandlers[_eventType] = EventHandler({
            eventType: _eventType,
            targetContract: _targetContract,
            functionSelector: _functionSelector,
            isActive: true,
            priority: 0
        });

        emit EventHandlerRegistered(_eventType, _targetContract, _functionSelector);
    }

    /**
     * @dev Authorizes an integrator address
     * @param _integrator Address to authorize
     */
    function authorizeIntegrator(address _integrator) external onlyOwner {
        require(_integrator != address(0), "Invalid integrator address");
        require(!authorizedIntegrators[_integrator], "Already authorized");

        authorizedIntegrators[_integrator] = true;
        authorizedIntegratorList.push(_integrator);
    }

    /**
     * @dev Revokes integrator authorization
     * @param _integrator Address to revoke
     */
    function revokeIntegrator(address _integrator) external onlyOwner {
        require(authorizedIntegrators[_integrator], "Not authorized");

        authorizedIntegrators[_integrator] = false;

        // Remove from list
        for (uint256 i = 0; i < authorizedIntegratorList.length; i++) {
            if (authorizedIntegratorList[i] == _integrator) {
                authorizedIntegratorList[i] = authorizedIntegratorList[authorizedIntegratorList.length - 1];
                authorizedIntegratorList.pop();
                break;
            }
        }
    }

    /**
     * @dev Updates configuration parameters
     * @param _autoVerificationThreshold New auto-verification threshold
     * @param _batchProcessingLimit New batch processing limit
     * @param _gasOptimizationThreshold New gas optimization threshold
     */
    function updateConfiguration(
        uint256 _autoVerificationThreshold,
        uint256 _batchProcessingLimit,
        uint256 _gasOptimizationThreshold
    ) external onlyOwner {
        require(_autoVerificationThreshold <= 100, "Invalid threshold");
        require(_batchProcessingLimit <= 100, "Batch limit too high");

        autoVerificationThreshold = _autoVerificationThreshold;
        batchProcessingLimit = _batchProcessingLimit;
        gasOptimizationThreshold = _gasOptimizationThreshold;
    }

    // View functions

    /**
     * @dev Gets performance mapping details
     * @param _mappingId Mapping ID
     */
    function getPerformanceMapping(uint256 _mappingId) external view mappingExists(_mappingId) returns (
        bytes32 performanceHash,
        uint256 bountyId,
        uint256 submissionId,
        IntegrationStatus status,
        uint256 createdAt,
        uint256 processedAt,
        string memory errorMessage
    ) {
        PerformanceMapping storage perfMap = performanceMappings[_mappingId];
        return (
            perfMap.performanceHash,
            perfMap.bountyId,
            perfMap.submissionId,
            perfMap.status,
            perfMap.createdAt,
            perfMap.processedAt,
            perfMap.errorMessage
        );
    }

    /**
     * @dev Gets batch request details
     * @param _batchId Batch ID
     */
    function getBatchRequest(uint256 _batchId) external view returns (
        uint256[] memory bountyIds,
        uint256[] memory submissionIds,
        IntegrationStatus status,
        uint256 createdAt,
        uint256 processedAt,
        uint256 successCount,
        uint256 failureCount
    ) {
        BatchRequest storage batch = batchRequests[_batchId];
        return (
            batch.bountyIds,
            batch.submissionIds,
            batch.status,
            batch.createdAt,
            batch.processedAt,
            batch.successCount,
            batch.failureCount
        );
    }

    /**
     * @dev Gets pending mappings
     */
    function getPendingMappings() external view returns (uint256[] memory) {
        return pendingMappings;
    }

    /**
     * @dev Gets all performance hashes
     */
    function getPerformanceHashes() external view returns (bytes32[] memory) {
        return performanceHashes;
    }

    /**
     * @dev Gets authorized integrators
     */
    function getAuthorizedIntegrators() external view returns (address[] memory) {
        return authorizedIntegratorList;
    }

    /**
     * @dev Checks if an address is authorized
     * @param _integrator Address to check
     */
    function isAuthorizedIntegrator(address _integrator) external view returns (bool) {
        return authorizedIntegrators[_integrator];
    }

    /**
     * @dev Gets integration statistics
     */
    function getIntegrationStats() external view returns (
        uint256 totalMappings,
        uint256 pendingCount,
        uint256 completedCount,
        uint256 failedCount,
        uint256 averageProcessingTime
    ) {
        uint256 completed = 0;
        uint256 failed = 0;
        uint256 totalTime = 0;
        uint256 processedCount = 0;

        for (uint256 i = 0; i < integrationCounter; i++) {
            PerformanceMapping storage perfMap = performanceMappings[i];
            if (perfMap.status == IntegrationStatus.COMPLETED) {
                completed++;
                totalTime += perfMap.processedAt - perfMap.createdAt;
                processedCount++;
            } else if (perfMap.status == IntegrationStatus.FAILED) {
                failed++;
            }
        }

        uint256 avgTime = processedCount > 0 ? totalTime / processedCount : 0;

        return (
            integrationCounter,
            pendingMappings.length,
            completed,
            failed,
            avgTime
        );
    }

    // Internal functions

    function _processMapping(uint256 _mappingId, address _integrator) internal {
        PerformanceMapping storage perfMap = performanceMappings[_mappingId];

        if (perfMap.status != IntegrationStatus.PENDING) {
            return;
        }

        try this._processMappingInternal(_mappingId, _integrator) {
            perfMap.status = IntegrationStatus.COMPLETED;
            perfMap.processedAt = block.timestamp;
        } catch Error(string memory reason) {
            perfMap.status = IntegrationStatus.FAILED;
            perfMap.errorMessage = reason;
            perfMap.processedAt = block.timestamp;

            emit IntegrationFailed(_mappingId, reason, perfMap.performanceHash);
        } catch {
            perfMap.status = IntegrationStatus.FAILED;
            perfMap.errorMessage = "Unknown error";
            perfMap.processedAt = block.timestamp;

            emit IntegrationFailed(_mappingId, "Unknown error", perfMap.performanceHash);
        }

        // Remove from pending
        _removeFromPending(_mappingId);
    }

    function _processMappingInternal(uint256 _mappingId, address _integrator) external {
        // Called only via this._processMappingInternal from the batch/processing
        // paths — an open external let anyone drive verification repeatedly
        // (#1114).
        require(msg.sender == address(this), "self-call only");
        PerformanceMapping storage perfMap = performanceMappings[_mappingId];

        // Get bounty details
        (,,, address creator,,,,uint256 minAccuracy,,,,,) = agentBounty.getBounty(perfMap.bountyId);

        // Get submission details
        (uint256 bountyId, address submitter, bytes32 performanceHash, uint256 accuracy, uint256 responseTime,,,) = agentBounty.getSubmission(perfMap.submissionId);

        // Verify performance criteria match
        require(perfMap.performanceHash == performanceHash, "Performance hash mismatch");

        // Check if accuracy meets requirements
        require(accuracy >= minAccuracy, "Accuracy below minimum");

        // Auto-verify if conditions are met
        if (accuracy >= autoVerificationThreshold) {
            // #3621: an integrator that is the submitter or creator must not
            // verify — that bypasses AgentBounty's self-verify ban because
            // msg.sender here is this contract, not the integrator.
            require(_integrator != submitter && _integrator != creator, "Integrator cannot verify own submission");
            agentBounty.verifySubmission(perfMap.bountyId, perfMap.submissionId, true, address(this));

            // Update agent staking metrics — best-effort (#3635): a
            // staking-side revert (unsupported agent, update delay) must
            // not roll back the verification that just landed or
            // terminally FAIL the mapping.
            try agentStaking.updateAgentPerformance(submitter, accuracy, true) {} catch {}
        }
        // Batch processing used to leave every mapping PENDING forever —
        // mark it so the same mapping cannot be re-verified (#1114).
        perfMap.status = IntegrationStatus.COMPLETED;
        perfMap.processedAt = block.timestamp;
    }

    /**
     * @dev Reads accuracy/responseTime/provider from the attested
     * PerformanceVerifier record (#3621). Caller-supplied metric values are
     * never trusted: the record must exist and be Verified.
     */
    function _attestedPerformance(uint256 _verificationId)
        internal
        view
        returns (uint256 accuracy, uint256 responseTime, address provider)
    {
        (, , address prov, uint256 resp, uint256 acc, , , , , , ,) =
            performanceVerifier.getPerformanceMetrics(_verificationId);
        (,,, PerformanceVerifier.VerificationStatus status,,) =
            performanceVerifier.getPerformanceMetricsStatus(_verificationId);
        require(status == PerformanceVerifier.VerificationStatus.Verified, "Performance not verified");
        return (acc, resp, prov);
    }

    /**
     * @dev Mirrors AgentBounty's self-verify ban on the integrator: the
     * caller must not be the submission's submitter or the bounty's creator
     * (#3621).
     */
    function _requireIndependentVerifier(address _verifier, uint256 _bountyId, uint256 _submissionId) internal view {
        (,,, address creator, , , , , , , , ,) = agentBounty.getBounty(_bountyId);
        (, address submitter, , , , , ,) = agentBounty.getSubmission(_submissionId);
        require(_verifier != submitter && _verifier != creator, "Integrator cannot verify own submission");
    }

    function _autoVerifyBounty(
        uint256 _bountyId,
        uint256 _submissionId,
        uint256 _accuracy,
        uint256 _responseTime
    ) internal {
        if (_accuracy >= autoVerificationThreshold) {
            agentBounty.verifySubmission(_bountyId, _submissionId, true, address(this));
        }
    }

    // #3634: _triggerStakingRewards deleted — AgentStaking.distributeAgentEarnings
    // pulls paymentToken from THIS contract, which holds no balance or
    // approval, so every call reverted into StakingRewardsFailed while
    // emitting a fabricated ~accuracy*100 AIT "reward". Staking metrics
    // still update via updateAgentPerformance; actual reward distribution
    // is the staking pool's own concern.

    function _registerEventHandler(
        bytes32 _eventType,
        address _targetContract,
        bytes4 _functionSelector
    ) internal {
        eventHandlers[_eventType] = EventHandler({
            eventType: _eventType,
            targetContract: _targetContract,
            functionSelector: _functionSelector,
            isActive: true,
            priority: 0
        });
    }

    function _removeFromPending(uint256 _mappingId) internal {
        for (uint256 i = 0; i < pendingMappings.length; i++) {
            if (pendingMappings[i] == _mappingId) {
                pendingMappings[i] = pendingMappings[pendingMappings.length - 1];
                pendingMappings.pop();
                break;
            }
        }
    }
}
