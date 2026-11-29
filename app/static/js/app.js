/* AutoVid Publisher client helpers (CSRF, API wrapper, upload progress, formatting) */

(function () {
  function getCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
  }

  function showToast(message, kind = "info") {
    const container = document.getElementById("toast-container");
    if (!container) return;
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 4500);
  }

  async function apiFetch(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = new Headers(options.headers || {});
    if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
      headers.set("X-CSRF-Token", getCsrfToken());
    }
    if (options.body && !(options.body instanceof FormData) && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }

    const resp = await fetch(url, {
      ...options,
      method,
      headers,
      credentials: "same-origin",
    });

    let data = null;
    const contentType = resp.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      data = await resp.json();
    } else {
      data = await resp.text();
    }

    if (!resp.ok) {
      const msg =
        (data && typeof data === "object" && (data.detail || data.message)) ||
        `Request failed (${resp.status})`;
      throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
    return data;
  }

  function uploadWithProgress(url, formData, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", url, true);
      xhr.withCredentials = true;
      xhr.setRequestHeader("X-CSRF-Token", getCsrfToken());

      xhr.upload.addEventListener("progress", (evt) => {
        if (evt.lengthComputable && typeof onProgress === "function") {
          onProgress(evt.loaded, evt.total);
        }
      });

      xhr.addEventListener("load", () => {
        let parsed = null;
        try {
          parsed = JSON.parse(xhr.responseText);
        } catch (_err) {
          parsed = null;
        }
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(parsed);
        } else {
          const msg = (parsed && parsed.detail) || `Upload failed (HTTP ${xhr.status})`;
          reject(new Error(msg));
        }
      });

      xhr.addEventListener("error", () => {
        reject(new Error("Network error while uploading file."));
      });

      xhr.send(formData);
    });
  }

  function formatLocalTimestamps() {
    document.querySelectorAll("[data-iso-time]").forEach((el) => {
      const iso = el.getAttribute("data-iso-time");
      if (!iso) return;
      const dt = new Date(iso);
      if (Number.isNaN(dt.getTime())) return;
      el.textContent = new Intl.DateTimeFormat(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(dt);
      el.title = `UTC: ${dt.toISOString()}`;
    });
  }

  function toLocalInputValue(isoString) {
    const dt = isoString ? new Date(isoString) : new Date(Date.now() + 10 * 60 * 1000);
    if (Number.isNaN(dt.getTime())) return "";
    const pad = (n) => String(n).padStart(2, "0");
    return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
  }

  function localInputToUtcIso(localValue) {
    if (!localValue) return "";
    const dt = new Date(localValue);
    if (Number.isNaN(dt.getTime())) return "";
    return dt.toISOString();
  }

  async function handleLogout() {
    try {
      await apiFetch("/api/auth/logout", { method: "POST" });
      window.location.href = "/login";
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    formatLocalTimestamps();
    const logoutBtn = document.getElementById("logout-btn");
    if (logoutBtn) {
      logoutBtn.addEventListener("click", handleLogout);
    }
  });

  window.AutoVid = {
    apiFetch,
    uploadWithProgress,
    showToast,
    toLocalInputValue,
    localInputToUtcIso,
    formatLocalTimestamps,
  };
})();
