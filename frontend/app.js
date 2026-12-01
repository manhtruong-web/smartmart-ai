const API = window.SMARTMART_API_BASE || (
  ["localhost", "127.0.0.1"].includes(window.location.hostname)
    && window.location.port === "5500"
    ? "http://127.0.0.1:8010"
    : ""
);
const CHAT_HISTORY_KEY = "smartmart-chat-history";
const CHAT_SESSION_FALLBACK_KEY = "smartmart-chat-session-fallback";
const CHAT_SESSION_POINTER_KEY = "smartmart-chat-session-pointer";
const CHAT_SESSION_CLEAR_PENDING_KEY = "smartmart-chat-session-clear-pending";
const CHAT_SESSION_DB_NAME = "smartmart-ai-session";
const CHAT_SESSION_DB_VERSION = 1;
const CHAT_PRODUCTS_KEY = "smartmart-chat-products";
const CHAT_CONVERSATION_ID_KEY = "smartmart-chat-conversation-id";
const CHAT_SESSION_KEY = "smartmart-chat-session-key";
const CHAT_INVITATION_DISMISSED_KEY = "smartmart-chat-invitation-dismissed";
const CART_KEY = "smartmart-cart";
const PRODUCT_PAGE_SIZE = 50;
const state = {
  chatHistory: loadChatHistory(),
  conversationId: loadChatConversationId(),
  sessionKey: loadChatSessionKey(),
  activeCategory: "",
  categories: [],
  brands: [],
  selectedBrands: new Set(),
  showAllCategories: false,
  showAllBrands: false,
  totalProducts: 0,
  maxPriceLimit: 500000,
  viewMode: "grid",
  productsById: new Map(),
  pendingImageFile: null,
  pendingImageLoading: false,
  pendingImageSending: false,
  pendingImageThumbnail: "",
  cart: loadCart(),
  recentProductIds: loadRecentProductIds(),
  searchOffset: 0,
  searchRequestId: 0
};
const productList = document.querySelector("#productList");
let searchAbortController = null;
let keywordSearchTimer = null;
let invitationTimer = null;
let invitationHideTimer = null;
let invitationConcealTimer = null;
let chatCloseTimer = null;
let cartToastTimer = null;
let cartToastDismissTimer = null;
let chatRequestId = 0;
let isResettingChat = false;
let invitationIndex = 0;
const chatInvitationMessages = [
  "Xin chào! Mình có thể giúp gì cho bạn? 👋",
  "Bạn đang tìm sản phẩm nào hôm nay? 🛒",
  "Để mình tìm sản phẩm phù hợp với bạn nhé! ✨",
  "Muốn biết sản phẩm nào đang giảm giá không? 🎁",
  "Hỏi mình về giá và tình trạng tồn kho nhé!"
];
let chatInvitationDismissedForSession = false;
try {
  chatInvitationDismissedForSession = sessionStorage.getItem(CHAT_INVITATION_DISMISSED_KEY) === "true";
} catch (error) {
  console.warn("Không thể đọc tùy chọn lời mời chatbot:", error.name);
}

function hideChatInvitation(dismiss = false) {
  clearTimeout(invitationTimer);
  clearTimeout(invitationHideTimer);
  clearTimeout(invitationConcealTimer);
  const wrapper = document.querySelector("#chatInvitationWrap");
  wrapper.classList.remove("is-visible");
  invitationConcealTimer = setTimeout(() => { wrapper.hidden = true; }, 180);
  if (dismiss) {
    chatInvitationDismissedForSession = true;
    try {
      sessionStorage.setItem(CHAT_INVITATION_DISMISSED_KEY, "true");
    } catch (error) {
      console.warn("Không thể lưu tùy chọn lời mời chatbot:", error.name);
    }
  }
}

function scheduleChatInvitation(delay) {
  clearTimeout(invitationTimer);
  if (chatInvitationDismissedForSession) return;
  invitationTimer = setTimeout(showChatInvitation, delay);
}

function showChatInvitation() {
  const panel = document.querySelector("#assistant");
  const question = document.querySelector("#question");
  if (chatInvitationDismissedForSession || !panel.hidden || document.activeElement === question || question.value.trim()) return;
  clearTimeout(invitationConcealTimer);
  const wrapper = document.querySelector("#chatInvitationWrap");
  document.querySelector("#chatInvitationText").textContent =
    chatInvitationMessages[invitationIndex++ % chatInvitationMessages.length];
  wrapper.hidden = false;
  requestAnimationFrame(() => wrapper.classList.add("is-visible"));
  invitationHideTimer = setTimeout(() => {
    wrapper.classList.remove("is-visible");
    invitationConcealTimer = setTimeout(() => {
      wrapper.hidden = true;
      scheduleChatInvitation(5500);
    }, 180);
  }, 4500);
}

function openChat() {
  const panel = document.querySelector("#assistant");
  const toggle = document.querySelector("#chatToggle");
  clearTimeout(chatCloseTimer);
  hideChatInvitation();
  panel.classList.remove("is-closing");
  panel.hidden = false;
  toggle.hidden = true;
  toggle.setAttribute("aria-expanded", "true");
  document.querySelector("#question").focus();
}

function closeChat() {
  const panel = document.querySelector("#assistant");
  const toggle = document.querySelector("#chatToggle");
  panel.classList.add("is-closing");
  toggle.hidden = false;
  toggle.setAttribute("aria-expanded", "true");
  toggle.focus({ preventScroll: true });
  chatCloseTimer = setTimeout(() => {
    panel.hidden = true;
    panel.classList.remove("is-closing");
    scheduleChatInvitation(2500);
  }, 200);
}

function closeDialogWithMotion(dialog) {
  if (!dialog.open || dialog.classList.contains("is-closing")) return;
  if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    dialog.close();
    return;
  }
  dialog.classList.add("is-closing");
  setTimeout(() => {
    if (!dialog.open) return;
    dialog.classList.remove("is-closing");
    dialog.close();
  }, 180);
}

function loadChatHistory() {
  try {
    const stored = JSON.parse(localStorage.getItem(CHAT_HISTORY_KEY) || "[]");
    if (!Array.isArray(stored)) return [];
    return stored
      .filter(item => item && ["user", "assistant"].includes(item.role) && typeof item.content === "string")
      .map(item => ({
        role: item.role,
        content: item.content,
        ...(isChatHistoryImage(item.image) ? { image: item.image } : {}),
        ...(item.response && typeof item.response === "object" ? { response: item.response } : {}),
        ...(Number.isInteger(item.message_id) ? { message_id: item.message_id } : {}),
        ...(typeof item.created_at === "string" ? { created_at: item.created_at } : {})
      }));
  } catch (error) {
    console.warn("Không thể khôi phục lịch sử hội thoại:", error.name);
    return [];
  }
}

let chatSessionDbPromise = null;
let chatSessionWriteQueue = Promise.resolve();

function openChatSessionDb() {
  if (!globalThis.indexedDB) return Promise.reject(new Error("IndexedDB is unavailable"));
  if (chatSessionDbPromise) return chatSessionDbPromise;
  chatSessionDbPromise = new Promise((resolve, reject) => {
    const request = indexedDB.open(CHAT_SESSION_DB_NAME, CHAT_SESSION_DB_VERSION);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains("sessions")) db.createObjectStore("sessions", { keyPath: "id" });
      if (!db.objectStoreNames.contains("images")) db.createObjectStore("images", { keyPath: "key" });
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error || new Error("Could not open IndexedDB"));
    request.onblocked = () => reject(new Error("IndexedDB upgrade is blocked"));
  }).catch(error => {
    chatSessionDbPromise = null;
    throw error;
  });
  return chatSessionDbPromise;
}

function dataUrlToBlob(value) {
  if (typeof value !== "string") return null;
  const match = value.match(/^data:(image\/(?:jpeg|png|webp|gif));base64,([a-z\d+/=]+)$/i);
  if (!match) return null;
  const binary = atob(match[2]);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  return new Blob([bytes], { type: match[1] });
}

function base64ToBlob(value, mimeType) {
  if (typeof value !== "string" || !/^image\/(?:jpeg|png|webp|gif)$/i.test(String(mimeType || ""))) return null;
  try {
    const binary = atob(value);
    const bytes = new Uint8Array(binary.length);
    for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
    return new Blob([bytes], { type: mimeType });
  } catch (_) {
    return null;
  }
}

function blobToDataUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(typeof reader.result === "string" ? reader.result : "");
    reader.onerror = () => reject(reader.error || new Error("Could not encode a saved chat image"));
    reader.readAsDataURL(blob);
  });
}

async function imageReferenceToDataUrl(value, blobKey = "") {
  if (typeof value === "string" && value.startsWith("data:image/")) return value;
  let blob = null;
  if (typeof value === "string" && value.startsWith("blob:")) {
    try {
      const response = await fetch(value);
      if (response.ok) blob = await response.blob();
    } catch (_) {
      // The object URL may have been revoked; try the durable IndexedDB copy.
    }
  }
  if (!blob && blobKey) {
    try {
      blob = await readChatImageBlob(blobKey);
    } catch (_) {
      // The fallback below reports a storage error if this image cannot be copied.
    }
  }
  if (!blob || !/^image\/(?:jpeg|png|webp|gif)$/i.test(blob.type || "")) return "";
  return blobToDataUrl(blob);
}

async function buildLocalStorageFallback() {
  const messages = JSON.parse(JSON.stringify(state.chatHistory));
  for (const message of messages) {
    if (typeof message.image === "string" && message.image.startsWith("blob:")) {
      const image = await imageReferenceToDataUrl(message.image, message.image_blob_key);
      if (image) message.image = image;
      else delete message.image;
    }
    const parts = message.response?.content_parts;
    if (!Array.isArray(parts)) continue;
    for (const part of parts) {
      if (part?.type !== "image" || typeof part.data === "string") continue;
      const image = await imageReferenceToDataUrl(part.blob_url, part.blob_key);
      if (image) {
        part.data = image.slice(image.indexOf(",") + 1);
        part.mime_type = image.slice(5, image.indexOf(";"));
      }
      delete part.blob_url;
      delete part.blob_key;
    }
  }
  return messages;
}

function buildChatSessionRecord() {
  const messages = JSON.parse(JSON.stringify(state.chatHistory));
  const imageAssets = [];
  messages.forEach((message, messageIndex) => {
    const messageKey = message.client_id || `message-${messageIndex}`;
    if (typeof message.image === "string" && message.image.startsWith("data:image/")) {
      const blob = dataUrlToBlob(message.image);
      if (blob) {
        const key = `${state.sessionKey}:${messageKey}:user-image`;
        imageAssets.push({ key, blob });
        message.image_blob_key = key;
        delete message.image;
      }
    } else if (message.image_blob_key) {
      delete message.image;
    }
    const parts = message.response?.content_parts;
    if (!Array.isArray(parts)) return;
    parts.forEach((part, partIndex) => {
      if (part?.type !== "image") return;
      if (typeof part.data === "string") {
        const blob = base64ToBlob(part.data, part.mime_type);
        if (blob) {
          const key = `${state.sessionKey}:${messageKey}:part-${partIndex}`;
          imageAssets.push({ key, blob });
          part.blob_key = key;
          delete part.data;
        }
      }
      delete part.blob_url;
    });
  });
  const products = messages.flatMap(message =>
    message.role === "assistant" && Array.isArray(message.response?.products) ? message.response.products : []
  );
  const recipes = messages.flatMap(message =>
    message.role === "assistant" && Array.isArray(message.response?.recipes) ? message.response.recipes : []
  );
  return {
    record: {
      id: state.sessionKey,
      version: 1,
      conversationId: state.conversationId,
      updatedAt: new Date().toISOString(),
      messages,
      products,
      recipes,
      imageKeys: imageAssets.map(asset => asset.key),
      recentProductIds: state.recentProductIds
    },
    imageAssets
  };
}

function writeChatSessionRecord(record, imageAssets) {
  return openChatSessionDb().then(db => new Promise((resolve, reject) => {
    const transaction = db.transaction(["sessions", "images"], "readwrite");
    transaction.objectStore("sessions").put(record);
    imageAssets.forEach(asset => transaction.objectStore("images").put(asset));
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error || new Error("Could not save the chat session"));
    transaction.onabort = () => reject(transaction.error || new Error("Chat session save was aborted"));
  }));
}

function readChatSessionRecord() {
  return openChatSessionDb().then(db => new Promise((resolve, reject) => {
    const transaction = db.transaction("sessions", "readonly");
    const request = transaction.objectStore("sessions").get(state.sessionKey);
    request.onsuccess = () => resolve(request.result || null);
    request.onerror = () => reject(request.error || new Error("Could not read the chat session"));
  }));
}

function readChatImageBlob(key) {
  return openChatSessionDb().then(db => new Promise((resolve, reject) => {
    const transaction = db.transaction("images", "readonly");
    const request = transaction.objectStore("images").get(key);
    request.onsuccess = () => resolve(request.result?.blob || null);
    request.onerror = () => reject(request.error || new Error("Could not read a saved chat image"));
  }));
}

async function clearSavedChatSession(sessionKey = state.sessionKey) {
  await chatSessionWriteQueue.catch(() => {});
  try {
    const db = await openChatSessionDb();
    await new Promise((resolve, reject) => {
      const transaction = db.transaction(["sessions", "images"], "readwrite");
      transaction.objectStore("sessions").delete(sessionKey);
      const cursorRequest = transaction.objectStore("images").openCursor();
      cursorRequest.onsuccess = () => {
        const cursor = cursorRequest.result;
        if (!cursor) return;
        if (String(cursor.key).startsWith(`${sessionKey}:`)) cursor.delete();
        cursor.continue();
      };
      transaction.oncomplete = () => resolve();
      transaction.onerror = () => reject(transaction.error || new Error("Could not clear the current chat session"));
      transaction.onabort = () => reject(transaction.error || new Error("Chat session clear was aborted"));
    });
    return true;
  } catch (error) {
    console.warn("Could not clear the IndexedDB session:", error.name);
    return false;
  }
}

async function restoreChatSessionAssets(record) {
  const messages = Array.isArray(record.messages) ? record.messages : [];
  for (const message of messages) {
    if (message.image_blob_key) {
      const blob = await readChatImageBlob(message.image_blob_key);
      if (blob) message.image = URL.createObjectURL(blob);
      else message.image_unavailable = true;
    }
    const parts = message.response?.content_parts;
    if (!Array.isArray(parts)) continue;
    for (const part of parts) {
      if (part?.blob_key) {
        const blob = await readChatImageBlob(part.blob_key);
        if (blob) part.blob_url = URL.createObjectURL(blob);
        else part.image_unavailable = true;
      }
    }
  }
  return messages;
}

function showSessionPersistenceIssue(message) {
  const notice = document.querySelector("#chatPersistenceNotice");
  if (!notice) return;
  notice.textContent = message;
  notice.hidden = false;
}

async function persistChatHistory() {
  if (isResettingChat) return;
  const { record, imageAssets } = buildChatSessionRecord();
  try {
    localStorage.setItem(CHAT_SESSION_POINTER_KEY, JSON.stringify({
      version: 1,
      sessionKey: state.sessionKey,
      conversationId: state.conversationId,
      updatedAt: record.updatedAt
    }));
    if (state.conversationId) localStorage.setItem(CHAT_CONVERSATION_ID_KEY, state.conversationId);
    localStorage.setItem(CHAT_PRODUCTS_KEY, JSON.stringify(state.recentProductIds));
  } catch (error) {
    console.warn("Could not save chat session metadata:", error.name);
  }

  const write = async () => {
    try {
      await writeChatSessionRecord(record, imageAssets);
      localStorage.removeItem(CHAT_SESSION_FALLBACK_KEY);
      const notice = document.querySelector("#chatPersistenceNotice");
      if (notice) notice.hidden = true;
    } catch (error) {
      console.warn("IndexedDB save failed; using localStorage fallback:", error.name);
      try {
        const fallbackMessages = await buildLocalStorageFallback();
        localStorage.setItem(CHAT_SESSION_FALLBACK_KEY, JSON.stringify({
          id: state.sessionKey,
          version: 1,
          conversationId: state.conversationId,
          updatedAt: record.updatedAt,
          messages: fallbackMessages,
          recentProductIds: state.recentProductIds
        }));
        const notice = document.querySelector("#chatPersistenceNotice");
        if (notice) {
          notice.textContent = "Phi\u00ean \u0111ang d\u00f9ng b\u1ea3n l\u01b0u d\u1ef1 ph\u00f2ng tr\u00ean tr\u00ecnh duy\u1ec7t.";
          notice.hidden = false;
        }
      } catch (fallbackError) {
        console.error("Chat session could not be persisted:", fallbackError.name);
        showSessionPersistenceIssue("Kh\u00f4ng \u0111\u1ee7 dung l\u01b0\u1ee3ng \u0111\u1ec3 l\u01b0u phi\u00ean chat tr\u00ean thi\u1ebft b\u1ecb.");
      }
    }
  };
  chatSessionWriteQueue = chatSessionWriteQueue.then(write, write);
  await chatSessionWriteQueue;
}

function isChatHistoryImage(value) {
  return typeof value === "string"
    && (/^data:image\/(?:jpeg|png|webp|gif);base64,/i.test(value) || value.startsWith("blob:"));
}

function chatContextHistory(entries) {
  return entries.slice(-12).map(({ role, content }) => ({ role, content }));
}

function loadChatConversationId() {
  try {
    const stored = localStorage.getItem(CHAT_CONVERSATION_ID_KEY) || "";
    return /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(stored)
      ? stored
      : null;
  } catch (error) {
    console.warn("Could not read current chat session id:", error.name);
    return null;
  }
}

function loadChatSessionKey() {
  try {
    const stored = localStorage.getItem(CHAT_SESSION_KEY) || "";
    if (/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(stored)) return stored;
    const generated = createBrowserUuid();
    localStorage.setItem(CHAT_SESSION_KEY, generated);
    return generated;
  } catch (error) {
    console.warn("Could not store current chat session id:", error.name);
    return createBrowserUuid();
  }
}

function createBrowserUuid() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, char => {
    const random = Math.floor(Math.random() * 16);
    return (char === "x" ? random : (random & 0x3) | 0x8).toString(16);
  });
}

function chatSessionUrl(path = "") {
  return `${API}/api/chat/session${path}?session_key=${encodeURIComponent(state.sessionKey)}`;
}

function renderChatHistory(messages) {
  const container = document.querySelector("#chatMessages");
  const welcome = document.querySelector("#chatWelcome");
  state.chatHistory = Array.isArray(messages) ? messages.map(item => ({
    role: item.role,
    content: String(item.content || ""),
    ...(isChatHistoryImage(item.image) ? { image: item.image } : {}),
    ...(item.response && typeof item.response === "object" ? { response: item.response } : {}),
    ...(Number.isInteger(item.message_id) ? { message_id: item.message_id } : {}),
    ...(typeof item.created_at === "string" ? { created_at: item.created_at } : {}),
    ...(typeof item.client_id === "string" ? { client_id: item.client_id } : {}),
    ...(typeof item.image_blob_key === "string" ? { image_blob_key: item.image_blob_key } : {}),
    ...(item.image_unavailable === true ? { image_unavailable: true } : {})
  })) : [];
  container.replaceChildren();
  container.hidden = state.chatHistory.length === 0;
  welcome.hidden = state.chatHistory.length > 0;
  state.recentProductIds = [];
  state.chatHistory.forEach(item => {
    if (item.role === "user") {
      if (isChatHistoryImage(item.image)) appendImageMessage(item.role, item.content, item.image, item.created_at);
      else if (item.image_unavailable) appendImageMessage(item.role, item.content, "", item.created_at, true);
      else appendMessage(item.role, item.content, item.created_at);
      return;
    }
    renderAssistantResponse(item.response || { answer: item.content }, { createdAt: item.created_at });
  });
  container.scrollTop = container.scrollHeight;
}

async function restoreCurrentChatSession() {
  let record = null;
  try {
    const indexedRecord = await readChatSessionRecord();
    if (indexedRecord?.version === 1 && indexedRecord.id === state.sessionKey) {
      indexedRecord.messages = await restoreChatSessionAssets(indexedRecord);
      record = indexedRecord;
    }
  } catch (error) {
    console.warn("IndexedDB restore failed; trying browser fallback:", error.name);
  }

  if (!record) {
    try {
      const fallback = JSON.parse(localStorage.getItem(CHAT_SESSION_FALLBACK_KEY) || "null");
      if (fallback?.version === 1 && fallback.id === state.sessionKey) record = fallback;
    } catch (error) {
      console.warn("Could not read the local chat session fallback:", error.name);
    }
  }

  const currentConversationId = record?.conversationId || state.conversationId;
  if (currentConversationId) {
    try {
      const serverSession = await requestJson(
        chatSessionUrl(`/${encodeURIComponent(currentConversationId)}`),
        { timeoutMs: 5000 }
      );
      const serverMessages = Array.isArray(serverSession.messages) ? serverSession.messages : [];
      const localMessages = Array.isArray(record?.messages)
        ? record.messages
        : Array.isArray(state.chatHistory) ? state.chatHistory : [];
      if (serverMessages.length >= localMessages.length) {
        let bestLocalOffset = 0;
        let bestMatchScore = -1;
        for (let offset = 0; offset <= serverMessages.length - localMessages.length; offset += 1) {
          let matchScore = 0;
          localMessages.forEach((localMessage, localIndex) => {
            const serverMessage = serverMessages[offset + localIndex];
            if (!serverMessage || serverMessage.role !== localMessage.role) return;
            matchScore += 2;
            if (serverMessage.content === localMessage.content) matchScore += 5;
            if (serverMessage.message_id != null && serverMessage.message_id === localMessage.message_id) {
              matchScore += 10;
            }
          });
          if (matchScore > bestMatchScore) {
            bestLocalOffset = offset;
            bestMatchScore = matchScore;
          }
        }
        const usedLocalMessages = new Set();
        const mergedMessages = serverMessages.map((message, serverIndex) => {
          const alignedIndex = serverIndex - bestLocalOffset;
          let localIndex = -1;
          if (message.message_id != null) {
            localIndex = localMessages.findIndex((candidate, index) =>
              !usedLocalMessages.has(index)
              && candidate.message_id === message.message_id
            );
          }
          if (localIndex < 0 && alignedIndex >= 0
              && localMessages[alignedIndex]?.role === message.role
              && !usedLocalMessages.has(alignedIndex)) {
            localIndex = alignedIndex;
          }
          if (localIndex < 0) return message;
          usedLocalMessages.add(localIndex);
          const localMessage = localMessages[localIndex];
          const merged = { ...localMessage, ...message };
          if (localMessage.client_id) merged.client_id = localMessage.client_id;
          if (!message.image && localMessage.image) merged.image = localMessage.image;
          if (localMessage.image_blob_key) merged.image_blob_key = localMessage.image_blob_key;
          if (localMessage.response && message.response) {
            merged.response = { ...localMessage.response, ...message.response };
            for (const field of ["products", "recipes"]) {
              const localRows = localMessage.response[field];
              const savedRows = message.response[field];
              if (Array.isArray(localRows) && Array.isArray(savedRows)) {
                const idField = field === "products" ? "MaSP" : "RecipeID";
                const mergedRows = savedRows.map((savedRow, rowIndex) => {
                  const localRow = localRows.find(row =>
                    row?.[idField] != null && row[idField] === savedRow?.[idField]
                  ) || localRows[rowIndex];
                  return localRow ? { ...localRow, ...savedRow } : savedRow;
                });
                if (localRows.length > savedRows.length) {
                  mergedRows.push(...localRows.slice(savedRows.length));
                }
                merged.response[field] = mergedRows;
              }
            }
            if (Array.isArray(localMessage.response.content_parts)
                && Array.isArray(message.response.content_parts)) {
              merged.response.content_parts = message.response.content_parts.map((part, index) => ({
                ...(localMessage.response.content_parts[index] || {}),
                ...part
              }));
              if (localMessage.response.content_parts.length > message.response.content_parts.length) {
                merged.response.content_parts.push(
                  ...localMessage.response.content_parts.slice(message.response.content_parts.length)
                );
              }
            }
          } else if (localMessage.response && !message.response) {
            merged.response = localMessage.response;
          }
          return merged;
        });
        record = {
          version: 1,
          conversationId: serverSession.conversation_id,
          messages: mergedMessages,
          recentProductIds: record?.recentProductIds || state.recentProductIds
        };
      }
      state.conversationId = serverSession.conversation_id;
    } catch (error) {
      console.warn("Could not reconcile the current session with the server:", error.message);
    }
  }

  if (record) {
    state.conversationId = record.conversationId || state.conversationId;
    renderChatHistory(record.messages || []);
    if (Array.isArray(record.recentProductIds)) {
      state.recentProductIds = record.recentProductIds
        .filter(id => Number.isInteger(id) && id > 0)
        .slice(0, 30);
    }
  } else {
    renderChatHistory(state.chatHistory);
  }
  await persistChatHistory();
}

async function clearPendingChatSession() {
  let pendingSessionKey = "";
  try {
    pendingSessionKey = localStorage.getItem(CHAT_SESSION_CLEAR_PENDING_KEY) || "";
  } catch (error) {
    console.warn("Could not read pending chat cleanup state:", error.name);
    return;
  }
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(pendingSessionKey)) return;
  const cleared = await clearSavedChatSession(pendingSessionKey);
  if (!cleared) return;
  try {
    localStorage.removeItem(CHAT_SESSION_CLEAR_PENDING_KEY);
  } catch (error) {
    console.warn("Could not clear pending chat cleanup state:", error.name);
  }
}

function persistChatConversationId(value) {
  const conversationId = String(value || "");
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(conversationId)) return;
  state.conversationId = conversationId;
  try {
    localStorage.setItem(CHAT_CONVERSATION_ID_KEY, conversationId);
  } catch (error) {
    console.warn("Không thể lưu mã hội thoại:", error.name);
  }
}

function loadRecentProductIds() {
  try {
    const stored = JSON.parse(localStorage.getItem(CHAT_PRODUCTS_KEY) || "[]");
    if (!Array.isArray(stored)) return [];
    return [...new Set(stored.filter(id => Number.isInteger(id) && id > 0))].slice(0, 30);
  } catch (error) {
    console.warn("Không thể khôi phục ngữ cảnh sản phẩm:", error.name);
    return [];
  }
}

function rememberChatProducts(products) {
  const productIds = (Array.isArray(products) ? products : [])
    .map(product => Number(product.MaSP))
    .filter(id => Number.isInteger(id) && id > 0);
  if (!productIds.length) return;
  state.recentProductIds = [...new Set(productIds)].slice(0, 30);
  try {
    localStorage.setItem(CHAT_PRODUCTS_KEY, JSON.stringify(state.recentProductIds));
  } catch (error) {
    console.warn("Không thể lưu ngữ cảnh sản phẩm:", error.name);
  }
}

function prioritizeChatProduct(productId) {
  const selectedId = Number(productId);
  if (!Number.isInteger(selectedId) || selectedId <= 0) return;
  state.recentProductIds = [
    selectedId,
    ...state.recentProductIds.filter(id => id !== selectedId)
  ].slice(0, 30);
  try {
    localStorage.setItem(CHAT_PRODUCTS_KEY, JSON.stringify(state.recentProductIds));
  } catch (error) {
    console.warn("Không thể lưu sản phẩm đang tư vấn:", error.name);
  }
}

function loadCart() {
  try {
    const stored = JSON.parse(localStorage.getItem(CART_KEY) || "[]");
    if (!Array.isArray(stored)) return {};
    return Object.fromEntries(stored
      .filter(item => item && Number.isInteger(Number(item.MaSP)) && Number(item.MaSP) > 0
        && Number.isInteger(Number(item.SoLuong)) && Number(item.SoLuong) > 0)
      .map(item => {
        const productId = Number(item.MaSP);
        return [productId, {
          MaSP: productId,
          TenSP: String(item.TenSP || "Sản phẩm"),
          GiaBan: Math.max(0, Number(item.GiaBan) || 0),
          DonViTinh: String(item.DonViTinh || ""),
          SoLuong: Number(item.SoLuong)
        }];
      }));
  } catch (error) {
    console.warn("Không thể khôi phục giỏ hàng:", error.name);
    return {};
  }
}

function cartItemCount() {
  return Object.values(state.cart).reduce((total, item) => total + Number(item.SoLuong || 0), 0);
}

function cartSubtotal() {
  return Object.values(state.cart).reduce((total, item) => total + Number(item.GiaBan || 0) * Number(item.SoLuong || 0), 0);
}

function persistCart() {
  try {
    localStorage.setItem(CART_KEY, JSON.stringify(Object.values(state.cart)));
  } catch (error) {
    console.warn("Không thể lưu giỏ hàng:", error.name);
  }
}

function addToCart(product) {
  const productId = Number(product.MaSP);
  if (!Number.isInteger(productId) || productId <= 0) return 0;
  const current = state.cart[productId];
  state.cart[productId] = {
    MaSP: productId,
    TenSP: String(product.TenSP || "Sản phẩm"),
    GiaBan: Number(product.GiaBan || 0),
    DonViTinh: String(product.DonViTinh || ""),
    SoLuong: Number(current?.SoLuong || 0) + 1
  };
  persistCart();
  return state.cart[productId].SoLuong;
}

function changeCartQuantity(productId, quantity) {
  const item = state.cart[productId];
  if (!item || !Number.isSafeInteger(quantity) || quantity < 1) return false;
  item.SoLuong = quantity;
  persistCart();
  updateCartDisplays();
  return true;
}

function removeCartItem(productId) {
  if (!state.cart[productId]) return;
  delete state.cart[productId];
  persistCart();
  updateCartDisplays();
}

function renderCartItems() {
  const items = Object.values(state.cart);
  const container = document.querySelector("#cartItems");
  if (!items.length) {
    container.innerHTML = `<div class="cart-empty"><span aria-hidden="true">🛒</span><strong>Giỏ hàng đang trống</strong><p>Thêm sản phẩm bạn yêu thích để bắt đầu mua sắm.</p></div>`;
  } else {
    container.innerHTML = items.map(item => {
      const productId = Number(item.MaSP);
      return `<article class="cart-item">
        <img class="cart-item-image" src="${escapeHtml(productImageUrl(item))}" alt="${escapeHtml(item.TenSP)}" loading="lazy">
        <div class="cart-item-details">
          <h3>${escapeHtml(item.TenSP)}</h3>
          <p>${escapeHtml(item.DonViTinh || "Sản phẩm")}</p>
          <strong>${formatMoney(item.GiaBan)}</strong>
        </div>
        <div class="cart-item-controls">
          <div class="quantity-control" aria-label="Số lượng ${escapeHtml(item.TenSP)}">
            <button type="button" data-cart-decrement="${productId}" aria-label="Giảm số lượng ${escapeHtml(item.TenSP)}">−</button>
            <input type="number" min="1" step="1" inputmode="numeric" value="${Number(item.SoLuong)}" data-cart-quantity="${productId}" aria-label="Số lượng ${escapeHtml(item.TenSP)}">
            <button type="button" data-cart-increment="${productId}" aria-label="Tăng số lượng ${escapeHtml(item.TenSP)}">+</button>
          </div>
          <strong class="cart-line-total">${formatMoney(Number(item.GiaBan) * Number(item.SoLuong))}</strong>
          <button class="remove-cart-item" type="button" data-remove-cart-item="${productId}" aria-label="Xóa ${escapeHtml(item.TenSP)} khỏi giỏ hàng">Xóa</button>
        </div>
      </article>`;
    }).join("");
  }
  document.querySelector("#cartItemCount").textContent = `(${cartItemCount()} sản phẩm)`;
  document.querySelector("#cartSubtotal").textContent = formatMoney(cartSubtotal());
  document.querySelector("#clearCart").disabled = items.length === 0;
}

function updateCartDisplays() {
  const total = cartItemCount();
  const cartButton = document.querySelector("#cartButton");
  document.querySelector("#cartCount").textContent = String(total);
  cartButton.setAttribute("aria-label", `Mở giỏ hàng, ${total} sản phẩm`);
  document.querySelectorAll(".chat-product-cart-count").forEach(element => {
    element.textContent = total ? `Giỏ hàng · ${total}` : "";
  });
  document.querySelectorAll(".product-add, .chat-product-add").forEach(button => {
    const productId = Number(button?.dataset.cartProductId);
    const quantity = Number(state.cart[productId]?.SoLuong || 0);
    if (!button) return;
    const name = state.cart[productId]?.TenSP || button.getAttribute("aria-label").replace(/^(Thêm|Đã thêm) | vào giỏ hàng.*$/g, "");
    button.querySelector("span").textContent = quantity ? `Đã thêm · ${quantity}` : "Thêm vào giỏ";
    button.setAttribute("aria-label", quantity
      ? `Đã thêm ${name} vào giỏ hàng, số lượng ${quantity}`
      : `Thêm ${name} vào giỏ hàng`);
  });
  renderCartItems();
}

function playCartMotion(element, keyframes, duration) {
  if (
    !element
    || window.matchMedia("(prefers-reduced-motion: reduce)").matches
    || typeof element.animate !== "function"
  ) return;
  if (typeof element.getAnimations === "function") {
    element.getAnimations().forEach(animation => animation.cancel());
  }
  element.animate(keyframes, {
    duration,
    easing: "cubic-bezier(.2,.8,.2,1)"
  });
}

function showCartToast() {
  const toast = document.querySelector("#cartToast");
  clearTimeout(cartToastTimer);
  clearTimeout(cartToastDismissTimer);
  toast.hidden = false;
  toast.classList.remove("is-visible");
  requestAnimationFrame(() => toast.classList.add("is-visible"));
  cartToastTimer = setTimeout(() => {
    toast.classList.remove("is-visible");
    cartToastDismissTimer = setTimeout(() => {
      toast.hidden = true;
    }, 220);
  }, 2600);
}

function addProductToCart(product, sourceButton) {
  const quantity = addToCart(product);
  if (!quantity) return false;

  updateCartDisplays();
  playCartMotion(document.querySelector("#cartButton"), [
    { transform: "translateY(0) scale(1) rotate(0)", boxShadow: "0 0 0 0 rgba(87, 220, 153, 0)" },
    { transform: "translateY(-3px) scale(1.06) rotate(-5deg)", boxShadow: "0 0 0 8px rgba(87, 220, 153, .22)", offset: .28 },
    { transform: "translateY(0) scale(1.02) rotate(5deg)", offset: .58 },
    { transform: "translateY(0) scale(1) rotate(0)", boxShadow: "0 0 0 0 rgba(87, 220, 153, 0)" }
  ], 520);
  playCartMotion(document.querySelector("#cartButton svg"), [
    { transform: "rotate(0) scale(1)" },
    { transform: "rotate(360deg) scale(1.12)" }
  ], 460);
  playCartMotion(document.querySelector("#cartCount"), [
    { transform: "scale(.55)", opacity: .55 },
    { transform: "scale(1.25)", opacity: 1, offset: .62 },
    { transform: "scale(1)", opacity: 1 }
  ], 420);
  playCartMotion(sourceButton, [
    { transform: "scale(1)" },
    { transform: "scale(.94)", offset: .45 },
    { transform: "scale(1)" }
  ], 300);
  showCartToast();
  return true;
}

function initializeScrollReveal() {
  if (
    !("IntersectionObserver" in window)
    || window.matchMedia("(prefers-reduced-motion: reduce)").matches
  ) return;

  const observer = new IntersectionObserver((entries, currentObserver) => {
    entries.forEach(entry => {
      if (!entry.isIntersecting) return;
      entry.target.classList.add("is-revealed");
      currentObserver.unobserve(entry.target);
    });
  }, { threshold: .08, rootMargin: "0px 0px -24px 0px" });

  document.querySelectorAll(".intro-row, .results-panel").forEach(element => {
    element.classList.add("scroll-reveal");
    observer.observe(element);
  });
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, char => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;"
  }[char]));
}

function formatMoney(value) {
  return `${Number(value || 0).toLocaleString("vi-VN")} đồng`;
}

function productImageUrl(product) {
  const imagePath = typeof product?.Anh === "string" ? product.Anh.trim() : "";
  if (/^\/api\/products\/\d+\/image$/.test(imagePath)) {
    return `${API}${imagePath}?v=2`;
  }
  const productId = Number(product?.MaSP);
  return Number.isInteger(productId) && productId > 0
    ? `${API}/api/products/${productId}/image?v=2`
    : `${API}/api/products/default-image`;
}

async function requestJson(url, options = {}) {
  const { timeoutMs, ...fetchOptions } = options;
  const controller = timeoutMs ? new AbortController() : null;
  const timeoutId = controller
    ? setTimeout(() => controller.abort(), timeoutMs)
    : null;
  try {
    const response = await fetch(url, {
      ...fetchOptions,
      ...(controller ? { signal: controller.signal } : {})
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || "Không thể kết nối máy chủ.");
    return data;
  } finally {
    if (timeoutId) clearTimeout(timeoutId);
  }
}

async function requestChatStream(url, payload, onDelta, onFirstEvent, onConversationId) {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 35000);
  let reader;
  try {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: controller.signal
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.detail || "Không thể kết nối máy chủ.");
    }
    if (!response.body) throw new Error("Máy chủ không hỗ trợ phản hồi streaming.");

    reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let result = null;
    const handleFrame = frame => {
      const data = frame
        .split(/\r?\n/)
        .filter(line => line.startsWith("data:"))
        .map(line => line.slice(5).trimStart())
        .join("\n");
      if (!data) return;
      const event = JSON.parse(data);
      if (event.type === "delta") {
        onFirstEvent();
        onDelta(String(event.text || ""));
      } else if (event.type === "conversation") {
        onFirstEvent();
        if (onConversationId) onConversationId(String(event.conversation_id || ""));
      } else if (event.type === "result") {
        onFirstEvent();
        result = event.data;
      } else if (event.type === "error") {
        throw new Error(
          typeof event.detail === "string"
            ? event.detail
            : "Không thể xử lý câu hỏi lúc này."
        );
      }
    };

    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() || "";
      frames.forEach(handleFrame);
      if (done) break;
    }
    if (buffer.trim()) handleFrame(buffer);
    if (!result) throw new Error("Máy chủ kết thúc phản hồi mà không gửi kết quả.");
    return result;
  } catch (error) {
    if (reader) await reader.cancel().catch(() => {});
    throw error;
  } finally {
    clearTimeout(timeoutId);
  }
}

function renderProducts(products, append = false) {
  products.forEach(product => state.productsById.set(Number(product.MaSP), product));
  const productCards = products.map(product => {
      const image = productImageUrl(product);
      const stock = Number(product.SoLuongTon) > 0;
      return `<article class="product-card">
        <div class="product-image-wrap">
          <img class="product-image" src="${escapeHtml(image)}" alt="${escapeHtml(product.TenSP)}" loading="lazy" onerror="if(this.dataset.fallbackApplied!=='true'){this.dataset.fallbackApplied='true';this.src='${API}/api/products/default-image';}">
        </div>
        <div class="product-body">
          <h3>${escapeHtml(product.TenSP)}</h3>
          <p class="product-meta">Mã SP ${Number(product.MaSP)} · ${escapeHtml(product.DanhMuc || "")} · ${escapeHtml(product.ThuongHieu || "Chưa cập nhật thương hiệu")}</p>
          <div class="product-bottom">
            <span class="price">${formatMoney(product.GiaBan)}</span>
            <span class="stock ${stock ? "in-stock" : ""}">${stock ? `Còn ${product.SoLuongTon}` : "Hết hàng"}</span>
          </div>
          <div class="product-actions">
            <button class="detail-button" type="button" data-product-id="${Number(product.MaSP)}">Xem chi tiết</button>
            <button class="product-add" type="button" data-cart-product-id="${Number(product.MaSP)}" aria-label="Thêm ${escapeHtml(product.TenSP)} vào giỏ hàng">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <circle cx="9" cy="21" r="1"/><circle cx="20" cy="21" r="1"/><path d="M1 1h4l2.68 13.39a2 2 0 0 0 2 1.61h9.72a2 2 0 0 0 2-1.61L23 6H6"/>
              </svg>
              <span>${Number(state.cart[Number(product.MaSP)]?.SoLuong || 0) ? `Đã thêm · ${Number(state.cart[Number(product.MaSP)].SoLuong)}` : "Thêm vào giỏ"}</span>
            </button>
          </div>
        </div>
      </article>`;
  }).join("");
  productList.classList.toggle("list-view", state.viewMode === "list");
  if (append) {
    productList.insertAdjacentHTML("beforeend", productCards);
  } else {
    productList.innerHTML = productCards || `<div class="empty-state">Chưa tìm thấy sản phẩm phù hợp trong CSDL siêu thị. Hãy thử từ khóa khác hoặc chọn một danh mục.</div>`;
  }
}


function renderCategories(categories) {
  state.categories = Array.isArray(categories) ? categories : [];
  const list = document.querySelector("#categoryList");
  const visible = state.showAllCategories ? state.categories : state.categories.slice(0, 6);
  list.innerHTML = `
    <label class="filter-option">
      <input type="checkbox" data-category="" ${state.activeCategory ? "" : "checked"}>
      <span>Tất cả danh mục</span><small>${state.totalProducts}</small>
    </label>
    ${visible.map(category => `
      <label class="filter-option">
        <input type="checkbox" data-category="${escapeHtml(category.TenDM)}" ${state.activeCategory === category.TenDM ? "checked" : ""}>
        <span>${escapeHtml(category.TenDM)}</span><small>${Number(category.SoLuongSanPham || 0)}</small>
      </label>
    `).join("")}`;
  document.querySelector("#categoryViewMore").hidden = state.categories.length <= 6;
  document.querySelector("#categoryViewMore").textContent = state.showAllCategories ? "Thu gọn" : "Xem thêm";
}

function renderBrands(brands = state.brands) {
  state.brands = Array.isArray(brands) ? brands : [];
  const list = document.querySelector("#brandList");
  const search = document.querySelector("#brandSearch").value.trim().toLocaleLowerCase("vi");
  const filtered = state.brands.filter(item =>
    String(item.ThuongHieu || "").toLocaleLowerCase("vi").includes(search)
  );
  const visible = state.showAllBrands || search ? filtered : filtered.slice(0, 8);
  list.innerHTML = visible.map(brand => `
    <label class="filter-option">
      <input type="checkbox" data-brand="${escapeHtml(brand.ThuongHieu)}" ${state.selectedBrands.has(brand.ThuongHieu) ? "checked" : ""}>
      <span>${escapeHtml(brand.ThuongHieu)}</span><small>${Number(brand.SoLuongSanPham || 0)}</small>
    </label>
  `).join("") || `<p class="filter-empty">Không tìm thấy thương hiệu.</p>`;
  const more = document.querySelector("#brandViewMore");
  more.hidden = !!search || filtered.length <= 8;
  more.textContent = state.showAllBrands ? "Thu gọn" : "Xem thêm";
}

function updatePriceSummary() {
  const min = Number(document.querySelector("#minPriceFilter").value || 0);
  const max = Number(document.querySelector("#maxPriceFilter").value || state.maxPriceLimit);
  const suffix = max >= state.maxPriceLimit ? "+" : "";
  document.querySelector("#priceRangeSummary").textContent =
    `${formatMoney(min)} – ${formatMoney(max)}${suffix}`;
}

function setPriceRange(minValue, maxValue) {
  const minInput = document.querySelector("#minPriceFilter");
  const maxInput = document.querySelector("#maxPriceFilter");
  const minRange = document.querySelector("#minPriceRange");
  const maxRange = document.querySelector("#maxPriceRange");
  const min = Math.max(0, Math.min(Number(minValue) || 0, state.maxPriceLimit));
  const requestedMax = maxValue === "" || maxValue == null
    ? state.maxPriceLimit
    : Number(maxValue);
  const max = Math.max(min, Math.min(requestedMax || state.maxPriceLimit, state.maxPriceLimit));
  minInput.value = min > 0 ? String(min) : "";
  maxInput.value = max < state.maxPriceLimit ? String(max) : "";
  minRange.value = String(min);
  maxRange.value = String(max);
  updatePriceSummary();
}

function renderActiveFilters() {
  const chips = [];
  const keyword = document.querySelector("#keyword").value.trim();
  if (keyword) chips.push({ label: `Từ khóa: ${keyword}`, type: "keyword" });
  if (state.activeCategory) chips.push({ label: state.activeCategory, type: "category" });
  state.selectedBrands.forEach(brand => chips.push({ label: brand, type: "brand", value: brand }));
  const min = document.querySelector("#minPriceFilter").value;
  const max = document.querySelector("#maxPriceFilter").value;
  if (min || max) {
    chips.push({ label: `${formatMoney(min || 0)} – ${max ? formatMoney(max) : "không giới hạn"}`, type: "price" });
  }
  if (document.querySelector("#inStockOnly").checked) chips.push({ label: "Còn hàng", type: "stock" });
  if (document.querySelector("#outOfStockOnly").checked) chips.push({ label: "Hết hàng", type: "stock" });
  const container = document.querySelector("#activeFilterChips");
  container.innerHTML = chips.map(chip => `
    <button class="filter-chip" type="button" data-remove-filter="${chip.type}" ${chip.value ? `data-filter-value="${escapeHtml(chip.value)}"` : ""}>
      ${escapeHtml(chip.label)} <span aria-hidden="true">×</span>
    </button>
  `).join("");
}

async function searchProducts({ append = false } = {}) {
  const keyword = document.querySelector("#keyword").value.trim();
  const button = document.querySelector("#searchButton");
  const loadMore = document.querySelector("#loadMoreProducts");
  const offset = append ? state.searchOffset : 0;
  searchAbortController?.abort();
  searchAbortController = new AbortController();
  const requestId = ++state.searchRequestId;
  if (!append) {
    state.searchOffset = 0;
    loadMore.hidden = true;
  }
  const params = new URLSearchParams({ keyword });
  const minPrice = document.querySelector("#minPriceFilter").value;
  const maxPrice = document.querySelector("#maxPriceFilter").value;
  const selectedSort = document.querySelector("#sortBy").value;
  state.selectedBrands.forEach(brand => params.append("brands", brand));
  if (minPrice) params.set("min_price", minPrice);
  if (maxPrice) params.set("max_price", maxPrice);
  if (state.activeCategory) params.set("category", state.activeCategory);
  params.set("in_stock_only", String(document.querySelector("#inStockOnly").checked));
  params.set("out_of_stock_only", String(document.querySelector("#outOfStockOnly").checked));
  const sortBy = selectedSort.startsWith("price") ? "price"
    : selectedSort.startsWith("name") ? "name" : selectedSort;
  params.set("sort_by", sortBy);
  params.set("order", selectedSort.endsWith("_desc") ? "desc" : "asc");
  params.set("limit", String(PRODUCT_PAGE_SIZE));
  params.set("offset", String(offset));
  renderActiveFilters();
  button.disabled = true;
  if (append) loadMore.disabled = true;
  else {
    button.innerHTML = "Đang tìm...";
    document.querySelector("#resultsStatus").hidden = false;
    document.querySelector("#resultsStatus").textContent = "Đang cập nhật sản phẩm...";
    document.querySelector("#products").classList.add("is-loading");
  }
  try {
    const products = await requestJson(
      `${API}/api/products/search?${params}`,
      { signal: searchAbortController.signal }
    );
    if (requestId !== state.searchRequestId) return;
    renderProducts(products, append);
    state.searchOffset = offset + products.length;
    const hasMore = products.length === PRODUCT_PAGE_SIZE;
    document.querySelector("#resultCount").textContent = hasMore
      ? `Đang hiển thị ${state.searchOffset}+ kết quả`
      : `Tìm thấy ${state.searchOffset} kết quả`;
    document.querySelector("#totalProducts").textContent =
      `${state.totalProducts.toLocaleString("vi-VN")} sản phẩm trong cửa hàng`;
    loadMore.hidden = products.length < PRODUCT_PAGE_SIZE;
  } catch (error) {
    if (error.name === "AbortError") return;
    if (requestId !== state.searchRequestId) return;
    productList.innerHTML = `<div class="empty-state">${escapeHtml(error.message)}</div>`;
    document.querySelector("#resultCount").textContent = "Không tải được kết quả";
  } finally {
    if (requestId === state.searchRequestId) {
      button.disabled = false;
      button.innerHTML = 'Tìm sản phẩm <span aria-hidden="true">↗</span>';
      loadMore.disabled = false;
      document.querySelector("#resultsStatus").hidden = true;
      document.querySelector("#products").classList.remove("is-loading");
    }
  }
}

function debounceSearch() {
  clearTimeout(keywordSearchTimer);
  keywordSearchTimer = setTimeout(() => searchProducts(), 300);
}

function initializePriceRange(maxPrice) {
  const availableMax = Number(maxPrice);
  state.maxPriceLimit = Math.max(
    500000,
    Number.isFinite(availableMax) ? Math.ceil(availableMax / 1000) * 1000 : 0
  );
  ["minPriceRange", "maxPriceRange"].forEach(id => {
    document.querySelector(`#${id}`).max = String(state.maxPriceLimit);
  });
  setPriceRange(0, "");
}

function toggleFilterSidebar() {
  const workspace = document.querySelector(".workspace-grid");
  if (window.matchMedia("(max-width: 900px)").matches) {
    const expanded = workspace.classList.toggle("filters-open");
    document.querySelector("#filterBackdrop").hidden = !expanded;
    document.querySelector("#toggleFilters").setAttribute("aria-expanded", String(expanded));
    return;
  }
  const expanded = workspace.classList.toggle("filters-collapsed") === false;
  document.querySelector("#toggleFilters").setAttribute("aria-expanded", String(expanded));
}

function closeMobileFilterSidebar() {
  if (!window.matchMedia("(max-width: 900px)").matches) return;
  const workspace = document.querySelector(".workspace-grid");
  workspace.classList.remove("filters-open");
  document.querySelector("#filterBackdrop").hidden = true;
  document.querySelector("#toggleFilters").setAttribute("aria-expanded", "false");
}

function resetFilters() {
  document.querySelector("#keyword").value = "";
  document.querySelector("#brandSearch").value = "";
  document.querySelector("#minPriceFilter").value = "";
  document.querySelector("#maxPriceFilter").value = "";
  document.querySelector("#sortBy").value = "relevance";
  document.querySelector("#inStockOnly").checked = false;
  document.querySelector("#outOfStockOnly").checked = false;
  state.activeCategory = "";
  state.selectedBrands.clear();
  state.showAllCategories = false;
  state.showAllBrands = false;
  setPriceRange(0, "");
  renderCategories(state.categories);
  renderBrands();
  renderActiveFilters();
  closeMobileFilterSidebar();
  searchProducts();
}

function removeActiveFilter(type, value = "") {
  if (type === "keyword") document.querySelector("#keyword").value = "";
  if (type === "category") {
    state.activeCategory = "";
    renderCategories(state.categories);
  }
  if (type === "brand") state.selectedBrands.delete(value);
  if (type === "price") setPriceRange(0, "");
  if (type === "stock") {
    document.querySelector("#inStockOnly").checked = false;
    document.querySelector("#outOfStockOnly").checked = false;
  }
  renderBrands();
  renderActiveFilters();
  searchProducts();
}

async function showProductDetail(productId) {
  const dialog = document.querySelector("#productDialog");
  const content = document.querySelector("#dialogContent");
  content.innerHTML = "<p>Đang tải thông tin từ CSDL...</p>";
  dialog.showModal();
  try {
    const product = await requestJson(`${API}/api/products/${productId}`);
    const imgUrl = productImageUrl(product);
    content.innerHTML = `
      <div class="detail-image-wrap">
        <img class="detail-image" src="${escapeHtml(imgUrl)}" alt="${escapeHtml(product.TenSP)}" onerror="if(this.dataset.fallbackApplied!=='true'){this.dataset.fallbackApplied='true';this.src='${API}/api/products/default-image';}">
      </div>
      <p class="dialog-label">${escapeHtml(product.DanhMuc)}</p>
      <h2>${escapeHtml(product.TenSP)}</h2>
      <p class="dialog-price">${formatMoney(product.GiaBan)} / ${escapeHtml(product.DonViTinh)}</p>
      <p class="dialog-description">${escapeHtml(product.MoTa || "Chưa có mô tả cho sản phẩm này.")}</p>
      <p><b>Thương hiệu:</b> ${escapeHtml(product.ThuongHieu || "Chưa cập nhật")}<br><b>Tồn kho trong SQL:</b> ${product.SoLuongTon > 0 ? `${product.SoLuongTon} ${escapeHtml(product.DonViTinh)}` : "Hết hàng"}</p>
    `;
  } catch (error) {
    content.innerHTML = `<p>${escapeHtml(error.message)}</p>`;
  }
}

function sanitizeChatDisplayText(text) {
  const cleaned = String(text ?? "")
    .split(/\r?\n/)
    .filter(line => !/^\s*(?:[-*]\s*)?(?:nguồn xác minh|nguồn tham khảo|nguồn:)\s*/i.test(line))
    .join("\n")
    .replace(/\[[^\]]+\]\(https?:\/\/[^)]+\)/gi, "")
    .replace(/https?:\S*/gi, "")
    .replace(/\bwww\.\S*/gi, "")
    .replace(/\b(?:NEEDS_REVIEW|UNVERIFIED|PENDING_REVIEW|PENDING|VERIFIED_PARTIAL|PARTIALLY_VERIFIED|VERIFIED|APPROVED|AI_INFERRED|AI_GENERATED|CONFLICT|NOT_FIELD_VERIFIED|UNVERIFIED_DRAFT)\b/gi, "")
    .replace(/dữ liệu hiện có về (.+?) chưa thống nhất\s*:/gi, "Các thông tin về $1 khác nhau:")
    .replace(/dữ liệu chưa thống nhất/gi, "các thông tin khác nhau")
    .replace(/mình chưa thể chọn một giá trị/gi, "Thông tin có thể khác theo phiên bản")
    .replace(/thông tin tham khảo bên ngoài,\s*chưa được xác minh trong SmartMart/gi, "Thông tin tham khảo bên ngoài")
    .replace(/thông tin tham khảo do AI suy luận,\s*chưa xác minh\s*:/gi, "Gợi ý tham khảo:")
    .replace(/mình chưa xác minh được/gi, "Mình chưa tìm thấy")
    .replace(/(?:trường này|thông tin này)\s+chưa được xác minh/gi, "Mình chưa có thông tin phù hợp về phần này")
    .replace(/chưa được xác minh/gi, "chưa có thông tin phù hợp")
    .replace(/trạng thái xác minh không thay đổi/gi, "")
    .replace(/trạng thái(?:\s+[\w.-]+)?/gi, "")
    .replace(/chưa được xác minh đầy đủ|cần rà soát|đang chờ đánh giá|chờ rà soát|được đánh dấu duyệt trong bản nháp|AI review ghi/gi, "")
    .replace(/\b(?:status|confidence|field_status|verification_status)\s*[:=]\s*[\w.-]+/gi, "")
    .replace(/[ \t]{2,}/g, " ");
  const seen = new Set();
  return cleaned
    .split(/\r?\n/)
    .filter(line => {
      const key = line.trim().toLocaleLowerCase("vi");
      if (!key) return true;
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    })
    .join("\n");
}

function formatConflictingFactLines(text) {
  if (text.includes("\n")) return text;
  const conflict = text.match(/^(Các thông tin về .+? khác nhau:\s*)(.+)$/i);
  if (!conflict) return text;

  const note = conflict[2].match(
    /^(.*?)(\.\s*Chi tiết có thể khác theo phiên bản; hãy kiểm tra nhãn sản phẩm\.)$/i
  );
  const valuesText = note ? note[1] : conflict[2];
  const values = valuesText.split(/;\s+/);
  if (values.length < 2) return text;

  const items = values.map((value, index) => {
    const punctuation = index < values.length - 1 ? ";" : note ? "." : "";
    return `- ${value.trim()}${punctuation}`;
  });
  const trailingNote = note ? `\n${note[2].slice(2)}` : "";
  return `${conflict[1].trimEnd()}\n${items.join("\n")}${trailingNote}`;
}

function renderMarkdown(text) {
  const renderInline = value => escapeHtml(value)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  const blocks = [];
  let paragraph = [];
  let listType = "";
  const flushParagraph = () => {
    if (!paragraph.length) return;
    blocks.push(`<p>${paragraph.map(renderInline).join("<br>")}</p>`);
    paragraph = [];
  };
  const closeList = () => {
    if (!listType) return;
    blocks.push(`</${listType}>`);
    listType = "";
  };
  formatConflictingFactLines(sanitizeChatDisplayText(text)).split(/\r?\n/).forEach(line => {
    const heading = line.match(/^(#{1,3})\s+(.+)$/);
    const unorderedItem = line.match(/^\s*[-*]\s+(.+)$/);
    const orderedItem = line.match(/^\s*\d+[.)]\s+(.+)$/);
    if (heading) {
      flushParagraph();
      closeList();
      const level = heading[1].length;
      blocks.push(`<h${level}>${renderInline(heading[2])}</h${level}>`);
    } else if (unorderedItem || orderedItem) {
      flushParagraph();
      const nextListType = unorderedItem ? "ul" : "ol";
      if (listType && listType !== nextListType) closeList();
      if (!listType) {
        listType = nextListType;
        blocks.push(`<${listType}>`);
      }
      blocks.push(`<li>${renderInline((unorderedItem || orderedItem)[1])}</li>`);
    } else if (!line.trim()) {
      flushParagraph();
      closeList();
    } else {
      closeList();
      paragraph.push(line);
    }
  });
  flushParagraph();
  closeList();
  return blocks.join("");
}

function shouldAutoScrollChat(messages) {
  return messages.scrollHeight - messages.scrollTop - messages.clientHeight < 90;
}

function appendMessage(role, text, createdAt = null, contentParts = null) {
  const messages = document.querySelector("#chatMessages");
  const shouldScroll = shouldAutoScrollChat(messages);
  messages.hidden = false;
  document.querySelector("#chatWelcome").hidden = true;
  const message = document.createElement("div");
  const isUser = role === "user";
  message.className = `message ${isUser ? "user-message" : "bot-message"}`;
  if (!isUser) {
    const avatar = document.createElement("span");
    avatar.className = "message-avatar";
    avatar.textContent = "✦";
    message.appendChild(avatar);
  }
  const content = document.createElement("div");
  content.className = "message-content";
  if (isUser) {
    content.textContent = text;
  } else {
    const parts = Array.isArray(contentParts) ? contentParts : [];
    const hasImageParts = parts.some(part => part?.type === "image");
    const imageParts = parts.filter(part =>
      part?.type === "image"
      && /^image\/(?:jpeg|png|webp|gif)$/i.test(String(part.mime_type || ""))
      && (typeof part.data === "string" || typeof part.blob_url === "string")
    );
    if (!hasImageParts) {
      content.innerHTML = renderMarkdown(text);
    } else {
      let textRun = "";
      const flushTextRun = () => {
        if (!textRun) return;
        const textBlock = document.createElement("div");
        textBlock.innerHTML = renderMarkdown(textRun);
        content.appendChild(textBlock);
        textRun = "";
      };
      parts.forEach(part => {
        if (part?.type === "text" && typeof part.text === "string") {
          textRun += part.text;
        } else if (part?.type === "image" && imageParts.includes(part)) {
          flushTextRun();
          const image = document.createElement("img");
          image.src = part.blob_url || `data:${part.mime_type};base64,${part.data}`;
          image.alt = "Ảnh minh họa trong câu trả lời";
          image.loading = "lazy";
          content.appendChild(image);
        } else if (part?.type === "image") {
          flushTextRun();
          const unavailable = document.createElement("span");
          unavailable.className = "chat-image-unavailable";
          unavailable.textContent = "\u1ea2nh minh h\u1ecda n\u00e0y kh\u00f4ng c\u00f2n kh\u1ea3 d\u1ee5ng tr\u00ean thi\u1ebft b\u1ecb.";
          content.appendChild(unavailable);
        }
      });
      flushTextRun();
      if (!content.childNodes.length && text) content.innerHTML = renderMarkdown(text);
    }
  }
  const timestamp = document.createElement("time");
  timestamp.className = "message-time";
  const messageDate = createdAt && Number.isFinite(Date.parse(createdAt))
    ? new Date(createdAt)
    : new Date();
  timestamp.dateTime = messageDate.toISOString();
  timestamp.textContent = messageDate.toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" });
  message.append(content, timestamp);
  messages.appendChild(message);
  if (shouldScroll) messages.scrollTop = messages.scrollHeight;
}

function appendThinkingIndicator(text) {
  const messages = document.querySelector("#chatMessages");
  const shouldScroll = shouldAutoScrollChat(messages);
  messages.hidden = false;
  document.querySelector("#chatWelcome").hidden = true;
  const indicator = document.createElement("div");
  indicator.className = "message bot-message thinking-message";
  indicator.setAttribute("role", "status");
  indicator.setAttribute("aria-label", text || "SmartMart AI đang soạn tin");
  const avatar = document.createElement("span");
  avatar.className = "message-avatar";
  avatar.textContent = "✦";
  const content = document.createElement("div");
  content.className = "thinking-content";
  const dots = document.createElement("span");
  dots.className = "thinking-dots";
  dots.setAttribute("aria-hidden", "true");
  dots.append(
    document.createElement("i"),
    document.createElement("i"),
    document.createElement("i")
  );
  content.appendChild(dots);
  indicator.append(avatar, content);
  messages.appendChild(indicator);
  if (shouldScroll) messages.scrollTop = messages.scrollHeight;
  return indicator;
}

function appendFollowUpQuestions(questions) {
  if (!Array.isArray(questions) || !questions.length) return;
  const messages = document.querySelector("#chatMessages");
  const shouldScroll = shouldAutoScrollChat(messages);
  const wrapper = document.createElement("div");
  wrapper.className = "chat-followups";
  questions.slice(0, 3).forEach(question => {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = question;
    button.addEventListener("click", () => sendChat(question));
    wrapper.appendChild(button);
  });
  messages.appendChild(wrapper);
  if (shouldScroll) messages.scrollTop = messages.scrollHeight;
}

function appendStatistics(statistics) {
  if (!statistics || typeof statistics !== "object") return;
  const rows = [
    ["Tổng sản phẩm", statistics.total_products],
    ["Còn hàng", statistics.in_stock_products],
    ["Hết hàng", statistics.out_of_stock_products]
  ].filter(([, value]) => Number.isFinite(Number(value)));
  if (!rows.length) return;

  const wrapper = document.createElement("div");
  wrapper.className = "message bot-message chat-statistics";
  const avatar = document.createElement("span");
  avatar.className = "message-avatar";
  avatar.textContent = "✦";
  const grid = document.createElement("div");
  grid.className = "chat-statistics-grid";
  rows.forEach(([label, value]) => {
    const item = document.createElement("div");
    item.className = "chat-statistic";
    const title = document.createElement("span");
    title.textContent = label;
    const count = document.createElement("strong");
    count.textContent = Number(value).toLocaleString("vi-VN");
    item.append(title, count);
    grid.appendChild(item);
  });
  const messages = document.querySelector("#chatMessages");
  const shouldScroll = shouldAutoScrollChat(messages);
  wrapper.append(avatar, grid);
  messages.appendChild(wrapper);
  if (shouldScroll) messages.scrollTop = messages.scrollHeight;
}

function renderAssistantResponse(response, { createdAt = null, updateCatalog = false } = {}) {
  const data = response && typeof response === "object" ? response : {};
  const answer = typeof data.answer === "string" ? data.answer : "";
  appendMessage("assistant", answer, createdAt, data.content_parts);
  appendStatistics(data.statistics);

  const products = Array.isArray(data.products) ? data.products : [];
  const recipes = Array.isArray(data.recipes) ? data.recipes : [];
  const references = Array.isArray(data.reference_products) ? data.reference_products : [];
  const healthConsultation = data.intent === "health_consultation" || data.intent_name === "health_consultation";
  appendRecipeResults(recipes, Boolean(data.recipe_suggestions_only), data.suggestions);
  let displayedProductIds = [];
  if (products.length) {
    rememberChatProducts(products);
    displayedProductIds = appendChatProductResults(
      products,
      data.search_mode ? "Kết quả tìm kiếm bằng hình ảnh" : "Sản phẩm gợi ý",
      data.search_id || "",
      Boolean(data.has_more),
      10,
      null,
      healthConsultation
    );
    if (updateCatalog) renderProducts(products);
  } else if (recipes.length && !data.recipe_suggestions_only) {
    appendEmptyRecipeProductResults();
  }
  appendReferenceProducts(references);
  if (!data.recipe_suggestions_only) appendFollowUpQuestions(data.suggestions);
  return displayedProductIds;
}

// Thêm message kèm ảnh vào chat
function appendImageMessage(role, text, imageUrl, createdAt = null, imageUnavailable = false) {
  const messages = document.querySelector("#chatMessages");
  const shouldScroll = shouldAutoScrollChat(messages);
  messages.hidden = false;
  document.querySelector("#chatWelcome").hidden = true;
  const message = document.createElement("div");
  message.className = `message ${role === "user" ? "user-message" : "bot-message"}`;
  if (imageUrl) {
    const img = document.createElement("img");
    img.className = "chat-msg-image";
    img.src = imageUrl;
    img.alt = "Ảnh đã gửi";
    img.addEventListener("error", () => {
      img.replaceWith(Object.assign(document.createElement("span"), {
        className: "chat-image-unavailable",
        textContent: "Ảnh này không còn khả dụng trên thiết bị."
      }));
    }, { once: true });
    message.appendChild(img);
  } else if (imageUnavailable) {
    const unavailable = document.createElement("span");
    unavailable.className = "chat-image-unavailable";
    unavailable.textContent = "\u1ea2nh n\u00e0y kh\u00f4ng c\u00f2n kh\u1ea3 d\u1ee5ng tr\u00ean thi\u1ebft b\u1ecb.";
    message.appendChild(unavailable);
  }
  if (text) {
    const span = document.createElement("div");
    span.className = "message-content";
    span.textContent = text;
    message.appendChild(span);
  }
  const timestamp = document.createElement("time");
  timestamp.className = "message-time";
  const messageDate = createdAt && Number.isFinite(Date.parse(createdAt))
    ? new Date(createdAt)
    : new Date();
  timestamp.dateTime = messageDate.toISOString();
  timestamp.textContent = messageDate.toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" });
  message.appendChild(timestamp);
  messages.appendChild(message);
  if (shouldScroll) messages.scrollTop = messages.scrollHeight;
  return message;
}

function appendChatProductResults(
  products,
  title = "Sản phẩm gợi ý",
  searchId = "",
  hasMore = false,
  offset = 10,
  existingWrapper = null,
  compact = false
) {
  if (!products || products.length === 0) return [];
  products = [...products].sort((left, right) => {
    const leftSimilarity = Number(left.similarity);
    const rightSimilarity = Number(right.similarity);
    const leftVisual = Number.isFinite(leftSimilarity) ? leftSimilarity : -1;
    const rightVisual = Number.isFinite(rightSimilarity) ? rightSimilarity : -1;
    if (leftVisual !== rightVisual) return rightVisual - leftVisual;

    const leftResnet = Number(left.resnet_similarity);
    const rightResnet = Number(right.resnet_similarity);
    const leftSupport = Number.isFinite(leftResnet) ? leftResnet : -1;
    const rightSupport = Number.isFinite(rightResnet) ? rightResnet : -1;
    if (leftSupport !== rightSupport) return rightSupport - leftSupport;

    const matchPriority = { closest: 0, substitute: 1, similar: 2 };
    const leftPriority = matchPriority[left.match_type] ?? 3;
    const rightPriority = matchPriority[right.match_type] ?? 3;
    if (leftPriority !== rightPriority) return leftPriority - rightPriority;
    return Number(left.MaSP) - Number(right.MaSP);
  });
  const messages = document.querySelector("#chatMessages");
  const shouldScroll = shouldAutoScrollChat(messages);
  const wrapper = existingWrapper || document.createElement("div");
  let grid = wrapper.querySelector(".chat-product-grid");
  if (!existingWrapper) {
    wrapper.className = "chat-product-results";
    if (compact) wrapper.classList.add("chat-product-results-compact");
    wrapper.setAttribute("role", "group");
    wrapper.setAttribute("aria-label", compact ? "S\u1ea3n ph\u1ea9m c\u00f3 t\u1ea1i SmartMart" : title);
    const heading = document.createElement("div");
    heading.className = "chat-product-heading";
    const headingTitle = document.createElement("strong");
    headingTitle.textContent = compact ? "S\u1ea3n ph\u1ea9m c\u00f3 t\u1ea1i SmartMart" : title;
    const cartCount = document.createElement("span");
    cartCount.className = "chat-product-cart-count";
    cartCount.setAttribute("aria-live", "polite");
    cartCount.textContent = cartItemCount() ? `Giỏ hàng · ${cartItemCount()}` : "";
    if (compact) {
      heading.appendChild(headingTitle);
      cartCount.hidden = true;
    } else {
      heading.append(headingTitle, cartCount);
    }
    grid = document.createElement("div");
    grid.className = "chat-product-grid";
    wrapper.append(heading, grid);
  }
  products.forEach(product => {
    const card = document.createElement("article");
    card.className = compact ? "chat-product-card chat-product-card-compact" : "chat-product-card";
    const productId = Number(product.MaSP);
    const imgUrl = productImageUrl(product);
    const category = product.DanhMuc || "";
    const brand = product.ThuongHieu || "Chưa cập nhật thương hiệu";
    const stock = Number(product.SoLuongTon);
    const stockLabel = Number.isFinite(stock)
      ? stock > 0 ? `Còn hàng · ${stock}` : "Hết hàng"
      : "Tồn kho chưa cập nhật";
    const similarity = Number(product.similarity);
    const semanticSimilarity = Number(product.semantic_similarity);
    const matchLabels = {
      closest: "Giống nhất",
      similar: "Tương tự",
      substitute: "Thay thế phù hợp"
    };
    const matchLabel = matchLabels[product.match_type] || "";
    const reasons = Array.isArray(product.match_reason)
      ? product.match_reason.slice(0, 2).join(" · ")
      : "";
    const catalogDescription = String(
      product.health_advice?.reason || product.MoTa || ""
    ).trim();
    const quantity = Number(state.cart[productId]?.SoLuong || 0);
    card.innerHTML = `
      <div class="chat-product-image-wrap">
        <img class="chat-product-image" src="${escapeHtml(imgUrl)}" alt="${escapeHtml(product.TenSP)}" loading="lazy" decoding="async">
      </div>
      <div class="chat-product-body">
        ${!compact && matchLabel ? `<span class="chat-product-match ${escapeHtml(product.match_type)}">${escapeHtml(matchLabel)}</span>` : ""}
        <h3 class="chat-product-name" title="${escapeHtml(product.TenSP)}">${escapeHtml(product.TenSP)}</h3>
        ${!compact && product.matched_object ? `<p class="chat-product-object">Tìm cho: ${escapeHtml(product.matched_object)}</p>` : ""}
        <p class="chat-product-meta">M\u00e3 SP ${productId} \u00b7 ${escapeHtml(brand)}${!compact && category ? ` \u00b7 ${escapeHtml(category)}` : ""}</p>
        ${catalogDescription ? `<p class="chat-product-description">${escapeHtml(catalogDescription)}</p>` : ""}
        <p class="chat-product-price">${formatMoney(product.GiaBan)}</p>
        <p class="chat-product-stock ${Number.isFinite(stock) && stock > 0 ? "in-stock" : ""}">${escapeHtml(stockLabel)}</p>
        <p class="chat-product-unit">${product.DonViTinh ? `Đơn vị: ${escapeHtml(product.DonViTinh)}` : "Đơn vị: chưa cập nhật"}</p>
        ${!compact && Number.isFinite(similarity) ? `<p class="chat-product-similarity">Ảnh · cosine ${similarity.toFixed(3)}${Number.isFinite(semanticSimilarity) ? ` · ngữ nghĩa ${semanticSimilarity.toFixed(3)}` : ""}</p>` : ""}
        ${!compact && reasons ? `<p class="chat-product-reason">${escapeHtml(reasons)}</p>` : ""}

        <div class="chat-product-actions">
          <button class="chat-product-detail" type="button" data-product-id="${productId}">Xem chi tiết</button>
          ${compact ? "" : `<button class="chat-product-add" type="button" data-cart-product-id="${productId}" aria-label="Thêm ${escapeHtml(product.TenSP)} vào giỏ hàng">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <circle cx="9" cy="21" r="1"/><circle cx="20" cy="21" r="1"/><path d="M1 1h4l2.68 13.39a2 2 0 0 0 2 1.61h9.72a2 2 0 0 0 2-1.61L23 6H6"/>
            </svg>
            <span>${quantity ? `Đã thêm · ${quantity}` : "Thêm vào giỏ"}</span>
          </button>`}
        </div>
      </div>
    `;
    const image = card.querySelector(".chat-product-image");
    image.addEventListener("error", () => {
      if (image.dataset.fallbackApplied === "true") return;
      image.dataset.fallbackApplied = "true";
      image.src = `${API}/api/products/default-image`;
    });
    card.querySelector(".chat-product-detail").addEventListener("click", () => {
      prioritizeChatProduct(productId);
      if (searchId) recordVisualSearchFeedback(searchId, productId, "selected");
      showProductDetail(productId);
    });
    const addButton = card.querySelector(".chat-product-add");
    if (addButton) {
      addButton.addEventListener("click", () => {
        if (!addProductToCart(product, addButton)) return;
        prioritizeChatProduct(productId);
        if (searchId) recordVisualSearchFeedback(searchId, productId, "selected");
      });
    }
    grid.appendChild(card);
  });
  if (!existingWrapper) {
    messages.appendChild(wrapper);
    if (searchId) {
      const feedback = document.createElement("div");
      feedback.className = "chat-search-feedback";
      const prompt = document.createElement("span");
      prompt.textContent = "Kết quả có hữu ích không?";
      const yesButton = document.createElement("button");
      yesButton.type = "button";
      yesButton.textContent = "Có";
      const noButton = document.createElement("button");
      noButton.type = "button";
      noButton.textContent = "Chưa";
      yesButton.addEventListener("click", () => recordVisualSearchFeedback(searchId, Number(products[0].MaSP), "helpful", yesButton));
      noButton.addEventListener("click", () => recordVisualSearchFeedback(searchId, Number(products[0].MaSP), "not_helpful", noButton));
      feedback.append(prompt, yesButton, noButton);
      wrapper.appendChild(feedback);
    }
    if (searchId && hasMore) {
      const more = document.createElement("button");
      more.type = "button";
      more.className = "chat-product-more";
      more.textContent = "Xem thêm sản phẩm";
      more.dataset.searchId = searchId;
      more.dataset.offset = String(offset);
      more.addEventListener("click", () => loadMoreVisualResults(more));
      wrapper.appendChild(more);
    }
  } else {
    const more = wrapper.querySelector(".chat-product-more");
    if (more) {
      more.dataset.offset = String(offset);
      more.hidden = !hasMore;
      more.disabled = false;
      more.textContent = "Xem thêm sản phẩm";
    }
  }
  if (shouldScroll) messages.scrollTop = messages.scrollHeight;
  return products
    .map(product => Number(product.MaSP))
    .filter(productId => Number.isInteger(productId) && productId > 0);
}

function appendEmptyRecipeProductResults() {
  appendEmptyCatalogProductResults(
    "S\u1ea3n ph\u1ea9m g\u1ee3i \u00fd",
    "Ch\u01b0a c\u00f3 s\u1ea3n ph\u1ea9m t\u01b0\u01a1ng \u1ee9ng trong catalog SmartMart cho nguy\u00ean li\u1ec7u c\u00f4ng th\u1ee9c n\u00e0y."
  );
}

function appendEmptyCatalogProductResults(titleText, messageText) {
  const messages = document.querySelector("#chatMessages");
  const wrapper = document.createElement("section");
  wrapper.className = "chat-product-results chat-catalog-products-empty";
  wrapper.setAttribute("role", "group");
  wrapper.setAttribute("aria-label", titleText);
  const heading = document.createElement("div");
  heading.className = "chat-product-heading";
  const title = document.createElement("strong");
  title.textContent = titleText;
  heading.appendChild(title);
  const message = document.createElement("p");
  message.className = "chat-product-empty-message";
  message.textContent = messageText;
  wrapper.append(heading, message);
  messages.appendChild(wrapper);
}

function appendReferenceProducts(items) {
  if (!Array.isArray(items) || !items.length) return;
  const messages = document.querySelector("#chatMessages");
  const section = document.createElement("section");
  section.className = "chat-reference-products";
  section.setAttribute("role", "group");
  section.setAttribute("aria-label", items.some(item => item && item.kind === "external_product")
      ? "S\u1ea3n ph\u1ea9m tham kh\u1ea3o ngo\u00e0i SmartMart"
    : "S\u1ea3n ph\u1ea9m tham kh\u1ea3o th\u00eam");
  const heading = document.createElement("h3");
  heading.className = "chat-reference-heading";
  const externalItems = items.some(item => item && item.kind === "external_product");
  heading.textContent = externalItems
      ? "\ud83d\udd0e S\u1ea3n ph\u1ea9m tham kh\u1ea3o ngo\u00e0i SmartMart"
    : "S\u1ea3n ph\u1ea9m tham kh\u1ea3o th\u00eam";
  const note = document.createElement("p");
  note.className = "chat-reference-note";
  const recipeItems = items.some(item => item && item.kind === "recipe_ingredient");
  note.textContent = recipeItems
    ? "\u0110\u00e2y l\u00e0 nguy\u00ean li\u1ec7u c\u00f2n thi\u1ebfu trong c\u00f4ng th\u1ee9c, ch\u01b0a x\u00e1c nh\u1eadn c\u00f3 b\u00e1n t\u1ea1i SmartMart."
    : "G\u1ee3i \u00fd s\u1ea3n ph\u1ea9m t\u1eeb c\u00e1c ngu\u1ed3n b\u00ean ngo\u00e0i SmartMart; kh\u00f4ng ph\u1ea3i s\u1ea3n ph\u1ea9m trong catalog v\u00e0 kh\u00f4ng th\u1ec3 th\u00eam v\u00e0o gi\u1ecf h\u00e0ng SmartMart.";
  const list = document.createElement(recipeItems ? "ul" : "ol");
  list.className = "chat-reference-list";
  items.filter(item => item && typeof item === "object" && typeof item.name === "string" && item.name.trim())
    .slice(0, 5).forEach(item => {
    if (!item || typeof item !== "object" || typeof item.name !== "string" || !item.name.trim()) return;
    const row = document.createElement("li");
    row.className = "chat-reference-card";
    if (!recipeItems) {
      const label = document.createElement("span");
      label.className = "chat-reference-name";
      const brand = typeof item.brand === "string" ? item.brand.trim() : "";
      label.textContent = brand
        ? `${item.name.trim()} – ${brand}`
        : item.name.trim();
      row.appendChild(label);
      list.appendChild(row);
      return;
    }
    if (item.kind === "external_product") {
      if (typeof item.image_url === "string") {
        try {
          const candidate = new URL(item.image_url);
          if (candidate.protocol === "https:") {
            const image = document.createElement("img");
            image.className = "chat-reference-image";
            image.alt = item.name;
            image.referrerPolicy = "no-referrer";
            image.loading = "lazy";
            image.src = candidate.href;
            image.addEventListener("error", () => image.remove(), { once: true });
            row.appendChild(image);
          }
        } catch { /* An unverified image URL is omitted. */ }
      }
    }
    const label = document.createElement("span");
    label.className = "chat-reference-name";
    label.textContent = item.brand ? `${item.name} \u00b7 ${item.brand}` : item.name;
    row.appendChild(label);
    if (item.age_note) {
      const age = document.createElement("small");
      age.className = "chat-reference-age";
      age.textContent = item.age_note;
      row.appendChild(age);
    }
    if (item.audience || item.category) {
      const target = document.createElement("small");
      target.className = "chat-reference-age";
      target.textContent = [item.category, item.audience].filter(Boolean).join(" \u00b7 ");
      row.appendChild(target);
    }
    if (item.package_size) {
      const size = document.createElement("small");
      size.className = "chat-reference-age";
      size.textContent = item.package_size;
      row.appendChild(size);
    }
    if (item.kind === "external_product") {
      const price = document.createElement("small");
      price.className = "chat-reference-price";
      const numericPrice = Number(item.price);
      if (Number.isFinite(numericPrice) && numericPrice > 0 && item.currency) {
        price.textContent = `${item.price_qualifier === "from" ? "Gi\u00e1 t\u1eeb " : ""}${numericPrice.toLocaleString("vi-VN")} ${item.currency === "VND" ? "\u20ab" : item.currency}`;
        row.appendChild(price);
      }
      if (item.uses) {
        const uses = document.createElement("small");
        uses.className = "chat-reference-description";
        uses.textContent = `Công dụng do nhà sản xuất công bố: ${item.uses}`;
        row.appendChild(uses);
      }
      if (item.flavor) {
        const flavor = document.createElement("small");
        flavor.className = "chat-reference-description";
        flavor.textContent = `H\u01b0\u01a1ng v\u1ecb: ${item.flavor}`;
        row.appendChild(flavor);
      }
      if (item.origin) {
        const origin = document.createElement("small");
        origin.className = "chat-reference-description";
        origin.textContent = `Ngu\u1ed3n g\u1ed1c: ${item.origin}`;
        row.appendChild(origin);
      }
      if (item.nutrition) {
        const nutrition = document.createElement("small");
        nutrition.className = "chat-reference-description";
        nutrition.textContent = `Dinh d\u01b0\u1ee1ng: ${item.nutrition}`;
        row.appendChild(nutrition);
      }
      if (item.ingredients) {
        const ingredients = document.createElement("small");
        ingredients.className = "chat-reference-description";
        ingredients.textContent = `Th\u00e0nh ph\u1ea7n: ${item.ingredients}`;
        row.appendChild(ingredients);
      }
    }
    if (typeof item.description === "string" && item.description.trim()) {
      const description = document.createElement("small");
      description.className = "chat-reference-description";
      description.textContent = item.description;
      row.appendChild(description);
    }
    if (item.kind !== "recipe_ingredient" && typeof item.source_url === "string") {
      try {
        const source = new URL(item.source_url);
        if (source.protocol === "https:") {
          const link = document.createElement("a");
          link.className = "chat-reference-source";
          link.href = source.href;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.textContent = item.source_name ? `Ngu\u1ed3n: ${item.source_name}` : "Ngu\u1ed3n nh\u00e0 s\u1ea3n xu\u1ea5t";
          row.appendChild(link);
        }
      } catch { /* Ignore unverified reference links. */ }
    }
    list.appendChild(row);
    });
  if (!list.childElementCount) return;
  section.appendChild(heading);
  if (recipeItems) section.appendChild(note);
  section.appendChild(list);
  messages.appendChild(section);
}

function validatedRecipeIngredientImageUrl(value) {
  const fallback = new URL("/api/products/default-image", API).href;
  if (typeof value !== "string" || !value.trim()) return fallback;
  try {
    const candidate = new URL(value, API);
    const apiOrigin = new URL(API).origin;
    const allowedPath = /^\/api\/products\/(?:\d+\/image|default-image)$/.test(candidate.pathname)
      || (candidate.pathname === "/api/recipe-ingredient-image" && candidate.searchParams.has("name"))
      || /^\/api\/recipes\/images\/[a-f0-9]{32}$/.test(candidate.pathname);
    return candidate.origin === apiOrigin && allowedPath ? candidate.href : fallback;
  } catch {
    return fallback;
  }
}

async function loadRecipeIllustration(recipe, imageNode) {
  const name = String(recipe?.RecipeName || "").trim();
  if (!name || !imageNode) return;
  const payload = {
    name: name.slice(0, 200),
    description: String(recipe.Description || "").slice(0, 500),
    ingredients: (Array.isArray(recipe.Ingredients) ? recipe.Ingredients : [])
      .slice(0, 30)
      .map(item => ({
        name: String(item.IngredientName || "").slice(0, 160),
        quantity: [item.Quantity, item.Unit].filter(Boolean).join(" ").slice(0, 80),
        is_primary: Boolean(item.IsPrimary)
      }))
      .filter(item => item.name),
    instructions: (Array.isArray(recipe.Instructions) ? recipe.Instructions : [])
      .slice(0, 30)
      .map(step => String(step.instruction || "").slice(0, 500))
      .filter(Boolean)
  };
  try {
    let image = await requestJson(`${API}/api/recipes/images`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      timeoutMs: 20000
    });
    if (image.status === "ready" && image.image_url) {
      imageNode.src = validatedRecipeIngredientImageUrl(image.image_url);
      return;
    }
    if (image.status !== "generating" || !image.image_id) return;
    for (let attempt = 0; attempt < 30; attempt += 1) {
      await new Promise(resolve => setTimeout(resolve, 1500));
      image = await requestJson(
        `${API}/api/recipes/images/${encodeURIComponent(image.image_id)}/status`,
        { timeoutMs: 10000 }
      );
      if (image.status === "ready" && image.image_url) {
        imageNode.src = validatedRecipeIngredientImageUrl(image.image_url);
        return;
      }
      if (image.status !== "generating") return;
    }
  } catch (error) {
    console.info("Recipe illustration is not ready:", error.message);
  }
}

function appendRecipeResults(recipes, suggestionsOnly = false, followUps = []) {
  if (!Array.isArray(recipes) || recipes.length === 0) return;
  const messages = document.querySelector("#chatMessages");
  const shouldScroll = shouldAutoScrollChat(messages);
  const wrapper = document.createElement("section");
  wrapper.className = "chat-recipe-results";
  wrapper.setAttribute("aria-label", suggestionsOnly ? "G\u1ee3i \u00fd m\u00f3n \u0103n" : "C\u00f4ng th\u1ee9c tham kh\u1ea3o");
  const heading = document.createElement("h3");
  heading.className = "chat-recipe-heading";
  heading.textContent = suggestionsOnly ? "Ch\u1ecdn m\u00f3n b\u1ea1n mu\u1ed1n n\u1ea5u" : "C\u00f4ng th\u1ee9c tham kh\u1ea3o";
  wrapper.appendChild(heading);

  if (suggestionsOnly) {
    recipes.forEach((rawRecipe, index) => {
      if (!rawRecipe || typeof rawRecipe !== "object") return;
      const name = String(rawRecipe.RecipeName ?? rawRecipe.recipeName ?? "").trim();
      if (!name) return;
      const card = document.createElement("article");
      card.className = "chat-recipe-suggestion-card";
      const text = document.createElement("div");
      text.className = "chat-recipe-suggestion-copy";
      const title = document.createElement("h4");
      title.textContent = `${index + 1}. ${name}`;
      const description = document.createElement("p");
      description.textContent = String(rawRecipe.Description ?? rawRecipe.description ?? "");
      text.append(title, description);
      const choose = document.createElement("button");
      choose.type = "button";
      choose.className = "chat-recipe-choose";
      choose.textContent = "Xem c\u00f4ng th\u1ee9c";
      choose.addEventListener("click", () => sendChat(`H\u01b0\u1edbng d\u1eabn n\u1ea5u m\u00f3n ${name}`));
      card.append(text, choose);
      wrapper.appendChild(card);
    });
    const actions = document.createElement("div");
    actions.className = "chat-recipe-suggestion-actions";
    (Array.isArray(followUps) ? followUps : []).forEach(label => {
      if (typeof label !== "string" || !label.trim()) return;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "chat-recipe-quick-action";
      button.textContent = label;
      button.addEventListener("click", () => sendChat(label));
      actions.appendChild(button);
    });
    if (actions.childElementCount) wrapper.appendChild(actions);
    messages.appendChild(wrapper);
    if (shouldScroll) messages.scrollTop = messages.scrollHeight;
    return;
  }

  recipes.forEach(rawRecipe => {
    if (!rawRecipe || typeof rawRecipe !== "object") return;
    const rawIngredients = Array.isArray(rawRecipe.Ingredients)
      ? rawRecipe.Ingredients
      : Array.isArray(rawRecipe.ingredients) ? rawRecipe.ingredients : [];
    const rawInstructions = Array.isArray(rawRecipe.Instructions)
      ? rawRecipe.Instructions
      : Array.isArray(rawRecipe.instructions) ? rawRecipe.instructions : [];
    const recipe = {
      ...rawRecipe,
      RecipeID: rawRecipe.RecipeID ?? rawRecipe.recipeId,
      RecipeName: rawRecipe.RecipeName ?? rawRecipe.recipeName,
      Description: rawRecipe.Description ?? rawRecipe.description,
      ImageURL: rawRecipe.ImageURL ?? rawRecipe.image,
      PrimaryIngredientName: rawRecipe.PrimaryIngredientName ?? rawRecipe.primaryIngredient ?? rawRecipe.mainIngredient,
      PrimaryIngredientImageURL: rawRecipe.PrimaryIngredientImageURL ?? rawRecipe.primaryIngredientImageUrl,
      Servings: rawRecipe.Servings ?? rawRecipe.servings,
      Difficulty: rawRecipe.Difficulty ?? rawRecipe.difficulty,
      PreparationTimeMinutes: rawRecipe.PreparationTimeMinutes ?? rawRecipe.preparationTime,
      CookingTimeMinutes: rawRecipe.CookingTimeMinutes ?? rawRecipe.cookingTime,
      SourceType: rawRecipe.SourceType ?? rawRecipe.sourceType,
      Ingredients: rawIngredients.map(item => {
        const match = Array.isArray(item.productMatches) ? item.productMatches[0] : null;
        return {
          ...item,
          IngredientName: item.IngredientName ?? item.ingredientName,
          Quantity: item.Quantity ?? item.quantity,
          Unit: item.Unit ?? item.unit,
          Optional: item.Optional ?? item.optional,
          ProductID: item.ProductID ?? match?.productId,
          StoreProductName: item.StoreProductName ?? match?.name,
          StoreBrand: item.StoreBrand ?? match?.brand,
          StoreCategory: item.StoreCategory ?? match?.category,
          StoreUnit: item.StoreUnit ?? match?.unit,
          StorePrice: item.StorePrice ?? match?.price,
          SoLuongTon: item.SoLuongTon ?? match?.stock,
          StockStatus: item.StockStatus ?? match?.stockStatus,
          ProductImageURL: item.ProductImageURL ?? item.image ?? match?.image,
          IsAvailableInStore: item.IsAvailableInStore ?? Boolean(match),
          IsInStock: item.IsInStock ?? (Number(match?.stock) > 0),
          IsPrimary: item.IsPrimary ?? item.isPrimary ?? false
        };
      }),
      Instructions: rawInstructions.map((step, index) => typeof step === "string"
        ? { step_number: index + 1, title: `Bước ${index + 1}`, instruction: step }
        : {
            ...step,
            step_number: step.step_number ?? step.stepNumber ?? step.StepNumber ?? index + 1,
            title: step.title ?? step.Title ?? `Bước ${index + 1}`,
            instruction: step.instruction ?? step.description ?? step.Description ?? "",
            duration_minutes: step.duration_minutes ?? step.durationMinutes ?? step.duration ?? null
          })
    };
    const card = document.createElement("article");
    card.className = "chat-recipe-card is-collapsed";
    const media = document.createElement("div");
    media.className = "chat-recipe-media";
    const primaryIngredient = recipe.Ingredients.find(item => item.IsPrimary) || null;
    const primaryIngredientName = String(recipe.PrimaryIngredientName || primaryIngredient?.IngredientName || "ingredient");
    const recipeImageUrl = validatedRecipeIngredientImageUrl(
      recipe.PrimaryIngredientImageURL || primaryIngredient?.ProductImageURL
    );
    const recipePlaceholderUrl = new URL("/api/products/default-image", API).href;
    const ingredientImage = document.createElement("img");
    ingredientImage.className = "chat-recipe-image";
    ingredientImage.src = recipeImageUrl;
    ingredientImage.alt = String(recipe.RecipeName || primaryIngredientName);
    ingredientImage.loading = "lazy";
    ingredientImage.addEventListener("error", () => {
      if (ingredientImage.src !== recipePlaceholderUrl) {
        ingredientImage.dataset.fallbackApplied = "true";
        ingredientImage.src = recipePlaceholderUrl;
      } else ingredientImage.hidden = true;
    });
    media.appendChild(ingredientImage);

    const body = document.createElement("div");
    body.className = "chat-recipe-body";
    const source = document.createElement("small");
    source.className = "chat-recipe-source";
    source.textContent = recipe.SourceType === "database"
      ? "Công thức đã lưu trong SmartMart"
      : "Công thức AI tạo · mang tính tham khảo";
    const title = document.createElement("h4");
    title.className = "chat-recipe-name";
    title.textContent = String(recipe.RecipeName || "C\u00f4ng th\u1ee9c");
    const description = document.createElement("p");
    description.className = "chat-recipe-description";
    description.textContent = String(recipe.Description || "");
    const preparation = Number(recipe.PreparationTimeMinutes) || 0;
    const cooking = Number(recipe.CookingTimeMinutes) || 0;
    const meta = document.createElement("p");
    meta.className = "chat-recipe-meta";
    meta.textContent = [recipe.CategoryName || "M\u00f3n \u0103n", `${Number(recipe.Servings) || 1} ng\u01b0\u1eddi`, `Chu\u1ea9n b\u1ecb ${preparation} ph\u00fat`, `Ch\u1ebf bi\u1ebfn ${cooking} ph\u00fat`, `T\u1ed5ng ${preparation + cooking} ph\u00fat`, ({easy:"D\u1ec5",medium:"Trung b\u00ecnh",hard:"Kh\u00f3"})[recipe.Difficulty] || ""].filter(Boolean).join(" \u00b7 ");
    const summary = document.createElement("p");
    summary.className = "chat-recipe-summary";
    const summaryIngredients = (Array.isArray(recipe.Ingredients) ? recipe.Ingredients : []).slice(0, 3);
    const ingredientSummaryText = summaryIngredients.map(item => {
      const quantity = [item.Quantity, item.Unit].filter(Boolean).join(" ");
      return `${quantity ? `${quantity} ` : ""}${String(item.IngredientName || "")}`.trim();
    }).filter(Boolean).join(" \u00b7 ");
    const remainingIngredients = Math.max(0, (Array.isArray(recipe.Ingredients) ? recipe.Ingredients.length : 0) - summaryIngredients.length);
    summary.textContent = ingredientSummaryText
      ? `Nguy\u00ean li\u1ec7u: ${ingredientSummaryText}${remainingIngredients ? ` \u00b7 +${remainingIngredients} nguy\u00ean li\u1ec7u` : ""}`
      : "Xem nguy\u00ean li\u1ec7u v\u00e0 h\u01b0\u1edbng d\u1eabn ch\u1ebf bi\u1ebfn chi ti\u1ebft.";

    const favorite = document.createElement("button");
    favorite.type = "button";
    favorite.className = "chat-recipe-favorite";
    const favoriteId = String(recipe.RecipeID || `${recipe.RecipeName}|${(recipe.Ingredients || []).map(item => item.IngredientName).join(",")}`);
    const favoriteKey = "smartmart-recipe-favorites";
    const getFavorites = () => { try { return JSON.parse(localStorage.getItem(favoriteKey) || "[]"); } catch { return []; } };
    const refreshFavorite = () => {
      const saved = getFavorites().includes(favoriteId);
      favorite.textContent = saved ? "\u2665" : "\u2661";
      favorite.setAttribute("aria-label", saved ? "\u0110\u00e3 l\u01b0u c\u00f4ng th\u1ee9c" : "L\u01b0u c\u00f4ng th\u1ee9c y\u00eau th\u00edch");
      favorite.title = saved ? "\u0110\u00e3 l\u01b0u" : "L\u01b0u c\u00f4ng th\u1ee9c";
      favorite.setAttribute("aria-pressed", String(saved));
    };
    favorite.addEventListener("click", () => {
      const saved = getFavorites();
      const index = saved.indexOf(favoriteId);
      if (index >= 0) saved.splice(index, 1); else saved.push(favoriteId);
      try { localStorage.setItem(favoriteKey, JSON.stringify(saved)); } catch { /* storage unavailable */ }
      refreshFavorite();
    });
    refreshFavorite();

    const toggle = document.createElement("button");
    toggle.className = "chat-recipe-toggle";
    toggle.type = "button";
    toggle.textContent = "Xem th\u00eam";
    toggle.setAttribute("aria-expanded", "false");
    const details = document.createElement("div");
    details.className = "chat-recipe-details";
    details.hidden = true;

    const servingsHeading = document.createElement("label");
    servingsHeading.className = "recipe-servings-control";
    servingsHeading.textContent = "Kh\u1ea9u ph\u1ea7n ";
    const servingsInput = document.createElement("input");
    const baseServings = Math.max(1, Number(recipe.Servings) || 1);
    servingsInput.type = "number"; servingsInput.min = "1"; servingsInput.max = "30"; servingsInput.value = String(baseServings);
    servingsInput.setAttribute("aria-label", "S\u1ed1 ng\u01b0\u1eddi \u0103n");
    servingsHeading.appendChild(servingsInput);
    const ingredientsHeading = document.createElement("strong");
    ingredientsHeading.textContent = "Nguy\u00ean li\u1ec7u";
    const ingredients = document.createElement("ul");
    ingredients.className = "chat-recipe-ingredients";
    const quantities = [];
    (Array.isArray(recipe.Ingredients) ? recipe.Ingredients : []).forEach(item => {
      const row = document.createElement("li");
      row.className = "chat-recipe-ingredient";
      const top = document.createElement("div"); top.className = "recipe-ingredient-top";
      const quantity = document.createElement("span"); quantity.className = "recipe-ingredient-quantity";
      const baseQuantity = Number(item.Quantity) || 0;
      const unit = String(item.Unit || "");
      quantities.push({node: quantity, base: baseQuantity, unit});
      const name = document.createElement("span"); name.className = "recipe-ingredient-name"; name.textContent = String(item.IngredientName || "");
      top.append(quantity, name);
      if (item.IngredientType) { const kind = document.createElement("small"); kind.className = "recipe-ingredient-type"; kind.textContent = String(item.IngredientType); top.appendChild(kind); }
      const availability = document.createElement("small");
      availability.className = item.IsAvailableInStore ? (item.IsInStock ? "recipe-ingredient-in-stock" : "recipe-ingredient-out-of-stock") : "recipe-ingredient-external";
      availability.textContent = item.IsAvailableInStore ? (item.StockStatus === "unknown" ? "C\u00f3 trong danh m\u1ee5c \u00b7 t\u1ed3n kho ch\u01b0a c\u1eadp nh\u1eadt" : item.IsInStock ? "C\u00f3 trong danh m\u1ee5c \u00b7 c\u00f2n h\u00e0ng" : "C\u00f3 trong danh m\u1ee5c \u00b7 h\u1ebft h\u00e0ng") : "Kh\u00f4ng t\u00ecm th\u1ea5y trong danh m\u1ee5c";
      top.appendChild(availability); row.appendChild(top);
      if (Number(item.ProductID) > 0 && item.StoreProductName) {
        const productRow = document.createElement("div"); productRow.className = "recipe-store-product";
        const productImage = document.createElement("img");
        productImage.alt = String(item.StoreProductName);
        productImage.loading = "lazy";
        productImage.src = new URL(String(item.ProductImageURL || `/api/products/${Number(item.ProductID)}/image`), API).href;
        productImage.addEventListener("error", () => { productImage.hidden = true; });
        const productInfo = document.createElement("span");
        productInfo.className = "recipe-store-product-info";
        const inventoryText = item.StockStatus === "unknown"
          ? "Tồn kho chưa cập nhật"
          : `${item.IsInStock ? "Còn" : "Hết hàng"}: ${Number(item.SoLuongTon) || 0} ${String(item.StoreUnit || "sản phẩm")}`;
        productInfo.textContent = [
          String(item.StoreProductName),
          item.StoreBrand,
          item.StoreCategory,
          item.StorePrice != null ? formatMoney(item.StorePrice) : "",
          inventoryText
        ].filter(Boolean).join(" · ");
        productRow.append(productImage, productInfo);
        const view = document.createElement("button"); view.type = "button"; view.className = "chat-recipe-product-link"; view.textContent = `Xem ${item.StoreProductName}`;
        view.addEventListener("click", () => { prioritizeChatProduct(item.ProductID); showProductDetail(Number(item.ProductID)); });
        productRow.appendChild(view);
        if (item.IsInStock) {
          const product = {MaSP:Number(item.ProductID),TenSP:item.StoreProductName,ThuongHieu:item.StoreBrand || "",GiaBan:item.StorePrice,DonViTinh:item.StoreUnit || "",SoLuongTon:item.SoLuongTon,Anh:item.ProductImageURL};
          const add = document.createElement("button"); add.type = "button"; add.className = "chat-recipe-product-link"; add.textContent = "Th\u00eam v\u00e0o gi\u1ecf";
          add.addEventListener("click", () => addProductToCart(product, add)); productRow.appendChild(add);
        }
        row.appendChild(productRow);
      }
      if (item.Notes) { const note = document.createElement("small"); note.textContent = String(item.Notes); row.appendChild(note); }
      ingredients.appendChild(row);
    });
    const refreshQuantities = () => {
      const servings = Math.min(30, Math.max(1, Number(servingsInput.value) || baseServings));
      quantities.forEach(entry => { const value = entry.base * servings / baseServings; entry.node.textContent = `${Number.isInteger(value) ? value : Number(value.toFixed(2))} ${entry.unit}`.trim(); });
    };
    servingsInput.addEventListener("input", refreshQuantities); refreshQuantities();

    const progress = document.createElement("div"); progress.className = "recipe-progress";
    const progressLabel = document.createElement("span");
    const progressBar = document.createElement("div"); progressBar.className = "recipe-progress-bar";
    const progressFill = document.createElement("span"); progressBar.appendChild(progressFill); progress.append(progressLabel, progressBar);
    const stepsHeading = document.createElement("strong"); stepsHeading.textContent = "C\u00e1ch ch\u1ebf bi\u1ebfn";
    const steps = document.createElement("ol"); steps.className = "chat-recipe-steps";
    const checks = [];
    (Array.isArray(recipe.Instructions) ? recipe.Instructions : []).forEach((step, index) => {
      const row = document.createElement("li"); const label = document.createElement("label"); const check = document.createElement("input");
      check.type = "checkbox"; check.setAttribute("aria-label", `Ho\u00e0n th\u00e0nh b\u01b0\u1edbc ${index + 1}`); checks.push(check);
      const text = document.createElement("span"); text.textContent = String(step.instruction || ""); label.append(check, text); row.appendChild(label);
      const timing = [step.temperature_c != null ? `${step.temperature_c}\u00b0C` : "", step.duration_minutes != null ? `${step.duration_minutes} ph\u00fat` : ""].filter(Boolean).join(" \u00b7 ");
      if (timing) { const small = document.createElement("small"); small.textContent = timing; row.appendChild(small); }
      steps.appendChild(row);
    });
    const refreshProgress = () => { const done = checks.filter(input => input.checked).length; progressLabel.textContent = `Ti\u1ebfn \u0111\u1ed9: ${done}/${checks.length} b\u01b0\u1edbc`; progressFill.style.width = `${checks.length ? done / checks.length * 100 : 0}%`; };
    checks.forEach(check => check.addEventListener("change", refreshProgress)); refreshProgress();
    details.append(servingsHeading, ingredientsHeading, ingredients, progress, stepsHeading, steps);
    const nutrition = recipe.NutritionPerServing;
    const nutritionText = nutrition ? `${nutrition.calories_kcal} kcal \u00b7 P ${nutrition.protein_g}g \u00b7 C ${nutrition.carbohydrate_g}g \u00b7 G ${nutrition.fat_g}g (\u01b0\u1edbc t\u00ednh/kh\u1ea9u ph\u1ea7n)` : "";
    const notes = [["D\u1ee5ng c\u1ee5", (recipe.Tools || []).join(", ")], ["Dinh d\u01b0\u1ee1ng tham kh\u1ea3o", nutritionText], ["M\u1eb9o", recipe.Tips], ["Tr\u00ecnh b\u00e0y", recipe.Presentation], ["B\u1ea3o qu\u1ea3n", recipe.StorageNotes], ["An to\u00e0n th\u1ef1c ph\u1ea9m", recipe.SafetyNotes]];
    notes.forEach(([label, value]) => { if (!value) return; const note = document.createElement("p"); note.className = "chat-recipe-note"; note.textContent = `${label}: ${value}`; details.appendChild(note); });
    toggle.addEventListener("click", () => {
      details.hidden = !details.hidden;
      const expanded = !details.hidden;
      card.classList.toggle("is-expanded", expanded);
      card.classList.toggle("is-collapsed", !expanded);
      toggle.setAttribute("aria-expanded", String(expanded));
      toggle.textContent = expanded ? "Thu g\u1ecdn" : "Xem th\u00eam";
    });
    body.append(source, title, description, meta, summary, favorite, toggle, details);
    card.append(media, body); wrapper.appendChild(card);
    loadRecipeIllustration(recipe, ingredientImage);

  });
  messages.appendChild(wrapper);
  if (shouldScroll) messages.scrollTop = messages.scrollHeight;
}

async function recordVisualSearchFeedback(searchId, productId, action, button) {
  try {
    await requestJson(`${API}/api/visual-search/feedback`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ search_id: searchId, product_id: productId, action })
    });
    if (button) {
      button.textContent = "Đã ghi nhận";
      button.disabled = true;
    }
  } catch (error) {
    if (button) button.textContent = "Thử lại phản hồi";
    console.warn("Không thể ghi nhận phản hồi tìm kiếm:", error.message);
  }
}

async function loadMoreVisualResults(button) {
  const searchId = button.dataset.searchId;
  const offset = Number(button.dataset.offset || 10);
  button.disabled = true;
  button.textContent = "Đang tải...";
  try {
    const data = await requestJson(
      `${API}/api/chat/search-by-image/${encodeURIComponent(searchId)}?offset=${offset}&limit=10`
    );
    appendChatProductResults(
      data.products,
      "Kết quả tìm kiếm bằng hình ảnh",
      searchId,
      data.has_more,
      offset + data.products.length,
      button.closest(".chat-product-results")
    );
  } catch (error) {
    button.disabled = false;
    button.textContent = "Thử tải lại";
    console.warn("Không thể tải thêm kết quả ảnh:", error.message);
  }
}

async function sendChat(question) {
  const input = document.querySelector("#question");
  const button = document.querySelector("#sendButton");
  const hasImage = !!state.pendingImageFile && !state.pendingImageSending;

  if (button.disabled || state.pendingImageLoading || (!question.trim() && !hasImage)) return;
  const requestId = ++chatRequestId;

  // Nếu có ảnh pending → gửi qua search-by-image
  if (hasImage) {
    const file = state.pendingImageFile;
    const previewSrc = document.querySelector("#chatPreviewImg").src;
    const userMessage = question || "Tìm sản phẩm tương tự với ảnh này.";
    const historyEntry = {
      role: "user",
      content: question || "Tìm sản phẩm bằng ảnh.",
      image: state.pendingImageThumbnail,
      client_id: createBrowserUuid()
    };
    const previousHistory = chatContextHistory(state.chatHistory);
    let targetConversationId = state.conversationId;
    appendImageMessage("user", userMessage, previewSrc);
    state.chatHistory.push(historyEntry);
    const localHistorySave = persistChatHistory().catch(error => {
      console.warn("Could not save chat history before image search:", error.name);
    });

    state.pendingImageSending = true;
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    button.textContent = "…";
    input.disabled = true;
    input.value = "";
    input.style.height = "";
    input.placeholder = "Đang phân tích ảnh; bạn vẫn có thể gửi tin nhắn khác...";
    document.querySelector("#chatImagePreview").hidden = true;
    document.querySelector("#chatPreviewImg").src = "";
    document.querySelector("#chatImageBtn").classList.remove("has-image");
    document.querySelector("#chatImageFile").disabled = true;
    document.querySelector("#removeChatImage").disabled = true;

    const thinkingEl = appendThinkingIndicator("Đang phân tích hình ảnh và tìm sản phẩm trong CSDL...");

    try {
      const form = new FormData();
      form.append("file", file);
      form.append("message", question || "");
      form.append("history", JSON.stringify(previousHistory));
      form.append("session_key", state.sessionKey);
      form.append("user_image", state.pendingImageThumbnail || "");
      const createSession = targetConversationId
        ? Promise.resolve(null)
        : requestJson(`${API}/api/chat/session`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ session_key: state.sessionKey, title: historyEntry.content })
          });
      const [created] = await Promise.all([createSession, localHistorySave]);
      if (created) {
        targetConversationId = created.conversation_id;
        if (requestId === chatRequestId) persistChatConversationId(targetConversationId);
      }
      if (!targetConversationId) {
        throw new Error("Không thể tạo phiên trò chuyện.");
      }
      form.append("conversation_id", targetConversationId);

      const data = await requestJson(`${API}/api/chat/search-by-image`, { method: "POST", body: form });
      if (requestId !== chatRequestId) return;
      thinkingEl.remove();

      persistChatConversationId(data.conversation_id);
      data.answer = String(data.answer || "Đã tìm kiếm xong.");
      state.chatHistory.push({ role: "assistant", content: data.answer, response: data });
      renderAssistantResponse(data, { updateCatalog: true });
      void persistChatHistory().catch(error => {
        console.warn("Could not save image search response locally:", error.name);
      });
      clearChatImage();
    } catch (error) {
      if (requestId !== chatRequestId) return;
      thinkingEl.remove();
      document.querySelector("#chatPreviewImg").src = previewSrc;
      document.querySelector("#chatImagePreview").hidden = false;
      document.querySelector("#chatImageBtn").classList.add("has-image");
      input.value = question;
      input.placeholder = "Thêm mô tả (tùy chọn) rồi nhấn gửi...";
      appendMessage("assistant", error.message || "Không thể tìm kiếm bằng ảnh lúc này.");
    } finally {
      thinkingEl.remove();
      if (requestId === chatRequestId) {
        state.pendingImageSending = false;
        button.disabled = false;
        button.removeAttribute("aria-busy");
        button.textContent = "↑";
        input.disabled = false;
        document.querySelector("#chatImageFile").disabled = false;
        document.querySelector("#removeChatImage").disabled = false;
      }
    }
    return;
  }

  if (!question.trim()) return;
  const previousHistory = chatContextHistory(state.chatHistory);
  appendMessage("user", question);
  state.chatHistory.push({ role: "user", content: question, client_id: createBrowserUuid() });
  const localHistorySave = persistChatHistory().catch(error => {
    console.warn("Could not save chat history before sending:", error.name);
  });
  input.value = "";
  input.style.height = "";
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  button.textContent = "…";
  const thinkingEl = appendThinkingIndicator("Đang phân tích câu hỏi và tra cứu dữ liệu...");
  const chatStartedAt = performance.now();
  let firstEventAt = null;
  let firstTextAt = null;
  let streamedText = "";
  let streamingContent = null;
  const showStreamDelta = text => {
    if (requestId !== chatRequestId || !text) return;
    if (firstTextAt === null) firstTextAt = performance.now();
    if (!streamingContent) {
      const content = thinkingEl.querySelector(".thinking-content");
      const dots = content.querySelector(".thinking-dots");
      if (dots) dots.remove();
      content.replaceChildren();
      streamingContent = document.createElement("span");
      content.appendChild(streamingContent);
    }
    streamedText += text;
    streamingContent.innerHTML = renderMarkdown(streamedText);
    const messages = document.querySelector("#chatMessages");
    if (shouldAutoScrollChat(messages)) messages.scrollTop = messages.scrollHeight;
  };
  try {
    const streamPromise = requestChatStream(
      `${API}/api/chat/stream`,
      {
        question,
        history: previousHistory,
        recent_product_ids: state.recentProductIds,
        conversation_id: state.conversationId,
        session_key: state.sessionKey
      },
      showStreamDelta,
      () => {
        if (firstEventAt === null) firstEventAt = performance.now();
      },
      conversationId => {
        if (requestId === chatRequestId) persistChatConversationId(conversationId);
      }
    );
    const [, data] = await Promise.all([localHistorySave, streamPromise]);
    if (requestId !== chatRequestId) return;
    const responseReceivedAt = performance.now();
    thinkingEl.remove();
    persistChatConversationId(data.conversation_id);
    data.answer = String(data.answer || "Mình chưa có câu trả lời phù hợp lúc này.");
    state.chatHistory.push({ role: "assistant", content: data.answer, response: data });
    const displayedProductIds = renderAssistantResponse(data, { updateCatalog: true });
    const renderedAt = performance.now();
    void persistChatHistory().catch(error => {
      console.warn("Could not save chat response locally:", error.name);
    });
    if (data.recommendation_candidate === true && displayedProductIds.length > 0) {
        try {
          await requestJson(`${API}/api/chat/recommendations/displayed`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              conversation_id: data.conversation_id,
              product_ids: displayedProductIds
            })
          });
        } catch (error) {
          console.error("Không thể lưu trạng thái đề xuất đã hiển thị:", error.message);
        }
    }
    console.debug("SmartMart chat timing", {
      first_event_ms: firstEventAt === null
        ? null
        : Number((firstEventAt - chatStartedAt).toFixed(1)),
      first_text_ms: firstTextAt === null
        ? null
        : Number((firstTextAt - chatStartedAt).toFixed(1)),
      render_after_response_ms: Number((renderedAt - responseReceivedAt).toFixed(1)),
      total_to_render_ms: Number((renderedAt - chatStartedAt).toFixed(1))
    });
  } catch (error) {
    if (requestId !== chatRequestId) return;
    thinkingEl.remove();
    appendMessage(
      "assistant",
      error.name === "AbortError"
        ? "Yêu cầu mất quá nhiều thời gian. Vui lòng thử lại sau."
        : error.message || "Không thể kết nối trợ lý."
    );
  } finally {
    thinkingEl.remove();
    if (requestId === chatRequestId) {
      button.disabled = false;
      button.removeAttribute("aria-busy");
      button.textContent = "↑";
    }
  }
}

async function boot() {
  const sessionRestore = clearPendingChatSession().then(restoreCurrentChatSession).catch(error => {
    console.error("Could not restore the current chat session:", error.name);
    renderChatHistory(state.chatHistory);
  });
  try {
    const [filterOptions, health] = await Promise.all([
      requestJson(`${API}/api/filters`),
      requestJson(`${API}/api/health`)
    ]);
    state.totalProducts = Number(filterOptions.total_products || 0);
    document.querySelector("#totalProducts").textContent =
      `${state.totalProducts.toLocaleString("vi-VN")} sản phẩm trong cửa hàng`;
    initializePriceRange(filterOptions.max_price);
    renderCategories(filterOptions.categories || []);
    renderBrands(filterOptions.brands || []);
    document.querySelector("#apiDot").classList.add("online");
    const geminiStatus = health.gemini?.status || (
      health.chat_ai_configured === true ? "unknown" : "not_configured"
    );
    const databaseLabel = health.database?.using_fallback
      ? "DB đang dùng SQLite dự phòng"
      : health.database?.status === "connected"
        ? "SQL Server đang kết nối"
        : "DB chưa xác định";
    const geminiLabels = {
      available: "Gemini đang hoạt động",
      unknown: "Gemini đã cấu hình · chưa kiểm tra",
      unavailable: "Gemini tạm thời không khả dụng",
      not_configured: "Gemini chưa cấu hình"
    };
    document.querySelector("#apiStatus").textContent =
      `API đang hoạt động · ${databaseLabel}`;
    document.querySelector("#chatStatus").textContent =
      geminiLabels[geminiStatus] || "Gemini chưa xác định";
    document.querySelector("#chatStatusDot").classList.toggle(
      "online",
      geminiStatus === "available"
    );
    await sessionRestore;
    await searchProducts();
  } catch (error) {
    document.querySelector("#apiStatus").textContent = "API chưa kết nối";
    document.querySelector("#chatStatus").textContent = "Đang kết nối";
    document.querySelector("#chatStatusDot").classList.remove("online");
    document.querySelector("#productList").innerHTML = `<div class="empty-state">${escapeHtml(error.message)}</div>`;
    await sessionRestore;
  }
}

async function startNewChat() {
  chatRequestId += 1;
  isResettingChat = true;
  const previousSessionKey = state.sessionKey;
  state.sessionKey = createBrowserUuid();
  try {
    localStorage.setItem(CHAT_SESSION_KEY, state.sessionKey);
  } catch (error) {
    console.warn("Could not rotate the current chat session key:", error.name);
  }
  try {
    localStorage.setItem(CHAT_SESSION_CLEAR_PENDING_KEY, previousSessionKey);
  } catch (error) {
    console.warn("Could not save pending chat cleanup state:", error.name);
  }
  for (const key of [
    CHAT_HISTORY_KEY,
    CHAT_SESSION_FALLBACK_KEY,
    CHAT_SESSION_POINTER_KEY,
    CHAT_PRODUCTS_KEY,
    CHAT_CONVERSATION_ID_KEY
  ]) {
    try {
      localStorage.removeItem(key);
    } catch (error) {
      console.warn("Could not remove saved chat session metadata:", error.name);
    }
  }
  state.chatHistory = [];
  state.recentProductIds = [];
  state.conversationId = null;
  clearChatImage();
  document.querySelector("#question").value = "";
  document.querySelector("#question").style.height = "";
  document.querySelector("#question").disabled = true;
  document.querySelector("#sendButton").disabled = true;
  document.querySelector("#sendButton").removeAttribute("aria-busy");
  document.querySelector("#sendButton").textContent = "\u2191";
  document.querySelector("#chatImageFile").disabled = false;
  document.querySelector("#removeChatImage").disabled = true;
  document.querySelector("#chatMessages").replaceChildren();
  document.querySelector("#chatMessages").hidden = true;
  document.querySelector("#chatWelcome").hidden = false;
  document.querySelector("#clearChatConfirmation").hidden = true;
  document.querySelector("#chatPersistenceNotice").hidden = true;
  document.querySelector("#chatImageFile").disabled = true;
  try {
    const cleared = await clearSavedChatSession(previousSessionKey);
    if (cleared) {
      try {
        localStorage.removeItem(CHAT_SESSION_CLEAR_PENDING_KEY);
      } catch (error) {
        console.warn("Could not clear pending chat cleanup state:", error.name);
      }
    }
  } finally {
    isResettingChat = false;
    document.querySelector("#question").disabled = false;
    document.querySelector("#sendButton").disabled = false;
    document.querySelector("#chatImageFile").disabled = false;
    document.querySelector("#removeChatImage").disabled = false;
  }
}

function resizeChatInput(input) {
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 120)}px`;
}

document.querySelector("#searchForm").addEventListener("submit", event => { event.preventDefault(); searchProducts(); });
document.querySelector("#keyword").addEventListener("input", debounceSearch);
document.querySelector("#categoryList").addEventListener("change", event => {
  const input = event.target.closest("[data-category]");
  if (!input) return;
  state.activeCategory = input.checked ? input.dataset.category : "";
  renderCategories(state.categories);
  renderActiveFilters();
});
document.querySelector("#categoryViewMore").addEventListener("click", () => {
  state.showAllCategories = !state.showAllCategories;
  renderCategories(state.categories);
});
document.querySelector("#brandList").addEventListener("change", event => {
  const input = event.target.closest("[data-brand]");
  if (!input) return;
  if (input.checked) state.selectedBrands.add(input.dataset.brand);
  else state.selectedBrands.delete(input.dataset.brand);
  renderBrands();
  renderActiveFilters();
});
document.querySelector("#brandSearch").addEventListener("input", () => renderBrands());
document.querySelector("#brandViewMore").addEventListener("click", () => {
  state.showAllBrands = !state.showAllBrands;
  renderBrands();
});
document.querySelectorAll(".quick-prices button").forEach(button => {
  button.addEventListener("click", () => {
    setPriceRange(button.dataset.minPrice, button.dataset.maxPrice);
    renderActiveFilters();
  });
});
["minPriceRange", "maxPriceRange"].forEach(id => {
  document.querySelector(`#${id}`).addEventListener("input", event => {
    const minRange = document.querySelector("#minPriceRange");
    const maxRange = document.querySelector("#maxPriceRange");
    if (Number(minRange.value) > Number(maxRange.value)) {
      if (event.target === minRange) maxRange.value = minRange.value;
      else minRange.value = maxRange.value;
    }
    setPriceRange(minRange.value, maxRange.value);
    renderActiveFilters();
  });
});
["minPriceFilter", "maxPriceFilter"].forEach(id => {
  document.querySelector(`#${id}`).addEventListener("change", () => {
    setPriceRange(
      document.querySelector("#minPriceFilter").value,
      document.querySelector("#maxPriceFilter").value
    );
    renderActiveFilters();
  });
});
document.querySelector("#inStockOnly").addEventListener("change", () => {
  if (document.querySelector("#inStockOnly").checked) document.querySelector("#outOfStockOnly").checked = false;
  renderActiveFilters();
});
document.querySelector("#outOfStockOnly").addEventListener("change", () => {
  if (document.querySelector("#outOfStockOnly").checked) document.querySelector("#inStockOnly").checked = false;
  renderActiveFilters();
});
document.querySelector("#applyFilters").addEventListener("click", () => {
  closeMobileFilterSidebar();
  searchProducts();
});
document.querySelector("#sortBy").addEventListener("change", () => searchProducts());
document.querySelector("#toggleFilters").addEventListener("click", toggleFilterSidebar);
document.querySelector("#closeFilters").addEventListener("click", closeMobileFilterSidebar);
document.querySelector("#filterBackdrop").addEventListener("click", closeMobileFilterSidebar);
document.querySelector("#collapseFilters").addEventListener("click", event => {
  const sidebar = document.querySelector("#filterSidebar");
  const expanded = sidebar.classList.toggle("content-collapsed") === false;
  document.querySelector("#filterContent").hidden = !expanded;
  event.currentTarget.setAttribute("aria-expanded", String(expanded));
  event.currentTarget.setAttribute("aria-label", expanded ? "Thu gọn bộ lọc" : "Mở bộ lọc");
  event.currentTarget.textContent = expanded ? "−" : "+";
});
document.querySelectorAll(".view-button").forEach(button => {
  button.addEventListener("click", () => {
    state.viewMode = button.dataset.view;
    document.querySelectorAll(".view-button").forEach(item => {
      const active = item === button;
      item.classList.toggle("active", active);
      item.setAttribute("aria-pressed", String(active));
    });
    productList.classList.toggle("list-view", state.viewMode === "list");
  });
});
document.querySelector("#activeFilterChips").addEventListener("click", event => {
  const chip = event.target.closest("[data-remove-filter]");
  if (chip) removeActiveFilter(chip.dataset.removeFilter, chip.dataset.filterValue || "");
});
document.querySelector("#loadMoreProducts").addEventListener("click", () => searchProducts({ append: true }));
document.querySelector("#clearFilters").addEventListener("click", resetFilters);
document.querySelector("#cartButton").addEventListener("click", () => {
  updateCartDisplays();
  document.querySelector("#cartDialog").showModal();
});
document.querySelector("#closeCart").addEventListener("click", () => closeDialogWithMotion(document.querySelector("#cartDialog")));
document.querySelector("#cartDialog").addEventListener("click", event => {
  if (event.target === event.currentTarget) closeDialogWithMotion(event.currentTarget);
});
document.querySelectorAll("dialog").forEach(dialog => {
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    closeDialogWithMotion(dialog);
  });
});
document.querySelector("#cartItems").addEventListener("click", event => {
  const increment = event.target.closest("[data-cart-increment]");
  const decrement = event.target.closest("[data-cart-decrement]");
  const remove = event.target.closest("[data-remove-cart-item]");
  if (increment) {
    const productId = Number(increment.dataset.cartIncrement);
    changeCartQuantity(productId, Number(state.cart[productId]?.SoLuong || 0) + 1);
  } else if (decrement) {
    const productId = Number(decrement.dataset.cartDecrement);
    changeCartQuantity(productId, Math.max(1, Number(state.cart[productId]?.SoLuong || 1) - 1));
  } else if (remove) {
    removeCartItem(Number(remove.dataset.removeCartItem));
  }
});
document.querySelector("#cartItems").addEventListener("change", event => {
  const input = event.target.closest("[data-cart-quantity]");
  if (!input) return;
  const productId = Number(input.dataset.cartQuantity);
  const quantity = Number(input.value);
  if (!Number.isSafeInteger(quantity) || quantity < 1 || !changeCartQuantity(productId, quantity)) {
    updateCartDisplays();
  }
});
document.querySelector("#clearCart").addEventListener("click", () => {
  if (cartItemCount()) document.querySelector("#clearCartConfirmation").hidden = false;
});
document.querySelector("#cancelClearCart").addEventListener("click", () => {
  document.querySelector("#clearCartConfirmation").hidden = true;
});
document.querySelector("#confirmClearCart").addEventListener("click", () => {
  state.cart = {};
  try {
    localStorage.removeItem(CART_KEY);
  } catch (error) {
    console.warn("Không thể xóa giỏ hàng đã lưu:", error.name);
  }
  document.querySelector("#clearCartConfirmation").hidden = true;
  updateCartDisplays();
});
productList.addEventListener("click", event => {
  const addButton = event.target.closest("[data-cart-product-id]");
  if (addButton && productList.contains(addButton)) {
    const product = state.productsById.get(Number(addButton.dataset.cartProductId));
    if (product) addProductToCart(product, addButton);
    return;
  }
  const detailButton = event.target.closest("[data-product-id]");
  if (detailButton && productList.contains(detailButton)) {
    showProductDetail(detailButton.dataset.productId);
  }
});
document.querySelector("#chatForm").addEventListener("submit", event => { event.preventDefault(); sendChat(document.querySelector("#question").value); });
document.querySelector("#clearChat").addEventListener("click", () => {
  document.querySelector("#clearChatConfirmation").hidden = false;
});
document.querySelector("#cancelClearChat").addEventListener("click", () => {
  document.querySelector("#clearChatConfirmation").hidden = true;
});
document.querySelector("#confirmClearChat").addEventListener("click", () => { void startNewChat(); });
const chatQuestionInput = document.querySelector("#question");
chatQuestionInput.addEventListener("input", () => resizeChatInput(chatQuestionInput));
chatQuestionInput.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    document.querySelector("#chatForm").requestSubmit();
  }
});

// ── Nút upload ảnh trong chat ──────────────────────────────────────────────
const ALLOWED_IMG_TYPES = new Set(["image/jpeg", "image/jpg", "image/png", "image/webp"]);
const MAX_IMG_MB = 8;
let imagePreviewRequestId = 0;

function clearChatImage() {
  imagePreviewRequestId += 1;
  state.pendingImageFile = null;
  state.pendingImageLoading = false;
  state.pendingImageSending = false;
  state.pendingImageThumbnail = "";
  const preview = document.querySelector("#chatImagePreview");
  const previewImg = document.querySelector("#chatPreviewImg");
  const label = document.querySelector("#chatImageBtn");
  const fileInput = document.querySelector("#chatImageFile");
  if (preview) preview.hidden = true;
  if (previewImg) previewImg.src = "";
  if (label) label.classList.remove("has-image");
  if (fileInput) fileInput.value = "";
  const sendButton = document.querySelector("#sendButton");
  if (sendButton && !sendButton.hasAttribute("aria-busy")) sendButton.disabled = false;
  const qInput = document.querySelector("#question");
  if (qInput) qInput.placeholder = "Hỏi SmartMart AI hoặc tải ảnh...";
}

function createChatHistoryThumbnail(image) {
  const encode = (maxSide, quality) => {
    const scale = Math.min(1, maxSide / Math.max(image.naturalWidth, image.naturalHeight));
    const width = Math.max(1, Math.round(image.naturalWidth * scale));
    const height = Math.max(1, Math.round(image.naturalHeight * scale));
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const context = canvas.getContext("2d");
    if (!context) return "";
    context.drawImage(image, 0, 0, width, height);
    return canvas.toDataURL("image/jpeg", quality);
  };
  const thumbnail = encode(192, 0.55);
  if (thumbnail.length <= 24000) return thumbnail;
  const smallerThumbnail = encode(128, 0.45);
  return smallerThumbnail.length <= 24000 ? smallerThumbnail : "";
}

function handleChatImageSelect(file) {
  if (!file) return;
  const requestId = ++imagePreviewRequestId;
  const fileInput = document.querySelector("#chatImageFile");
  const showError = message => {
    if (requestId !== imagePreviewRequestId) return;
    state.pendingImageLoading = false;
    fileInput.value = "";
    appendMessage("assistant", message);
    if (!document.querySelector("#sendButton").hasAttribute("aria-busy")) {
      document.querySelector("#sendButton").disabled = false;
    }
  };
  state.pendingImageLoading = false;
  if (!document.querySelector("#sendButton").hasAttribute("aria-busy")) {
    document.querySelector("#sendButton").disabled = false;
  }
  if (!ALLOWED_IMG_TYPES.has(file.type.toLowerCase())) {
    fileInput.value = "";
    appendMessage("assistant", `❌ Định dạng '${file.type}' không được hỗ trợ. Vui lòng dùng JPG, PNG hoặc WebP.`);
    return;
  }
  if (file.size > MAX_IMG_MB * 1024 * 1024) {
    fileInput.value = "";
    appendMessage("assistant", `❌ Ảnh vượt quá ${MAX_IMG_MB}MB. Vui lòng chọn ảnh nhỏ hơn.`);
    return;
  }
  state.pendingImageLoading = true;
  document.querySelector("#sendButton").disabled = true;
  const reader = new FileReader();
  reader.onerror = () => showError("❌ Không thể đọc ảnh này. Vui lòng chọn lại tệp ảnh.");
  reader.onload = () => {
    if (requestId !== imagePreviewRequestId) return;
    if (typeof reader.result !== "string") {
      showError("❌ Không thể đọc ảnh này. Vui lòng chọn lại tệp ảnh.");
      return;
    }
    const image = new Image();
    image.onerror = () => showError("❌ Tệp không phải ảnh hợp lệ hoặc ảnh bị lỗi. Vui lòng chọn ảnh khác.");
    image.onload = () => {
      if (requestId !== imagePreviewRequestId) return;
      state.pendingImageFile = file;
      state.pendingImageLoading = false;
      state.pendingImageThumbnail = createChatHistoryThumbnail(image);
      document.querySelector("#chatPreviewImg").src = reader.result;
      document.querySelector("#chatImagePreview").hidden = false;
      document.querySelector("#chatImageBtn").classList.add("has-image");
      document.querySelector("#question").placeholder = "Thêm mô tả (tùy chọn) rồi nhấn gửi...";
      document.querySelector("#question").focus();
      if (!document.querySelector("#sendButton").hasAttribute("aria-busy")) {
        document.querySelector("#sendButton").disabled = false;
      }
    };
    image.src = reader.result;
  };
  reader.onabort = () => showError("❌ Không thể đọc ảnh này. Vui lòng chọn lại tệp ảnh.");
  reader.readAsDataURL(file);
}

document.querySelector("#chatImageFile").addEventListener("change", e => handleChatImageSelect(e.target.files[0]));
document.querySelector("#removeChatImage").addEventListener("click", e => { e.stopPropagation(); clearChatImage(); });

// ── Các event listeners cũ ────────────────────────────────────────────────
document.querySelector("#chatToggle").addEventListener("click", () => {
  openChat();
});
document.querySelector("#heroAskAi").addEventListener("click", openChat);
document.querySelector("#chatInvitation").addEventListener("click", () => {
  hideChatInvitation(true);
  openChat();
});
document.querySelector("#dismissChatInvitation").addEventListener("click", () => hideChatInvitation(true));
document.querySelector("#closeChat").addEventListener("click", closeChat);
document.querySelector("#minimizeChat").addEventListener("click", closeChat);
document.querySelectorAll("[data-question]").forEach(button => button.addEventListener("click", () => sendChat(button.dataset.question)));
document.querySelector("#closeDialog").addEventListener("click", () => closeDialogWithMotion(document.querySelector("#productDialog")));

updateCartDisplays();
initializeScrollReveal();
scheduleChatInvitation(2500);
window.addEventListener("pagehide", () => { void persistChatHistory(); });
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") void persistChatHistory();
});
boot();
