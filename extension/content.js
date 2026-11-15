// Subtitle overlay, injected into the captured tab by the service worker when translation starts
// (chrome.scripting.executeScript), so it is a classic script and cannot import the lib/ modules.
// It only renders: what to show is decided in lib/subtitles.js and sent here as a "view".
//
// Everything lives in a shadow root so the page's CSS (Google Meet's in particular) cannot
// affect the overlay and the overlay's CSS cannot affect the page. Text is always set with
// textContent — subtitles are words spoken by other people and must never be parsed as HTML.

(() => {
  // Message names: must match MSG.OVERLAY_UPDATE / MSG.OVERLAY_REMOVE in lib/settings.js.
  const OVERLAY_UPDATE = "vt:overlay:update";
  const OVERLAY_REMOVE = "vt:overlay:remove";
  const HOST_ID = "voicetrace-ai-overlay";

  // Injected again (new Start, or the service worker re-adding it): keep the existing instance.
  if (window.__voiceTraceOverlay) return;

  const LANGUAGE_NAMES = {
    "en-IN": "English", "hi-IN": "Hindi", "kn-IN": "Kannada", "te-IN": "Telugu", "ta-IN": "Tamil",
    "ml-IN": "Malayalam", "mr-IN": "Marathi", "gu-IN": "Gujarati", "bn-IN": "Bengali", "pa-IN": "Punjabi",
  };

  const CSS = `
    :host { all: initial; }
    .wrap {
      position: fixed; left: 50%; bottom: 96px; transform: translateX(-50%);
      z-index: 2147483647; max-width: min(760px, calc(100vw - 32px));
      font: 15px/1.4 system-ui, "Segoe UI", Roboto, "Noto Sans", sans-serif;
      color: #e8eaf6; pointer-events: none;
    }
    .pill {
      pointer-events: auto; cursor: grab; user-select: none; position: relative;
      padding: 10px 34px 11px 14px; border-radius: 14px;
      background: rgba(13, 16, 32, 0.90); border: 1px solid rgba(139, 92, 246, 0.45);
      box-shadow: 0 8px 28px rgba(0, 0, 0, 0.45); backdrop-filter: blur(6px);
      transition: opacity 0.45s ease; opacity: 1;
    }
    .pill.dragging { cursor: grabbing; transition: none; }
    .pill.faded { opacity: 0; pointer-events: none; }
    .pill.idle { padding: 5px 30px 5px 10px; border-radius: 999px; opacity: 0.6; }
    .pill.idle:hover { opacity: 1; }
    .meta { display: flex; align-items: center; gap: 6px; font-size: 11.5px; color: #9aa3c7; }
    .dot { width: 7px; height: 7px; border-radius: 50%; background: #4f8cff; flex: none; }
    .dot.speech { background: #34d399; box-shadow: 0 0 0 3px rgba(52, 211, 153, 0.25); }
    .dot.problem { background: #fbbf24; }
    .tag { padding: 0 6px; border-radius: 6px; border: 1px solid #2a3056; background: #1e2340; color: #b9a3ff; font-size: 10.5px; }
    .tag.mock { color: #fbbf24; border-color: rgba(251, 191, 36, 0.6); font-weight: 700; }
    .original { margin-top: 3px; font-size: 12.5px; color: #aab2d5; overflow-wrap: anywhere; }
    .translation { margin-top: 2px; font-size: 18px; font-weight: 600; color: #ffffff; overflow-wrap: anywhere; }
    .translation.pending { color: #9aa3c7; font-weight: 500; font-size: 14px; }
    .close {
      position: absolute; top: 4px; right: 6px; width: 22px; height: 22px; border: 0; border-radius: 50%;
      background: transparent; color: #9aa3c7; font: 16px/1 system-ui, sans-serif; cursor: pointer;
    }
    .close:hover { background: rgba(255, 255, 255, 0.12); color: #fff; }
    [hidden] { display: none !important; }
  `;

  const host = document.createElement("div");
  host.id = HOST_ID;
  const root = host.attachShadow({ mode: "closed" });
  const style = document.createElement("style");
  style.textContent = CSS;

  const el = (tag, className) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    return node;
  };
  const wrap = el("div", "wrap");
  const pill = el("div", "pill idle");
  pill.setAttribute("role", "status");
  pill.setAttribute("aria-live", "polite");
  const meta = el("div", "meta");
  const dot = el("span", "dot");
  const label = el("span");
  const langTag = el("span", "tag");
  const mockTag = el("span", "tag mock");
  mockTag.textContent = "MOCK";
  const original = el("div", "original");
  const translation = el("div", "translation");
  const close = el("button", "close");
  close.type = "button";
  close.textContent = "×";
  close.title = "Hide subtitles on this page (translation keeps running)";
  close.setAttribute("aria-label", close.title);
  meta.append(dot, label, langTag, mockTag);
  pill.append(meta, original, translation, close);
  wrap.append(pill);
  root.append(style, wrap);

  let view = null; //        latest subtitle view, or null
  let status = "connecting";
  let mock = false;
  let dismissed = false; //  the user closed the overlay for this session
  let fadeTimer = null;
  let idleTimer = null;

  function displayDurationMs() {
    const characters = ((view && (view.translation || view.original)) || "").length;
    return Math.max(4000, Math.min(12000, 2500 + characters * 60));
  }

  function hasSubtitle() {
    return Boolean(view && (view.original || view.translation));
  }

  function render({ fresh = false } = {}) {
    host.hidden = dismissed;
    if (dismissed) return;
    const problem = status === "error" ? "Translation stopped" : status === "connecting" ? "Connecting…" : (view && view.notice) || "";
    const showSubtitle = hasSubtitle() && !pill.dataset.expired;

    pill.classList.toggle("idle", !showSubtitle);
    dot.className = "dot" + (problem ? " problem" : view && view.speech === "speech" ? " speech" : "");
    label.textContent = problem || (showSubtitle ? "VoiceTrace AI" : view && view.speech === "speech" ? "Listening…" : "VoiceTrace AI translating");
    mockTag.hidden = !(mock || (view && view.isMock));

    original.hidden = translation.hidden = langTag.hidden = !showSubtitle;
    if (showSubtitle) {
      langTag.hidden = !view.originalLang;
      langTag.textContent = LANGUAGE_NAMES[view.originalLang] || view.originalLang;
      // Same language: the "translation" is the original, so show the text once.
      original.hidden = !view.original || view.passthrough;
      original.textContent = view.original;
      translation.classList.toggle("pending", Boolean(view.pending));
      translation.textContent = view.pending ? "Translating…" : view.translation;
    }

    if (fresh) {
      pill.classList.remove("faded");
      clearTimeout(fadeTimer);
      clearTimeout(idleTimer);
      if (showSubtitle) {
        // After a few seconds without anything new, fade the subtitle out and fall back to the
        // small "translating" chip, which stays so it is always clear that capture is active.
        fadeTimer = setTimeout(() => {
          pill.classList.add("faded");
          idleTimer = setTimeout(() => {
            pill.dataset.expired = "1";
            pill.classList.remove("faded");
            render();
          }, 500);
        }, displayDurationMs());
      }
    }
  }

  function showFresh() {
    delete pill.dataset.expired;
    render({ fresh: true });
  }

  close.addEventListener("click", (event) => {
    event.stopPropagation();
    dismissed = true;
    render();
  });

  // Drag anywhere on the pill to move it; the position lasts until the page is reloaded.
  let drag = null;
  pill.addEventListener("pointerdown", (event) => {
    if (event.target === close || event.button !== 0) return;
    const box = wrap.getBoundingClientRect();
    drag = { dx: event.clientX - box.left, dy: event.clientY - box.top };
    pill.setPointerCapture(event.pointerId);
    pill.classList.add("dragging");
  });
  pill.addEventListener("pointermove", (event) => {
    if (!drag) return;
    const box = wrap.getBoundingClientRect();
    const left = Math.max(4, Math.min(window.innerWidth - box.width - 4, event.clientX - drag.dx));
    const top = Math.max(4, Math.min(window.innerHeight - box.height - 4, event.clientY - drag.dy));
    wrap.style.left = `${left}px`;
    wrap.style.top = `${top}px`;
    wrap.style.bottom = "auto";
    wrap.style.transform = "none";
  });
  const endDrag = (event) => {
    if (!drag) return;
    drag = null;
    pill.classList.remove("dragging");
    try {
      pill.releasePointerCapture(event.pointerId);
    } catch {
      /* capture already released */
    }
  };
  pill.addEventListener("pointerup", endDrag);
  pill.addEventListener("pointercancel", endDrag);

  function mount() {
    if (!host.isConnected) (document.body || document.documentElement).append(host);
  }

  function remove() {
    clearTimeout(fadeTimer);
    clearTimeout(idleTimer);
    chrome.runtime.onMessage.removeListener(onMessage);
    host.remove();
    delete window.__voiceTraceOverlay;
  }

  function onMessage(message) {
    if (!message || typeof message.type !== "string") return;
    if (message.type === OVERLAY_REMOVE) {
      remove();
      return;
    }
    if (message.type !== OVERLAY_UPDATE) return;
    mount();
    if (typeof message.status === "string") status = message.status;
    if (typeof message.mock === "boolean") mock = message.mock;
    if (message.reset) {
      // A new translation session on this tab: show the overlay again even if it was closed.
      dismissed = false;
      view = null;
      showFresh();
      return;
    }
    if (message.view) {
      const previous = view;
      view = message.view;
      const textChanged = !previous || previous.messageId !== view.messageId ||
        previous.translation !== view.translation || previous.pending !== view.pending;
      if (textChanged) showFresh();
      else render();
      return;
    }
    render();
  }

  chrome.runtime.onMessage.addListener(onMessage);
  window.__voiceTraceOverlay = { remove };
  mount();
  render();
})();
