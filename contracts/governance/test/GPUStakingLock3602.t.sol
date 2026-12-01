// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../src/GPUStaking.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract T3602Token is ERC20 {
    constructor() ERC20("Mock AITBC", "MAIT") {
        _mint(msg.sender, 10_000_000 * 10 ** 18);
    }
}

/// #3602 pins: stakeGPU overwrote the provider's single global
/// lockPeriod/startTime on every call, so a 1,000 AIT stake under a
/// 365-day lock was withdrawable after 7 days via a 100 AIT top-up under
/// a 7-day lock — and the top-up re-locked all existing power. The lock
/// is now a per-(pool, provider) end that only ever extends.
///
/// Warp targets are absolute timestamps computed in one straight-line
/// block BEFORE the first cheatcode call and passed to vm.warp as bare
/// locals: via_ir miscompiles fresh arithmetic evaluated after vm.*
/// calls, and the pin must compile on the unfixed contract (no
/// poolLockEnd reads).
contract GPUStakingLock3602Test is Test {
    T3602Token token;
    GPUStaking staking;
    address provider = address(0xA);

    function setUp() public {
        token = new T3602Token();
        staking = new GPUStaking(address(token));
        token.transfer(provider, 1_000_000e18);
    }

    function _stake(uint256 poolId, uint256 power, uint256 amount, uint256 lockPeriod) internal {
        vm.startPrank(provider);
        token.approve(address(staking), amount);
        staking.stakeGPU(poolId, power, amount, lockPeriod, "{}");
        vm.stopPrank();
    }

    /// Headline: a short-lock top-up in another pool must not release the
    /// long-locked position — each (pool, provider) position keeps its own
    /// lock end.
    function testShortTopUpDoesNotReleaseLongLock() public {
        staking.createPool("pool2", 1e15);

        uint256 t0 = block.timestamp;
        uint256 lockEnd1 = t0 + 365 days;
        uint256 stake2Time = lockEnd1 - 30 days;
        uint256 pool2End = stake2Time + 7 days;
        uint256 pool2Released = pool2End + 1;
        uint256 pool1Released = lockEnd1 + 1;

        _stake(1, 1000, 1000e18, 365 days); // long-locked position, pool1

        vm.warp(stake2Time);                // inside the 365-day lock
        _stake(2, 100, 100e18, 7 days);     // small short-lock top-up, pool2

        vm.warp(pool2Released);             // pool2 lock lapsed; pool1 not

        // The pool2 position is withdrawable on its own clock...
        vm.prank(provider);
        staking.unstakeGPU(2, 100);

        // ...but the pool1 position is still locked for the full 365 days.
        vm.prank(provider);
        vm.expectRevert("Still locked");
        staking.unstakeGPU(1, 1000);

        // After the real lock end it withdraws normally.
        vm.warp(pool1Released);
        vm.prank(provider);
        staking.unstakeGPU(1, 1000);
        assertEq(token.balanceOf(provider), 1_000_000e18);
    }

    /// Same pool: a short-lock top-up must not shorten the existing lock
    /// end either (max semantics, not latest-wins).
    function testSamePoolTopUpCannotShortenLock() public {
        uint256 t0 = block.timestamp;
        uint256 lockEnd1 = t0 + 365 days;
        uint256 topUpTime = lockEnd1 - 30 days;
        uint256 stillLocked = lockEnd1 - 1;
        uint256 released = lockEnd1 + 1;

        _stake(1, 1000, 1000e18, 365 days);

        vm.warp(topUpTime);
        _stake(1, 100, 100e18, 7 days); // would have reset the lock unfixed

        vm.warp(stillLocked);
        vm.prank(provider);
        vm.expectRevert("Still locked");
        staking.unstakeGPU(1, 1100);

        vm.warp(released);
        vm.prank(provider);
        staking.unstakeGPU(1, 1100);
        assertEq(token.balanceOf(provider), 1_000_000e18);
    }

    /// A longer re-stake extends the position's lock end — top-ups under
    /// a longer term push the end out (never pull it in).
    function testLongerRestakeExtendsLockEnd() public {
        uint256 t0 = block.timestamp;
        uint256 firstEnd = t0 + 7 days;
        uint256 restakeTime = firstEnd - 1 days;
        uint256 firstEndPassed = firstEnd + 1;

        _stake(1, 1000, 1000e18, 7 days);

        vm.warp(restakeTime);
        _stake(1, 100, 100e18, 365 days); // extends end far past firstEnd

        // Past the FIRST lock end the position is still locked.
        vm.warp(firstEndPassed);
        vm.prank(provider);
        vm.expectRevert("Still locked");
        staking.unstakeGPU(1, 1100);
    }
}
