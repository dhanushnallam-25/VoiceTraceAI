// Decides what the on-page subtitle overlay should show, from the stream of server messages.
// Pure logic (unit-tested in Node); the content script only renders the view it is given.
//
// Per utterance the backend sends `transcript_final` first and `translation` a little later,
// and the original of the *next* utterance can arrive before the translation of the previous
// one. The overlay always shows one utterance: the one the latest event was about, with its
// original text and (once known) its translation.

const MAX_REMEMBERED = 20;

export const EMPTY_VIEW = Object.freeze({
  messageId: null,
  original: "",
  originalLang: "",
  translation: "",
  targetLang: "",
  pending: false, //   original shown, translation not here yet
  isMock: false,
  passthrough: false, // already in the listener's language; nothing was translated or spoken
  warnings: [],
  speech: "idle", //   "idle" | "speech": someone is talking right now
  notice: "", //       connection / pipeline problem worth showing on the page
});

export class SubtitleTracker {
  constructor() {
    this.utterances = new Map(); // message_id → { original, originalLang }
    this.view = { ...EMPTY_VIEW };
  }

  /**
   * Feed one server message. Returns { view, changed, historyEntry }:
   *   changed       the overlay needs redrawing
   *   historyEntry  a completed original+translation pair to append to the history, or null
   */
  handle(message) {
    switch (message?.type) {
      case "speech_state": {
        const speech = message.state === "speech" ? "speech" : "idle";
        if (speech === this.view.speech) return this._result(false);
        this.view = { ...this.view, speech };
        return this._result(true);
      }
      case "transcript_final": {
        this._remember(message.message_id, { original: message.text, originalLang: message.detected_lang || "" });
        this.view = {
          ...EMPTY_VIEW,
          speech: this.view.speech,
          notice: this.view.notice,
          messageId: message.message_id,
          original: message.text,
          originalLang: message.detected_lang || "",
          pending: true,
        };
        return this._result(true);
      }
      case "translation": {
        const known = this.utterances.get(message.message_id) || { original: "", originalLang: message.source_lang || "" };
        this.view = {
          ...EMPTY_VIEW,
          speech: this.view.speech,
          notice: this.view.notice,
          messageId: message.message_id,
          original: known.original,
          originalLang: known.originalLang || message.source_lang || "",
          translation: message.text,
          targetLang: message.target_lang || "",
          pending: false,
          isMock: message.is_mock === true,
          passthrough: message.passthrough === true,
          warnings: Array.isArray(message.warnings) ? message.warnings : [],
        };
        const historyEntry = {
          messageId: message.message_id,
          original: known.original,
          originalLang: this.view.originalLang,
          translation: message.text,
          targetLang: this.view.targetLang,
          isMock: this.view.isMock,
          passthrough: this.view.passthrough,
        };
        return this._result(true, historyEntry);
      }
      case "error": {
        // An utterance that failed to translate: stop showing it as "pending" for ever.
        if (message.message_id && message.message_id === this.view.messageId && this.view.pending) {
          this.view = { ...this.view, pending: false };
          return this._result(true);
        }
        return this._result(false);
      }
      default:
        return this._result(false);
    }
  }

  /** Connection-level text for the overlay ("Reconnecting…"); empty string clears it. */
  setNotice(notice) {
    const text = notice || "";
    if (text === this.view.notice) return this._result(false);
    this.view = { ...this.view, notice: text };
    return this._result(true);
  }

  _remember(messageId, entry) {
    this.utterances.set(messageId, entry);
    while (this.utterances.size > MAX_REMEMBERED) this.utterances.delete(this.utterances.keys().next().value);
  }

  _result(changed, historyEntry = null) {
    return { view: this.view, changed, historyEntry };
  }
}

/** How long a subtitle stays on screen after the last update: longer text gets longer. */
export function displayDurationMs(view) {
  const characters = (view.translation || view.original || "").length;
  return Math.max(4000, Math.min(12000, 2500 + characters * 60));
}
