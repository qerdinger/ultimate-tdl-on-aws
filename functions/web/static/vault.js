"use strict";

// End-to-end encryption, done entirely in the browser with WebCrypto.
//
// - Each user has a random AES-256-GCM data key that encrypts their todos.
// - The data key is stored on the server only "wrapped": encrypted with a key
//   derived from the user's encryption passphrase (PBKDF2-SHA256).
// - The passphrase, the derived key and the data key never leave the browser,
//   so the server (and AWS) only ever see ciphertext.
// - Each todo's ciphertext is bound to its user id and todo id (AES-GCM
//   additional data), so it can't be moved to another todo or user undetected.
const Vault = (() => {
  const PBKDF2_ITERATIONS = 600_000; // OWASP recommendation for PBKDF2-SHA256
  const FORMAT = "v1.";
  const encoder = new TextEncoder();
  const decoder = new TextDecoder();

  class WrongPassphrase extends Error {
    constructor() {
      super("Wrong passphrase.");
    }
  }

  const toBase64 = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes)));
  const fromBase64 = (text) => Uint8Array.from(atob(text), (c) => c.charCodeAt(0));
  const randomBytes = (n) => crypto.getRandomValues(new Uint8Array(n));

  async function deriveWrappingKey(passphrase, salt, iterations) {
    const material = await crypto.subtle.importKey("raw", encoder.encode(passphrase), "PBKDF2", false, ["deriveKey"]);
    return crypto.subtle.deriveKey(
      { name: "PBKDF2", hash: "SHA-256", salt, iterations },
      material,
      { name: "AES-GCM", length: 256 },
      false,
      ["wrapKey", "unwrapKey"],
    );
  }

  // New data key for a new user. Returns the key to use now, and the record
  // (wrapped key + derivation parameters) to store on the server.
  async function create(passphrase, iterations = PBKDF2_ITERATIONS) {
    const dataKey = await crypto.subtle.generateKey({ name: "AES-GCM", length: 256 }, true, ["encrypt", "decrypt"]);
    const salt = randomBytes(16);
    const iv = randomBytes(12);
    const wrappingKey = await deriveWrappingKey(passphrase, salt, iterations);
    const wrapped = await crypto.subtle.wrapKey("raw", dataKey, wrappingKey, { name: "AES-GCM", iv });
    // Keep only a non-extractable copy in memory: page scripts can use it but not read it out
    const raw = await crypto.subtle.exportKey("raw", dataKey);
    const key = await crypto.subtle.importKey("raw", raw, { name: "AES-GCM" }, false, ["encrypt", "decrypt"]);
    return {
      key,
      record: { salt: toBase64(salt), iv: toBase64(iv), wrappedKey: toBase64(wrapped), iterations },
    };
  }

  // Recover the data key from the server's record. Throws WrongPassphrase.
  async function unlock(passphrase, record) {
    const wrappingKey = await deriveWrappingKey(passphrase, fromBase64(record.salt), record.iterations);
    try {
      return await crypto.subtle.unwrapKey(
        "raw",
        fromBase64(record.wrappedKey),
        wrappingKey,
        { name: "AES-GCM", iv: fromBase64(record.iv) },
        { name: "AES-GCM" },
        false,
        ["encrypt", "decrypt"],
      );
    } catch {
      throw new WrongPassphrase(); // AES-GCM authentication failed
    }
  }

  const additionalData = (userId, todoId) => encoder.encode(`${userId}:${todoId}`);

  // Encrypt a todo's contents ({title, done}) into the opaque string the API stores.
  async function encryptTodo(key, userId, todoId, contents) {
    const iv = randomBytes(12);
    const ciphertext = await crypto.subtle.encrypt(
      { name: "AES-GCM", iv, additionalData: additionalData(userId, todoId) },
      key,
      encoder.encode(JSON.stringify(contents)),
    );
    const out = new Uint8Array(iv.length + ciphertext.byteLength);
    out.set(iv);
    out.set(new Uint8Array(ciphertext), iv.length);
    return FORMAT + toBase64(out);
  }

  // Inverse of encryptTodo. Throws if the data was tampered with, moved, or made with another key.
  async function decryptTodo(key, userId, todoId, data) {
    if (!data.startsWith(FORMAT)) throw new Error("Unknown encryption format");
    const bytes = fromBase64(data.slice(FORMAT.length));
    const plaintext = await crypto.subtle.decrypt(
      { name: "AES-GCM", iv: bytes.slice(0, 12), additionalData: additionalData(userId, todoId) },
      key,
      bytes.slice(12),
    );
    return JSON.parse(decoder.decode(plaintext));
  }

  return { create, unlock, encryptTodo, decryptTodo, WrongPassphrase };
})();
