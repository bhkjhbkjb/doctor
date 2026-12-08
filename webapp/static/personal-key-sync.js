(function () {
  "use strict";

  const DB_NAME = "xinyu-local-v1";
  const STORE_NAME = "private-data";
  const VERSION = 1;
  const ITERATIONS = 310000;
  const KDF = "PBKDF2-SHA256";
  const CIPHER = "AES-256-GCM";
  const encoder = new TextEncoder();
  const decoder = new TextDecoder("utf-8", { fatal: true });

  function requireCrypto() {
    if (!window.crypto || !window.crypto.subtle) {
      throw new Error("当前浏览器无法进行安全加密，请使用最新版浏览器并通过 HTTPS 访问。");
    }
  }

  function storageKey(accountId) {
    if (accountId === undefined || accountId === null) throw new Error("账号信息尚未加载。");
    return `deepseek-key:${accountId}`;
  }

  function aad(accountId) {
    return encoder.encode(`xinyu-personal-key:v1:${accountId}`);
  }

  function bytesToBase64(bytes) {
    let binary = "";
    for (let i = 0; i < bytes.length; i += 1) binary += String.fromCharCode(bytes[i]);
    return btoa(binary);
  }

  function base64ToBytes(value) {
    try {
      const binary = atob(String(value || ""));
      const bytes = new Uint8Array(binary.length);
      for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
      return bytes;
    } catch (error) {
      throw new Error("云端保存的个人 Key 加密数据已损坏。");
    }
  }

  async function deriveKey(password, salt) {
    requireCrypto();
    if (!password) throw new Error("请输入当前账号密码。");
    const material = await crypto.subtle.importKey(
      "raw",
      encoder.encode(password),
      "PBKDF2",
      false,
      ["deriveKey"],
    );
    return crypto.subtle.deriveKey(
      { name: "PBKDF2", salt, iterations: ITERATIONS, hash: "SHA-256" },
      material,
      { name: "AES-GCM", length: 256 },
      false,
      ["encrypt", "decrypt"],
    );
  }

  async function encrypt(apiKey, password, accountId) {
    requireCrypto();
    const plain = String(apiKey || "").trim();
    if (plain.length < 16 || plain.length > 512 || /\s/.test(plain)) {
      throw new Error("API Key 格式不正确。");
    }
    const salt = crypto.getRandomValues(new Uint8Array(16));
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const key = await deriveKey(password, salt);
    const ciphertext = new Uint8Array(await crypto.subtle.encrypt(
      { name: "AES-GCM", iv, additionalData: aad(accountId), tagLength: 128 },
      key,
      encoder.encode(plain),
    ));
    return {
      version: VERSION,
      kdf: KDF,
      iterations: ITERATIONS,
      cipher: CIPHER,
      salt: bytesToBase64(salt),
      iv: bytesToBase64(iv),
      ciphertext: bytesToBase64(ciphertext),
    };
  }

  async function decrypt(envelope, password, accountId) {
    requireCrypto();
    if (!envelope || Number(envelope.version) !== VERSION
        || envelope.kdf !== KDF || envelope.cipher !== CIPHER
        || Number(envelope.iterations) !== ITERATIONS) {
      throw new Error("云端个人 Key 的加密版本不受支持。");
    }
    const salt = base64ToBytes(envelope.salt);
    const iv = base64ToBytes(envelope.iv);
    const ciphertext = base64ToBytes(envelope.ciphertext);
    if (salt.length !== 16 || iv.length !== 12 || ciphertext.length < 17) {
      throw new Error("云端保存的个人 Key 加密数据已损坏。");
    }
    const key = await deriveKey(password, salt);
    try {
      const plain = await crypto.subtle.decrypt(
        { name: "AES-GCM", iv, additionalData: aad(accountId), tagLength: 128 },
        key,
        ciphertext,
      );
      const apiKey = decoder.decode(plain).trim();
      if (apiKey.length < 16 || apiKey.length > 512 || /\s/.test(apiKey)) {
        throw new Error("解密后的 API Key 格式无效。");
      }
      return apiKey;
    } catch (error) {
      throw new Error("无法解锁个人 Key，请确认输入的是当前账号密码。");
    }
  }

  function openDb() {
    return new Promise((resolve, reject) => {
      if (!window.indexedDB) {
        reject(new Error("当前浏览器不支持本机安全存储。"));
        return;
      }
      const request = indexedDB.open(DB_NAME, 1);
      request.onupgradeneeded = () => {
        if (!request.result.objectStoreNames.contains(STORE_NAME)) {
          request.result.createObjectStore(STORE_NAME, { keyPath: "key" });
        }
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error || new Error("无法打开本机安全存储。"));
    });
  }

  async function saveLocal(apiKey, accountId) {
    if (navigator.storage && navigator.storage.persist) {
      try { await navigator.storage.persist(); } catch (error) { /* 不阻塞保存 */ }
    }
    const db = await openDb();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).put({
        key: storageKey(accountId),
        value: apiKey,
        kind: "deepseek-api-key",
        updated_at: Date.now(),
      });
      tx.oncomplete = () => { db.close(); resolve(); };
      tx.onerror = () => { db.close(); reject(tx.error || new Error("个人 Key 本机保存失败。")); };
    });
  }

  async function removeLocal(accountId) {
    const db = await openDb();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).delete(storageKey(accountId));
      tx.oncomplete = () => { db.close(); resolve(); };
      tx.onerror = () => { db.close(); reject(tx.error || new Error("个人 Key 本机删除失败。")); };
    });
  }

  window.XinyuKeySync = Object.freeze({
    encrypt,
    decrypt,
    saveLocal,
    removeLocal,
    storageKey,
  });
}());
