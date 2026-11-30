// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/security/Pausable.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import "../interfaces/IModularContracts.sol";
import "./ContractRegistry.sol";

/**
 * @title RewardDistributor
 * @dev Multi-token reward distribution engine with automated claiming
 * @notice Integrates with AgentStaking, TreasuryManager, and PerformanceAggregator
 */
contract RewardDistributor is IRewardDistributor, Ownable, ReentrancyGuard, Pausable {
    using SafeERC20 for IERC20;

    // State variables
    uint256 public version = 1;
    ContractRegistry public registry;
    address public performanceAggregator;
    address public stakingPoolFactory;

    // Reward pool
    struct RewardPool {
        uint256 poolId;
        address token;
        uint256 totalRewards;
        uint256 distributedRewards;
        uint256 claimedRewards;
        bool isActive;
        uint256 createdAt;
        address creator;
        string description;
    }

    // Reward claim
    struct RewardClaim {
        uint256 claimId;
        uint256 poolId;
        address recipient;
        uint256 amount;
        uint256 claimedAt;
        bool isClaimed;
        bytes32 merkleProof; // For batch claims
    }

    // Performance-based reward
    struct PerformanceReward {
        uint256 rewardId;
        address agent;
        uint256 baseAmount;
        uint256 performanceMultiplier; // In basis points (10000 = 1x)
        uint256 finalAmount;
        bool isDistributed;
        uint256 distributedAt;
        // Pool the reward pays out of — always a live pool id since
        // createPerformanceReward requires validPool (#3559).
        uint256 poolId;
    }

    // Mappings
    mapping(uint256 => RewardPool) public rewardPools;
    mapping(uint256 => RewardClaim) public rewardClaims;
    mapping(uint256 => PerformanceReward) public performanceRewards;
    mapping(address => uint256[]) public userClaims;
    mapping(address => uint256) public userTotalRewards;
    mapping(address => mapping(address => uint256)) public userTokenRewards; // user => token => amount
    mapping(uint256 => uint256[]) public poolClaims;
    mapping(address => uint256[]) public agentPerformanceRewards;

    // Token amounts earmarked for reward pools: incremented by totalRewards
    // when a pool is created (the tokens are pulled at creation), decremented
    // by claim.amount on each claimReward. emergencyWithdraw may only take
    // the balance above this reserve so pool backing cannot be drained.
    mapping(address => uint256) public reservedByToken;

    // Counters
    uint256 public poolCounter;
    uint256 public claimCounter;
    uint256 public performanceRewardCounter;
    uint256[] public activePoolIds;

    // Constants
    uint256 public constant MIN_REWARD_AMOUNT = 1 * 10**18; // 1 token minimum
    uint256 public constant MAX_PERFORMANCE_MULTIPLIER = 50000; // 5x max multiplier
    uint256 public constant DEFAULT_PERFORMANCE_MULTIPLIER = 10000; // 1x default
    uint256 public constant CLAIM_FEE_PERCENTAGE = 10; // 0.1% claim fee
    uint256 public constant BASIS_POINTS = 10000;

    // Events
    event RewardPoolCreated(uint256 indexed poolId, address indexed token, uint256 totalRewards, string description);
    event RewardsDistributed(uint256 indexed poolId, uint256 recipientCount, uint256 totalAmount);
    event RewardClaimed(uint256 indexed claimId, address indexed recipient, uint256 amount);
    event PerformanceRewardCreated(uint256 indexed rewardId, address indexed agent, uint256 baseAmount);
    event PerformanceRewardDistributed(uint256 indexed rewardId, address indexed agent, uint256 finalAmount);
    event PoolDeactivated(uint256 indexed poolId);
    event IntegrationAddressUpdated(string indexed contractId, address indexed newAddress);

    // Errors
    error InvalidAmount(uint256 amount);
    error PoolNotFound(uint256 poolId);
    error PoolNotActive(uint256 poolId);
    error InsufficientPoolBalance(uint256 poolId, uint256 requested, uint256 available);
    error InsufficientBalance(uint256 requested, uint256 available);
    error ClaimNotFound(uint256 claimId);
    error ClaimAlreadyUsed(uint256 claimId);
    error InvalidRecipient(address recipient);
    error InvalidToken(address token);
    error PerformanceMultiplierTooHigh(uint256 multiplier);
    error RegistryNotSet();
    error NotAuthorized();

    modifier validAmount(uint256 amount) {
        if (amount < MIN_REWARD_AMOUNT) revert InvalidAmount(amount);
        _;
    }

    modifier validPool(uint256 poolId) {
        if (rewardPools[poolId].poolId == 0) revert PoolNotFound(poolId);
        if (!rewardPools[poolId].isActive) revert PoolNotActive(poolId);
        _;
    }

    modifier validRecipient(address recipient) {
        if (recipient == address(0)) revert InvalidRecipient(recipient);
        _;
    }

    modifier onlyAuthorized() {
        if (msg.sender != owner() && msg.sender != stakingPoolFactory && msg.sender != performanceAggregator) {
            revert NotAuthorized();
        }
        _;
    }

    modifier registrySet() {
        if (address(registry) == address(0)) revert RegistryNotSet();
        _;
    }

    constructor() {}

    /**
     * @dev Initialize the reward distributor (implements IModularContract)
     */
    function initialize(address _registry) external override onlyOwner {
        require(address(registry) == address(0), "Already initialized");
        registry = ContractRegistry(_registry);

        // Register this contract if not already registered
        bytes32 contractId = keccak256(abi.encodePacked("RewardDistributor"));
        try registry.getContract(contractId) returns (address) {
            // Already registered, skip
        } catch {
            // Not registered, register now
            registry.registerContract(contractId, address(this));
        }

        // Get integration addresses from registry
        try registry.getContract(keccak256(abi.encodePacked("PerformanceAggregator"))) returns (address perfAddress) {
            performanceAggregator = perfAddress;
        } catch {
            // PerformanceAggregator not found, keep as zero address
        }

        try registry.getContract(keccak256(abi.encodePacked("StakingPoolFactory"))) returns (address stakingAddress) {
            stakingPoolFactory = stakingAddress;
        } catch {
            // StakingPoolFactory not found, keep as zero address
        }
    }

    /**
     * @dev #3575: re-resolve registry integrations after ContractRegistry
     * updateContract repoints an id — initialize() caches these once and
     * would otherwise keep calling the stale implementation. A deregistered
     * id resolves back to address(0).
     */
    function refreshDependencies() external onlyOwner {
        try registry.getContract(keccak256(abi.encodePacked("PerformanceAggregator"))) returns (address perfAddress) {
            performanceAggregator = perfAddress;
        } catch {
            performanceAggregator = address(0);
        }
        try registry.getContract(keccak256(abi.encodePacked("StakingPoolFactory"))) returns (address stakingAddress) {
            stakingPoolFactory = stakingAddress;
        } catch {
            stakingPoolFactory = address(0);
        }
    }

    /**
     * @dev Update the PerformanceAggregator integration address. initialize
     * freezes whatever the registry held at that moment — a dependency
     * registered later stays invisible forever without this (#3559).
     */
    function setPerformanceAggregator(address _aggregator) external onlyOwner {
        require(_aggregator != address(0), "Invalid address");
        performanceAggregator = _aggregator;
        emit IntegrationAddressUpdated("PerformanceAggregator", _aggregator);
    }

    /**
     * @dev Update the StakingPoolFactory integration address (#3559).
     */
    function setStakingPoolFactory(address _factory) external onlyOwner {
        require(_factory != address(0), "Invalid address");
        stakingPoolFactory = _factory;
        emit IntegrationAddressUpdated("StakingPoolFactory", _factory);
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
     * @dev Create a reward pool
     */
    function createRewardPool(address token, uint256 totalRewards)
        external
        override
        onlyAuthorized
        whenNotPaused
        validAmount(totalRewards)
        nonReentrant
        returns (uint256)
    {
        if (token == address(0)) revert InvalidToken(token);

        uint256 poolId = ++poolCounter;
        rewardPools[poolId] = RewardPool({
            poolId: poolId,
            token: token,
            totalRewards: totalRewards,
            distributedRewards: 0,
            claimedRewards: 0,
            isActive: true,
            createdAt: block.timestamp,
            creator: msg.sender,
            description: ""
        });

        // Fund the pool at creation: the bookkeeping totalRewards is only
        // ever backed by tokens actually held by this contract.
        IERC20(token).safeTransferFrom(msg.sender, address(this), totalRewards);
        reservedByToken[token] += totalRewards;

        activePoolIds.push(poolId);

        emit RewardPoolCreated(poolId, token, totalRewards, "");
        return poolId;
    }

    /**
     * @dev Create a reward pool with description
     */
    function createRewardPoolWithDescription(
        address token,
        uint256 totalRewards,
        string memory description
    )
        external
        onlyAuthorized
        whenNotPaused
        validAmount(totalRewards)
        nonReentrant
        returns (uint256)
    {
        if (token == address(0)) revert InvalidToken(token);

        uint256 poolId = ++poolCounter;
        rewardPools[poolId] = RewardPool({
            poolId: poolId,
            token: token,
            totalRewards: totalRewards,
            distributedRewards: 0,
            claimedRewards: 0,
            isActive: true,
            createdAt: block.timestamp,
            creator: msg.sender,
            description: description
        });

        // Fund the pool at creation (see createRewardPool).
        IERC20(token).safeTransferFrom(msg.sender, address(this), totalRewards);
        reservedByToken[token] += totalRewards;

        activePoolIds.push(poolId);

        emit RewardPoolCreated(poolId, token, totalRewards, description);
        return poolId;
    }

    /**
     * @dev Distribute rewards to multiple recipients
     */
    function distributeRewards(uint256 poolId, address[] memory recipients, uint256[] memory amounts)
        external
        override
        onlyAuthorized
        whenNotPaused
        validPool(poolId)
        nonReentrant
    {
        require(recipients.length == amounts.length, "Array length mismatch");

        RewardPool storage pool = rewardPools[poolId];
        uint256 totalAmount = 0;

        // Calculate total amount and check pool balance
        for (uint256 i = 0; i < amounts.length; i++) {
            require(recipients[i] != address(0), "Invalid recipient");
            totalAmount += amounts[i];
        }

        uint256 availableBalance = pool.totalRewards - pool.distributedRewards;
        if (totalAmount > availableBalance) {
            revert InsufficientPoolBalance(poolId, totalAmount, availableBalance);
        }

        // Create claims and update user balances
        for (uint256 i = 0; i < recipients.length; i++) {
            if (amounts[i] > 0) {
                _createClaim(poolId, recipients[i], amounts[i]);
            }
        }

        emit RewardsDistributed(poolId, recipients.length, totalAmount);
    }

    /**
     * @dev Create a claim against a pool and update all bookkeeping.
     * Caller must have already verified pool balance covers the amount.
     */
    function _createClaim(uint256 poolId, address recipient, uint256 amount) internal returns (uint256 claimId) {
        claimId = ++claimCounter;

        rewardClaims[claimId] = RewardClaim({
            claimId: claimId,
            poolId: poolId,
            recipient: recipient,
            amount: amount,
            claimedAt: 0,
            isClaimed: false,
            merkleProof: bytes32(0)
        });

        userClaims[recipient].push(claimId);
        userTotalRewards[recipient] += amount;
        userTokenRewards[recipient][rewardPools[poolId].token] += amount;
        poolClaims[poolId].push(claimId);
        rewardPools[poolId].distributedRewards += amount;
    }

    /**
     * @dev Claim a reward
     */
    function claimReward(uint256 claimId)
        external
        override
        whenNotPaused
        nonReentrant
    {
        RewardClaim storage claim = rewardClaims[claimId];

        if (claim.claimId == 0) revert ClaimNotFound(claimId);
        if (claim.isClaimed) revert ClaimAlreadyUsed(claimId);
        if (msg.sender != claim.recipient) revert InvalidRecipient(msg.sender);

        // Mark as claimed
        claim.isClaimed = true;
        claim.claimedAt = block.timestamp;

        // Update pool
        RewardPool storage pool = rewardPools[claim.poolId];
        pool.claimedRewards += claim.amount;
        reservedByToken[pool.token] -= claim.amount;

        // Calculate claim fee
        uint256 fee = (claim.amount * CLAIM_FEE_PERCENTAGE) / BASIS_POINTS;
        uint256 netAmount = claim.amount - fee;

        // Transfer tokens
        IERC20(pool.token).safeTransfer(claim.recipient, netAmount);

        // Transfer fee to owner
        if (fee > 0) {
            IERC20(pool.token).safeTransfer(owner(), fee);
        }

        emit RewardClaimed(claimId, claim.recipient, netAmount);
    }

    /**
     * @dev Create performance-based reward
     */
    function createPerformanceReward(address agent, uint256 baseAmount, uint256 poolId)
        external
        onlyAuthorized
        whenNotPaused
        validAmount(baseAmount)
        validPool(poolId)
        nonReentrant
    {
        if (agent == address(0)) revert InvalidRecipient(agent);

        uint256 rewardId = ++performanceRewardCounter;

        // Get performance multiplier from PerformanceAggregator
        uint256 performanceMultiplier = DEFAULT_PERFORMANCE_MULTIPLIER;
        if (performanceAggregator != address(0)) {
            try IPerformanceAggregator(performanceAggregator).getReputationScore(agent) returns (uint256 reputation) {
                performanceMultiplier = IPerformanceAggregator(performanceAggregator).calculateAPYMultiplier(reputation);
                if (performanceMultiplier > MAX_PERFORMANCE_MULTIPLIER) {
                    performanceMultiplier = MAX_PERFORMANCE_MULTIPLIER;
                }
            } catch {
                // Use default multiplier if call fails
                performanceMultiplier = DEFAULT_PERFORMANCE_MULTIPLIER;
            }
        }

        uint256 finalAmount = (baseAmount * performanceMultiplier) / BASIS_POINTS;

        performanceRewards[rewardId] = PerformanceReward({
            rewardId: rewardId,
            agent: agent,
            baseAmount: baseAmount,
            performanceMultiplier: performanceMultiplier,
            finalAmount: finalAmount,
            isDistributed: false,
            distributedAt: 0,
            poolId: poolId
        });

        agentPerformanceRewards[agent].push(rewardId);

        emit PerformanceRewardCreated(rewardId, agent, baseAmount);
    }

    /**
     * @dev Distribute performance reward
     */
    function distributePerformanceReward(uint256 rewardId)
        external
        onlyAuthorized
        whenNotPaused
        nonReentrant
    {
        PerformanceReward storage reward = performanceRewards[rewardId];

        if (reward.rewardId == 0) revert ClaimNotFound(rewardId);
        if (reward.isDistributed) revert ClaimAlreadyUsed(rewardId);

        // Mark as distributed
        reward.isDistributed = true;
        reward.distributedAt = block.timestamp;

        // Turn the reward into a real claim against its pool so the
        // agent can actually be paid (previously this only bumped
        // userTotalRewards — a counter nothing could pay out). poolId is
        // always a live pool: createPerformanceReward requires validPool,
        // so the old poolId == 0 counter-only branch was dead (#3559).
        RewardPool storage pool = rewardPools[reward.poolId];
        uint256 availableBalance = pool.totalRewards - pool.distributedRewards;
        if (reward.finalAmount > availableBalance) {
            revert InsufficientPoolBalance(reward.poolId, reward.finalAmount, availableBalance);
        }
        _createClaim(reward.poolId, reward.agent, reward.finalAmount);

        emit PerformanceRewardDistributed(rewardId, reward.agent, reward.finalAmount);
    }

    /**
     * @dev Get pool balance
     */
    function getPoolBalance(uint256 poolId) external view override returns (uint256) {
        RewardPool memory pool = rewardPools[poolId];
        return pool.totalRewards - pool.distributedRewards;
    }

    /**
     * @dev Get user rewards
     */
    function getUserRewards(address user) external view override returns (uint256) {
        return userTotalRewards[user];
    }

    /**
     * @dev Get user rewards for specific token
     */
    function getUserTokenRewards(address user, address token) external view returns (uint256) {
        return userTokenRewards[user][token];
    }

    /**
     * @dev Get user claim IDs
     */
    function getUserClaims(address user) external view returns (uint256[] memory) {
        return userClaims[user];
    }

    /**
     * @dev Get pool claim IDs
     */
    function getPoolClaims(uint256 poolId) external view returns (uint256[] memory) {
        return poolClaims[poolId];
    }

    /**
     * @dev Get agent performance reward IDs
     */
    function getAgentPerformanceRewards(address agent) external view returns (uint256[] memory) {
        return agentPerformanceRewards[agent];
    }

    /**
     * @dev Get active pool IDs
     */
    function getActivePoolIds() external view returns (uint256[] memory) {
        return activePoolIds;
    }

    /**
     * @dev Get pool details
     */
    function getPoolDetails(uint256 poolId) external view returns (
        address token,
        uint256 totalRewards,
        uint256 distributedRewards,
        uint256 claimedRewards,
        bool isActive,
        string memory description
    ) {
        RewardPool memory pool = rewardPools[poolId];
        return (
            pool.token,
            pool.totalRewards,
            pool.distributedRewards,
            pool.claimedRewards,
            pool.isActive,
            pool.description
        );
    }

    /**
     * @dev Get claim details
     */
    function getClaimDetails(uint256 claimId) external view returns (
        uint256 poolId,
        address recipient,
        uint256 amount,
        bool isClaimed,
        uint256 claimedAt
    ) {
        RewardClaim memory claim = rewardClaims[claimId];
        return (
            claim.poolId,
            claim.recipient,
            claim.amount,
            claim.isClaimed,
            claim.claimedAt
        );
    }

    /**
     * @dev Deactivate a reward pool
     */
    function deactivatePool(uint256 poolId) external onlyAuthorized validPool(poolId) {
        RewardPool storage pool = rewardPools[poolId];
        pool.isActive = false;

        // Release the never-distributable remainder from the token reserve.
        // Claims already created stay reserved until claimed (claimReward
        // releases per claim); the undistributed tail can never be claimed
        // once the pool is inactive, so holding it reserved would lock it
        // forever (#3558). The tokens stay in the contract as unreserved
        // surplus, retrievable via emergencyWithdraw.
        uint256 undistributed = pool.totalRewards - pool.distributedRewards;
        if (undistributed > 0) {
            reservedByToken[pool.token] -= undistributed;
        }

        // Remove from active pools
        for (uint256 i = 0; i < activePoolIds.length; i++) {
            if (activePoolIds[i] == poolId) {
                activePoolIds[i] = activePoolIds[activePoolIds.length - 1];
                activePoolIds.pop();
                break;
            }
        }

        emit PoolDeactivated(poolId);
    }

    /**
     * @dev Emergency withdraw tokens
     */
    function emergencyWithdraw(address token, uint256 amount) external onlyOwner {
        if (token == address(0)) revert InvalidToken(token);

        // Pool-backing tokens are reserved: only the surplus above
        // reservedByToken may leave through this path.
        uint256 balance = IERC20(token).balanceOf(address(this));
        uint256 reserved = reservedByToken[token];
        uint256 unreserved = balance > reserved ? balance - reserved : 0;
        if (amount > unreserved) revert InsufficientBalance(amount, unreserved);

        IERC20(token).safeTransfer(msg.sender, amount);
    }

    /**
     * @dev Get reward distributor statistics
     */
    function getRewardStats() external view returns (
        uint256 totalPools,
        uint256 activePools,
        uint256 totalClaims,
        uint256 totalDistributed,
        uint256 totalClaimed
    ) {
        uint256 _activePools = 0;
        uint256 _totalDistributed = 0;
        uint256 _totalClaimed = 0;

        for (uint256 i = 0; i < activePoolIds.length; i++) {
            RewardPool memory pool = rewardPools[activePoolIds[i]];
            if (pool.isActive) {
                _activePools++;
                _totalDistributed += pool.distributedRewards;
                _totalClaimed += pool.claimedRewards;
            }
        }

        return (
            poolCounter,
            _activePools,
            claimCounter,
            _totalDistributed,
            _totalClaimed
        );
    }
}
