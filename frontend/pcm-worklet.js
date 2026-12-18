const PCM_RATE = 16000;
const CHUNK_SAMPLES = 640; // 40 ms
const MAX_CAPTURE_IN_FLIGHT = 4;
const MAX_JITTER_SECONDS = 0.32;
const PREBUFFER_SECONDS = 0.04;

class TeleMedPcm extends AudioWorkletProcessor {
  constructor() {
    super();
    this.captureEnabled = false;
    this.captureEpoch = 0;
    this.capturePending = 0;
    this.resetCapture();

    this.playback = new Float32Array(Math.ceil(sampleRate * MAX_JITTER_SECONDS));
    this.playHead = 0;
    this.playSize = 0;
    this.playPosition = 0;
    this.playPrevious = 0;
    this.playing = false;
    this.prebuffer = Math.ceil(sampleRate * PREBUFFER_SECONDS);
    this.elapsed = 0;
    this.rendered = 0;
    this.nonSilent = 0;

    this.port.onmessage = ({ data }) => {
      if (data.type === "capture") {
        this.captureEnabled = data.enabled;
        this.captureEpoch = data.epoch;
        this.resetCapture();
      } else if (data.type === "capture-ack") {
        this.capturePending = Math.max(0, this.capturePending - 1);
      } else if (data.type === "play") {
        this.queuePlayback(new DataView(data.pcm));
        this.port.postMessage({ type: "play-ack" });
      }
    };
  }

  resetCapture() {
    this.capturePrevious = 0;
    this.capturePosition = 0;
    this.captureFirst = true;
    this.captureCount = 0;
    this.captureBytes = new ArrayBuffer(CHUNK_SAMPLES * 2);
    this.captureView = new DataView(this.captureBytes);
  }

  capture(input) {
    for (const sample of input) {
      if (this.captureFirst) {
        this.captureFirst = false;
        this.capturePrevious = sample;
        this.capturePosition = 0;
      }
      while (this.capturePosition <= 0) {
        const mixed = sample + (sample - this.capturePrevious) * this.capturePosition;
        const scaled = Math.max(-1, Math.min(1, mixed));
        this.captureView.setInt16(
          this.captureCount * 2, Math.round(scaled * (scaled < 0 ? 32768 : 32767)), true,
        );
        this.captureCount += 1;
        if (this.captureCount === CHUNK_SAMPLES) {
          this.captureCount = 0;
          if (this.capturePending < MAX_CAPTURE_IN_FLIGHT) {
            const pcm = this.captureBytes;
            this.port.postMessage({ type: "pcm", epoch: this.captureEpoch, pcm }, [pcm]);
            this.capturePending += 1;
            this.captureBytes = new ArrayBuffer(CHUNK_SAMPLES * 2);
            this.captureView = new DataView(this.captureBytes);
          }
        }
        this.capturePosition += sampleRate / PCM_RATE;
      }
      this.capturePosition -= 1;
      this.capturePrevious = sample;
    }
  }

  queuePlayback(bytes) {
    const samples = bytes.byteLength / 2;
    let position = this.playPosition;
    // Keep interpolation continuous when a sample falls between two frames.
    while (position <= samples - 1) {
      const first = Math.floor(position);
      const a = first < 0 ? this.playPrevious : bytes.getInt16(first * 2, true) / 32768;
      const b = first + 1 < samples ? bytes.getInt16((first + 1) * 2, true) / 32768 : a;
      if (this.playSize === this.playback.length) {
        this.playHead = (this.playHead + 1) % this.playback.length;
        this.playSize -= 1;
      }
      this.playback[(this.playHead + this.playSize) % this.playback.length] = a + (b - a) * (position - first);
      this.playSize += 1;
      position += PCM_RATE / sampleRate;
    }
    this.playPrevious = bytes.getInt16(bytes.byteLength - 2, true) / 32768;
    this.playPosition = position - samples;
  }

  process(inputs, outputs) {
    const input = inputs[0][0];
    const output = outputs[0][0];
    if (this.captureEnabled && input) this.capture(input);

    if (this.playSize >= this.prebuffer) this.playing = true;
    if (this.playing) {
      const count = Math.min(this.playSize, output.length);
      for (let i = 0; i < count; i += 1) {
        const sample = this.playback[this.playHead];
        output[i] = sample;
        this.playHead = (this.playHead + 1) % this.playback.length;
        if (Math.abs(sample) > 0.0001) this.nonSilent += 1;
      }
      this.rendered += count;
      this.playSize -= count;
      if (this.playSize === 0) this.playing = false;
    }

    this.elapsed += output.length;
    if (this.elapsed >= sampleRate / 10) {
      if (this.rendered > 0) {
        this.port.postMessage({
          type: "rendered",
          samples: this.rendered,
          nonSilent: this.nonSilent,
        });
        this.rendered = 0;
        this.nonSilent = 0;
      }
      this.elapsed = 0;
    }
    return true;
  }
}

registerProcessor("telemed-pcm", TeleMedPcm);
