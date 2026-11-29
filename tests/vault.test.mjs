// Tests for the browser's end-to-end encryption (functions/web/static/vault.js),
// run with Node's built-in WebCrypto. Run: node --test tests/
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

// Load vault.js the way the browser does: a classic script defining a global `Vault`
const source = readFileSync(new URL("../functions/web/static/vault.js", import.meta.url), "utf8");
const context = vm.createContext({ crypto, TextEncoder, TextDecoder, btoa, atob, Uint8Array });
vm.runInContext(source, context);
const Vault = vm.runInContext("Vault", context);

// Fewer PBKDF2 iterations than production, to keep the tests fast
const ITERATIONS = 100_000;
const USER = "user-sub-1";
const TODO = "0b9f2c1e-1111-4a2b-8c3d-123456789abc";

test("create then unlock recovers a key that decrypts the same data", async () => {
  const { key, record } = await Vault.create("correct horse battery", ITERATIONS);
  const data = await Vault.encryptTodo(key, USER, TODO, { title: "buy milk", done: false });

  const unlocked = await Vault.unlock("correct horse battery", record);
  // Spread: the object comes from the vm context, whose Object prototype differs from ours
  assert.deepEqual({ ...(await Vault.decryptTodo(unlocked, USER, TODO, data)) }, { title: "buy milk", done: false });
});

test("the record sent to the server contains no key material in the clear", async () => {
  const { key, record } = await Vault.create("correct horse battery", ITERATIONS);
  assert.deepEqual(Object.keys(record).sort(), ["iterations", "iv", "salt", "wrappedKey"]);
  assert.equal(record.iterations, ITERATIONS);
  // 32-byte key + 16-byte GCM tag
  assert.equal(Buffer.from(record.wrappedKey, "base64").length, 48);
  // The in-memory key can't be exported
  assert.equal(key.extractable, false);
  await assert.rejects(crypto.subtle.exportKey("raw", key));
});

test("a wrong passphrase is rejected", async () => {
  const { record } = await Vault.create("correct horse battery", ITERATIONS);
  await assert.rejects(Vault.unlock("wrong horse battery", record), Vault.WrongPassphrase);
});

test("the server only sees an opaque v1 blob, different every time", async () => {
  const { key } = await Vault.create("correct horse battery", ITERATIONS);
  const a = await Vault.encryptTodo(key, USER, TODO, { title: "secret plan", done: false });
  const b = await Vault.encryptTodo(key, USER, TODO, { title: "secret plan", done: false });
  assert.match(a, /^v1\.[A-Za-z0-9+/]+={0,2}$/);
  assert.notEqual(a, b); // fresh IV each time
  assert.ok(!Buffer.from(a.slice(3), "base64").toString("latin1").includes("secret"));
});

test("ciphertext is bound to its todo and its user", async () => {
  const { key } = await Vault.create("correct horse battery", ITERATIONS);
  const data = await Vault.encryptTodo(key, USER, TODO, { title: "x", done: true });
  const otherTodo = "0b9f2c1e-2222-4a2b-8c3d-123456789abc";
  await assert.rejects(Vault.decryptTodo(key, USER, otherTodo, data));
  await assert.rejects(Vault.decryptTodo(key, "user-sub-2", TODO, data));
});

test("tampering is detected", async () => {
  const { key } = await Vault.create("correct horse battery", ITERATIONS);
  const data = await Vault.encryptTodo(key, USER, TODO, { title: "x", done: false });
  const bytes = Buffer.from(data.slice(3), "base64");
  bytes[bytes.length - 1] ^= 1;
  await assert.rejects(Vault.decryptTodo(key, USER, TODO, "v1." + bytes.toString("base64")));
});

test("another user's key can't decrypt", async () => {
  const alice = await Vault.create("alice passphrase", ITERATIONS);
  const bob = await Vault.create("bob passphrase!!", ITERATIONS);
  const data = await Vault.encryptTodo(alice.key, USER, TODO, { title: "x", done: false });
  await assert.rejects(Vault.decryptTodo(bob.key, USER, TODO, data));
});

test("a 200-character title fits the server's size limit", async () => {
  const { key } = await Vault.create("correct horse battery", ITERATIONS);
  // Worst case: 200 four-byte characters
  const data = await Vault.encryptTodo(key, USER, TODO, { title: "😀".repeat(200), done: false });
  assert.ok(data.length <= 2048, `ciphertext is ${data.length} characters`);
});
