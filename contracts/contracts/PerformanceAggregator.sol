// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/security/Pausable.sol";
import "../interfaces/IModularContracts.sol";
import "./ContractRegistry.sol";

/**
 * @title PerformanceAggregator
 * @dev Cross-contract performance data aggregation with reputation scoring
 * @notice Integrates with AgentStaking, AgentBounty, and PerformanceVerifier
 */
contract PerformanceAggregator is IPerformanceAggregator, Ownable, ReentrancyGuard, Pausable {

    // State variables
    uint256 public version = 1;
    ContractRegistry public registry;
    address public performanceVerifier;
    address public agentBounty;
    address public agentStaking;

    // Performance metrics
    struct PerformanceMetrics {
        uint256 totalTasks;
        uint256 completedTasks;
        uint256 failedTasks;
        uint256 averageAccuracy;
        uint256 totalEarnings;
        uint256 lastUpdated;
        uint256 reputationScore;
        uint256 performanceTier; // 0-5 performance tiers
        // #3563: accuracy is only sampled on detailed updates — dividing by
        // totalTasks diluted it with every plain update.
        uint256 accuracySamples;
    }

    // Performance history
    struct PerformanceRecord {
        uint256 recordId;
        address agent;
        uint256 score;
        uint256 accuracy;
        uint256 earnings;
        uint256 timestamp;
        string taskType;
        bool isPositive;
    }

    // Performance tier thresholds
    struct PerformanceTier {
        uint256 minScore;
        uint256 maxScore;
        uint256 apyMultiplier; // In basis points (10000 = 1x)
        string name;
    }

    // Mappings
    mapping(address => PerformanceMetrics) public agentMetrics;
    mapping(uint256 => PerformanceRecord) public performanceRecords;
    mapping(address => uint256[]) public agentRecords;
    // #3561: ring-buffer head — oldest live slot once history is full, so
    // trimming costs O(1) instead of shifting MAX_HISTORY_RECORDS entries.
    mapping(address => uint256) public agentHistoryHead;
    mapping(uint256 => address) public recordToAgent;
    mapping(uint256 => PerformanceTier) public performanceTiers;

    // Counters
    uint256 public recordCounter;
    uint256 public tierCounter;
    uint256[] public recordIds;

    // #3563: real aggregator stats — maintained incrementally so
    // getAggregatorStats never has to iterate every agent.
    uint256 public totalAgents;
    uint256 public reputationScoreSum;
    uint256 public activeWindowStart;
    mapping(address => uint256) public agentLastActiveEpoch;
    uint256 public agentsActiveInWindow;

    // Constants
    uint256 public constant INITIAL_REPUTATION = 5000; // 50% initial reputation
    uint256 public constant MAX_REPUTATION = 10000; // 100% max reputation
    uint256 public constant MIN_REPUTATION = 0; // 0% min reputation
    uint256 public constant REPUTATION_DECAY_RATE = 100; // 1% decay per day
    uint256 public constant DECAY_INTERVAL = 1 days;
    uint256 public constant MAX_HISTORY_RECORDS = 1000; // Max records per agent
    uint256 public constant ACTIVE_WINDOW_SECONDS = 30 days; // stats "active" window

    // Events
    event PerformanceUpdated(address indexed agent, uint256 score, uint256 reputation);
    event ReputationCalculated(address indexed agent, uint256 reputation, uint256 tier);
    event PerformanceRecordAdded(uint256 indexed recordId, address indexed agent, uint256 score);
    event PerformanceTierUpdated(uint256 indexed tier, uint256 minScore, uint256 maxScore, uint256 multiplier);
    event AgentTierChanged(address indexed agent, uint256 oldTier, uint256 newTier);
    event BatchPerformanceUpdated(address[] agents, uint256[] scores);

    // Errors
    error InvalidScore(uint256 score);
    error InvalidAgent(address agent);
    error InvalidAccuracy(uint256 accuracy);
    error RecordNotFound(uint256 recordId);
    error MaxHistoryReached(address agent);
    error RegistryNotSet();
    error NotAuthorized();

    modifier validScore(uint256 score) {
        if (score > MAX_REPUTATION) revert InvalidScore(score);
        _;
    }

    modifier validAgent(address agent) {
        if (agent == address(0)) revert InvalidAgent(agent);
        _;
    }

    modifier validAccuracy(uint256 accuracy) {
        if (accuracy > 10000) revert InvalidAccuracy(accuracy); // Accuracy in basis points
        _;
    }

    modifier onlyAuthorized() {
        if (msg.sender != owner() && msg.sender != performanceVerifier && msg.sender != agentBounty && msg.sender != agentStaking) {
            revert NotAuthorized();
        }
        _;
    }

    modifier registrySet() {
        if (address(registry) == address(0)) revert RegistryNotSet();
        _;
    }

    constructor() {
        // Initialize default performance tiers
        _initializeDefaultTiers();
    }

    /**
     * @dev Initialize the performance aggregator (implements IModularContract)
     */
    function initialize(address _registry) external override onlyOwner {
        require(address(registry) == address(0), "Already initialized");
        registry = ContractRegistry(_registry);

        // Register this contract if not already registered. The registry only
        // accepts calls from its owner, so deployment pre-registers the id;
        // self-registration here would always revert NotAuthorized.
        bytes32 contractId = keccak256(abi.encodePacked("PerformanceAggregator"));
        try registry.getContract(contractId) returns (address) {
            // Already registered, skip
        } catch {
            registry.registerContract(contractId, address(this));
        }

        // Get integration addresses from registry — each is optional:
        // unregistered ids leave the slot unset instead of reverting
        // initialize, and onlyAuthorized then admits just the owner
        // until the dependency is registered (#3563).
        try registry.getContract(keccak256(abi.encodePacked("PerformanceVerifier"))) returns (address a) {
            performanceVerifier = a;
        } catch {}
        try registry.getContract(keccak256(abi.encodePacked("AgentBounty"))) returns (address a) {
            agentBounty = a;
        } catch {}
        try registry.getContract(keccak256(abi.encodePacked("AgentStaking"))) returns (address a) {
            agentStaking = a;
        } catch {}
    }

    /**
     * @dev #3575: re-resolve registry integrations after ContractRegistry
     * updateContract repoints an id — initialize() caches these once and
     * would otherwise keep calling the stale implementation.
     */
    function refreshDependencies() external onlyOwner {
        performanceVerifier = registry.getContract(keccak256(abi.encodePacked("PerformanceVerifier")));
        agentBounty = registry.getContract(keccak256(abi.encodePacked("AgentBounty")));
        agentStaking = registry.getContract(keccak256(abi.encodePacked("AgentStaking")));
    }

    /**
     * @dev Upgrade the contract
     */
    function upgrade(address newImplementation) external override onlyOwner {
        // Not supported: this contract is deployed directly, not behind a proxy, so there
        // is no implementation slot to repoint. The previous body incremented `version`
        // and discarded newImplementation, so callers were told an upgrade had happened
        // when nothing had changed. Required by IModularContracts, hence present.
        newImplementation; // silence unused-parameter warning
        revert("upgrade not supported: contract is not proxy-deployed; redeploy and update ContractRegistry");
    }

    /**
     * @dev Pause the contract
     */
    function pause() external override onlyOwner {
        _pause();
    }

    /**
     * @dev Unpause the contract
     */
    function unpause() external override onlyOwner {
        _unpause();
    }

    /**
     * @dev Get current version
     */
    function getVersion() external view override returns (uint256) {
        return version;
    }

    /**
     * @dev Update agent performance
     */
    function updateAgentPerformance(address agent, uint256 score)
        external
        override
        onlyAuthorized
        whenNotPaused
        validAgent(agent)
        validScore(score)
        nonReentrant
    {
        _updatePerformance(agent, score, 0, 0, "general", true);
    }

    /**
     * @dev Update agent performance with detailed metrics
     */
    function updateAgentPerformanceDetailed(
        address agent,
        uint256 score,
        uint256 accuracy,
        uint256 earnings,
        string memory taskType,
        bool isPositive
    )
        external
        onlyAuthorized
        whenNotPaused
        validAgent(agent)
        validScore(score)
        validAccuracy(accuracy)
        nonReentrant
    {
        _updatePerformance(agent, score, accuracy, earnings, taskType, isPositive);
    }

    /**
     * @dev Batch update agent performance
     */
    function batchUpdatePerformance(address[] memory agents, uint256[] memory scores)
        external
        onlyAuthorized
        whenNotPaused
        nonReentrant
    {
        require(agents.length == scores.length, "Array length mismatch");

        // Emit only the entries actually applied — skipped rows (zero
        // address, score above MAX_REPUTATION) must not appear in the
        // event (#3561).
        uint256 valid;
        for (uint256 i = 0; i < agents.length; i++) {
            if (agents[i] != address(0) && scores[i] <= MAX_REPUTATION) {
                valid++;
            }
        }
        address[] memory appliedAgents = new address[](valid);
        uint256[] memory appliedScores = new uint256[](valid);
        uint256 applied;
        for (uint256 i = 0; i < agents.length; i++) {
            if (agents[i] != address(0) && scores[i] <= MAX_REPUTATION) {
                _updatePerformance(agents[i], scores[i], 0, 0, "batch", true);
                appliedAgents[applied] = agents[i];
                appliedScores[applied] = scores[i];
                applied++;
            }
        }

        emit BatchPerformanceUpdated(appliedAgents, appliedScores);
    }

    /**
     * @dev Internal performance update logic
     */
    function _updatePerformance(
        address agent,
        uint256 score,
        uint256 accuracy,
        uint256 earnings,
        string memory taskType,
        bool isPositive
    ) internal {
        PerformanceMetrics storage metrics = agentMetrics[agent];

        // Initialize if new agent
        if (metrics.lastUpdated == 0) {
            metrics.totalTasks = 0;
            metrics.completedTasks = 0;
            metrics.failedTasks = 0;
            metrics.averageAccuracy = 0;
            metrics.totalEarnings = 0;
            metrics.reputationScore = INITIAL_REPUTATION;
            metrics.performanceTier = 0;
            metrics.accuracySamples = 0;
            // The agent enters the stats sums at its initial reputation —
            // later updates adjust by delta so the sum stays exact.
            totalAgents++;
            reputationScoreSum += INITIAL_REPUTATION;
        }

        // Update metrics
        metrics.totalTasks++;
        if (isPositive) {
            metrics.completedTasks++;
        } else {
            metrics.failedTasks++;
        }

        // Update average accuracy over accuracy samples only — plain
        // updates carry accuracy == 0 and must not dilute the mean (#3563).
        if (accuracy > 0) {
            metrics.averageAccuracy = metrics.accuracySamples == 0
                ? accuracy
                : (metrics.averageAccuracy * metrics.accuracySamples + accuracy) / (metrics.accuracySamples + 1);
            metrics.accuracySamples++;
        }

        // Update earnings
        if (earnings > 0) {
            metrics.totalEarnings += earnings;
        }

        // Calculate new reputation score
        uint256 newReputation = _calculateReputation(metrics, score);
        uint256 oldTier = metrics.performanceTier;
        uint256 newTier = _getPerformanceTier(newReputation);

        // Update reputation and tier
        reputationScoreSum = reputationScoreSum - metrics.reputationScore + newReputation;
        metrics.reputationScore = newReputation;
        metrics.performanceTier = newTier;
        metrics.lastUpdated = block.timestamp;

        // Active-window accounting: one slot per agent per window epoch.
        // +1 keeps epoch >= 1 so the unset agentLastActiveEpoch (0) never
        // collides with a real epoch.
        uint256 epoch = block.timestamp / ACTIVE_WINDOW_SECONDS + 1;
        if (epoch != activeWindowStart && activeWindowStart != 0) {
            agentsActiveInWindow = 0;
        }
        if (agentLastActiveEpoch[agent] != epoch) {
            agentLastActiveEpoch[agent] = epoch;
            agentsActiveInWindow++;
            activeWindowStart = epoch;
        }

        // Add performance record
        uint256 recordId = ++recordCounter;
        performanceRecords[recordId] = PerformanceRecord({
            recordId: recordId,
            agent: agent,
            score: score,
            accuracy: accuracy,
            earnings: earnings,
            timestamp: block.timestamp,
            taskType: taskType,
            isPositive: isPositive
        });

        uint256[] storage history = agentRecords[agent];
        recordToAgent[recordId] = agent;
        recordIds.push(recordId);

        // Limit history size — ring buffer: once full, overwrite the slot
        // at the head index instead of shifting every entry (#3561).
        if (history.length < MAX_HISTORY_RECORDS) {
            history.push(recordId);
        } else {
            uint256 head = agentHistoryHead[agent];
            uint256 oldRecordId = history[head];
            delete performanceRecords[oldRecordId];
            delete recordToAgent[oldRecordId];
            history[head] = recordId;
            agentHistoryHead[agent] = (head + 1) % MAX_HISTORY_RECORDS;
        }

        emit PerformanceUpdated(agent, score, newReputation);
        emit ReputationCalculated(agent, newReputation, newTier);
        emit PerformanceRecordAdded(recordId, agent, score);

        if (oldTier != newTier) {
            emit AgentTierChanged(agent, oldTier, newTier);
        }
    }

    /**
     * @dev Calculate reputation score based on metrics
     */
    function _calculateReputation(PerformanceMetrics memory metrics, uint256 currentScore) internal view returns (uint256) {
        // Adjust based on task completion rate
        uint256 completionRate = metrics.totalTasks > 0 ?
            (metrics.completedTasks * 10000) / metrics.totalTasks : 0;

        // Reputation is a weighted average of the report score, the
        // completion rate and the average accuracy — the old clamped sum
        // let completionRate + accuracyBonus alone reach MAX_REPUTATION on
        // a score-0 report (#3560). Weights: score 70%, completion 20%,
        // accuracy 10%.
        uint256 blended = (currentScore * 7000 + completionRate * 2000 + metrics.averageAccuracy * 1000) / 10000;

        // Earnings bonus: documented "every 10x increase adds 10%" — the
        // old /10000 divisor made it ~0 (#3560). Capped at 20% so earnings
        // stay a bonus rather than a reputation driver.
        uint256 earningsBonus = 0;
        if (metrics.totalEarnings > 0) {
            earningsBonus = log10(metrics.totalEarnings) * 1000;
            if (earningsBonus > 2000) {
                earningsBonus = 2000;
            }
        }

        // Apply time decay. A fresh agent has lastUpdated == 0, which would
        // make decayAmount enormous and underflow the subtraction below.
        uint256 decayAmount = 0;
        if (metrics.lastUpdated > 0) {
            uint256 timeSinceLastUpdate = block.timestamp - metrics.lastUpdated;
            decayAmount = (timeSinceLastUpdate * REPUTATION_DECAY_RATE) / DECAY_INTERVAL;
        }

        uint256 totalScore = blended + earningsBonus;
        uint256 finalScore = totalScore > decayAmount ? totalScore - decayAmount : 0;

        // Clamp to valid range
        if (finalScore > MAX_REPUTATION) {
            finalScore = MAX_REPUTATION;
        }

        return finalScore;
    }

    /**
     * @dev Simple logarithm approximation for earnings bonus
     */
    function log10(uint256 value) internal pure returns (uint256) {
        if (value == 0) return 0;
        if (value < 10) return 0;
        if (value < 100) return 1;
        if (value < 1000) return 2;
        if (value < 10000) return 3;
        if (value < 100000) return 4;
        if (value < 1000000) return 5;
        if (value < 10000000) return 6;
        if (value < 100000000) return 7;
        if (value < 1000000000) return 8;
        if (value < 10000000000) return 9;
        return 10;
    }

    /**
     * @dev Get performance tier for reputation score
     */
    function _getPerformanceTier(uint256 reputation) internal view returns (uint256) {
        for (uint256 i = tierCounter; i > 0; i--) {
            PerformanceTier memory tier = performanceTiers[i];
            if (reputation >= tier.minScore && reputation <= tier.maxScore) {
                return i;
            }
        }
        return 0; // Default tier
    }

    /**
     * @dev Get reputation score for agent
     */
    function getReputationScore(address agent) external view override returns (uint256) {
        // Decay applies to the stored value on read, not only inside the
        // next update — otherwise a stale agent's reputation looked fresh
        // until it reported again (#3560).
        PerformanceMetrics memory metrics = agentMetrics[agent];
        uint256 reputation = metrics.reputationScore;
        if (metrics.lastUpdated > 0 && reputation > 0) {
            uint256 decayAmount =
                ((block.timestamp - metrics.lastUpdated) * REPUTATION_DECAY_RATE) / DECAY_INTERVAL;
            reputation = reputation > decayAmount ? reputation - decayAmount : 0;
        }
        return reputation;
    }

    /**
     * @dev Calculate APY multiplier for reputation
     */
    function calculateAPYMultiplier(uint256 reputation) external view override returns (uint256) {
        uint256 tier = _getPerformanceTier(reputation);
        if (tier > 0) {
            return performanceTiers[tier].apyMultiplier;
        }
        return 10000; // 1x default multiplier
    }

    /**
     * @dev Get performance history for agent
     */
    function getPerformanceHistory(address agent) external view override returns (uint256[] memory) {
        // Ring order: chronological entries start at the head index once
        // the buffer is full (#3561).
        uint256[] storage history = agentRecords[agent];
        uint256 head = agentHistoryHead[agent];
        uint256[] memory ordered = new uint256[](history.length);
        for (uint256 i = 0; i < history.length; i++) {
            ordered[i] = history[(head + i) % history.length];
        }
        return ordered;
    }

    /**
     * @dev Get detailed performance metrics for agent
     */
    function getAgentMetrics(address agent) external view returns (
        uint256 totalTasks,
        uint256 completedTasks,
        uint256 failedTasks,
        uint256 averageAccuracy,
        uint256 totalEarnings,
        uint256 reputationScore,
        uint256 performanceTier,
        uint256 lastUpdated
    ) {
        PerformanceMetrics memory metrics = agentMetrics[agent];
        return (
            metrics.totalTasks,
            metrics.completedTasks,
            metrics.failedTasks,
            metrics.averageAccuracy,
            metrics.totalEarnings,
            metrics.reputationScore,
            metrics.performanceTier,
            metrics.lastUpdated
        );
    }

    /**
     * @dev Get performance record details
     */
    function getPerformanceRecord(uint256 recordId) external view returns (
        address agent,
        uint256 score,
        uint256 accuracy,
        uint256 earnings,
        uint256 timestamp,
        string memory taskType,
        bool isPositive
    ) {
        PerformanceRecord memory record = performanceRecords[recordId];
        return (
            record.agent,
            record.score,
            record.accuracy,
            record.earnings,
            record.timestamp,
            record.taskType,
            record.isPositive
        );
    }

    /**
     * @dev Get performance tier details
     */
    function getPerformanceTier(uint256 tierId) external view returns (
        uint256 minScore,
        uint256 maxScore,
        uint256 apyMultiplier,
        string memory name
    ) {
        PerformanceTier memory tier = performanceTiers[tierId];
        return (
            tier.minScore,
            tier.maxScore,
            tier.apyMultiplier,
            tier.name
        );
    }

    /**
     * @dev Get all performance tiers
     */
    function getAllPerformanceTiers() external view returns (uint256[] memory) {
        uint256[] memory tierIds = new uint256[](tierCounter);
        for (uint256 i = 1; i <= tierCounter; i++) {
            tierIds[i - 1] = i;
        }
        return tierIds;
    }

    /**
     * @dev Update performance tier
     */
    function updatePerformanceTier(
        uint256 tierId,
        uint256 minScore,
        uint256 maxScore,
        uint256 apyMultiplier,
        string memory name
    ) external onlyOwner {
        require(tierId > 0 && tierId <= tierCounter, "Invalid tier ID");
        // Same bounds addPerformanceTier enforces — the update path used to
        // skip them, letting a tier carry minScore > maxScore (dead range)
        // or a multiplier above the documented 5x cap (#3562).
        require(minScore <= maxScore, "Invalid score range");
        require(apyMultiplier <= 50000, "Multiplier too high"); // Max 5x

        performanceTiers[tierId] = PerformanceTier({
            minScore: minScore,
            maxScore: maxScore,
            apyMultiplier: apyMultiplier,
            name: name
        });

        emit PerformanceTierUpdated(tierId, minScore, maxScore, apyMultiplier);
    }

    /**
     * @dev Add new performance tier
     */
    function addPerformanceTier(
        uint256 minScore,
        uint256 maxScore,
        uint256 apyMultiplier,
        string memory name
    ) external onlyOwner {
        require(minScore <= maxScore, "Invalid score range");
        require(apyMultiplier <= 50000, "Multiplier too high"); // Max 5x

        tierCounter++;
        performanceTiers[tierCounter] = PerformanceTier({
            minScore: minScore,
            maxScore: maxScore,
            apyMultiplier: apyMultiplier,
            name: name
        });

        emit PerformanceTierUpdated(tierCounter, minScore, maxScore, apyMultiplier);
    }

    /**
     * @dev Initialize default performance tiers
     */
    function _initializeDefaultTiers() internal {
        tierCounter++;
        performanceTiers[tierCounter] = PerformanceTier({
            minScore: 0,
            maxScore: 2000,
            apyMultiplier: 8000, // 0.8x
            name: "Bronze"
        });

        tierCounter++;
        performanceTiers[tierCounter] = PerformanceTier({
            minScore: 2001,
            maxScore: 4000,
            apyMultiplier: 10000, // 1x
            name: "Silver"
        });

        tierCounter++;
        performanceTiers[tierCounter] = PerformanceTier({
            minScore: 4001,
            maxScore: 6000,
            apyMultiplier: 12000, // 1.2x
            name: "Gold"
        });

        tierCounter++;
        performanceTiers[tierCounter] = PerformanceTier({
            minScore: 6001,
            maxScore: 8000,
            apyMultiplier: 15000, // 1.5x
            name: "Platinum"
        });

        tierCounter++;
        performanceTiers[tierCounter] = PerformanceTier({
            minScore: 8001,
            maxScore: 10000,
            apyMultiplier: 20000, // 2x
            name: "Diamond"
        });
    }

    /**
     * @dev Get aggregator statistics
     */
    function getAggregatorStats() external view returns (
        uint256 _totalAgents,
        uint256 _totalRecords,
        uint256 _averageReputation,
        uint256 _activeAgents
    ) {
        // The active window expires lazily — a stale epoch reports zero
        // actives until the next update re-arms the counter.
        uint256 currentEpoch = block.timestamp / ACTIVE_WINDOW_SECONDS + 1;
        return (
            totalAgents,
            recordCounter,
            totalAgents > 0 ? reputationScoreSum / totalAgents : 0,
            currentEpoch == activeWindowStart ? agentsActiveInWindow : 0
        );
    }
}
