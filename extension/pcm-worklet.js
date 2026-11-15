// AudioWorklet: runs on the audio thread. Converts the captured tab audio (whatever rate and
// channel count Chrome delivers) into 16 kHz mono Int16 frames of 512 samples and posts them to
// the offscreen document. All the maths lives in lib/pcm.js so it can be unit-tested in Node.

import { PcmEncoder } from "./lib/pcm.js";

class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.encoder = new PcmEncoder(sampleRate); // `sampleRate` is the AudioContext's rate
  }

  process(inputs) {
    const channels = inputs[0];
    if (channels && channels.length > 0 && channels[0].length > 0) {
      for (const frame of this.encoder.push(channels)) {
        this.port.postMessage(frame, [frame.pcm]); // transfer, do not copy
      }
    }
    return true; // keep running while the stream is connected
  }
}

registerProcessor("pcm-capture", PcmCaptureProcessor);
