/**
 * noise-suppressor — AudioWorkletProcessor for the studio microphone path.
 *
 * Release 1.0.0 "Microphone (audio input)" feature: lightweight web-based
 * real-time noise cancellation that runs ENTIRELY in the browser before the
 * audio is transmitted over WebRTC. Deck A / Deck B / Cart Wall audio never
 * passes through this processor.
 *
 * Engines:
 *  1. builtin-spectral — always available: 512-point STFT spectral gating
 *     (Hann window, 75% overlap, per-bin minimum-statistics noise floor +
 *     Wiener-style over-subtraction gain). Designed for keyboard clicks,
 *     fan hum and other stationary noise.
 *  2. rnnoise-wasm — optional. Drop an RNNoise WASM build into
 *     static/wasm/rnnoise.wasm (exporting rnnoise_process_frame /
 *     rnnoise_create / rnnoise_frame_size like
 *     https://github.com/xorem/rnnoise-wasm) and it is preferred
 *     automatically when the main thread posts its URL in the config message.
 *
 * Message protocol (main -> worklet):
 *   {type:'config', enabled:bool, bypass:bool, wasmUrl:string|null}
 * Message protocol (worklet -> main):
 *   {type:'engine', name:string}   — which engine is actually active
 */
class NoiseSuppressorProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.enabled = true;
    this.bypass = false;
    this.engineName = 'builtin-spectral';

    // ---- STFT geometry ----
    this.fftSize = 512;
    this.hopSize = 128;                       // == render quantum
    this.binCount = this.fftSize / 2 + 1;     // 257
    // sqrt-Hann for perfect reconstruction in OLA (analysis + synthesis)
    this.hann = new Float32Array(this.fftSize);
    for (let i = 0; i < this.fftSize; i++) {
      const w = 0.5 * (1 - Math.cos(2 * Math.PI * i / (this.fftSize - 1)));
      this.hann[i] = Math.sqrt(w);
    }

    this.inFifo = new Float32Array(this.fftSize * 2);
    this.inFifoLen = 0;
    this.outFifo = new Float32Array(this.fftSize * 4);
    // ABSOLUTE OLA pointers: a position p is fully summed once every frame
    // covering it has been processed (p < outAbsWrite). Reading before that
    // would emit partial sums — the classic broken-overlap bug.
    this.outAbsWrite = 0;
    this.outAbsRead = 0;

    // FFT work buffers (iterative radix-2)
    this.re = new Float32Array(this.fftSize);
    this.im = new Float32Array(this.fftSize);
    this.rev = new Uint32Array(this.fftSize);
    const bits = Math.log2(this.fftSize) | 0;
    for (let i = 0; i < this.fftSize; i++) {
      let x = i, r = 0;
      for (let b = 0; b < bits; b++) { r = (r << 1) | (x & 1); x >>= 1; }
      this.rev[i] = r;
    }
    const half = this.fftSize / 2;
    this.cosT = new Float32Array(half);
    this.sinT = new Float32Array(half);
    for (let i = 0; i < half; i++) {
      this.cosT[i] = Math.cos(2 * Math.PI * i / this.fftSize);
      this.sinT[i] = Math.sin(2 * Math.PI * i / this.fftSize);
    }

    // per-bin noise floor updated ONLY during silence-like frames (a frame
    // level VAD driven by the running median of frame energy). Speech frames
    // never lift the floor — this is what keeps voice intact while stationary
    // fans / keyboard clicks / room hum converge into the floor and are gated.
    this.noise = new Float32Array(this.binCount).fill(0.002);
    this.gainSm = new Float32Array(this.binCount).fill(1.0);
    this.snrPrior = new Float32Array(this.binCount).fill(1.0);
    this.floor = 0.10;      // -20 dB suppression floor (keeps speech natural)
    this.overSub = 2.0;     // Wiener over-subtraction (magnitude domain)
    this.eBuf = new Float32Array(560);        // ~1.5 s of frame energies
    this.eIdx = 0;
    this.eMedian = 0.0;
    this.eWarm = 0;

    // optional RNNoise WASM state
    this.rnnExports = null;

    this.port.onmessage = (ev) => {
      const msg = ev.data || {};
      if (msg.type === 'config') {
        this.enabled = !!msg.enabled;
        this.bypass = !!msg.bypass;
        if (msg.wasmUrl && !this.rnnExports) this._tryLoadRnnoise(msg.wasmUrl);
      }
    };
    this.port.postMessage({ type: 'engine', name: this.engineName });
  }

  async _tryLoadRnnoise(url) {
    try {
      const resp = await fetch(url);
      if (!resp.ok) return;
      const bytes = await resp.arrayBuffer();
      const mod = await WebAssembly.instantiate(bytes, {});
      const exp = mod.instance.exports;
      const process = exp.rnnoise_process_frame || exp.process_frame || exp.denoise_process;
      if (!process) return;                       // unknown binary -> stay builtin
      this.rnnProcess = process.bind(exp);
      this.rnnFrameSize = exp.rnnoise_frame_size ? exp.rnnoise_frame_size() : 480;
      const create = exp.rnnoise_create || exp.create;
      this.rnnState = create ? create() : null;
      this.rnnIn = new Float32Array(this.rnnFrameSize);
      this.engineName = 'rnnoise-wasm';
      this.port.postMessage({ type: 'engine', name: this.engineName });
    } catch (e) {
      // keep builtin-spectral
    }
  }

  _fft() {
    const n = this.fftSize, re = this.re, im = this.im, rev = this.rev;
    for (let i = 0; i < n; i++) {
      const j = rev[i];
      if (j > i) {
        let t = re[i]; re[i] = re[j]; re[j] = t;
        t = im[i]; im[i] = im[j]; im[j] = t;
      }
    }
    for (let size = 2; size <= n; size <<= 1) {
      const step = n / size, halfSize = size >> 1;
      for (let i = 0; i < n; i += size) {
        for (let j = 0; j < halfSize; j++) {
          const k = j * step;
          const wr = this.cosT[k], wi = -this.sinT[k];
          const a = i + j, b = a + halfSize;
          const xr = re[b] * wr - im[b] * wi;
          const xi = re[b] * wi + im[b] * wr;
          re[b] = re[a] - xr; im[b] = im[a] - xi;
          re[a] += xr; im[a] += xi;
        }
      }
    }
  }

  _ifft() {
    // IFFT via the conjugate/Swap trick
    const n = this.fftSize, re = this.re, im = this.im;
    for (let i = 0; i < n; i++) { const t = re[i]; re[i] = im[i]; im[i] = t; }
    this._fft();
    const inv = 1.0 / n;
    for (let i = 0; i < n; i++) { const t = re[i] * inv; re[i] = im[i] * inv; im[i] = t; }
  }

  _spectralFrame() {
    const n = this.fftSize, src = this.inFifo, start = this.inFifoLen - n;
    for (let i = 0; i < n; i++) {
      this.re[i] = src[start + i] * this.hann[i];
      this.im[i] = 0;
    }
    this._fft();
    const bins = this.binCount;
    const eps = 1e-9;
    // ---- frame level VAD: running median of frame energy ----
    let frameEnergy = 0;
    for (let i = 1; i < bins - 1; i++) {
      const i0 = i, i1 = n - i;
      const mr = (this.re[i0] + this.re[i1]) * 0.5;
      const mi = (this.im[i0] - this.im[i1]) * 0.5;
      frameEnergy += mr * mr + mi * mi;
    }
    this.eBuf[this.eIdx] = frameEnergy;
    this.eIdx = (this.eIdx + 1) % this.eBuf.length;
    this.eWarm = Math.min(this.eBuf.length, this.eWarm + 1);
    if (this.eWarm % 25 === 0 || this.eWarm === this.eBuf.length) {
      const slice = Array.prototype.slice.call(this.eBuf, 0, this.eWarm).sort((a, b) => a - b);
      this.eMedian = slice[Math.floor(this.eWarm * 0.5)] + 1e-12;
    }
    const silenceLike = frameEnergy < 1.6 * this.eMedian;
    const floorUpRate = silenceLike ? 0.15 : 0.001;   // speech never lifts the floor
    for (let b = 1; b < bins - 1; b++) {
      const i0 = b, i1 = n - b;
      const mr = (this.re[i0] + this.re[i1]) * 0.5;
      const mi = (this.im[i0] - this.im[i1]) * 0.5;
      const mag = Math.sqrt(mr * mr + mi * mi) + eps;
      // floor tracking: converge fast during silence-like frames, crawl
      // (never chase) while speech is active
      this.noise[b] += floorUpRate * (mag - this.noise[b]);
      const nz = this.noise[b] + 1e-9;
      // decision-directed prior SNR -> Wiener-style gain (magnitude domain)
      const snrPost = (mag * mag) / (nz * nz);
      const snrLoc = Math.max(snrPost - 1.0, 0.0);
      const alpha = 0.85;
      this.snrPrior[b] = alpha * this.gainSm[b] * this.gainSm[b] * this.snrPrior[b]
                       + (1 - alpha) * snrLoc;
      let g = 1.0 - this.overSub * (nz / mag);
      const gW = this.snrPrior[b] / (this.snrPrior[b] + this.overSub);
      g = Math.max(g, gW);                        // best of both estimators
      if (g < this.floor) g = this.floor;
      if (g > 1.0) g = 1.0;
      g = 0.45 * this.gainSm[b] + 0.55 * g;      // output gain smoothing
      this.gainSm[b] = g;
      this.re[i0] *= g; this.im[i0] *= g;
      this.re[i1] *= g; this.im[i1] *= g;
    }
    this._ifft();
    // synthesis window + overlap-add into the ring (absolute positions)
    const norm = this.hopSize / (this.fftSize / 2);   // OLA gain normalisation
    const len = this.outFifo.length, aw = this.outAbsWrite;
    for (let i = 0; i < n; i++) {
      this.outFifo[(aw + i) % len] += this.re[i] * this.hann[i] * norm;
    }
    // consume one hop of the input fifo
    const remain = this.inFifoLen - this.hopSize;
    src.copyWithin(0, this.inFifoLen - remain, this.inFifoLen);
    this.inFifoLen = remain;
    this.outAbsWrite = aw + this.hopSize;
  }

  process(inputs, outputs) {
    const output = outputs[0];
    const out = output[0];
    const n = out.length;
    const input = inputs[0];
    const inp = (input && input.length && input[0]) ? input[0] : null;

    if (this.bypass || !this.enabled) {
      // raw / unprocessed microphone passthrough (bypass switch)
      for (let i = 0; i < n; i++) out[i] = inp ? inp[i] : 0;
      return true;
    }

    if (this.rnnExports && this.rnnProcess) {
      // RNNoise WASM engine: frame-based processing through an I/O FIFO
      const fs = this.rnnFrameSize;
      if (!this.rnnInBuf) { this.rnnInBuf = new Float32Array(fs); this.rnnInLen = 0; }
      if (!this.rnnOutFifo) this.rnnOutFifo = [];
      for (let i = 0; i < n; i++) {
        this.rnnInBuf[this.rnnInLen++] = inp ? inp[i] : 0;
        if (this.rnnInLen === fs) {
          let res = null;
          try {
            const st = this.rnnState;
            const r = (st !== null && st !== undefined)
              ? this.rnnProcess(st, this.rnnInBuf) : this.rnnProcess(this.rnnInBuf);
            if (r && r.length === fs) res = r;
          } catch (e) { /* frame skipped -> passthrough */ }
          for (let j = 0; j < fs; j++) {
            this.rnnOutFifo.push(res ? res[j] : this.rnnInBuf[j]);
          }
          this.rnnInLen = 0;
        }
      }
      for (let i = 0; i < n; i++) {
        out[i] = this.rnnOutFifo.length ? this.rnnOutFifo.shift() : (inp ? inp[i] : 0);
      }
      return true;
    }

    // builtin spectral gating (STFT + OLA)
    for (let i = 0; i < n; i++) {
      this.inFifo[this.inFifoLen++] = inp ? inp[i] : 0;
    }
    while (this.inFifoLen >= this.fftSize) {
      this._spectralFrame();
    }
    const len = this.outFifo.length;
    // advance the read pointer only across fully-summed OLA positions; the
    // priming window (first fftSize/hop quanta) emits digital silence
    const readable = Math.min(this.outAbsWrite, this.outAbsRead + n);
    for (let i = 0; i < n; i++) {
      const pos = this.outAbsRead + i;
      if (pos < readable) {
        const idx = pos % len;
        out[i] = this.outFifo[idx];
        this.outFifo[idx] = 0;                   // OLA buffer clears as consumed
      } else {
        out[i] = 0;                              // STFT priming latency
      }
    }
    this.outAbsRead = readable;
    return true;
  }
}

registerProcessor('noise-suppressor', NoiseSuppressorProcessor);
