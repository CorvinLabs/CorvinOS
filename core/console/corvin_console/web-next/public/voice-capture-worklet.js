// Microphone -> PCM16 mono 16 kHz, posted in 100 ms chunks (voice call).
class VoiceCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.step = sampleRate / 16000;
    this.pos = 0;
    this.out = new Int16Array(1600);
    this.n = 0;
  }

  process(inputs) {
    const input = inputs[0] && inputs[0][0];
    if (!input) return true;
    // Average each source window: a cheap low-pass before decimating.
    while (this.pos < input.length) {
      const from = Math.floor(this.pos);
      const to = Math.min(input.length, Math.max(from + 1, Math.floor(this.pos + this.step)));
      let sum = 0;
      for (let i = from; i < to; i++) sum += input[i];
      const v = Math.max(-1, Math.min(1, sum / (to - from)));
      this.out[this.n++] = v * 32767;
      if (this.n === this.out.length) {
        this.port.postMessage(this.out.buffer.slice(0));
        this.n = 0;
      }
      this.pos += this.step;
    }
    this.pos -= input.length;
    return true;
  }
}

registerProcessor("voice-capture", VoiceCapture);
