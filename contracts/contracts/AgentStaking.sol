// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/security/Pausable.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import "@openzeppelin/contracts/utils/cryptography/SignatureChecker.sol";
import "./PerformanceVerifier.sol";
import "./AIToken.sol";

/**
 * @title Agent Staking System
 * @dev Reputation-based yield farming for AI agents with dynamic APY calculation
 * @notice Allows users to stake AITBC tokens on agent wallets and earn rewards based on agent performance
 */
contract AgentStaking is Ownable, ReentrancyGuard, Pausable, EIP712 {

    // State variables
    IERC20 public paymentToken;
    // #3550: performanceVerifier was stored but never read — removed. The
    // constructor keeps the parameter for deploy-script/ABI compatibility.

    uint256 public stakeCounter;
    uint256 public baseAPY = 500; // 5% base APY in basis points
    uint256 public maxAPY = 2000; // 20% max APY in basis points
    uint256 public minStakeAmount = 100 * 10**18; // 100 AITBC minimum
    uint256 public maxStakeAmount = 100000 * 10**18; // 100k AITBC maximum
    uint256 public unbondingPeriod = 7 days;
    // #3550: rewardDistributionInterval removed — written once, never read.
    uint256 public platformFeePercentage = 100; // 1% platform fee
    // Deprecated (#3531): unbonding cannot begin before endTime, so no exit
    // is ever "early" — kept only so the public getter stays in the ABI.
    uint256 public earlyUnbondPenalty = 1000; // 10% penalty for early unbonding

    // Precision scale for the pool reward-per-share accumulator (#3536).
    // accRewardPerShare and the per-staker entitlement products are scaled by
    // this factor; entitlement in token wei is (shares * acc) / REWARD_SCALE.
    // 1e18 keeps the per-distribution accumulator floor below
    // totalStaked/1e18 wei of reward value -- sub-wei dust for any realistic
    // pool -- and that remainder is tracked in StakingPool.undistributedRewards
    // rather than lost. Internal: nothing outside this contract reads it.
    uint256 internal constant REWARD_SCALE = 1e18;

    // Rate limiting state variables
    uint256 public maxStakesPerDay = 10; // Maximum stakes per user per day
    uint256 public maxStakesPerUser = 50; // Maximum total stakes per user
    uint256 public stakeCooldown = 1 minutes; // Cooldown between stakes
    mapping(address => uint256) public userStakeCount; // Open (unsettled) stakes per user (#3548)
    mapping(address => uint256) public dailyStakeCount; // Stakes per day per user
    mapping(address => uint256) public lastStakeTime; // Last stake time per user
    mapping(address => uint256) public dailyStakeTimestamp; // Timestamp for daily stake count reset

    // Staking status
    enum StakeStatus { ACTIVE, UNBONDING, COMPLETED, SLASHED }

    // Agent performance tier
    enum PerformanceTier { BRONZE, SILVER, GOLD, PLATINUM, DIAMOND }

    // Structs
    struct Stake {
        uint256 stakeId;
        address staker;
        address agentWallet;
        uint256 amount;
        uint256 lockPeriod;
        uint256 startTime;
        uint256 endTime;
        StakeStatus status;
        uint256 accumulatedRewards;
        uint256 lastRewardTime;
        // APY/tier snapshot (#3535): for an ACTIVE stake the live values are
        // derived from the agent's current tier at read time; these fields
        // are written at creation and refreshed on addToStake, and are the
        // historical record once the stake leaves ACTIVE.
        uint256 currentAPY;
        PerformanceTier agentTier;
        bool autoCompound;
        // Timestamp of the most recent slash (#1461). The appeal window is
        // measured from this, not lastRewardTime -- lastRewardTime is set at
        // stake creation and only refreshed by _calculateRewards, so for any
        // stake older than appealWindow the old check had already expired
        // before the slash even happened.
        uint256 slashedAt;
    }

    struct AgentMetrics {
        address agentWallet;
        uint256 totalStaked;
        uint256 stakerCount;
        uint256 totalRewardsDistributed;
        uint256 averageAccuracy;
        uint256 totalSubmissions;
        uint256 successfulSubmissions;
        uint256 lastUpdateTime;
        PerformanceTier currentTier;
        uint256 tierScore;
    }

    struct StakingPool {
        address agentWallet;
        uint256 totalStaked;
        uint256 totalRewards;
        uint256 poolAPY;
        uint256 lastDistributionTime;
        // #3536: reward-per-share accumulator. distributeAgentEarnings used to
        // loop every staker and write pendingRewards -- O(stakers) per call at
        // ~27k gas each, so ~1.1k stakers pushed distribution past the block
        // gas limit. Rewards now accrue lazily: accRewardPerShare grows by
        // (effectiveAmount * REWARD_SCALE) / totalStaked per call and each
        // staker's claimable is pendingRewards + shares*acc/SCALE - rewardDebt,
        // settled on demand by claimPoolRewards / pendingPoolRewards and by
        // _updateStakingPool before every share mutation.
        //
        // These two scalars sit ahead of the first mapping member on purpose:
        // the auto-generated stakingPools() getter stops at the first mapping,
        // so fields declared after it would be invisible to callers.
        uint256 accRewardPerShare;
        // Reward tokens received for this pool but not yet committed to the
        // accumulator -- the per-distribution floor remainder, rolled into
        // the next distribution's effectiveAmount so the dust is recovered
        // rather than stranded. Conservative lower bound of the true
        // unclaimable dust (per-staker settle floors add a bounded <1 wei per
        // staker per share-change on top, same order as the pre-fix loss).
        uint256 undistributedRewards;
        mapping(address => uint256) stakerShares;
        // Earnings distributed to a staker but not yet withdrawn. Pull-based: the
        // distributor credits, the staker claims. Previously the distributor tried to
        // push the reward into one of the staker's stake records, which required an
        // unbounded scan and silently dropped the reward when no ACTIVE stake was found.
        mapping(address => uint256) pendingRewards;
        // rewardDebt[staker] = floor(stakerShares[staker] * accRewardPerShare /
        // REWARD_SCALE) at the staker's last settle. The delta to the current
        // floor is the unsettled accrual; re-baselined on every share change.
        mapping(address => uint256) rewardDebt;
        // Live-member count for this pool. stakers used to be an address[]
        // plus a position map so zero-share exits could swap-remove in O(1);
        // #3536 dropped the array entirely because its only consumers were
        // this count (getStakingPool's stakerCount and the distribution
        // event). The stakingPools() getter returns every value-type member
        // in declaration order (mappings are skipped), so this lands as the
        // 8th getter component.
        uint256 stakerCount;
    }

    // Mappings
    mapping(uint256 => Stake) public stakes;
    mapping(address => uint256[]) public stakerStakes;
    mapping(address => uint256[]) public agentStakes;
    // Active stakes per agent (#1465). agentStakes is append-only history --
    // completed, unbonded and slashed ids are never removed. agentActiveStakes
    // holds only stakes that can still accrue APY and is kept in sync on
    // every status transition by _addAgentActiveStake / _removeAgentActiveStake
    // (O(1) swap-remove); it backs getAgentActiveStakes. The tier-change loop
    // it was built for was removed in #3535 -- stake APY/tier are now derived
    // lazily at read time, so no refresh pass exists to bound.
    mapping(address => uint256[]) public agentActiveStakes;
    // Position of stakeId inside agentActiveStakes[stakes[stakeId].agentWallet].
    // A stake belongs to exactly one agent, so a single index map suffices.
    mapping(uint256 => uint256) public agentActiveStakeIndex;
    mapping(address => AgentMetrics) public agentMetrics;
    // Consecutive failed submissions per agent (#3541). checkAndSlashAgent's
    // missed-jobs branch used to compute lifetime failures
    // (totalSubmissions - successfulSubmissions), so an agent with 6 misses
    // scattered across 100 jobs stayed slashable forever. This counter
    // resets on every successful submission. Kept out of AgentMetrics so
    // getAgentMetrics' return tuple is unchanged.
    mapping(address => uint256) public consecutiveMissedJobs;
    mapping(address => StakingPool) public stakingPools;
    mapping(PerformanceTier => uint256) public tierMultipliers;
    mapping(uint256 => uint256) public lockPeriodMultipliers;

    // Slashing mechanism
    struct SlashingCondition {
        uint256 minAccuracyThreshold; // Minimum accuracy percentage (e.g., 50)
        uint256 maxMissedJobs; // Maximum consecutive missed jobs
        uint256 slashingPercentage; // Percentage to slash (e.g., 10 for 10%)
    }

    struct SlashAppeal {
        uint256 stakeId;
        address appellant;
        string reason;
        uint256 appealTime;
        bool resolved;
        bool approved;
    }

    // An opened slash round (#3530): continueSlashing may only finish a round
    // started by checkAndSlashAgent or reportMaliciousAgent, at the percentage
    // and stake-count snapshot recorded here. endIndex bounds the walk so
    // stakes appended after the round opened are never touched. Packed into
    // one storage slot -- AgentStaking sits at the 24KB size limit.
    struct SlashRound {
        uint128 endIndex;
        uint8 slashingPercentage;
    }

    mapping(address => SlashingCondition) public slashingConditions;
    mapping(uint256 => SlashAppeal) public slashAppeals;
    // #3532: confiscated slash shares are escrowed per stake until the
    // appeal window closes instead of paying the owner at slash time, so an
    // approved appeal can refund the share. Reporter rewards are paid
    // immediately but recovered from this agent's proceeds at collect time.
    mapping(uint256 => uint256) internal stakeSlashProceeds;
    mapping(address => uint256) internal slashRewardDebt;

    uint256 public defaultMinAccuracy = 50; // 50%
    uint256 public defaultMaxMissedJobs = 5;
    uint256 public defaultSlashingPercentage = 10; // 10%
    // #3550: appealCooldown removed — declared but never enforced.
    uint256 public appealWindow = 3 days;
    uint256 public slashReporterReward = 500; // 5% of slashed amount

    // Slashing is bounded per call. Anyone can stake on an agent, so an agent that opened
    // thousands of small stakes on itself could push _slashAllStakesForAgent past the block
    // gas limit and become permanently un-slashable. Slashing now walks at most
    // maxSlashBatch stakes per call and records how far it got, so it can always complete
    // across several calls.
    uint256 public maxSlashBatch = 100;

    // Index into agentStakes[agent] of the first stake not yet considered for slashing.
    // Forward-only: every stake below this index has already been slashed or was not
    // eligible. An approved appeal no longer reactivates a stake (#3532 R1
    // ruling -- refund without resurrection), so nothing is ever re-appended
    // below this cursor; new stakes are appended above it.
    mapping(address => uint256) public slashProgress;

    // Open slash rounds (#3530), internal not public: the auto-getter costs
    // ~200 bytes and this contract sits at the 24KB size limit. endIndex == 0
    // means no round was ever opened for the agent.
    mapping(address => SlashRound) internal slashRounds;

    // Oracle protection
    mapping(address => bool) public authorizedOracles;
    uint256 public oracleCount;
    address[] public oracleList;
    uint256 public performanceUpdateDelay = 1 hours;
    mapping(address => uint256) public lastPerformanceUpdateTime;
    mapping(address => uint256) public oracleNonces;

    struct OracleReputation {
        uint256 totalUpdates;
        uint256 successfulUpdates;
        uint256 disputedUpdates;
        uint256 reputationScore; // 0-100
    }

    mapping(address => OracleReputation) public oracleReputations;
    uint256 public oracleRotationPeriod = 30 days;
    uint256 public lastOracleRotation;

    // Arrays
    address[] public supportedAgents;
    uint256[] public activeStakeIds;
    // Position of stakeId inside the GLOBAL activeStakeIds list (#3534).
    // activeStakeIds spans every agent's stakes, so the per-agent
    // agentActiveStakeIndex cannot be reused; this map plays the same role
    // for the global list and is kept in sync by _addActiveStakeId /
    // _removeActiveStakeId (O(1) swap-remove).
    mapping(uint256 => uint256) public activeStakeIndex;

    // Events
    event StakeCreated(
        uint256 indexed stakeId,
        address indexed staker,
        address indexed agentWallet,
        uint256 amount,
        uint256 lockPeriod,
        uint256 apy
    );

    // Rate limiting events
    event StakeRateLimitExceeded(address indexed staker, string reason);
    event RateLimitParametersUpdated(uint256 maxStakesPerDay, uint256 maxStakesPerUser, uint256 stakeCooldown);

    event StakeUpdated(
        uint256 indexed stakeId,
        uint256 newAmount,
        uint256 newAPY
    );

    event RewardsDistributed(
        uint256 indexed stakeId,
        address indexed staker,
        uint256 rewardAmount,
        uint256 platformFee
    );

    // #3550: StakeUnbonded removed — it fired at completion, 7+ days after
    // unbonding actually started. UnbondingStarted now marks the real
    // transition in unbondStake.
    event UnbondingStarted(
        uint256 indexed stakeId,
        address indexed staker,
        uint256 amount
    );

    event StakeCompleted(
        uint256 indexed stakeId,
        address indexed staker,
        uint256 totalAmount,
        uint256 totalRewards
    );

    event AgentTierUpdated(
        address indexed agentWallet,
        PerformanceTier oldTier,
        PerformanceTier newTier,
        uint256 tierScore
    );

    // Slashing events
    event StakeSlashed(
        uint256 indexed stakeId,
        address indexed staker,
        uint256 slashedAmount,
        string reason
    );
    event SlashAppealFiled(
        uint256 indexed stakeId,
        address indexed appellant,
        string reason
    );
    event SlashAppealApproved(uint256 indexed stakeId);
    event SlashAppealRejected(uint256 indexed stakeId);
    event SlashingIncomplete(address indexed agentWallet, uint256 nextIndex, uint256 remaining);
    event MaxSlashBatchUpdated(uint256 oldValue, uint256 newValue);
    event MaliciousAgentReported(
        address indexed agentWallet,
        address indexed reporter,
        uint256 reward
    );

    // Oracle events
    event OracleAdded(address indexed oracle);
    event OracleRemoved(address indexed oracle);
    event OracleRotated(address indexed oldOracle, address indexed newOracle);
    event OracleRemovedForLowReputation(address indexed oracle, uint256 reputation);
    event PerformanceUpdateWithSignature(address indexed oracle, address indexed agentWallet);

    event PoolRewardsDistributed(
        address indexed agentWallet,
        uint256 totalRewards,
        uint256 stakerCount
    );

    event PoolRewardsClaimed(
        address indexed agentWallet,
        address indexed staker,
        uint256 amount
    );

    event PlatformFeeCollected(
        uint256 indexed stakeId,
        uint256 feeAmount,
        address indexed collector
    );

    // Errors — custom errors keep the deployed bytecode under the EIP-170
    // 24KB limit where long revert strings would not fit (#3533). A few newer
    // checks still use string reverts where tests pin the exact reason.
    error StakeNotFound();
    error AgentNotSupported();
    error InsufficientBalance();
    error MaxStakesPerUserExceeded();
    error MaxDailyStakesExceeded();
    error StakeCooldownNotElapsed();
    error TransferFailed();
    error StakeNotUnbonding();
    error NoEarningsToDistribute();
    error NoStakersInPool();
    error InvalidAgentAddress();
    error AgentAlreadySupported();
    error AgentHasActiveStakes();
    error BaseAPYExceedsMax();
    error MaxAPYTooHigh();
    error PlatformFeeTooHigh();
    error NoAmountToSlash();
    error AgentNotFound();
    error NotSlashed();
    error SlashTimeNotRecorded();
    error AppealAlreadyFiled();
    error NoAppealFound();
    error AlreadyResolved();
    error InvalidAccuracyThreshold();
    error InvalidSlashPercentage();
    error InvalidOracleAddress();
    error OracleNotAuthorized();
    error OldOracleNotAuthorized();
    error NewOracleAlreadyAuthorized();
    error RotationTooSoon();
    error MaxStakesPerDayTooLow();
    error MaxStakesPerDayTooHigh();
    error MaxStakesPerUserTooLow();
    error MaxStakesPerUserTooHigh();
    error CooldownTooLong();
    error NotStakeOwner();
    error NotAuthorizedOracle();
    error InvalidStakeAmount();
    error LockPeriodTooShort();
    error LockPeriodTooLong();
    error LockPeriodNotEnded();
    error StakeNotActive();
    error StakeNotSlashable();
    error UnbondingPeriodNotEnded();
    error StakeNotSlashed();
    error NoRewardsToClaim();
    error UpdateTooFrequent();
    error InvalidPercentage();
    error NothingLeftToSlash();
    error InvalidBatchSize();
    error AppealWindowExpired();
    error StakeNoLongerSlashed();
    error NoPerformanceSubmissions();
    error OracleAlreadyAuthorized();
    error SignatureExpired();
    error SignatureTimestampInFuture();
    error InvalidNonce();

    // Modifiers
    modifier stakeExists(uint256 _stakeId) {
        if (_stakeId >= stakeCounter) revert StakeNotFound();
        _;
    }

    modifier onlyStakeOwner(uint256 _stakeId) {
        if (stakes[_stakeId].staker != msg.sender) revert NotStakeOwner();
        _;
    }

    modifier supportedAgent(address _agentWallet) {
        if (agentMetrics[_agentWallet].agentWallet == address(0)) revert AgentNotSupported();
        _;
    }

    modifier onlyAuthorizedOracle() {
        if (!authorizedOracles[msg.sender]) revert NotAuthorizedOracle();
        _;
    }

    modifier validStakeAmount(uint256 _amount) {
        if (_amount < minStakeAmount || _amount > maxStakeAmount) revert InvalidStakeAmount();
        _;
    }

    modifier sufficientBalance(uint256 _amount) {
        if (paymentToken.balanceOf(msg.sender) < _amount) revert InsufficientBalance();
        _;
    }

    constructor(address _paymentToken, address _performanceVerifier)
        EIP712("AgentStaking", "1")
    {
        paymentToken = IERC20(_paymentToken);
        // #3550: _performanceVerifier is accepted for deploy compatibility
        // but no longer stored — nothing ever read it.

        // Set tier multipliers (in basis points)
        tierMultipliers[PerformanceTier.BRONZE] = 1000; // 1x
        tierMultipliers[PerformanceTier.SILVER] = 1200; // 1.2x
        tierMultipliers[PerformanceTier.GOLD] = 1500;   // 1.5x
        tierMultipliers[PerformanceTier.PLATINUM] = 2000; // 2x
        tierMultipliers[PerformanceTier.DIAMOND] = 3000; // 3x

        // Set lock period multipliers
        lockPeriodMultipliers[30 days] = 1100;   // 1.1x for 30 days
        lockPeriodMultipliers[90 days] = 1250;   // 1.25x for 90 days
        lockPeriodMultipliers[180 days] = 1500;  // 1.5x for 180 days
        lockPeriodMultipliers[365 days] = 2000;  // 2x for 365 days
    }

    /**
     * @dev Creates a new stake on an agent wallet
     * @param _agentWallet Address of the agent wallet
     * @param _amount Amount to stake
     * @param _lockPeriod Lock period in seconds
     * @param _autoCompound Whether to auto-compound rewards
     */
    function stakeOnAgent(
        address _agentWallet,
        uint256 _amount,
        uint256 _lockPeriod,
        bool _autoCompound
    ) external
        whenNotPaused
        supportedAgent(_agentWallet)
        validStakeAmount(_amount)
        sufficientBalance(_amount)
        nonReentrant
        returns (uint256)
    {
        if (_lockPeriod < 1 days) revert LockPeriodTooShort();
        if (_lockPeriod > 365 days) revert LockPeriodTooLong();
        // #3550: autoCompound has had no effect since #1112 made stake APY
        // accrual informational — reject it instead of silently ignoring.
        require(!_autoCompound, "Auto-compound not supported");
        // #3549: APY comes from lockPeriodMultipliers, which is populated
        // only for the listed tiers (30/90/180/365 days). Any other in-range
        // lock silently staked at 0 APY — reject it instead.
        require(lockPeriodMultipliers[_lockPeriod] > 0, "Unsupported lock period");

        // Rate limiting checks
        if (userStakeCount[msg.sender] >= maxStakesPerUser) revert MaxStakesPerUserExceeded();

        // Reset daily stake count if new day
        if (dailyStakeTimestamp[msg.sender] == 0 || block.timestamp >= dailyStakeTimestamp[msg.sender] + 1 days) {
            dailyStakeCount[msg.sender] = 0;
            dailyStakeTimestamp[msg.sender] = block.timestamp;
        }
        if (dailyStakeCount[msg.sender] >= maxStakesPerDay) revert MaxDailyStakesExceeded();

        // Check cooldown
        if (lastStakeTime[msg.sender] > 0) {
            if (block.timestamp < lastStakeTime[msg.sender] + stakeCooldown) revert StakeCooldownNotElapsed();
        }

        uint256 stakeId = stakeCounter++;

        // Calculate initial APY
        PerformanceTier agentTier = _getAgentTier(_agentWallet);
        uint256 apy = _calculateAPY(_agentWallet, _lockPeriod, agentTier);

        Stake storage stake = stakes[stakeId];
        stake.stakeId = stakeId;
        stake.staker = msg.sender;
        stake.agentWallet = _agentWallet;
        stake.amount = _amount;
        stake.lockPeriod = _lockPeriod;
        stake.startTime = block.timestamp;
        stake.endTime = block.timestamp + _lockPeriod;
        stake.status = StakeStatus.ACTIVE;
        stake.accumulatedRewards = 0;
        stake.lastRewardTime = block.timestamp;
        stake.currentAPY = apy;
        stake.agentTier = agentTier;
        stake.autoCompound = _autoCompound;

        // Update agent metrics
        _updateAgentMetrics(_agentWallet, _amount, true);

        // Update staking pool
        _updateStakingPool(_agentWallet, msg.sender, _amount, true);

        // Update tracking arrays
        stakerStakes[msg.sender].push(stakeId);
        agentStakes[_agentWallet].push(stakeId);
        _addAgentActiveStake(_agentWallet, stakeId);
        _addActiveStakeId(stakeId);

        // Transfer tokens to contract
        if (!paymentToken.transferFrom(msg.sender, address(this), _amount)) revert TransferFailed();

        // Update rate limiting counters
        userStakeCount[msg.sender]++;
        dailyStakeCount[msg.sender]++;
        lastStakeTime[msg.sender] = block.timestamp;

        emit StakeCreated(stakeId, msg.sender, _agentWallet, _amount, _lockPeriod, apy);

        return stakeId;
    }

    /**
     * @dev Adds more tokens to an existing stake
     * @param _stakeId Stake ID
     * @param _additionalAmount Additional amount to stake
     */
    function addToStake(
        uint256 _stakeId,
        uint256 _additionalAmount
    ) external
        stakeExists(_stakeId)
        onlyStakeOwner(_stakeId)
        whenNotPaused
        validStakeAmount(_additionalAmount)
        sufficientBalance(_additionalAmount)
        nonReentrant
    {
        Stake storage stake = stakes[_stakeId];
        if (stake.status != StakeStatus.ACTIVE) revert StakeNotActive();

        // Calculate new APY against the agent's live tier (#3535): the stored
        // snapshot may lag a tier change, and both fields are refreshed here
        // so they stay meaningful until the stake's next touch.
        uint256 newTotalAmount = stake.amount + _additionalAmount;
        // #3549: validStakeAmount bounds only the increment — the running
        // total must stay under maxStakeAmount too.
        require(newTotalAmount <= maxStakeAmount, "Invalid stake amount");
        // #3549: checkpoint accrued rewards on the OLD amount before the
        // top-up, otherwise the elapsed window is later computed on the
        // enlarged amount (backdated accrual).
        _calculateRewards(_stakeId);
        (uint256 newAPY, PerformanceTier liveTier) = _effectiveStakeTerms(stake);

        // Update stake
        stake.amount = newTotalAmount;
        stake.currentAPY = newAPY;
        stake.agentTier = liveTier;

        // Update agent metrics
        _updateAgentMetrics(stake.agentWallet, _additionalAmount, true);

        // Update staking pool
        _updateStakingPool(stake.agentWallet, msg.sender, _additionalAmount, true);

        // Transfer additional tokens
        if (!paymentToken.transferFrom(msg.sender, address(this), _additionalAmount)) revert TransferFailed();

        emit StakeUpdated(_stakeId, newTotalAmount, newAPY);
    }

    /**
     * @dev Initiates unbonding for a stake
     * @param _stakeId Stake ID
     */
    function unbondStake(uint256 _stakeId) external
        stakeExists(_stakeId)
        onlyStakeOwner(_stakeId)
        nonReentrant
    {
        Stake storage stake = stakes[_stakeId];
        if (stake.status != StakeStatus.ACTIVE) revert StakeNotActive();
        if (block.timestamp < stake.endTime) revert LockPeriodNotEnded();

        // Calculate final rewards
        _calculateRewards(_stakeId);

        stake.status = StakeStatus.UNBONDING;

        // #3550: unbonding is a real status change (stops slashing and
        // accrual) — it must be visible to indexers, not silent until
        // completion 7+ days later.
        emit UnbondingStarted(_stakeId, msg.sender, stake.amount);

        // Remove from active stakes
        _removeActiveStakeId(_stakeId);
        _removeAgentActiveStake(stake.agentWallet, _stakeId);
    }

    /**
     * @dev Completes unbonding and returns stake + rewards
     * @param _stakeId Stake ID
     */
    function completeUnbonding(uint256 _stakeId) external
        stakeExists(_stakeId)
        onlyStakeOwner(_stakeId)
        nonReentrant
    {
        Stake storage stake = stakes[_stakeId];
        if (stake.status != StakeStatus.UNBONDING) revert StakeNotUnbonding();
        if (block.timestamp < stake.endTime + unbondingPeriod) revert UnbondingPeriodNotEnded();

        uint256 totalAmount = stake.amount;
        // #3531: no early-exit penalty here. unbondStake already requires
        // block.timestamp >= endTime, so an exit can never *begin* before
        // the lock ends — the old `timestamp < endTime + 30 days` window
        // therefore penalised every prompt on-time exit (complete at
        // endTime + unbondingPeriod) while rewarding stakers who waited
        // 30+ days. earlyUnbondPenalty stays as a deprecated getter for
        // ABI compatibility but is no longer applied.

        // Settle principal: COMPLETED status, metrics/pool unwind, transfer.
        // Shared with withdrawSlashedStake via _settleStakeExit -- the contract
        // is at the 24KB size limit, so the two exit paths cannot each carry
        // an inlined copy.
        _settleStakeExit(stake, totalAmount);

        // accumulatedRewards is informational only: stake-level APY accrual
        // has no funding source, so paying it here would drain other
        // stakers' principal (#1112). Funded rewards flow exclusively through
        // distributeAgentEarnings -> pendingRewards -> claimPoolRewards.
        emit StakeCompleted(_stakeId, msg.sender, totalAmount, 0);
    }

    /**
     * @dev Withdraws the un-slashed remainder of a slashed stake (#1457).
     *
     * SLASHED used to be terminal: unbondStake requires ACTIVE and
     * completeUnbonding requires UNBONDING, so the (100 - slashPct)% left
     * after a slash was stranded in the contract forever -- every slash
     * effectively confiscated 100% of the stake. The remainder now exits
     * through this path once unbondingPeriod has elapsed since the slash.
     *
     * The delay is measured from slashedAt, not the stake's lock end: the
     * staker did not choose to exit, so re-imposing the full lock +
     * unbonding wait would punish them twice on top of the slash. The
     * early-unbond penalty is likewise not applied -- the slash is already
     * the punishment. The remainder keeps its pool shares and metrics
     * accounting until this call removes them, so reward distribution and
     * removeSupportedAgent stay consistent in the meantime.
     */
    function withdrawSlashedStake(uint256 _stakeId) external
        stakeExists(_stakeId)
        onlyStakeOwner(_stakeId)
        nonReentrant
    {
        Stake storage stake = stakes[_stakeId];
        if (stake.status != StakeStatus.SLASHED) revert StakeNotSlashed();
        if (block.timestamp < stake.slashedAt + unbondingPeriod) revert UnbondingPeriodNotEnded();

        uint256 remainder = stake.amount;
        _settleStakeExit(stake, remainder);

        emit StakeCompleted(_stakeId, msg.sender, remainder, 0);
    }

    /**
     * @dev Distributes agent earnings to stakers
     * @param _agentWallet Agent wallet address
     * @param _totalEarnings Total earnings to distribute
     */
    function distributeAgentEarnings(
        address _agentWallet,
        uint256 _totalEarnings
    ) external
        whenNotPaused
        supportedAgent(_agentWallet)
        nonReentrant
    {
        if (_totalEarnings == 0) revert NoEarningsToDistribute();

        StakingPool storage pool = stakingPools[_agentWallet];
        if (pool.totalStaked == 0) revert NoStakersInPool();

        // Calculate platform fee
        uint256 platformFee = (_totalEarnings * platformFeePercentage) / 10000;
        uint256 distributableAmount = _totalEarnings - platformFee;

        // Transfer platform fee
        if (platformFee > 0) {
            if (!paymentToken.transferFrom(msg.sender, owner(), platformFee)) revert TransferFailed();
        }

        // Transfer distributable amount to contract
        if (!paymentToken.transferFrom(msg.sender, address(this), distributableAmount)) revert TransferFailed();

        // #3536: O(1) reward-per-share crediting. This used to loop every
        // staker and write pendingRewards[staker] -- ~27k gas per distinct
        // staker, so ~1.1k stakers pushed the call past the block gas limit
        // and distribution became impossible. (It also used to scan
        // agentStakes per staker before that, O(stakers x stakes).)
        //
        // Rewards now accrue lazily through accRewardPerShare: a staker's
        // claimable is pendingRewards plus shares*acc/REWARD_SCALE minus
        // rewardDebt, settled on demand by claimPoolRewards / pendingPoolRewards
        // and by _updateStakingPool before every share mutation. Nothing is
        // "distributed" eagerly anymore, so totalRewardsDistributed and the
        // event below report the reward tokens committed on this call
        // (distributableAmount) -- an upper bound on what stakers can
        // currently claim, equal up to rounding dust.
        //
        // effectiveAmount recycles pool.undistributedRewards, the floor
        // remainder carried from earlier distributions, so no reward token is
        // stranded. accDelta is floored, so at most
        // totalStaked/REWARD_SCALE wei of effectiveAmount can fail to enter
        // the accumulator on a call; that shortfall is exactly
        // undistributedRewards and rolls into the next distribution. The
        // per-staker settle floors add a further bounded <1 wei per staker
        // per share-change that is not separately tracked -- the same order
        // of loss the pre-fix per-staker loop already had.
        uint256 effectiveAmount = distributableAmount + pool.undistributedRewards;
        uint256 accDelta = (effectiveAmount * REWARD_SCALE) / pool.totalStaked;
        pool.accRewardPerShare += accDelta;
        pool.undistributedRewards = effectiveAmount - (accDelta * pool.totalStaked) / REWARD_SCALE;

        // Update agent metrics
        agentMetrics[_agentWallet].totalRewardsDistributed += distributableAmount;

        emit PoolRewardsDistributed(_agentWallet, distributableAmount, pool.stakerCount);
    }

    /**
     * @dev Rewards claimable by a staker for an agent's pool: the settled
     * pendingRewards balance plus the live accrual
     * (shares*accRewardPerShare/REWARD_SCALE - rewardDebt) (#3536) -- the same
     * total claimPoolRewards pays. accrued >= debt always holds: the
     * accumulator only grows and shares only move through the settle-first
     * _updateStakingPool, so the subtraction cannot underflow.
     * @param _agentWallet Agent whose pool to read
     * @param _staker Staker to read
     */
    function pendingPoolRewards(address _agentWallet, address _staker) external view returns (uint256) {
        StakingPool storage pool = stakingPools[_agentWallet];
        uint256 accrued = (pool.stakerShares[_staker] * pool.accRewardPerShare) / REWARD_SCALE;
        return pool.pendingRewards[_staker] + accrued - pool.rewardDebt[_staker];
    }

    /**
     * @dev Withdraws the caller's distributed earnings for one agent's pool.
     *
     * The counterpart to distributeAgentEarnings: that credits, this pays out.
     * Pays pendingRewards plus the live accrual (#3536), then re-baselines
     * rewardDebt so the paid accrual cannot be claimed twice. Balance is
     * zeroed before the transfer so a re-entrant call finds nothing to claim.
     * @param _agentWallet Agent whose pool to claim from
     */
    function claimPoolRewards(address _agentWallet) external nonReentrant returns (uint256) {
        StakingPool storage pool = stakingPools[_agentWallet];
        uint256 accrued = (pool.stakerShares[msg.sender] * pool.accRewardPerShare) / REWARD_SCALE;
        uint256 amount = pool.pendingRewards[msg.sender] + accrued - pool.rewardDebt[msg.sender];
        if (amount == 0) revert NoRewardsToClaim();

        pool.pendingRewards[msg.sender] = 0;
        pool.rewardDebt[msg.sender] = accrued;
        _payout(msg.sender, amount);

        emit PoolRewardsClaimed(_agentWallet, msg.sender, amount);
        return amount;
    }

    /**
     * @dev Updates agent performance metrics and tier -- the direct oracle
     * path. Contract callers (BountyIntegration) authenticate through
     * onlyAuthorizedOracle and cannot produce ECDSA signatures, so this
     * path stays; off-chain oracles that want relayable submissions use
     * updateAgentPerformanceWithSignature instead.
     * @param _agentWallet Agent wallet address
     * @param _accuracy Latest accuracy score (percent, 0-100)
     * @param _successful Whether the submission was successful
     */
    function updateAgentPerformance(
        address _agentWallet,
        uint256 _accuracy,
        bool _successful
    ) external
        supportedAgent(_agentWallet)
        nonReentrant
        onlyAuthorizedOracle
        whenNotPaused
    {
        if (block.timestamp < lastPerformanceUpdateTime[_agentWallet] + performanceUpdateDelay) revert UpdateTooFrequent();

        lastPerformanceUpdateTime[_agentWallet] = block.timestamp;

        // Update reputation
        updateOracleReputation(msg.sender, true);

        _updateAgentPerformanceInternal(_agentWallet, _accuracy, _successful);
    }

    /**
     * @dev Adds a supported agent
     * @param _agentWallet Agent wallet address
     * @param _initialTier Initial performance tier
     */
    function addSupportedAgent(
        address _agentWallet,
        PerformanceTier _initialTier
    ) external onlyOwner {
        if (_agentWallet == address(0)) revert InvalidAgentAddress();
        if (agentMetrics[_agentWallet].agentWallet != address(0)) revert AgentAlreadySupported();

        agentMetrics[_agentWallet] = AgentMetrics({
            agentWallet: _agentWallet,
            totalStaked: 0,
            stakerCount: 0,
            totalRewardsDistributed: 0,
            averageAccuracy: 0,
            totalSubmissions: 0,
            successfulSubmissions: 0,
            lastUpdateTime: block.timestamp,
            currentTier: _initialTier,
            tierScore: _getTierScore(_initialTier)
        });

        // Initialize staking pool
        stakingPools[_agentWallet].agentWallet = _agentWallet;
        stakingPools[_agentWallet].totalStaked = 0;
        stakingPools[_agentWallet].totalRewards = 0;
        stakingPools[_agentWallet].poolAPY = baseAPY;
        stakingPools[_agentWallet].lastDistributionTime = block.timestamp;

        supportedAgents.push(_agentWallet);
    }

    /**
     * @dev Removes a supported agent
     * @param _agentWallet Agent wallet address
     */
    function removeSupportedAgent(address _agentWallet) external onlyOwner {
        if (agentMetrics[_agentWallet].agentWallet == address(0)) revert AgentNotSupported();
        if (agentMetrics[_agentWallet].totalStaked != 0) revert AgentHasActiveStakes();

        // Remove from supported agents
        for (uint256 i = 0; i < supportedAgents.length; i++) {
            if (supportedAgents[i] == _agentWallet) {
                supportedAgents[i] = supportedAgents[supportedAgents.length - 1];
                supportedAgents.pop();
                break;
            }
        }

        delete agentMetrics[_agentWallet];
        delete stakingPools[_agentWallet];
    }

    /**
     * @dev Updates configuration parameters
     * @param _baseAPY New base APY
     * @param _maxAPY New maximum APY
     * @param _platformFee New platform fee percentage
     */
    function updateConfiguration(
        uint256 _baseAPY,
        uint256 _maxAPY,
        uint256 _platformFee
    ) external onlyOwner {
        if (_baseAPY > _maxAPY) revert BaseAPYExceedsMax();
        if (_maxAPY > 5000) revert MaxAPYTooHigh(); // Max 50%
        if (_platformFee > 500) revert PlatformFeeTooHigh(); // Max 5%

        baseAPY = _baseAPY;
        maxAPY = _maxAPY;
        platformFeePercentage = _platformFee;
    }

    // View functions

    /**
     * @dev Gets stake details
     * @param _stakeId Stake ID
     */
    function getStake(uint256 _stakeId) external view stakeExists(_stakeId) returns (
        address staker,
        address agentWallet,
        uint256 amount,
        uint256 lockPeriod,
        uint256 startTime,
        uint256 endTime,
        StakeStatus status,
        uint256 accumulatedRewards,
        uint256 currentAPY,
        PerformanceTier agentTier,
        bool autoCompound
    ) {
        Stake storage stake = stakes[_stakeId];
        // ACTIVE stakes report the agent's live tier/APY (#3535); settled
        // stakes keep the stored historical snapshot.
        (uint256 apy, PerformanceTier tier) = _effectiveStakeTerms(stake);
        return (
            stake.staker,
            stake.agentWallet,
            stake.amount,
            stake.lockPeriod,
            stake.startTime,
            stake.endTime,
            stake.status,
            stake.accumulatedRewards,
            apy,
            tier,
            stake.autoCompound
        );
    }

    /**
     * @dev Gets agent metrics
     * @param _agentWallet Agent wallet address
     */
    function getAgentMetrics(address _agentWallet) external view returns (
        uint256 totalStaked,
        uint256 stakerCount,
        uint256 totalRewardsDistributed,
        uint256 averageAccuracy,
        uint256 totalSubmissions,
        uint256 successfulSubmissions,
        PerformanceTier currentTier,
        uint256 tierScore
    ) {
        AgentMetrics storage metrics = agentMetrics[_agentWallet];
        return (
            metrics.totalStaked,
            metrics.stakerCount,
            metrics.totalRewardsDistributed,
            metrics.averageAccuracy,
            metrics.totalSubmissions,
            metrics.successfulSubmissions,
            metrics.currentTier,
            metrics.tierScore
        );
    }

    /**
     * @dev Gets staking pool information
     * @param _agentWallet Agent wallet address
     */
    function getStakingPool(address _agentWallet) external view returns (
        uint256 totalStaked,
        uint256 totalRewards,
        uint256 poolAPY,
        uint256 stakerCount
    ) {
        StakingPool storage pool = stakingPools[_agentWallet];
        return (
            pool.totalStaked,
            pool.totalRewards,
            pool.poolAPY,
            pool.stakerCount
        );
    }

    /**
     * @dev Calculates accrued (informational, unfunded) rewards for a stake
     * @param _stakeId Stake ID
     *
     * #3549: renamed from calculateRewards — since #1112 stake-level APY
     * accrual is never paid out (funded rewards flow through
     * distributeAgentEarnings -> claimPoolRewards), so the old name implied
     * a claimable balance that does not exist.
     */
    function calculateAccruedRewards(uint256 _stakeId) external view stakeExists(_stakeId) returns (uint256) {
        Stake storage stake = stakes[_stakeId];
        if (stake.status != StakeStatus.ACTIVE) {
            return stake.accumulatedRewards;
        }

        uint256 timeElapsed = block.timestamp - stake.lastRewardTime;
        (uint256 apy,) = _effectiveStakeTerms(stake);
        uint256 yearlyRewards = (stake.amount * apy) / 10000;
        uint256 currentRewards = (yearlyRewards * timeElapsed) / 365 days;

        return stake.accumulatedRewards + currentRewards;
    }

    /**
     * @dev Gets all stakes for a staker
     * @param _staker Staker address
     */
    function getStakerStakes(address _staker) external view returns (uint256[] memory) {
        return stakerStakes[_staker];
    }

    /**
     * @dev Gets all stakes for an agent
     * @param _agentWallet Agent wallet address
     */
    function getAgentStakes(address _agentWallet) external view returns (uint256[] memory) {
        return agentStakes[_agentWallet];
    }

    /**
     * @dev Gets the agent's currently-active stake IDs (#1465)
     * @param _agentWallet Agent wallet address
     */
    function getAgentActiveStakes(address _agentWallet) external view returns (uint256[] memory) {
        return agentActiveStakes[_agentWallet];
    }

    /**
     * @dev Gets all supported agents
     */
    function getSupportedAgents() external view returns (address[] memory) {
        return supportedAgents;
    }

    /**
     * @dev Gets all active stake IDs
     */
    function getActiveStakes() external view returns (uint256[] memory) {
        return activeStakeIds;
    }

    /**
     * @dev Calculates APY for a stake
     * @param _agentWallet Agent wallet address
     * @param _lockPeriod Lock period
     * @param _agentTier Agent performance tier
     */
    function calculateAPY(
        address _agentWallet,
        uint256 _lockPeriod,
        PerformanceTier _agentTier
    ) external view returns (uint256) {
        return _calculateAPY(_agentWallet, _lockPeriod, _agentTier);
    }

    // Internal functions

    function _calculateAPY(
        address _agentWallet,
        uint256 _lockPeriod,
        PerformanceTier _agentTier
    ) internal view returns (uint256) {
        uint256 tierMultiplier = tierMultipliers[_agentTier];
        uint256 lockMultiplier = lockPeriodMultipliers[_lockPeriod];

        uint256 apy = (baseAPY * tierMultiplier * lockMultiplier) / (10000 * 10000);

        // Cap at maximum APY
        return apy > maxAPY ? maxAPY : apy;
    }

    function _calculateRewards(uint256 _stakeId) internal {
        Stake storage stake = stakes[_stakeId];
        if (stake.status != StakeStatus.ACTIVE) {
            return;
        }

        uint256 timeElapsed = block.timestamp - stake.lastRewardTime;
        (uint256 apy,) = _effectiveStakeTerms(stake);
        uint256 yearlyRewards = (stake.amount * apy) / 10000;
        uint256 currentRewards = (yearlyRewards * timeElapsed) / 365 days;

        stake.accumulatedRewards += currentRewards;
        stake.lastRewardTime = block.timestamp;

        // Auto-compound used to fold currentRewards into stake.amount, which
        // inflated principal beyond the funded deposits: the staking pool
        // shares only ever received the deposit, so unbonding subtracted more
        // than was staked and underflowed for a sole staker (#1112). Rewards
        // stay in accumulatedRewards (informational — unfunded); principal
        // only ever grows via addToStake, which funds and pool-accounts it.
    }

    function _getAgentTier(address _agentWallet) internal view returns (PerformanceTier) {
        AgentMetrics storage metrics = agentMetrics[_agentWallet];
        return metrics.currentTier;
    }

    /**
     * @dev The APY and tier a stake effectively accrues at (#3535). ACTIVE
     * stakes follow the agent's live tier: tier changes no longer rewrite
     * every stake's stored fields, so stake.currentAPY/agentTier are only a
     * snapshot refreshed at creation and on addToStake. Non-ACTIVE stakes
     * return their stored historical values -- they can no longer accrue.
     */
    function _effectiveStakeTerms(
        Stake storage stake
    ) internal view returns (uint256 apy, PerformanceTier tier) {
        if (stake.status == StakeStatus.ACTIVE) {
            tier = _getAgentTier(stake.agentWallet);
            apy = _calculateAPY(stake.agentWallet, stake.lockPeriod, tier);
        } else {
            apy = stake.currentAPY;
            tier = stake.agentTier;
        }
    }

    /**
     * @dev Computed performance score behind the tier buckets (#3546):
     * 50% averageAccuracy + 50% successRate. Stored verbatim in tierScore --
     * the old code wrote the bucket floor via _getTierScore, so a PLATINUM
     * agent scoring 91 and one scoring 99 were indistinguishable.
     */
    function _agentScore(address _agentWallet) internal view returns (uint256 score) {
        AgentMetrics storage metrics = agentMetrics[_agentWallet];

        uint256 successRate = metrics.totalSubmissions > 0 ?
            (metrics.successfulSubmissions * 100) / metrics.totalSubmissions : 0;

        score = (metrics.averageAccuracy * 50) / 100 + (successRate * 50) / 100;
    }

    function _tierFromScore(uint256 _score) internal pure returns (PerformanceTier) {
        if (_score >= 95) return PerformanceTier.DIAMOND;
        if (_score >= 90) return PerformanceTier.PLATINUM;
        if (_score >= 80) return PerformanceTier.GOLD;
        if (_score >= 70) return PerformanceTier.SILVER;
        return PerformanceTier.BRONZE;
    }

    function _getTierScore(PerformanceTier _tier) internal pure returns (uint256) {
        if (_tier == PerformanceTier.DIAMOND) return 95;
        if (_tier == PerformanceTier.PLATINUM) return 90;
        if (_tier == PerformanceTier.GOLD) return 80;
        if (_tier == PerformanceTier.SILVER) return 70;
        return 60;
    }

    function _updateAgentMetrics(address _agentWallet, uint256 _amount, bool _isStake) internal {
        AgentMetrics storage metrics = agentMetrics[_agentWallet];

        // #3546: totalStaked only. stakerCount moved to _updateStakingPool
        // (distinct stakers on stakerShares transitions -- the old code capped
        // it at 1), and the tier is no longer recomputed here: it is
        // performance-driven via _updateAgentPerformanceInternal, so staking
        // flows must not overwrite the owner-assigned initial tier.
        if (_isStake) {
            metrics.totalStaked += _amount;
        } else {
            metrics.totalStaked -= _amount;
        }
    }

    function _updateStakingPool(address _agentWallet, address _staker, uint256 _amount, bool _isStake) internal {
        StakingPool storage pool = stakingPools[_agentWallet];

        // #3536 settle-before-mutate: this is the single choke point for
        // every stakerShares write (stakeOnAgent / addToStake stake branch,
        // _settleStakeExit / _applySlash unstake branch). Credit the accrual
        // earned on the CURRENT shares into pendingRewards first, then
        // re-baseline rewardDebt against the post-mutation shares below --
        // so a share increase never earns past rewards and a decrease never
        // forfeits them.
        uint256 sharesBefore = pool.stakerShares[_staker];
        uint256 accrued = (sharesBefore * pool.accRewardPerShare) / REWARD_SCALE;
        uint256 debt = pool.rewardDebt[_staker];
        if (accrued > debt) {
            pool.pendingRewards[_staker] += accrued - debt;
        }

        uint256 sharesAfter;
        if (_isStake) {
            if (sharesBefore == 0) {
                pool.stakerCount += 1;
                // #3546: count distinct stakers on the 0 -> nonzero share
                // transition (the old totalStaked-based code capped this at 1).
                agentMetrics[_agentWallet].stakerCount++;
            }
            sharesAfter = sharesBefore + _amount;
            pool.stakerShares[_staker] = sharesAfter;
            pool.totalStaked += _amount;
        } else {
            // Decrement both live-member counts exactly on the >0 -> 0 share
            // transition, evaluated pre-subtraction. A repeated zero-amount
            // unwind of an already-removed stake is a no-op here rather
            // than a double decrement. No membership list is needed at all:
            // nothing iterates pool members since #3536.
            if (_amount != 0 && sharesBefore == _amount) {
                pool.stakerCount -= 1;
                agentMetrics[_agentWallet].stakerCount--;
            }
            sharesAfter = sharesBefore - _amount;
            pool.stakerShares[_staker] = sharesAfter;
            pool.totalStaked -= _amount;
        }

        // Re-baseline the debt at the post-mutation share count and current
        // accumulator: entitlement already earned was settled above, and
        // future accrual starts from here.
        pool.rewardDebt[_staker] = (sharesAfter * pool.accRewardPerShare) / REWARD_SCALE;

        // Update pool APY
        if (pool.totalStaked > 0) {
            pool.poolAPY = _calculateAPY(_agentWallet, 30 days, agentMetrics[_agentWallet].currentTier);
        }
    }

    /**
     * @dev Adds a stake to the global active-stake list (#3534). Idempotent:
     * a stake already present is left untouched. Same stale-index guard
     * style as _addAgentActiveStake.
     */
    function _addActiveStakeId(uint256 _stakeId) internal {
        uint256 existing = activeStakeIndex[_stakeId];
        if (existing < activeStakeIds.length && activeStakeIds[existing] == _stakeId) {
            return;
        }
        activeStakeIndex[_stakeId] = activeStakeIds.length;
        activeStakeIds.push(_stakeId);
    }

    /**
     * @dev Removes a stake from the global active-stake list (#3534) via
     * swap-with-last, O(1). Tolerates stakes that were never added or already
     * removed so every status transition can call it unconditionally. Same
     * stale-index guard style as _removeAgentActiveStake.
     */
    function _removeActiveStakeId(uint256 _stakeId) internal {
        uint256 idx = activeStakeIndex[_stakeId];
        if (idx >= activeStakeIds.length || activeStakeIds[idx] != _stakeId) {
            return;
        }
        uint256 lastIdx = activeStakeIds.length - 1;
        uint256 movedId = activeStakeIds[lastIdx];
        activeStakeIds[idx] = movedId;
        activeStakeIndex[movedId] = idx;
        activeStakeIds.pop();
        delete activeStakeIndex[_stakeId];
    }

    /**
     * @dev Adds a stake to the agent's active-stake list (#1465). Idempotent:
     * a stake already present is left untouched.
     */
    function _addAgentActiveStake(address _agentWallet, uint256 _stakeId) internal {
        uint256[] storage list = agentActiveStakes[_agentWallet];
        uint256 existing = agentActiveStakeIndex[_stakeId];
        if (existing < list.length && list[existing] == _stakeId) {
            return;
        }
        agentActiveStakeIndex[_stakeId] = list.length;
        list.push(_stakeId);
    }

    /**
     * @dev Removes a stake from the agent's active-stake list (#1465) via
     * swap-with-last, O(1). Tolerates stakes that were never added or already
     * removed so every status transition can call it unconditionally.
     */
    function _removeAgentActiveStake(address _agentWallet, uint256 _stakeId) internal {
        uint256[] storage list = agentActiveStakes[_agentWallet];
        uint256 idx = agentActiveStakeIndex[_stakeId];
        if (idx >= list.length || list[idx] != _stakeId) {
            return;
        }
        uint256 lastIdx = list.length - 1;
        uint256 movedId = list[lastIdx];
        list[idx] = movedId;
        agentActiveStakeIndex[movedId] = idx;
        list.pop();
        delete agentActiveStakeIndex[_stakeId];
    }

    /**
     * @dev Emergency pause function
     */
    function pause() external onlyOwner {
        _pause();
    }

    /**
     * @dev Unpause function
     */
    function unpause() external onlyOwner {
        _unpause();
    }

    // =========================
    // Slashing Mechanism
    // =========================

    /**
     * @dev Manually slash a stake (owner only)
     * @param _stakeId Stake ID to slash
     * @param _slashingPercentage Percentage to slash (0-100)
     * @param _reason Reason for slashing
     */
    function slashStake(
        uint256 _stakeId,
        uint256 _slashingPercentage,
        string memory _reason
    ) external onlyOwner whenNotPaused {
        Stake storage stake = stakes[_stakeId];
        // #3544: UNBONDING is slashable too (amount reduced, status kept) --
        // see _slashAllStakesForAgent.
        if (stake.status != StakeStatus.ACTIVE && stake.status != StakeStatus.UNBONDING) revert StakeNotSlashable();
        // #3545: a 0% manual slash used to flip the stake to SLASHED while
        // taking nothing -- the staker then exited via withdrawSlashedStake
        // after 7 days, bypassing the lock and the exit penalty for free.
        require(_slashingPercentage > 0, "Invalid percentage");
        if (_slashingPercentage > 100) revert InvalidPercentage();
        if (stake.amount == 0) revert NoAmountToSlash();

        (uint256 slashAmount, ) = _applySlash(stake, _slashingPercentage);

        // U1: UNBONDING proceeds are not escrowed -- the owner is paid now.
        if (slashAmount > 0 && stake.status == StakeStatus.UNBONDING) {
            _payout(owner(), slashAmount);
        }

        emit StakeSlashed(_stakeId, stake.staker, slashAmount, _reason);
    }

    /**
     * @dev Check and slash agent based on performance metrics
     * @param _agentWallet Agent wallet address
     */
    function checkAndSlashAgent(address _agentWallet) external onlyOwner whenNotPaused {
        if (agentMetrics[_agentWallet].agentWallet == address(0)) revert AgentNotFound();
        // #3541: same guard reportMaliciousAgent already had (#1460). A fresh
        // agent's averageAccuracy is 0 purely by initialization, so without
        // this every stake on a just-listed agent was slashed on the first
        // owner check with no evidence of misbehaviour.
        require(agentMetrics[_agentWallet].totalSubmissions > 0, "No performance submissions");

        AgentMetrics storage metrics = agentMetrics[_agentWallet];

        SlashingCondition storage conditions = slashingConditions[_agentWallet];
        uint256 minAccuracy = conditions.minAccuracyThreshold > 0 ? conditions.minAccuracyThreshold : defaultMinAccuracy;
        uint256 maxMissed = conditions.maxMissedJobs > 0 ? conditions.maxMissedJobs : defaultMaxMissedJobs;
        uint256 slashPct = _slashPct(_agentWallet);

        // Proceeds stay escrowed per stake (#3532) — the owner claims each
        // via collectSlashProceeds once the appeal window closes.
        if (slashPct > 0 && metrics.averageAccuracy < minAccuracy) {
            _slashAllStakesForAgent(_agentWallet, slashPct, "Low accuracy");
        } else {
            // #3541: consecutive misses, not lifetime failures -- a success
            // resets the counter, so a mostly-reliable agent is not
            // permanently slashable for old scattered failures.
            // #3545: gated on slashPct -- a configured 0% disables slashing.
            uint256 missedJobs = consecutiveMissedJobs[_agentWallet];
            if (slashPct > 0 && missedJobs > maxMissed) {
                _slashAllStakesForAgent(_agentWallet, slashPct, "Too many missed jobs");
            }
        }
    }

    /**
     * @dev Shared tail of the two stake-exit paths (completeUnbonding and
     * withdrawSlashedStake): marks the stake COMPLETED, unwinds the stake's
     * remaining amount from agent metrics and pool accounting, and pays
     * _payoutAmount to the staker. Internal so the 24KB contract stays under
     * the size limit -- one copy serves both exits.
     */
    function _settleStakeExit(Stake storage stake, uint256 _payoutAmount) internal {
        stake.status = StakeStatus.COMPLETED;
        // #3534: idempotent global-list removal -- the unbond path already
        // removed the id at unbondStake and the slashed path at _applySlash,
        // so this is a guaranteed no-op today but keeps the list correct if a
        // future exit path ever reaches here without one of those.
        _removeActiveStakeId(stake.stakeId);
        // #3548: userStakeCount is an open-stake limit, not a lifetime
        // counter -- release the slot on exit so a staker who fully
        // unstaked is not locked out forever at maxStakesPerUser. Both
        // callers status-gate to a single settle, so this runs once.
        userStakeCount[stake.staker]--;
        _updateAgentMetrics(stake.agentWallet, stake.amount, false);
        _updateStakingPool(stake.agentWallet, stake.staker, stake.amount, false);
        _payout(stake.staker, _payoutAmount);
    }

    /**
     * @dev Effective slashing percentage for an agent (#3545). Storage uses
     * type(uint256).max as the "explicitly disabled" sentinel written by
     * setSlashingConditions when the owner passes 0 -- a configured 0% used to
     * fall through to the 10% default, so disabling slashing was impossible.
     * Returns 0 when disabled; callers must not pass 0 to
     * _slashAllStakesForAgent (0 selects continue-mode there, #3530).
     */
    function _slashPct(address _agentWallet) internal view returns (uint256) {
        uint256 configured = slashingConditions[_agentWallet].slashingPercentage;
        if (configured == type(uint256).max) {
            return 0;
        }
        return configured > 0 ? configured : defaultSlashingPercentage;
    }

    /**
     * @dev Applies a slash to one ACTIVE or UNBONDING stake (#3544): reduces
     * the amount by the percentage, marks an ACTIVE stake SLASHED (an
     * UNBONDING stake keeps its status so completeUnbonding pays the reduced
     * amount), and unwinds the confiscated share from agent metrics and pool
     * accounting (#1457). Shared by slashStake and
     * _slashAllStakesForAgent -- kept as one internal function because
     * AgentStaking sits at the 24KB contract-size limit.
     *
     * Only the confiscated share is removed from the accounting here; the
     * un-slashed remainder stays accounted until the staker exits via
     * withdrawSlashedStake, which then removes it. Without this split the
     * metrics and pool drifted permanently on every slash.
     * @return slashAmount Amount confiscated by this slash
     */
    function _applySlash(Stake storage stake, uint256 _slashingPercentage) internal returns (uint256 slashAmount, bool escrowed) {
        slashAmount = (stake.amount * _slashingPercentage) / 100;
        stake.amount -= slashAmount;
        // #3532: an ACTIVE stake's confiscated share is escrowed per stake --
        // an approved appeal refunds it via resolveSlashAppeal, otherwise the
        // owner collects via collectSlashProceeds after the appeal window.
        // slashedAt anchors both the appeal window and the collect gate.
        if (stake.status == StakeStatus.ACTIVE) {
            stake.status = StakeStatus.SLASHED;
            stake.slashedAt = block.timestamp;
            stakeSlashProceeds[stake.stakeId] += slashAmount;
            escrowed = true;
            // #3534: a slashed ACTIVE stake is no longer active -- drop it
            // from the global list too, not just the per-agent one. Covers
            // slashStake, checkAndSlashAgent and the batch path.
            _removeActiveStakeId(stake.stakeId);
            _removeAgentActiveStake(stake.agentWallet, stake.stakeId);
        }
        // #3544 + U1 ruling: an UNBONDING stake keeps its status --
        // completeUnbonding still pays out stake.amount (now reduced), so the
        // slash lands without rerouting the exit through withdrawSlashedStake.
        // A stake that has begun exiting forfeits appeal rights: its slash is
        // final, so the confiscated share is paid to the owner immediately --
        // no escrow, no slashedAt, no appeal path. Both list entries were
        // already removed at unbond time.
        _updateAgentMetrics(stake.agentWallet, slashAmount, false);
        _updateStakingPool(stake.agentWallet, stake.staker, slashAmount, false);
    }

    /**
     * @dev Slash the agent's stakes, bounded to maxSlashBatch per call
     * @param _agentWallet Agent wallet address
     * @param _slashingPercentage Percentage to slash
     * @param _reason Reason for slashing
     * @return slashedTotal Amount actually slashed by this call
     *
     * Two things changed here. The loop ran over every stake ever recorded for the agent
     * with no bound, and made a token transfer inside each iteration -- so the cost grew
     * without limit and an agent could make itself un-slashable simply by accumulating
     * stakes. It now walks at most maxSlashBatch entries starting from slashProgress, and
     * performs no token transfer at all: the caller moves the returned slashedTotal once,
     * which also lets reportMaliciousAgent pay its reward out of the proceeds (#1460).
     *
     * When stakes remain, SlashingIncomplete is emitted and continueSlashing finishes the
     * job. Nothing is lost: slashProgress only advances over stakes this call handled.
     */
    function _slashAllStakesForAgent(
        address _agentWallet,
        uint256 _slashingPercentage,
        string memory _reason
    ) internal returns (uint256 slashedTotal, uint256 escrowedTotal) {
        SlashRound storage round = slashRounds[_agentWallet];
        if (_slashingPercentage == 0) {
            // Continue mode (#3530): finish the open round at its recorded
            // percentage and stake-count snapshot -- never reopen it, so
            // stakes appended after the assessment stay untouched.
            _slashingPercentage = round.slashingPercentage;
        } else {
            // Open the round: snapshot stake count and percentage.
            round.slashingPercentage = uint8(_slashingPercentage);
            round.endIndex = uint128(agentStakes[_agentWallet].length);
        }

        uint256[] storage stakesForAgent = agentStakes[_agentWallet];
        uint256 total = round.endIndex;
        uint256 i = slashProgress[_agentWallet];

        uint256 end = i + maxSlashBatch;
        if (end > total) {
            end = total;
        }

        uint256 unbondingProceeds;
        for (; i < end; i++) {
            uint256 stakeId = stakesForAgent[i];
            Stake storage stake = stakes[stakeId];

            // #3544: UNBONDING stakes stay slashable -- otherwise a staker
            // past its lock could front-run a report with unbondStake and
            // exit at full value while every slash path skipped the stake.
            if ((stake.status == StakeStatus.ACTIVE || stake.status == StakeStatus.UNBONDING) && stake.amount > 0) {
                (uint256 slashAmount, bool escrowed) = _applySlash(stake, _slashingPercentage);
                slashedTotal += slashAmount;
                if (escrowed) {
                    escrowedTotal += slashAmount;
                } else {
                    // U1: a stake already exiting forfeits appeal rights --
                    // its confiscated share pays the owner immediately.
                    unbondingProceeds += slashAmount;
                }

                emit StakeSlashed(stakeId, stake.staker, slashAmount, _reason);
            }
        }

        slashProgress[_agentWallet] = i;
        _payout(owner(), unbondingProceeds);

        // The slashed tokens stay in the contract here; each caller decides
        // where they go. reportMaliciousAgent (#1460) splits them between the
        // owner and the reporter, so the reward can only ever come out of
        // proceeds this call actually slashed -- never the general pool of
        // other stakers' principal.
        if (i < total) {
            emit SlashingIncomplete(_agentWallet, i, total - i);
        }
    }

    /**
     * @dev Slash the next batch of an agent's stakes when one call was not enough
     * @param _agentWallet Agent wallet address
     * @return slashedTotal Amount slashed by this call
     *
     * Callable by anyone once a slash round is open (#3530): the round must
     * have been started by checkAndSlashAgent or reportMaliciousAgent, which
     * record the percentage and the stake-count snapshot. Without an open
     * round this call used to slash any agent's ACTIVE stakes at the default
     * percentage -- including agents never assessed and stakes created after
     * the call.
     */
    function continueSlashing(address _agentWallet) external whenNotPaused nonReentrant returns (uint256) {
        SlashRound storage round = slashRounds[_agentWallet];
        if (slashProgress[_agentWallet] >= round.endIndex) revert NothingLeftToSlash();

        // pct == 0 selects continue-mode inside _slashAllStakesForAgent:
        // the open round's recorded percentage and endIndex are used.
        (uint256 slashedTotal, ) = _slashAllStakesForAgent(_agentWallet, 0, "Continued slashing");
        return slashedTotal;
    }

    /**
     * @dev Set how many stakes a single slashing call may walk
     * @param _maxSlashBatch New batch size
     */
    function setMaxSlashBatch(uint256 _maxSlashBatch) external onlyOwner {
        if (_maxSlashBatch == 0) revert InvalidBatchSize();
        emit MaxSlashBatchUpdated(maxSlashBatch, _maxSlashBatch);
        maxSlashBatch = _maxSlashBatch;
    }

    /**
     * @dev File an appeal for a slashed stake
     * @param _stakeId Stake ID to appeal
     * @param _reason Reason for appeal
     */
    function appealSlashing(uint256 _stakeId, string memory _reason) external {
        Stake storage stake = stakes[_stakeId];
        if (stake.staker != msg.sender) revert NotStakeOwner();
        // U1 ruling: only a SLASHED stake can appeal. An UNBONDING stake's
        // slash is final -- its proceeds were paid to the owner at slash
        // time and it exits via completeUnbonding at the reduced amount.
        if (stake.status != StakeStatus.SLASHED) revert NotSlashed();
        // Measured from the slash itself (#1461). The old check used
        // lastRewardTime, which is only set at stake creation and refreshed by
        // _calculateRewards -- for any stake older than appealWindow the
        // window had already expired before the slash, so no stake older
        // than 3 days could ever be appealed. A resolved appeal does not
        // block a later filing (#3532) -- resolveSlashAppeal deletes the
        // record, so only an open appeal reaches AppealAlreadyFiled, and a
        // legacy slashedAt==0 stake fails the window check below anyway.
        if (stake.slashedAt == 0) revert SlashTimeNotRecorded();
        if (block.timestamp - stake.slashedAt >= appealWindow) revert AppealWindowExpired();
        if (slashAppeals[_stakeId].appellant != address(0)) revert AppealAlreadyFiled();

        slashAppeals[_stakeId] = SlashAppeal({
            stakeId: _stakeId,
            appellant: msg.sender,
            reason: _reason,
            appealTime: block.timestamp,
            resolved: false,
            approved: false
        });

        emit SlashAppealFiled(_stakeId, msg.sender, _reason);
    }

    /**
     * @dev Resolve a slash appeal (owner only)
     * @param _stakeId Stake ID
     * @param _approved Whether to approve the appeal
     */
    function resolveSlashAppeal(uint256 _stakeId, bool _approved) external onlyOwner {
        SlashAppeal storage appeal = slashAppeals[_stakeId];
        if (appeal.appellant == address(0)) revert NoAppealFound();
        if (appeal.resolved) revert AlreadyResolved();
        // #3532: clear the record so a later slash of the same stake can be
        // appealed again (and so collectSlashProceeds sees a closed appeal).
        delete slashAppeals[_stakeId];

        if (_approved) {
            Stake storage stake = stakes[_stakeId];
            // #3532 + R1 ruling: refund the escrowed share whether the stake
            // is still SLASHED or already withdrew the remainder (COMPLETED).
            // The proceeds are held by the contract until resolution or
            // collectSlashProceeds -- an appeal blocks collect, so they are
            // always still there. Approval is a monetary reversal only: the
            // position does NOT resurrect -- the stake stays SLASHED (or
            // COMPLETED) and the staker keeps its exit choice via
            // withdrawSlashedStake.
            uint256 refund = stakeSlashProceeds[_stakeId];
            stakeSlashProceeds[_stakeId] = 0;
            if (refund > 0) {
                // Mandate 5: the agent's outstanding reporter-reward debt is
                // recovered pro-rata before the staker is paid -- otherwise
                // an approved appeal on a report-path slash would leave the
                // reward advance unrecoverable and the general pool would
                // subsidize it. Same min() cut collectSlashProceeds applies.
                uint256 debt = slashRewardDebt[stake.agentWallet];
                if (debt > 0) {
                    uint256 cut = debt < refund ? debt : refund;
                    slashRewardDebt[stake.agentWallet] = debt - cut;
                    refund -= cut;
                }
                _payout(stake.staker, refund);
            }
            emit SlashAppealApproved(_stakeId);
        } else {
            emit SlashAppealRejected(_stakeId);
        }
    }

    /**
     * @dev Claim escrowed slash proceeds for a stake (#3532). Proceeds used
     * to pay the owner at slash time; they now wait out appealWindow so an
     * approved appeal can refund the share to the staker instead. Reporter
     * rewards already paid are recovered from this agent's proceeds here.
     * Callable by anyone; funds always go to the owner. No reentrancy guard
     * needed: the escrow is zeroed before the payout and paymentToken is
     * the protocol token.
     */
    function collectSlashProceeds(uint256 _stakeId) external {
        uint256 amount = stakeSlashProceeds[_stakeId];
        require(amount > 0, "No proceeds");
        Stake storage stake = stakes[_stakeId];
        require(block.timestamp >= stake.slashedAt + appealWindow, "Window open");
        require(slashAppeals[_stakeId].appellant == address(0), "Appeal open");

        stakeSlashProceeds[_stakeId] = 0;
        uint256 debt = slashRewardDebt[stake.agentWallet];
        uint256 payout = amount;
        if (debt > 0) {
            uint256 cut = debt < amount ? debt : amount;
            payout = amount - cut;
            slashRewardDebt[stake.agentWallet] = debt - cut;
        }
        _payout(owner(), payout);
    }

    /**
     * @dev Report a malicious agent; the slashed proceeds go to the owner,
     *      including the share that would have been the reporter bounty (#3543)
     * @param _agentWallet Agent wallet address
     * @param _evidence Evidence of malicious behavior
     *
     * Restricted to authorized oracles (#1460): the report triggers a real
     * slash of stakers' principal and pays the reporter, so it cannot be a
     * permissionless call. The accuracy check additionally requires at least
     * one performance submission -- addSupportedAgent initializes
     * averageAccuracy to 0, so without this guard every freshly listed agent
     * looked "below minAccuracy" and could be slashed before its first oracle
     * update through no fault of its own.
     */
    function reportMaliciousAgent(
        address _agentWallet,
        string memory _evidence
    ) external onlyAuthorizedOracle whenNotPaused {
        if (agentMetrics[_agentWallet].agentWallet == address(0)) revert AgentNotFound();

        AgentMetrics storage metrics = agentMetrics[_agentWallet];
        if (metrics.totalSubmissions == 0) revert NoPerformanceSubmissions();

        SlashingCondition storage conditions = slashingConditions[_agentWallet];
        uint256 minAccuracy = conditions.minAccuracyThreshold > 0 ? conditions.minAccuracyThreshold : defaultMinAccuracy;
        uint256 slashPct = _slashPct(_agentWallet);

        if (slashPct > 0 && metrics.averageAccuracy < minAccuracy) {
            // The reward is a share of what this report actually caused to be slashed.
            // It used to come from _calculateTotalSlashed, which re-derived a figure by
            // walking every SLASHED stake the agent had ever accumulated and applying
            // defaultSlashingPercentage to the already-reduced amounts -- so a reporter was
            // paid on stakes slashed in earlier, unrelated incidents, at a rate unrelated
            // to the one just applied.
            (uint256 totalSlashed, uint256 escrowedTotal) = _slashAllStakesForAgent(
                _agentWallet,
                slashPct,
                string(abi.encodePacked("Reporter: ", _evidence))
            );
            uint256 reward = (totalSlashed * slashReporterReward) / 10000;

            // Paid out of the proceeds this call slashed (#1460): the owner's
            // share is totalSlashed - reward and the reporter gets reward, so
            // the reward can never draw on the pooled principal of stakes the
            // report did not touch. #3532: ACTIVE proceeds are escrowed per
            // stake and the reward advance is recovered from this agent's
            // escrowed proceeds when they are collected or refunded, so
            // escrow + reward still equals the slash. U1: UNBONDING proceeds
            // already paid the owner inside _slashAllStakesForAgent -- the
            // advance is capped at the escrowed total so owner entitlement
            // stays exactly totalSlashed and the debt can never exceed what
            // escrow will recover.
            // #3543: the reporter share goes to the owner, not msg.sender. The
            // reporter is an authorized oracle -- the same role that writes
            // averageAccuracy -- so paying the bounty to it let one oracle
            // push an agent below the accuracy floor, report it, and collect a
            // share of every staker's slash. The event still records the
            // reporter and the redirected amount for accountability;
            // slashRewardDebt still recovers the advance from the agent's
            // escrowed proceeds at collect/refund time.
            uint256 advance = reward < escrowedTotal ? reward : escrowedTotal;
            slashRewardDebt[_agentWallet] += advance;
            _payout(owner(), advance);

            emit MaliciousAgentReported(_agentWallet, msg.sender, reward);
        }
    }

    /**
     * @dev Single payout helper for slashed proceeds. Kept as one internal
     * function so the three slash call sites share a single transfer code
     * path -- AgentStaking sits at the 24KB contract-size limit, and three
     * inlined copies of the transfer+require would push it over.
     */
    function _payout(address to, uint256 amount) internal {
        if (amount > 0) {
            if (!paymentToken.transfer(to, amount)) revert TransferFailed();
        }
    }

    /**
     * @dev Set slashing conditions for an agent
     * @param _agentWallet Agent wallet address
     * @param _minAccuracy Minimum accuracy threshold
     * @param _maxMissedJobs Maximum missed jobs
     * @param _slashingPercentage Slashing percentage (0 disables slashing for the agent)
     */
    function setSlashingConditions(
        address _agentWallet,
        uint256 _minAccuracy,
        uint256 _maxMissedJobs,
        uint256 _slashingPercentage
    ) external onlyOwner {
        if (_agentWallet == address(0)) revert InvalidAgentAddress();
        if (_minAccuracy > 100) revert InvalidAccuracyThreshold();
        if (_slashingPercentage > 100) revert InvalidSlashPercentage();

        slashingConditions[_agentWallet] = SlashingCondition({
            minAccuracyThreshold: _minAccuracy,
            maxMissedJobs: _maxMissedJobs,
            // #3545: 0 is a real configuration (slashing disabled), stored as
            // a sentinel because the readers' "unset" state is also 0.
            slashingPercentage: _slashingPercentage == 0 ? type(uint256).max : _slashingPercentage
        });
    }

    // =========================
    // Oracle Protection
    // =========================

    /**
     * @dev Add an authorized oracle (owner only)
     * @param _oracle Oracle address to add
     */
    function addOracle(address _oracle) external onlyOwner {
        if (_oracle == address(0)) revert InvalidOracleAddress();
        if (authorizedOracles[_oracle]) revert OracleAlreadyAuthorized();
        // #3547: remove+add must not bypass oracleRotationPeriod — every
        // owner-initiated membership change (removeOracle, rotateOracle)
        // stamps lastOracleRotation, and adds respect the same cooldown.
        // lastOracleRotation == 0 means no change has happened yet, so
        // bootstrap adds are unaffected. The owner can shorten the wait via
        // setOracleRotationPeriod.
        if (lastOracleRotation != 0 && block.timestamp < lastOracleRotation + oracleRotationPeriod) {
            revert RotationTooSoon();
        }

        authorizedOracles[_oracle] = true;
        oracleList.push(_oracle);
        oracleCount++;

        emit OracleAdded(_oracle);
    }

    /**
     * @dev Centralized oracle-removal bookkeeping (#3547). Every path that
     * de-authorizes an oracle — owner removeOracle, rotateOracle and the
     * low-reputation auto-removal — must keep the flag, oracleCount,
     * oracleList and events in sync, or off-chain readers count removed
     * oracles as present and list re-added oracles twice.
     * @param _oracle Oracle address being removed (must be authorized)
     */
    function _removeOracleCore(address _oracle) internal {
        authorizedOracles[_oracle] = false;
        oracleCount--;

        // Swap-pop keeps oracleList free of stale/duplicate entries; order
        // is not consensus-relevant (no on-chain consumer iterates it).
        for (uint256 i = 0; i < oracleList.length; i++) {
            if (oracleList[i] == _oracle) {
                oracleList[i] = oracleList[oracleList.length - 1];
                oracleList.pop();
                break;
            }
        }

        emit OracleRemoved(_oracle);
    }

    /**
     * @dev Remove an authorized oracle (owner only)
     * @param _oracle Oracle address to remove
     */
    function removeOracle(address _oracle) external onlyOwner {
        if (!authorizedOracles[_oracle]) revert OracleNotAuthorized();

        _removeOracleCore(_oracle);
        // #3547: an owner removal is a membership change — stamp the
        // rotation clock so a remove+add pair cannot rotate instantly.
        lastOracleRotation = block.timestamp;
    }

    // EIP-712 domain for oracle performance signatures (#1472). The previous
    // scheme hashed the raw fields under an "Ethereum Signed Message" prefix
    // with no chainid and no verifyingContract, so a captured signature
    // replayed on any other AgentStaking deployment on the same chain (and on
    // other chains) whenever the local nonce matched.
    bytes32 private constant PERFORMANCE_UPDATE_TYPEHASH = keccak256(
        "PerformanceUpdate(address agentWallet,uint256 accuracy,bool successful,uint256 timestamp,uint256 nonce)"
    );

    /**
     * @dev Update agent performance with oracle signature verification.
     *
     * The oracle signs an EIP-712 PerformanceUpdate struct, which binds the
     * payload to this chain (chainid) and this deployment (verifyingContract)
     * via the domain separator. Replay within the contract is prevented by the
     * per-oracle nonce sequence (oracleNonces), and the same
     * performanceUpdateDelay throttle as updateAgentPerformance applies so an
     * authorized oracle cannot submit unlimited updates per block.
     *
     * #3542: this is the relayer path -- msg.sender may be anyone (a relayer,
     * or the oracle itself); the recovered signer must be an authorized
     * oracle. The old version required signer == msg.sender AND
     * onlyAuthorizedOracle, so the signature proved nothing the caller's own
     * oracle status did not already prove.
     * @param _agentWallet Agent wallet address
     * @param _accuracy Accuracy score
     * @param _successful Whether submission was successful
     * @param _timestamp Timestamp of update
     * @param _nonce Oracle nonce
     * @param _signature Oracle signature
     */
    function updateAgentPerformanceWithSignature(
        address _agentWallet,
        uint256 _accuracy,
        bool _successful,
        uint256 _timestamp,
        uint256 _nonce,
        bytes memory _signature
    ) external
        supportedAgent(_agentWallet)
        whenNotPaused
    {
        if (block.timestamp > _timestamp + 1 hours) revert SignatureExpired();
        if (_timestamp > block.timestamp) revert SignatureTimestampInFuture();

        // EIP-712 digest: domain separator carries chainid + address(this).
        bytes32 structHash = keccak256(abi.encode(
            PERFORMANCE_UPDATE_TYPEHASH,
            _agentWallet,
            _accuracy,
            _successful,
            _timestamp,
            _nonce
        ));
        address signer = ECDSA.recover(_hashTypedDataV4(structHash), _signature);
        // The signature IS the authorization now: the signer must be an
        // authorized oracle; msg.sender only relays the payload.
        require(authorizedOracles[signer], "Signer not authorized oracle");
        if (oracleNonces[signer] != _nonce) revert InvalidNonce();
        if (block.timestamp < lastPerformanceUpdateTime[_agentWallet] + performanceUpdateDelay) {
            revert UpdateTooFrequent();
        }

        // Update nonce and rate-limit timestamp only after the signature is
        // verified, so a failed call does not consume the oracle's nonce.
        oracleNonces[signer]++;
        lastPerformanceUpdateTime[_agentWallet] = block.timestamp;

        // Update reputation
        updateOracleReputation(signer, true);

        // Call internal update function
        _updateAgentPerformanceInternal(_agentWallet, _accuracy, _successful);

        emit PerformanceUpdateWithSignature(signer, _agentWallet);
    }

    /**
     * @dev Internal function to update agent performance metrics
     * @param _agentWallet Agent wallet address
     * @param _accuracy Accuracy score
     * @param _successful Whether submission was successful
     */
    function _updateAgentPerformanceInternal(
        address _agentWallet,
        uint256 _accuracy,
        bool _successful
    ) internal {
        // #3542: accuracy is a percent (0-100). Unbounded values let one
        // basis-point-scale report (e.g. 9500) pin averageAccuracy -- and
        // therefore the tier -- for hundreds of subsequent updates, keeping
        // the agent above the accuracy-slash threshold on bad evidence.
        require(_accuracy <= 100, "Accuracy out of range");

        AgentMetrics storage metrics = agentMetrics[_agentWallet];

        metrics.totalSubmissions++;
        if (_successful) {
            metrics.successfulSubmissions++;
            consecutiveMissedJobs[_agentWallet] = 0;
        } else {
            consecutiveMissedJobs[_agentWallet]++;
        }

        // Update average accuracy (weighted average)
        uint256 totalAccuracy = metrics.averageAccuracy * (metrics.totalSubmissions - 1) + _accuracy;
        metrics.averageAccuracy = totalAccuracy / metrics.totalSubmissions;

        metrics.lastUpdateTime = block.timestamp;

        // Calculate new tier from the real score (#3546): tierScore stores
        // the computed score, not the bucket floor.
        uint256 score = _agentScore(_agentWallet);
        metrics.tierScore = score;
        PerformanceTier newTier = _tierFromScore(score);
        PerformanceTier oldTier = metrics.currentTier;

        if (newTier != oldTier) {
            metrics.currentTier = newTier;

            // #3535: no per-stake refresh here. Rewriting currentAPY/agentTier
            // on every ACTIVE stake cost ~35k gas per stake, so a few hundred
            // staked positions could push a tier change past the block gas
            // limit and freeze the agent's tier. ACTIVE stakes now derive
            // APY/tier lazily from the agent's live tier at read time
            // (_effectiveStakeTerms), which yields identical reward values --
            // the old loop applied the new APY retroactively to the whole
            // lastRewardTime window anyway.
            emit AgentTierUpdated(_agentWallet, oldTier, newTier, metrics.tierScore);
        }
    }

    /**
     * @dev Rotate an oracle (owner only)
     * @param _oldOracle Old oracle address
     * @param _newOracle New oracle address
     */
    function rotateOracle(address _oldOracle, address _newOracle) external onlyOwner {
        if (!authorizedOracles[_oldOracle]) revert OldOracleNotAuthorized();
        if (authorizedOracles[_newOracle]) revert NewOracleAlreadyAuthorized();
        if (block.timestamp < lastOracleRotation + oracleRotationPeriod) revert RotationTooSoon();

        // #3547: route the old oracle through the shared removal path so
        // oracleCount/oracleList stay in sync, then add the replacement.
        _removeOracleCore(_oldOracle);
        authorizedOracles[_newOracle] = true;
        oracleList.push(_newOracle);
        oracleCount++;
        lastOracleRotation = block.timestamp;

        emit OracleRotated(_oldOracle, _newOracle);
    }

    /**
     * @dev Update oracle reputation
     * @param _oracle Oracle address
     * @param _successful Whether the update was successful
     */
    function updateOracleReputation(address _oracle, bool _successful) internal {
        OracleReputation storage rep = oracleReputations[_oracle];
        rep.totalUpdates++;

        if (_successful) {
            rep.successfulUpdates++;
        } else {
            rep.disputedUpdates++;
        }
        rep.reputationScore = (rep.successfulUpdates * 100) / rep.totalUpdates;

        // Remove oracle if reputation falls below threshold.
        // #3547: go through the shared removal path so oracleCount and
        // oracleList stay consistent and OracleRemoved fires — the old
        // code left count/list stale and made removeOracle revert
        // "Oracle not authorized" afterwards.
        if (!_successful && rep.reputationScore < 50 && rep.totalUpdates >= 10) {
            _removeOracleCore(_oracle);
            emit OracleRemovedForLowReputation(_oracle, rep.reputationScore);
        }
    }

    /**
     * @dev Report a disputed oracle update
     * @param _oracle Oracle address
     * @param _evidence Evidence of dispute
     */
    function reportDisputedOracle(address _oracle, string memory _evidence) external onlyOwner {
        if (!authorizedOracles[_oracle]) revert OracleNotAuthorized();

        updateOracleReputation(_oracle, false);
    }

    /**
     * @dev Set performance update delay (owner only)
     * @param _delay New delay in seconds
     */
    function setPerformanceUpdateDelay(uint256 _delay) external onlyOwner {
        performanceUpdateDelay = _delay;
    }

    /**
     * @dev Set oracle rotation period (owner only)
     * @param _period New period in seconds
     */
    function setOracleRotationPeriod(uint256 _period) external onlyOwner {
        oracleRotationPeriod = _period;
    }

    // =========================
    // Rate Limiting Admin Functions
    // =========================

    /**
     * @dev Set max stakes per day (owner only)
     * @param _maxStakes New maximum stakes per day
     */
    function setMaxStakesPerDay(uint256 _maxStakes) external onlyOwner {
        if (_maxStakes < 1) revert MaxStakesPerDayTooLow();
        if (_maxStakes > 100) revert MaxStakesPerDayTooHigh();
        maxStakesPerDay = _maxStakes;
    }

    /**
     * @dev Set max stakes per user (owner only)
     * @param _maxStakes New maximum total stakes per user
     */
    function setMaxStakesPerUser(uint256 _maxStakes) external onlyOwner {
        if (_maxStakes < 1) revert MaxStakesPerUserTooLow();
        if (_maxStakes > 500) revert MaxStakesPerUserTooHigh();
        maxStakesPerUser = _maxStakes;
    }

    /**
     * @dev Set stake cooldown (owner only)
     * @param _cooldown New cooldown period in seconds
     */
    function setStakeCooldown(uint256 _cooldown) external onlyOwner {
        if (_cooldown > 1 hours) revert CooldownTooLong();
        stakeCooldown = _cooldown;
    }
}
