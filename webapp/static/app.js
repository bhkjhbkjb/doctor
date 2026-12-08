"use strict";

const $ = (s) => document.querySelector(s);
const $$ = (s) => document.querySelectorAll(s);
const esc = (s) => String(s || "").replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
const escAttr = (s) => esc(s).replace(/"/g, "&quot;").replace(/'/g, "&#39;");

function newMessageId() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") return window.crypto.randomUUID();
  return `msg-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

// 先转义模型文本，再解释少量常用 Markdown。这样既不会显示 ** / ###，
// 也不会允许模型输出任意 HTML 或脚本。
function renderInlineMarkdown(text) {
  let source = String(text || "");
  const tokens = [];
  const keep = (item) => {
    const index = tokens.push(item) - 1;
    return `\uE000${index}\uE001`;
  };
  source = source.replace(/`([^`\n]+)`/g, (_, code) => keep({ type: "code", code }));
  source = source.replace(
    /\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g,
    (_, label, href) => keep({ type: "link", label, href }),
  );

  let safe = esc(source);
  safe = safe.replace(/\*\*([^*\n]+?)\*\*/g, "<strong>$1</strong>");
  safe = safe.replace(/__([^_\n]+?)__/g, "<strong>$1</strong>");
  safe = safe.replace(/~~([^~\n]+?)~~/g, "<del>$1</del>");
  safe = safe.replace(/(^|[^*])\*([^*\n]+?)\*(?!\*)/g, "$1<em>$2</em>");
  // 流式输出可能暂时只有半个 Markdown 标记，宁可隐藏标记也不让界面闪出符号。
  safe = safe.replace(/\*\*|__|`/g, "");

  return safe.replace(/\uE000(\d+)\uE001/g, (_, rawIndex) => {
    const item = tokens[Number(rawIndex)];
    if (!item) return "";
    if (item.type === "code") return `<code>${esc(item.code)}</code>`;
    return `<a href="${escAttr(item.href)}" target="_blank" rel="noopener noreferrer">${esc(item.label)}</a>`;
  });
}

function renderMessageMarkdown(text) {
  const lines = String(text || "").replace(/\r\n?/g, "\n").split("\n");
  const html = [];
  let listType = "";
  let inCode = false;
  let codeLines = [];

  const closeList = () => {
    if (!listType) return;
    html.push(`</${listType}>`);
    listType = "";
  };
  const openList = (type) => {
    if (listType === type) return;
    closeList();
    listType = type;
    html.push(`<${type}>`);
  };
  const closeCode = () => {
    html.push(`<pre><code>${esc(codeLines.join("\n"))}</code></pre>`);
    codeLines = [];
    inCode = false;
  };

  for (const line of lines) {
    if (/^\s*```/.test(line)) {
      closeList();
      if (inCode) closeCode();
      else inCode = true;
      continue;
    }
    if (inCode) {
      codeLines.push(line);
      continue;
    }

    const trimmed = line.trim();
    if (!trimmed) {
      closeList();
      continue;
    }
    if (/^\s*([-*_])(?:\s*\1){2,}\s*$/.test(line)) {
      closeList();
      html.push("<hr>");
      continue;
    }

    const heading = line.match(/^\s{0,3}(#{1,6})\s*(.+)$/);
    if (heading) {
      closeList();
      const level = heading[1].length <= 2 ? "h3" : "h4";
      html.push(`<${level}>${renderInlineMarkdown(heading[2])}</${level}>`);
      continue;
    }

    const unordered = line.match(/^\s*[-*+]\s+(.+)$/);
    if (unordered) {
      openList("ul");
      html.push(`<li>${renderInlineMarkdown(unordered[1])}</li>`);
      continue;
    }
    const ordered = line.match(/^\s*\d+[.)]\s+(.+)$/);
    if (ordered) {
      openList("ol");
      html.push(`<li>${renderInlineMarkdown(ordered[1])}</li>`);
      continue;
    }

    const quote = line.match(/^\s*>\s?(.*)$/);
    if (quote) {
      closeList();
      html.push(`<blockquote>${renderInlineMarkdown(quote[1])}</blockquote>`);
      continue;
    }

    closeList();
    html.push(`<p>${renderInlineMarkdown(trimmed)}</p>`);
  }
  closeList();
  if (inCode) closeCode();
  return html.join("");
}

function renderPlainText(text) {
  return esc(text).replace(/\r\n?|\n/g, "<br>");
}

let chat = [];
let chatStorageKey = "";
let accountReady = Promise.resolve();
let currentAccount = null;
let personalDeepSeekKey = "";
let personalKeySyncState = { configured: false, envelope: null, updated_at: "" };
let selectedChatModel = "deepseek-v4-flash";
let kb = null;
let topicFilter = null;
let knowledgeQuery = "";
let unifiedKnowledgeQuery = "";
let knowledgeSearchType = "all";
let networkTypeFilter = "all";
let networkFocusId = null;
const LOCAL_DATA_DB = "xinyu-local-v1";
const LOCAL_DATA_STORE = "private-data";
const PERSONAL_API_KEY_HEADER = "X-DeepSeek-Api-Key";
const PERSONAL_MODEL_HEADER = "X-DeepSeek-Model";
const ALLOWED_CHAT_MODELS = new Set(["deepseek-v4-flash", "deepseek-v4-pro"]);

function openLocalDataDb() {
  return new Promise((resolve, reject) => {
    if (!window.indexedDB) {
      reject(new Error("当前浏览器不支持本机数据存储"));
      return;
    }
    const request = indexedDB.open(LOCAL_DATA_DB, 1);
    request.onupgradeneeded = () => {
      if (!request.result.objectStoreNames.contains(LOCAL_DATA_STORE)) {
        request.result.createObjectStore(LOCAL_DATA_STORE, { keyPath: "key" });
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error || new Error("无法打开本机数据存储"));
  });
}

async function localDataPut(key, value, kind) {
  const db = await openLocalDataDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(LOCAL_DATA_STORE, "readwrite");
    tx.objectStore(LOCAL_DATA_STORE).put({ key, value, kind, updated_at: Date.now() });
    tx.oncomplete = () => { db.close(); resolve(); };
    tx.onerror = () => { db.close(); reject(tx.error || new Error("本机写入失败")); };
  });
}

async function localDataGet(key) {
  const db = await openLocalDataDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(LOCAL_DATA_STORE, "readonly");
    const request = tx.objectStore(LOCAL_DATA_STORE).get(key);
    request.onsuccess = () => resolve(request.result ? request.result.value : null);
    request.onerror = () => reject(request.error || new Error("本机读取失败"));
    tx.oncomplete = () => db.close();
  });
}

async function localDataDelete(key) {
  if (!key) return;
  const db = await openLocalDataDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(LOCAL_DATA_STORE, "readwrite");
    tx.objectStore(LOCAL_DATA_STORE).delete(key);
    tx.oncomplete = () => { db.close(); resolve(); };
    tx.onerror = () => { db.close(); reject(tx.error || new Error("本机删除失败")); };
  });
}

async function localDataDeleteAccount(accountId) {
  const prefixes = [`memory:${accountId}:`, `chat:${accountId}:`, `deepseek-key:${accountId}`];
  const db = await openLocalDataDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(LOCAL_DATA_STORE, "readwrite");
    const store = tx.objectStore(LOCAL_DATA_STORE);
    const request = store.openCursor();
    request.onsuccess = () => {
      const cursor = request.result;
      if (!cursor) return;
      if (prefixes.some((prefix) => String(cursor.key).startsWith(prefix))) cursor.delete();
      cursor.continue();
    };
    tx.oncomplete = () => { db.close(); resolve(); };
    tx.onerror = () => { db.close(); reject(tx.error || new Error("本机清理失败")); };
  });
}

function personalDeepSeekStorageKey(accountId) {
  if (accountId === undefined || accountId === null) throw new Error("账号信息尚未加载");
  return `deepseek-key:${accountId}`;
}

function chatModelStorageKey(accountId) {
  return `xinyu-chat-model:${accountId}`;
}

function loadChatModelChoice(accountId) {
  const stored = localStorage.getItem(chatModelStorageKey(accountId));
  selectedChatModel = ALLOWED_CHAT_MODELS.has(stored) ? stored : "deepseek-v4-flash";
  renderChatModelChoice();
}

function renderChatModelChoice() {
  $$('[data-chat-model]').forEach((button) => {
    const active = button.dataset.chatModel === selectedChatModel;
    button.classList.toggle("active", active);
    button.setAttribute("aria-checked", active ? "true" : "false");
  });
  const hint = $("#chat-model-hint");
  if (hint) hint.textContent = selectedChatModel === "deepseek-v4-pro"
    ? "Pro 更适合复杂分析，响应时间和 API 消耗通常更高"
    : "Flash 适合日常交流；复杂分析可切到 Pro";
}

async function loadPersonalDeepSeekKey() {
  personalDeepSeekKey = "";
  if (!currentAccount) return;
  try {
    const stored = await localDataGet(personalDeepSeekStorageKey(currentAccount.id));
    if (typeof stored === "string") personalDeepSeekKey = stored.trim();
  } catch (error) {
    personalDeepSeekKey = "";
  }
  renderPersonalKeyPanel();
  renderPersonalKeyGate();
}

async function refreshPersonalKeySyncState() {
  try {
    const response = await fetch("/api/personal-key/sync", { cache: "no-store" });
    const data = await response.json();
    if (!response.ok || data.error) throw new Error(data.error || "读取失败");
    personalKeySyncState = {
      configured: !!data.configured,
      envelope: data.envelope || null,
      updated_at: data.updated_at || "",
    };
  } catch (error) {
    personalKeySyncState = { configured: false, envelope: null, updated_at: "", unavailable: true };
  }
  renderPersonalKeyPanel();
  renderPersonalKeyGate();
  return personalKeySyncState;
}

function aiRequestHeaders(baseHeaders, keyOverride) {
  const headers = { ...(baseHeaders || {}) };
  const key = keyOverride === undefined ? personalDeepSeekKey : String(keyOverride || "").trim();
  if (key) headers[PERSONAL_API_KEY_HEADER] = key;
  headers[PERSONAL_MODEL_HEADER] = selectedChatModel;
  return headers;
}

async function localDataListAccount(accountId) {
  const prefixes = [`memory:${accountId}:`, `chat:${accountId}:`];
  const db = await openLocalDataDb();
  return new Promise((resolve, reject) => {
    const records = [];
    const tx = db.transaction(LOCAL_DATA_STORE, "readonly");
    const request = tx.objectStore(LOCAL_DATA_STORE).openCursor();
    request.onsuccess = () => {
      const cursor = request.result;
      if (!cursor) return;
      if (prefixes.some((prefix) => String(cursor.key).startsWith(prefix))) {
        records.push(cursor.value);
      }
      cursor.continue();
    };
    tx.oncomplete = () => { db.close(); resolve(records); };
    tx.onerror = () => { db.close(); reject(tx.error || new Error("本机数据读取失败")); };
  });
}

async function requestPersistentLocalStorage() {
  if (navigator.storage && navigator.storage.persist) {
    try { return await navigator.storage.persist(); } catch (error) { return false; }
  }
  return false;
}

function localPrivateKey(kind) {
  const id = currentAccount && currentAccount.id;
  if (id === undefined || id === null) throw new Error("账号信息尚未加载");
  const random = window.crypto && crypto.randomUUID
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${kind}:${id}:${random}`;
}

function formatStorageBytes(value) {
  const bytes = Math.max(0, Number(value) || 0);
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}

// ---------- 通用 UI ----------
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove("show"), 3200);
}
function overlay(text) {
  $("#overlay-text").textContent = text || "";
  $("#overlay").classList.toggle("hidden", !text);
}

// ---------- 手机侧栏抽屉 ----------
function closeNav() { document.body.classList.remove("nav-open"); }
function openNav() { document.body.classList.add("nav-open"); }
(function () {
  const menu = $("#btn-menu");
  const backdrop = $("#sidebar-backdrop");
  if (menu) menu.onclick = () => document.body.classList.toggle("nav-open");
  if (backdrop) backdrop.onclick = closeNav;
})();

// ---------- 导航 ----------
$$("#nav button").forEach((b) => {
  b.onclick = () => {
    $$("#nav button").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    const view = b.dataset.view;
    $$(".view").forEach((v) => v.classList.remove("active"));
    const target = $("#view-" + view);
    if (!target) return;
    target.classList.add("active");
    $("#main").scrollTop = 0;
    if (view === "memories") loadMemories();
    else if (view === "relation") loadChatlogs();
    else if (view === "conversation-memory") loadConversationMemory();
    else if (view === "settings") loadConfigIntoForm();
    else if (view !== "chat") loadKnowledge();
    closeNav(); // 手机上点完菜单自动收起抽屉
  };
});
$("[data-jump-view]")?.addEventListener("click", (event) => {
  const view = event.currentTarget.dataset.jumpView;
  const button = [...$$("#nav button")].find((item) => item.dataset.view === view);
  if (button) button.click();
});

// ---------- 账号 / 额度 ----------
async function loadAccount() {
  try {
    const r = await fetch("/api/me");
    if (r.status === 401) { location.href = "/login"; return; }
    const d = await r.json();
    currentAccount = d;
    loadChatModelChoice(d.id);
    await loadPersonalDeepSeekKey();
    await refreshPersonalKeySyncState();
    loadChatForAccount(d);
    if (d.email) $("#account-email").textContent = d.email;
    renderUsage(d.usage);
    renderAccountStorage(d.storage);
    renderLocalDataStatus(d.local_data);
     window.IS_OWNER = !!d.is_owner;
     applyOwnerUI();
     const rt = $("#cfg-retrieval-enabled");
     if (rt && d.retrieval_enabled !== undefined) rt.checked = !!d.retrieval_enabled;
     const syncNotice = sessionStorage.getItem("xinyu-personal-key-sync-notice");
     if (syncNotice) {
       sessionStorage.removeItem("xinyu-personal-key-sync-notice");
       if (syncNotice === "restored") toast("个人 Key 已从账号安全恢复到这台设备。");
       if (syncNotice === "unlock-failed") toast("已登录，但个人 Key 未能解锁；请在设置中输入当前密码恢复。");
     }
   } catch (e) { /* server not up */ }
 }
// 非站长用户：隐藏 DeepSeek / 飞书等管理设置（这些由站长统一配置）
function applyOwnerUI() {
  const panels = $$("#view-settings .owner-only");
  panels.forEach((p) => { p.style.display = window.IS_OWNER ? "" : "none"; });
  const reflectPush = $("#reflect-push-wrap");
  if (reflectPush) reflectPush.style.display = window.IS_OWNER ? "" : "none";
  let note = $("#settings-note");
  if (!window.IS_OWNER) {
    if (!note) {
      note = document.createElement("div");
      note.id = "settings-note";
      note.className = "panel";
      note.textContent = "使用 AI 功能前需要配置个人 DeepSeek Key；每日额度仍由站点统一管理。";
      const host = $("#view-settings");
      if (host) host.appendChild(note);
    }
    note.style.display = "";
  } else if (note) {
    note.style.display = "none";
  }
}
function renderUsage(u) {
  if (!u) return;
  const keyMode = personalDeepSeekKey ? "个人 Key 已连接" : "等待配置个人 Key";
  $("#account-usage").textContent = `今日 AI 操作 ${u.used}/${u.limit}（还剩 ${u.remaining} 次）· ${keyMode}`;
}
function renderAccountStorage(storage) {
  const host = $("#account-storage-summary");
  if (!host || !storage) return;
  const percent = Math.max(0, Math.min(100, Number(storage.percent) || 0));
  host.innerHTML = `
    <div class="storage-summary-copy">
      <div><strong>已用 ${esc(storage.used)}</strong><span>账号上限 ${esc(storage.limit)}</span></div>
      <b>${percent}%</b>
    </div>
    <div class="storage-meter" aria-label="账户存储已使用 ${percent}%"><i style="width:${percent}%"></i></div>
    <p>这里统计服务器仍保留的数据；本机照片和聊天原文不计入服务器配额。</p>`;
}

async function renderLocalDataStatus(localData) {
  const host = $("#local-data-status");
  const button = $("#btn-localize-data");
  if (!host || !localData) return;
  const photos = localData.photos || {};
  const chats = localData.chatlogs || {};
  const serverCount = (photos.server_count || 0) + (chats.server_count || 0);
  const serverBytes = (photos.server_bytes || 0) + (chats.server_bytes || 0);
  let browserUsage = "等待浏览器授权";
  let persistence = "未确认";
  if (navigator.storage) {
    try {
      const estimate = await navigator.storage.estimate();
      browserUsage = `${formatStorageBytes(estimate.usage)} / ${formatStorageBytes(estimate.quota)}`;
      persistence = navigator.storage.persisted && await navigator.storage.persisted() ? "已持久保存" : "可能被浏览器清理";
    } catch (error) { /* 浏览器不提供容量估算 */ }
  }
  host.innerHTML = `
    <div><span>服务器待迁移</span><strong>${serverCount} 项 · ${formatStorageBytes(serverBytes)}</strong></div>
    <div><span>已采用本机索引</span><strong>${(photos.local_count || 0) + (chats.local_count || 0)} 项</strong></div>
    <div><span>当前站点浏览器空间</span><strong>${esc(browserUsage)}</strong><small>${esc(persistence)}</small></div>`;
  if (button) {
    button.disabled = serverCount === 0;
    button.textContent = serverCount ? `迁移 ${serverCount} 项到本设备` : "服务器大对象已迁移";
  }
}

async function migrateExistingPrivateData() {
  if (!currentAccount) return;
  if (!confirm("迁移后，照片和聊天原文只保留在这台设备的当前浏览器中；换设备或清除站点数据将无法看到原文。卡片和分析结果仍会同步。继续吗？")) return;
  await requestPersistentLocalStorage();
  const button = $("#btn-localize-data");
  if (button) button.disabled = true;
  overlay("正在把服务器大文件安全迁移到本设备…");
  let migrated = 0;
  const failures = [];
  try {
    const memoriesResponse = await fetch("/api/memories");
    const memoriesData = await memoriesResponse.json();
    for (const entry of (memoriesData.entries || [])) {
      const urls = entry.photo_urls || [];
      if (!urls.length) continue;
      const keys = [];
      try {
        for (const url of urls) {
          const response = await fetch(url, { cache: "no-store" });
          if (!response.ok) throw new Error("服务器照片读取失败");
          const key = localPrivateKey("memory");
          await localDataPut(key, await response.blob(), "memory-photo");
          keys.push(key);
        }
        const response = await fetch("/api/memories/localize", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id: entry.id, local_photo_keys: keys }),
        });
        const result = await response.json();
        if (!response.ok || !result.ok || result.error) throw new Error(result.error || "照片迁移确认失败");
        migrated += result.localized || 0;
      } catch (error) {
        failures.push(`${entry.title || entry.date || "一条回忆"}：${error.message}`);
      }
    }

    const chatsResponse = await fetch("/api/chatlogs");
    const chatsData = await chatsResponse.json();
    for (const session of (chatsData.sessions || [])) {
      if (session.storage_mode === "local") continue;
      try {
        const rawResponse = await fetch(`/api/chatlog/raw?id=${encodeURIComponent(session.id)}`, { cache: "no-store" });
        const raw = await rawResponse.json();
        if (!rawResponse.ok || raw.error) throw new Error(raw.error || "聊天原文读取失败");
        const key = localPrivateKey("chat");
        await localDataPut(key, raw.text, "chat-text");
        const response = await fetch("/api/chatlog/localize", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id: session.id, local_storage_key: key }),
        });
        const result = await response.json();
        if (!response.ok || !result.ok || result.error) throw new Error(result.error || "聊天迁移确认失败");
        if (result.localized) migrated += 1;
      } catch (error) {
        failures.push(`${session.name || "一段对话"}：${error.message}`);
      }
    }
    currentAccount = await (await fetch("/api/me")).json();
    renderAccountStorage(currentAccount.storage);
    await renderLocalDataStatus(currentAccount.local_data);
    await loadMemories();
    await loadChatlogs();
    toast(failures.length
      ? `已迁移 ${migrated} 项，${failures.length} 项未迁移且服务器副本仍保留。`
      : `已安全迁移 ${migrated} 项到本设备。`);
  } catch (error) {
    toast("迁移未完成：" + error.message);
  } finally {
    overlay(null);
    if (button) {
      const localData = (currentAccount && currentAccount.local_data) || {};
      const remaining = ((localData.photos || {}).server_count || 0)
        + ((localData.chatlogs || {}).server_count || 0);
      button.disabled = remaining === 0;
    }
  }
}

const localizeDataButton = $("#btn-localize-data");
if (localizeDataButton) localizeDataButton.onclick = migrateExistingPrivateData;

async function exportLocalPrivateData() {
  if (!currentAccount) return;
  overlay("正在整理本机备份…");
  try {
    const records = await localDataListAccount(currentAccount.id);
    if (!records.length) {
      toast("当前浏览器还没有本机照片或聊天原文。");
      return;
    }
    const exported = [];
    for (const record of records) {
      exported.push({
        key: record.key,
        kind: record.kind,
        updated_at: record.updated_at,
        value_type: record.value instanceof Blob ? "blob" : "text",
        value: record.value instanceof Blob ? await blobToDataUrl(record.value) : String(record.value || ""),
      });
    }
    const backup = {
      format: "xinyu-local-backup",
      version: 1,
      account_id: currentAccount.id,
      generated_at: new Date().toISOString(),
      records: exported,
    };
    const url = URL.createObjectURL(new Blob([JSON.stringify(backup)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `xinyu-local-backup-${new Date().toISOString().slice(0, 10)}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(`已导出 ${records.length} 项本机数据。`);
  } catch (error) {
    toast("本机备份失败：" + error.message);
  } finally {
    overlay(null);
  }
}

async function importLocalPrivateData(file) {
  if (!currentAccount || !file) return;
  overlay("正在恢复本机备份…");
  try {
    if (file.size > 256 * 1024 * 1024) throw new Error("本机备份不能超过 256 MB");
    const backup = JSON.parse(await file.text());
    if (backup.format !== "xinyu-local-backup" || backup.version !== 1) {
      throw new Error("不是可识别的心域本机备份");
    }
    if (Number(backup.account_id) !== Number(currentAccount.id)) {
      throw new Error("这份备份不属于当前账号");
    }
    const records = Array.isArray(backup.records) ? backup.records : [];
    await requestPersistentLocalStorage();
    const prepared = [];
    for (const record of records) {
      const key = String(record.key || "");
      if (!key.startsWith(`memory:${currentAccount.id}:`) && !key.startsWith(`chat:${currentAccount.id}:`)) {
        throw new Error("备份中包含无效的账号索引");
      }
      if (!/^(memory|chat):[0-9]+:[a-f0-9-]{16,64}$/.test(key)) {
        throw new Error("备份中包含无效的本机索引");
      }
      let value = String(record.value || "");
      if (record.value_type === "blob") {
        const response = await fetch(value);
        value = await response.blob();
        if (!MEMORY_PHOTO_TYPES.has(value.type)) throw new Error("备份中包含不支持的照片格式");
        if (value.size > MEMORY_MAX_STORED_BYTES) throw new Error("备份中的单张照片超过 6 MB");
      } else if (new Blob([value]).size > 10 * 1024 * 1024) {
        throw new Error("备份中的单段聊天超过 10 MB");
      }
      prepared.push({ key, value, kind: record.kind || "restored" });
    }
    for (const record of prepared) {
      await localDataPut(record.key, record.value, record.kind);
    }
    await loadMemories();
    await loadChatlogs();
    await renderLocalDataStatus(currentAccount.local_data);
    toast(`已恢复 ${records.length} 项本机数据。`);
  } catch (error) {
    toast("恢复失败：" + error.message);
  } finally {
    overlay(null);
  }
}

$("#btn-export-local-data")?.addEventListener("click", exportLocalPrivateData);
$("#btn-import-local-data")?.addEventListener("click", () => $("#local-data-file").click());
$("#local-data-file")?.addEventListener("change", async (event) => {
  const file = event.target.files[0];
  event.target.value = "";
  await importLocalPrivateData(file);
});
const logoutBtn = $("#btn-logout");
if (logoutBtn) logoutBtn.onclick = async () => {
  await fetch("/api/logout", { method: "POST" });
  location.href = "/login";
};

const deleteAccountButton = $("#btn-delete-account");
if (deleteAccountButton) deleteAccountButton.onclick = async () => {
  const password = $("#delete-account-password").value;
  const confirmation = $("#delete-account-confirmation").value.trim();
  if (!password) {
    toast("请先输入当前密码。");
    return;
  }
  if (confirmation !== "永久删除") {
    toast("请完整输入“永久删除”。");
    return;
  }
  if (!confirm("这会永久删除账号和当前账号的服务端数据，且无法撤销。确定继续吗？")) {
    return;
  }
  deleteAccountButton.disabled = true;
  deleteAccountButton.textContent = "正在删除…";
  try {
    const response = await fetch("/api/account/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password, confirmation }),
    });
    const data = await response.json();
    if (!response.ok || data.error) {
      toast(data.error || "删除失败，请重试。");
      deleteAccountButton.disabled = false;
      deleteAccountButton.textContent = "永久删除账号";
      return;
    }
    if (currentAccount && currentAccount.id !== undefined) {
      localStorage.removeItem(`chat:${currentAccount.id}`);
      try { await localDataDeleteAccount(currentAccount.id); } catch (error) { /* 账号已删除，继续退出 */ }
    }
    location.href = "/login";
  } catch (error) {
    toast("删除失败：" + error);
    deleteAccountButton.disabled = false;
    deleteAccountButton.textContent = "永久删除账号";
  }
};

// ---------- 配置状态 ----------
async function refreshStatus() {
  try {
    const c = await (await fetch("/api/config")).json();
    $("#status-deepseek").textContent = c.deepseek_ready ? `DeepSeek 已连 (${c.model})` : "DeepSeek 未配置";
    $("#status-deepseek").classList.toggle("ok", c.deepseek_ready);
    $("#status-feishu").textContent = c.feishu_ready ? "飞书 已连" : "飞书 未配置";
    $("#status-feishu").classList.toggle("ok", c.feishu_ready);
    return c;
  } catch (e) { /* server not up */ }
}
async function loadConfigIntoForm() {
  await accountReady;
  const c = await (await fetch("/api/config")).json();
  $("#cfg-ds-model").value = c.model || "deepseek-v4-flash";
  $("#cfg-ds-url").value = c.base_url || "https://api.deepseek.com";
  renderPersonalKeyPanel();
  if (window.IS_OWNER) {
    loadProductMetrics();
    loadAccountLimits();
  }
}

function renderPersonalKeyPanel() {
  const status = $("#personal-key-status");
  const input = $("#personal-ds-key");
  const deleteButton = $("#btn-delete-personal-key");
  const restoreButton = $("#btn-restore-personal-key");
  if (!status || !input || !deleteButton || !restoreButton) return;
  const active = !!personalDeepSeekKey;
  const synced = !!personalKeySyncState.configured;
  if (active && synced) status.textContent = "已加密同步 · 本设备已启用";
  else if (active) status.textContent = "本设备已启用 · 尚未同步";
  else if (synced) status.textContent = "账号已有 Key · 本设备待恢复";
  else status.textContent = "需要配置个人 Key";
  status.classList.toggle("ok", active);
  status.classList.toggle("waiting", synced && !active);
  input.value = "";
  input.placeholder = active ? "已保存；粘贴新 Key 可替换" : "粘贴 DeepSeek API Key";
  restoreButton.disabled = !synced || active;
  deleteButton.disabled = !active && !synced;
}

function setOnboardingKeyMessage(message, ok = false) {
  const host = $("#onboarding-key-message");
  if (!host) return;
  host.textContent = message || "";
  host.classList.toggle("ok", !!ok);
}

function renderPersonalKeyGate() {
  const modal = $("#personal-key-onboarding-modal");
  if (!modal) return;
  const required = !!currentAccount && !personalDeepSeekKey;
  modal.classList.toggle("hidden", !required);
  document.body.classList.toggle("personal-key-required", required);
  const restoreButton = $("#btn-onboarding-restore-key");
  if (restoreButton) restoreButton.classList.toggle("hidden", !personalKeySyncState.configured);
  if (required && personalKeySyncState.configured) {
    setOnboardingKeyMessage("这个账号已有加密 Key；输入账号密码即可恢复，不必重新复制。", true);
  } else if (!required || !personalKeySyncState.unavailable) {
    setOnboardingKeyMessage("");
  }
}

async function verifyAndSyncPersonalDeepSeekKey(candidate, password) {
  if (!currentAccount) throw new Error("账号信息尚未加载，请刷新页面重试");
  if (!candidate) throw new Error("请先粘贴个人 DeepSeek API Key");
  if (!password) throw new Error("请输入当前心域账号密码");
  if (candidate.length < 16 || /\s/.test(candidate)) {
    throw new Error("API Key 格式不正确，请检查是否复制完整");
  }
  const response = await fetch("/api/personal-key/test", {
    method: "POST",
    headers: aiRequestHeaders({}, candidate),
  });
  const result = await response.json();
  if (!response.ok || !result.ok) throw new Error(result.error || "连接失败");
  if (!window.XinyuKeySync) throw new Error("浏览器加密组件没有加载，请刷新页面重试");
  const envelope = await window.XinyuKeySync.encrypt(candidate, password, currentAccount.id);
  const syncResponse = await fetch("/api/personal-key/sync", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ operation: "save", password, envelope }),
  });
  const syncResult = await syncResponse.json();
  if (!syncResponse.ok || !syncResult.ok) throw new Error(syncResult.error || "同步失败");
  await window.XinyuKeySync.saveLocal(candidate, currentAccount.id);
  personalDeepSeekKey = candidate;
  personalKeySyncState = {
    configured: true,
    envelope,
    updated_at: syncResult.updated_at || "",
  };
  renderPersonalKeyPanel();
  renderPersonalKeyGate();
  renderUsage(currentAccount.usage);
  return result;
}

async function restoreSyncedPersonalDeepSeekKey(password) {
  if (!password) throw new Error("请输入当前心域账号密码");
  const state = await refreshPersonalKeySyncState();
  if (!state.configured || !state.envelope) throw new Error("账号里没有可恢复的个人 Key");
  if (!window.XinyuKeySync) throw new Error("浏览器加密组件没有加载，请刷新页面重试");
  const apiKey = await window.XinyuKeySync.decrypt(state.envelope, password, currentAccount.id);
  await window.XinyuKeySync.saveLocal(apiKey, currentAccount.id);
  personalDeepSeekKey = apiKey;
  renderPersonalKeyPanel();
  renderPersonalKeyGate();
  renderUsage(currentAccount.usage);
}

async function testAndSavePersonalDeepSeekKey() {
  await accountReady;
  if (!currentAccount) return;
  const input = $("#personal-ds-key");
  const passwordInput = $("#personal-key-password");
  const candidate = (input.value.trim() || personalDeepSeekKey);
  if (!candidate) { toast("请先粘贴个人 DeepSeek API Key。"); input.focus(); return; }
  const password = passwordInput.value;
  if (!password) { toast("请输入当前账号密码，用于加密并确认同步。"); passwordInput.focus(); return; }
  const button = $("#btn-test-save-personal-key");
  button.disabled = true;
  button.textContent = "正在测试…";
  try {
    const result = await verifyAndSyncPersonalDeepSeekKey(candidate, password);
    passwordInput.value = "";
    toast(`个人 Key 已加密同步并启用 · ${result.model || "DeepSeek"}`);
  } catch (error) {
    toast(`个人 Key 未保存：${error.message || error}`);
  } finally {
    button.disabled = false;
    button.textContent = "测试并加密同步";
  }
}

async function restorePersonalDeepSeekKey() {
  await accountReady;
  if (!currentAccount) return;
  const passwordInput = $("#personal-key-password");
  const password = passwordInput.value;
  if (!password) { toast("请输入当前账号密码来解锁个人 Key。"); passwordInput.focus(); return; }
  const button = $("#btn-restore-personal-key");
  button.disabled = true;
  button.textContent = "正在解锁…";
  try {
    await restoreSyncedPersonalDeepSeekKey(password);
    passwordInput.value = "";
    toast("个人 Key 已恢复到这台设备。");
  } catch (error) {
    toast("恢复失败：" + (error.message || error));
  } finally {
    button.textContent = "恢复到本设备";
    renderPersonalKeyPanel();
  }
}

async function deletePersonalDeepSeekKey() {
  await accountReady;
  if (!currentAccount || (!personalDeepSeekKey && !personalKeySyncState.configured)) return;
  const passwordInput = $("#personal-key-password");
  const password = passwordInput.value;
  if (!password) { toast("请输入当前账号密码再删除个人 Key。"); passwordInput.focus(); return; }
  if (!confirm("从账号和当前设备删除个人 Key？其他设备已解锁的本机副本不会被远程清除，但下次清理站点数据后将无法恢复。")) return;
  try {
    const response = await fetch("/api/personal-key/sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ operation: "delete", password }),
    });
    const result = await response.json();
    if (!response.ok || !result.ok) throw new Error(result.error || "服务器删除失败");
    await localDataDelete(personalDeepSeekStorageKey(currentAccount.id));
    personalDeepSeekKey = "";
    personalKeySyncState = { configured: false, envelope: null, updated_at: "" };
    passwordInput.value = "";
    renderPersonalKeyPanel();
    renderPersonalKeyGate();
    renderUsage(currentAccount.usage);
    toast("个人 Key 已删除；重新配置前，AI 功能将暂停使用。");
  } catch (error) {
    toast("删除失败：" + error);
  }
}

const retrievalToggle = $("#cfg-retrieval-enabled");
if (retrievalToggle) {
  retrievalToggle.onchange = async () => {
    try {
      const resp = await fetch("/api/retrieval/toggle", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: retrievalToggle.checked }),
      });
      const d = await resp.json();
      if (!resp.ok || !d.ok) throw new Error(d.error || "保存失败");
      toast(retrievalToggle.checked ? "已开启：对话时会引用你的记录。" : "已关闭：对话时不会检索记录。");
    } catch (e) {
      toast("保存失败：" + e);
      retrievalToggle.checked = !retrievalToggle.checked;
    }
  };
}

async function loadAccountLimits() {
  const summary = $("#account-limit-summary");
  const list = $("#account-limit-list");
  if (!summary || !list || !window.IS_OWNER) return;
  list.innerHTML = '<div class="muted-mini">正在读取账号…</div>';
  try {
    const response = await fetch("/api/admin/account-limits", { cache: "no-store" });
    const data = await response.json();
    if (!response.ok || data.error) throw new Error(data.error || "账号读取失败");
    summary.textContent = `${data.accounts.length} 个已注册账号 · 站点默认每天 ${data.default_limit} 次 · 今日 ${data.day}`;
    list.innerHTML = data.accounts.map((account) => `
      <article class="account-limit-row" data-account-id="${account.id}">
        <div class="account-limit-identity">
          <strong>${esc(account.email)}</strong>
          <small>注册于 ${esc(String(account.created_at || "").slice(0, 10))}</small>
        </div>
        <div class="account-limit-usage">
          <span>今日已用</span><b>${account.used}/${account.limit}</b>
        </div>
        <label>每日上限
          <input type="number" min="0" max="1000" step="1" value="${account.limit}" data-account-limit-input>
        </label>
        <button class="btn mist" type="button" data-save-account-limit>保存</button>
        <button class="btn ghost" type="button" data-reset-account-limit ${account.custom ? "" : "disabled"}>恢复默认</button>
      </article>`).join("") || '<div class="muted-mini">还没有注册账号。</div>';
  } catch (error) {
    list.innerHTML = `<div class="muted-mini">${esc(error.message || "账号读取失败")}</div>`;
  }
}

async function saveAccountLimit(row, reset = false) {
  const userId = Number(row?.dataset.accountId);
  const input = row?.querySelector("[data-account-limit-input]");
  if (!userId || !input) return;
  const value = reset ? null : Number(input.value);
  if (!reset && (!Number.isInteger(value) || value < 0 || value > 1000)) {
    toast("每日上限必须是 0 到 1000 的整数。");
    return;
  }
  const response = await fetch("/api/admin/account-limit", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_id: userId, daily_limit: value }),
  });
  const data = await response.json();
  if (!response.ok || data.error) {
    toast(data.error || "额度保存失败。");
    return;
  }
  toast(reset ? "已恢复站点默认额度。" : `已改为每天 ${data.limit} 次。`);
  await loadAccountLimits();
  if (currentAccount && Number(currentAccount.id) === userId) loadAccount();
}

async function loadProductMetrics() {
  const summary = $("#product-metrics-summary");
  const funnel = $("#product-funnel");
  if (!summary || !funnel || !window.IS_OWNER) return;
  try {
    const response = await fetch("/api/product-metrics");
    const data = await response.json();
    if (!response.ok || data.error) {
      summary.innerHTML = `<div class="muted-mini">${esc(data.error || "暂时无法读取使用概况")}</div>`;
      funnel.innerHTML = "";
      return;
    }
    $("#product-metrics-range").textContent = `从 ${data.tracking_since} 开始 · 聚合数量`;
    summary.innerHTML = `
      <div><strong>${data.landing_views || 0}</strong><span>公开页访问次数</span></div>
      <div><strong>${data.account_exports || 0}</strong><span>账户数据导出</span></div>`;
    const storage = data.storage || {};
    const disk = storage.disk || {};
    const storageSummary = $("#server-storage-summary");
    if (storageSummary) {
      storageSummary.innerHTML = `
        <div><span>用户文件合计</span><strong>${esc(storage.users_total || "0 B")}</strong><small>${storage.user_count || 0} 个数据目录</small></div>
        <div><span>单账号上限</span><strong>${esc(storage.per_user_limit || "—")}</strong><small>最大账号当前 ${esc(storage.largest_user || "0 B")}</small></div>
        <div><span>磁盘可用</span><strong>${esc(disk.free || "—")}</strong><small>保护阈值 ${esc(disk.reserve || "—")}</small></div>`;
    }
    funnel.innerHTML = (data.funnel || []).map((stage, index) => `
      <div class="funnel-stage">
        <span class="funnel-index">${index + 1}</span>
        <div><strong>${esc(stage.label)}</strong><small>${index === 0 ? "漏斗起点" : stage.from_previous == null ? "上一步暂无数据" : `上一步转化 ${stage.from_previous}%`}</small></div>
        <b>${stage.count || 0}</b>
      </div>`).join("");
  } catch (error) {
    summary.innerHTML = '<div class="muted-mini">暂时无法读取使用概况</div>';
    funnel.innerHTML = "";
  }
}

// ---------- 可见、可编辑的个人对话记忆 ----------
let conversationMemoryData = null;

function memoryOptions(items, selected) {
  return (items || []).map((item) =>
    `<option value="${escAttr(item.id)}" ${item.id === selected ? "selected" : ""}>${esc(item.label)}</option>`
  ).join("");
}

function memorySourceLabel(item) {
  return item?.source?.label || "来源未记录";
}

function renderConversationMemory() {
  const data = conversationMemoryData;
  if (!data) return;
  const sceneOptions = data.scenes || [];
  const kindOptions = data.fact_kinds || [];
  const reasonLabels = new Map((data.feedback_reasons || []).map((item) => [item.id, item.label]));
  const activeFacts = (data.facts || []).filter((item) => item.status !== "archived");
  const archivedFacts = (data.facts || []).filter((item) => item.status === "archived");
  const activeRules = (data.scene_preferences || []).filter((item) => item.status !== "archived");
  const archivedRules = (data.scene_preferences || []).filter((item) => item.status === "archived");
  const activeExamples = (data.examples || []).filter((item) => item.status !== "archived");
  const pendingCandidates = (data.rule_candidates || []).filter((item) => item.status === "pending");

  $("#cm-fact-kind").innerHTML = memoryOptions(kindOptions, "stable");
  $("#cm-fact-scene").innerHTML = memoryOptions(sceneOptions, "general");
  $("#cm-rule-scene").innerHTML = memoryOptions(sceneOptions, "general");
  $("#conversation-memory-summary").innerHTML = `
    <div><strong>${activeFacts.length}</strong><span>条有效事实</span></div>
    <div><strong>${activeRules.length}</strong><span>条场景规则</span></div>
    <div><strong>${activeExamples.filter((item) => item.verdict === "approved").length}</strong><span>个认可示例</span></div>
    <div><strong>${pendingCandidates.length}</strong><span>条待确认规则</span></div>`;

  $("#conversation-memory-candidates").innerHTML = pendingCandidates.map((candidate) => `
    <article class="cm-candidate" data-cm-candidate-id="${escAttr(candidate.id)}">
      <div><span>从多次反馈中发现 · ${esc((sceneOptions.find((item) => item.id === candidate.scene) || {}).label || candidate.scene)}</span>
        <strong>这不是自动生效的规则，请先检查</strong></div>
      <textarea rows="2" maxlength="500" data-cm-candidate-rule>${esc(candidate.rule)}</textarea>
      <div class="cm-card-actions"><button class="btn primary" type="button" data-cm-candidate-action="accept">采用这条规则</button><button class="btn ghost" type="button" data-cm-candidate-action="dismiss">忽略</button></div>
    </article>`).join("");

  const factMarkup = (item) => `
    <article class="cm-card ${item.status === "archived" ? "archived" : ""}" data-cm-kind="fact" data-cm-id="${escAttr(item.id)}">
      <div class="cm-card-fields">
        <select data-cm-kind-input ${item.status === "archived" ? "disabled" : ""}>${memoryOptions(kindOptions, item.kind)}</select>
        <select data-cm-scene-input ${item.status === "archived" ? "disabled" : ""}>${memoryOptions(sceneOptions, (item.scenes || ["general"])[0])}</select>
        <input data-cm-text-input maxlength="500" value="${escAttr(item.text)}" ${item.status === "archived" ? "disabled" : ""}>
      </div>
      <div class="cm-card-foot"><span>${esc(memorySourceLabel(item))}</span><div class="cm-card-actions">
        ${item.status === "archived"
          ? '<button class="btn ghost" type="button" data-cm-item-action="restore">恢复</button><button class="btn ghost" type="button" data-cm-item-action="delete">永久删除</button>'
          : '<button class="btn mist" type="button" data-cm-item-action="save">保存修改</button><button class="btn ghost" type="button" data-cm-item-action="archive">停用</button>'}
      </div></div>
    </article>`;
  $("#conversation-memory-facts").innerHTML = [...activeFacts, ...archivedFacts].map(factMarkup).join("") || '<div class="muted-block">还没有个人事实。只有你确认添加的内容才会进入这里。</div>';

  const ruleMarkup = (item) => `
    <article class="cm-card ${item.status === "archived" ? "archived" : ""}" data-cm-kind="rule" data-cm-id="${escAttr(item.id)}">
      <div class="cm-card-fields cm-rule-fields">
        <select data-cm-scene-input ${item.status === "archived" ? "disabled" : ""}>${memoryOptions(sceneOptions, item.scene)}</select>
        <input data-cm-text-input maxlength="500" value="${escAttr(item.rule)}" ${item.status === "archived" ? "disabled" : ""}>
      </div>
      <div class="cm-card-foot"><span>${esc(memorySourceLabel(item))}</span><div class="cm-card-actions">
        ${item.status === "archived"
          ? `<button class="btn ghost" type="button" data-cm-item-action="restore">恢复</button>${String(item.id || "").startsWith("scene-default-") ? "" : '<button class="btn ghost" type="button" data-cm-item-action="delete">永久删除</button>'}`
          : '<button class="btn mist" type="button" data-cm-item-action="save">保存修改</button><button class="btn ghost" type="button" data-cm-item-action="archive">停用</button>'}
      </div></div>
    </article>`;
  $("#conversation-memory-rules").innerHTML = [...activeRules, ...archivedRules].map(ruleMarkup).join("");

  $("#conversation-memory-example-count").textContent = `${activeExamples.length} 个正在使用`;
  $("#conversation-memory-examples").innerHTML = (data.examples || []).slice().reverse().map((item) => {
    const reasons = (item.reasons || []).map((reason) => reasonLabels.get(reason) || reason).join(" · ");
    const acceptedAlternative = item.verdict === "rejected" ? (data.examples || []).find((candidate) =>
      candidate.verdict === "approved" && candidate.replacement_for === item.message_id
    ) : null;
    return `<article class="cm-example ${item.verdict} ${item.status === "archived" ? "archived" : ""}" data-cm-kind="example" data-cm-id="${escAttr(item.id)}">
      <div class="cm-example-head"><span>${item.verdict === "approved" ? "保留的回法" : "失败的回法"} · ${esc((sceneOptions.find((scene) => scene.id === item.scene) || {}).label || item.scene)}</span><small>${esc(String(item.created_at || "").slice(0, 10))}</small></div>
      <p><b>当时的问题</b>${esc(item.user_text)}</p><p><b>当时的回复</b>${esc(item.assistant_text)}</p>
      ${reasons ? `<div class="cm-example-reasons">${esc(reasons)}${item.note ? " · " + esc(item.note) : ""}</div>` : ""}
      ${acceptedAlternative ? `<p class="cm-example-alternative"><b>后来保留的替代回复</b>${esc(acceptedAlternative.assistant_text)}</p>` : ""}
      <div class="cm-card-actions">${item.status === "archived"
        ? '<button class="btn ghost" type="button" data-cm-item-action="restore">恢复</button><button class="btn ghost" type="button" data-cm-item-action="delete">永久删除</button>'
        : '<button class="btn ghost" type="button" data-cm-item-action="archive">停用这个示例</button>'}</div>
    </article>`;
  }).join("") || '<div class="muted-block">还没有反馈示例。对话中的“保留这种回法”和“换一种”会出现在这里。</div>';
}

async function loadConversationMemory() {
  const summary = $("#conversation-memory-summary");
  if (summary) summary.innerHTML = '<div class="muted-mini">正在读取…</div>';
  try {
    const response = await fetch("/api/conversation-memory", { cache: "no-store" });
    const data = await response.json();
    if (!response.ok || data.error) throw new Error(data.error || "读取失败");
    conversationMemoryData = data;
    renderConversationMemory();
  } catch (error) {
    if (summary) summary.innerHTML = `<div class="muted-mini">${esc(error.message || "读取失败")}</div>`;
  }
}

async function updateConversationMemory(operation) {
  const response = await fetch("/api/conversation-memory", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(operation),
  });
  const data = await response.json();
  if (!response.ok || data.error) throw new Error(data.error || "保存失败");
  conversationMemoryData = data.memory;
  renderConversationMemory();
  return data;
}

$("#btn-refresh-conversation-memory").onclick = loadConversationMemory;
$("#cm-add-fact").onclick = async () => {
  const text = $("#cm-fact-text").value.trim();
  if (!text) { toast("先写下要保留的事实、目标或边界。"); return; }
  try {
    await updateConversationMemory({ operation: "add_fact", kind: $("#cm-fact-kind").value, scene: $("#cm-fact-scene").value, text });
    $("#cm-fact-text").value = "";
    toast("已加入个人对话记忆。");
  } catch (error) { toast(error.message || "保存失败"); }
};
$("#cm-add-rule").onclick = async () => {
  const rule = $("#cm-rule-text").value.trim();
  if (!rule) { toast("先写下这条场景规则。"); return; }
  try {
    await updateConversationMemory({ operation: "add_rule", scene: $("#cm-rule-scene").value, rule });
    $("#cm-rule-text").value = "";
    toast("场景规则已添加。");
  } catch (error) { toast(error.message || "保存失败"); }
};
$("#conversation-memory-candidates").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-cm-candidate-action]");
  const card = event.target.closest("[data-cm-candidate-id]");
  if (!button || !card) return;
  const accept = button.dataset.cmCandidateAction === "accept";
  try {
    await updateConversationMemory({
      operation: accept ? "accept_candidate" : "dismiss_candidate",
      id: card.dataset.cmCandidateId,
      rule: card.querySelector("[data-cm-candidate-rule]")?.value.trim(),
    });
    toast(accept ? "规则已确认启用。" : "已忽略这条候选规则。");
  } catch (error) { toast(error.message || "保存失败"); }
});
$("#view-conversation-memory").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-cm-item-action]");
  const card = event.target.closest("[data-cm-kind][data-cm-id]");
  if (!button || !card) return;
  const kind = card.dataset.cmKind;
  const action = button.dataset.cmItemAction;
  const payload = { id: card.dataset.cmId };
  if (action === "save") {
    payload.operation = kind === "fact" ? "edit_fact" : "edit_rule";
    payload.scene = card.querySelector("[data-cm-scene-input]")?.value;
    if (kind === "fact") {
      payload.kind = card.querySelector("[data-cm-kind-input]")?.value;
      payload.text = card.querySelector("[data-cm-text-input]")?.value.trim();
    } else {
      payload.rule = card.querySelector("[data-cm-text-input]")?.value.trim();
    }
  } else {
    payload.operation = `${action}_${kind}`;
  }
  if (action === "delete" && !confirm("永久删除这条个人对话记忆？删除后无法恢复。")) return;
  try {
    await updateConversationMemory(payload);
    toast(action === "archive" ? "已停用，可以随时恢复。" : action === "restore" ? "已恢复。" : action === "delete" ? "已永久删除。" : "修改已保存。" );
  } catch (error) { toast(error.message || "保存失败"); }
});

// ---------- 对话 ----------
const CHAT_DOCUMENT_MAX_BYTES = 5 * 1024 * 1024;
const CHAT_DOCUMENT_MAX_COUNT = 3;
let pendingChatDocuments = [];

function currentChatDocumentCount() {
  return chat.reduce((total, message) => (
    total + (Array.isArray(message.attachments) ? message.attachments.length : 0)
  ), 0);
}

function fileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || "").split(",", 2)[1] || "");
    reader.onerror = () => reject(reader.error || new Error("读取文档失败"));
    reader.readAsDataURL(file);
  });
}

function renderPendingChatDocuments() {
  const host = $("#chat-document-list");
  if (!host) return;
  host.innerHTML = pendingChatDocuments.map((document, index) => `
    <span class="chat-document-chip">
      <b>${esc(document.name)}</b>
      <small>${Number(document.characters || 0).toLocaleString()} 字${document.truncated ? " · 已截取前段" : ""}</small>
      <button type="button" data-remove-chat-document="${index}" aria-label="移除 ${escAttr(document.name)}">×</button>
    </span>`).join("");
}

async function addChatDocuments(files) {
  const list = [...(files || [])];
  if (!list.length) return;
  if (currentChatDocumentCount() + pendingChatDocuments.length + list.length > CHAT_DOCUMENT_MAX_COUNT) {
    toast("一段对话最多携带 3 个文档；清空当前对话后可以更换资料。");
    return;
  }
  const button = $("#btn-chat-document");
  if (button) button.disabled = true;
  try {
    for (const file of list) {
      if (file.size > CHAT_DOCUMENT_MAX_BYTES) throw new Error(`${file.name} 超过 5 MB`);
      const contentBase64 = await fileAsBase64(file);
      const response = await fetch("/api/document/extract", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: file.name, content_base64: contentBase64 }),
      });
      const result = await response.json();
      if (!response.ok || result.error) throw new Error(result.error || `${file.name} 解析失败`);
      pendingChatDocuments.push({
        name: result.name,
        text: result.text,
        characters: result.characters,
        truncated: !!result.truncated,
      });
      renderPendingChatDocuments();
      toast(result.truncated ? `${result.name} 较长，已读取前 100,000 字。` : `${result.name} 已读取。`);
    }
  } catch (error) {
    toast(error.message || "文档读取失败。");
  } finally {
    if (button) button.disabled = false;
    const input = $("#chat-document-input");
    if (input) input.value = "";
  }
}

function renderMessageAttachments(message) {
  const documents = Array.isArray(message.attachments) ? message.attachments : [];
  if (!documents.length) return "";
  return `<div class="message-documents">${documents.map((document) =>
    `<span><b>${esc(document.name)}</b><small>${Number(document.characters || String(document.text || "").length).toLocaleString()} 字</small></span>`
  ).join("")}</div>`;
}

const STARTER_PROMPTS = [
  { label: "最近最困扰我的一件事", text: "最近最困扰我的一件事是……" },
  { label: "一个反复出现的念头", text: "我有个反复出现的念头，想弄明白……" },
  { label: "一直没开始的事情", text: "我现在最想推进、但一直没开始的是……" },
];

function starterPromptsMarkup() {
  return STARTER_PROMPTS.map((prompt) =>
    `<button type="button" data-starter-prompt="${escAttr(prompt.text)}">${esc(prompt.label)}</button>`).join("");
}

function loadChatForAccount(account) {
  if (!account || account.id === undefined || account.id === null) return;
  const nextKey = `chat:${account.id}`;
  if (chatStorageKey === nextKey) return;
  let raw = localStorage.getItem(nextKey);
  const legacy = localStorage.getItem("chat");
  if (raw === null && legacy !== null) {
    raw = legacy;
    localStorage.setItem(nextKey, legacy);
    localStorage.removeItem("chat");
  } else if (legacy !== null) {
    localStorage.removeItem("chat");
  }
  try {
    const parsed = JSON.parse(raw || "[]");
    chat = Array.isArray(parsed) ? parsed : [];
  } catch (error) {
    chat = [];
    localStorage.removeItem(nextKey);
  }
  chatStorageKey = nextKey;
  let idsAdded = false;
  chat.forEach((message) => {
    if (!message.id) {
      message.id = newMessageId();
      idsAdded = true;
    }
  });
  if (idsAdded) saveChat();
  renderChat();
}

function startGuidedChat(prompt) {
  const button = [...$$("#nav button")].find((item) => item.dataset.view === "chat");
  if (button) button.click();
  const input = $("#chat-text");
  if (!input) return;
  input.value = prompt || "";
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 200) + "px";
  input.focus();
}

function renderResponseFeedback(message, index) {
  if (message.role !== "assistant" || !String(message.content || "").trim() || message.failed) return "";
  if (message.feedback) {
    const approved = ["approved", "helpful"].includes(message.feedback.rating);
    const label = approved ? "已保留这种回法" : "已记录这版的问题";
    return `<div class="response-feedback is-recorded"><span>${label}</span>${approved ? "" : `<button type="button" data-feedback-action="approved" data-message-index="${index}">改为保留</button>`}<button type="button" data-feedback-action="rejected" data-message-index="${index}">${approved ? "还是换一种" : "重新换一种"}</button></div>`;
  }
  return `<div class="response-feedback"><span>这次回应对吗？</span><button type="button" data-feedback-action="approved" data-message-index="${index}">保留这种回法</button><button type="button" data-feedback-action="rejected" data-message-index="${index}">换一种</button></div>`;
}

function renderChat() {
  const log = $("#chat-log");
  if (!chat.length) {
    log.innerHTML = `
      <div class="empty-chat">
        <strong>从一件具体的事开始</strong>
        <p>选一个开场，补充成你自己的话。内容只会在你点击发送后交给导师。</p>
        <div class="starter-prompts chat-starters">${starterPromptsMarkup()}</div>
      </div>`;
    return;
  }
  log.innerHTML = chat.map((m, index) =>
    `<div class="msg ${m.role} ${m.revision_of ? "is-revision" : ""}"><div class="role">${m.role === "user" ? "我" : (m.revision_of ? "导师 · 另一种回答" : "导师")}</div>${renderMessageAttachments(m)}<div class="msg-text">${m.role === "assistant" ? renderChatRefLinks(m.content) : renderPlainText(m.content)}</div>${renderResponseFeedback(m, index)}</div>`
  ).join("");
  bindChatRefLinks();
  log.scrollTop = log.scrollHeight;
}
function bindChatRefLinks() {
  $$("#chat-log .chat-ref-link").forEach((link) => {
    link.onclick = (e) => { e.preventDefault(); jumpToRecord(link.dataset.ref); };
  });
}
// 流式输出时只更新最后一条消息的文本，避免重建整个列表导致每条消息重跑入场动画（抖动）
function updateStreamingMsg() {
  const log = $("#chat-log");
  const last = log.lastElementChild;
  const textEl = last && last.classList.contains("msg") ? last.querySelector(".msg-text") : null;
  if (!textEl) { renderChat(); return; }
  const nearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 120;
  const msg = chat[chat.length - 1];
  textEl.innerHTML = renderChatRefLinks(msg.content);
  bindChatRefLinks();
  if (nearBottom) log.scrollTop = log.scrollHeight;
}
function saveChat() {
  if (!chatStorageKey) return;
  localStorage.setItem(chatStorageKey, JSON.stringify(chat));
}

let chatRefMap = {};

function renderChatRefLinks(text) {
  let html = renderMessageMarkdown(text);
  html = html.replace(/[（(](\[S\d+\])[）)]/g, (match, ref) => {
    const record = chatRefMap[ref];
    if (record) {
      return `<a class="chat-ref-link" data-ref="${esc(ref)}" href="#" title="查看：${esc(record.title)}">${ref}</a>`;
    }
    return ref;
  });
  return html;
}

function jumpToRecord(ref) {
  const record = chatRefMap[ref];
  if (!record) return;
  const rawId = record.id || "";
  const actualId = rawId.replace(/^(card|gap|action|evidence|reflection|fact)-/, "");
  if ((record.type === "card") && actualId) {
    const navBtn = [...$$("#nav button")].find((b) => b.dataset.view === "dashboard");
    if (navBtn) navBtn.click();
    setTimeout(() => openCardDetail(actualId), 120);
  } else if ((record.type === "gap") && actualId) {
    const todayBtn = [...$$("#nav button")].find((b) => b.dataset.view === "today");
    if (todayBtn) todayBtn.click();
    setTimeout(() => {
      const el = $(`#view-today [data-gap-id="${escAttr(actualId)}"]`);
      if (el) {
        el.scrollIntoView({ behavior: "smooth", block: "center" });
        el.classList.add("highlight-pulse");
        setTimeout(() => el.classList.remove("highlight-pulse"), 2000);
      }
    }, 120);
  } else if ((record.type === "action") && actualId) {
    const todayBtn = [...$$("#nav button")].find((b) => b.dataset.view === "today");
    if (todayBtn) todayBtn.click();
    setTimeout(() => {
      const el = $(`#view-today [data-action-id="${escAttr(actualId)}"]`);
      if (el) {
        el.scrollIntoView({ behavior: "smooth", block: "center" });
        el.classList.add("highlight-pulse");
        setTimeout(() => el.classList.remove("highlight-pulse"), 2000);
      }
    }, 120);
  } else if ((record.type === "evidence") && actualId) {
    const navBtn = [...$$("#nav button")].find((b) => b.dataset.view === "dashboard");
    if (navBtn) navBtn.click();
    setTimeout(() => {
      const parts = actualId.split("-evidence-");
      if (parts[0]) openCardDetail(parts[0]);
    }, 120);
  }
}

let responseFeedbackIndex = -1;

function previousUserMessage(index) {
  for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
    if (chat[cursor]?.role === "user") return chat[cursor];
  }
  return null;
}

function openResponseFeedback(index) {
  const message = chat[index];
  if (!message || message.role !== "assistant") return;
  responseFeedbackIndex = index;
  const selected = new Set(message.feedback?.reasons || message.feedback?.tags || []);
  $$("#response-feedback-tags button").forEach((button) => {
    button.classList.toggle("active", selected.has(button.dataset.feedbackReason));
  });
  $("#response-feedback-note").value = message.feedback?.note || "";
  $("#response-feedback-modal").classList.remove("hidden");
}

async function requestAlternative(index, userMessage, reasons, note) {
  const original = chat[index];
  if (!original || !userMessage) return;
  overlay("正在换一种理解和表达方式…");
  try {
    const response = await fetch("/api/response-feedback/alternative", {
      method: "POST",
      headers: aiRequestHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        messages: chat.slice(0, index + 1).map((message) => ({
          role: message.role,
          content: message.content,
          attachments: message.role === "user" ? (message.attachments || []) : undefined,
        })),
        user_text: userMessage.content,
        reasons,
        note,
      }),
    });
    if (response.status === 401) { location.href = "/login"; return; }
    const data = await response.json();
    if (!response.ok || data.error) throw new Error(data.error || "暂时无法生成另一种回答。");
    chat.push({
      id: newMessageId(),
      role: "assistant",
      content: data.reply,
      revision_of: original.id,
    });
    saveChat();
    renderChat();
    if (data.usage) renderUsage(data.usage);
    loadAccount();
    toast("另一种回答已经放在原回复后面，可以继续比较。 ");
  } catch (error) {
    toast(error.message || "暂时无法生成另一种回答。");
  } finally {
    overlay(null);
  }
}

async function submitResponseFeedback(index, rating, reasons = [], note = "") {
  const message = chat[index];
  if (!message || message.role !== "assistant") return;
  const userMessage = previousUserMessage(index);
  if (!userMessage) {
    toast("找不到这条回复对应的问题，暂时不能保存反馈。");
    return;
  }
  try {
    const response = await fetch("/api/response-feedback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message_id: message.id,
        rating,
        reasons,
        note,
        user_text: String(userMessage.content || "").slice(0, 1000),
        assistant_text: String(message.content || "").slice(0, 2000),
        replacement_for: message.revision_of || "",
      }),
    });
    if (response.status === 401) { location.href = "/login"; return; }
    const data = await response.json();
    if (!response.ok || data.error) {
      toast(data.error || "反馈保存失败，请稍后再试。");
      return;
    }
    message.feedback = {
      rating,
      reasons: data.example?.reasons || reasons,
      note: data.example?.note || note,
    };
    saveChat();
    $("#response-feedback-modal").classList.add("hidden");
    renderChat();
    if (conversationMemoryData) loadConversationMemory();
    toast(data.message || (rating === "approved" ? "已保留这种回法。" : "已记录这版的问题。"));
    if (rating === "rejected") {
      await requestAlternative(index, userMessage, reasons, note);
    }
  } catch (error) {
    toast("反馈保存失败，请检查网络后再试。");
  }
}

const chatLog = $("#chat-log");
if (chatLog) chatLog.addEventListener("click", (event) => {
  const starter = event.target.closest("[data-starter-prompt]");
  if (starter) {
    startGuidedChat(starter.dataset.starterPrompt);
    return;
  }
  const button = event.target.closest("[data-feedback-action]");
  if (!button) return;
  const index = Number(button.dataset.messageIndex);
  if (!Number.isInteger(index)) return;
  if (button.dataset.feedbackAction === "approved") {
    submitResponseFeedback(index, "approved");
  } else {
    openResponseFeedback(index);
  }
});

$$("#response-feedback-tags button").forEach((button) => {
  button.onclick = () => button.classList.toggle("active");
});
const responseFeedbackCancel = $("#response-feedback-cancel");
if (responseFeedbackCancel) responseFeedbackCancel.onclick = () => {
  $("#response-feedback-modal").classList.add("hidden");
};
const responseFeedbackSave = $("#response-feedback-save");
if (responseFeedbackSave) responseFeedbackSave.onclick = () => {
  if (responseFeedbackIndex < 0) return;
  const reasons = [...$$("#response-feedback-tags button.active")].map((button) => button.dataset.feedbackReason);
  const note = $("#response-feedback-note").value.trim();
  if (!reasons.length && !note) {
    toast("请选择至少一个需要改进的地方。");
    return;
  }
  submitResponseFeedback(responseFeedbackIndex, "rejected", reasons, note);
};

async function sendMessage() {
  await accountReady;
  const ta = $("#chat-text");
  let text = ta.value.trim();
  if (!text && !pendingChatDocuments.length) return;
  if (!text) text = "请阅读我附加的文档，概括核心内容，并指出最值得继续讨论的问题。";
  const attachments = pendingChatDocuments.map((document) => ({ ...document }));
  chat.push({ id: newMessageId(), role: "user", content: text, attachments });
  pendingChatDocuments = [];
  renderPendingChatDocuments();
  ta.value = ""; ta.style.height = "auto";
  chat.push({ id: newMessageId(), role: "assistant", content: "" });
  const idx = chat.length - 1;
  renderChat(); saveChat();

  try {
    const resp = await fetch("/api/chat", {
      method: "POST", headers: aiRequestHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ messages: chat.slice(0, idx).map((m) => ({
        role: m.role,
        content: m.content,
        attachments: m.role === "user" ? (m.attachments || []) : undefined,
      })) }),
    });

    // 登录过期：回登录页
    if (resp.status === 401) { location.href = "/login"; return; }

    // 被额度/限流拦住（或其它错误）时，服务器返回的是 JSON 而不是流式文本
    const ctype = resp.headers.get("Content-Type") || "";
    if (!resp.ok || ctype.includes("application/json")) {
      let d = {};
      try { d = await resp.json(); } catch (e) { /* ignore */ }
      const tip = d.error || "发送失败，请稍后再试。";
      chat[idx].content = "⚠️ " + tip;
      chat[idx].failed = true;
      renderChat(); saveChat();
      toast(tip);
      if (d.usage) renderUsage(d.usage);
      return;
    }

    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    chat[idx].retrieved = [];
    chatRefMap = {};
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const parts = buf.split("\n\n");
      buf = parts.pop();
      for (const p of parts) {
        const line = p.trim();
        if (!line.startsWith("data:")) continue;
        const data = line.slice(5).trim();
        if (data === "[DONE]") continue;
        try {
          const obj = JSON.parse(data);
          if (obj.error) { chat[idx].content += "\n[错误] " + obj.error; }
          else if (obj.meta && obj.meta.retrieved) {
            chat[idx].retrieved = obj.meta.retrieved;
            obj.meta.retrieved.forEach((r) => { chatRefMap[r.ref] = r; });
          }
          else if (obj.delta) { chat[idx].content += obj.delta; }
          updateStreamingMsg();
        } catch (e) { /* skip */ }
      }
    }
  } catch (e) {
    chat[idx].content += "\n[连接错误] " + e;
    chat[idx].failed = true;
    renderChat();
  }
  saveChat();
  renderChat();
  loadAccount();  // 刷新今日剩余额度
}

$("#btn-send").onclick = sendMessage;
$("#btn-chat-document").onclick = () => $("#chat-document-input").click();
$("#chat-document-input").addEventListener("change", (event) => addChatDocuments(event.target.files));
$("#chat-document-list").addEventListener("click", (event) => {
  const button = event.target.closest("[data-remove-chat-document]");
  if (!button) return;
  pendingChatDocuments.splice(Number(button.dataset.removeChatDocument), 1);
  renderPendingChatDocuments();
});
$("#chat-text").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMessage(); }
});
$("#chat-text").addEventListener("input", function () {
  this.style.height = "auto"; this.style.height = Math.min(this.scrollHeight, 200) + "px";
});
$("#btn-clear-chat").onclick = () => {
  if (chat.length && !confirm("清空当前对话？（沉淀过的知识不会丢）")) return;
  chat = []; pendingChatDocuments = []; renderPendingChatDocuments(); saveChat(); renderChat();
};
let pendingDistillToken = "";
let distillModalMode = "preview";
let distillNextTarget = null;

function previewGroup(title, items, renderItem) {
  if (!items || !items.length) return "";
  return `<section class="distill-preview-group"><h3>${title} · ${items.length}</h3>
    <div class="distill-preview-list">${items.map(renderItem).join("")}</div></section>`;
}

function showDistillPreview(data) {
  const preview = data.preview || {};
  distillModalMode = "preview";
  distillNextTarget = null;
  pendingDistillToken = data.preview_token || "";
  $("#distill-preview-title").textContent = "确认这次沉淀";
  $("#distill-preview-intro").textContent = "先检查 AI 准备保存的内容。确认前不会写入知识库。";
  $("#distill-preview-cancel").textContent = "暂不保存";
  $("#distill-preview-save").textContent = "确认保存";
  const body = $("#distill-preview-body");
  body.innerHTML =
    (preview.summary ? `<div class="distill-preview-note">${esc(preview.summary)}</div>` : "") +
    previewGroup("认知卡片", preview.cards, (item) =>
      `<div class="distill-preview-item"><strong>${esc(item.title)}</strong><span>${esc(item.core || "")}</span></div>`) +
    previewGroup("下一步", preview.actions, (item) =>
      `<div class="distill-preview-item"><strong>${esc(item.title)}</strong><span>${esc(item.first_step || item.why || "")}</span></div>`) +
    previewGroup("知识缺口", preview.gaps, (item) =>
      `<div class="distill-preview-item"><strong>${esc(item.text)}</strong><span>${esc(item.direction || "")}</span></div>`) +
    previewGroup("英文词汇", preview.english_vocab, (item) =>
      `<div class="distill-preview-item"><strong>${esc(item.term)}</strong><span>${esc(item.def || "")}</span></div>`) +
    (preview.will_update_profile ? '<div class="distill-preview-note">还会更新认知画像中的观察线索；这些不是心理测评结论。</div>' : "") +
    (preview.note ? `<div class="distill-preview-note">${esc(preview.note)}</div>` : "");
  $("#distill-preview-modal").classList.remove("hidden");
}

function showDistillSuccess(data) {
  const ids = data.created_ids || {};
  const firstActionId = (ids.actions || [])[0];
  const firstGapId = (ids.gaps || [])[0];
  const firstCardId = (ids.cards || [])[0];
  const firstAction = firstActionId && (kb.actions || []).find((item) => item.id === firstActionId);
  const firstGap = firstGapId && (kb.gaps || []).find((item) => item.id === firstGapId);
  const firstCard = firstCardId && (kb.cards || []).find((item) => item.id === firstCardId);

  if (firstAction) {
    distillNextTarget = { kind: "action", id: firstAction.id };
  } else if (firstGap) {
    distillNextTarget = { kind: "gap", id: firstGap.id };
  } else if (firstCard) {
    distillNextTarget = { kind: "card", id: firstCard.id };
  } else {
    distillNextTarget = { kind: "today", id: "" };
  }
  distillModalMode = "success";

  const counts = [
    data.cards ? `${data.cards} 张认知` : "",
    data.actions ? `${data.actions} 个下一步` : "",
    data.gaps ? `${data.gaps} 个问题` : "",
    data.vocab ? `${data.vocab} 个词汇` : "",
  ].filter(Boolean);
  let nextMarkup = `
    <div class="distill-success-next">
      <span>接下来</span>
      <strong>回到今日，看看这次对话留下了什么。</strong>
    </div>`;
  if (firstAction) {
    nextMarkup = `
      <div class="distill-success-next">
        <span>建议先推进</span>
        <strong>${esc(firstAction.title)}</strong>
        ${firstAction.first_step ? `<p>第一步：${esc(firstAction.first_step)}</p>` : ""}
      </div>`;
  } else if (firstGap) {
    nextMarkup = `
      <div class="distill-success-next">
        <span>建议先处理</span>
        <strong>${esc(firstGap.text)}</strong>
        ${firstGap.direction ? `<p>${esc(firstGap.direction)}</p>` : ""}
      </div>`;
  } else if (firstCard) {
    nextMarkup = `
      <div class="distill-success-next">
        <span>先看看新认知</span>
        <strong>${esc(firstCard.title)}</strong>
        <p>${esc(firstCard.core || "")}</p>
      </div>`;
  }

  $("#distill-preview-title").textContent = "这次对话已经留下来了";
  $("#distill-preview-intro").textContent = "内容已写入你的知识库。对话仍保留着，你可以继续聊，也可以去推进刚刚形成的下一步。";
  $("#distill-preview-body").innerHTML = `
    <div class="distill-success">
      <span class="distill-success-mark">✓</span>
      <strong>${esc(counts.join(" · ") || "知识库已更新")}</strong>
      ${data.summary ? `<p class="distill-success-summary">${esc(data.summary)}</p>` : ""}
      ${nextMarkup}
    </div>`;
  $("#distill-preview-cancel").textContent = "继续对话";
  $("#distill-preview-save").textContent = firstAction
    ? "去推进这一步"
    : firstGap
      ? "去处理这个问题"
      : firstCard
        ? "查看这张认知"
        : "回到今日";
}

function followDistillResult() {
  $("#distill-preview-modal").classList.add("hidden");
  const target = distillNextTarget;
  distillModalMode = "preview";
  distillNextTarget = null;
  if (!target || target.kind === "today") {
    const todayButton = [...$$("#nav button")].find((button) => button.dataset.view === "today");
    if (todayButton) todayButton.click();
    return;
  }
  if (target.kind === "card") {
    const knowledgeButton = [...$$("#nav button")].find((button) => button.dataset.view === "dashboard");
    if (knowledgeButton) knowledgeButton.click();
    window.setTimeout(() => openCardDetail(target.id), 160);
    return;
  }
  jumpToTodayEntity(target.kind, target.id);
}

$("#btn-distill").onclick = async () => {
  if (!chat.length) { toast("还没有对话可以沉淀"); return; }
  overlay("正在整理保存预览…");
  try {
    const r = await fetch("/api/distill", {
      method: "POST", headers: aiRequestHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ messages: chat.map((m) => ({ role: m.role, content: m.content })) }),
    });
    const d = await r.json();
    overlay(null);
    if (d.error) { toast("沉淀失败：" + d.error); return; }
    if (d.has_content === false) { toast(d.note || "这次没什么特别要沉淀的"); return; }
    showDistillPreview(d);
  } catch (e) { overlay(null); toast("沉淀失败：" + e); }
  finally { loadAccount(); }
};

$("#distill-preview-cancel").onclick = () => {
  pendingDistillToken = "";
  distillModalMode = "preview";
  distillNextTarget = null;
  $("#distill-preview-modal").classList.add("hidden");
};
$("#distill-preview-save").onclick = async () => {
  if (distillModalMode === "success") {
    followDistillResult();
    return;
  }
  if (!pendingDistillToken) { toast("预览已失效，请重新生成"); return; }
  overlay("正在保存到你的知识库…");
  try {
    const response = await fetch("/api/distill/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ preview_token: pendingDistillToken }),
    });
    const data = await response.json();
    overlay(null);
    if (!response.ok || data.error) { toast(data.error || "保存失败"); return; }
    pendingDistillToken = "";
    await loadKnowledge();
    showDistillSuccess(data);
  } catch (error) {
    overlay(null);
    toast("保存失败：" + error);
  }
};

// ---------- 语音输入（浏览器 Web Speech API） ----------
(function setupVoice() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const micBtn = $("#btn-mic");
  if (!micBtn) return;
  if (!SR) { micBtn.style.display = "none"; return; }

  let recog = null, recording = false, baseText = "";
  const ta = $("#chat-text");

  micBtn.onclick = () => {
    if (recording) { recog && recog.stop(); return; }
    recog = new SR();
    recog.lang = "zh-CN";
    recog.interimResults = true;
    recog.continuous = true;
    baseText = ta.value;
    recog.onstart = () => { recording = true; micBtn.classList.add("recording"); micBtn.title = "点击停止"; };
    recog.onend = () => { recording = false; micBtn.classList.remove("recording"); micBtn.title = "语音输入"; };
    recog.onerror = (e) => {
      recording = false; micBtn.classList.remove("recording");
      if (e.error === "not-allowed" || e.error === "service-not-allowed") toast("请允许麦克风权限");
      else if (e.error === "no-speech") toast("没听清，再说一次");
      else if (e.error !== "aborted") toast("语音识别出错：" + e.error);
    };
    recog.onresult = (ev) => {
      let interim = "", finalChunk = "";
      for (let i = ev.resultIndex; i < ev.results.length; i++) {
        const t = ev.results[i][0].transcript;
        if (ev.results[i].isFinal) finalChunk += t; else interim += t;
      }
      if (finalChunk) baseText += finalChunk;
      ta.value = baseText + interim;
      ta.style.height = "auto"; ta.style.height = Math.min(ta.scrollHeight, 200) + "px";
    };
    try { recog.start(); } catch (e) { toast("无法启动语音：" + e); }
  };
})();

// ---------- 知识库 ----------
async function loadKnowledge() {
  try {
    kb = await (await fetch("/api/knowledge")).json();
  } catch (e) { toast("读取知识库失败"); return; }
  renderToday(); renderActions();
  renderGrowthDashboard(); renderTopics(); renderCards();
  renderGaps(); renderBooks(); renderVocab(); renderReflections();
  renderKnowledgeSearch(); renderGraph(); renderPortrait();
}

// ---------- 下一步：行动与完成证据 ----------
const ACTION_TYPE_LABELS = {
  project: "项目", relationship: "关系", communication: "表达", learning: "学习",
  habit: "习惯", wellbeing: "身心", other: "其他",
};

function actionTypeLabel(type) { return ACTION_TYPE_LABELS[type] || "其他"; }

function actionSourceLabel(action) {
  if (action.source_type === "gap") return "来自知识缺口";
  if (action.source_type === "card") return "来自认知卡片";
  if (action.source_type === "distill") return "来自本次对话";
  return "手动添加";
}

function actionStatusLabel(action) {
  if (action.status === "done") return "已完成";
  if (action.status === "archived") return "已归档";
  return "进行中";
}

function actionSourceRecord(action) {
  if (!action || !action.source_id) return null;
  if (action.source_type === "card") {
    const card = (kb.cards || []).find((item) => item.id === action.source_id);
    return card ? { kind: "card", id: card.id, title: card.title || card.core || "未命名认知" } : null;
  }
  if (action.source_type === "gap") {
    const gap = (kb.gaps || []).find((item) => item.id === action.source_id);
    return gap ? { kind: "gap", id: gap.id, title: gap.text || "未命名问题" } : null;
  }
  return null;
}

function actionSourceControl(action) {
  const source = actionSourceRecord(action);
  const label = actionSourceLabel(action);
  if (!source) return `<span class="action-source">${esc(label)}</span>`;
  return `
    <button type="button" class="action-source action-source-link"
      data-source-kind="${source.kind}" data-source-id="${escAttr(source.id)}"
      title="${escAttr(`查看来源：${source.title}`)}">${esc(label)} ↗</button>`;
}

function activeActionsSorted() {
  return (kb.actions || []).filter((action) => action.status === "active").sort((left, right) => {
    const leftDate = left.due_date || "9999-12-31";
    const rightDate = right.due_date || "9999-12-31";
    return leftDate.localeCompare(rightDate)
      || (right.created_at || "").localeCompare(left.created_at || "");
  });
}

function daysSince(dateText) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(dateText || "")) return null;
  const then = new Date(`${dateText}T00:00:00`);
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  return Math.max(0, Math.floor((today - then) / 86400000));
}

function relativeDayLabel(dateText) {
  const days = daysSince(dateText);
  if (days === null) return "近期";
  if (days === 0) return "今天";
  if (days === 1) return "昨天";
  return `${days} 天前`;
}

function latestReturnRecord() {
  const records = [];
  (kb.cards || []).forEach((card) => records.push({
    kind: "card", id: card.id, date: card.date || "", rank: 1,
    title: card.title || "未命名认知", detail: card.core || "",
  }));
  (kb.actions || []).forEach((action) => {
    const evidence = (action.evidence || []).slice(-1)[0];
    if (!evidence) return;
    const text = typeof evidence === "string" ? evidence : evidence.text;
    const learning = typeof evidence === "string" ? "" : evidence.learning;
    records.push({
      kind: "action", id: action.id, date: (typeof evidence === "string" ? "" : evidence.date) || action.completed_at || "", rank: 3,
      title: `完成：${action.title || "未命名行动"}`, detail: learning || text || "",
    });
  });
  (kb.reflections || []).forEach((reflection) => records.push({
    kind: "reflection", id: "", date: reflection.date || "", rank: 2,
    title: "写下了一次成长反思", detail: reflection.text || "",
  }));
  return records.sort((left, right) =>
    (right.date || "").localeCompare(left.date || "") || right.rank - left.rank)[0] || null;
}

function openReturnTarget(kind, targetId) {
  if (kind === "card") {
    openCardDetail(targetId);
    return;
  }
  if (kind === "action" || kind === "gap") {
    jumpToTodayEntity(kind, targetId);
    return;
  }
  if (kind === "focus") {
    $("#action-focus")?.scrollIntoView({ behavior: "smooth", block: "center" });
    return;
  }
  const view = kind === "reflection" ? "reflections" : kind === "chat" ? "chat" : "today";
  const button = [...$$("#nav button")].find((item) => item.dataset.view === view);
  if (button) button.click();
}

function renderToday() {
  if (!kb) return;
  const today = new Date();
  const weekdays = ["日", "一", "二", "三", "四", "五", "六"];
  $("#today-date").textContent = `${today.getMonth() + 1} 月 ${today.getDate()} 日 · 周${weekdays[today.getDay()]}`;
  const todayIso = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`;
  const active = activeActionsSorted();
  const priority = active[0] || null;
  const openGaps = (kb.gaps || []).filter((gap) => gap.status !== "resolved");
  const fallbackGap = openGaps[0] || null;
  const overdue = active.filter((action) => action.due_date && action.due_date < todayIso);
  const staleGaps = openGaps.filter((gap) => (daysSince(gap.source) || 0) >= 7);
  const latest = latestReturnRecord();
  const isFirstRun = !(kb.cards || []).length
    && !(kb.actions || []).length
    && !(kb.gaps || []).length
    && !(kb.reflections || []).length;
  const firstRun = $("#first-run");
  if (firstRun) firstRun.classList.toggle("hidden", !isFirstRun);

  const latestCard = latest ? `
    <article class="today-summary-card return-card">
      <div class="today-label">上次留下 · ${esc(relativeDayLabel(latest.date))}</div>
      <strong>${esc(latest.title)}</strong>
      <p>${esc(latest.detail || "这条记录已进入你的知识库。")}</p>
      <button type="button" data-return-kind="${latest.kind}" data-return-id="${escAttr(latest.id)}">查看记录 ↗</button>
    </article>` : `
    <article class="today-summary-card empty">
      <div class="today-label">上次留下</div>
      <strong>还没有沉淀</strong>
      <p>聊完一次后，先预览再决定保存什么。</p>
    </article>`;

  const priorityCard = priority ? `
    <article class="today-summary-card return-card priority">
      <div class="today-label">${priority.due_date && priority.due_date < todayIso ? "优先处理 · 已过计划" : "现在最该做"}</div>
      <strong>${esc(priority.title)}</strong>
      <p>${esc(priority.first_step || priority.why || "先完成一个十分钟内能开始的步骤。")}</p>
      <button type="button" data-return-kind="action" data-return-id="${escAttr(priority.id)}">定位行动 ↗</button>
    </article>` : fallbackGap ? `
    <article class="today-summary-card return-card priority">
      <div class="today-label">现在最该处理</div>
      <strong>${esc(fallbackGap.text)}</strong>
      <p>${esc(fallbackGap.direction || "先把它转成一个可以验证的下一步。")}</p>
      <button type="button" data-return-kind="gap" data-return-id="${escAttr(fallbackGap.id)}">查看问题 ↗</button>
    </article>` : `
    <article class="today-summary-card return-card">
      <div class="today-label">开启下一轮</div>
      <strong>目前没有待推进项</strong>
      <p>从最近真正占据你注意力的一件事聊起。</p>
      <button type="button" data-return-kind="chat" data-return-id="">开始对话 ↗</button>
    </article>`;

  let reviewCard = `
    <article class="today-summary-card">
      <div class="today-label">需要回看</div>
      <strong>当前节奏正常</strong>
      <p>没有逾期行动，也没有搁置超过一周的问题。</p>
    </article>`;
  if (overdue.length || staleGaps.length) {
    const reviewTarget = overdue[0]
      ? { kind: "action", id: overdue[0].id }
      : { kind: "gap", id: staleGaps[0].id };
    const parts = [
      overdue.length ? `${overdue.length} 个行动已过计划` : "",
      staleGaps.length ? `${staleGaps.length} 个问题搁置超过一周` : "",
    ].filter(Boolean);
    reviewCard = `
      <article class="today-summary-card return-card attention">
        <div class="today-label">需要回看</div>
        <strong>${esc(parts.join(" · "))}</strong>
        <p>决定继续、改期或关闭；不要让它们只留在列表里。</p>
        <button type="button" data-return-kind="${reviewTarget.kind}" data-return-id="${escAttr(reviewTarget.id)}">现在处理 ↗</button>
      </article>`;
  }
  $("#today-summary").innerHTML = `
    ${latestCard}
    ${priorityCard}
    ${reviewCard}`;
  $$("#today-summary [data-return-kind]").forEach((button) => {
    button.onclick = () => openReturnTarget(button.dataset.returnKind, button.dataset.returnId);
  });
}

function renderActions() {
  if (!kb) return;
  const actions = kb.actions || [];
  const active = activeActionsSorted();
  const done = actions.filter((a) => a.status === "done")
    .sort((a, b) => (b.completed_at || "").localeCompare(a.completed_at || ""));

  $("#actions-active-count").textContent = active.length || "";
  $("#actions-done-count").textContent = done.length || "";

  const focus = $("#action-focus");
  if (!active.length) {
    focus.innerHTML = `
      <div class="action-empty-focus">
        <span>此刻没有正在推进的行动</span>
        <strong>从一件十分钟内能开始的事写起。</strong>
      </div>`;
  } else {
    const a = active[0];
    focus.innerHTML = `
      <div class="action-focus-band" data-action-id="${escAttr(a.id)}">
        <div class="action-focus-kicker">今天先做这一件</div>
        <div class="action-focus-main">
          <div>
            <h2>${esc(a.title)}</h2>
            ${a.first_step ? `<p><span>第一步</span>${esc(a.first_step)}</p>` : ""}
          </div>
          <button class="btn primary action-complete" data-id="${a.id}">记录完成</button>
        </div>
        <div class="action-meta">
          <span>${esc(actionTypeLabel(a.type))}</span>
          ${actionSourceControl(a)}
          ${a.due_date ? `<span>计划 ${esc(a.due_date)}</span>` : ""}
        </div>
      </div>`;
  }

  $("#actions-active").innerHTML = active.length ? active.map((a) => `
    <article class="action-card" data-action-id="${escAttr(a.id)}">
      <div class="action-card-top">
        <span class="action-type">${esc(actionTypeLabel(a.type))}</span>
        ${actionSourceControl(a)}
      </div>
      <h3>${esc(a.title)}</h3>
      ${a.why ? `<p class="action-why">${esc(a.why)}</p>` : ""}
      ${a.first_step ? `<div class="action-detail"><span>第一步</span>${esc(a.first_step)}</div>` : ""}
      ${a.done_when ? `<div class="action-detail"><span>完成标准</span>${esc(a.done_when)}</div>` : ""}
      <div class="action-card-foot">
        <span>${a.due_date ? `计划 ${esc(a.due_date)}` : `创建于 ${esc(a.created_at || "")}`}</span>
        <button class="action-complete" data-id="${a.id}">完成并记录</button>
      </div>
    </article>`).join("") : '<div class="muted-block">还没有正在推进的行动</div>';

  $("#actions-done").innerHTML = done.length ? done.slice(0, 8).map((a) => {
    const evidence = (a.evidence || []).slice(-1)[0];
    const evidenceText = evidence && (typeof evidence === "string" ? evidence : evidence.text);
    const learning = evidence && typeof evidence !== "string" ? evidence.learning : "";
    return `
      <article class="action-done-item" data-action-id="${escAttr(a.id)}">
        <span class="action-done-check">✓</span>
        <div class="action-done-body">
          <h3>${esc(a.title)}</h3>
          ${evidenceText ? `<p>${esc(evidenceText)}</p>` : ""}
          ${learning ? `<p class="action-learning"><span>这次说明</span>${esc(learning)}</p>` : ""}
          <div class="action-done-meta">
            <span>${esc(a.completed_at || "")} · ${esc(actionTypeLabel(a.type))}</span>
            ${actionSourceControl(a)}
          </div>
        </div>
        <button class="action-reopen" data-id="${a.id}" title="重新打开">↩</button>
      </article>`;
  }).join("") : '<div class="muted-block">完成行动并写下证据后，会沉淀在这里。</div>';

  $$("#view-today .action-complete").forEach((button) => {
    button.onclick = () => openActionComplete(button.dataset.id);
  });
  $$("#view-today .action-reopen").forEach((button) => {
    button.onclick = () => updateAction(button.dataset.id, "reopen");
  });
  $$("#view-today .action-source-link").forEach((button) => {
    button.onclick = () => {
      if (button.dataset.sourceKind === "card") openCardDetail(button.dataset.sourceId);
      else jumpToTodayEntity(button.dataset.sourceKind, button.dataset.sourceId);
    };
  });
}

function openActionComplete(id) {
  const action = (kb.actions || []).find((a) => a.id === id);
  if (!action) return;
  const sourceGap = action.source_type === "gap"
    ? (kb.gaps || []).find((gap) => gap.id === action.source_id && gap.status !== "resolved")
    : null;
  $("#action-complete-id").value = id;
  $("#action-complete-title").textContent = action.title;
  $("#action-evidence").value = "";
  $("#action-learning").value = "";
  $("#action-resolve-gap").checked = false;
  $("#action-resolve-source").classList.toggle("hidden", !sourceGap);
  $("#action-resolve-source-text").textContent = sourceGap ? sourceGap.text : "";
  $("#action-complete-modal").classList.remove("hidden");
  $("#action-evidence").focus();
}

async function updateAction(id, operation, details = {}) {
  try {
    const response = await fetch("/api/action", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id, operation, ...details }),
    });
    const data = await response.json();
    if (!data.ok) { toast(data.error || "操作失败"); return null; }
    await loadKnowledge();
    return data;
  } catch (e) { toast("操作失败：" + e); return null; }
}

const addActionBtn = $("#btn-add-action");
if (addActionBtn) addActionBtn.onclick = async () => {
  const title = $("#action-title").value.trim();
  if (!title) { toast("先写下要做什么"); return; }
  const body = {
    operation: "create", title,
    first_step: $("#action-first-step").value.trim(),
    type: $("#action-type").value,
    due_date: $("#action-due").value,
  };
  try {
    const data = await (await fetch("/api/action", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    })).json();
    if (!data.ok) { toast(data.error || "添加失败"); return; }
    $("#action-title").value = ""; $("#action-first-step").value = ""; $("#action-due").value = "";
    toast("已加入下一步");
    loadKnowledge();
  } catch (e) { toast("添加失败：" + e); }
};

const actionCancelBtn = $("#action-complete-cancel");
if (actionCancelBtn) actionCancelBtn.onclick = () => $("#action-complete-modal").classList.add("hidden");
const actionSaveBtn = $("#action-complete-save");
if (actionSaveBtn) actionSaveBtn.onclick = async () => {
  const evidence = $("#action-evidence").value.trim();
  if (!evidence) { toast("请写下你实际做了什么"); return; }
  const result = await updateAction($("#action-complete-id").value, "complete", {
    evidence,
    learning: $("#action-learning").value.trim(),
    resolve_source_gap: $("#action-resolve-gap").checked,
  });
  if (result) {
    $("#action-complete-modal").classList.add("hidden");
    toast(result.source_gap_resolved
      ? "已完成并留下证据；来源问题也已解决"
      : "已完成，这条证据和新认识会留在知识库里");
  }
};

function statJump(action) {
  if (!action) return;
  if (action.view) {
    const b = [...$$("#nav button")].find((x) => x.dataset.view === action.view);
    if (b) b.click();
  } else if (action.scroll) {
    const t = document.querySelector(action.scroll);
    if (t) t.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

// ---------- 成长之树 · 仪表盘 ----------
// 「知识库」首屏：左侧是有机插画风的成长之树（枝=主题·叶=卡片·果=已解决缺口与反思·
// 根=知识根基），下方是年轮时间轴；右侧是成长总览、最新收获、成长趋势。全部读自 kb 数据，
// 顶部时间筛选会同时作用于树、统计、收获与趋势。复用于「认知肖像」（只用树本身）。
let growthRange = "all";
let _harvest = [];
const GROWTH_RANGES =[["all", "全部时间"], ["1y", "近一年"], ["30d", "近 30 天"], ["7d", "近 7 天"]];
const KPI_JUMP = {
  cards: { scroll: "#cards-wall" }, reflections: { view: "reflections" },
  topics: { scroll: "#topic-map" }, links: { scroll: "#graph" },
};
const HARVEST_GLYPH = {
  gap: '<svg viewBox="0 0 16 16"><path d="M8 3.4c.7-1.1 1.8-1.4 1.8-1.4" fill="none" stroke="#6a5a48" stroke-width="1.1" stroke-linecap="round"/><circle cx="8" cy="9" r="4.2" fill="#9c2f3f"/><circle cx="6.7" cy="7.7" r="1.1" fill="#fff" opacity=".5"/></svg>',
  reflect: '<svg viewBox="0 0 16 16" fill="none" stroke="#2f5d50" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 14V6"/><path d="M8 6c0-2.4 1.8-3.8 4.6-3.8C12.6 4.6 10.8 6 8 6z"/><path d="M8 8.4c0-1.8-1.5-3-3.8-3C4.2 7.2 5.7 8.4 8 8.4z"/></svg>',
  card: '<svg viewBox="0 0 16 16" fill="none" stroke="#9a7b4f" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 13c0-5 3.5-8.5 9.5-9-0 6-3.7 9.2-9.5 9z"/><path d="M5.2 10.8C7 9 9 7.8 11.5 7"/></svg>',
};

// 把某个时间范围换算成起始日期（含当天）；"all" 返回 null（不过滤）。
function rangeCutoff(range) {
  const days = { "7d": 7, "30d": 30, "1y": 365 }[range];
  if (!days) return null;
  const d = new Date(); d.setHours(0, 0, 0, 0); d.setDate(d.getDate() - days + 1);
  return d.toISOString().slice(0, 10);
}

// 按时间范围过滤并计算成长之树 + 仪表盘所需的全部派生数据。
function growthModel(range) {
  const cutoff = rangeCutoff(range);
  const inRange = (d) => !cutoff || (d && d >= cutoff);
  const cards = ((kb && kb.cards) || []).filter((c) => inRange(c.date));
  const reflections = ((kb && kb.reflections) || []).filter((r) => inRange(r.date));
  const resolvedGaps = ((kb && kb.gaps) || []).filter((g) => g.status === "resolved" && inRange(g.resolved_at));

  const topicCount = new Map();
  const knowledgeLinks = cards.reduce((total, card) => total + (card.topics || []).length, 0);
  cards.forEach((c) => (c.topics || []).forEach((t) => {
    const k = t.replace(/^#/, "");
    topicCount.set(k, (topicCount.get(k) || 0) + 1);
  }));

  // 主题标注：按「第一个主题」归类卡片，取卡片最多的若干主题做引线标注。
  // 不固定枝数——树冠的茂密度由「全部卡片」决定，标注只是给主要主题点题。
  const byTopic = new Map();
  cards.forEach((c) => {
    const t = (c.topics && c.topics[0]) ? c.topics[0].replace(/^#/, "") : "未分类";
    if (!byTopic.has(t)) byTopic.set(t, []);
    byTopic.get(t).push(c);
  });
  const reflectionsFor = (name) =>
    reflections.filter((r) => (r.text || "").includes(name)).length;
  const branches = [...byTopic.entries()]
    .map(([name, cs]) => ({ name, count: cs.length, reflections: reflectionsFor(name) }))
    .sort((a, b) => b.count - a.count)
    .slice(0, 8);

  const byDay = {};
  cards.forEach((c) => { if (c.date) byDay[c.date] = (byDay[c.date] || 0) + 1; });
  const days = Object.keys(byDay).sort();
  let total = 0;
  const growth = days.map((d) => ({ date: d, cards: byDay[d], total: (total += byDay[d]) }));

  return {
    cards, reflections, resolvedGaps, branches,
    growth, activeDays: days.length,
    fruitTotal: resolvedGaps.length + reflections.length,
    stats: { cards: cards.length, reflections: reflections.length, topics: topicCount.size, links: knowledgeLinks },
  };
}

function renderGrowthDashboard() {
  const box = $("#growth-dashboard");
  if (!box) return;
  const m = growthModel(growthRange);
  _harvest = recentHarvest(m);
  box.innerHTML = growthDashboardMarkup(m, _harvest);
  const sel = $("#gd-range");
  if (sel) sel.onchange = () => { growthRange = sel.value; renderGrowthDashboard(); };
  $$("#growth-dashboard .ov-cell").forEach((el) => { el.onclick = () => statJump(KPI_JUMP[el.dataset.kpi]); });
  $$("#growth-dashboard .harvest-item").forEach((el) => {
    el.onclick = () => { const it = _harvest[+el.dataset.hv]; if (it) (it.go.card ? openCardDetail(it.go.card) : statJump(it.go)); };
  });
}

function growthDashboardMarkup(m, harvest) {
  const treeArea = m.cards.length
    ? growthTreeMarkup(m)
    : '<div class="muted-block">这个时间段还没有记录。换个时间范围，或去「对话」沉淀几次。</div>';
  return `
  <div class="growth-dash">
    <section class="panel gd-main">
      <div class="gd-head">
        <div>
          <h2 class="gd-title">成长之树</h2>
          <div class="gd-sub">你的知识在时间中生长，思考在沉淀中开花</div>
        </div>
        <div class="gd-filter">
          <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="5" width="17" height="15" rx="2"/><line x1="3.5" y1="9.5" x2="20.5" y2="9.5"/><line x1="8" y1="3" x2="8" y2="6.5"/><line x1="16" y1="3" x2="16" y2="6.5"/></svg>
          <select id="gd-range">${GROWTH_RANGES.map(([v, l]) => `<option value="${v}"${v === growthRange ? " selected" : ""}>${l}</option>`).join("")}</select>
        </div>
      </div>
      <div class="gd-canvas">${treeArea}</div>
      ${growthTimelineMarkup(m)}
    </section>
    <aside class="gd-rail">
      <div class="panel gd-card"><h3 class="gd-h3">成长总览</h3>${growthOverviewMarkup(m)}</div>
      <div class="panel gd-card"><h3 class="gd-h3">最新收获</h3>${recentHarvestMarkup(harvest)}</div>
      <div class="panel gd-card"><h3 class="gd-h3">成长趋势</h3>${growthTrendMarkup(m)}</div>
    </aside>
  </div>`;
}

function growthOverviewMarkup(m) {
  const items = [
    ["总卡片数", m.stats.cards, "cards"],
    ["反思记录", m.stats.reflections, "reflections"],
    ["主题分支", m.stats.topics, "topics"],
    ["知识连接", m.stats.links, "links"],
  ];
  return `<div class="ov-grid">${items.map(([l, n, k]) =>
    `<button class="ov-cell" data-kpi="${k}"><div class="ov-num">${n}</div><div class="ov-label">${l}</div></button>`).join("")}</div>`;
}

// 最新收获：已解决缺口 + 反思 + 最近卡片，按日期倒序取前 4，可点击跳转。
function recentHarvest(m) {
  const items = [];
  m.resolvedGaps.forEach((g) =>
    items.push({ date: g.resolved_at || "", kind: "gap", text: `解决了「${g.text}」的困惑`, topic: "", go: { view: "today" } }));
  const allRefs = (kb && kb.reflections) || [];
  m.reflections.forEach((r) =>
    items.push({ date: r.date || "", kind: "reflect", text: `写下第 ${allRefs.indexOf(r) + 1} 次成长反思`, topic: "", go: { view: "reflections" } }));
  m.cards.slice().sort((a, b) => (a.date < b.date ? 1 : -1)).slice(0, 6).forEach((c) =>
    items.push({ date: c.date || "", kind: "card", text: `记下「${c.title}」`, topic: (c.topics && c.topics[0]) ? c.topics[0].replace(/^#/, "") : "", go: { card: c.id } }));
  items.sort((a, b) => (a.date < b.date ? 1 : a.date > b.date ? -1 : 0));
  return items.slice(0, 4);
}

function recentHarvestMarkup(items) {
  if (!items.length) return '<div class="muted-mini">沉淀更多对话，这里会显示你的最新收获。</div>';
  return `<div class="harvest-list">${items.map((it, i) => `
    <button class="harvest-item" data-hv="${i}">
      <span class="hv-dot hv-${it.kind}">${HARVEST_GLYPH[it.kind]}</span>
      <span class="hv-body">
        <span class="hv-text">${esc(it.text)}</span>
        <span class="hv-meta">${esc(daysAgoLabel(it.date))}${it.topic ? " · " + esc(it.topic) : ""}</span>
      </span>
    </button>`).join("")}</div>`;
}

// 成长趋势：过滤范围内的累计卡片数折线 + 面积。
function growthTrendMarkup(m) {
  const g = m.growth;
  if (!g.length) return '<div class="muted-mini">还没有足够的数据画出趋势。</div>';
  const W = 248, H = 76, pad = 5;
  const max = g[g.length - 1].total || 1, n = g.length;
  const xx = (i) => pad + (W - 2 * pad) * (n > 1 ? i / (n - 1) : 0.5);
  const yy = (v) => H - pad - (H - 2 * pad) * (v / max);
  const pts = g.map((d, i) => [+xx(i).toFixed(1), +yy(d.total).toFixed(1)]);
  const line = pts.map((p, i) => (i ? "L" : "M") + p[0] + " " + p[1]).join(" ");
  const area = `M${pts[0][0]} ${H - pad} ` + pts.map((p) => "L" + p[0] + " " + p[1]).join(" ") + ` L${pts[n - 1][0]} ${H - pad} Z`;
  const last = pts[n - 1];
  const delta = g.length > 1 ? g[g.length - 1].total - g[0].total + g[0].cards : g[0].cards;
  return `
    <svg class="trend-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="成长趋势">
      <defs><linearGradient id="trendFill" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#2f5d50" stop-opacity="0.22"/><stop offset="100%" stop-color="#2f5d50" stop-opacity="0"/>
      </linearGradient></defs>
      <path d="${area}" fill="url(#trendFill)"/>
      <path d="${line}" fill="none" stroke="#2f5d50" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
      <circle cx="${last[0]}" cy="${last[1]}" r="3" fill="#2f5d50"/>
    </svg>
    <div class="trend-foot"><span>累计 <b>${max}</b> 张</span><span class="trend-up">＋${delta} 张沉淀</span></div>`;
}

// 年轮时间轴：按时间跨度自动选择「年 / 月 / 日」粒度，每个时段一圈年轮 + 末尾「未来」。
function growthRings(m) {
  const dates = m.cards.map((c) => c.date).filter(Boolean).sort();
  if (!dates.length) return { grain: "day", rings: [] };
  const first = dates[0], last = dates[dates.length - 1];
  const months = new Set(m.cards.map((c) => c.date.slice(0, 7)));
  let keyOf, labelOf;
  if (+last.slice(0, 4) - +first.slice(0, 4) >= 2) { keyOf = (d) => d.slice(0, 4); labelOf = (k) => k; }
  else if (months.size > 1) { keyOf = (d) => d.slice(0, 7); labelOf = (k) => k.slice(0, 4) + " · " + k.slice(5, 7); }
  else { keyOf = (d) => d; labelOf = (k) => k.slice(5).replace("-", "/"); }
  const bucket = new Map();
  m.cards.forEach((c) => { const k = keyOf(c.date); bucket.set(k, (bucket.get(k) || 0) + 1); });
  const rings = [...bucket.entries()].sort((a, b) => (a[0] < b[0] ? -1 : 1)).map(([k, v]) => ({ label: labelOf(k), count: v }));
  return { rings };
}

function ringSvg(count, future) {
  const n = Math.max(2, Math.min((count || 0) + 1, 6));
  let e = "";
  for (let i = 0; i < n; i++) {
    const r = (6 + 13 * (i + 1) / n).toFixed(1);
    e += `<circle cx="20" cy="20" r="${r}" fill="none" stroke="${future ? "#cabfa8" : "#b89b6f"}" stroke-width="${i === 0 ? 1.3 : 0.8}" opacity="${(0.45 + 0.45 * i / n).toFixed(2)}"/>`;
  }
  return `<svg viewBox="0 0 40 40" class="ring-svg${future ? " ring-future" : ""}"><circle cx="20" cy="20" r="2.4" fill="${future ? "#b9ad95" : "#9c7d4f"}"/>${e}</svg>`;
}

function growthTimelineMarkup(m) {
  if (!m.cards.length) return "";
  const { rings } = growthRings(m);
  const dates = m.cards.map((c) => c.date).filter(Boolean).sort();
  const cells = rings.map((r, i) => `
    <div class="ring-cell${i === rings.length - 1 ? " ring-current" : ""}">
      ${ringSvg(r.count, false)}
      <div class="ring-label">${esc(r.label)}</div>
      <div class="ring-count">${r.count} 张</div>
    </div>`).join("");
  const future = `<div class="ring-cell ring-fade">${ringSvg(0, true)}<div class="ring-label">未来</div><div class="ring-count">生长中</div></div>`;
  const height = (10 + m.cards.length * 0.9).toFixed(1);
  return `
    <div class="growth-timeline">
      <div class="gt-rail-title">时间沉淀</div>
      <div class="gt-rings">${cells}${future}</div>
      <div class="gt-metrics">
        <span>树干高度 <b>${height} cm</b></span><i></i>
        <span>沉淀时间 <b>${humanSpan(dates[0], dates[dates.length - 1])}</b></span><i></i>
        <span>年轮数 <b>${rings.length}</b></span>
      </div>
    </div>`;
}

// 相对时间（今天 / N 天前 / N 周前 …），用真实当天日期计算。
function daysAgoLabel(dateStr) {
  if (!dateStr) return "";
  const d = new Date(dateStr + "T00:00:00"), now = new Date(); now.setHours(0, 0, 0, 0);
  const diff = Math.round((now - d) / 86400000);
  if (diff <= 0) return "今天";
  if (diff === 1) return "昨天";
  if (diff < 7) return diff + " 天前";
  if (diff < 30) return Math.floor(diff / 7) + " 周前";
  if (diff < 365) return Math.floor(diff / 30) + " 个月前";
  return Math.floor(diff / 365) + " 年前";
}

// 人类可读的时间跨度（沉淀时间）。
function humanSpan(first, last) {
  if (!first) return "—";
  const a = new Date(first + "T00:00:00"), b = new Date((last || first) + "T00:00:00");
  const days = Math.round((b - a) / 86400000) + 1;
  if (days < 31) return days + " 天";
  const mo = Math.round(days / 30);
  if (mo < 12) return mo + " 个月";
  const y = Math.floor(mo / 12), rem = mo % 12;
  return y + " 年" + (rem ? " " + rem + " 个月" : "");
}

// 一片叶团的柔光径向渐变（中心实、边缘透明），多团叠加即成画意树冠。
function folGrad(id, color) {
  return `<radialGradient id="${id}" cx="42%" cy="36%" r="64%"><stop offset="0%" stop-color="${color}" stop-opacity="0.95"/><stop offset="62%" stop-color="${color}" stop-opacity="0.6"/><stop offset="100%" stop-color="${color}" stop-opacity="0"/></radialGradient>`;
}

// 生成成长之树的 SVG：一棵随知识增多而愈发茂密的橡树。
// 树冠由大量半透明叶团叠加（卡片越多越密）· 枝干自然分叉钻入冠中 ·
// 红果 = 已解决缺口 + 反思 · 地平线下是舒展的根系（知识根基）·
// 主题以引线标注在两侧——树本身不再是「N 根贴标签的枝」，而是一整片生长的冠。
function growthTreeMarkup(m) {
  m = m || growthModel("all");
  const cards = m.cards;
  if (!cards.length) return '<div class="muted-block">多沉淀几次，这里会长出你的知识之树。</div>';

  const branches = m.branches;          // 主要主题（name / count / reflections）
  const fruitTotal = m.fruitTotal;      // 已解决缺口 + 反思
  const nCards = cards.length;

  // 稳定伪随机：树形有机但每次一致
  let s = ((nCards * 17 + branches.length * 101 + (m.activeDays || 1) * 7 + 13) >>> 0) || 1;
  const rnd = () => { s = (s * 1664525 + 1013904223) >>> 0; return s / 4294967296; };
  const f = (n) => (+n).toFixed(1);

  const VW = 760, VH = 640, baseX = 380, groundY = 432;
  const lush = Math.min(1, nCards / 90);                 // 0..1 茂密度
  const RX = 142 + lush * 58, RY = 118 + lush * 50;       // 树冠半径（随内容铺开）
  const canopyCX = baseX, canopyCY = 214 - lush * 22;
  const trunkTopY = canopyCY + RY * 0.46;                 // 树干进入树冠处

  const bg = [], roots = [], wood = [], back = [], mid = [], front = [], apples = [], links = [], labelTxt = [];
  const fade = (d) => `class="tg-fade" style="animation-delay:${f(d)}s"`;
  const grow = (d) => `class="tg-grow" pathLength="1" style="animation-delay:${f(d)}s"`;

  // 暖光晕 + 地下土层 + 地面
  bg.push(`<ellipse ${fade(0)} cx="${baseX}" cy="248" rx="340" ry="300" fill="url(#tgHalo)"/>`);
  bg.push(`<rect ${fade(0.05)} x="0" y="${groundY}" width="${VW}" height="${VH - groundY}" fill="url(#tgSoil)"/>`);
  bg.push(`<ellipse ${fade(0.05)} cx="${baseX}" cy="${groundY + 4}" rx="172" ry="15" fill="rgba(72,58,42,0.16)"/>`);
  bg.push(`<line ${fade(0.05)} x1="48" y1="${groundY}" x2="${VW - 48}" y2="${groundY}" stroke="#cdbb98" stroke-width="1.4"/>`);

  // 根系：地平线下，舒展对称于树冠
  const nRoot = 5;
  for (let i = 0; i < nRoot; i++) {
    const dir = nRoot === 1 ? 0 : (i / (nRoot - 1) - 0.5) * 2;     // -1..1
    const ex = baseX + dir * (60 + Math.abs(dir) * 148 + rnd() * 18);
    const ey = groundY + 66 + (1 - Math.abs(dir)) * 92 + rnd() * 16;
    const mx = baseX + dir * 46, my = groundY + 38 + rnd() * 12;
    roots.push(`<path ${grow(0.1 + i * 0.05)} d="M${f(baseX + dir * 12)} ${groundY - 2} Q ${f(mx)} ${f(my)} ${f(ex)} ${f(ey)}" stroke="#6f5436" stroke-width="${f(10 - Math.abs(dir) * 4)}" fill="none" stroke-linecap="round"/>`);
    roots.push(`<path ${grow(0.3 + i * 0.05)} d="M${f(ex)} ${f(ey)} q ${f(dir * 12)} 14 ${f(dir * 18)} 22" stroke="#6f5436" stroke-width="2" fill="none" stroke-linecap="round" opacity="0.65"/>`);
  }

  // 树干 + 树皮纹理
  const bh = 30, th = 12;
  const trunkD = `M${baseX - bh} ${groundY} C ${baseX - bh + 3} ${groundY - 80} ${baseX - th - 5} ${f(trunkTopY + 70)} ${baseX - th} ${f(trunkTopY)} L ${baseX + th} ${f(trunkTopY)} C ${baseX + th + 5} ${f(trunkTopY + 70)} ${baseX + bh - 3} ${groundY - 80} ${baseX + bh} ${groundY} Z`;
  wood.push(`<path ${fade(0.18)} d="${trunkD}" fill="url(#tgBark)" stroke="#5a4226" stroke-width="1.6" stroke-linejoin="round"/>`);
  for (let i = 0; i < 4; i++) {
    const fx = baseX - bh * 0.55 + i * (bh * 1.1 / 3), k = (fx - baseX) / bh;
    wood.push(`<path ${grow(0.26 + i * 0.04)} d="M${f(fx)} ${groundY - 8} C ${f(fx + 3)} ${groundY - 90} ${f(baseX + k * th + 2)} ${f(trunkTopY + 60)} ${f(baseX + k * th)} ${f(trunkTopY + 10)}" stroke="#5a4226" stroke-width="0.9" fill="none" stroke-linecap="round" opacity="0.38"/>`);
  }
  // 主枝：从树干顶端分叉钻入树冠（不固定枝数，仅作骨架）
  [[-0.52, 0.26], [0.5, 0.2], [-0.2, -0.12], [0.24, -0.22], [0.02, 0.46]].forEach(([bx, by], i) => {
    const tx = canopyCX + bx * RX, ty = canopyCY + by * RY;
    const c1x = baseX + bx * RX * 0.28, c1y = trunkTopY - 4;
    const c2x = baseX + bx * RX * 0.7, c2y = ty + 28;
    wood.push(`<path ${grow(0.34 + i * 0.05)} d="M${f(baseX + bx * 6)} ${f(trunkTopY + 6)} C ${f(c1x)} ${f(c1y)} ${f(c2x)} ${f(c2y)} ${f(tx)} ${f(ty)}" stroke="#6a4f30" stroke-width="${f(13 - i * 1.6)}" fill="none" stroke-linecap="round"/>`);
  });
  // 草
  for (let i = 0; i < 9; i++) {
    const gx = baseX - 66 + i * 16 + rnd() * 5, gh = 8 + rnd() * 9, sw = (rnd() - 0.5) * 5;
    wood.push(`<path ${grow(0.5 + i * 0.02)} d="M${f(gx)} ${groundY} q 2 ${f(-gh * 0.6)} ${f(sw)} ${f(-gh)}" stroke="#5d8a55" stroke-width="1.3" fill="none" stroke-linecap="round" opacity="0.7"/>`);
  }

  // 树冠：多层半透明叶团，数量随卡片数增长 → 内容越多越茂密
  const cap = (a, b) => Math.min(a, Math.round(b));
  const layer = (arr, count, rMin, rMax, grad, op, spread, dy, d0) => {
    for (let i = 0; i < count; i++) {
      const a = rnd() * Math.PI * 2, rad = Math.pow(rnd(), 0.68);
      const px = canopyCX + Math.cos(a) * RX * spread * rad;
      const py = canopyCY + dy + Math.sin(a) * RY * spread * rad;
      const pr = rMin + rnd() * (rMax - rMin);
      arr.push(`<circle class="tg-fade" cx="${f(px)}" cy="${f(py)}" r="${f(pr)}" fill="url(#${grad})" fill-opacity="${op}" style="animation-delay:${f(d0 + i * 0.004)}s"/>`);
    }
  };
  layer(back,  cap(58, 12 + nCards * 0.55), 28, 48, "tgFolBack", 0.5,  1.04, -6,  0.42);
  layer(mid,   cap(78, 16 + nCards * 0.72), 22, 40, "tgFolMid",  0.55, 0.95,  2,  0.5);
  layer(front, cap(60, 11 + nCards * 0.5),  16, 32, "tgFolLite", 0.6,  0.84,  6,  0.58);
  layer(front, cap(24, 5 + nCards * 0.22),  12, 22, "tgFolTop",  0.7,  0.66, -12, 0.66);
  layer(front, cap(12, 2 + nCards * 0.08),  11, 19, "tgFolWarm", 0.5,  0.82,  0,  0.7);

  // 红果 = 已解决缺口 + 反思
  const drawn = Math.min(fruitTotal, 16);
  for (let i = 0; i < drawn; i++) {
    const a = rnd() * Math.PI * 2, rad = 0.25 + rnd() * 0.66;
    const fx = canopyCX + Math.cos(a) * RX * 0.78 * rad;
    const fy = canopyCY + 8 + Math.sin(a) * RY * 0.74 * rad;
    const fr = 5.4, d0 = 0.8 + i * 0.05;
    apples.push(`<path ${grow(d0)} d="M${f(fx)} ${f(fy - fr - 6)} q ${f((rnd() - 0.5) * 6)} 3 0 ${f(fr + 4)}" stroke="#6a4f30" stroke-width="1.1" fill="none" stroke-linecap="round"/>`);
    apples.push(`<circle ${fade(d0 + 0.05)} cx="${f(fx)}" cy="${f(fy)}" r="${fr}" fill="url(#tgFruit)" filter="url(#tgFruitSh)"/>`);
    apples.push(`<circle ${fade(d0 + 0.1)} cx="${f(fx - 1.7)}" cy="${f(fy - 1.9)}" r="1.7" fill="#fff" fill-opacity="0.6"/>`);
  }

  // 主题标注：两侧引线点向树冠（密度由全部卡片决定，标注只是点题，不限定枝数）
  const labels = branches.map((b, i) => {
    const side = i % 2 === 0 ? -1 : 1;
    return { name: b.name, count: b.count, reflections: b.reflections || 0, side,
      x: canopyCX + side * RX * 0.74, y: canopyCY + (rnd() - 0.5) * RY * 0.9 };
  });
  const labY = (arr) => {
    const top = 96, bot = 366, n = arr.length;
    arr.sort((p, q) => p.y - q.y);
    arr.forEach((l, i) => { l.ly = n > 1 ? top + (bot - top) * i / (n - 1) : (top + bot) / 2; });
  };
  const left = labels.filter((l) => l.side < 0), right = labels.filter((l) => l.side > 0);
  labY(left); labY(right);
  const LX = 142, RXp = VW - 142, dL = 0.92;
  const emit = (l, colX, anchor) => {
    const sx = anchor === "end" ? colX + 8 : colX - 8, cdx = (l.x - sx) * 0.5;
    links.push(`<path class="tg-link tg-grow" pathLength="1" d="M${sx} ${f(l.ly)} C ${f(sx + cdx)} ${f(l.ly)} ${f(l.x - cdx)} ${f(l.y)} ${f(l.x)} ${f(l.y)}" fill="none" stroke="#c4b696" stroke-width="0.9" style="animation-delay:${f(dL)}s"/>`);
    links.push(`<circle class="tg-fade" cx="${f(l.x)}" cy="${f(l.y)}" r="2.4" fill="#8a6a44" style="animation-delay:${f(dL + 0.2)}s"/>`);
    const meta = `${l.count} 张卡片${l.reflections ? " · " + l.reflections + " 个反思" : ""}`;
    labelTxt.push(`<text class="tree-label tg-fade" x="${colX}" y="${f(l.ly - 3)}" text-anchor="${anchor}" style="animation-delay:${f(dL + 0.15)}s"><tspan class="tree-lname" x="${colX}">${esc(l.name)}</tspan><tspan class="tree-lmeta" x="${colX}" dy="16">${esc(meta)}</tspan></text>`);
  };
  left.forEach((l) => emit(l, LX, "end"));
  right.forEach((l) => emit(l, RXp, "start"));

  // 知识根基（坐落在树干基部、地平线上）
  const noteY = groundY + 1;
  const note = `<g class="tg-fade tree-root-note" style="animation-delay:0.6s"><rect x="${baseX - 80}" y="${noteY - 17}" width="160" height="40" rx="11" fill="#fbf7ef" fill-opacity="0.95" stroke="#d8c8ab" stroke-width="1"/><text class="tree-root-title" x="${baseX}" y="${noteY}" text-anchor="middle">知识根基</text><text class="tree-root-sub" x="${baseX}" y="${noteY + 15}" text-anchor="middle">所有知识的连接与沉淀</text></g>`;

  const defs = `<defs><radialGradient id="tgHalo" cx="50%" cy="32%" r="65%"><stop offset="0%" stop-color="#fff6e2" stop-opacity="0.9"/><stop offset="100%" stop-color="#fff6e2" stop-opacity="0"/></radialGradient><linearGradient id="tgSoil" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#cdb389" stop-opacity="0.5"/><stop offset="22%" stop-color="#b79a6e" stop-opacity="0.32"/><stop offset="100%" stop-color="#8c6f49" stop-opacity="0.05"/></linearGradient><linearGradient id="tgBark" x1="0" y1="0" x2="1" y2="0"><stop offset="0%" stop-color="#7a5a37"/><stop offset="42%" stop-color="#b08f5f"/><stop offset="100%" stop-color="#5f4528"/></linearGradient>${folGrad("tgFolBack", "#2f5d50")}${folGrad("tgFolMid", "#4e7d5a")}${folGrad("tgFolLite", "#6f9456")}${folGrad("tgFolTop", "#9fb878")}${folGrad("tgFolWarm", "#c89a52")}<radialGradient id="tgFruit" cx="36%" cy="32%" r="72%"><stop offset="0%" stop-color="#c8536a"/><stop offset="55%" stop-color="#9c2f3f"/><stop offset="100%" stop-color="#6f1f2a"/></radialGradient><filter id="tgFruitSh" x="-50%" y="-50%" width="200%" height="200%"><feDropShadow dx="0.5" dy="1.3" stdDeviation="0.9" flood-color="#3a1a1f" flood-opacity="0.35"/></filter></defs>`;

  return `
    <svg class="tree-svg" viewBox="0 0 ${VW} ${VH}" role="img" aria-label="知识成长之树">
      ${defs}
      ${bg.join("")}
      ${roots.join("")}
      ${wood.join("")}
      ${back.join("")}${mid.join("")}${front.join("")}
      ${apples.join("")}
      ${note}
      ${links.join("")}
      ${labelTxt.join("")}
    </svg>`;
}

function renderTopics() {
  const ts = kb._topics || [];
  const box = $("#topic-map");
  if (!ts.length) { box.innerHTML = '<div class="muted-block">还没有主题。</div>'; return; }
  box.innerHTML = ts.map((t) =>
    `<div class="topic-bubble ${topicFilter === t.name ? "active" : ""}" data-topic="${esc(t.name)}">${esc(t.name)}<span class="c">${t.count}</span></div>`
  ).join("");
  $$("#topic-map .topic-bubble").forEach((b) => {
    b.onclick = () => { topicFilter = (topicFilter === b.dataset.topic) ? null : b.dataset.topic; renderTopics(); renderCards(); };
  });
}

function renderCards() {
  let cards = (kb.cards || []).slice().reverse();
  if (topicFilter) cards = cards.filter((c) => (c.topics || []).includes(topicFilter));
  if (knowledgeQuery) {
    cards = cards.filter((c) => [c.title, c.core, c.why, c.extend, ...(c.topics || [])].join(" ").toLowerCase().includes(knowledgeQuery));
  }
  const filters = [topicFilter ? `主题：${topicFilter}` : "", knowledgeQuery ? `搜索：${knowledgeQuery}` : ""].filter(Boolean);
  $("#cards-count").textContent = filters.length ? `· ${filters.join(" · ")}（${cards.length}）` : `共 ${cards.length} 张`;
  const wall = $("#cards-wall");
  if (!cards.length) {
    wall.innerHTML = filters.length
      ? '<div class="muted-block">没有符合当前搜索或主题的认知。</div>'
      : '<div class="muted-block">还没有卡片。去「对话」聊点东西，然后点「沉淀本次对话」。</div>';
    return;
  }
  wall.innerHTML = cards.map((c) => {
    const en = c.english && c.english.term ? `<div class="en">${esc(c.english.term)} — ${esc(c.english.def || "")}</div>` : "";
    const tags = (c.topics || []).map((t) => `<span class="tag">${esc(t)}</span>`).join("");
    return `<div class="card" data-id="${c.id}">
      <div class="card-title">${esc(c.title)}</div>
      <div class="card-core">${esc(c.core)}</div>
      ${en}<div class="topics">${tags}</div>
      <div class="card-meta">${esc(c.date)} · 点击看详情</div>
    </div>`;
  }).join("");
  $$("#cards-wall .card").forEach((el) => { el.onclick = () => openCardDetail(el.dataset.id); });
}

// ---------- 统一找回：认知 / 行动 / 证据 / 问题 ----------
const KNOWLEDGE_RESULT_LABELS = {
  card: "认知",
  action: "行动",
  evidence: "完成证据",
  gap: "问题",
};

function normalizeSearchText(value) {
  return String(value || "").replace(/\s+/g, " ").trim().toLowerCase();
}

function searchSnippet(parts, query) {
  const full = parts.filter(Boolean).join(" · ").replace(/\s+/g, " ").trim();
  if (!full) return "暂无补充内容";
  const token = normalizeSearchText(query).split(/\s+/).find(Boolean);
  const index = token ? full.toLowerCase().indexOf(token) : -1;
  const start = index > 24 ? index - 24 : 0;
  const end = Math.min(full.length, start + 96);
  return `${start ? "…" : ""}${full.slice(start, end)}${end < full.length ? "…" : ""}`;
}

function knowledgeSearchItems() {
  if (!kb) return [];
  const items = [];
  (kb.cards || []).forEach((card) => {
    const topics = card.topics || [];
    const fields = [
      card.title, card.core, card.why, card.extend, card.date, ...topics,
      card.english && card.english.term, card.english && card.english.def,
    ];
    items.push({
      kind: "card", targetId: card.id, title: card.title || "未命名认知",
      date: card.date || "", meta: [card.date, topics.join(" ")].filter(Boolean).join(" · "),
      fields, searchText: normalizeSearchText(["认知", ...fields].join(" ")),
    });
  });
  (kb.actions || []).forEach((action) => {
    const status = action.status === "done" ? "已完成" : action.status === "active" ? "进行中" : "已归档";
    const fields = [
      action.title, action.why, action.first_step, action.done_when, action.created_at,
      action.completed_at, action.due_date, status, actionTypeLabel(action.type), actionSourceLabel(action),
    ];
    items.push({
      kind: "action", targetId: action.id, title: action.title || "未命名行动",
      date: action.completed_at || action.due_date || action.created_at || "",
      meta: [status, actionTypeLabel(action.type), action.completed_at || action.due_date || action.created_at].filter(Boolean).join(" · "),
      fields, searchText: normalizeSearchText(["行动", ...fields].join(" ")),
    });
    (action.evidence || []).forEach((evidence) => {
      const text = typeof evidence === "string" ? evidence : evidence.text;
      const date = typeof evidence === "string" ? action.completed_at : evidence.date;
      const learning = typeof evidence === "string" ? "" : evidence.learning;
      const evidenceFields = [text, learning, date, action.title, actionTypeLabel(action.type), "已完成"];
      items.push({
        kind: "evidence", targetId: action.id, title: `完成证据 · ${action.title || "未命名行动"}`,
        date: date || action.completed_at || "", meta: [date || action.completed_at, actionTypeLabel(action.type)].filter(Boolean).join(" · "),
        fields: evidenceFields, searchText: normalizeSearchText(["完成证据", ...evidenceFields].join(" ")),
      });
    });
  });
  (kb.gaps || []).forEach((gap) => {
    const status = gap.status === "resolved" ? "已解决" : "待解决";
    const fields = [gap.text, gap.direction, gap.source, gap.resolved_at, status];
    items.push({
      kind: "gap", targetId: gap.id, title: gap.text || "未命名问题",
      date: gap.resolved_at || gap.source || "", meta: [status, gap.resolved_at || gap.source].filter(Boolean).join(" · "),
      fields, searchText: normalizeSearchText(["问题", "缺口", ...fields].join(" ")),
    });
  });
  return items.sort((left, right) => (right.date || "").localeCompare(left.date || ""));
}

function jumpToTodayEntity(kind, targetId) {
  const cardModal = $("#card-modal");
  if (cardModal) cardModal.classList.add("hidden");
  const todayButton = [...$$("#nav button")].find((button) => button.dataset.view === "today");
  if (todayButton) todayButton.click();
  window.setTimeout(() => {
    const attribute = kind === "gap" ? "gapId" : "actionId";
    const candidates = kind === "gap"
      ? [...$$("#view-today [data-gap-id]")]
      : [...$$("#view-today [data-action-id]")];
    const target = candidates.find((element) => element.dataset[attribute] === targetId);
    if (!target) return;
    target.scrollIntoView({ behavior: "smooth", block: "center" });
    target.classList.add("search-target");
    window.setTimeout(() => target.classList.remove("search-target"), 1900);
  }, 180);
}

function openKnowledgeSearchResult(kind, targetId) {
  if (kind === "card") {
    openCardDetail(targetId);
    return;
  }
  jumpToTodayEntity(kind, targetId);
}

function renderKnowledgeSearch() {
  const host = $("#knowledge-search-results");
  const summary = $("#knowledge-search-summary");
  if (!host || !summary || !kb) return;
  const query = normalizeSearchText(unifiedKnowledgeQuery);
  const tokens = query.split(/\s+/).filter(Boolean);
  if (!tokens.length && knowledgeSearchType === "all") {
    summary.textContent = "";
    host.innerHTML = '<div class="knowledge-search-empty">输入一个词，找回散落在认知、行动、证据和问题里的记录。</div>';
    return;
  }
  const matches = knowledgeSearchItems().filter((item) =>
    (knowledgeSearchType === "all" || item.kind === knowledgeSearchType)
    && tokens.every((token) => item.searchText.includes(token)));
  summary.textContent = `${matches.length} 条结果`;
  if (!matches.length) {
    host.innerHTML = '<div class="knowledge-search-empty">没有找到。可以换一个关键词，或只按内容类型查看。</div>';
    return;
  }
  host.innerHTML = matches.slice(0, 30).map((item) => `
    <button type="button" class="knowledge-result" data-kind="${item.kind}" data-target-id="${escAttr(item.targetId)}">
      <span class="knowledge-result-kind">${KNOWLEDGE_RESULT_LABELS[item.kind]}</span>
      <span class="knowledge-result-main">
        <strong>${esc(item.title)}</strong>
        <p>${esc(searchSnippet(item.fields, query))}</p>
      </span>
      <span class="knowledge-result-meta">${esc(item.meta || "")}</span>
    </button>`).join("");
  $$(".knowledge-result").forEach((button) => {
    button.onclick = () => openKnowledgeSearchResult(button.dataset.kind, button.dataset.targetId);
  });
}

const unifiedKnowledgeInput = $("#knowledge-query");
if (unifiedKnowledgeInput) {
  unifiedKnowledgeInput.oninput = () => {
    unifiedKnowledgeQuery = unifiedKnowledgeInput.value;
    renderKnowledgeSearch();
  };
}
const unifiedKnowledgeKind = $("#knowledge-kind");
if (unifiedKnowledgeKind) {
  unifiedKnowledgeKind.onchange = () => {
    knowledgeSearchType = unifiedKnowledgeKind.value;
    renderKnowledgeSearch();
  };
}

// 卡片详情
function openCardDetail(id) {
  const c = (kb.cards || []).find((x) => x.id === id);
  if (!c) return;
  const linkedActions = (kb.actions || []).filter((action) =>
    action.source_type === "card" && action.source_id === id && action.status !== "archived");
  const linked = linkedActions.length > 0;
  const eng = c.english && c.english.term
    ? `<div class="cd-en"><span class="cd-en-term">${esc(c.english.term)}</span> — ${esc(c.english.def || "")}</div>` : "";
  const tags = (c.topics || []).map((t) => `<span class="tag">${esc(t)}</span>`).join("");
  const chain = linkedActions.length ? `
    <div class="cd-section source-chain">
      <div class="cd-label">后续行动与证据</div>
      <div class="source-chain-list">
        ${linkedActions.map((action) => {
          const evidence = (action.evidence || []).slice(-1)[0];
          const evidenceText = evidence && (typeof evidence === "string" ? evidence : evidence.text);
          const learning = evidence && typeof evidence !== "string" ? evidence.learning : "";
          return `
            <article class="source-chain-item">
              <div>
                <span class="source-chain-status ${escAttr(action.status || "active")}">${esc(actionStatusLabel(action))}</span>
                <strong>${esc(action.title || "未命名行动")}</strong>
                <p>${evidenceText ? `完成证据：${esc(evidenceText)}` : "尚无完成证据"}</p>
                ${learning ? `<p class="source-chain-learning">这次说明：${esc(learning)}</p>` : ""}
              </div>
              <button type="button" class="source-chain-open" data-action-id="${escAttr(action.id)}">查看行动</button>
            </article>`;
        }).join("")}
      </div>
    </div>` : "";
  $("#card-modal-body").innerHTML = `
    <div class="cd-date">${esc(c.date)}</div>
    <h2 class="cd-title">${esc(c.title)}</h2>
    <div class="topics" style="margin-bottom:16px">${tags}</div>
    <div class="cd-core">${esc(c.core)}</div>
    ${c.why ? `<div class="cd-section"><div class="cd-label">当时的困惑 / 场景</div><div class="cd-text">${esc(c.why)}</div></div>` : ""}
    ${c.extend ? `<div class="cd-section"><div class="cd-label">可延伸的方向</div><div class="cd-text">${esc(c.extend)}</div></div>` : ""}
    ${eng ? `<div class="cd-section"><div class="cd-label">英文术语</div>${eng}</div>` : ""}
    ${chain}
    <button id="card-to-action" class="btn ghost card-to-action" data-id="${escAttr(id)}"${linked ? " disabled" : ""}>${linked ? "已加入下一步" : "转成可验证的下一步"}</button>`;
  $("#card-to-action").onclick = () => convertCardToAction(id);
  $$("#card-modal-body .source-chain-open").forEach((button) => {
    button.onclick = () => jumpToTodayEntity("action", button.dataset.actionId);
  });
  $("#card-modal").classList.remove("hidden");
}

function renderGaps() {
  const open = (kb.gaps || []).filter((g) => g.status !== "resolved");
  const done = (kb.gaps || []).filter((g) => g.status === "resolved");

  $("#gaps-open-count").textContent = open.length || "";
  $("#gaps-done-count").textContent = done.length || "";

  // ---- 待解决：卡片网格 ----
  $("#gaps-open").innerHTML = open.length ? open.map((g) => {
    const action = (kb.actions || []).find((item) => item.id === g.action_id);
    const actionControl = action
      ? `<button type="button" class="gap-linked-action" data-action-id="${escAttr(action.id)}"
           title="${escAttr(action.title || "查看关联行动")}">${esc(actionStatusLabel(action))} · 查看行动 ↗</button>`
      : `<button class="gap-to-action" data-id="${escAttr(g.id)}">${g.action_id ? "已加入下一步" : "转成下一步"}</button>`;
    return `
      <div class="gap-card" data-gap-id="${escAttr(g.id)}">
        <div class="gap-card-text">${esc(g.text)}</div>
        <div class="gap-card-dir">${g.direction ? "↪ " + esc(g.direction) : ""}</div>
        <div class="gap-card-foot">
          <span class="gap-src">${esc(g.source || "")}</span>
          ${actionControl}
          <button class="gap-resolve" data-id="${escAttr(g.id)}" data-status="resolved">✓ 已解决</button>
        </div>
      </div>`;
  }).join("") : '<div class="muted-block">暂无待解决的缺口 —— 保持好奇 🌱</div>';

  // ---- 已解决：按月折叠归档 ----
  if (!done.length) {
    $("#gaps-done").innerHTML = '<div class="muted-block">还没有已解决的缺口</div>';
  } else {
    const groups = {};
    done.forEach((g) => {
      const ym = (g.resolved_at || "未知日期").slice(0, 7);
      (groups[ym] = groups[ym] || []).push(g);
    });
    const months = Object.keys(groups).sort().reverse();
    $("#gaps-done").innerHTML = months.map((ym, i) => {
      const list = groups[ym];
      const openCls = i === 0 ? " open" : "";
      const label = /^\d{4}-\d{2}$/.test(ym) ? `${ym.slice(0, 4)} 年 ${ym.slice(5)} 月` : ym;
      return `
      <div class="gap-month${openCls}">
        <button class="gap-month-head" data-ym="${esc(ym)}">
          <span class="gap-chev">▸</span>
          <span class="gap-month-label">${label}</span>
          <span class="gap-month-count">${list.length}</span>
        </button>
        <div class="gap-month-body"><div class="gap-month-inner">
          ${list.map((g) => {
            const action = (kb.actions || []).find((item) => item.id === g.action_id);
            return `
              <div class="gap-arc" data-gap-id="${escAttr(g.id)}">
                <span class="gap-arc-dot">✓</span>
                <span class="gap-arc-text" title="${escAttr(g.text)}">${esc(g.text)}</span>
                ${action ? `<button type="button" class="gap-archive-action" data-action-id="${escAttr(action.id)}" title="${escAttr(action.title || "查看关联行动")}">行动 ↗</button>` : ""}
                <span class="gap-arc-date">${esc((g.resolved_at || "").slice(5))}</span>
                <button class="gap-reopen" data-id="${escAttr(g.id)}" data-status="open" title="重新打开">↩</button>
              </div>`;
          }).join("")}
        </div></div>
      </div>`;
    }).join("");

    // 折叠交互
    $$("#gaps-done .gap-month-head").forEach((h) => {
      h.onclick = () => h.parentElement.classList.toggle("open");
    });
  }

  // 状态切换按钮
  $$("#view-today .gap-resolve, #view-today .gap-reopen").forEach((b) => {
    b.onclick = () => setGapStatus(b.dataset.id, b.dataset.status);
  });
  $$("#view-today .gap-to-action").forEach((button) => {
    button.onclick = () => convertGapToAction(button.dataset.id);
  });
  $$("#view-today .gap-linked-action, #view-today .gap-archive-action").forEach((button) => {
    button.onclick = () => jumpToTodayEntity("action", button.dataset.actionId);
  });
}
async function setGapStatus(id, status) {
  try {
    await fetch("/api/gap", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id, status }) });
    toast(status === "resolved" ? "已标记为已解决" : "已重新打开");
    loadKnowledge();
  } catch (e) { toast("操作失败：" + e); }
}

async function convertGapToAction(gapId) {
  try {
    const data = await (await fetch("/api/action/from-gap", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ gap_id: gapId }),
    })).json();
    if (!data.ok) { toast(data.error || "转换失败"); return; }
    toast(data.existing ? "这个缺口已经在下一步里" : "已转成行动，缺口会保留到你真正解决它");
    loadKnowledge();
  } catch (e) { toast("转换失败：" + e); }
}

async function convertCardToAction(cardId) {
  try {
    const data = await (await fetch("/api/action/from-card", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ card_id: cardId }),
    })).json();
    if (!data.ok) { toast(data.error || "转换失败"); return; }
    $("#card-modal").classList.add("hidden");
    toast(data.existing ? "这张认知已经有对应的下一步" : "已转成可验证的下一步");
    await loadKnowledge();
    const todayButton = [...$$("#nav button")].find((button) => button.dataset.view === "today");
    if (todayButton) todayButton.click();
  } catch (error) {
    toast("转换失败：" + error);
  }
}

function renderBooks() {
  const books = kb.reading_list || [];
  const box = $("#books-list");
  if (!books.length) { box.innerHTML = '<div class="muted-block">还没有书单。去「反思」生成今日反思，导师会为你挑书。</div>'; return; }
  const order = { "高": 0, "中": 1, "低": 2 };
  const isRead = (b) => b.status === "读完";
  const toRead = books.filter((b) => !isRead(b)).sort((a, b) => (order[a.priority] ?? 1) - (order[b.priority] ?? 1));
  const read = books.filter(isRead).sort((a, b) => (b.finished_at || "").localeCompare(a.finished_at || ""));

  const card = (b) => `
    <div class="book">
      <span class="b-prio ${esc(b.priority)}">${esc(b.priority || "")}</span>
      <div class="b-title">《${esc(b.title)}》</div>
      ${b.title_en ? `<div class="b-en">${esc(b.title_en)} · ${esc(b.author || "")}</div>` : (b.author ? `<div class="b-en">${esc(b.author)}</div>` : "")}
      ${b.why ? `<div class="b-why">${esc(b.why)}</div>` : ""}
      ${b.gain ? `<div class="b-gain">收获：${esc(b.gain)}</div>` : ""}
      <div class="b-foot"><button class="b-mark" data-title="${esc(b.title)}" data-status="读完">读完了 · 收进书架</button></div>
    </div>`;

  const spine = (b) => `
    <div class="shelf-book">
      <div class="sb-spine"></div>
      <div class="sb-check" aria-hidden="true">✓</div>
      <div class="sb-title">《${esc(b.title)}》</div>
      ${b.author ? `<div class="sb-author">${esc(b.author)}</div>` : ""}
      ${b.gain ? `<div class="sb-gain">${esc(b.gain)}</div>` : ""}
      <div class="sb-foot">
        <span class="sb-date">${b.finished_at ? "读于 " + esc(b.finished_at) : "已读"}</span>
        <button class="b-mark ghost" data-title="${esc(b.title)}" data-status="想读">移回想读</button>
      </div>
    </div>`;

  box.innerHTML = `
    <div class="books-stat">
      <span class="bs-num">${toRead.length}</span> 本想读
      <span class="bs-dot">·</span>
      <span class="bs-num done">${read.length}</span> 本已沉淀进书架
    </div>
    ${toRead.length
      ? toRead.map(card).join("")
      : '<div class="muted-block">想读清单已清空 ✨ 往下看看你读过的书。</div>'}
    ${read.length ? `
      <div class="shelf-head"><h2>读过的书 · 书架</h2><span class="hint">读完的会沉淀到这里，攒成你自己的一书架</span></div>
      <div class="shelf">${read.map(spine).join("")}</div>` : ""}
  `;

  $$("#books-list .b-mark").forEach((btn) => {
    btn.onclick = () => setBookStatus(btn.dataset.title, btn.dataset.status);
  });
}
async function setBookStatus(title, status) {
  try {
    await fetch("/api/book", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title, status }) });
    toast(status === "读完" ? "已收进书架 · 读过的书 +1" : "已移回想读");
    loadKnowledge();
  } catch (e) { toast("操作失败：" + e); }
}

function renderVocab() {
  const v = kb.english_vocab || [];
  const box = $("#vocab-list");
  if (!v.length) { box.innerHTML = '<div class="muted-block">还没有英文术语。沉淀对话时会自动积累。</div>'; return; }
  box.innerHTML = `<div class="panel"><table>
    <thead><tr><th>英文</th><th>释义</th><th>例句 / 语境</th><th>首次出现</th></tr></thead>
    <tbody>${v.slice().reverse().map((x) =>
      `<tr><td><span class="term">${esc(x.term)}</span></td><td>${esc(x.def)}</td><td>${esc(x.example || "")}</td><td>${esc(x.first_seen || "")}</td></tr>`
    ).join("")}</tbody></table></div>`;
}

function renderReflections() {
  renderReflectionReadiness();
  const refs = (kb.reflections || []).slice().reverse();
  const box = $("#reflections-list");
  if (!refs.length) {
    box.innerHTML = '<div class="muted-block">还没有反思。先看上方的时机提示；素材足够时，再让导师基于真实记录写第一次回顾。</div>';
    return;
  }
  box.innerHTML = refs.map((r, index) => {
    const stats = r.source_stats || {};
    const sourceCount = (stats.cards || 0) + (stats.evidence || 0) + (stats.gaps || 0) + (stats.actions || 0);
    const source = sourceCount
      ? `<div class="reflection-basis">本次依据 · ${reflectionStatsMarkup(stats)}</div>`
      : "";
    return `<article class="reflection${index === 0 ? " latest" : ""}">
      <div class="reflection-head">
        <div class="r-date">${esc(r.date)}</div>
        ${index === 0 ? '<span class="reflection-latest">最近一次</span>' : ""}
      </div>
      ${source}
      <div class="reflection-body">${esc(reflectionDisplayText(r.text || ""))}</div>
      <div class="reflection-next">
        <span>读完以后，不用停在这里。</span>
        <button class="btn ghost sm" type="button" data-reflection-next>回到今日推进</button>
      </div>
    </article>`;
  }).join("");
  $$("[data-reflection-next]", box).forEach((button) => {
    button.onclick = () => {
      const todayButton = [...$$("#nav button")].find((item) => item.dataset.view === "today");
      if (todayButton) todayButton.click();
    };
  });
}

function reflectionDisplayText(text) {
  return String(text || "").replace(/^🌟\s*成长反思\s*·\s*[^\n]+\n*/u, "");
}

function reflectionStatsMarkup(stats) {
  return [
    ["cards", "认知卡"],
    ["evidence", "完成证据"],
    ["gaps", "待解问题"],
    ["actions", "进行中行动"],
  ].map(([key, label]) =>
    `<span><b>${Number(stats[key] || 0)}</b>${label}</span>`
  ).join("");
}

function renderReflectionReadiness() {
  const box = $("#reflection-readiness");
  const button = $("#btn-reflect");
  if (!box || !button) return;
  const readiness = kb._reflection_readiness || {};
  const state = readiness.state || "empty";
  const stats = readiness.source_stats || {};
  const eyebrow = state === "ready"
    ? "建议现在生成"
    : state === "unchanged"
      ? "暂时不用重复生成"
      : state === "empty"
        ? "还没有可用依据"
        : "继续积累会更好";
  box.innerHTML = `<section class="reflection-readiness ${esc(state)}">
    <div class="reflection-readiness-copy">
      <span class="reflection-eyebrow">${eyebrow}</span>
      <h2>${esc(readiness.title || "先积累几条真实记录")}</h2>
      <p>${esc(readiness.description || "")}</p>
    </div>
    <div class="reflection-source">
      <small>当前可作为依据的记录</small>
      <div class="reflection-source-stats">${reflectionStatsMarkup(stats)}</div>
    </div>
  </section>`;
  button.disabled = readiness.can_generate === false;
  button.textContent = state === "unchanged"
    ? "查看上次反思"
    : state === "ready"
      ? "生成本次反思"
      : "生成一次反思";
}

function focusLatestReflection() {
  const latest = $("#reflections-list .reflection.latest");
  if (!latest) return;
  latest.scrollIntoView({ behavior: "smooth", block: "start" });
  latest.classList.remove("focus-flash");
  requestAnimationFrame(() => latest.classList.add("focus-flash"));
  setTimeout(() => latest.classList.remove("focus-flash"), 1800);
}

$("#btn-reflect").onclick = async () => {
  const readiness = kb._reflection_readiness || {};
  if (readiness.state === "unchanged" && (kb.reflections || []).length) {
    focusLatestReflection();
    toast("知识库还没有新变化，先回看上次反思。");
    return;
  }
  if (readiness.can_generate === false) {
    toast(readiness.description || "先沉淀一些记录，再来生成反思。");
    return;
  }
  overlay("导师正在读你的知识库，认真想…");
  try {
    const r = await fetch("/api/reflect", {
      method: "POST", headers: aiRequestHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ push: !!(window.IS_OWNER && $("#reflect-push")?.checked) }),
    });
    const d = await r.json();
    overlay(null);
    if (d.error) { toast("反思失败：" + d.error); return; }
    await loadKnowledge();
    focusLatestReflection();
    if (d.existing) {
      toast("知识库没有新变化，已保留上次反思。");
    } else if (d.push?.ok === false) {
      toast("反思已生成，但飞书推送失败。");
    } else {
      toast(d.push?.ok === true ? "反思已生成，并已推送飞书。" : "反思已生成。");
    }
  } catch (e) { overlay(null); toast("反思失败：" + e); }
  finally { loadAccount(); }
};

// ---------- 设置 ----------
$("#btn-test-save-personal-key").onclick = testAndSavePersonalDeepSeekKey;
$("#btn-restore-personal-key").onclick = restorePersonalDeepSeekKey;
$("#btn-delete-personal-key").onclick = deletePersonalDeepSeekKey;

$("#btn-onboarding-save-key").onclick = async () => {
  await accountReady;
  const keyInput = $("#onboarding-personal-ds-key");
  const passwordInput = $("#onboarding-account-password");
  const button = $("#btn-onboarding-save-key");
  button.disabled = true;
  button.textContent = "正在验证…";
  setOnboardingKeyMessage("正在连接 DeepSeek，请稍候…");
  try {
    const result = await verifyAndSyncPersonalDeepSeekKey(keyInput.value.trim(), passwordInput.value);
    keyInput.value = "";
    passwordInput.value = "";
    setOnboardingKeyMessage("连接成功。", true);
    toast(`个人 Key 已连接 · ${result.model || "DeepSeek"}`);
  } catch (error) {
    setOnboardingKeyMessage(error.message || String(error));
  } finally {
    button.disabled = false;
    button.textContent = "验证并开始使用";
  }
};

$("#btn-onboarding-restore-key").onclick = async () => {
  await accountReady;
  const passwordInput = $("#onboarding-account-password");
  const button = $("#btn-onboarding-restore-key");
  button.disabled = true;
  button.textContent = "正在恢复…";
  setOnboardingKeyMessage("正在用账号密码解锁…");
  try {
    await restoreSyncedPersonalDeepSeekKey(passwordInput.value);
    passwordInput.value = "";
    setOnboardingKeyMessage("已恢复到这台设备。", true);
    toast("个人 Key 已恢复到这台设备。");
  } catch (error) {
    setOnboardingKeyMessage(error.message || String(error));
  } finally {
    button.disabled = false;
    button.textContent = "恢复账号已有 Key";
  }
};

$("#onboarding-account-password").addEventListener("keydown", (event) => {
  if (event.key !== "Enter") return;
  event.preventDefault();
  const hasNewKey = !!$("#onboarding-personal-ds-key").value.trim();
  const canRestore = !!personalKeySyncState.configured;
  $(hasNewKey || !canRestore ? "#btn-onboarding-save-key" : "#btn-onboarding-restore-key").click();
});

$$('[data-chat-model]').forEach((button) => {
  button.onclick = async () => {
    await accountReady;
    const model = button.dataset.chatModel;
    if (!currentAccount || !ALLOWED_CHAT_MODELS.has(model)) return;
    selectedChatModel = model;
    localStorage.setItem(chatModelStorageKey(currentAccount.id), model);
    renderChatModelChoice();
    toast(model === "deepseek-v4-pro" ? "已切换到 Pro" : "已切换到 Flash");
  };
});

$("#btn-save-ds").onclick = async () => {
  const body = { deepseek: { api_key: $("#cfg-ds-key").value, model: $("#cfg-ds-model").value, base_url: $("#cfg-ds-url").value } };
  await fetch("/api/config", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  $("#cfg-ds-key").value = "";
  toast("DeepSeek 设置已保存");
  refreshStatus();
};
$("#btn-refresh-account-limits").onclick = loadAccountLimits;
$("#account-limit-list").addEventListener("click", (event) => {
  const row = event.target.closest(".account-limit-row");
  if (event.target.closest("[data-save-account-limit]")) saveAccountLimit(row, false);
  if (event.target.closest("[data-reset-account-limit]")) saveAccountLimit(row, true);
});
$("#btn-save-fs").onclick = async () => {
  const body = { feishu: { webhook_url: $("#cfg-fs-url").value, secret: $("#cfg-fs-secret").value } };
  await fetch("/api/config", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  toast("飞书设置已保存");
  refreshStatus();
};
$("#btn-test-fs").onclick = async () => {
  overlay("正在发送测试消息…");
  const d = await (await fetch("/api/feishu-test", { method: "POST" })).json();
  overlay(null);
  toast(d.msg || (d.ok ? "已发送" : "失败"));
};

// ============================================================
// 💞 回忆模块
// ============================================================
let mem = null;
let memFilter = "all";
let memType = "note";
let memPhotos = []; // base64 data URLs
let memObjectUrls = [];

async function loadMemories() {
  try { mem = await (await fetch("/api/memories")).json(); }
  catch (e) { toast("读取回忆失败"); return; }
  await hydrateLocalMemoryPhotos();
  renderCoupleHero();
  renderCountdowns();
  renderMemWall();
}

async function hydrateLocalMemoryPhotos() {
  memObjectUrls.forEach((url) => URL.revokeObjectURL(url));
  memObjectUrls = [];
  for (const entry of (mem.entries || [])) {
    entry.local_photo_urls = [];
    for (const key of (entry.local_photo_keys || [])) {
      try {
        const blob = await localDataGet(key);
        if (!(blob instanceof Blob)) continue;
        const url = URL.createObjectURL(blob);
        memObjectUrls.push(url);
        entry.local_photo_urls.push(url);
      } catch (error) { /* 本机副本可能在另一台设备 */ }
    }
  }
}

function renderCoupleHero() {
  const c = mem.couple || {};
  const comp = mem.compute || {};
  const box = $("#couple-hero");
  const editBtn = `<button class="btn ghost edit-couple" id="btn-edit-couple">我们</button>`;
  let inner;
  if (comp.days_together != null) {
    const names = (c.name_a || "你") + '<span class="amp">&</span>' + (c.name_b || "她");
    const ms = comp.next_milestone ? `<div class="milestone">距第 ${comp.next_milestone.days} 天还有 ${comp.next_milestone.remaining} 天</div>` : "";
    inner = `<div class="days-num">${comp.days_together}</div>
      <div class="hero-meta">
        <div class="names">${names}</div>
        <div class="days-label">在一起的第 ${comp.days_together} 天</div>${ms}
      </div>${editBtn}`;
  } else {
    inner = `<div class="hero-meta">
        <div class="names">还没有设定你们的纪念日</div>
        <div class="milestone">点右侧「我们」，记下开始的那天 →</div>
      </div>${editBtn}`;
  }
  box.className = "couple-hero";
  box.innerHTML = inner;
  $("#btn-edit-couple").onclick = openCoupleModal;
}

function renderCountdowns() {
  const cds = (mem.compute && mem.compute.countdowns) || [];
  $("#countdowns").innerHTML = cds.map((cd) =>
    `<div class="countdown">
      <span class="cd-num">${cd.remaining}</span><span class="cd-unit"> 天后</span>
      <div class="cd-title">${esc(cd.title)}</div>
      <div class="cd-date">${esc(cd.date)}</div>
    </div>`).join("");
}

function renderMemWall() {
  let entries = (mem.entries || []);
  if (memFilter !== "all") entries = entries.filter((e) => e.type === memFilter);
  const wall = $("#mem-wall");
  if (!entries.length) {
    wall.innerHTML = '<div class="muted-block">还没有回忆。点「＋ 记一笔」，留住此刻。</div>';
    return;
  }
  wall.innerHTML = entries.map(renderMem).join("");
  $$("#mem-wall .mem-del").forEach((b) => {
    b.onclick = async () => {
      if (!confirm("删除这条回忆？")) return;
      const entry = (mem.entries || []).find((item) => item.id === b.dataset.id);
      const response = await fetch("/api/memories/delete", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id: b.dataset.id }) });
      const result = await response.json();
      if (!response.ok || !result.ok) { toast(result.error || "删除失败"); return; }
      for (const key of ((entry && entry.local_photo_keys) || [])) {
        try { await localDataDelete(key); } catch (error) { /* 元数据已删除，不阻塞刷新 */ }
      }
      loadMemories();
    };
  });
}

function renderMem(e) {
  const del = `<span class="mem-del" data-id="${e.id}" title="删除">✕</span>`;
  const date = `<span class="mem-date">${esc(e.date)}</span>`;
  const photos = [...(e.photo_urls || []), ...(e.local_photo_urls || [])];
  const missingLocalPhotos = Math.max(0, (e.local_photo_keys || []).length - (e.local_photo_urls || []).length);
  const missing = missingLocalPhotos
    ? `<div class="local-photo-missing">有 ${missingLocalPhotos} 张照片只在原设备中</div>`
    : "";

  if (e.type === "quote") {
    return `<div class="mem quote">${del}<div class="mem-body">
      <div class="q-mark">“</div>
      <div class="q-text">${esc(e.text)}</div>
      <div class="q-by">—— ${esc(e.quote_by || "她")}</div>
      ${date}</div></div>`;
  }
  if (e.type === "photo" && photos.length) {
    if (photos.length === 1) {
      return `<div class="mem polaroid">${del}<img src="${photos[0]}" alt="">
        <div class="pl-cap">${esc(e.title || e.text || "")}</div>${missing}${date}</div>`;
    }
    const imgs = photos.map((u) => `<img src="${u}" alt="">`).join("");
    return `<div class="mem polaroid">${del}<div class="mem-photos multi">${imgs}</div>
      <div class="pl-cap">${esc(e.title || e.text || "")}</div>${missing}${date}</div>`;
  }
  if (e.type === "place") {
    const imgs = photos.length ? `<div class="mem-photos multi">${photos.map((u) => `<img src="${u}">`).join("")}</div>` : "";
    return `<div class="mem place">${del}${imgs}<div class="mem-body">
      ${date}<div class="pin">${esc(e.place_name || e.title || "")}</div>
      ${e.text ? `<div class="mem-text">${esc(e.text)}</div>` : ""}${missing}</div></div>`;
  }
  if (e.type === "anniversary") {
    return `<div class="mem">${del}<div class="mem-body">
      ${date}<div class="mem-title">${esc(e.title || "纪念日")}</div>
      ${e.text ? `<div class="mem-text">${esc(e.text)}</div>` : ""}</div></div>`;
  }
  // note
  const imgs = photos.length ? `<div class="mem-photos multi">${photos.map((u) => `<img src="${u}">`).join("")}</div>` : "";
  return `<div class="mem">${del}${imgs}<div class="mem-body">
    ${date}${e.title ? `<div class="mem-title">${esc(e.title)}</div>` : ""}
    <div class="mem-text">${esc(e.text)}</div>
    ${e.mood ? `<div class="mem-mood">${esc(e.mood)}</div>` : ""}${missing}</div></div>`;
}

// 类型筛选
$$("#mem-filters .chip").forEach((c) => {
  c.onclick = () => {
    $$("#mem-filters .chip").forEach((x) => x.classList.remove("active"));
    c.classList.add("active");
    memFilter = c.dataset.type;
    renderMemWall();
  };
});

// 记一笔 弹窗
function showFieldsForType(t) {
  const map = {
    note: [".f-title", ".f-text", ".f-mood", ".f-photo"],
    photo: [".f-title", ".f-photo"],
    quote: [".f-text", ".f-quote"],
    place: [".f-place", ".f-text", ".f-photo"],
    anniversary: [".f-title", ".f-text", ".f-anni"],
  };
  const show = map[t] || [];
  [".f-title", ".f-text", ".f-mood", ".f-photo", ".f-quote", ".f-place", ".f-anni"].forEach((sel) => {
    $$(sel).forEach((el) => el.classList.add("field-hide"));
  });
  show.forEach((sel) => $$(sel).forEach((el) => el.classList.remove("field-hide")));
}

$$("#mem-type-seg button").forEach((b) => {
  b.onclick = () => {
    $$("#mem-type-seg button").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    memType = b.dataset.type;
    showFieldsForType(memType);
  };
});

$("#btn-add-mem").onclick = () => {
  memType = "note"; memPhotos = [];
  $$("#mem-type-seg button").forEach((x) => x.classList.toggle("active", x.dataset.type === "note"));
  ["#mem-title", "#mem-text", "#mem-place", "#mem-quoteby", "#mem-mood"].forEach((s) => ($(s).value = ""));
  $("#mem-date").value = new Date().toISOString().slice(0, 10);
  $("#mem-preview").innerHTML = "";
  showFieldsForType("note");
  $("#mem-modal").classList.remove("hidden");
};
$("#mem-cancel").onclick = () => $("#mem-modal").classList.add("hidden");

const MEMORY_MAX_SOURCE_BYTES = 15 * 1024 * 1024;
const MEMORY_MAX_STORED_BYTES = 6 * 1024 * 1024;
const MEMORY_MAX_EDGE = 1600;
const MEMORY_PHOTO_TYPES = new Set(["image/jpeg", "image/png", "image/webp"]);

function blobToDataUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error("读取照片失败"));
    reader.readAsDataURL(blob);
  });
}

function prepareMemoryPhoto(file) {
  return new Promise((resolve, reject) => {
    if (!MEMORY_PHOTO_TYPES.has(file.type)) {
      reject(new Error("只支持 JPEG、PNG 或 WebP"));
      return;
    }
    if (file.size > MEMORY_MAX_SOURCE_BYTES) {
      reject(new Error("原图不能超过 15 MB"));
      return;
    }
    const objectUrl = URL.createObjectURL(file);
    const image = new Image();
    image.onload = () => {
      URL.revokeObjectURL(objectUrl);
      const scale = Math.min(1, MEMORY_MAX_EDGE / Math.max(image.naturalWidth, image.naturalHeight));
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(image.naturalWidth * scale));
      canvas.height = Math.max(1, Math.round(image.naturalHeight * scale));
      const context = canvas.getContext("2d");
      context.fillStyle = "#fff";
      context.fillRect(0, 0, canvas.width, canvas.height);
      context.drawImage(image, 0, 0, canvas.width, canvas.height);
      canvas.toBlob(async (blob) => {
        if (!blob) {
          reject(new Error("压缩照片失败"));
          return;
        }
        if (blob.size > MEMORY_MAX_STORED_BYTES) {
          reject(new Error("压缩后照片仍超过 6 MB"));
          return;
        }
        try {
          resolve(await blobToDataUrl(blob));
        } catch (error) {
          reject(error);
        }
      }, "image/jpeg", 0.82);
    };
    image.onerror = () => {
      URL.revokeObjectURL(objectUrl);
      reject(new Error("照片无法读取"));
    };
    image.src = objectUrl;
  });
}

// 照片选择 → 压缩、base64 预览
$("#mem-drop").onclick = () => $("#mem-photo-input").click();
$("#mem-photo-input").onchange = async (ev) => {
  memPhotos = [];
  $("#mem-preview").innerHTML = "";
  const selected = [...ev.target.files];
  if (selected.length > 9) toast("每条回忆最多保留前 9 张照片。");
  const failures = [];
  overlay("正在压缩照片…");
  for (const file of selected.slice(0, 9)) {
    try {
      const dataUrl = await prepareMemoryPhoto(file);
      memPhotos.push(dataUrl);
      const img = document.createElement("img");
      img.src = dataUrl;
      $("#mem-preview").appendChild(img);
    } catch (error) {
      failures.push(`${file.name}：${error.message}`);
    }
  }
  overlay(null);
  if (failures.length) toast(failures[0] + (failures.length > 1 ? `，另有 ${failures.length - 1} 张未加入` : ""));
};

$("#mem-save").onclick = async () => {
  const localPhotoKeys = [];
  const payload = {
    type: memType,
    date: $("#mem-date").value || new Date().toISOString().slice(0, 10),
    title: $("#mem-title").value,
    text: $("#mem-text").value,
    place_name: $("#mem-place").value,
    quote_by: $("#mem-quoteby").value,
    mood: $("#mem-mood").value,
    event_date: $("#mem-eventdate").value,
    recurring: $("#mem-recurring").checked,
    photos: [],
    local_photos: localPhotoKeys,
  };
  if (!payload.text && !payload.title && !payload.place_name && !memPhotos.length) {
    toast("写点什么再保存吧"); return;
  }
  overlay("正在留住这一刻…");
  try {
    if (memPhotos.length) await requestPersistentLocalStorage();
    for (const dataUrl of memPhotos) {
      const key = localPrivateKey("memory");
      const blob = await (await fetch(dataUrl)).blob();
      await localDataPut(key, blob, "memory-photo");
      localPhotoKeys.push(key);
    }
    const response = await fetch("/api/memories", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    const result = await response.json();
    if (!response.ok || result.error) throw new Error(result.error || `服务器拒绝保存（HTTP ${response.status}）`);
    overlay(null);
    $("#mem-modal").classList.add("hidden");
    toast("已收藏进回忆");
    loadMemories();
  } catch (e) { overlay(null); toast("保存失败：" + e); }
};

// 设置我们
function openCoupleModal() {
  const c = (mem && mem.couple) || {};
  $("#cp-a").value = c.name_a || "";
  $("#cp-b").value = c.name_b || "";
  $("#cp-anni").value = c.anniversary || "";
  $("#couple-modal").classList.remove("hidden");
}
$("#cp-cancel").onclick = () => $("#couple-modal").classList.add("hidden");
$("#cp-save").onclick = async () => {
  await fetch("/api/couple", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name_a: $("#cp-a").value, name_b: $("#cp-b").value, anniversary: $("#cp-anni").value }),
  });
  $("#couple-modal").classList.add("hidden");
  toast("已记住你们");
  loadMemories();
};

// 点遮罩关闭弹窗
$$(".modal-mask").forEach((m) => {
  if (m.id === "personal-key-onboarding-modal") return;
  m.onclick = (e) => { if (e.target === m) m.classList.add("hidden"); };
});

// ---------- 认知肖像 ----------
const PT_COLORS = { patterns: "#9a7b4f", strengths: "#2f5d50", blindspots: "#7c2d3a", growth: "#8aa9bd" };
const PT_TINT = { patterns: "#f3ecdd", strengths: "#e8efea", blindspots: "#f3e6e6", growth: "#e9eef2" };
// 饼图 / 关键词云配色：与暖纸编辑部调性一致的一组低饱和色
const PT_PIE = ["#2f5d50", "#5b7e91", "#7d6a9c", "#9a7b4f", "#a8534f", "#5f8d7e", "#b99a6b"];

// 四个维度的小图标
const PT_GLYPHS = {
  patterns: '<svg viewBox="0 0 28 28" fill="none" stroke="#9a7b4f" stroke-width="1.6" stroke-linecap="round"><path d="M3 9c4-4 6 4 10 0s6-4 10 0"/><path d="M3 15c4-4 6 4 10 0s6-4 10 0"/><path d="M3 21c4-4 6 4 10 0s6-4 10 0"/></svg>',
  strengths: '<svg viewBox="0 0 28 28" fill="none" stroke="#2f5d50" stroke-width="1.6" stroke-linecap="round"><path d="M14 14L5 5"/><path d="M14 14L23 6"/><path d="M14 14L24 16"/><path d="M14 14L7 23"/><circle cx="14" cy="14" r="2" fill="#2f5d50" stroke="none"/></svg>',
  blindspots: '<svg viewBox="0 0 28 28" fill="none" stroke="#7c2d3a" stroke-width="1.6" stroke-linecap="round" stroke-dasharray="2 4"><path d="M5 14a9 9 0 0 1 18 0"/><path d="M7 19a7 7 0 0 1 14 0"/></svg>',
  growth: '<svg viewBox="0 0 28 28" fill="none" stroke="#8aa9bd" stroke-width="1.6" stroke-linecap="round"><path d="M14 14c0-2 2-3 4-2s1 4-2 5-6-1-6-5 4-7 9-6"/></svg>',
};


// 思维导图：中心「你」→ 维度分支 → 每条具体内容做叶子，曲线连起来。
// 支持滚轮缩放、拖拽平移、点击分支折叠/展开，叶子全文显示（不截断）。
// 折叠状态在一次会话内保留（切换视图会重置）。
const MM_COLLAPSED = {};

// 返回交互式思维导图的骨架；内容与事件由 setupMindmap() 在 DOM 就绪后填充。
function mindMapSVG(ts) {
  const has = ["patterns", "strengths", "blindspots", "growth"].some((k) => (ts[k] || []).length);
  if (!has) return "";
  return `<div class="mm-stage" id="mm-stage">
    <div class="mm-toolbar">
      <button type="button" data-mm="out" title="缩小">－</button>
      <button type="button" data-mm="in" title="放大">＋</button>
      <button type="button" data-mm="reset" title="复位">复位</button>
      <span class="mm-tip">滚轮缩放 · 拖拽平移 · 点分支折叠/展开</span>
    </div>
    <svg class="mindmap-svg" id="mm-svg" role="img" aria-label="认知思维导图"><g id="mm-vp"></g></svg>
  </div>`;
}

// 测量一条叶子文本在给定宽度下的真实高度（含内边距），用于让全文完整显示。
let _mmMeasure = null;
function measureLeafHeight(text, w) {
  if (!_mmMeasure) {
    _mmMeasure = document.createElement("div");
    _mmMeasure.className = "mm-leaf mm-measure";
    document.body.appendChild(_mmMeasure);
  }
  _mmMeasure.style.width = w + "px";
  _mmMeasure.textContent = text;
  return Math.max(40, Math.ceil(_mmMeasure.offsetHeight));
}

// 构建思维导图内容（content 坐标系），并接管缩放/平移/折叠交互。
function setupMindmap(ts) {
  const svg = document.getElementById("mm-svg");
  const vp = document.getElementById("mm-vp");
  const stage = document.getElementById("mm-stage");
  if (!svg || !vp || !stage) return;

  const dims = [
    ["patterns", "惯用思维模式"],
    ["strengths", "认知优势"],
    ["blindspots", "可能的盲区"],
    ["growth", "成长轨迹"],
  ].filter(([k]) => (ts[k] || []).length);
  if (!dims.length) return;

  const f = (n) => n.toFixed(1);
  const attr = (s) => esc(s).replace(/"/g, "&quot;");
  const rootX = 16, rootR = 32, branchX = 132, branchW = 178, branchH = 40, leafX = 360, leafW = 420;
  const slotGap = 14, groupGap = 26, topPad = 22;

  let scale = 1, tx = 24, ty = 24, contentW = 800, contentH = 400;

  function build() {
    let y = topPad;
    const groups = dims.map(([k, name]) => {
      const color = PT_COLORS[k];
      const collapsed = !!MM_COLLAPSED[k];
      const all = ts[k] || [];
      let cy, leaves = [];
      if (collapsed) {
        cy = y + branchH / 2; y += branchH + groupGap;
      } else {
        const top0 = y;
        leaves = all.map((text) => {
          const h = measureLeafHeight(text, leafW);
          const top = y, lcy = y + h / 2; y += h + slotGap;
          return { text, top, h, cy: lcy };
        });
        cy = (top0 + (y - slotGap)) / 2; y += groupGap - slotGap;
      }
      return { k, name, color, collapsed, cy, leaves, total: all.length };
    });
    contentH = Math.max(y - groupGap + topPad, 160);
    contentW = leafX + leafW + 24;
    const rootCY = contentH / 2, rootRightX = rootX + rootR * 2;

    const links = [], nodes = [];
    const curve = (x1, yy1, x2, yy2, color, w) => {
      const dx = (x2 - x1) * 0.5;
      links.push(`<path class="mm-link" d="M${f(x1)} ${f(yy1)} C ${f(x1 + dx)} ${f(yy1)}, ${f(x2 - dx)} ${f(yy2)}, ${f(x2)} ${f(yy2)}" fill="none" stroke="${color}" stroke-width="${w}" stroke-linecap="round"/>`);
    };

    groups.forEach((g) => {
      curve(rootRightX - 2, rootCY, branchX, g.cy, g.color, 1.8);
      if (!g.collapsed) {
        const bx = branchX + branchW;
        g.leaves.forEach((lf) => {
          curve(bx, g.cy, leafX, lf.cy, g.color, 1.4);
          nodes.push(`<foreignObject class="mm-fo" x="${leafX}" y="${f(lf.top)}" width="${leafW}" height="${f(lf.h)}">
            <div xmlns="http://www.w3.org/1999/xhtml" class="mm-leaf" title="${attr(lf.text)}" style="border-left-color:${g.color}">${esc(lf.text)}</div>
          </foreignObject>`);
        });
      }
      const tri = g.collapsed ? "▸" : "▾";
      nodes.push(`<g class="mm-branch-node" data-k="${g.k}" style="cursor:pointer">
        <rect x="${branchX}" y="${f(g.cy - branchH / 2)}" width="${branchW}" height="${branchH}" rx="${branchH / 2}" fill="${PT_TINT[g.k]}" stroke="${g.color}" stroke-width="1.4"/>
        <text class="mm-tri" x="${branchX + 14}" y="${f(g.cy + 5)}" fill="${g.color}">${tri}</text>
        <text class="mm-branch" x="${branchX + 30}" y="${f(g.cy + 5)}" fill="${g.color}">${esc(g.name)} <tspan class="mm-cnt">${g.total}</tspan></text>
      </g>`);
    });

    const root = `<g><circle cx="${rootX + rootR}" cy="${f(rootCY)}" r="${rootR}" fill="#fbf7ef" stroke="#6a6055" stroke-width="1.6"/>
      <circle cx="${rootX + rootR}" cy="${f(rootCY)}" r="${rootR - 5}" fill="none" stroke="#cdbfa6" stroke-width="1"/>
      <text class="mm-root" x="${rootX + rootR}" y="${f(rootCY + 6)}">你</text></g>`;

    vp.innerHTML = `<g>${links.join("")}</g><g>${nodes.join("")}</g>${root}`;
    applyTransform();
  }

  function applyTransform() {
    vp.setAttribute("transform", `translate(${f(tx)} ${f(ty)}) scale(${scale.toFixed(3)})`);
  }
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

  function fit() {
    const r = svg.getBoundingClientRect();
    if (!r.width) { scale = 1; tx = 24; ty = 24; applyTransform(); return; }
    scale = clamp(Math.min((r.width - 32) / contentW, 1), 0.4, 1);
    tx = Math.max(16, (r.width - contentW * scale) / 2);
    ty = contentH * scale <= r.height ? (r.height - contentH * scale) / 2 : 16;
    applyTransform();
  }

  function zoomAt(cx, cy, factor) {
    const ns = clamp(scale * factor, 0.4, 2.6);
    if (ns === scale) return;
    tx = cx - (cx - tx) * (ns / scale);
    ty = cy - (cy - ty) * (ns / scale);
    scale = ns; applyTransform();
  }

  // 滚轮缩放（指向光标）
  svg.addEventListener("wheel", (e) => {
    e.preventDefault();
    const r = svg.getBoundingClientRect();
    zoomAt(e.clientX - r.left, e.clientY - r.top, e.deltaY < 0 ? 1.12 : 1 / 1.12);
  }, { passive: false });

  // 拖拽平移
  let dragging = false, sx = 0, sy = 0, stx = 0, sty = 0, moved = false;
  svg.addEventListener("pointerdown", (e) => {
    if (e.target.closest(".mm-branch-node")) return;   // 分支留给点击折叠
    dragging = true; moved = false; sx = e.clientX; sy = e.clientY; stx = tx; sty = ty;
    svg.setPointerCapture(e.pointerId); stage.classList.add("mm-grabbing");
  });
  svg.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    if (Math.abs(e.clientX - sx) + Math.abs(e.clientY - sy) > 3) moved = true;
    tx = stx + (e.clientX - sx); ty = sty + (e.clientY - sy); applyTransform();
  });
  const endDrag = () => { dragging = false; stage.classList.remove("mm-grabbing"); };
  svg.addEventListener("pointerup", endDrag);
  svg.addEventListener("pointercancel", endDrag);

  // 点击分支折叠/展开
  svg.addEventListener("click", (e) => {
    const node = e.target.closest(".mm-branch-node");
    if (!node) return;
    const k = node.dataset.k;
    MM_COLLAPSED[k] = !MM_COLLAPSED[k];
    build();                       // 重建内容，保留当前缩放/平移
  });

  // 工具栏
  stage.querySelector('[data-mm="in"]').onclick = () => { const r = svg.getBoundingClientRect(); zoomAt(r.width / 2, r.height / 2, 1.2); };
  stage.querySelector('[data-mm="out"]').onclick = () => { const r = svg.getBoundingClientRect(); zoomAt(r.width / 2, r.height / 2, 1 / 1.2); };
  stage.querySelector('[data-mm="reset"]').onclick = () => fit();

  build();
  fit();
}

// ============================================================
// 认知肖像 · 多维仪表盘（数据全部来自 kb._portrait，由后端从卡片/主题/
// 缺口/反思/思考画像派生 —— 见 kb.compute_portrait）
// ============================================================
let portraitTab = "overview";
let portraitClueFocusId = "";
let portraitActivityOffset = 0;
const PORTRAIT_ACTIVITY_WINDOW = 12;
// 雷达各维含义（hover 时给出解释，让分数“活”起来）
const PT_RADAR_DESC = {
  "惯用思维模式": "思考模式的清晰与稳定程度",
  "认知优势": "已显现强项的强度",
  "成长轨迹": "可见的成长与迭代",
  "可能的盲区/倾向": "已识别盲区/倾向的明显程度",
  "元认知能力": "自我觉察与反思的深度",
  "知识整合力": "跨主题连接与体系化程度",
};
const PT_TABS = [
  ["overview", "当前观察", '<svg viewBox="0 0 24 24"><rect x="3" y="3" width="8" height="8" rx="1.5"/><rect x="13" y="3" width="8" height="5" rx="1.5"/><rect x="13" y="10" width="8" height="11" rx="1.5"/><rect x="3" y="13" width="8" height="8" rx="1.5"/></svg>'],
  ["patterns", "全部线索", '<svg viewBox="0 0 24 24"><path d="M5 7h14M5 12h14M5 17h9"/><circle cx="3" cy="7" r=".8"/><circle cx="3" cy="12" r=".8"/><circle cx="3" cy="17" r=".8"/></svg>'],
  ["growth", "变化记录", '<svg viewBox="0 0 24 24"><path d="M4 17l5-5 4 3 7-8"/><path d="M16 4h4v4"/></svg>'],
  ["cloud", "主题线索", '<svg viewBox="0 0 24 24"><path d="M7 17h9a3.5 3.5 0 0 0 .4-7 5 5 0 0 0-9.6-1.4A3.8 3.8 0 0 0 7 17z"/></svg>'],
];

function observationLevel(score) {
  const value = Number(score) || 0;
  if (value >= 75) return "反复出现";
  if (value >= 55) return "较常出现";
  if (value >= 35) return "偶尔出现";
  return "线索较少";
}

function observationShort(score) {
  const value = Number(score) || 0;
  if (value >= 75) return "反复";
  if (value >= 55) return "常见";
  if (value >= 35) return "偶见";
  return "待观察";
}

// 小树苗图标（认知成熟度的阶梯用，越靠后越茂盛）
function ptTreeGlyph(level, active) {
  const c = active ? "#2f5d50" : "#cbbfa6";
  const trunk = `<rect x="11.2" y="14" width="1.6" height="7" rx="0.8" fill="${active ? "#7a5c39" : "#cbbfa6"}"/>`;
  if (level === 0) return `<svg viewBox="0 0 24 24" class="pt-tree">${trunk}<path d="M12 14c-2-1-3-3-2.4-5 2 .3 3 2 2.4 5z" fill="${c}"/></svg>`;
  if (level === 1) return `<svg viewBox="0 0 24 24" class="pt-tree">${trunk}<circle cx="12" cy="9.5" r="4.2" fill="${c}"/></svg>`;
  if (level === 2) return `<svg viewBox="0 0 24 24" class="pt-tree">${trunk}<circle cx="9.5" cy="10.5" r="3.4" fill="${c}"/><circle cx="14.5" cy="10.5" r="3.4" fill="${c}"/><circle cx="12" cy="7.5" r="3.8" fill="${c}"/></svg>`;
  return `<svg viewBox="0 0 24 24" class="pt-tree">${trunk}<circle cx="8.5" cy="11" r="3.2" fill="${c}"/><circle cx="15.5" cy="11" r="3.2" fill="${c}"/><circle cx="12" cy="12" r="3.6" fill="${c}"/><circle cx="10" cy="7.6" r="3.4" fill="${c}"/><circle cx="14" cy="7.6" r="3.4" fill="${c}"/></svg>`;
}

// 认知优势雷达（六边形）
function ptRadarSVG(radar, size) {
  size = size || 320;
  const cx = size / 2, cy = size / 2, R = size * 0.3;
  const n = radar.length || 6;
  const ang = (i) => (-90 + (i * 360) / n) * Math.PI / 180;
  const at = (i, r) => [cx + Math.cos(ang(i)) * r, cy + Math.sin(ang(i)) * r];
  const f = (v) => v.toFixed(1);
  let grid = "";
  [0.25, 0.5, 0.75, 1].forEach((g) => {
    const poly = radar.map((_, i) => at(i, R * g).map(f).join(",")).join(" ");
    grid += `<polygon points="${poly}" fill="none" stroke="#e3d8c4" stroke-width="1"/>`;
  });
  let axes = "", labels = "";
  radar.forEach((d, i) => {
    const [ex, ey] = at(i, R);
    axes += `<line x1="${cx}" y1="${cy}" x2="${f(ex)}" y2="${f(ey)}" stroke="#e3d8c4" stroke-width="1"/>`;
    const [lx, ly] = at(i, R + 20);
    const anchor = Math.abs(lx - cx) < 8 ? "middle" : (lx > cx ? "start" : "end");
    const tip = `${esc(d.axis)}：<b>${observationLevel(d.score)}</b><br><span class='pt-tip-sub'>${esc(PT_RADAR_DESC[d.axis] || "")}</span>`;
    labels += `<text x="${f(lx)}" y="${f(ly)}" text-anchor="${anchor}" class="pt-rdr-axis" data-tip="${tip}">${esc(d.axis)}</text>`;
    labels += `<text x="${f(lx)}" y="${f(ly + 15)}" text-anchor="${anchor}" class="pt-rdr-val">${observationShort(d.score)}</text>`;
  });
  const dpoly = radar.map((d, i) => at(i, R * d.score / 100).map(f).join(",")).join(" ");
  const dots = radar.map((d, i) => { const [x, y] = at(i, R * d.score / 100); const tip = `${esc(d.axis)}：<b>${observationLevel(d.score)}</b><br><span class='pt-tip-sub'>${esc(PT_RADAR_DESC[d.axis] || "")}</span>`; return `<circle class="pt-rdr-dot" cx="${f(x)}" cy="${f(y)}" r="3.4" fill="#2f5d50" data-tip="${tip}"/>`; }).join("");
  const center = `<g transform="translate(${cx - 11} ${cy - 12})">${ptTreeGlyph(2, true).replace('class="pt-tree"', 'width="22" height="22"')}</g>`;
  return `<svg viewBox="0 0 ${size} ${size}" class="pt-rdr-svg" role="img" aria-label="认知优势雷达">
    ${grid}${axes}
    <polygon points="${dpoly}" fill="rgba(47,93,80,.16)" stroke="#2f5d50" stroke-width="1.8" stroke-linejoin="round"/>
    ${dots}${center}${labels}
  </svg>`;
}

// 思维模式分布（环形）
function ptDonutSVG(modes, dominant, size) {
  size = size || 250;
  const cx = size / 2, cy = size / 2, R = size * 0.36, sw = size * 0.135;
  const C = 2 * Math.PI * R;
  let off = 0, segs = "";
  modes.forEach((m, i) => {
    const len = C * m.pct / 100;
    const col = PT_PIE[i % PT_PIE.length];
    segs += `<circle class="pt-donut-seg" cx="${cx}" cy="${cy}" r="${R}" fill="none" stroke="${col}" stroke-width="${sw}"
      stroke-dasharray="${len.toFixed(2)} ${(C - len).toFixed(2)}" stroke-dashoffset="${(-off).toFixed(2)}"
      transform="rotate(-90 ${cx} ${cy})"
      data-name="${esc(m.name)}" data-pct="${m.pct}" data-color="${col}"
      data-tip="${esc(m.name)}：近期记录中的相对出现频率"/>`;
    off += len;
  });
  return `<svg viewBox="0 0 ${size} ${size}" class="pt-donut-svg" role="img" aria-label="思维模式分布"
      data-dom-name="${esc(dominant.name)}" data-dom-pct="${dominant.pct}">
    ${segs}
    <text x="${cx}" y="${cy - 12}" text-anchor="middle" class="pt-donut-cap">主导模式</text>
    <text x="${cx}" y="${cy + 8}" text-anchor="middle" class="pt-donut-name">${esc(dominant.name)}</text>
    <text x="${cx}" y="${cy + 30}" text-anchor="middle" class="pt-donut-pct">近期较常出现</text>
  </svg>`;
}

function ptModeLegend(modes) {
  return `<div class="pt-legend">${modes.map((m, i) => `
    <div class="pt-legend-row" data-seg="${i}" data-tip="${esc(m.name)}：近期记录中的相对位置">
      <span class="pt-legend-dot" style="background:${PT_PIE[i % PT_PIE.length]}"></span>
      <span class="pt-legend-name">${esc(m.name)}</span>
      <span class="pt-legend-pct">${i === 0 ? "主要线索" : (i < 3 ? "常见线索" : "偶见线索")}</span>
    </div>`).join("")}</div>`;
}

function ptMaturityMarkup(mat) {
  const trees = mat.steps.map((label, i) => {
    const lvl = Math.min(3, i);
    const tip = `${esc(label)}${i === mat.step ? "（当前）" : (i < mat.step ? "（已越过）" : "")}`;
    return `<div class="pt-mat-tree${i === mat.step ? " on" : ""}${i < mat.step ? " done" : ""}" data-tip="${tip}">${ptTreeGlyph(lvl, i <= mat.step)}</div>`;
  }).join("");
  return `
    <div class="pt-mat-trees">${trees}</div>
    <div class="pt-mat-stage">当前阶段：<b>${esc(mat.stage)}</b></div>
    <div class="pt-mat-foot">这是根据现有记录给出的阶段性描述，不是能力测评分数。</div>`;
}

function ptBehaviorMarkup(behaviors) {
  return `<div class="pt-behav">${behaviors.map((b) => `
    <div class="pt-behav-row" data-tip="${esc(b.name)}：<b>${observationLevel(b.score)}</b><br><span class='pt-tip-sub'>${esc(b.desc)}</span>">
      <div class="pt-behav-head"><span class="pt-behav-name">${esc(b.name)}</span><span class="pt-behav-val">${observationShort(b.score)}</span></div>
      <div class="pt-behav-desc">${esc(b.desc)}</div>
      <div class="pt-bar slim"><div class="pt-bar-fill" style="width:0" data-w="${Math.ceil((Number(b.score) || 0) / 25) * 25}%"></div></div>
    </div>`).join("")}</div>`;
}

// 成长轨迹：综合成长指数折线 + 里程碑
function ptGrowthSVG(series) {
  if (!series || !series.length) return '<div class="muted-mini">还没有足够的数据画出轨迹。</div>';
  const W = 600, H = 220, padL = 34, padR = 14, padT = 16, padB = 28;
  const n = series.length;
  const xx = (i) => padL + (W - padL - padR) * (n > 1 ? i / (n - 1) : 0.5);
  const yy = (v) => H - padB - (H - padT - padB) * (v / 100);
  const pts = series.map((d, i) => [+xx(i).toFixed(1), +yy(d.index).toFixed(1)]);
  const line = pts.map((p, i) => (i ? "L" : "M") + p[0] + " " + p[1]).join(" ");
  const area = `M${pts[0][0]} ${H - padB} ` + pts.map((p) => "L" + p[0] + " " + p[1]).join(" ") + ` L${pts[n - 1][0]} ${H - padB} Z`;
  let gridY = "";
  [0, 25, 50, 75, 100].forEach((v) => {
    const y = yy(v).toFixed(1);
    gridY += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="#ede4d3" stroke-width="1"/>`;
  });
  const dots = pts.map((p, i) => `<circle class="pt-grow-dot" cx="${p[0]}" cy="${p[1]}" r="2.6" fill="#2f5d50" data-tip="${esc(series[i].date)}：记录积累趋势"/>`).join("");
  return `<svg viewBox="0 0 ${W} ${H}" class="pt-growth-svg" role="img" aria-label="记录积累趋势">
    <defs><linearGradient id="ptGrowFill" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#2f5d50" stop-opacity="0.2"/><stop offset="100%" stop-color="#2f5d50" stop-opacity="0"/>
    </linearGradient></defs>
    ${gridY}
    <path d="${area}" fill="url(#ptGrowFill)"/>
    <path d="${line}" fill="none" stroke="#2f5d50" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
    ${dots}
  </svg>`;
}

const PT_MS_GLYPH = {
  start: '<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="5" fill="none" stroke="#2f5d50" stroke-width="1.4"/><circle cx="8" cy="8" r="1.6" fill="#2f5d50"/></svg>',
  habit: '<svg viewBox="0 0 16 16"><path d="M3 9l3 3 7-7" fill="none" stroke="#9a7b4f" stroke-width="1.6" stroke-linecap="round"/></svg>',
  reflect: '<svg viewBox="0 0 16 16" fill="none" stroke="#7d6a9c" stroke-width="1.3"><path d="M8 13V7"/><path d="M8 7c0-2.4 1.8-3.8 4.6-3.8C12.6 5.6 10.8 7 8 7z"/></svg>',
  integrate: '<svg viewBox="0 0 16 16" fill="none" stroke="#5b7e91" stroke-width="1.3"><circle cx="5" cy="6" r="2"/><circle cx="11" cy="6" r="2"/><circle cx="8" cy="11" r="2"/><path d="M6.4 7.2 7.6 9.4M9.6 7.2 8.4 9.4M6.8 6h2.4"/></svg>',
  breakthrough: '<svg viewBox="0 0 16 16"><path d="M8 2.5c.7-1 1.7-1.2 1.7-1.2" fill="none" stroke="#6a5a48" stroke-width="1" stroke-linecap="round"/><circle cx="8" cy="8.5" r="4" fill="#a8534f"/></svg>',
};

function ptMilestonesMarkup(ms) {
  return `<div class="pt-milestones">${ms.map((m) => `
    <div class="pt-ms${m.done ? " done" : ""}" data-tip="${esc(m.label)}：${m.date ? esc(m.date) : "尚未达成"}">
      <span class="pt-ms-icon">${PT_MS_GLYPH[m.key] || ""}</span>
      <span class="pt-ms-label">${esc(m.label)}</span>
      <span class="pt-ms-date">${m.date ? esc(m.date) : "未达成"}</span>
    </div>`).join("")}</div>`;
}

function ptCloudMarkup(keywords) {
  if (!keywords.length) return '<div class="muted-mini">沉淀更多卡片，关键词会在这里浮现。</div>';
  const max = keywords[0].count || 1, min = keywords[keywords.length - 1].count || 1;
  const sized = keywords.slice().sort(() => Math.random() - 0.5);
  return `<div class="pt-cloud">${sized.map((k) => {
    const t = max === min ? 0.5 : (k.count - min) / (max - min);
    const fs = (14 + t * 22).toFixed(0);
    const op = (0.62 + t * 0.38).toFixed(2);
    const col = PT_PIE[Math.floor(t * (PT_PIE.length - 1))];
    return `<span class="pt-word" style="font-size:${fs}px;color:${col};opacity:${op}" data-topic="${esc(k.name)}" data-tip="${esc(k.name)}：${k.count} 张卡片<br><span class='pt-tip-sub'>点击查看相关卡片</span>">${esc(k.name)}</span>`;
  }).join("")}</div>`;
}

function ptBreakthroughMarkup(items) {
  if (!items.length) return '<div class="muted-mini">解决困惑、记下新理解后，会在这里看到你的认知突破。</div>';
  return `<div class="pt-breaks">${items.map((b) => `
    <div class="pt-break" data-tip="${esc(b.tag)} · ${esc(b.date)}">
      <span class="pt-break-icon">${PT_MS_GLYPH.breakthrough}</span>
      <div class="pt-break-body">
        <div class="pt-break-text">${esc(b.text)}</div>
        <div class="pt-break-meta">${esc(daysAgoLabel(b.date))} · ${esc(b.tag)}</div>
      </div>
    </div>`).join("")}</div>`;
}

// 四类定性画像卡（雷达 tab 的文字底料）
function ptQualCards(ts) {
  const sec = (k, title, items, cls) => (items && items.length) ? `
    <div class="portrait-card ${cls}">
      <div class="pt-title"><span class="pt-glyph">${PT_GLYPHS[k]}</span>${title}<span class="pt-count">${items.length} 条</span></div>
      <ul class="pt-list">${items.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>
    </div>` : "";
  return `<div class="portrait-grid">
    ${sec("patterns", "惯用思维模式", ts.patterns, "pt-pattern")}
    ${sec("strengths", "认知优势", ts.strengths, "pt-strength")}
    ${sec("blindspots", "可能的盲区 / 倾向", ts.blindspots, "pt-blind")}
    ${sec("growth", "成长轨迹", ts.growth, "pt-growth")}
  </div>`;
}

// 单个面板外壳
function ptPanel(title, hint, body, extraClass) {
  return `<section class="panel pt-panel ${extraClass || ""}">
    <div class="pt-panel-head"><h2 class="pt-panel-title">${title}</h2>${hint ? `<span class="pt-panel-hint">${hint}</span>` : ""}</div>
    ${body}
  </section>`;
}

const PORTRAIT_KIND_META = {
  patterns: { label: "惯用模式", className: "pattern" },
  strengths: { label: "已见优势", className: "strength" },
  blindspots: { label: "待验证盲区", className: "blindspot" },
  growth: { label: "变化线索", className: "growth" },
};

const PORTRAIT_CONFIDENCE_META = {
  recurring: { label: "跨时间出现", className: "recurring" },
  initial: { label: "单阶段关联", className: "initial" },
  insufficient: { label: "证据不足", className: "insufficient" },
};

function portraitClueMapMarkup(observations) {
  const items = (observations || []).slice();
  if (!items.length) return '<div class="muted-mini">还没有形成可展示的线索。</div>';

  const ranked = items.slice().sort((left, right) => {
    const correctionScore = (item) => item.feedback?.judgment === "rejected" ? 1 : 0;
    return correctionScore(right) - correctionScore(left)
      || Number(right.evidence_count || 0) - Number(left.evidence_count || 0);
  });
  if (!items.some((item) => item.id === portraitClueFocusId)) {
    portraitClueFocusId = ranked[0]?.id || "";
  }
  const focused = items.find((item) => item.id === portraitClueFocusId) || ranked[0];
  const focusedKind = PORTRAIT_KIND_META[focused.kind] || PORTRAIT_KIND_META.patterns;
  const focusedConfidence = PORTRAIT_CONFIDENCE_META[focused.confidence] || PORTRAIT_CONFIDENCE_META.insufficient;
  const zones = {
    patterns: { x: 214, y: 128, labelX: 50, labelY: 42 },
    strengths: { x: 606, y: 128, labelX: 770, labelY: 42 },
    blindspots: { x: 214, y: 322, labelX: 50, labelY: 408 },
    growth: { x: 606, y: 322, labelX: 770, labelY: 408 },
  };
  const offsets = [
    [-72, -20], [-28, -62], [34, -54], [76, -16], [58, 38], [4, 61],
    [-52, 49], [-88, 18], [0, 0],
  ];
  const grouped = Object.fromEntries(Object.keys(PORTRAIT_KIND_META).map((kind) => [
    kind,
    ranked.filter((item) => item.kind === kind),
  ]));
  const zoneDecor = Object.entries(zones).map(([kind, zone]) => {
    const meta = PORTRAIT_KIND_META[kind];
    const count = grouped[kind].length;
    const anchor = zone.labelX > 400 ? "end" : "start";
    return `<g class="portrait-clue-zone ${meta.className}">
      <ellipse cx="${zone.x}" cy="${zone.y}" rx="151" ry="78"></ellipse>
      <text class="portrait-clue-zone-label" x="${zone.labelX}" y="${zone.labelY}" text-anchor="${anchor}">${meta.label}</text>
      <text class="portrait-clue-zone-count" x="${zone.labelX}" y="${zone.labelY + 18}" text-anchor="${anchor}">${count} 条线索</text>
      <path d="M 410 225 Q ${(410 + zone.x) / 2} ${(225 + zone.y) / 2} ${zone.x} ${zone.y}"></path>
    </g>`;
  }).join("");
  const nodes = Object.entries(zones).map(([kind, zone]) => grouped[kind].map((item, index) => {
    const offset = offsets[index % offsets.length];
    const ring = Math.floor(index / offsets.length);
    const scale = 1 + ring * 0.22;
    const x = zone.x + offset[0] * scale;
    const y = zone.y + offset[1] * scale;
    const evidenceCount = Number(item.evidence_count || 0);
    const radius = Math.min(16, 7 + Math.sqrt(Math.max(1, evidenceCount)) * 2.2);
    const selected = item.id === portraitClueFocusId;
    const recurring = item.confidence === "recurring";
    const corrected = item.feedback?.judgment === "rejected" && item.feedback?.note;
    const tooltip = `<b>${esc((PORTRAIT_KIND_META[kind] || {}).label || "认知线索")}</b><br>${esc(item.text)}<div class="pt-tip-sub">${evidenceCount} 条关联记录 · ${esc((PORTRAIT_CONFIDENCE_META[item.confidence] || PORTRAIT_CONFIDENCE_META.insufficient).label)}</div>`;
    return `<g class="portrait-clue-node ${(PORTRAIT_KIND_META[kind] || {}).className || "pattern"}${selected ? " selected" : ""}${recurring ? " recurring" : ""}${corrected ? " corrected" : ""}"
        transform="translate(${x.toFixed(1)},${y.toFixed(1)})" data-portrait-clue="${escAttr(item.id)}"
        data-tip="${escAttr(tooltip)}" tabindex="0" role="button" aria-label="${escAttr(`查看线索：${item.text}`)}">
      <circle class="portrait-clue-pulse" r="${(radius + 7).toFixed(1)}"></circle>
      <circle class="portrait-clue-core" r="${radius.toFixed(1)}"></circle>
      ${corrected ? '<path class="portrait-clue-check" d="M -4 0 L -1 3 L 5 -4"></path>' : ""}
    </g>`;
  }).join("")).join("");
  const categoryButtons = Object.keys(PORTRAIT_KIND_META).map((kind) => {
    const meta = PORTRAIT_KIND_META[kind];
    const first = grouped[kind][0];
    return `<button type="button" class="portrait-clue-kind ${meta.className}${focused.kind === kind ? " active" : ""}"
      data-portrait-clue-kind="${kind}"${first ? "" : " disabled"}>
      <i></i><span>${meta.label}</span><b>${grouped[kind].length}</b>
    </button>`;
  }).join("");

  return `<div class="portrait-clue-map">
    <div class="portrait-clue-map-head">
      <div><b>认知星图</b><span>点击光点，在四个方向之间探索</span></div>
      <div class="portrait-clue-legend"><span><i class="size"></i>圆越大，关联记录越多</span><span><i class="halo"></i>光环表示跨时间出现</span></div>
    </div>
    <div class="portrait-clue-stage">
      <div class="portrait-clue-canvas">
        <svg viewBox="0 0 820 450" role="img" aria-label="由惯用模式、已见优势、待验证盲区和变化线索组成的认知星图">
          <circle class="portrait-clue-orbit outer" cx="410" cy="225" r="188"></circle>
          <circle class="portrait-clue-orbit inner" cx="410" cy="225" r="106"></circle>
          ${zoneDecor}
          <g class="portrait-clue-center" transform="translate(410,225)">
            <circle r="45"></circle><circle class="portrait-clue-center-ring" r="57"></circle>
            <text y="-4">我的</text><text y="15">认知线索</text>
          </g>
          ${nodes}
        </svg>
      </div>
      <aside class="portrait-clue-focus ${focusedKind.className}">
        <span class="portrait-clue-focus-eyebrow">正在查看</span>
        <h3>${focusedKind.label}</h3>
        <p>${esc(focused.text)}</p>
        <div class="portrait-clue-focus-meta">
          <span>${Number(focused.evidence_count || 0)} 条关联记录</span>
          <span>${focusedConfidence.label}</span>
        </div>
        <div class="portrait-clue-kinds">${categoryButtons}</div>
        <small>下方只展开当前这一条，避免线索越多页面越长。</small>
      </aside>
    </div>
    <div class="portrait-clue-detail">
      <div class="portrait-clue-detail-head"><b>线索详情</b><span>可展开原记录核对，也可直接修正系统理解</span></div>
      ${portraitObservationCards([focused])}
    </div>
  </div>`;
}

function portraitObservationCards(items, limit) {
  let observations = (items || []).slice();
  observations.sort((left, right) => {
    const judgmentScore = (item) => item.feedback?.judgment === "rejected" ? 2 : 1;
    return judgmentScore(right) - judgmentScore(left)
      || (right.evidence_count || 0) - (left.evidence_count || 0);
  });
  if (limit) observations = observations.slice(0, limit);
  if (!observations.length) {
    return '<div class="muted-mini">还没有形成可展示的观察。继续沉淀几次，这里会出现可核对的线索。</div>';
  }
  return `<div class="portrait-observations">${observations.map((item) => {
    const kind = PORTRAIT_KIND_META[item.kind] || PORTRAIT_KIND_META.patterns;
    const confidence = PORTRAIT_CONFIDENCE_META[item.confidence] || PORTRAIT_CONFIDENCE_META.insufficient;
    const feedback = item.feedback || {};
    const judgment = feedback.judgment || "";
    const corrected = judgment === "rejected" && feedback.note;
    const judgmentBadge = corrected
      ? '<span class="portrait-judgment rejected">已按你的说明修正</span>'
      : "";
    const evidence = (item.evidence || []).length
      ? `<details class="portrait-evidence">
          <summary>${item.evidence_count} 条关联记录 <span>展开核对</span></summary>
          <div class="portrait-evidence-list">${item.evidence.map((source) => `
            <button type="button" class="portrait-source" data-portrait-source="${escAttr(source.type)}" data-target-id="${escAttr(source.target_id)}">
              <span class="portrait-source-type">${source.type === "card" ? "认知" : source.type === "gap" ? "问题" : "完成证据"}</span>
              <strong>${esc(source.title || "关联记录")}</strong>
              <small>${esc(source.date || "")}</small>
              <p>${esc(source.snippet || "打开查看原记录")}</p>
            </button>`).join("")}</div>
        </details>`
      : '<div class="portrait-no-evidence">尚未找到足够接近的真实记录，不应把这条线索当作定论。</div>';
    const claim = corrected
      ? `<div class="portrait-correction">
          <b>以你的说明为准</b>
          <p>${esc(feedback.note)}</p>
        </div>
        <details class="portrait-original-observation">
          <summary>查看系统原观察</summary>
          <p>${esc(item.text)}</p>
        </details>`
      : `<p class="portrait-claim">${esc(item.text)}</p>`;
    return `<article class="portrait-observation ${kind.className}" data-observation-id="${escAttr(item.id)}">
      <header>
        <span class="portrait-kind">${kind.label}</span>
        <span class="portrait-confidence ${confidence.className}">${confidence.label}</span>
        ${judgmentBadge}
      </header>
      ${claim}
      ${evidence}
      <footer>
        <button type="button" class="portrait-correction-link${corrected ? " active" : ""}" data-portrait-correct="${escAttr(item.id)}">${corrected ? "调整我的说明" : "不准确？修正这条理解"} <span>→</span></button>
      </footer>
    </article>`;
  }).join("")}</div>`;
}

function portraitPracticeMarkup(stage) {
  if (!stage) return '<div class="muted-mini">还没有实践记录。</div>';
  return `<div class="portrait-practice">
    <div class="portrait-stage-label">当前走到：<strong>${esc(stage.label || "尚未开始")}</strong></div>
    <div class="portrait-practice-steps">${(stage.steps || []).map((step) => `
      <div class="portrait-practice-step${step.done ? " done" : ""}">
        <i>${step.done ? "✓" : "·"}</i><span>${esc(step.label)}</span>
      </div>`).join("")}</div>
    <div class="portrait-practice-next"><b>下一步</b>${esc(stage.next_step || "")}</div>
  </div>`;
}

function portraitActivityMarkup(activity) {
  const allRows = (activity || []).slice();
  const maxOffset = Math.max(0, allRows.length - 1);
  portraitActivityOffset = Math.min(Math.max(0, portraitActivityOffset), maxOffset);
  const visibleNewestFirst = allRows.slice(
    portraitActivityOffset,
    portraitActivityOffset + PORTRAIT_ACTIVITY_WINDOW,
  );
  const rows = visibleNewestFirst.slice().reverse();
  if (!rows.length) return '<div class="muted-mini">还没有变化记录。</div>';
  const fields = [
    { key: "cards", label: "认知", className: "cards" },
    { key: "actions", label: "行动", className: "actions" },
    { key: "evidence", label: "证据", className: "evidence" },
    { key: "resolved_gaps", label: "解决问题", className: "resolved" },
    { key: "reflections", label: "反思", className: "reflections" },
  ];
  const width = 760, left = 94, right = 28, top = 42, laneGap = 48;
  const plotWidth = width - left - right;
  const chartHeight = top + laneGap * fields.length + 42;
  const xAt = (index) => rows.length === 1
    ? left + plotWidth / 2
    : left + plotWidth * index / (rows.length - 1);
  const yAt = (index) => top + laneGap * index;
  const shortDate = (value) => {
    const parts = String(value || "").split("-");
    return parts.length === 3 ? `${Number(parts[1])}/${Number(parts[2])}` : value;
  };
  const totals = Object.fromEntries(fields.map((field) => [
    field.key,
    rows.reduce((sum, day) => sum + Number(day[field.key] || 0), 0),
  ]));
  const eventTotal = Object.values(totals).reduce((sum, count) => sum + count, 0);
  const smoothPath = (points) => {
    if (!points.length) return "";
    if (points.length === 1) return `M ${points[0].x} ${points[0].y}`;
    let path = `M ${points[0].x} ${points[0].y}`;
    for (let index = 1; index < points.length; index++) {
      const previous = points[index - 1], current = points[index];
      const middle = (previous.x + current.x) / 2;
      path += ` C ${middle} ${previous.y}, ${middle} ${current.y}, ${current.x} ${current.y}`;
    }
    return path;
  };
  const trails = fields.map((field, lane) => {
    const points = rows.map((day, index) => ({
      x: xAt(index),
      y: yAt(lane),
      count: Number(day[field.key] || 0),
    })).filter((point) => point.count > 0);
    return points.length > 1
      ? `<path class="change-trail ${field.className}" d="${smoothPath(points)}"></path>`
      : "";
  }).join("");
  const signals = fields.map((field, lane) => rows.map((day, index) => {
    const count = Number(day[field.key] || 0);
    if (!count) return "";
    const radius = Math.min(16, 7 + Math.sqrt(count) * 2.7);
    const tooltip = `<b>${esc(day.date)}</b><br>${count} 条${field.label}<div class="pt-tip-sub">圆点越大，记录越多</div>`;
    return `<g class="change-signal ${field.className}" transform="translate(${xAt(index).toFixed(1)},${yAt(lane)})" data-tip="${escAttr(tooltip)}" tabindex="0" role="img" aria-label="${escAttr(`${day.date}，${count} 条${field.label}`)}">
      <circle class="change-signal-halo" r="${(radius + 5).toFixed(1)}"></circle>
      <circle class="change-signal-core" r="${radius.toFixed(1)}"></circle>
      <text y="3.5">${count}</text>
    </g>`;
  }).join("")).join("");
  const lanes = fields.map((field, lane) => `
    <g class="change-lane">
      <text class="change-lane-label" x="8" y="${yAt(lane) + 4}">${field.label}</text>
      <line x1="${left}" x2="${width - right}" y1="${yAt(lane)}" y2="${yAt(lane)}"></line>
    </g>`).join("");
  const dates = rows.map((day, index) => `
    <g class="change-date">
      <line x1="${xAt(index)}" x2="${xAt(index)}" y1="${top - 17}" y2="${yAt(fields.length - 1) + 17}"></line>
      <text x="${xAt(index)}" y="${chartHeight - 8}">${esc(shortDate(day.date))}</text>
    </g>`).join("");
  const firstDate = rows[0]?.date || "", lastDate = rows[rows.length - 1]?.date || "";
  const canGoOlder = portraitActivityOffset + PORTRAIT_ACTIVITY_WINDOW < allRows.length;
  const canGoNewer = portraitActivityOffset > 0;
  const visibleStart = portraitActivityOffset + 1;
  const visibleEnd = Math.min(allRows.length, portraitActivityOffset + rows.length);
  return `<div class="change-orbit">
    <div class="change-orbit-summary">
      <div><span>变化跨度</span><strong>${esc(shortDate(firstDate))}—${esc(shortDate(lastDate))}</strong></div>
      <div><span>有记录的日子</span><strong>${rows.length} 天</strong></div>
      <div><span>留下的信号</span><strong>${eventTotal} 条</strong></div>
    </div>
    <div class="change-orbit-legend">${fields.map((field) => `
      <span class="${field.className}"><i></i>${field.label}<b>${totals[field.key]}</b></span>`).join("")}</div>
    <div class="change-orbit-window">
      <span>当前窗口：第 ${visibleStart}–${visibleEnd} / ${allRows.length} 个活跃日</span>
      <div>
        <button type="button" data-activity-window="older"${canGoOlder ? "" : " disabled"}>← 较早一段</button>
        <button type="button" data-activity-window="newer"${canGoNewer ? "" : " disabled"}>较新一段 →</button>
        ${canGoNewer ? '<button type="button" class="latest" data-activity-window="latest">回到最近</button>' : ""}
      </div>
    </div>
    <div class="change-orbit-scroll" data-activity-scroll>
      <svg class="change-orbit-chart" viewBox="0 0 ${width} ${chartHeight}" role="img" aria-label="按日期展示认知、行动、证据、解决问题和反思的成长星轨">
        <rect class="change-orbit-paper" width="${width}" height="${chartHeight}" rx="18"></rect>
        ${dates}${lanes}${trails}${signals}
      </svg>
    </div>
    <p class="change-orbit-caption">横轴固定展示最多 ${PORTRAIT_ACTIVITY_WINDOW} 个有记录的日子；圆点越大，当天留下的记录越多。更久的历史用上方按钮回看，横轴不会无限变长。</p>
  </div>`;
}

function portraitThemeMarkup(modes, keywords) {
  const modeRows = (modes || []).length
    ? `<div class="portrait-mode-list">${modes.map((mode) => `
        <div class="portrait-mode-row"><span>${esc(mode.name)}</span><b>${Number(mode.count || 0)} 条主题记录</b></div>`).join("")}</div>`
    : '<div class="muted-mini">还没有稳定的主题线索。</div>';
  return `<div class="portrait-theme-layout">
    ${ptPanel("主题归类线索", "来自卡片主题的实际出现次数", modeRows, "portrait-mode-panel")}
    ${ptPanel("认知关键词", "点击回到对应卡片", ptCloudMarkup(keywords || []), "pt-p-cloud")}
  </div>`;
}

function portraitSummaryMarkup(P) {
  const summary = P.summary || {};
  const observations = P.observations || [];
  const withEvidence = observations.filter((item) => item.evidence_count > 0).length;
  return `<div class="portrait-summary">
    <div><b>${observations.length}</b><span>条当前观察</span></div>
    <div><b>${withEvidence}</b><span>条可以回到记录</span></div>
    <div><b>${Number(summary.rejected || 0)}</b><span>条已按你的说明修正</span></div>
  </div>`;
}

function renderPortrait() {
  const P = (kb && kb._portrait) || null;
  const box = $("#portrait-body");
  if (!box) return;
  if (!P || (!(P.observations || []).length && !(P.keywords || []).length)) {
    box.innerHTML = '<div class="muted-block">画像还在生长。多沉淀几次对话，这里会浮现你的认知模式、优势与成长方向。</div>';
    return;
  }

  const tabs = `<div class="pt-tabs">${PT_TABS.map(([id, label, ic]) =>
    `<button class="pt-tab${portraitTab === id ? " active" : ""}" data-pt="${id}"><span class="pt-tab-ic">${ic}</span>${label}</button>`).join("")}</div>`;

  let content = "";
  if (portraitTab === "overview") {
    content = `${portraitSummaryMarkup(P)}
      <div class="portrait-overview-grid">
        <section class="panel portrait-current">
          <div class="pt-panel-head"><h2 class="pt-panel-title">我目前这样理解你</h2><span class="pt-panel-hint">没有异议就不用操作，不准确时再修正</span></div>
          ${portraitObservationCards(P.observations, 3)}
        </section>
        <div class="portrait-side">
          ${ptPanel("实践阶段", "只根据真实记录判断走到哪一步", portraitPracticeMarkup(P.practice_stage), "portrait-practice-panel")}
          ${ptPanel("证据边界", "", '<div class="portrait-boundary">系统只会把文字相近的记录列为“关联记录”，不会把关联冒充因果。没有异议无需逐条确认；如果理解不准确，写下你的说明，后续对话、沉淀和反思都会优先采用。</div>', "portrait-boundary-panel")}
        </div>
      </div>`;
  } else if (portraitTab === "patterns") {
    content = portraitClueMapMarkup(P.observations || []);
  } else if (portraitTab === "growth") {
    const growthItems = (P.observations || []).filter((item) => item.kind === "growth");
    content = `<div class="portrait-growth-grid">
      ${ptPanel("成长星轨", "按时间看见认知如何走向行动、证据与回顾", portraitActivityMarkup(P.activity), "portrait-activity-panel")}
      ${ptPanel("实践阶段", "不是成熟度评分", portraitPracticeMarkup(P.practice_stage), "portrait-practice-panel")}
    </div>
    ${ptPanel("系统观察到的变化", "没有异议无需操作，不准确时直接修正", portraitObservationCards(growthItems), "portrait-kind-panel growth")}`;
  } else if (portraitTab === "cloud") {
    content = portraitThemeMarkup(P.modes, P.keywords);
  }

  box.innerHTML = `
    <div class="guide"><div class="guide-body"><strong>这不是心理测评</strong><p>每条观察都应该能回到真实记录。没有异议无需逐条确认；理解不准确时，你的修正会优先于系统判断，并进入后续 AI 上下文。</p></div></div>
    <div class="pt-intro">${P.updated ? `最近更新 · ${esc(P.updated)}　·　` : ""}观察来自你确认保存的内容，文字关联由规则整理，不代表因果。</div>
    ${tabs}
    ${content}`;

  box.querySelectorAll(".pt-tab").forEach((b) => {
    b.onclick = () => {
      if (b.dataset.pt === "growth" && portraitTab !== "growth") portraitActivityOffset = 0;
      portraitTab = b.dataset.pt;
      renderPortrait();
    };
  });
  box.querySelectorAll("[data-portrait-clue]").forEach((node) => {
    const select = () => {
      portraitClueFocusId = node.dataset.portraitClue;
      renderPortrait();
    };
    node.onclick = select;
    node.onkeydown = (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        select();
      }
    };
  });
  box.querySelectorAll("[data-portrait-clue-kind]").forEach((button) => {
    button.onclick = () => {
      const target = (P.observations || [])
        .filter((item) => item.kind === button.dataset.portraitClueKind)
        .sort((left, right) => Number(right.evidence_count || 0) - Number(left.evidence_count || 0))[0];
      if (target) {
        portraitClueFocusId = target.id;
        renderPortrait();
      }
    };
  });
  box.querySelectorAll("[data-activity-window]").forEach((button) => {
    button.onclick = () => {
      if (button.dataset.activityWindow === "older") {
        portraitActivityOffset += PORTRAIT_ACTIVITY_WINDOW;
      } else if (button.dataset.activityWindow === "newer") {
        portraitActivityOffset = Math.max(0, portraitActivityOffset - PORTRAIT_ACTIVITY_WINDOW);
      } else {
        portraitActivityOffset = 0;
      }
      renderPortrait();
    };
  });
  wirePortraitEvidence(box);
  ptWireInteractions(box);
}

function openPortraitSource(type, targetId) {
  if (type === "card") {
    openCardDetail(targetId);
    return;
  }
  jumpToTodayEntity(type === "gap" ? "gap" : "evidence", targetId);
}

let portraitFeedbackTargetId = "";

function openPortraitFeedback(observationId) {
  const observation = (kb?._portrait?.observations || []).find((item) => item.id === observationId);
  if (!observation) return;
  portraitFeedbackTargetId = observationId;
  $("#portrait-feedback-claim").textContent = observation.text;
  $("#portrait-feedback-note").value = observation.feedback?.note || "";
  $("#portrait-feedback-clear").classList.toggle("hidden", observation.feedback?.judgment !== "rejected");
  $("#portrait-feedback-modal").classList.remove("hidden");
  $("#portrait-feedback-note").focus();
}

async function savePortraitFeedback(id, judgment, note) {
  const response = await fetch("/api/portrait-feedback", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id, judgment, note }),
  });
  const result = await response.json();
  if (!response.ok || !result.ok) {
    toast(result.error || "画像反馈保存失败");
    return false;
  }
  await loadKnowledge();
  return true;
}

function wirePortraitEvidence(box) {
  box.querySelectorAll("[data-portrait-source]").forEach((button) => {
    button.onclick = () => openPortraitSource(button.dataset.portraitSource, button.dataset.targetId);
  });
  box.querySelectorAll("[data-portrait-correct]").forEach((button) => {
    button.onclick = () => openPortraitFeedback(button.dataset.portraitCorrect);
  });
}

$("#portrait-feedback-cancel").onclick = () => $("#portrait-feedback-modal").classList.add("hidden");
$("#portrait-feedback-save").onclick = async () => {
  const note = $("#portrait-feedback-note").value.trim();
  if (!note) {
    toast("请写下哪里不符合，或补充一个反例");
    return;
  }
  if (await savePortraitFeedback(portraitFeedbackTargetId, "rejected", note)) {
    $("#portrait-feedback-modal").classList.add("hidden");
    toast("已采用你的说明，后续 AI 会优先使用这个版本");
  }
};
$("#portrait-feedback-clear").onclick = async () => {
  if (await savePortraitFeedback(portraitFeedbackTargetId, "clear", "")) {
    $("#portrait-feedback-modal").classList.add("hidden");
    toast("已恢复系统原观察");
  }
};

// 让肖像“活”起来：浮动提示 + 进度条生长动画 + 环形联动 + 关键词点击筛选
function ptGotoTopic(name) {
  // 关键词云里的名字去掉了 #，但卡片/主题键带 #，这里映射回真实主题键，否则筛选匹配不到
  const keys = (kb._topics || []).map((t) => t.name);
  topicFilter = keys.find((t) => t === name || t.replace(/^#/, "") === name) || name;
  const navBtn = [...$$("#nav button")].find((x) => x.dataset.view === "dashboard");
  if (navBtn) navBtn.click();           // 切到知识看板（会触发 loadKnowledge → 重渲染）
  setTimeout(() => {
    if (typeof renderTopics === "function") renderTopics();
    if (typeof renderCards === "function") renderCards();
    const wall = document.querySelector("#cards-wall");
    if (wall) wall.scrollIntoView({ behavior: "smooth", block: "center" });
  }, 60);
}

function ptWireInteractions(box) {
  box.querySelectorAll("[data-activity-scroll]").forEach((scroller) => {
    setTimeout(() => {
      scroller.scrollLeft = Math.max(0, scroller.scrollWidth - scroller.clientWidth);
    }, 60);
  });

  // ---- 共享浮动提示 ----
  let tip = document.getElementById("pt-tip");
  if (!tip) {
    tip = document.createElement("div");
    tip.id = "pt-tip";
    tip.className = "pt-tip";
    document.body.appendChild(tip);
  }
  tip.classList.remove("show");   // 清掉切 tab/重渲染时可能残留的提示
  // 委托式提示监听只挂一次（#portrait-body 是持久节点，重复挂会累积监听器）
  if (!box.dataset.ptWired) {
    box.dataset.ptWired = "1";
    const hide = () => { tip.classList.remove("show"); };
    const place = (e) => {
      const pad = 14;
      let x = e.clientX + pad, y = e.clientY + pad;
      const r = tip.getBoundingClientRect();
      if (x + r.width > window.innerWidth - 8) x = e.clientX - r.width - pad;
      if (y + r.height > window.innerHeight - 8) y = e.clientY - r.height - pad;
      tip.style.left = x + "px"; tip.style.top = y + "px";
    };
    box.addEventListener("mouseover", (e) => {
      const el = e.target.closest("[data-tip]");
      if (!el || !box.contains(el)) return;
      tip.innerHTML = el.getAttribute("data-tip");
      tip.classList.add("show");
      place(e);
    });
    box.addEventListener("mousemove", (e) => { if (tip.classList.contains("show")) place(e); });
    box.addEventListener("mouseout", (e) => {
      const el = e.target.closest("[data-tip]");
      if (el && !el.contains(e.relatedTarget)) hide();
    });
  }

  // ---- 进度条生长动画（成熟度 + 行为）----
  // 用 setTimeout 而非 rAF：渲染时先以 width:0 落地，下一个宏任务再设目标宽度触发 CSS 过渡；
  // rAF 在标签页隐藏时会被节流不触发，setTimeout 不受影响。
  box.querySelectorAll(".pt-bar-fill[data-w]").forEach((f, i) => {
    setTimeout(() => { f.style.width = f.dataset.w; }, 80 + i * 70);
  });

  // ---- 环形扇区 ↔ 图例联动：hover 时高亮 + 中心文字切换 ----
  box.querySelectorAll(".pt-donut-svg").forEach((svg) => {
    const segs = [...svg.querySelectorAll(".pt-donut-seg")];
    const nameEl = svg.querySelector(".pt-donut-name");
    const pctEl = svg.querySelector(".pt-donut-pct");
    const domName = svg.getAttribute("data-dom-name"), domPct = svg.getAttribute("data-dom-pct");
    const focus = (i) => {
      segs.forEach((s, j) => s.classList.toggle("dim", j !== i));
      if (nameEl && segs[i]) { nameEl.textContent = segs[i].dataset.name; pctEl.textContent = segs[i].dataset.pct + "%"; }
    };
    const reset = () => {
      segs.forEach((s) => s.classList.remove("dim"));
      if (nameEl) { nameEl.textContent = domName; pctEl.textContent = domPct + "%"; }
    };
    segs.forEach((s, i) => { s.addEventListener("mouseenter", () => focus(i)); s.addEventListener("mouseleave", reset); });
    // 同一面板内的图例行联动
    const legendRows = box.querySelectorAll(".pt-donut-wrap .pt-legend-row");
    legendRows.forEach((row) => {
      const i = +row.dataset.seg;
      row.addEventListener("mouseenter", () => focus(i));
      row.addEventListener("mouseleave", reset);
    });
  });

  // ---- 关键词云：点击跳到看板并按主题筛选 ----
  box.querySelectorAll(".pt-word[data-topic]").forEach((w) => {
    w.addEventListener("click", () => ptGotoTopic(w.dataset.topic));
  });
}

// ---------- 知识图谱（自研力导向布局，不依赖外部库） ----------
// 连接逻辑：卡片连到它的主题；出现在≥2张卡片的「桥接主题」被高亮放大并显示标签，
// 只出现一次的主题缩小、默认隐藏标签（避免堆叠）。卡片标题默认隐藏，hover 才显示。
let graphRAF = null;
function renderGraph() {
  const box = $("#graph");
  if (!box) return;
  const cards = kb.cards || [];
  if (!cards.length) { box.innerHTML = '<div class="muted-block">还没有卡片，知识网络会随沉淀生长。</div>'; return; }

  const topicCount = {};
  cards.forEach((c) => (c.topics || []).forEach((t) => { topicCount[t] = (topicCount[t] || 0) + 1; }));

  const nodes = [], idMap = {};
  Object.keys(topicCount).forEach((t) => {
    const bridge = topicCount[t] >= 2;
    const n = { id: "t:" + t, label: t, type: "topic", bridge, r: bridge ? 10 + Math.min(topicCount[t], 6) * 2 : 5 };
    idMap[n.id] = n; nodes.push(n);
  });
  cards.forEach((c) => { const n = { id: "c:" + c.id, cardId: c.id, label: c.title, type: "card", r: 7 }; idMap[n.id] = n; nodes.push(n); });
  const links = [];
  cards.forEach((c) => (c.topics || []).forEach((t) => { links.push({ s: "c:" + c.id, t: "t:" + t, strong: topicCount[t] >= 2 }); }));

  const adj = {}; nodes.forEach((n) => (adj[n.id] = new Set()));
  links.forEach((l) => { adj[l.s].add(l.t); adj[l.t].add(l.s); });

  const W = Math.max(box.clientWidth || 760, 320), H = 560;
  // 确定性初始布局：黄金角向日葵螺旋 → 每次渲染都一致、天然均匀不堆叠。
  // 初始半径保持紧凑，后续再由连接关系拉开；避免节点多时一开始就产生远端孤岛。
  const GA = Math.PI * (3 - Math.sqrt(5));
  nodes.forEach((n, i) => {
    const radius = 30 + Math.sqrt(i + 1) * 28;
    const ang = i * GA;
    n.x = W / 2 + Math.cos(ang) * radius;
    n.y = H / 2 + Math.sin(ang) * radius * 0.72;
    n.vx = 0; n.vy = 0;
    n.charge = n.r * n.r;
  });

  const NS = "http://www.w3.org/2000/svg";
  box.innerHTML = "";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("class", "graph-svg"); svg.setAttribute("width", "100%"); svg.setAttribute("height", H);
  svg.style.touchAction = "none";
  box.appendChild(svg);
  const zoomLayer = document.createElementNS(NS, "g");
  const gLinks = document.createElementNS(NS, "g"), gNodes = document.createElementNS(NS, "g");
  zoomLayer.appendChild(gLinks); zoomLayer.appendChild(gNodes); svg.appendChild(zoomLayer);

  let tk = 1, tx = 0, ty = 0;
  const applyT = () => zoomLayer.setAttribute("transform", `translate(${tx},${ty}) scale(${tk})`);
  const rect = () => svg.getBoundingClientRect();
  const toLocal = (cx, cy) => { const r = rect(); return { x: (cx - r.left - tx) / tk, y: (cy - r.top - ty) / tk }; };

  // 自动取景相机：把全部节点平滑框进视口。用户一旦手动缩放/平移/拖拽就交出控制权，
  // 不再自动归位。这样图谱「出现即对齐」，铺得再开也不会被屏幕边缘框住或挤成一团。
  let userInteracted = false;
  function fitView(smooth) {
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const n of nodes) {
      const pad = n.r + 8;
      if (n.x - pad < minX) minX = n.x - pad;
      if (n.y - pad < minY) minY = n.y - pad;
      if (n.x + pad + 64 > maxX) maxX = n.x + pad + 64;  // 右侧给标签留白
      if (n.y + pad > maxY) maxY = n.y + pad;
    }
    const bw = Math.max(maxX - minX, 1), bh = Math.max(maxY - minY, 1), m = 30;
    const targetK = Math.max(.4, Math.min(1.5, Math.min((W - m * 2) / bw, (H - m * 2) / bh)));
    const cx = (minX + maxX) / 2, cy = (minY + maxY) / 2;
    const targetX = W / 2 - cx * targetK, targetY = H / 2 - cy * targetK;
    if (smooth) { tk += (targetK - tk) * 0.12; tx += (targetX - tx) * 0.12; ty += (targetY - ty) * 0.12; }
    else { tk = targetK; tx = targetX; ty = targetY; }
    applyT();
  }

  let alpha = 1, dragNode = null, dragMoved = false, panning = false, panLast = null, focusNodeId = null, running = false;
  const linkEls = links.map((l) => { const e = document.createElementNS(NS, "line"); e.setAttribute("class", "g-link" + (l.strong ? " g-link-strong" : "")); gLinks.appendChild(e); return e; });

  function kick(a) { alpha = Math.max(alpha, a); if (!running) { running = true; graphRAF = requestAnimationFrame(tick); } }

  // 悬停：视觉高亮 + 轻微绽放（钉住悬停点，让邻居温和让开一点）
  function setFocus(id) {
    focusNodeId = id;
    const fn = idMap[id]; if (fn) fn.fixed = true;
    const keep = new Set([id, ...adj[id]]);
    nodeEls.forEach((o) => {
      const inKeep = keep.has(o.n.id), isF = o.n.id === id;
      o.g.setAttribute("opacity", inKeep ? 1 : 0.12);
      o.circle.setAttribute("r", isF ? o.n.r * 1.45 : o.n.r);
      if (inKeep) o.label.style.opacity = "1"; else o.label.style.removeProperty("opacity");
    });
    linkEls.forEach((e, i) => {
      const hot = links[i].s === id || links[i].t === id;
      if (hot) { e.setAttribute("stroke", "#7c2d3a"); e.setAttribute("stroke-width", "1.8"); e.setAttribute("opacity", "1"); }
      else { e.removeAttribute("stroke"); e.removeAttribute("stroke-width"); e.setAttribute("opacity", "0.06"); }
    });
    kick(0.18);
  }
  function clearFocus() {
    const fn = focusNodeId && idMap[focusNodeId]; if (fn) fn.fixed = false;
    focusNodeId = null;
    nodeEls.forEach((o) => { o.g.setAttribute("opacity", 1); o.circle.setAttribute("r", o.n.r); o.label.style.removeProperty("opacity"); });
    linkEls.forEach((e) => { e.removeAttribute("stroke"); e.removeAttribute("stroke-width"); e.setAttribute("opacity", 1); });
    kick(0.14);
  }

  const nodeEls = nodes.map((n) => {
    const g = document.createElementNS(NS, "g");
    g.setAttribute("class", "g-node " + (n.type === "topic" ? (n.bridge ? "g-topic g-bridge" : "g-topic g-minor") : "g-card"));
    const c = document.createElementNS(NS, "circle"); c.setAttribute("r", n.r);
    const lbl = document.createElementNS(NS, "text");
    lbl.setAttribute("class", n.type === "topic" ? "g-label" : "g-label g-label-card");
    lbl.textContent = n.type === "topic" ? n.label : (n.label.length > 9 ? n.label.slice(0, 9) + "…" : n.label);
    lbl.setAttribute("x", n.r + 4); lbl.setAttribute("y", 4);
    g.appendChild(c); g.appendChild(lbl); gNodes.appendChild(g);
    g.addEventListener("pointerdown", (ev) => { dragNode = n; dragMoved = false; n.fixed = true; userInteracted = true; try { svg.setPointerCapture(ev.pointerId); } catch (e) {} ev.stopPropagation(); });
    g.addEventListener("pointerenter", () => { if (!dragNode && !panning) setFocus(n.id); });
    g.addEventListener("pointerleave", () => { if (!dragNode) clearFocus(); });
    return { g, n, circle: c, label: lbl };
  });
  // 点击（非拖动）触发：卡片看详情 / 主题筛选。用 pointerup 判定而非 click，
  // 因为指针捕获会让 click 事件不派发到节点上。
  function handleTap(n) {
    if (n.type === "card") openCardDetail(n.cardId);
    else { topicFilter = (topicFilter === n.label) ? null : n.label; renderTopics(); renderCards(); document.querySelector("#cards-wall").scrollIntoView({ behavior: "smooth", block: "center" }); }
  }

  // 拖背景平移 / 拖节点 / 滚轮缩放 / 双指捏合缩放（手机）
  const pointers = new Map();          // 记录当前按在背景上的手指
  let pinching = false, pinchDist = 0;
  function pinchInfo() {
    const pts = [...pointers.values()];
    const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
    const r = rect();
    const mid = { x: (pts[0].x + pts[1].x) / 2 - r.left, y: (pts[0].y + pts[1].y) / 2 - r.top };
    return { dist, mid };
  }
  svg.addEventListener("pointerdown", (ev) => {
    pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    if (pointers.size === 2) {          // 第二根手指落下 → 进入捏合缩放，停止平移
      panning = false; panLast = null; pinching = true; userInteracted = true;
      pinchDist = pinchInfo().dist; return;
    }
    if (dragNode) return;
    panning = true; panLast = { x: ev.clientX, y: ev.clientY }; svg.style.cursor = "grabbing";
  });
  svg.addEventListener("pointermove", (ev) => {
    if (pointers.has(ev.pointerId)) pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    if (pinching && pointers.size >= 2) {   // 双指捏合：以两指中点为锚点缩放
      const info = pinchInfo();
      if (pinchDist > 0) {
        const nk = Math.max(.4, Math.min(3, tk * (info.dist / pinchDist)));
        const px = info.mid.x, py = info.mid.y;
        tx = px - (px - tx) * (nk / tk); ty = py - (py - ty) * (nk / tk); tk = nk; applyT();
      }
      pinchDist = info.dist; return;
    }
    if (dragNode) { const p = toLocal(ev.clientX, ev.clientY); dragNode.x = p.x; dragNode.y = p.y; dragNode.vx = dragNode.vy = 0; dragMoved = true; alpha = Math.max(alpha, .4); return; }
    if (panning && panLast) { userInteracted = true; tx += ev.clientX - panLast.x; ty += ev.clientY - panLast.y; panLast = { x: ev.clientX, y: ev.clientY }; applyT(); }
  });
  const endAll = (ev) => {
    if (ev && pointers.has(ev.pointerId)) { pointers.delete(ev.pointerId); if (pointers.size < 2) pinching = false; }
    if (dragNode) { const n = dragNode; dragNode.fixed = false; dragNode = null; if (!dragMoved) handleTap(n); }
    panning = false; panLast = null; svg.style.cursor = "grab";
  };
  svg.addEventListener("pointerup", endAll);
  svg.addEventListener("pointercancel", endAll);
  svg.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    userInteracted = true;
    const r = rect(), px = ev.clientX - r.left, py = ev.clientY - r.top;
    const nk = Math.max(.4, Math.min(3, tk * Math.exp(-ev.deltaY * 0.0015)));
    tx = px - (px - tx) * (nk / tk); ty = py - (py - ty) * (nk / tk); tk = nk; applyT();
  }, { passive: false });

  function tick() {
    if (focusNodeId) alpha = Math.max(alpha, 0.05);  // 悬停时保持微弱活跃，绽放后缓缓回落
    for (let i = 0; i < nodes.length; i++) for (let j = i + 1; j < nodes.length; j++) {
      const a = nodes[i], b = nodes[j]; let dx = a.x - b.x, dy = a.y - b.y; let d2 = dx * dx + dy * dy + 0.01; let d = Math.sqrt(d2);
      let rep = (a.charge + b.charge) * 22 / d2;
      if (a.bridge && b.bridge) rep *= 1.3;
      const minD = a.r + b.r + 16;
      if (d < minD) rep += (minD - d) * 1.25;
      if (focusNodeId && (a.id === focusNodeId || b.id === focusNodeId)) rep *= 1.35;
      const fx = dx / d * rep, fy = dy / d * rep; a.vx += fx; a.vy += fy; b.vx -= fx; b.vy -= fy;
    }
    links.forEach((l) => {
      const a = idMap[l.s], b = idMap[l.t]; let dx = b.x - a.x, dy = b.y - a.y; let d = Math.sqrt(dx * dx + dy * dy) + .01;
      let L = l.strong ? 82 : 112;
      if (focusNodeId && (l.s === focusNodeId || l.t === focusNodeId)) L *= 1.12;
      const spring = d > L * 1.7 ? 0.055 : d > L * 1.25 ? 0.038 : 0.025;
      const f = (d - L) * spring, fx = dx / d * f, fy = dy / d * f; a.vx += fx; a.vy += fy; b.vx -= fx; b.vy -= fy;
    });
    nodes.forEach((n) => {
      const degree = adj[n.id].size;
      const centerPull = degree <= 1 ? 0.011 : 0.007;
      n.vx += (W / 2 - n.x) * centerPull;
      n.vy += (H / 2 - n.y) * centerPull;

      // 柔性边界：只在节点漂出主要可视区时回拉，不做硬裁剪。
      const left = 28, right = W - 92, top = 28, bottom = H - 28;
      if (n.x < left) n.vx += (left - n.x) * 0.035;
      else if (n.x > right) n.vx -= (n.x - right) * 0.035;
      if (n.y < top) n.vy += (top - n.y) * 0.035;
      else if (n.y > bottom) n.vy -= (n.y - bottom) * 0.035;
    });
    nodes.forEach((n) => { if (n.fixed) return; n.vx *= 0.8; n.vy *= 0.8; n.x += n.vx * alpha; n.y += n.vy * alpha; });
    linkEls.forEach((e, i) => { const a = idMap[links[i].s], b = idMap[links[i].t]; e.setAttribute("x1", a.x); e.setAttribute("y1", a.y); e.setAttribute("x2", b.x); e.setAttribute("y2", b.y); });
    nodeEls.forEach((o) => o.g.setAttribute("transform", `translate(${o.n.x},${o.n.y})`));
    if (!userInteracted) fitView(true);  // 收敛过程中相机平滑跟随，始终保持全图在视野内
    alpha *= 0.987;
    if (alpha > 0.02 || dragNode || focusNodeId) graphRAF = requestAnimationFrame(tick);
    else { running = false; if (!userInteracted) fitView(false); }
  }
  if (graphRAF) cancelAnimationFrame(graphRAF);
  fitView(false); svg.style.cursor = "grab"; running = true; tick();
}

// ---------- 证据网络：真实来源关系 + 明示的推测关联 ----------
const NETWORK_TYPE_LABELS = { card: "认知", action: "行动", gap: "缺口", evidence: "证据" };
const NETWORK_STATUS_LABELS = { active: "进行中", done: "已完成", open: "待验证", resolved: "已解决" };

function networkSlice() {
  const network = (kb && kb._network) || { nodes: [], edges: [], stats: {} };
  const nodeMap = new Map(network.nodes.map((node) => [node.id, node]));
  const query = knowledgeQuery.toLowerCase();
  const matches = (node) => {
    if (networkTypeFilter !== "all" && node.type !== networkTypeFilter) return false;
    if (!query) return true;
    return [node.label, node.summary, node.type_label, ...(node.topics || [])].join(" ").toLowerCase().includes(query);
  };

  let seeds;
  if (networkFocusId && nodeMap.has(networkFocusId)) seeds = [networkFocusId];
  else seeds = network.nodes.filter(matches).map((node) => node.id);
  const selected = new Set(seeds);
  const contextual = !!networkFocusId || !!query || networkTypeFilter !== "all";
  if (contextual) {
    const oneHopSeeds = new Set(selected);
    network.edges.forEach((edge) => {
      if (oneHopSeeds.has(edge.source)) selected.add(edge.target);
      if (oneHopSeeds.has(edge.target)) selected.add(edge.source);
    });
  }

  if (!contextual) network.nodes.forEach((node) => selected.add(node.id));
  let nodes = network.nodes.filter((node) => selected.has(node.id));
  const seedSet = new Set(seeds);
  if (nodes.length > 56) {
    nodes = nodes.sort((left, right) => {
      const leftScore = (left.id === networkFocusId ? 100 : 0) + (seedSet.has(left.id) ? 20 : 0) + (left.type === "card" ? 0 : 10);
      const rightScore = (right.id === networkFocusId ? 100 : 0) + (seedSet.has(right.id) ? 20 : 0) + (right.type === "card" ? 0 : 10);
      return rightScore - leftScore || (right.date || "").localeCompare(left.date || "");
    }).slice(0, 56);
  }
  const visible = new Set(nodes.map((node) => node.id));
  const edges = network.edges.filter((edge) => visible.has(edge.source) && visible.has(edge.target));
  return { nodes, edges, stats: network.stats || {}, allNodes: network.nodes, allEdges: network.edges };
}

function layoutEvidenceNetwork(nodes, edges, width, height) {
  const W = Math.max(300, Math.round(width || 860));
  const H = Math.max(400, Math.round(height || 520));
  const compact = W < 520;
  const pad = compact ? 22 : 34;
  const order = ["gap", "card", "action", "evidence"];
  const present = order.filter((type) => nodes.some((node) => node.type === type));
  const targetX = Object.fromEntries(present.map((type, index) => [type, W * (index + 1) / (present.length + 1)]));
  const points = nodes.map((node, index) => {
    const angle = index * Math.PI * (3 - Math.sqrt(5));
    const spread = 28 + Math.sqrt(index + 1) * 35;
    return { ...node, x: W / 2 + Math.cos(angle) * spread, y: H / 2 + Math.sin(angle) * spread * .72 };
  });
  const map = new Map(points.map((point) => [point.id, point]));

  for (let iteration = 0; iteration < 115; iteration++) {
    const force = new Map(points.map((point) => [point.id, { x: 0, y: 0 }]));
    for (let i = 0; i < points.length; i++) {
      for (let j = i + 1; j < points.length; j++) {
        const left = points[i], right = points[j];
        let dx = right.x - left.x, dy = right.y - left.y;
        let distance = Math.hypot(dx, dy) || 1;
        const minimum = left.type === "evidence" || right.type === "evidence" ? 44 : 58;
        const push = distance < minimum ? (minimum - distance) * .11 : Math.min(1.2, 70 / (distance * distance));
        dx /= distance; dy /= distance;
        force.get(left.id).x -= dx * push; force.get(left.id).y -= dy * push;
        force.get(right.id).x += dx * push; force.get(right.id).y += dy * push;
      }
    }
    edges.forEach((edge) => {
      const left = map.get(edge.source), right = map.get(edge.target);
      if (!left || !right) return;
      let dx = right.x - left.x, dy = right.y - left.y;
      const distance = Math.hypot(dx, dy) || 1;
      const desired = edge.inferred ? 125 : 95;
      const pull = (distance - desired) * (edge.inferred ? .0025 : .0045);
      dx /= distance; dy /= distance;
      force.get(left.id).x += dx * pull; force.get(left.id).y += dy * pull;
      force.get(right.id).x -= dx * pull; force.get(right.id).y -= dy * pull;
    });
    points.forEach((point) => {
      const f = force.get(point.id);
      f.x += ((targetX[point.type] || W / 2) - point.x) * .012;
      f.y += (H / 2 - point.y) * .0025;
      point.x = Math.max(pad, Math.min(W - (compact ? 92 : 150), point.x + f.x));
      point.y = Math.max(pad, Math.min(H - pad, point.y + f.y));
    });
  }
  return { points, map, W, H, compact };
}

function renderEvidenceNetwork() {
  const box = $("#graph");
  if (!box || !kb) return;
  const slice = networkSlice();
  const stats = slice.stats;
  $("#network-stats").textContent = `${stats.explicit_edges || 0} 条可追溯 · ${stats.inferred_edges || 0} 条推测 · ${stats.orphans || 0} 条待连接`;
  if (!slice.nodes.length) {
    box.innerHTML = '<div class="muted-block">没有符合当前条件的内容。</div>';
    renderNetworkDetail(null, slice);
    return;
  }

  const compact = box.clientWidth < 520;
  const layout = layoutEvidenceNetwork(slice.nodes, slice.edges, box.clientWidth, compact ? 420 : 520);
  const pointMap = new Map(layout.points.map((point) => [point.id, point]));
  const edgeMarkup = slice.edges.map((edge) => {
    const left = pointMap.get(edge.source), right = pointMap.get(edge.target);
    const edgeLabel = networkFocusId
      ? `<text class="kn-edge-label" x="${((left.x + right.x) / 2).toFixed(1)}" y="${((left.y + right.y) / 2 - 5).toFixed(1)}">${esc(edge.label)}</text>` : "";
    return `<g class="kn-edge ${edge.inferred ? "inferred" : "explicit"}">
      <line x1="${left.x.toFixed(1)}" y1="${left.y.toFixed(1)}" x2="${right.x.toFixed(1)}" y2="${right.y.toFixed(1)}"></line>${edgeLabel}</g>`;
  }).join("");
  const nodeMarkup = layout.points.map((node) => {
    const active = node.id === networkFocusId ? " active" : "";
    const maxLabel = layout.compact ? 9 : 16;
    const label = node.label.length > maxLabel ? node.label.slice(0, maxLabel) + "…" : node.label;
    const labelLeft = node.x > layout.W * .62;
    return `<g class="kn-node kn-${node.type}${active}" data-id="${node.id}" transform="translate(${node.x.toFixed(1)},${node.y.toFixed(1)})" tabindex="0" role="button">
      <circle r="${node.type === "evidence" ? 7 : 10}"></circle>
      <text x="${labelLeft ? -15 : 15}" y="4"${labelLeft ? ' text-anchor="end"' : ""}>${esc(label)}</text><title>${esc(node.type_label + "：" + node.label)}</title>
    </g>`;
  }).join("");
  box.innerHTML = `<svg class="evidence-network-svg" viewBox="0 0 ${layout.W} ${layout.H}" role="img" aria-label="认知、行动、证据与知识缺口关系图">${edgeMarkup}${nodeMarkup}</svg>`;
  box.querySelectorAll(".kn-node").forEach((element) => {
    const focus = () => { networkFocusId = element.dataset.id; renderEvidenceNetwork(); };
    element.onclick = focus;
    element.onkeydown = (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); focus(); } };
  });
  renderNetworkDetail(networkFocusId, slice);
}

function renderNetworkDetail(nodeId, slice) {
  const host = $("#network-detail");
  if (!host) return;
  const network = (kb && kb._network) || { nodes: [], edges: [], stats: {} };
  const node = network.nodes.find((item) => item.id === nodeId);
  if (!node) {
    const stats = network.stats || {};
    host.innerHTML = `<div class="network-detail-kicker">网络健康</div><h3>当前知识关系</h3>
      <dl class="network-health">
        <div><dt>可追溯关系</dt><dd>${stats.explicit_edges || 0}</dd></div>
        <div><dt>推测关联</dt><dd>${stats.inferred_edges || 0}</dd></div>
        <div><dt>待连接内容</dt><dd>${stats.orphans || 0}</dd></div>
      </dl>`;
    return;
  }
  const relations = network.edges.filter((edge) => edge.source === node.id || edge.target === node.id)
    .sort((left, right) => Number(left.inferred) - Number(right.inferred));
  const nodeMap = new Map(network.nodes.map((item) => [item.id, item]));
  const status = node.status ? `<span class="network-status ${node.status}">${esc(NETWORK_STATUS_LABELS[node.status] || node.status)}</span>` : "";
  const relationHtml = relations.length ? relations.map((edge) => {
    const otherId = edge.source === node.id ? edge.target : edge.source;
    const other = nodeMap.get(otherId);
    if (!other) return "";
    return `<button class="network-relation" data-id="${other.id}">
      <span>${esc(edge.label)}${edge.inferred ? " · 推测" : ""}</span><strong>${esc(other.label)}</strong>
    </button>`;
  }).join("") : '<div class="network-empty">尚无关系</div>';
  const openLabel = { card: "查看完整认知", action: "打开关联行动", gap: "打开知识缺口", evidence: "打开完成记录" }[node.type];
  host.innerHTML = `<div class="network-detail-top"><button id="network-reset" class="network-reset">← 全局</button>${status}</div>
    <div class="network-detail-kicker">${esc(NETWORK_TYPE_LABELS[node.type] || node.type)}${node.date ? " · " + esc(node.date) : ""}</div>
    <h3>${esc(node.label)}</h3>${node.summary ? `<p>${esc(node.summary)}</p>` : ""}
    <div class="network-detail-label">关系与反向链接</div><div class="network-relations">${relationHtml}</div>
    <button id="network-open-entity" class="btn ghost network-open">${openLabel}</button>`;
  $("#network-reset").onclick = () => { networkFocusId = null; renderEvidenceNetwork(); };
  host.querySelectorAll(".network-relation").forEach((element) => {
    element.onclick = () => { networkFocusId = element.dataset.id; renderEvidenceNetwork(); };
  });
  $("#network-open-entity").onclick = () => {
    if (node.type === "card") openCardDetail(node.entity_id);
    else {
      const view = "today";
      const nav = [...$$("#nav button")].find((button) => button.dataset.view === view);
      if (nav) nav.click();
    }
  };
}

const knowledgeSearch = $("#knowledge-search");
if (knowledgeSearch) {
  let searchTimer = null;
  knowledgeSearch.oninput = () => {
    knowledgeQuery = knowledgeSearch.value.trim().toLowerCase();
    networkFocusId = null;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { if (kb) { renderCards(); renderEvidenceNetwork(); } }, 90);
  };
}
$$("#network-type-tabs button").forEach((button) => {
  button.onclick = () => {
    networkTypeFilter = button.dataset.type;
    networkFocusId = null;
    $$("#network-type-tabs button").forEach((item) => item.classList.toggle("active", item === button));
    if (kb) renderEvidenceNetwork();
  };
});
$("#card-modal-close").onclick = () => $("#card-modal").classList.add("hidden");

// ---------- 使用指南（可收起，记住选择） ----------
(function initGuides() {
  let dismissed = {};
  try { dismissed = JSON.parse(localStorage.getItem("guides_dismissed") || "{}"); } catch (e) {}
  $$(".guide").forEach((g) => {
    const key = g.dataset.guide;
    if (dismissed[key]) g.classList.add("hidden");
    const x = g.querySelector(".guide-x");
    if (x) x.onclick = () => {
      g.classList.add("hidden");
      dismissed[key] = 1;
      localStorage.setItem("guides_dismissed", JSON.stringify(dismissed));
    };
  });
})();

// ---------- 对话分析（情侣关系） ----------
let relSessions = [];
let relActive = null;       // 当前查看/分析的会话 id
let relImport = null;       // 刚解析待分析的会话 {id, speakers, ...}
let relChat = [];           // 关系对话历史
let relCurrentSwap = false; // 当前 blob 分析是否对调了说话人身份

const REL_CARD_TAG = { pattern: ["模式", "rel-card-pattern"], highlight: ["亮点", "rel-card-highlight"], redflag: ["注意", "rel-card-redflag"] };

async function loadChatlogs() {
  try {
    const d = await (await fetch("/api/chatlogs")).json();
    relSessions = d.sessions || [];
  } catch (e) { relSessions = []; }
  renderRelSessions();
}

function renderRelSessions() {
  const host = $("#rel-sessions");
  if (!host) return;
  if (!relSessions.length) {
    host.innerHTML = '<div class="muted-block">还没有导入对话。点右上角「＋ 导入聊天记录」开始。</div>';
    $("#rel-analysis").innerHTML = "";
    $("#rel-chat-panel").style.display = "none";
    return;
  }
  host.innerHTML = '<div class="rel-sess-grid">' + relSessions.map((s) => {
    const span = s.first_day ? `${s.first_day} → ${s.last_day}` : "";
    const meta = (s.mode === "blob")
      ? `${s.msg_count} 行 · 整段文本`
      : `${s.day_count} 天 · ${s.msg_count} 条${span ? " · " + esc(span) : ""}`;
    const storageLabel = s.storage_mode === "local" ? "本机原文" : "服务器原文";
    const badge = s.analyzed ? '<span class="rel-badge done">已分析</span>' : '<span class="rel-badge">待分析</span>';
    return `<div class="rel-sess${s.id === relActive ? " active" : ""}" data-id="${s.id}">
      <span class="rel-sess-del" data-id="${s.id}" title="删除">✕</span>
      <div class="rel-sess-name">${esc(s.name)}</div>
      <div class="rel-sess-meta">${meta} · ${storageLabel}</div>
      ${badge}
    </div>`;
  }).join("") + "</div>";
  $$("#rel-sessions .rel-sess").forEach((el) => {
    el.onclick = () => openRelSession(el.dataset.id);
  });
  $$("#rel-sessions .rel-sess-del").forEach((b) => {
    b.onclick = async (e) => {
      e.stopPropagation();
      if (!confirm("删除这段对话和它的分析？")) return;
      const session = relSessions.find((item) => item.id === b.dataset.id);
      const response = await fetch("/api/chatlog/delete", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id: b.dataset.id }) });
      const result = await response.json();
      if (!response.ok || !result.ok) { toast(result.error || "删除失败"); return; }
      if (session && session.local_storage_key) {
        try { await localDataDelete(session.local_storage_key); } catch (error) { /* 元数据已删除，不阻塞刷新 */ }
      }
      if (relActive === b.dataset.id) { relActive = null; $("#rel-analysis").innerHTML = ""; $("#rel-chat-panel").style.display = "none"; }
      loadChatlogs();
    };
  });
}

async function openRelSession(id) {
  relActive = id;
  renderRelSessions();
  let s;
  try { s = await (await fetch("/api/chatlog?id=" + encodeURIComponent(id))).json(); }
  catch (e) { return; }
  if (s.error) { toast(s.error); return; }
  if (s.analysis) {
    relCurrentSwap = !!s.swap;
    const mode = s.mode || (s.analysis.mode) || (s.speakers && s.speakers.length ? "structured" : "blob");
    const her = (s.speakers || []).map((x) => x.name).find((n) => n !== s.me_name) || "她";
    renderRelAnalysis(s.analysis, s.me_name || "我", her, mode);
    setupRelChat(id);
  } else {
    $("#rel-analysis").innerHTML = `<div class="muted-block">这段对话还没分析。
      <button class="btn primary" id="rel-analyze-existing">现在分析</button>
      <button class="btn ghost" id="rel-append-existing">＋ 追加新对话</button></div>`;
    $("#rel-chat-panel").style.display = "none";
    const btn = $("#rel-analyze-existing");
    if (btn) btn.onclick = () => { relImport = { id: s.id, speakers: s.speakers }; openImportForAnalyze(s); };
    const ab = $("#rel-append-existing");
    if (ab) ab.onclick = () => openAppendModal(s.id);
  }
}

function relRadarSVG(radar) {
  // 复用肖像里的雷达画法，把 {axis,score} 直接喂进去
  return ptRadarSVG(radar.map((r) => ({ axis: r.axis, score: r.score })), 300);
}

// 把一句中文情绪基调粗略判成 暖 / 冷 / 中性，用于时间线着色
function moodTone(text) {
  const t = String(text || "");
  const warm = /暖|甜|亲密|开心|愉快|轻松|和谐|平和|温馨|温暖|幸福|默契|热|好|喜悦|安心|被在乎|被爱/;
  const cold = /冷|紧张|摩擦|争执|疏离|低落|压抑|焦虑|失望|委屈|吵|淡|敷衍|回避|沉默|生气|不满|尴尬|距离/;
  if (warm.test(t) && !cold.test(t)) return "warm";
  if (cold.test(t)) return "cold";
  return "neutral";
}

// 关系温度计：用雷达均分当一个 0-100 的总体「温度」
function relTempGauge(radar) {
  if (!radar || !radar.length) return "";
  const avg = Math.round(radar.reduce((s, r) => s + (r.score || 0), 0) / radar.length);
  let label = "需要修复", cls = "cold";
  if (avg >= 75) { label = "温暖稳固"; cls = "warm"; }
  else if (avg >= 60) { label = "总体良好"; cls = "ok"; }
  else if (avg >= 45) { label = "冷热交替"; cls = "mild"; }
  return `<div class="rel-gauge ${cls}">
    <div class="rel-gauge-ring" style="--pct:${avg}">
      <div class="rel-gauge-num">${avg}<span>°</span></div>
    </div>
    <div class="rel-gauge-label">关系温度 · ${label}</div>
  </div>`;
}

// 情绪基调时间线：每段一格，按暖/冷/中性着色，hover 看小结
function relTimelineViz(timeline) {
  if (!timeline || !timeline.length) return "";
  const cells = timeline.map((t, i) => {
    const tone = moodTone(t.mood);
    const who = t.initiator || "";
    const tip = `${esc(t.label || ("第" + (i + 1) + "段"))}：${esc(t.mood || "—")}` +
      (who ? ` · 主动方：${esc(who)}` : "");
    return `<div class="rel-tl-cell ${tone}" title="${tip}">
      <span class="rel-tl-dot"></span>
      <span class="rel-tl-mood">${esc((t.mood || "").slice(0, 14))}</span>
    </div>`;
  }).join("");
  return `<div class="panel"><h2>情绪走势</h2>
    <div class="rel-tl">${cells}</div>
    <div class="rel-tl-legend"><span class="warm">暖</span><span class="neutral">平</span><span class="cold">冷</span></div>
  </div>`;
}

// 主动度天平：统计谁更主动发起话题
function relInitiatorBar(timeline, me, her) {
  if (!timeline || !timeline.length) return "";
  let mine = 0, hers = 0, both = 0;
  timeline.forEach((t) => {
    const v = String(t.initiator || "");
    if (/她|女/.test(v)) hers++;
    else if (/我|他|男/.test(v)) mine++;
    else if (v) both++;
  });
  const total = mine + hers + both;
  if (!total) return "";
  const pm = Math.round(mine / total * 100), ph = Math.round(hers / total * 100), pb = 100 - pm - ph;
  const meLab = (me && me !== "我") ? me : "我";
  const herLab = (her && her !== "她") ? her : "她";
  return `<div class="panel"><h2>谁更主动</h2>
    <div class="rel-bal">
      <div class="rel-bal-seg me" style="width:${pm}%" title="${esc(meLab)} 主动 ${pm}%"></div>
      <div class="rel-bal-seg both" style="width:${pb}%" title="双方均衡 ${pb}%"></div>
      <div class="rel-bal-seg her" style="width:${ph}%" title="${esc(herLab)} 主动 ${ph}%"></div>
    </div>
    <div class="rel-bal-legend">
      <span><i class="me"></i>${esc(meLab)} ${pm}%</span>
      <span><i class="both"></i>均衡 ${pb}%</span>
      <span><i class="her"></i>${esc(herLab)} ${ph}%</span>
    </div>
  </div>`;
}

function renderRelAnalysis(a, me, her, mode) {
  a = a || {};
  mode = mode || a.mode || "structured";
  const host = $("#rel-analysis");
  const radar = (a.radar && a.radar.length) ? `<div class="panel rel-radar-panel"><h2>关系雷达</h2>${relRadarSVG(a.radar)}</div>` : "";
  const person = (label, p) => {
    if (!p || (!p.state && !p.needs && !p.style)) return "";
    return `<div class="rel-person">
      <h3>${esc(label)}</h3>
      ${p.state ? `<div class="rel-pl"><span>状态</span>${esc(p.state)}</div>` : ""}
      ${p.needs ? `<div class="rel-pl"><span>可能的需求</span>${esc(p.needs)}</div>` : ""}
      ${p.style ? `<div class="rel-pl"><span>沟通风格</span>${esc(p.style)}</div>` : ""}
    </div>`;
  };
  const cards = (a.cards || []).map((c) => {
    const [tag, cls] = REL_CARD_TAG[c.type] || ["观察", ""];
    return `<div class="rel-card ${cls}">
      <div class="rel-card-head"><span class="rel-card-tag">${tag}</span><span class="rel-card-title">${esc(c.title)}</span></div>
      <div class="rel-card-text">${esc(c.text)}</div>
      ${c.en_term ? `<div class="rel-card-en">${esc(c.en_term)}</div>` : ""}
    </div>`;
  }).join("");

  // 谁是谁：blob 模式下 AI 是推断出来的，给用户核对 + 纠正的机会
  let whois = "";
  if (a.whois) {
    const correct = (mode === "blob")
      ? `<div class="rel-whois-act">
           <span>我认反了？</span>
           <button class="btn ghost sm" id="rel-swap-btn">对调身份，重新分析</button>
         </div>`
      : "";
    whois = `<div class="rel-whois">
      <div class="rel-whois-head">🧩 我是这样区分你们俩的${mode === "blob" ? "（这段没有名字，是我推断的）" : ""}</div>
      <div class="rel-whois-text">${esc(a.whois)}</div>
      ${correct}
    </div>`;
  }

  const gauge = relTempGauge(a.radar);
  const topRow = (gauge || radar)
    ? `<div class="rel-top">${gauge}${radar}</div>`
    : "";

  host.innerHTML = `
    ${a.summary ? `<div class="rel-summary">${esc(a.summary)}</div>` : ""}
    ${whois}
    ${topRow}
    ${relTimelineViz(a.timeline)}
    ${relInitiatorBar(a.timeline, me, her)}
    <div class="rel-persons">${person((her && her !== "她") ? "她（" + her + "）" : "她", a.her)}${person((me && me !== "我") ? "我（" + me + "）" : "我", a.me)}</div>
    ${cards ? `<div class="panel"><h2>观察</h2><div class="rel-cards">${cards}</div></div>` : ""}
    ${a.note ? `<div class="rel-note"><span class="rel-note-mark">给你的一句话</span>${esc(a.note)}</div>` : ""}
  `;

  const swapBtn = $("#rel-swap-btn");
  if (swapBtn) swapBtn.onclick = () => {
    if (!relActive) return;
    if (!confirm("把「我」和「她」对调，再重新分析一次？")) return;
    runAnalyze(relActive, "", { swap: !relCurrentSwap });
  };

  // 顶部操作条：追加新对话 / 重新分析全文（内容更新后旧分析会标记过时）
  const sess = relSessions.find((x) => x.id === relActive) || {};
  const stale = !!sess.analysis_stale;
  const bar = document.createElement("div");
  bar.className = "rel-actionbar";
  bar.innerHTML =
    `${stale ? '<span class="rel-stale">⚠ 有新追加的对话还没纳入分析</span>' : ""}
     <button class="btn ghost sm" id="rel-append-btn">＋ 追加新对话</button>
     <button class="btn ${stale ? "primary" : "mist"} sm" id="rel-reanalyze-btn">重新分析全文</button>`;
  host.insertBefore(bar, host.firstChild);
  const appendBtn = $("#rel-append-btn");
  if (appendBtn) appendBtn.onclick = () => openAppendModal(relActive);
  const reBtn = $("#rel-reanalyze-btn");
  if (reBtn) reBtn.onclick = () => {
    if (!relActive) return;
    const meName = (mode === "structured") ? (sess.me_name || me || "") : "";
    runAnalyze(relActive, meName, { swap: relCurrentSwap });
  };
}

// ---------- 导入流程 ----------
let relAppendTo = null;   // 非空时，导入弹窗处于「追加到已有会话」模式

function openImportModal() {
  relImport = null;
  relAppendTo = null;
  $("#ci-title").textContent = "导入聊天记录";
  $("#ci-name-label").style.display = "";
  $("#ci-name").value = "";
  $("#ci-text").value = "";
  $("#ci-text").placeholder = "在微信里选中和她的一段消息，复制，粘贴到这里。\n不用昵称、不用时间也行，AI 会自己推断谁是谁。";
  $("#ci-detect").style.display = "none";
  $("#ci-detect").innerHTML = "";
  $("#ci-next").style.display = "";
  $("#ci-next").textContent = "下一步";
  $("#ci-analyze").style.display = "none";
  $("#chatimport-modal").classList.remove("hidden");
}

function openAppendModal(sid) {
  relImport = null;
  relAppendTo = sid;
  $("#ci-title").textContent = "追加新对话";
  $("#ci-name-label").style.display = "none";
  $("#ci-text").value = "";
  $("#ci-text").placeholder = "把新发生的对话粘贴进来，会接在这段记录后面。\n之后可以在累积后的全文上重新分析。";
  $("#ci-detect").style.display = "none";
  $("#ci-detect").innerHTML = "";
  $("#ci-next").style.display = "";
  $("#ci-next").textContent = "追加并保存";
  $("#ci-analyze").style.display = "none";
  $("#chatimport-modal").classList.remove("hidden");
}
function openImportForAnalyze(session) {
  // 已有会话直接进“确认/选我是谁 + 分析”态，不重新上传
  relImport = null;
  $("#ci-name").value = session.name || "";
  $("#ci-text").value = "";
  $("#ci-next").style.display = "none";
  $("#ci-detect").style.display = "none";
  $("#ci-analyze").style.display = "none";
  const mode = session.mode || (session.speakers && session.speakers.length ? "structured" : "blob");
  renderDetect({ id: session.id, mode, speakers: session.speakers });
  $("#chatimport-modal").classList.remove("hidden");
}
const btnImport = $("#btn-import-chat");
if (btnImport) btnImport.onclick = openImportModal;
const ciCancel = $("#ci-cancel");
if (ciCancel) ciCancel.onclick = () => $("#chatimport-modal").classList.add("hidden");
const ciDrop = $("#ci-drop");
if (ciDrop) ciDrop.onclick = () => $("#ci-file").click();
const CHAT_IMPORT_MAX_BYTES = 5 * 1024 * 1024;
const ciFile = $("#ci-file");
if (ciFile) ciFile.onchange = (ev) => {
  const file = ev.target.files[0];
  if (!file) return;
  if (file.size > CHAT_IMPORT_MAX_BYTES) {
    toast("单次聊天导入不能超过 5 MB。");
    ev.target.value = "";
    return;
  }
  const reader = new FileReader();
  reader.onload = () => { $("#ci-text").value = reader.result; $("#ci-drop").textContent = file.name; };
  reader.readAsText(file, "utf-8");
};

const ciNext = $("#ci-next");
if (ciNext) ciNext.onclick = async () => {
  const text = $("#ci-text").value.trim();
  if (!text) { toast("先上传或粘贴聊天记录"); return; }
  if (new Blob([text]).size > CHAT_IMPORT_MAX_BYTES) {
    toast("单次聊天导入或追加不能超过 5 MB。");
    return;
  }

  // 追加模式：把新内容接到已有会话后面
  if (relAppendTo) {
    overlay("正在追加…");
    try {
      const session = relSessions.find((item) => item.id === relAppendTo) || {};
      let fullText = "";
      let previousText = "";
      if (session.storage_mode === "local") {
        previousText = await localDataGet(session.local_storage_key);
        if (typeof previousText !== "string") throw new Error("聊天原文只在原来的设备中，当前浏览器无法追加");
        const separator = `\n\n----（追加于 ${new Date().toLocaleString("zh-CN", { hour12: false })}）----\n`;
        fullText = previousText.trim()
          ? previousText.replace(/\s+$/, "") + separator + text + "\n"
          : text + "\n";
        if (new Blob([fullText]).size > 10 * 1024 * 1024) throw new Error("单个聊天会话累计不能超过 10 MB");
        await localDataPut(session.local_storage_key, fullText, "chat-text");
      }
      const r = await fetch("/api/chatlog/append", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: relAppendTo, text, full_text: fullText }),
      });
      if (r.status === 401) { overlay(null); location.href = "/login"; return; }
      const ctype = r.headers.get("Content-Type") || "";
      if (!ctype.includes("application/json")) {
        overlay(null);
        toast(r.status === 404 ? "接口不存在：请重启/重新部署服务器后再试。" : `服务器没返回有效数据（HTTP ${r.status}）。`);
        return;
      }
      const d = await r.json();
      overlay(null);
      if (d.error) { toast(d.error); return; }
      const sid = relAppendTo;
      relAppendTo = null;
      $("#chatimport-modal").classList.add("hidden");
      await loadChatlogs();
      await openRelSession(sid);
      if (confirm("已追加。要现在在累积后的全文上重新分析吗？")) {
        const sess = relSessions.find((x) => x.id === sid) || {};
        const meName = (sess.mode === "structured") ? (sess.me_name || "") : "";
        runAnalyze(sid, meName, { swap: relCurrentSwap });
      } else {
        toast("已保存，稍后可点「重新分析全文」。");
      }
    } catch (e) { overlay(null); toast("追加失败：" + e); }
    return;
  }

  overlay("正在解析…");
  try {
    await requestPersistentLocalStorage();
    const localStorageKey = localPrivateKey("chat");
    await localDataPut(localStorageKey, text, "chat-text");
    const r = await fetch("/api/chatlog/import", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: $("#ci-name").value,
        text,
        storage_mode: "local",
        local_storage_key: localStorageKey,
      }),
    });
    if (r.status === 401) { overlay(null); location.href = "/login"; return; }
    const ctype = r.headers.get("Content-Type") || "";
    if (!ctype.includes("application/json")) {
      overlay(null);
      toast(r.status === 404
        ? "接口不存在：服务器可能还是旧版本，请重启/重新部署后再试。"
        : `服务器没有返回有效数据（HTTP ${r.status}）。`);
      return;
    }
    const d = await r.json();
    overlay(null);
    if (d.error) { toast(d.error); return; }
    relImport = d;
    $("#ci-next").style.display = "none";
    renderDetect(d);
    loadChatlogs();
  } catch (e) { overlay(null); toast("解析失败：" + e); }
};

// imp: 导入结果或已有会话，需含 {id, mode, speakers}
function renderDetect(imp) {
  relImport = relImport || {};
  relImport.id = imp.id;
  relImport.speakers = imp.speakers || [];
  relImport.mode = imp.mode || (relImport.speakers.length ? "structured" : "blob");
  const box = $("#ci-detect");

  // blob 模式：没有昵称，由 AI 推断谁是谁，直接可分析
  if (relImport.mode === "blob") {
    relImport.me_name = "";
    box.innerHTML = '<div class="ci-blob-note">这是整段文本，没有昵称和时间。<b>AI 会自动推断</b>哪句是你、哪句是她，再分析你们各自的状态。直接点「开始分析」即可。</div>';
    box.style.display = "";
    $("#ci-analyze").style.display = "";
    return;
  }

  // structured 模式：让用户选「哪个是我」
  if (!relImport.speakers.length) {
    box.innerHTML = '<div class="muted-block">没识别出说话人。</div>';
    box.style.display = "";
    return;
  }
  box.innerHTML = `<div class="ci-detect-q">哪个是「我」？</div>
    <div class="ci-detect-opts">` + relImport.speakers.map((s) =>
      `<button type="button" class="ci-me-opt" data-name="${esc(s.name)}">${esc(s.name)} <span>${s.count}条</span></button>`
    ).join("") + "</div>";
  box.style.display = "";
  $("#ci-analyze").style.display = "";
  relImport.me_name = relImport.speakers[0].name;
  $$("#ci-detect .ci-me-opt").forEach((b, i) => {
    if (i === 0) b.classList.add("active");
    b.onclick = () => {
      $$("#ci-detect .ci-me-opt").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      relImport.me_name = b.dataset.name;
    };
  });
}

const ciAnalyze = $("#ci-analyze");
if (ciAnalyze) ciAnalyze.onclick = () => {
  if (!relImport || !relImport.id) { toast("请先解析一段对话"); return; }
  $("#chatimport-modal").classList.add("hidden");
  runAnalyze(relImport.id, relImport.me_name);
};

async function runAnalyze(sid, meName, opts) {
  opts = opts || {};
  const swap = !!opts.swap;
  relCurrentSwap = swap;
  relActive = sid;
  $("#rel-analysis").innerHTML = "";
  $("#rel-chat-panel").style.display = "none";
  const prog = $("#rel-progress");
  prog.style.display = "";
  prog.innerHTML = `<div class="rel-prog-text">${swap ? "正在对调身份重新分析…" : "正在准备…"}</div><div class="rel-prog-bar"><i style="width:0%"></i></div>`;
  try {
    const session = relSessions.find((item) => item.id === sid) || {};
    let localText = "";
    if (session.storage_mode === "local") {
      localText = await localDataGet(session.local_storage_key);
      if (typeof localText !== "string" || !localText.trim()) {
        prog.style.display = "none";
        toast("聊天原文只在原来的设备中，请回到保存它的浏览器。");
        return;
      }
    }
    const resp = await fetch("/api/chatlog/analyze", {
      method: "POST", headers: aiRequestHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ id: sid, me_name: meName, swap, text: localText }),
    });
    if (resp.status === 401) { location.href = "/login"; return; }
    const ctype = resp.headers.get("Content-Type") || "";
    if (!resp.ok || ctype.includes("application/json")) {
      let d = {}; try { d = await resp.json(); } catch (e) {}
      prog.style.display = "none";
      toast(d.error || "分析失败"); return;
    }
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const parts = buf.split("\n\n");
      buf = parts.pop();
      for (const p of parts) {
        const line = p.trim();
        if (!line.startsWith("data:")) continue;
        const data = line.slice(5).trim();
        if (data === "[DONE]") continue;
        let obj; try { obj = JSON.parse(data); } catch (e) { continue; }
        if (obj.error) { prog.innerHTML = `<div class="rel-prog-text">出错了：${esc(obj.error)}</div>`; toast(obj.error); }
        else if (obj.stage === "chunk") {
          const pct = Math.round((obj.i - 1) / obj.total * 90);
          const label = obj.label ? `（${obj.label}）` : "";
          prog.querySelector(".rel-prog-text").textContent = `正在读第 ${obj.i}/${obj.total} 段${label}…`;
          prog.querySelector(".rel-prog-bar i").style.width = pct + "%";
        } else if (obj.stage === "reduce") {
          prog.querySelector(".rel-prog-text").textContent = "正在汇总整体关系状态…";
          prog.querySelector(".rel-prog-bar i").style.width = "94%";
        } else if (obj.stage === "done") {
          prog.querySelector(".rel-prog-bar i").style.width = "100%";
          setTimeout(() => { prog.style.display = "none"; }, 400);
          renderRelAnalysis(obj.analysis, obj.me_name, obj.her_name, obj.mode);
          setupRelChat(sid);
          loadChatlogs();
        }
      }
    }
  } catch (e) { prog.style.display = "none"; toast("分析失败：" + e); }
  finally { loadAccount(); }
}

// ---------- 关系对话 ----------
function setupRelChat(sid) {
  $("#rel-chat-panel").style.display = "";
  relChat = [];
  renderRelChat();
}
function renderRelChat() {
  const log = $("#rel-chat-log");
  if (!log) return;
  log.innerHTML = relChat.map((m) =>
    `<div class="msg ${m.role}"><div class="role">${m.role === "user" ? "我" : "朋友"}</div><div class="msg-text">${m.role === "assistant" ? renderMessageMarkdown(m.content) : renderPlainText(m.content)}</div></div>`
  ).join("");
  log.scrollTop = log.scrollHeight;
}
async function sendRelMessage() {
  const ta = $("#rel-chat-text");
  const text = ta.value.trim();
  if (!text) return;
  if (!relActive) { toast("先选一段已分析的对话"); return; }
  relChat.push({ role: "user", content: text });
  ta.value = ""; ta.style.height = "auto";
  relChat.push({ role: "assistant", content: "" });
  const idx = relChat.length - 1;
  renderRelChat();

  // 流式渲染：只更新最后一个气泡的文本节点，不整段重建 DOM（避免闪烁/卡顿）
  const log = $("#rel-chat-log");
  const bubble = log ? log.querySelector(".msg.assistant:last-child .msg-text") : null;
  let pending = false;
  const flush = () => {
    pending = false;
    if (bubble) bubble.innerHTML = renderMessageMarkdown(relChat[idx].content);
    if (log) log.scrollTop = log.scrollHeight;
  };
  const schedule = () => { if (!pending) { pending = true; requestAnimationFrame(flush); } };

  try {
    const resp = await fetch("/api/relation-chat", {
      method: "POST", headers: aiRequestHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ id: relActive, messages: relChat.slice(0, idx).map((m) => ({ role: m.role, content: m.content })) }),
    });
    if (resp.status === 401) { location.href = "/login"; return; }
    const ctype = resp.headers.get("Content-Type") || "";
    if (!resp.ok || ctype.includes("application/json")) {
      let d = {}; try { d = await resp.json(); } catch (e) {}
      relChat[idx].content = "⚠️ " + (d.error || "发送失败");
      renderRelChat(); toast(d.error || "发送失败"); return;
    }
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const parts = buf.split("\n\n");
      buf = parts.pop();
      for (const p of parts) {
        const line = p.trim();
        if (!line.startsWith("data:")) continue;
        const data = line.slice(5).trim();
        if (data === "[DONE]") continue;
        try {
          const obj = JSON.parse(data);
          if (obj.error) relChat[idx].content += "\n[错误] " + obj.error;
          else if (obj.delta) relChat[idx].content += obj.delta;
          schedule();
        } catch (e) {}
      }
    }
    flush();
  } catch (e) { relChat[idx].content += "\n[连接错误] " + e; renderRelChat(); }
  loadAccount();
}
const relSendBtn = $("#rel-chat-send");
if (relSendBtn) relSendBtn.onclick = sendRelMessage;
const relChatText = $("#rel-chat-text");
if (relChatText) {
  relChatText.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendRelMessage(); }
  });
  relChatText.addEventListener("input", function () {
    this.style.height = "auto"; this.style.height = Math.min(this.scrollHeight, 200) + "px";
  });
}

// ---------- 初始化 ----------
renderChat();
renderChatModelChoice();
refreshStatus();
accountReady = loadAccount();
loadKnowledge();

$$("#first-run [data-starter-prompt]").forEach((button) => {
  button.onclick = () => startGuidedChat(button.dataset.starterPrompt);
});
