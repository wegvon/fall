// Freefall iPhone remote: token in localStorage, everything else over the
// authenticated HTTP and WebSocket API. No secrets in URLs.
const TOKEN_KEY = "freefall.remote.token";
const $ = (id) => document.getElementById(id);
const state = { token: "", socket: null, confirmId: null, recorder: null, chunks: [], retry: 0 };

function takeHashToken() {
  const match = window.location.hash.match(/token=([^&]+)/);
  if (!match) return;
  // Never leave the token in the address bar, the history or a shared screenshot.
  window.history.replaceState(null, "", window.location.pathname + window.location.search);
  localStorage.setItem(TOKEN_KEY, decodeURIComponent(match[1]));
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
  return line;
}

// An <audio src> cannot send the token, so the voice is fetched like the preview.
async function speak(url) {
  if (!$("tts-toggle").checked || !url) return;
  const player = $("player");
  try {
    const blob = await (await api(url)).blob();
    URL.revokeObjectURL(player.src);
    player.src = URL.createObjectURL(blob);
    await player.play();
  } catch {
    // No voice this time: the reply is in the feed.
  }
}

// iOS plays a voice that arrives seconds later only on an element a tap has loaded.
function allowVoice() {
  $("player").load();
}

const socketOpen = () => state.socket?.readyState === WebSocket.OPEN;

function showResult(result) {
  if (!result.ok) say(result.error || "Mac uygulaması bağlı değil", "err");
  else if (!socketOpen()) {
    // Otherwise the socket has already put both in the feed.
    if (result.reply) say(result.reply);
    if (result.error) say(result.error, "err");
  }
  speak(result.tts_url);
  applyStatus(result);
}

function showGate(confirm) {
  state.confirmId = confirm.confirm_id;
  $("gate-summary").textContent = confirm.summary || "Bu komut onay istiyor.";
  $("gate").classList.remove("hidden");
  $("gate").scrollIntoView({ behavior: "smooth", block: "center" });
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
}

function connect() {
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const socket = new WebSocket(`${scheme}://${location.host}/v1/remote/ws`);
  state.socket = socket;
  socket.addEventListener("open", () => {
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
    state.retry = 0; // only an accepted token gets a message
    if (message.type === "status") applyStatus(message);
    else if (message.type === "reply") {
      say(message.text);
      pill(message.state, PILL[message.state] || message.state);
    } else if (message.type === "confirm_required") showGate(message);
    else if (message.type === "confirm_resolved") hideGate();
    else if (message.type === "error") {
      say(message.message || "Hata", "err");
      pill("error", PILL.error);
    }
  });
  socket.addEventListener("close", (event) => {
    pill("offline", event.code === 4401 ? "Jeton reddedildi" : "Bağlantı yok");
    if (event.code === 4401) return; // asking again with the same token changes nothing
    const wait = Math.min(15000, 1000 * 2 ** state.retry++);
    setTimeout(connect, wait);
  });
}

async function send(text) {
  if (!text.trim()) return;
  say(text, "me");
  allowVoice();
  try {
    const response = await api("/v1/remote/command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, tts: $("tts-toggle").checked }),
    });
    showResult(await response.json());
  } catch (error) {
    say(error.message, "err");
  }
}

async function sendRecording(blob) {
  const form = new FormData();
  form.append("audio", blob, blob.type.includes("mp4") ? "kayit.m4a" : "kayit.webm");
  if ($("tts-toggle").checked) form.append("tts", "1");
  const bubble = say("🎙 dinleniyor...", "me");
  try {
    const response = await api("/v1/remote/command", { method: "POST", body: form });
    const result = await response.json();
    if (result.transcript) bubble.textContent = `🎙 ${result.transcript}`;
    showResult(result);
  } catch (error) {
    say(error.message, "err");
  }
}

async function toggleRecording() {
  const button = $("record");
  allowVoice();
  if (state.recorder) {
    state.recorder.stop();
    return;
  }
  if (!navigator.mediaDevices || !window.MediaRecorder) {
    say("Bu tarayıcı kayıt desteklemiyor", "err");
    return;
  }
  if (state.asking) return; // a second tap while iOS asks would leave a microphone open
  state.asking = true;
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } finally {
    state.asking = false;
  }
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
    URL.revokeObjectURL(image.src);
    image.src = URL.createObjectURL(blob);
    image.classList.remove("hidden");
  } catch (error) {
    say(error.message, "err");
  }
}

async function replyConfirm(approved) {
  const id = state.confirmId;
  if (!id) return;
  try {
    const response = await api("/v1/remote/confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm_id: id, approved }),
    });
    const result = await response.json();
    if (result.ok) say(approved ? "Onaylandı" : "Reddedildi", "me");
    else say("Bu onay artık açık değil", "err");
  } catch (error) {
    say(error.message, "err");
    return; // not delivered: the card stays
  }
  if (state.confirmId === id) hideGate(); // the next card may already be open
}

async function stop() {
  try {
    const result = await (await api("/v1/remote/stop", { method: "POST" })).json();
    say(result.ok ? "Durduruldu" : "Durdurulamadı: Mac'e bak", result.ok ? "me" : "err");
  } catch (error) {
    say("Durdurulamadı: " + error.message, "err");
  }
}

function bind() {
  $("stop").addEventListener("click", stop); // at once: an emergency stop asks nothing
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
  // The page is already open and the user pastes a new #token= address: no reload by itself.
  window.addEventListener("hashchange", () => window.location.reload());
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
