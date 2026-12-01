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

const RELEASE_CONDITION = {
  Immediate: 0,
  Manual: 1,
  Performance: 2,
  TimeBased: 3,
  DisputeResolution: 4,
};

/**
 * #3525 pins: PaymentProcessor shared one counter between payments and
 * escrows. An escrow id therefore satisfied paymentExists() and
 * getPayment(escrowId) returned a phantom `Created` payment; and
 * agreementPayments was last-writer-wins, so any authorized payer could
 * overwrite another payer's agreement -> payment mapping.
 *
 * Fix: escrows draw from their own escrowCounter, both counters start at
 * 1 (id 0 is never valid), and createPayment rejects an agreementId that
 * already maps to a payment.
 */
describe("PaymentProcessor shared id counter (#3525)", function () {
  let token, aiPowerRental, paymentProcessor;
  let deployer, payer, payee, payer2;
  let paymentAmount;

  beforeEach(async function () {
    [deployer, payer, payee, payer2] = await ethers.getSigners();

    const AIToken = await ethers.getContractFactory("AIToken");
    token = await AIToken.deploy(ethers.parseUnits("1000000", 18));
    await token.waitForDeployment();
    await token.mint(payer.address, ethers.parseEther("10000"));
    await time.increase(86401); // AIToken mint cooldown is 1 day
    await token.mint(payer2.address, ethers.parseEther("10000"));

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

    for (const p of [payer, payer2]) {
      await token
        .connect(p)
        .approve(await paymentProcessor.getAddress(), ethers.parseEther("10000"));
    }
    await paymentProcessor.connect(deployer).authorizePayer(payer.address);
    await paymentProcessor.connect(deployer).authorizePayer(payer2.address);
    await paymentProcessor.connect(deployer).authorizePayee(payee.address);
  });

  it("escrow ids do not alias payment ids — getPayment(escrowId) reverts", async function () {
    const escrowId = Number(
      await paymentProcessor
        .connect(payer)
        .createEscrow.staticCall(payee.address, paymentAmount, 0, ESCROW_TYPE.Standard, ethers.ZeroHash)
    );
    await paymentProcessor
      .connect(payer)
      .createEscrow(payee.address, paymentAmount, 0, ESCROW_TYPE.Standard, ethers.ZeroHash);

    // With a dedicated escrow counter the first escrow id is 1; with no
    // payments created, no payment id exists at all.
    await expect(paymentProcessor.getPayment(escrowId)).to.be.revertedWith(
      "Payment does not exist"
    );
    // Id 0 is never valid either.
    await expect(paymentProcessor.getPayment(0)).to.be.revertedWith(
      "Payment does not exist"
    );
  });

  it("payments and escrows draw from independent 1-based counters", async function () {
    const paymentId1 = Number(
      await paymentProcessor
        .connect(payer)
        .createPayment.staticCall(
          payee.address, paymentAmount, ethers.ZeroHash, "p1", RELEASE_CONDITION.Manual
        )
    );
    await paymentProcessor
      .connect(payer)
      .createPayment(payee.address, paymentAmount, ethers.ZeroHash, "p1", RELEASE_CONDITION.Manual);

    const escrowId1 = Number(
      await paymentProcessor
        .connect(payer)
        .createEscrow.staticCall(payee.address, paymentAmount, 0, ESCROW_TYPE.Standard, ethers.ZeroHash)
    );
    await paymentProcessor
      .connect(payer)
      .createEscrow(payee.address, paymentAmount, 0, ESCROW_TYPE.Standard, ethers.ZeroHash);

    const paymentId2 = Number(
      await paymentProcessor
        .connect(payer)
        .createPayment.staticCall(
          payee.address, paymentAmount, ethers.ZeroHash, "p2", RELEASE_CONDITION.Manual
        )
    );
    await paymentProcessor
      .connect(payer)
      .createPayment(payee.address, paymentAmount, ethers.ZeroHash, "p2", RELEASE_CONDITION.Manual);

    const escrowId2 = Number(
      await paymentProcessor
        .connect(payer)
        .createEscrow.staticCall(payee.address, paymentAmount, 0, ESCROW_TYPE.Standard, ethers.ZeroHash)
    );
    await paymentProcessor
      .connect(payer)
      .createEscrow(payee.address, paymentAmount, 0, ESCROW_TYPE.Standard, ethers.ZeroHash);

    expect(paymentId1).to.equal(1);
    expect(escrowId1).to.equal(1);
    expect(paymentId2).to.equal(2);
    expect(escrowId2).to.equal(2);

    // The payment space is gapless: ids 1 and 2 are both real payments.
    const p1 = await paymentProcessor.getPayment(1);
    const p2 = await paymentProcessor.getPayment(2);
    expect(p1.amount).to.equal(paymentAmount);
    expect(p2.amount).to.equal(paymentAmount);
    expect(p2.status).to.equal(0); // Created
  });

  it("rejects a second payment for an already-mapped agreementId", async function () {
    const agreementId = ethers.encodeBytes32String("agreement-3525");

    const firstId = Number(
      await paymentProcessor
        .connect(payer)
        .createPayment.staticCall(
          payee.address, paymentAmount, agreementId, "first", RELEASE_CONDITION.Manual
        )
    );
    await paymentProcessor
      .connect(payer)
      .createPayment(payee.address, paymentAmount, agreementId, "first", RELEASE_CONDITION.Manual);

    // Same payer cannot re-map the agreement.
    await expect(
      paymentProcessor
        .connect(payer)
        .createPayment(payee.address, paymentAmount, agreementId, "second", RELEASE_CONDITION.Manual)
    ).to.be.revertedWith("Agreement already has a payment");

    // A different authorized payer cannot overwrite the mapping either —
    // this was the cross-payer hijack.
    await expect(
      paymentProcessor
        .connect(payer2)
        .createPayment(payee.address, paymentAmount, agreementId, "hijack", RELEASE_CONDITION.Manual)
    ).to.be.revertedWith("Agreement already has a payment");

    // The mapping still points at the first payment.
    expect(await paymentProcessor.getAgreementPayment(agreementId)).to.equal(firstId);
  });

  it("distinct agreementIds still map independently", async function () {
    const a1 = ethers.encodeBytes32String("agreement-a");
    const a2 = ethers.encodeBytes32String("agreement-b");

    const id1 = Number(
      await paymentProcessor
        .connect(payer)
        .createPayment.staticCall(
          payee.address, paymentAmount, a1, "one", RELEASE_CONDITION.Manual
        )
    );
    await paymentProcessor
      .connect(payer)
      .createPayment(payee.address, paymentAmount, a1, "one", RELEASE_CONDITION.Manual);
    const id2 = Number(
      await paymentProcessor
        .connect(payer)
        .createPayment.staticCall(
          payee.address, paymentAmount, a2, "two", RELEASE_CONDITION.Manual
        )
    );
    await paymentProcessor
      .connect(payer)
      .createPayment(payee.address, paymentAmount, a2, "two", RELEASE_CONDITION.Manual);

    expect(await paymentProcessor.getAgreementPayment(a1)).to.equal(id1);
    expect(await paymentProcessor.getAgreementPayment(a2)).to.equal(id2);
    // bytes32(0) agreementIds stay unmapped.
    expect(await paymentProcessor.getAgreementPayment(ethers.ZeroHash)).to.equal(0);
  });
});
