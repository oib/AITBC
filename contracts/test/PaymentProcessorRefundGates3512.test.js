import { expect } from "chai";
import { network } from "hardhat";

const { ethers, networkHelpers } = await network.getOrCreate();
const { time } = networkHelpers;

const ESCROW_TYPE = {
  Standard: 0,
  PerformanceBased: 1,
  TimeBased: 2,
  Conditional: 3,
};

const CONDITION_HASH = ethers.encodeBytes32String("perf-milestone");

/**
 * #3512 pins: PaymentProcessor.refundEscrow was ungated — the payer (or
 * owner) could take back an escrow after the release verifier approved
 * it or after its releaseTime passed, front-running the payee's
 * releaseEscrow and voiding an in-flight payout.
 *
 * Pre-fix both scenarios below succeed as refunds; post-fix they revert
 * and the beneficiary's release still pays out.
 */
describe("PaymentProcessor refund gates (#3512)", function () {
  let token, aiPowerRental, paymentProcessor;
  let deployer, payer, payee, verifier;
  let paymentAmount;

  beforeEach(async function () {
    [deployer, payer, payee, verifier] = await ethers.getSigners();

    const AIToken = await ethers.getContractFactory("AIToken");
    token = await AIToken.deploy(ethers.parseUnits("1000000", 18));
    await token.waitForDeployment();
    await token.mint(payer.address, ethers.parseEther("10000"));

    const MockVerifier = await ethers.getContractFactory("MockVerifier");
    const zkVerifier = await MockVerifier.deploy();
    await zkVerifier.waitForDeployment();
    const groth16Verifier = await MockVerifier.deploy();
    await groth16Verifier.waitForDeployment();

    const AIPowerRental = await ethers.getContractFactory("AIPowerRental");
    aiPowerRental = await AIPowerRental.deploy(
      await token.getAddress(),
      await zkVerifier.getAddress(),
      await groth16Verifier.getAddress()
    );
    await aiPowerRental.waitForDeployment();

    const PaymentProcessor = await ethers.getContractFactory("PaymentProcessor");
    paymentProcessor = await PaymentProcessor.deploy(
      await token.getAddress(),
      await aiPowerRental.getAddress()
    );
    await paymentProcessor.waitForDeployment();

    paymentAmount = ethers.parseEther("1");

    await token
      .connect(payer)
      .approve(await paymentProcessor.getAddress(), ethers.parseEther("10000"));
    await paymentProcessor.connect(deployer).authorizePayer(payer.address);
    await paymentProcessor.connect(deployer).authorizePayee(payee.address);
    await paymentProcessor.connect(deployer).authorizeReleaseVerifier(verifier.address);
  });

  /// Headline pin 1: once a verifier approves a PerformanceBased escrow,
  /// neither payer nor owner may refund — the payee's release is due.
  /// Dies unfixed (the refund succeeds and pays the payer).
  it("blocks payer and owner refunds after verifier approval", async function () {
    await paymentProcessor
      .connect(payer)
      .createEscrow(
        payee.address,
        paymentAmount,
        0,
        ESCROW_TYPE.PerformanceBased,
        CONDITION_HASH
      );
    await paymentProcessor.connect(verifier).approveEscrowRelease(0);

    await expect(
      paymentProcessor.connect(payer).refundEscrow(0, "changed mind")
    ).to.be.revertedWith("Escrow release approved, cannot refund");
    await expect(
      paymentProcessor.connect(deployer).refundEscrow(0, "dispute")
    ).to.be.revertedWith("Escrow release approved, cannot refund");

    // The approved payout still lands.
    const before = await token.balanceOf(payee.address);
    await paymentProcessor.connect(payee).releaseEscrow(0);
    expect(await token.balanceOf(payee.address) - before).to.equal(paymentAmount);
  });

  /// Headline pin 2: once a TimeBased escrow's releaseTime has passed,
  /// the refund window is closed — refunding would front-run the payee's
  /// now-due release. Dies unfixed.
  it("blocks refunds after releaseTime and still pays the payee", async function () {
    const releaseTime = (await time.latest()) + 3600;
    await paymentProcessor
      .connect(payer)
      .createEscrow(
        payee.address,
        paymentAmount,
        releaseTime,
        ESCROW_TYPE.TimeBased,
        CONDITION_HASH
      );

    await time.increaseTo(BigInt(releaseTime) + 1n);

    await expect(
      paymentProcessor.connect(payer).refundEscrow(0, "too late")
    ).to.be.revertedWith("Release time passed, cannot refund");

    const before = await token.balanceOf(payee.address);
    await paymentProcessor.connect(payee).releaseEscrow(0);
    expect(await token.balanceOf(payee.address) - before).to.equal(paymentAmount);
  });

  /// Guards: before the gates engage the refund path is unchanged —
  /// unapproved PerformanceBased and pre-releaseTime TimeBased escrows
  /// remain refundable.
  it("still allows refunds before approval and before releaseTime", async function () {
    // Unapproved PerformanceBased.
    await paymentProcessor
      .connect(payer)
      .createEscrow(
        payee.address,
        paymentAmount,
        0,
        ESCROW_TYPE.PerformanceBased,
        CONDITION_HASH
      );
    await paymentProcessor.connect(payer).refundEscrow(0, "no verdict yet");
    expect((await paymentProcessor.escrowAccounts(0)).isRefunded).to.equal(true);

    // TimeBased inside the window.
    const releaseTime = (await time.latest()) + 3600;
    await paymentProcessor
      .connect(payer)
      .createEscrow(
        payee.address,
        paymentAmount,
        releaseTime,
        ESCROW_TYPE.TimeBased,
        CONDITION_HASH
      );
    await paymentProcessor.connect(payer).refundEscrow(1, "inside window");
    expect((await paymentProcessor.escrowAccounts(1)).isRefunded).to.equal(true);
  });
});
