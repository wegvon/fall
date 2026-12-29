// Freefall iPhone remote: token in localStorage, everything else over the
// authenticated HTTP and WebSocket API. No secrets in URLs.
const TOKEN_KEY = "freefall.remote.token";
const $ = (id) => document.getElementById(id);
const state = { token: "", socket: null, confirmId: null, recorder: null, chunks: [], retry: 0 };

function takeHashToken() {
  const match = window.location.hash.match(/token=([^&]+)/);
  if (!match) return;
  localStorage.setItem(TOKEN_KEY, decodeURIComponent(match[1]));
  // Never leave the token in the address bar, the history or a shared screenshot.
  window.history.replaceState(null, "", window.location.pathname + window.location.search);
}

function authHeaders(extra = {}) {
  return { Authorization: "Bearer " + state.token, ...extra };
}

async function api(path, options = {}) {
  const response = await fetch(path, { ...options, headers: authHeaders(options.headers) });
  if (!response.ok) throw new Error(response.status === 401 ? "Yetkisiz: jetonu yenile" : "Hata " + response.status);
  return response;
}

function pill(state_, text) {
  $("pill").dataset.state = state_;
  $("pill-text").textContent = text;
}

const PILL = {
  listening: "Dinliyor",
  thinking: "Düşünüyor",
  acting: "Uyguluyor",
  confirm_required: "Onay bekliyor",
  done: "Bitti",
  error: "Hata",
  offline: "Bağlantı yok",
};

function say(text, kind = "") {
  const line = document.createElement("p");
  line.className = kind;
  line.textContent = text;
  $("feed").prepend(line);
}

function speak(url) {
  if (!$("tts-toggle").checked || !url) return;
  const player = $("player");
  player.src = url;
  player.play().catch(() => {});
}

function showGate(confirm) {
  state.confirmId = confirm.confirm_id;
  $("gate-summary").textContent = confirm.summary || "Bu komut onay istiyor.";
  $("gate").classList.remove("hidden");
}

function hideGate() {
  state.confirmId = null;
  $("gate").classList.add("hidden");
}

function applyStatus(status) {
  pill(status.state, PILL[status.state] || status.state);
  if (!status.online) {
    hideGate();
    return;
  }
  if (status.pending_confirm) showGate(status.pending_confirm);
  else hideGate();
  if (status.reply && status.reply !== state.lastReply) {
    state.lastReply = status.reply;
  }
}

function connect() {
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const socket = new WebSocket(`${scheme}://${location.host}/v1/remote/ws`);
  state.socket = socket;
  socket.addEventListener("open", () => {
    state.retry = 0;
    // Safari cannot send an Authorization header on a socket: prove the token first.
    socket.send(JSON.stringify({ type: "auth", token: state.token }));
    socket.send(JSON.stringify({ type: "ping" }));
  });
  socket.addEventListener("message", (event) => {
    let message;
    try {
      message = JSON.parse(event.data);
    } catch {
      return;
    }
    if (message.type === "status") applyStatus(message);
    else if (message.type === "reply") {
      say(message.text);
      pill("done", PILL.done);
    } else if (message.type === "confirm_required") showGate(message);
    else if (message.type === "confirm_resolved") hideGate();
    else if (message.type === "error") {
      say(message.message || "Hata", "err");
      pill("error", PILL.error);
    }
  });
  socket.addEventListener("close", (event) => {
    pill("offline", event.code === 4401 ? "Jeton reddedildi" : "Bağlantı yok");
    const wait = Math.min(15000, 1000 * 2 ** state.retry++);
    setTimeout(connect, wait);
  });
}

async function send(text) {
  if (!text.trim()) return;
  say(text, "me");
  try {
    const response = await api("/v1/remote/command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, tts: true }),
    });
    const result = await response.json();
    if (result.reply) {
      say(result.reply);
      speak(result.tts_url);
    }
    applyStatus(result);
  } catch (error) {
    say(error.message, "err");
  }
}

async function sendRecording(blob) {
  const form = new FormData();
  form.append("audio", blob, "kayit.m4a");
  form.append("tts", "1");
  say("🎙 kayıt gönderildi", "me");
  try {
    const response = await api("/v1/remote/command", { method: "POST", body: form });
    const result = await response.json();
    if (result.reply) {
      say(result.reply);
      speak(result.tts_url);
    }
    applyStatus(result);
  } catch (error) {
    say(error.message, "err");
  }
}

async function toggleRecording() {
  const button = $("record");
  if (state.recorder) {
    state.recorder.stop();
    return;
  }
  if (!navigator.mediaDevices || !window.MediaRecorder) {
    say("Bu tarayıcı kayıt desteklemiyor", "err");
    return;
  }
  const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  const mime = MediaRecorder.isTypeSupported("audio/mp4") ? "audio/mp4" : "";
  const recorder = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
  state.recorder = recorder;
  state.chunks = [];
  button.dataset.recording = "1";
  button.textContent = "Durdur ve gönder";
  recorder.addEventListener("dataavailable", (event) => state.chunks.push(event.data));
  recorder.addEventListener("stop", () => {
    stream.getTracks().forEach((track) => track.stop());
    button.dataset.recording = "0";
    button.textContent = "Bas-Konuş";
    state.recorder = null;
    if (state.chunks.length) sendRecording(new Blob(state.chunks, { type: recorder.mimeType || "audio/mp4" }));
  });
  recorder.start();
}

async function togglePreview() {
  const image = $("preview");
  if (!image.classList.contains("hidden")) {
    image.classList.add("hidden");
    URL.revokeObjectURL(image.src);
    return;
  }
  try {
    const response = await api("/v1/remote/preview.jpg?t=" + Date.now());
    const blob = await response.blob();
    image.src = URL.createObjectURL(blob);
    image.classList.remove("hidden");
  } catch (error) {
    say(error.message, "err");
  }
}

async function replyConfirm(approved) {
  if (!state.confirmId) return;
  try {
    await api("/v1/remote/confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm_id: state.confirmId, approved }),
    });
    say(approved ? "Onaylandı" : "Reddedildi", "me");
  } catch (error) {
    say(error.message, "err");
  }
  hideGate();
}

function bind() {
  $("stop").addEventListener("click", () => {
    if (!confirm("Görev durdurulsun mu?")) return;
    api("/v1/remote/stop", { method: "POST" }).catch((error) => say(error.message, "err"));
  });
  $("record").addEventListener("click", () => toggleRecording().catch((error) => say(error.message, "err")));
  $("preview-toggle").addEventListener("click", togglePreview);
  $("gate-approve").addEventListener("click", () => replyConfirm(true));
  $("gate-deny").addEventListener("click", () => replyConfirm(false));
  $("text-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const input = $("text");
    send(input.value);
    input.value = "";
  });
  for (const chip of document.querySelectorAll("#chips button")) {
    chip.addEventListener("click", () => send(chip.textContent));
  }
}

function start() {
  takeHashToken();
  state.token = localStorage.getItem(TOKEN_KEY) || "";
  bind();
  if (!state.token) {
    pill("error", "Jeton yok: adresin sonuna #token=… ekleyip aç");
    return;
  }
  connect();
}

start();
