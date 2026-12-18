const WIDTH = 640;
const HEIGHT = 480;
const MAX_JPEG_BYTES = 256 * 1024;
const MAX_AUDIO_BUFFER = 6400;
const MAX_PLAYBACK_IN_FLIGHT = 6;
const MAX_PCM_BYTES = 3200;

const socketErrors = {
  role_busy: "Эта роль уже подключена. Закройте второй звонок с этим приглашением.",
  invalid_token: "Приглашение недействительно или истекло.",
  room_closed: "Комната закрыта.",
  bad_frame: "Служба отклонила формат медиа.",
  internal_error: "Служба передачи медиа временно недоступна.",
};

class MediaSocketError extends Error {
  constructor(code) {
    super(socketErrors[code] || "Связь прервалась. Можно подключиться снова.");
    this.code = code;
  }
}

export class CallMedia {
  constructor(room, view, stats) {
    this.room = room;
    this.view = view;
    this.stats = stats;
    this.sockets = {};
    this.context = null;
    this.stream = null;
    this.worklet = null;
    this.disposed = false;
    this.playPending = 0;
    this.captureEpoch = 0;
    this.cameraEpoch = 0;
    this.micEnabled = false;
    this.cameraEnabled = false;
    this.pendingFrame = null;
    this.frameInfo = undefined;
    this.decoding = false;
    this.encoding = false;
    this.captureCanvas = document.createElement("canvas");
    this.captureCanvas.width = WIDTH;
    this.captureCanvas.height = HEIGHT;
  }

  async start() {
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia || !window.AudioContext) {
      throw new Error("Для камеры и микрофона откройте приложение через localhost или доверенный HTTPS.");
    }
    const context = new AudioContext({ latencyHint: "interactive" });
    this.context = context;
    const resume = context.resume();
    const media = navigator.mediaDevices.getUserMedia({
      audio: { channelCount: { ideal: 1 }, echoCancellation: true, noiseSuppression: true },
      video: { width: { ideal: WIDTH }, height: { ideal: HEIGHT }, frameRate: { ideal: 12, max: 30 } },
    }).then((stream) => {
      if (this.disposed) {
        stream.getTracks().forEach((track) => track.stop());
        throw new DOMException("Call ended", "AbortError");
      }
      this.stream = stream;
      return stream;
    });

    await Promise.all([resume, media, context.audioWorklet.addModule("/pcm-worklet.js")]);
    if (this.disposed) return;
    this.view.localVideo.srcObject = this.stream;
    this.view.localVideo.play().catch(() => {});
    this.setupSound();
    await Promise.all([this.openSocket("audio"), this.openSocket("video")]);
    if (this.disposed) return;
    this.setMic(true);
    this.setCamera(true);
    this.videoTimer = setInterval(() => this.captureFrame(), 180);
  }

  openSocket(kind) {
    const url = new URL("/ws/" + kind, location.origin);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(url);
    socket.binaryType = "arraybuffer";
    this.sockets[kind] = socket;

    return new Promise((resolve, reject) => {
      let ready = false;
      const timer = setTimeout(() => {
        reject(new MediaSocketError("timeout"));
        socket.close();
      }, 4500);

      function fail(error) {
        clearTimeout(timer);
        reject(error);
      }

      socket.addEventListener("open", () => {
        if (!this.disposed) socket.send(JSON.stringify({ type: "auth", token: this.room.token }));
      });
      socket.addEventListener("message", ({ data }) => {
        if (this.disposed) return;
        if (typeof data === "string") {
          let event;
          try {
            event = JSON.parse(data);
          } catch {
            return;
          }
          if (event.type === "ready" && event.room_id === this.room.id && event.role === this.room.role && !ready) {
            clearTimeout(timer);
            ready = true;
            resolve();
          } else if (event.type === "error") {
            const error = new MediaSocketError(event.code);
            if (ready) this.view.onLost(error);
            else fail(error);
          } else if (event.type === "ended") {
            this.view.onEnded();
            if (!ready) fail(new MediaSocketError("room_closed"));
          } else if (kind === "video" && event.type === "video_meta") {
            const faces = event.faces;
            this.frameInfo = faces === null || (Number.isInteger(faces) && faces >= 0) ? faces : undefined;
          }
          return;
        }
        if (!ready || !(data instanceof ArrayBuffer)) return;
        if (kind === "audio") this.receiveAudio(data);
        else this.receiveVideo(data);
      });
      socket.addEventListener("close", () => {
        const error = new MediaSocketError("closed");
        if (!ready) fail(error);
        else if (!this.disposed) this.view.onLost(error);
      });
      socket.addEventListener("error", () => {
        if (!ready) fail(new MediaSocketError("network"));
      });
    });
  }

  setupSound() {
    const source = this.context.createMediaStreamSource(this.stream);
    const worklet = new AudioWorkletNode(this.context, "telemed-pcm", {
      numberOfInputs: 1,
      numberOfOutputs: 1,
      channelCount: 1,
      channelCountMode: "explicit",
      outputChannelCount: [1],
    });
    this.worklet = worklet;
    this.source = source;
    worklet.port.onmessage = ({ data }) => {
      if (this.disposed) return;
      if (data.type === "pcm") {
        worklet.port.postMessage({ type: "capture-ack" });
        const socket = this.sockets.audio;
        if (this.micEnabled && this.captureEpoch === data.epoch &&
            socket?.readyState === WebSocket.OPEN && socket.bufferedAmount < MAX_AUDIO_BUFFER) {
          socket.send(data.pcm);
          this.stats.sentAudioFrames += 1;
        }
      } else if (data.type === "play-ack") {
        this.playPending = Math.max(0, this.playPending - 1);
      } else if (data.type === "rendered") {
        this.stats.renderedAudioSamples += data.samples;
        this.stats.renderedNonSilentSamples += data.nonSilent;
      }
    };
    source.connect(worklet);
    worklet.connect(this.context.destination);
  }

  receiveAudio(data) {
    if (!this.worklet || data.byteLength < 640 || data.byteLength > MAX_PCM_BYTES ||
        data.byteLength % 2 !== 0 || this.playPending >= MAX_PLAYBACK_IN_FLIGHT) return;
    this.worklet.port.postMessage({ type: "play", pcm: data }, [data]);
    this.playPending += 1;
  }

  setMic(enabled) {
    this.micEnabled = enabled;
    this.captureEpoch += 1;
    this.stream?.getAudioTracks().forEach((track) => { track.enabled = enabled; });
    this.worklet?.port.postMessage({ type: "capture", enabled, epoch: this.captureEpoch });
  }

  setCamera(enabled) {
    this.cameraEnabled = enabled;
    this.cameraEpoch += 1;
    this.stream?.getVideoTracks().forEach((track) => { track.enabled = enabled; });
    this.view.localPanel.hidden = !enabled;
  }

  captureFrame() {
    const socket = this.sockets.video;
    const video = this.view.localVideo;
    if (this.disposed || !this.cameraEnabled || this.encoding || video.readyState < 2 ||
        !video.videoWidth || !video.videoHeight ||
        socket?.readyState !== WebSocket.OPEN || socket.bufferedAmount > MAX_JPEG_BYTES) return;
    const canvas = this.captureCanvas;
    const drawing = canvas.getContext("2d", { alpha: false });
    const scale = Math.min(WIDTH / video.videoWidth, HEIGHT / video.videoHeight);
    const w = Math.round(video.videoWidth * scale);
    const h = Math.round(video.videoHeight * scale);
    drawing.fillStyle = "#000";
    drawing.fillRect(0, 0, WIDTH, HEIGHT);
    drawing.drawImage(video, (WIDTH - w) / 2, (HEIGHT - h) / 2, w, h);
    const epoch = this.cameraEpoch;
    this.encoding = true;
    canvas.toBlob((blob) => {
      this.encoding = false;
      if (this.disposed || !this.cameraEnabled || epoch !== this.cameraEpoch ||
          !blob || blob.size > MAX_JPEG_BYTES || socket.readyState !== WebSocket.OPEN ||
          socket.bufferedAmount > MAX_JPEG_BYTES) return;
      socket.send(blob);
      this.stats.sentVideoFrames += 1;
    }, "image/jpeg", 0.65);
  }

  receiveVideo(data) {
    const faces = this.frameInfo;
    this.frameInfo = undefined;
    if (faces === undefined || data.byteLength < 4 || data.byteLength > MAX_JPEG_BYTES) return;
    this.pendingFrame = { data, faces };
    if (!this.decoding) void this.paintVideo();
  }

  async paintVideo() {
    this.decoding = true;
    try {
      while (this.pendingFrame && !this.disposed) {
        const { data, faces } = this.pendingFrame;
        this.pendingFrame = null;
        let bitmap;
        try {
          bitmap = await createImageBitmap(new Blob([data], { type: "image/jpeg" }));
          if (this.disposed) break;
          const canvas = this.view.remoteVideo;
          const drawing = canvas.getContext("2d", { alpha: false });
          drawing.fillStyle = "#122b25";
          drawing.fillRect(0, 0, WIDTH, HEIGHT);
          const scale = Math.min(WIDTH / bitmap.width, HEIGHT / bitmap.height);
          const w = bitmap.width * scale;
          const h = bitmap.height * scale;
          drawing.drawImage(bitmap, (WIDTH - w) / 2, (HEIGHT - h) / 2, w, h);
          this.stats.decodedVideoFrames += 1;
          this.view.onVideo(faces);
        } catch {
          // A failed decode leaves the last frame visible until it expires.
        } finally {
          bitmap?.close();
        }
      }
    } finally {
      this.decoding = false;
    }
  }

  close() {
    this.disposed = true;
    clearInterval(this.videoTimer);
    this.pendingFrame = null;
    this.stream?.getTracks().forEach((track) => track.stop());
    this.view.localVideo.srcObject = null;
    this.view.localPanel.hidden = true;
    this.source?.disconnect();
    this.worklet?.disconnect();
    this.worklet?.port.close();
    if (this.context && this.context.state !== "closed") this.context.close().catch(() => {});
    Object.values(this.sockets).forEach((socket) => socket.close());
  }
}
