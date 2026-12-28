import assert from "node:assert/strict";
import { test } from "node:test";
import { humanizeError } from "../src/errors.ts";

test("the three kinds of refusal read differently", () => {
  const challenge = humanizeError(
    "cloudflare_challenge: Cloudflare asks this network to prove it is a person",
  );
  const blocked = humanizeError(
    "cloudflare_blocked: Cloudflare blocks the current network from Iwara",
  );
  const forbidden = humanizeError("iwara_forbidden: Iwara refused access; log in");
  assert.match(challenge, /真人驗證.*節點.*Token/);
  assert.match(blocked, /封鎖.*節點.*Token/);
  assert.match(forbidden, /不允許/);
  for (const text of [challenge, blocked]) assert.doesNotMatch(text, /權限|繞過/);
});

test("a core message starting with its code reads the same with and without the code", () => {
  const message = "iwara_login_expired: Iwara ended this login; log in again";
  assert.match(humanizeError(message), /重新登入/);
  assert.equal(humanizeError(message, "iwara_login_expired"), humanizeError(message));
  assert.match(humanizeError("iwara_unreachable: HTTP 503; the login is kept"), /不受影響/);
});

test("a failed connection reads the same for downloads and lists", () => {
  const message = "iwara_unreachable: could not reach Iwara (DNSError)";
  for (const code of [null, "iwara_unreachable"]) {
    const text = humanizeError(message, code);
    assert.match(text, /連不上.*網路或代理/);
    assert.doesNotMatch(text, /DNSError|curl|[（(]/);
  }
  assert.match(humanizeError("iwara_rate_limited: HTTP 429"), /限制了請求次數/);
});

test("other messages are mapped as before", () => {
  assert.equal(humanizeError("request timed out"), "連線逾時，請檢查網路後重試");
  assert.equal(humanizeError("some_other_code: text"), "some_other_code: text");
});

test("every reason a subscription sync stops for is shown in Chinese", () => {
  for (const code of [
    "iwara_login_expired",
    "iwara_login_changed",
    "iwara_busy",
    "iwara_unreachable",
    "iwara_rate_limited",
    "iwara_login_refused",
    "cloudflare_challenge",
    "cloudflare_blocked",
  ]) {
    assert.match(humanizeError(`${code}: some English text`), /^[^a-z]*(Iwara|Cloudflare)?[^a-z]*(Token[^a-z]*)?$/);
  }
});
