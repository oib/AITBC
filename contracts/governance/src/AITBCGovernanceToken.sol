// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract AITBCGovernanceToken is ERC20 {
    string public constant NAME = "AITBC Governance Token";
    string public constant SYMBOL = "GOV";
    uint8 public constant DECIMALS = 18;
    uint256 public constant TOTAL_SUPPLY = 1_000_000_000 * 10**18;

    mapping(address => uint256) public stakedTokens;
    mapping(address => uint256) public votingPower;
    mapping(address => uint256) public stakeLockEnd;
    uint256 public totalStakedTokens;

    // Voting-power checkpoints: AITBCVoting reads power at proposal start
    // (#1118) so tokens cannot be voted twice by moving between addresses
    // while a vote is open. #3608: checkpoints store the components
    // (balance, stake, lock end) rather than a precomputed power so
    // getPastVotingPower can apply the staking multiplier at the query
    // timestamp — the 2x applies only while the stake is locked.
    struct PowerCheckpoint {
        uint256 timestamp;
        uint256 balance;
        uint256 staked;
        uint256 lockEnd;
    }
    mapping(address => PowerCheckpoint[]) private _powerCheckpoints;

    // #3586: global stake checkpoints so getPastTotalSupply can answer
    // "total possible voting power strictly before a timestamp" for the
    // OZ Governor quorum/5%-cap reads. Appended by the only two mutators
    // of totalStakedTokens — stake() and unstake().
    struct TotalStakeCheckpoint {
        uint256 timestamp;
        uint256 totalStaked;
    }
    TotalStakeCheckpoint[] private _totalStakeCheckpoints;

    /// @dev The 2x multiplier applies only while block.timestamp is before
    /// the stake's lock end — afterwards the position is fully liquid and
    /// must not keep double weight forever.
    function _multiplierFor(uint256 lockEnd, uint256 timestamp) internal pure returns (uint256) {
        return timestamp < lockEnd ? STAKING_MULTIPLIER : 1;
    }

    function _checkpointTotalStaked() internal {
        TotalStakeCheckpoint[] storage cps = _totalStakeCheckpoints;
        uint256 len = cps.length;
        if (len > 0 && cps[len - 1].timestamp == block.timestamp) {
            cps[len - 1].totalStaked = totalStakedTokens;
        } else {
            cps.push(TotalStakeCheckpoint(block.timestamp, totalStakedTokens));
        }
    }

    /// @dev Total staked strictly BEFORE a timestamp — same strictly-before
    /// binary search as getPastVotingPower. Before the first checkpoint
    /// the answer is 0 (nothing was staked yet).
    function _pastTotalStaked(uint256 timestamp) internal view returns (uint256) {
        TotalStakeCheckpoint[] storage cps = _totalStakeCheckpoints;
        uint256 len = cps.length;
        if (len == 0 || cps[0].timestamp >= timestamp) return 0;
        uint256 lo = 0;
        uint256 hi = len - 1;
        while (lo < hi) {
            uint256 mid = (lo + hi + 1) / 2;
            if (cps[mid].timestamp < timestamp) lo = mid;
            else hi = mid - 1;
        }
        return cps[lo].totalStaked;
    }

    function _setVotingPower(address account) internal {
        uint256 bal = balanceOf(account);
        uint256 staked = stakedTokens[account];
        uint256 power = bal + staked * _multiplierFor(stakeLockEnd[account], block.timestamp);
        votingPower[account] = power;
        PowerCheckpoint[] storage cps = _powerCheckpoints[account];
        uint256 len = cps.length;
        if (len > 0 && cps[len - 1].timestamp == block.timestamp) {
            cps[len - 1] = PowerCheckpoint(block.timestamp, bal, staked, stakeLockEnd[account]);
        } else {
            cps.push(PowerCheckpoint(block.timestamp, bal, staked, stakeLockEnd[account]));
        }
        emit VotingPowerUpdated(account, power);
    }

    /// @dev Permissionless crank: rewrites the stored votingPower and
    /// appends a fresh checkpoint once a lock has expired, so views and
    /// indexers converge without waiting for the account's next transfer.
    function refreshVotingPower(address account) external {
        _setVotingPower(account);
    }

    /// @dev Voting power strictly BEFORE a timestamp: tokens moved in the
    /// same block the proposal was created must not count (#1118). The
    /// multiplier is evaluated at the query timestamp, so a stake whose
    /// lock expired before the snapshot reads at 1x even if the account
    /// never transacted again (#3608).
    function getPastVotingPower(address account, uint256 timestamp) external view returns (uint256) {
        return _pastVotingPower(account, timestamp);
    }

    function _pastVotingPower(address account, uint256 timestamp) internal view returns (uint256) {
        PowerCheckpoint[] storage cps = _powerCheckpoints[account];
        uint256 len = cps.length;
        if (len == 0 || cps[0].timestamp >= timestamp) return 0;
        uint256 lo = 0;
        uint256 hi = len - 1;
        while (lo < hi) {
            uint256 mid = (lo + hi + 1) / 2;
            if (cps[mid].timestamp < timestamp) lo = mid;
            else hi = mid - 1;
        }
        PowerCheckpoint storage cp = cps[lo];
        return cp.balance + cp.staked * _multiplierFor(cp.lockEnd, timestamp);
    }

    /// @dev Total possible voting power: liquid balances plus staked at the
    /// multiplier — the denominator quorum percentages should count (#1118).
    function getTotalVotingPower() external view returns (uint256) {
        return totalSupply() + (totalStakedTokens * (STAKING_MULTIPLIER - 1));
    }

    uint256 public constant MIN_LOCK_PERIOD = 30 days;
    uint256 public constant STAKING_MULTIPLIER = 2; // 2x voting power

    event TokensStaked(address indexed staker, uint256 amount, uint256 lockPeriod);
    event TokensUnstaked(address indexed staker, uint256 amount);
    event VotingPowerUpdated(address indexed account, uint256 newPower);

    constructor() ERC20(NAME, SYMBOL) {
        _mint(msg.sender, TOTAL_SUPPLY);
    }

    function stake(uint256 amount, uint256 lockPeriod) external {
        require(balanceOf(msg.sender) >= amount, "Insufficient balance");
        require(lockPeriod >= MIN_LOCK_PERIOD, "Lock period too short");
        require(stakedTokens[msg.sender] == 0, "Already staking");

        _transfer(msg.sender, address(this), amount);
        stakedTokens[msg.sender] = amount;
        totalStakedTokens += amount;
        _checkpointTotalStaked();
        stakeLockEnd[msg.sender] = block.timestamp + lockPeriod;

        _setVotingPower(msg.sender);

        emit TokensStaked(msg.sender, amount, lockPeriod);
    }

    function unstake(uint256 amount) external {
        require(stakedTokens[msg.sender] >= amount, "Insufficient staked tokens");
        require(block.timestamp >= stakeLockEnd[msg.sender], "Stake still locked");

        stakedTokens[msg.sender] -= amount;
        totalStakedTokens -= amount;
        _checkpointTotalStaked();
        _transfer(address(this), msg.sender, amount);

        _setVotingPower(msg.sender);

        emit TokensUnstaked(msg.sender, amount);
    }

    /// @dev Live voting power — always current, including after a lock
    /// expires (the stored votingPower mapping only updates on writes).
    /// The token contract itself holds pooled stake and is not a voter.
    function getVotingPower(address account) external view returns (uint256) {
        return _votingPower(account);
    }

    function _votingPower(address account) internal view returns (uint256) {
        if (account == address(this)) return 0;
        return balanceOf(account) +
            stakedTokens[account] * _multiplierFor(stakeLockEnd[account], block.timestamp);
    }

    // ------------------------------------------------------------------
    // #3586: ERC-6372 / IERC5805 read surface so the OZ Governor stack in
    // AgentDAO can govern with this token. The power model is own-balance
    // plus own-stake — there is NO delegation, so delegates()/delegate()/
    // delegateBySig() deliberately do not exist (they would double-count
    // or fabricate a second power source). This surface is read-only
    // governance compatibility: every function forwards to the existing
    // checkpoint machinery, nothing about power computation changes.
    // ------------------------------------------------------------------

    /// @dev ERC-6372 clock. The checkpoint machinery is timestamp-native
    /// (PowerCheckpoint.timestamp, strictly-before lookups, #3608's
    /// multiplier-at-query-timestamp), so the Governor's delay/period are
    /// SECONDS, not block counts.
    function clock() external view returns (uint48) {
        return uint48(block.timestamp);
    }

    /// @dev ERC-6372 machine-readable clock mode — timestamp from the
    /// default (block.timestamp) source.
    // solhint-disable-next-line func-name-mixedcase
    function CLOCK_MODE() external pure returns (string memory) {
        return "mode=timestamp&from=default";
    }

    /// @dev Current (live) voting power — same answer as getVotingPower,
    /// including the address(this) == 0 rule.
    function getVotes(address account) external view returns (uint256) {
        return _votingPower(account);
    }

    /// @dev Voting power strictly BEFORE `timepoint` — same semantics as
    /// getPastVotingPower: checkpoints at exactly `timepoint` are excluded
    /// (#1118 anti-flash-loan). NOTE: unlike OZ ERC20Votes this does NOT
    /// revert when `timepoint >= clock()` — it returns the latest
    /// checkpoint before the timepoint. Governor only ever queries past
    /// timepoints (voteStart snapshots), so the deviation is unreachable
    /// in-protocol and keeps quorum()/getPastTotalSupply views total.
    function getPastVotes(address account, uint256 timepoint) external view returns (uint256) {
        return _pastVotingPower(account, timepoint);
    }

    /// @dev Total possible voting power strictly BEFORE `timepoint`:
    /// the fixed TOTAL_SUPPLY (minted once in the constructor, never
    /// burned — there is no burn path) plus staked tokens at the
    /// multiplier, using the past total-stake series. Mirrors
    /// getTotalVotingPower() at a past timestamp; same no-future-revert
    /// deviation as getPastVotes.
    function getPastTotalSupply(uint256 timepoint) external view returns (uint256) {
        return TOTAL_SUPPLY + _pastTotalStaked(timepoint) * (STAKING_MULTIPLIER - 1);
    }

    function _update(address from, address to, uint256 value) internal override {
        super._update(from, to, value);

        // Recalculate voting power for both parties. #3608: skip
        // address(this) — the staking contract holds pooled tokens and is
        // not a voter; checkpointing it created a phantom holder equal to
        // totalStakedTokens in views and indexers.
        if (from != address(0) && from != address(this)) {
            _setVotingPower(from);
        }
        if (to != address(0) && to != address(this)) {
            _setVotingPower(to);
        }
    }
}
