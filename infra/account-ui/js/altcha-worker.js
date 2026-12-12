(function (global) {
  "use strict";

  async function sha256(value) {
    const bytes = new TextEncoder().encode(value);
    const digest = await global.crypto.subtle.digest("SHA-256", bytes);
    return [...new Uint8Array(digest)]
      .map(function (byte) { return byte.toString(16).padStart(2, "0"); })
      .join("");
  }

  global.addEventListener("message", async function (event) {
    const challenge = event.data;
    if (!challenge || typeof challenge !== "object" || !("challenge" in challenge)) {
      event.source.postMessage({ error: "invalid_challenge" });
      return;
    }

    const algorithm = challenge.algorithm || "SHA-256";
    if (algorithm.toUpperCase() !== "SHA-256") {
      event.source.postMessage({ error: "unsupported_algorithm" });
      return;
    }

    const maxNumber = Number(challenge.maxnumber || challenge.max_number || 100000);
    const prefix = challenge.salt + ":" + challenge.challenge + ":";
    let number = 0;
    let hash = "";

    while (number <= maxNumber) {
      hash = await sha256(prefix + number);
      if (hash.startsWith("000000")) {
        break;
      }
      number += 1;
    }

    if (number > maxNumber) {
      event.source.postMessage({ error: "solution_not_found" });
      return;
    }

    const payload = {
      algorithm,
      challenge: challenge.challenge,
      number,
      salt: challenge.salt,
      signature: challenge.signature
    };
    event.source.postMessage({
      payload,
      fields: {
        algorithm: algorithm,
        challenge: challenge.challenge,
        number: String(number),
        salt: challenge.salt,
        signature: challenge.signature
      }
    });
  });
}(self));
