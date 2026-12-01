// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/access/Ownable.sol";
import "./SafeMath.sol";
import "@openzeppelin/contracts/utils/ReentrancyGuard.sol";

/**
 * @title GPUStaking
 * @dev GPU resource staking and reward distribution for AITBC agents
 * @notice Enables providers to stake GPU resources and earn rewards
 */
contract GPUStaking is Ownable, ReentrancyGuard {
    using SafeMath for uint256;

    // GPU resource structure. #3612: rewardRate and reputation were
    // write-only — the payout accumulator prices every provider off the
    // same pool.rewardRate, so per-provider rates never affected rewards.
    // Removed rather than kept as phantom accounting.
    struct GPUResource {
        address provider;
        uint256 gpuPower;        // Computational power units
        uint256 lockPeriod;      // Lock period in seconds
        uint256 stakeAmount;     // AITBC tokens staked
        uint256 startTime;       // When staking started
        uint256 lastRewardTime;  // Last reward calculation time
        bool isActive;           // Whether resource is active
        string gpuSpecs;         // GPU specifications (JSON)
    }

    // Staking pool structure
    struct StakingPool {
        uint256 totalGPUPower;
        uint256 totalStaked;
        uint256 rewardPool;
        uint256 rewardRate;
        uint256 utilizationRate; // Current utilization (0-10000 = 0-100%)
        bool isActive;
        // #3589: per-pool reward-per-stake accumulator (1e18-scaled reward
        // per staked-token-wei). Advanced on every stake, unstake, claim
        // and utilization change, so a share or rate change only applies
        // to time going forward — never retroactively to an unclaimed
        // interval.
        uint256 rewardPerToken;
        uint256 lastRewardUpdate;
        // #3612: real count of providers with a nonzero contribution —
        // getPoolStats().activeProviders used to always report 0.
        uint256 activeProviderCount;
        mapping(address => uint256) providerContributions;
    }

    // State variables
    IERC20 public stakingToken;
    mapping(address => GPUResource) public gpuResources;
    mapping(uint256 => StakingPool) public stakingPools;
    // Per-(pool,provider) staked-token contribution (#1462). GPUResource.
    // stakeAmount is global across pools while stakeGPU accepts an arbitrary
    // stakeAmount-per-gpuPower ratio per pool; without a per-pool stake
    // ledger, unstakeGPU priced withdrawals off the global average and could
    // debit more than the provider put into that pool — draining other
    // providers' accounted stake and underflow-locking late unstakers.
    mapping(uint256 => mapping(address => uint256)) public poolStakeAmounts;
    // #3602: lock end per (pool, provider) position. The old single
    // GPUResource.lockPeriod/startTime was overwritten by every stakeGPU,
    // so a small top-up under a short lock released a large long-locked
    // stake — and re-locked all existing power under the new term.
    mapping(uint256 => mapping(address => uint256)) public poolLockEnd;

    uint256 public poolCounter;
    // Per-pool reward accounting: a claim is bounded by the provider's
    // contribution to the named pool and by that pool's reward budget.
    // rewardDebt marks the accumulator position already settled into
    // poolBankedRewards for each (pool, provider) — pending is always
    // stake * rewardPerToken / 1e18 - rewardDebt.
    mapping(uint256 => mapping(address => uint256)) public poolBankedRewards;
    mapping(uint256 => mapping(address => uint256)) public poolRewardDebt;
    // #3610: aggregate of poolBankedRewards across providers per pool —
    // the settled-claim obligation withdrawUnallocatedRewards must not
    // touch. Incremented at every banked settle, decremented by each
    // claim payout.
    mapping(uint256 => uint256) public poolBankedTotal;
    uint256 public constant MAX_UTILIZATION = 10000; // 100%
    uint256 public constant SECONDS_PER_DAY = 86400;

    // Governance parameters
    uint256 public minStakeAmount = 100e18; // 100 AITBC
    uint256 public minLockPeriod = 7 days;
    uint256 public maxLockPeriod = 365 days;
    uint256 public baseRewardRate = 1e15; // 0.001 AITBC per GPU unit per second
    // Declared gpuPower is capped per unit of stake (#3588): reward weight
    // comes from staked tokens, but an unbounded self-declared power figure
    // could still overflow pool accounting or crowd out honest providers.
    // Owner-adjustable; 1 power unit per whole staked token by default.
    uint256 public gpuPowerPerToken = 1;

    // Events
    event GPUStaked(
        address indexed provider,
        uint256 indexed poolId,
        uint256 gpuPower,
        uint256 stakeAmount,
        uint256 lockPeriod
    );

    event GPUUnstaked(
        address indexed provider,
        uint256 indexed poolId,
        uint256 gpuPower,
        uint256 stakeAmount
    );

    event RewardsClaimed(
        address indexed provider,
        uint256 indexed poolId,
        uint256 rewardAmount
    );

    event PoolCreated(
        uint256 indexed poolId,
        string name,
        uint256 rewardRate
    );

    event RewardPoolUpdated(
        uint256 indexed poolId,
        uint256 newAmount
    );

    // #3610: rewardPool funding an owner may claw back — rewardPool minus
    // the aggregate of settled (banked) provider claims.
    event UnallocatedRewardsWithdrawn(
        uint256 indexed poolId,
        uint256 amount
    );

    event GpuPowerPerTokenUpdated(uint256 newRate);

    event EmergencyPauseActivated(uint256 poolCount, uint256 timestamp);
    event EmergencyPauseDeactivated(uint256 poolCount, uint256 timestamp);

    modifier validPool(uint256 poolId) {
        require(stakingPools[poolId].isActive, "Invalid pool");
        _;
    }

    // #3610: isActive==false is exclusively the emergency-pause state —
    // the only writers are emergencyPause (false), _createPool (true) and
    // emergencyUnpause (true); no close/deactivate path exists. Exit paths
    // therefore gate on pool EXISTENCE, not liveness, so stakers can always
    // leave a paused pool and collect banked rewards.
    modifier poolExists(uint256 poolId) {
        require(poolId > 0 && poolId <= poolCounter, "Invalid pool");
        _;
    }

    modifier onlyProvider(address provider) {
        require(gpuResources[provider].isActive, "Not a provider");
        _;
    }

    constructor(address _stakingToken) Ownable(msg.sender) {
        stakingToken = IERC20(_stakingToken);

        // Create default staking pool
        _createPool("Default GPU Pool", baseRewardRate);
    }

    /**
     * @dev Stake GPU resources
     * @param poolId ID of the staking pool
     * @param gpuPower Computational power units
     * @param stakeAmount Amount of AITBC tokens to stake
     * @param lockPeriod Lock period in seconds
     * @param gpuSpecs GPU specifications (JSON string)
     */
    function stakeGPU(
        uint256 poolId,
        uint256 gpuPower,
        uint256 stakeAmount,
        uint256 lockPeriod,
        string calldata gpuSpecs
    ) external nonReentrant validPool(poolId) {
        require(gpuPower > 0, "Invalid GPU power");
        require(stakeAmount >= minStakeAmount, "Below minimum stake");
        require(lockPeriod >= minLockPeriod && lockPeriod <= maxLockPeriod, "Invalid lock period");
        // #3588: declared power is capped per unit of stake so a minimum
        // stake cannot claim an absurd share of pool accounting.
        require(
            gpuPower <= stakeAmount.div(1e18).mul(gpuPowerPerToken),
            "GPU power exceeds stake cap"
        );

        // Transfer staking tokens
        require(
            stakingToken.transferFrom(msg.sender, address(this), stakeAmount),
            "Transfer failed"
        );

        // Create or update GPU resource
        GPUResource storage resource = gpuResources[msg.sender];
        if (!resource.isActive) {
            resource.provider = msg.sender;
            resource.isActive = true;
        }

        resource.gpuPower = resource.gpuPower.add(gpuPower);
        resource.stakeAmount = resource.stakeAmount.add(stakeAmount);
        // Latest-stake info only — the binding lock lives in poolLockEnd.
        resource.lockPeriod = lockPeriod;
        resource.startTime = block.timestamp;
        resource.lastRewardTime = block.timestamp;
        resource.gpuSpecs = gpuSpecs;

        // The position's lock end is the max over its stakes: a top-up can
        // extend it but never shorten an existing lock (#3602).
        uint256 lockEnd = block.timestamp + lockPeriod;
        if (lockEnd > poolLockEnd[poolId][msg.sender]) {
            poolLockEnd[poolId][msg.sender] = lockEnd;
        }

        // #3589: advance the pool accumulator to now and settle the
        // caller's accrued rewards into the bank under the pre-change
        // stake; the debt marker is re-anchored after the stake update.
        _updatePoolReward(poolId);
        StakingPool storage pool = stakingPools[poolId];
        uint256 settled = _pendingPoolRewards(poolId, msg.sender);
        poolBankedRewards[poolId][msg.sender] = poolBankedRewards[poolId][msg.sender].add(settled);
        poolBankedTotal[poolId] = poolBankedTotal[poolId].add(settled);
        pool.totalGPUPower = pool.totalGPUPower.add(gpuPower);
        pool.totalStaked = pool.totalStaked.add(stakeAmount);
        if (pool.providerContributions[msg.sender] == 0) {
            pool.activeProviderCount = pool.activeProviderCount.add(1);
        }
        pool.providerContributions[msg.sender] = pool.providerContributions[msg.sender].add(gpuPower);
        poolStakeAmounts[poolId][msg.sender] = poolStakeAmounts[poolId][msg.sender].add(stakeAmount);
        poolRewardDebt[poolId][msg.sender] = _poolEntitlement(poolId, msg.sender);

        emit GPUStaked(msg.sender, poolId, gpuPower, stakeAmount, lockPeriod);
    }

    /**
     * @dev Unstake GPU resources
     * @param poolId ID of the staking pool
     * @param gpuPower Amount of GPU power to unstake
     */
    function unstakeGPU(
        uint256 poolId,
        uint256 gpuPower
    ) external nonReentrant poolExists(poolId) onlyProvider(msg.sender) {
        GPUResource storage resource = gpuResources[msg.sender];
        require(resource.gpuPower >= gpuPower, "Insufficient GPU power");

        // Check lock period — per (pool, provider) position (#3602).
        require(
            block.timestamp >= poolLockEnd[poolId][msg.sender],
            "Still locked"
        );

        // #3589: advance the accumulator, then bank rewards accrued so
        // far; the contribution shrinks below and the debt marker is
        // re-anchored at the reduced stake.
        _updatePoolReward(poolId);
        StakingPool storage pool = stakingPools[poolId];
        uint256 settled = _pendingPoolRewards(poolId, msg.sender);
        poolBankedRewards[poolId][msg.sender] = poolBankedRewards[poolId][msg.sender].add(settled);
        poolBankedTotal[poolId] = poolBankedTotal[poolId].add(settled);

        // Update pool — resolved before the share math so the withdrawal is
        // priced off THIS pool's contribution, not the cross-pool average
        // (#1462).
        uint256 poolPower = pool.providerContributions[msg.sender];
        require(poolPower >= gpuPower, "Exceeds pool contribution");

        // Proportional stake return within the pool: gpuPower out of the
        // provider's poolPower share of poolStakeAmounts. A withdrawal can
        // never exceed what the provider staked into this pool, so
        // pool.totalStaked stays solvent for every provider.
        uint256 stakeToReturn = gpuPower == 0
            ? 0
            : gpuPower.mul(poolStakeAmounts[poolId][msg.sender]).div(poolPower);

        // Update resource
        resource.gpuPower = resource.gpuPower.sub(gpuPower);
        resource.stakeAmount = resource.stakeAmount.sub(stakeToReturn);

        if (resource.gpuPower == 0) {
            resource.isActive = false;
        }

        // Update pool
        pool.totalGPUPower = pool.totalGPUPower.sub(gpuPower);
        pool.totalStaked = pool.totalStaked.sub(stakeToReturn);
        uint256 remainingContribution = pool.providerContributions[msg.sender].sub(gpuPower);
        pool.providerContributions[msg.sender] = remainingContribution;
        if (remainingContribution == 0) {
            pool.activeProviderCount = pool.activeProviderCount.sub(1);
        }
        poolStakeAmounts[poolId][msg.sender] = poolStakeAmounts[poolId][msg.sender].sub(stakeToReturn);
        poolRewardDebt[poolId][msg.sender] = _poolEntitlement(poolId, msg.sender);

        // Return staked tokens
        require(stakingToken.transfer(msg.sender, stakeToReturn), "Transfer failed");

        emit GPUUnstaked(msg.sender, poolId, gpuPower, stakeToReturn);
    }

    /**
     * @dev Claim pending rewards
     * @param poolId ID of the staking pool
     */
    function claimRewards(uint256 poolId) external nonReentrant poolExists(poolId) {
        // #3589: settle accrued rewards into the bank at the current
        // accumulator position before paying.
        _updatePoolReward(poolId);
        StakingPool storage pool = stakingPools[poolId];
        uint256 settled = _pendingPoolRewards(poolId, msg.sender);
        poolBankedRewards[poolId][msg.sender] = poolBankedRewards[poolId][msg.sender].add(settled);
        poolBankedTotal[poolId] = poolBankedTotal[poolId].add(settled);
        poolRewardDebt[poolId][msg.sender] = _poolEntitlement(poolId, msg.sender);
        uint256 amount = poolBankedRewards[poolId][msg.sender];

        require(amount > 0, "No rewards to claim");

        // Debit the reward pool; a claim can never pay more than the pool
        // holds. Any excess stays banked.
        uint256 payout = amount > pool.rewardPool ? pool.rewardPool : amount;
        pool.rewardPool = pool.rewardPool.sub(payout);
        poolBankedRewards[poolId][msg.sender] = amount.sub(payout);
        poolBankedTotal[poolId] = poolBankedTotal[poolId].sub(payout);

        // Transfer rewards
        require(stakingToken.transfer(msg.sender, payout), "Transfer failed");

        emit RewardsClaimed(msg.sender, poolId, payout);
    }

    /**
     * @dev Create new staking pool
     * @param name Pool name
     * @param rewardRate Base reward rate
     */
    function createPool(
        string calldata name,
        uint256 rewardRate
    ) external onlyOwner {
        _createPool(name, rewardRate);
    }

    /**
     * @dev Update reward pool
     * @param poolId ID of the pool
     * @param amount Amount to add to reward pool
     */
    function updateRewardPool(
        uint256 poolId,
        uint256 amount
    ) external onlyOwner validPool(poolId) {
        require(stakingToken.transferFrom(msg.sender, address(this), amount), "Transfer failed");

        StakingPool storage pool = stakingPools[poolId];
        pool.rewardPool = pool.rewardPool.add(amount);

        emit RewardPoolUpdated(poolId, amount);
    }

    /**
     * @dev Withdraw reward-pool funding not owed to providers (#3610).
     * @param poolId ID of the pool
     * @param amount Amount of staking tokens to withdraw
     *
     * The bound is rewardPool minus poolBankedTotal — the aggregate of
     * SETTLED (banked) provider claims, which withdrawUnallocatedRewards
     * can never touch. Pending-but-unbanked accruals are NOT reserved:
     * they keep the same first-come shortfall semantics claims already
     * have if the remaining rewardPool cannot cover them. Uses
     * poolExists, not validPool, so the owner can recover funds while the
     * pool is paused — often exactly when this is needed.
     */
    function withdrawUnallocatedRewards(
        uint256 poolId,
        uint256 amount
    ) external nonReentrant onlyOwner poolExists(poolId) {
        StakingPool storage pool = stakingPools[poolId];
        uint256 banked = poolBankedTotal[poolId];
        uint256 unallocated = pool.rewardPool > banked
            ? pool.rewardPool.sub(banked)
            : 0;
        require(amount <= unallocated, "Exceeds unallocated rewards");

        pool.rewardPool = pool.rewardPool.sub(amount);
        require(stakingToken.transfer(owner(), amount), "Transfer failed");

        emit UnallocatedRewardsWithdrawn(poolId, amount);
    }

    /**
     * @dev Update pool utilization rate
     * @param poolId ID of the pool
     * @param utilizationRate Utilization rate (0-10000 = 0-100%)
     */
    function updateUtilizationRate(
        uint256 poolId,
        uint256 utilizationRate
    ) external onlyOwner validPool(poolId) {
        require(utilizationRate <= MAX_UTILIZATION, "Invalid utilization");

        // #3589: settle the accumulator at the OLD rate first — a rate
        // change must not retroactively rewrite the unclaimed interval.
        _updatePoolReward(poolId);
        StakingPool storage pool = stakingPools[poolId];
        pool.utilizationRate = utilizationRate;
    }

    /**
     * @dev Update the declared-power-per-stake cap (#3588)
     * @param newRate gpuPower units allowed per whole staked token
     */
    function setGpuPowerPerToken(uint256 newRate) external onlyOwner {
        gpuPowerPerToken = newRate;
        emit GpuPowerPerTokenUpdated(newRate);
    }

    /**
     * @dev Get pending rewards
     * @param provider Provider address
     * @param poolId ID of the pool
     * @return rewardAmount Pending reward amount
     */
    function getPendingRewards(
        address provider,
        uint256 poolId
    ) external view returns (uint256) {
        return poolBankedRewards[poolId][provider]
            .add(_calculatePendingRewards(provider, poolId));
    }

    /**
     * @dev Get provider info
     * @param provider Provider address
     * @return gpuPower Total GPU power
     * @return stakeAmount Total stake amount
     */
    function getProviderInfo(
        address provider
    ) external view returns (
        uint256 gpuPower,
        uint256 stakeAmount
    ) {
        GPUResource storage resource = gpuResources[provider];
        return (
            resource.gpuPower,
            resource.stakeAmount
        );
    }

    /**
     * @dev Get pool statistics
     * @param poolId ID of the pool
     * @return totalGPUPower Total GPU power in pool
     * @return totalStaked Total amount staked
     * @return utilizationRate Current utilization rate
     * @return activeProviders Number of active providers
     */
    function getPoolStats(
        uint256 poolId
    ) external view returns (
        uint256 totalGPUPower,
        uint256 totalStaked,
        uint256 utilizationRate,
        uint256 activeProviders
    ) {
        StakingPool storage pool = stakingPools[poolId];
        return (
            pool.totalGPUPower,
            pool.totalStaked,
            pool.utilizationRate,
            pool.activeProviderCount
        );
    }

    /**
     * @dev Calculate pending rewards for provider
     * @param provider Provider address
     * @param poolId ID of the pool
     * @return rewardAmount Pending reward amount
     */
    function _calculatePendingRewards(
        address provider,
        uint256 poolId
    ) internal view returns (uint256) {
        if (!gpuResources[provider].isActive) {
            return 0;
        }
        return _pendingPoolRewards(poolId, provider);
    }

    /**
     * @dev Advance the pool's reward-per-stake accumulator to block.timestamp.
     * Called on every stake, unstake, claim and utilization change so the
     * CURRENT share and rate only ever apply to time going forward.
     */
    function _updatePoolReward(uint256 poolId) internal {
        StakingPool storage pool = stakingPools[poolId];
        if (pool.totalStaked > 0 && block.timestamp > pool.lastRewardUpdate) {
            uint256 timePassed = block.timestamp.sub(pool.lastRewardUpdate);
            uint256 utilizationMultiplier = pool.utilizationRate.mul(1e4).div(MAX_UTILIZATION);
            pool.rewardPerToken = pool.rewardPerToken.add(
                pool.rewardRate
                    .mul(timePassed)
                    .mul(utilizationMultiplier)
                    .mul(1e18)
                    .div(pool.totalStaked.mul(1e4))
            );
        }
        pool.lastRewardUpdate = block.timestamp;
    }

    /**
     * @dev Accrued-but-unsettled rewards for (pool, provider): stake-weighted
     * entitlement at the accumulator projected to block.timestamp, minus the
     * settled debt marker. View-safe — used by getPendingRewards.
     */
    function _pendingPoolRewards(
        uint256 poolId,
        address provider
    ) internal view returns (uint256) {
        StakingPool storage pool = stakingPools[poolId];
        uint256 stake = poolStakeAmounts[poolId][provider];
        if (stake == 0) {
            return 0;
        }

        uint256 acc = pool.rewardPerToken;
        if (pool.totalStaked > 0 && block.timestamp > pool.lastRewardUpdate) {
            uint256 timePassed = block.timestamp.sub(pool.lastRewardUpdate);
            uint256 utilizationMultiplier = pool.utilizationRate.mul(1e4).div(MAX_UTILIZATION);
            acc = acc.add(
                pool.rewardRate
                    .mul(timePassed)
                    .mul(utilizationMultiplier)
                    .mul(1e18)
                    .div(pool.totalStaked.mul(1e4))
            );
        }

        uint256 entitlement = stake.mul(acc).div(1e18);
        uint256 debt = poolRewardDebt[poolId][provider];
        return entitlement > debt ? entitlement - debt : 0;
    }

    /**
     * @dev Stake-weighted entitlement at the STORED accumulator position —
     * the debt marker value after a settle or stake change.
     */
    function _poolEntitlement(
        uint256 poolId,
        address provider
    ) internal view returns (uint256) {
        return poolStakeAmounts[poolId][provider]
            .mul(stakingPools[poolId].rewardPerToken)
            .div(1e18);
    }

    /**
     * @dev Create new staking pool (internal)
     * @param name Pool name
     * @param rewardRate Base reward rate
     */
    function _createPool(
        string memory name,
        uint256 rewardRate
    ) internal {
        uint256 poolId = ++poolCounter;

        StakingPool storage pool = stakingPools[poolId];
        pool.rewardRate = rewardRate;
        pool.isActive = true;

        emit PoolCreated(poolId, name, rewardRate);
    }

    /**
     * @dev Emergency functions
     */
    function emergencyPause() external onlyOwner {
        // Pause all staking operations. #3610: exits (unstakeGPU,
        // claimRewards) and owner reward recovery stay open via
        // poolExists — isActive==false is the pause state, not a close.
        for (uint256 i = 1; i <= poolCounter; i++) {
            stakingPools[i].isActive = false;
        }
        emit EmergencyPauseActivated(poolCounter, block.timestamp);
    }

    function emergencyUnpause() external onlyOwner {
        // Unpause all staking operations
        for (uint256 i = 1; i <= poolCounter; i++) {
            stakingPools[i].isActive = true;
        }
        emit EmergencyPauseDeactivated(poolCounter, block.timestamp);
    }
}
