(() => {
  "use strict";

  const handler = window.webkit
    && window.webkit.messageHandlers
    && window.webkit.messageHandlers.sdvr;
  if (!handler) {
    window.sdvrBridge = null;
    return;
  }

  document.documentElement.classList.add("native-app");

  const pending = new Map();
  let serial = 0;

  window.sdvrBridge = {
    available: true,
    pickFolder(purpose, defaultPath) {
      return new Promise((resolve, reject) => {
        const id = `pick-${Date.now()}-${++serial}`;
        pending.set(id, { resolve, reject });
        handler.postMessage({
          action: "pickFolder",
          id,
          purpose: purpose || "image",
          defaultPath: defaultPath || "",
        });
      });
    },
    _resolve(message) {
      if (!message || !message.id) return;
      const entry = pending.get(message.id);
      if (!entry) return;
      pending.delete(message.id);
      if (message.cancelled) {
        entry.reject(new Error("폴더 선택이 취소되었습니다."));
      } else if (message.error) {
        entry.reject(new Error(message.error));
      } else {
        entry.resolve(message.path || "");
      }
    },
    openFolder(path) {
      handler.postMessage({ action: "openFolder", path: path || "" });
    },
    notify(title, body) {
      handler.postMessage({
        action: "notify",
        title: title || "SD Video Rescue",
        body: body || "",
      });
    },
    setProgress(value) {
      handler.postMessage({
        action: "progress",
        value: value === null || value === undefined ? null : Number(value),
      });
    },
  };
})();
