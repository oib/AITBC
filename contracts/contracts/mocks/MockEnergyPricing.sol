// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/utils/math/Math.sol";
import "../IEnergyPricing.sol";

contract MockEnergyPricing is IEnergyPricing {
    /// @dev Mirrors DynamicPricing.MAX_SETTLEMENT_UNIT_SCALE.
    uint256 public constant MAX_SETTLEMENT_UNIT_SCALE = 1e36;
    /// @dev The floor is denominated at the 18-decimal token's atomic-per-token scale.
    uint256 private constant TOKEN_SCALE = 1e18;
    EnergyProfile private _profile;
    EnergyRate private _rate;
    uint256 private _floor;
    bool private _floorValid;

    address public override energyPublisher;

    constructor(
        address provider,
        string memory modelId,
        uint256 floor,
        uint256 aitPerEur
    ) {
        _profile = EnergyProfile({
            enabled: true,
            revision: 1,
            modelId: modelId,
            provider: provider,
            tbpWatts: 200,
            eurPerKwh: 30
        });
        _rate = EnergyRate({
            enabled: true,
            version: 1,
            aitPerEur: aitPerEur,
            observedAt: block.timestamp,
            submittedAt: block.timestamp,
            sourceKind: "mock"
        });
        _floor = floor;
        _floorValid = true;
    }

    function getEnergyProfile(string calldata) external view override returns (EnergyProfile memory) {
        return _profile;
    }

    function getEnergyRate() external view override returns (EnergyRate memory) {
        return _rate;
    }

    function getEnergyFloor(
        string calldata,
        uint256,
        uint256,
        uint256 _settlementUnitScale
    ) external view override returns (uint256 netFloor, bool valid, string memory reason) {
        // #3509: the mock used to ignore the scale entirely, so a caller could
        // pass scale=1 and receive the full floor — the exact collapse the
        // real DynamicPricing implementation prices correctly. Mirror its
        // contract: out-of-range scales are invalid, in-range scales rescale
        // the floor linearly (the real floor is proportional to the scale).
        if (_settlementUnitScale == 0 || _settlementUnitScale > MAX_SETTLEMENT_UNIT_SCALE) {
            return (0, false, "invalid settlement scale");
        }
        return (Math.mulDiv(_floor, _settlementUnitScale, TOKEN_SCALE), _floorValid, "");
    }

    function setEnergyPublisher(address publisher) external override {
        energyPublisher = publisher;
    }

    function registerEnergyProfile(
        string calldata,
        address,
        string calldata,
        uint256,
        uint256
    ) external override {}

    function setResourceTariff(string calldata, uint256) external override {}

    function publishEnergyRate(
        uint256 aitPerEur,
        uint256 observedAt,
        string calldata sourceKind
    ) external override {
        _rate.aitPerEur = aitPerEur;
        _rate.observedAt = observedAt;
        _rate.sourceKind = sourceKind;
    }

    function setMaxRateAge(uint256) external override {}
}
