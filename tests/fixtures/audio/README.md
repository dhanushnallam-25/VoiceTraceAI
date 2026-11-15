# Test audio

Short speech clips used by `scripts/prisma_smoke.py` and `pytest -m live`.

- Only synthetic or explicitly consented/openly licensed clips. No real call recordings.
- Put personal recordings in `local/` (git-ignored).
- Any format libsndfile reads (WAV, FLAC, OGG, MP3); the loader converts to 16 kHz mono Int16.
- Name clips `<lang-code>_<anything>.<ext>` (e.g. `kn-IN_greeting.wav`) and, optionally, add a
  UTF-8 `<same name>.txt` with the exact spoken words to get WER/CER accuracy numbers.
