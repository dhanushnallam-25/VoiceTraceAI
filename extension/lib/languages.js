// Translation target languages. Codes are the ones verified against the Gnani docs and must
// match backend/protocol.py::TARGET_LANGUAGES (checked by tests/test_extension_static.py).

export const LANGUAGES = Object.freeze([
  { code: "en-IN", name: "English" },
  { code: "hi-IN", name: "Hindi" },
  { code: "kn-IN", name: "Kannada" },
  { code: "te-IN", name: "Telugu" },
  { code: "ta-IN", name: "Tamil" },
  { code: "ml-IN", name: "Malayalam" },
  { code: "mr-IN", name: "Marathi" },
  { code: "gu-IN", name: "Gujarati" },
  { code: "bn-IN", name: "Bengali" },
  { code: "pa-IN", name: "Punjabi" },
]);

export const DEFAULT_TARGET_LANGUAGE = "en-IN";

export const languageName = (code) => LANGUAGES.find((l) => l.code === code)?.name ?? code ?? "unknown";
