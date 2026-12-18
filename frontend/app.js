import { CallMedia } from "/media.js";

const invite = new URLSearchParams(location.hash.slice(1));
if (location.hash) history.replaceState(null, "", location.pathname + location.search);

const byId = (id) => document.getElementById(id);
const ui = {
  notice: byId("notice"),
  create: byId("create-room"),
  invitePanel: byId("invite-panel"),
  doctorInvite: byId("doctor-invite"),
  patientInvite: byId("patient-invite"),
  copyInvite: byId("copy-invite"),
  role: byId("room-role"),
  callStatus: byId("call-status"),
  join: byId("join-call"),
  end: byId("end-call"),
  mic: byId("toggle-mic"),
  camera: byId("toggle-camera"),
  remoteVideo: byId("remote-video"),
  remotePlaceholder: byId("remote-placeholder"),
  localVideo: byId("local-video"),
  localPanel: byId("local-panel"),
  face: byId("face-status"),
  transcriptStatus: byId("transcript-status"),
  entries: byId("transcript-entries"),
  download: byId("download-transcript"),
};

const roleNames = { doctor: "Врач", patient: "Пациент" };
const callLabels = {
  idle: "Нет комнаты",
  ready: "Готово к подключению",
  connecting: "Подключаемся",
  connected: "На связи",
  disconnected: "Связь прервана",
  ending: "Звонок завершается",
  ended: "Звонок завершён",
  expired: "Комната недоступна",
};
const transcriptLabels = {
  idle: "Нет комнаты",
  live: "Ожидаем реплики",
  processing: "Обрабатываем последние реплики",
  complete: "Протокол готов",
  incomplete: "Протокол неполный",
  expired: "Срок доступа истёк",
  error: "Сервис протокола недоступен",
};

const stats = {
  decodedVideoFrames: 0,
  renderedAudioSamples: 0,
  renderedNonSilentSamples: 0,
  sentVideoFrames: 0,
  sentAudioFrames: 0,
};
Object.defineProperty(window, "telemedDiagnostics", {
  value: () => Object.freeze({ ...stats }),
});

let room = null;
let media = null;
let pollTimer;
let videoTimer;
let busyCreating = false;
let busyEnding = false;
let busyDownload = false;
let pendingCreate;

function setStatus(element, state, label) {
  element.dataset.state = state;
  element.textContent = label;
}

function notice(message = "") {
  ui.notice.textContent = message;
  ui.notice.hidden = !message;
}

function updateControls() {
  const state = ui.callStatus.dataset.state;
  const connected = state === "connected";
  const active = ["ready", "connecting", "connected", "disconnected"].includes(state);
  ui.create.disabled = busyCreating || active || state === "ending";
  ui.join.disabled = state !== "ready" && state !== "disconnected";
  ui.join.textContent = state === "disconnected" ? "Подключиться снова" : "Подключиться";
  ui.end.disabled = !active || busyEnding;
  ui.mic.disabled = !connected;
  ui.camera.disabled = !connected;
  ui.mic.setAttribute("aria-pressed", String(Boolean(connected && media?.micEnabled)));
  ui.camera.setAttribute("aria-pressed", String(Boolean(connected && media?.cameraEnabled)));
  const transcript = ui.transcriptStatus.dataset.state;
  ui.download.disabled = !room || busyDownload || (transcript !== "complete" && transcript !== "incomplete");
}

function setCall(state) {
  setStatus(ui.callStatus, state, callLabels[state]);
  updateControls();
}

function setTranscript(state, label = transcriptLabels[state]) {
  setStatus(ui.transcriptStatus, state, label);
  updateControls();
}

function validRoom(id, token, role) {
  return typeof id === "string" && /^[A-Za-z0-9_-]{16,64}$/.test(id) &&
    typeof token === "string" && /^[A-Za-z0-9_.-]{1,1024}$/.test(token) &&
    ["doctor", "patient"].includes(role);
}

function buildInvite(id, token, role) {
  const url = new URL("/", location.origin);
  url.hash = new URLSearchParams({ room: id, token, role }).toString();
  return url.href;
}

function clearInvites() {
  ui.invitePanel.hidden = true;
  ui.doctorInvite.removeAttribute("href");
  ui.patientInvite.removeAttribute("href");
}

function showInvites(id, tokens) {
  ui.doctorInvite.href = buildInvite(id, tokens.doctor, "doctor");
  ui.patientInvite.href = buildInvite(id, tokens.patient, "patient");
  ui.invitePanel.hidden = false;
}

function clearVideo() {
  clearTimeout(videoTimer);
  const canvas = ui.remoteVideo;
  canvas.getContext("2d", { alpha: false }).clearRect(0, 0, canvas.width, canvas.height);
  canvas.hidden = true;
  ui.remotePlaceholder.hidden = false;
  ui.face.hidden = true;
  ui.face.textContent = "";
}

function showFrame(faces) {
  ui.remoteVideo.hidden = false;
  ui.remotePlaceholder.hidden = true;
  if (room?.role === "doctor" && faces !== null) {
    ui.face.textContent = faces === 0 ? "Лицо в кадре не найдено" : `Лиц в кадре: ${faces}`;
    ui.face.hidden = false;
  } else {
    ui.face.hidden = true;
    ui.face.textContent = "";
  }
  clearTimeout(videoTimer);
  videoTimer = setTimeout(clearVideo, 1200);
}

function closeMedia() {
  const connection = media;
  media = null;
  connection?.close();
  clearVideo();
}

function setupRoom(id, token, role) {
  room?.controller.abort();
  clearTimeout(pollTimer);
  closeMedia();
  clearInvites();
  room = { id, token, role, controller: new AbortController(), rendered: "" };
  for (const key of Object.keys(stats)) stats[key] = 0;
  ui.role.textContent = `Ваша роль: ${roleNames[role]}`;
  ui.entries.replaceChildren();
  setTranscript("live");
  setCall("ready");
  notice();
  void refresh(room);
}

function endpoint(activeRoom, suffix = "") {
  return "/api/rooms/" + encodeURIComponent(activeRoom.id) + suffix;
}

class RequestError extends Error {
  constructor(status) {
    super(`HTTP ${status}`);
    this.status = status;
  }
}

async function request(path, activeRoom = null, method = "GET", signal) {
  const aborts = [AbortSignal.timeout(6000)];
  if (activeRoom) aborts.push(activeRoom.controller.signal);
  if (signal) aborts.push(signal);
  const response = await fetch(path, {
    method,
    headers: activeRoom ? { Authorization: "Bearer " + activeRoom.token } : {},
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.any(aborts),
  });
  if (!response.ok) throw new RequestError(response.status);
  return response;
}

function displayTimestamp(milliseconds) {
  const seconds = Math.max(0, Math.floor(milliseconds / 1000));
  return `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
}

function renderTranscript(activeRoom, value) {
  let state = value.status;
  if (!["live", "processing", "complete", "incomplete"].includes(state)) return;
  if (state === "live" && ["ending", "ended"].includes(ui.callStatus.dataset.state)) state = "processing";
  const entries = Array.isArray(value.entries) ? value.entries : [];
  const missed = Number(value.dropped_segments || 0) + Number(value.failed_segments || 0);
  let label = state === "live" && entries.length ? "Идёт расшифровка" : transcriptLabels[state];
  if (missed > 0) label += `. Пропущено фрагментов: ${missed}`;
  setTranscript(state, label);

  const changed = JSON.stringify(entries);
  if (changed === activeRoom.rendered) return;
  activeRoom.rendered = changed;
  const fragment = document.createDocumentFragment();
  for (const entry of entries) {
    if (!["doctor", "patient"].includes(entry.role) || typeof entry.text !== "string" ||
        !Number.isFinite(entry.timestamp_ms)) continue;
    const row = document.createElement("li");
    const meta = document.createElement("div");
    meta.className = "entry-meta";
    meta.textContent = `${displayTimestamp(entry.timestamp_ms)} · ${roleNames[entry.role]}`;
    const text = document.createElement("p");
    text.textContent = entry.text;
    row.append(meta, text);
    fragment.append(row);
  }
  ui.entries.replaceChildren(fragment);
  ui.entries.scrollTop = ui.entries.scrollHeight;
}

function expire(activeRoom) {
  clearTimeout(pollTimer);
  activeRoom.controller.abort();
  room = null;
  closeMedia();
  clearInvites();
  ui.entries.replaceChildren();
  setCall("expired");
  setTranscript("expired");
  notice("Приглашение недействительно или время доступа к комнате истекло.");
}

function markEnded(state) {
  closeMedia();
  clearInvites();
  setCall(state);
  if (["live", "idle", "error"].includes(ui.transcriptStatus.dataset.state)) setTranscript("processing");
}

async function refresh(activeRoom) {
  if (room !== activeRoom) return;
  const [status, transcript] = await Promise.allSettled([
    request(endpoint(activeRoom), activeRoom).then((response) => response.json()),
    request(endpoint(activeRoom, "/transcript"), activeRoom).then((response) => response.json()),
  ]);
  if (room !== activeRoom) return;

  if (status.status === "rejected" && [401, 403, 404].includes(status.reason.status)) {
    expire(activeRoom);
    return;
  }
  if (status.status === "fulfilled") {
    const state = status.value.state;
    if (state === "ending" || state === "ended") markEnded(state);
  }
  if (transcript.status === "fulfilled") renderTranscript(activeRoom, transcript.value);
  else if (!["complete", "incomplete"].includes(ui.transcriptStatus.dataset.state)) setTranscript("error");

  pollTimer = setTimeout(() => { void refresh(activeRoom); }, 1000);
}

ui.create.addEventListener("click", async () => {
  busyCreating = true;
  updateControls();
  notice();
  const controller = new AbortController();
  pendingCreate = controller;
  try {
    const response = await request("/api/rooms", null, "POST", controller.signal);
    const result = await response.json();
    if (!validRoom(result.room_id, result.tokens?.doctor, "doctor") ||
        !validRoom(result.room_id, result.tokens?.patient, "patient")) {
      throw new Error("Invalid room response");
    }
    setupRoom(result.room_id, result.tokens.doctor, "doctor");
    showInvites(result.room_id, result.tokens);
  } catch {
    if (!controller.signal.aborted) notice("Не удалось создать комнату. Повторите попытку.");
  } finally {
    pendingCreate = null;
    busyCreating = false;
    updateControls();
  }
});

ui.copyInvite.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(ui.patientInvite.href);
    notice("Ссылка пациента скопирована.");
  } catch {
    notice("Копирование недоступно. Скопируйте адрес ссылки пациента через контекстное меню.");
  }
});

ui.join.addEventListener("click", async () => {
  if (!room || media) return;
  notice();
  const connection = new CallMedia(room, {
    localVideo: ui.localVideo,
    localPanel: ui.localPanel,
    remoteVideo: ui.remoteVideo,
    onVideo: showFrame,
    onEnded() {
      if (media === connection) markEnded("ending");
    },
    onLost(error) {
      if (media !== connection) return;
      closeMedia();
      setCall("disconnected");
      notice(error.message);
    },
  }, stats);
  media = connection;
  setCall("connecting");
  try {
    await connection.start();
    if (media === connection) setCall("connected");
  } catch (error) {
    if (media !== connection) return;
    closeMedia();
    setCall("disconnected");
    if (error.name === "NotAllowedError") {
      notice("Разрешите браузеру доступ к камере и микрофону и попробуйте снова.");
    } else if (error.name === "NotFoundError" || error.name === "NotReadableError") {
      notice("Камера или микрофон недоступны. Проверьте подключения и другие приложения.");
    } else if (error.code || !window.isSecureContext) {
      notice(error.message);
    } else {
      notice("Не удалось запустить медиа. Попробуйте подключиться ещё раз.");
    }
  }
});

ui.mic.addEventListener("click", () => {
  if (media) media.setMic(!media.micEnabled);
  updateControls();
});

ui.camera.addEventListener("click", () => {
  if (media) media.setCamera(!media.cameraEnabled);
  updateControls();
});

ui.end.addEventListener("click", async () => {
  if (!room || busyEnding) return;
  const activeRoom = room;
  busyEnding = true;
  closeMedia();
  setCall("ending");
  setTranscript("processing");
  try {
    const response = await request(endpoint(activeRoom, "/end"), activeRoom, "POST");
    const value = await response.json();
    if (room === activeRoom) markEnded(value.state === "ended" ? "ended" : "ending");
  } catch (error) {
    if (room !== activeRoom) return;
    if ([401, 403, 404].includes(error.status)) expire(activeRoom);
    else {
      setCall("disconnected");
      notice("Служба не подтвердила завершение. Повторите запрос.");
    }
  } finally {
    busyEnding = false;
    updateControls();
  }
});

ui.download.addEventListener("click", async () => {
  if (!room || busyDownload) return;
  const activeRoom = room;
  busyDownload = true;
  updateControls();
  try {
    const response = await request(endpoint(activeRoom, "/transcript.txt"), activeRoom);
    const content = await response.blob();
    if (room !== activeRoom) return;
    const url = URL.createObjectURL(content);
    const link = document.createElement("a");
    link.href = url;
    link.download = "telemed-transcript.txt";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch {
    if (room === activeRoom) notice("Не удалось скачать протокол. Проверьте состояние комнаты.");
  } finally {
    busyDownload = false;
    updateControls();
  }
});

window.addEventListener("pagehide", () => {
  pendingCreate?.abort();
  room?.controller.abort();
  room = null;
  clearTimeout(pollTimer);
  closeMedia();
  clearInvites();
  ui.entries.replaceChildren();
});

const id = invite.get("room");
const token = invite.get("token");
const role = invite.get("role");
invite.delete("token");
if (validRoom(id, token, role)) setupRoom(id, token, role);
else if (id || token || role) notice("Ссылка приглашения неполная или повреждена.");
