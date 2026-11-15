// Playback of translated speech. The backend sends each utterance as a burst of PCM chunks,
// much faster than real time; this schedules them on the AudioContext clock so they play
// back-to-back, one utterance after another, never overlapping.
//
// Pure logic: the AudioContext (and timers) are injected, so the same code runs in the
// offscreen document and against a fake context in the Node unit tests.
//
// Use an AudioContext whose sampleRate equals the speech sample rate (24,000 Hz). Then every
// chunk is played sample-for-sample; with a mismatched context the browser would resample each
// chunk separately and the joins could click.

/** Signed 16-bit little-endian PCM bytes → Float32 samples in [-1, 1). Odd trailing byte is ignored. */
export function int16LeToFloat32(buffer) {
  const view = new DataView(buffer instanceof ArrayBuffer ? buffer : buffer.buffer, buffer.byteOffset ?? 0, buffer.byteLength);
  const out = new Float32Array(Math.floor(view.byteLength / 2));
  for (let i = 0; i < out.length; i++) out[i] = view.getInt16(i * 2, true) / 32768;
  return out;
}

const DEFAULTS = Object.freeze({
  leadS: 0.06, //          start this far ahead of "now" so the first chunk is never late
  utteranceGapS: 0.25, //  pause between two utterances, like a speaker taking a breath
  idleHoldMs: 400, //      stay "playing" this long after the queue empties (bridges short waits)
});

/**
 * Events (optional callbacks):
 *   onPlayingChange(playing)   true when speech starts, false once the queue has drained
 *   onUtteranceStart(messageId, startTime)   when an utterance's first chunk is scheduled
 */
export class SpeechPlayer {
  constructor({ context, timers, onPlayingChange, onUtteranceStart, ...options }) {
    this.context = context;
    this.timers = timers ?? { setTimeout: (f, ms) => setTimeout(f, ms), clearTimeout: (id) => clearTimeout(id) };
    this.onPlayingChange = onPlayingChange;
    this.onUtteranceStart = onUtteranceStart;
    this.options = { ...DEFAULTS, ...options };

    this.output = context.createGain();
    this.output.connect(context.destination);
    this.volume = 1;
    this.muted = false;

    this.nextStartTime = 0; //   context time at which the next chunk must begin
    this.sources = new Set(); // scheduled or playing AudioBufferSourceNodes
    this.current = null; //      { messageId, sampleRate, started } for the utterance being received
    this.playing = false;
    this._idleTimer = null;
    this.chunksScheduled = 0;
    this.underruns = 0;
  }

  /** Seconds of speech scheduled but not yet played. */
  get queuedSeconds() {
    return Math.max(0, this.nextStartTime - this.context.currentTime);
  }

  setVolume(volume) {
    this.volume = Math.max(0, Math.min(1, Number(volume) || 0));
    this._applyGain();
  }

  setMuted(muted) {
    this.muted = Boolean(muted);
    this._applyGain();
  }

  _applyGain() {
    const value = this.muted ? 0 : this.volume;
    if (this.output.gain.setTargetAtTime) this.output.gain.setTargetAtTime(value, this.context.currentTime, 0.02);
    else this.output.gain.value = value;
  }

  /** `audio_start`: a new utterance follows. */
  begin(messageId, sampleRate) {
    this.current = { messageId, sampleRate, started: false };
  }

  /** One chunk of the current utterance (ArrayBuffer of Int16 LE PCM). Returns its start time, or null if ignored. */
  enqueue(messageId, pcm) {
    const utterance = this.current;
    if (!utterance || utterance.messageId !== messageId) return null; // stray chunk (e.g. after a flush)
    const samples = int16LeToFloat32(pcm);
    if (samples.length === 0) return null;

    const now = this.context.currentTime;
    const earliest = now + this.options.leadS;
    if (!utterance.started) {
      // Queue it behind whatever is already scheduled, with a short pause between utterances.
      const afterPrevious = this.nextStartTime > now ? this.nextStartTime + this.options.utteranceGapS : 0;
      this.nextStartTime = Math.max(afterPrevious, earliest);
      utterance.started = true;
      this.onUtteranceStart?.(messageId, this.nextStartTime);
    } else if (this.nextStartTime < earliest) {
      // The network fell behind playback mid-utterance: resume as soon as possible.
      this.nextStartTime = earliest;
      this.underruns++;
    }

    const buffer = this.context.createBuffer(1, samples.length, utterance.sampleRate);
    buffer.getChannelData(0).set(samples);
    const source = this.context.createBufferSource();
    source.buffer = buffer;
    source.connect(this.output);
    source.messageId = messageId;
    source.onended = () => this._onSourceEnded(source);
    const startTime = this.nextStartTime;
    source.start(startTime);
    this.sources.add(source);
    // Advance by the exact sample count so consecutive chunks join without a gap or overlap.
    this.nextStartTime = startTime + samples.length / utterance.sampleRate;
    this.chunksScheduled++;
    this._setPlaying(true);
    return startTime;
  }

  /** `audio_end`. If synthesis failed part-way, drop what is left of that utterance. */
  end(messageId, aborted = false) {
    if (this.current?.messageId === messageId) this.current = null;
    if (aborted) this._stopSources((source) => source.messageId === messageId);
  }

  /** Stop everything immediately (user pressed Stop, or capture ended). */
  flush() {
    this.current = null;
    this._stopSources(() => true);
    this.nextStartTime = 0;
    if (this._idleTimer != null) this.timers.clearTimeout(this._idleTimer);
    this._idleTimer = null;
    this._setPlaying(false);
  }

  _stopSources(predicate) {
    for (const source of [...this.sources]) {
      if (!predicate(source)) continue;
      source.onended = null;
      this.sources.delete(source);
      try {
        source.stop();
      } catch {
        /* already finished */
      }
    }
    if (this.sources.size === 0) {
      this.nextStartTime = Math.min(this.nextStartTime, this.context.currentTime);
      this._scheduleIdle();
    }
  }

  _onSourceEnded(source) {
    this.sources.delete(source);
    if (this.sources.size === 0) this._scheduleIdle();
  }

  _scheduleIdle() {
    if (!this.playing || this._idleTimer != null) return;
    this._idleTimer = this.timers.setTimeout(() => {
      this._idleTimer = null;
      if (this.sources.size === 0) this._setPlaying(false);
    }, this.options.idleHoldMs);
  }

  _setPlaying(playing) {
    if (playing && this._idleTimer != null) {
      this.timers.clearTimeout(this._idleTimer);
      this._idleTimer = null;
    }
    if (this.playing === playing) return;
    this.playing = playing;
    this.onPlayingChange?.(playing);
  }
}
