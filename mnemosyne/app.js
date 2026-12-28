// Mnemosyne widget — browser-side WebRTC client for the OpenAI Realtime API.
//
// This page and every same-origin request it makes (including the fetch()
// calls below) sit behind HTTP Basic Auth, enforced server-side per route.
// The browser caches those credentials after the first prompt and resends
// them automatically on same-origin requests, so no token is handled here.
//
// The transcript has two registers, and keeping them apart is the whole
// point of the rendering code below:
//   spoken  — what you said and what Mnemosyne said (blue bubbles)
//   recall  — a knowledge-base lookup: the request, the tools that ran, and
//             the raw text the LangGraph agent returned (purple lane)
// The agent's return used to be rendered as an assistant bubble, which read
// as Mnemosyne talking twice — once in raw agent prose, once in her own
// words. It is a tool result and is now presented as one.

// Must match `openai_realtimeapi_tool_name` in prompts.py — this is the
// function name the Realtime session was configured to call.
const KNOWLEDGE_BASE_TOOL = "Knowledge_base";

// Event-timing logging is opt-in (?debug=1) — it was load-bearing while the
// bubble-ordering fix was being worked out, useless noise the rest of the time.
const DEBUG = new URLSearchParams(location.search).has("debug");

const connectBtn = document.getElementById("connect-btn");
const connectLabel = document.getElementById("connect-label");
const micBtn = document.getElementById("mic-btn");
const voiceBtn = document.getElementById("voice-btn");
const statusDot = document.getElementById("status-dot");
const statusText = document.getElementById("status-text");
const transcriptEl = document.getElementById("transcript");
const transcriptInner = document.getElementById("transcript-inner");
const emptyState = document.getElementById("empty-state");
const remoteAudio = document.getElementById("remote-audio");
const aiOrb = document.getElementById("ai-orb");
const dockHint = document.getElementById("dock-hint");
const composer = document.getElementById("composer");
const composerInput = document.getElementById("composer-input");

const railEl = document.getElementById("rail");
const railScrim = document.getElementById("rail-scrim");
const menuBtn = document.getElementById("menu-btn");
const viewTitle = document.getElementById("view-title");
const viewSub = document.getElementById("view-sub");

const recallLog = document.getElementById("recall-log");
const recallLogEmpty = document.getElementById("recall-log-empty");
const recallCount = document.getElementById("recall-count");
const statUptime = document.getElementById("stat-uptime");
const statTurns = document.getElementById("stat-turns");
const statRecalls = document.getElementById("stat-recalls");
const metaState = document.getElementById("meta-state");
const metaSession = document.getElementById("meta-session");
const metaUptime = document.getElementById("meta-uptime");
const metaMic = document.getElementById("meta-mic");
const metaTurns = document.getElementById("meta-turns");
const metaRecalls = document.getElementById("meta-recalls");

let pc = null;
let dc = null;
let micStream = null;
let micSender = null; // the RTP sender the mic track plugs into, open even in a text-only session
let micWanted = true; // the choice for the next Connect
let micLive = false; // whether she can hear you right now
let micSilent = false; // on, but not a single sound is coming in
let voiceOn = localStorage.getItem("mnemosyne-voice") !== "off";
let sessionId = null;
let connected = false;
let toolCallInFlight = false;

let connectedAt = 0;
let uptimeTimer = null;
let turnCount = 0;
let recallTotal = 0;

// Bubble ordering: anchored on the most fundamental, longest-standing
// lifecycle events (VAD speech-start, response-created) instead of
// conversation.item.created — a fix built on that event didn't hold up in
// testing, so this drops the dependency entirely rather than guess again.
//
// User turns: pushed to a FIFO queue the instant speech starts (VAD),
// filled in (shifted off, in order) whenever a transcription completes —
// transcriptions finish in the same order their turns started, so a queue
// doesn't need item ids to stay correctly matched.
const pendingUserBubbles = [];
// Assistant turns: keyed by response_id, reserved the instant generation
// starts (response.created) — every later event carrying this turn's
// content (response.output_audio_transcript.delta, response.done) includes
// response_id, so this one's safe to key by id rather than a queue.
const responseBubbles = new Map();

// A turn = what the user said and everything that came of it. It carries
// the user's exact words to the agent and is recorded (see reportTurn).
let currentTurn = null;

function startTurn(said = "") {
  const turn = { id: crypto.randomUUID(), said };
  turn.heard = new Promise((resolve) => (turn.resolveHeard = resolve));
  if (said) turn.resolveHeard();
  currentTurn = turn;
  return turn;
}

// Spoken words are transcribed by a separate, slower model: worth a short
// wait, never worth holding the lookup for.
const TRANSCRIPT_WAIT_MS = 1500;
async function exactWords(turn) {
  if (!turn) return "";
  await Promise.race([turn.heard, new Promise((resolve) => setTimeout(resolve, TRANSCRIPT_WAIT_MS))]);
  return turn.said;
}

// Only this browser hears both sides of the conversation, so it hands the
// turn to the backend, which records it. Failing to record never shows.
function reportTurn(turn, { assistant = "", error = "" } = {}) {
  if (!turn || !sessionId) return;
  fetch("/realtime/turn", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, turn_id: turn.id, user: turn.said, assistant, error }),
    keepalive: true, // still goes out if the page is being closed
  }).catch(() => {});
}

// Lookup results waiting for the reply that speaks them. Out loud she sums
// up; her bubble shows the agent's formatted answer, not a transcript of
// the speech, which is always one long paragraph.
const answersToShow = [];

// The Realtime API allows one active response per conversation — a
// response.create sent while another is still generating is rejected
// (conversation_already_has_active_response) and nothing is spoken. That's
// exactly what happened when a lookup finished while the "let me check..."
// narration was still going: the result landed in context, but the request
// to speak it was dropped. So response.create goes through requestResponse(),
// which holds it until the active response's response.done.
let responseActive = false;
let responseQueued = false;

function requestResponse() {
  if (!dc || dc.readyState !== "open") return;
  if (responseActive) {
    responseQueued = true;
    return;
  }
  responseActive = true; // claimed now, not at response.created, so a 2nd call in between also queues
  dc.send(JSON.stringify({ type: "response.create" }));
}

// Filler = what she says between deciding to look something up and the
// result arriving: the "let me check..." spoken in the same response that
// calls the tool, plus the progress narration requested afterwards. Once
// the result lands both are superseded, so the result cuts them off:
// response.cancel stops generation, output_audio_buffer.clear stops audio
// already generated but still playing (response.done marks generation end,
// not playback end — generation finishes seconds before she stops talking,
// which is why cancelling alone never interrupted anything).
let narrationRequested = false;
let activeResponseId = null;
let audioPlaying = false;
let playingResponseId = null;
// Bubbles are dropped from responseBubbles at response.done, long before
// playback ends — fillers keep their own reference so they can still be
// removed when cut.
const fillerBubbles = new Map();
const playedOut = new Set();
// Transcript deltas run ahead of the audio, so a cut filler's bubble holds
// words she never said. It's removed, and any delta still in flight for it
// is dropped instead of opening a fallback bubble.
const silencedResponses = new Set();

// The backend streams progress and result almost together, so the
// narration's response.create often goes out in the same tick the result
// lands — sent, but not yet created, so there's no id to cancel. It gets
// cancelled the moment response.created hands us its id instead.
let cancelNextResponse = false;

function silenceFiller() {
  if (narrationRequested && responseActive && !activeResponseId) cancelNextResponse = true;
  narrationRequested = false;
  if (!dc || dc.readyState !== "open") return;

  const activeIsFiller = responseActive && fillerBubbles.has(activeResponseId);
  // output_audio_buffer.started carries the response_id; if it ever comes
  // without one, anything playing during a lookup is treated as filler.
  const fillerPlaying = audioPlaying && (!playingResponseId || fillerBubbles.has(playingResponseId));

  if (activeIsFiller) {
    dc.send(JSON.stringify({ type: "response.cancel", response_id: activeResponseId }));
  }
  if (fillerPlaying) {
    dc.send(JSON.stringify({ type: "output_audio_buffer.clear" }));
  }
  if (DEBUG) console.log("[silenceFiller]", { activeIsFiller, fillerPlaying, playingResponseId, fillers: [...fillerBubbles.keys()] });

  if (activeIsFiller || fillerPlaying) {
    for (const [id, bubble] of fillerBubbles) {
      if (playedOut.has(id)) continue; // fully spoken — keep it
      if (bubble._twTimer) clearInterval(bubble._twTimer);
      bubble._wrap?.remove();
      responseBubbles.delete(id);
      silencedResponses.add(id);
    }
  }
  fillerBubbles.clear();
}

// ── Voice and microphone switches ──────────────────────────────────────
// Voice off is not just a muted speaker: the session switches to text
// output, so she writes for the screen (markdown, whole lists) instead of
// producing a transcript of speech, and no audio is generated.
const OUTPUT_NOTE = {
  on: "[VOICE ON] The user is listening to you. Speak naturally. The full, formatted result of every lookup is on their screen as your message, so don't read it out: answer in one to three sentences. For a long list, say how many items there are and the main ones.",
  off: "[VOICE OFF] The user is reading, not listening. Write for the screen in markdown: short paragraphs, headings and bullet lists when there is more than one item. When a lookup returns a list, include EVERY item, grouped as it came, each as **name** — what it is in a few words; never shorten it to a few examples or to names only. Do not narrate progress.",
};

function applyOutputMode() {
  remoteAudio.muted = !voiceOn;
  if (!dc || dc.readyState !== "open") return;
  if (!voiceOn && audioPlaying) dc.send(JSON.stringify({ type: "output_audio_buffer.clear" }));
  dc.send(
    JSON.stringify({
      type: "session.update",
      session: { type: "realtime", output_modalities: [voiceOn ? "audio" : "text"] },
    })
  );
  dc.send(
    JSON.stringify({
      type: "conversation.item.create",
      item: {
        type: "message",
        role: "system",
        content: [{ type: "input_text", text: voiceOn ? OUTPUT_NOTE.on : OUTPUT_NOTE.off }],
      },
    })
  );
}

function refreshSwitches() {
  const micOn = connected ? micLive : micWanted;
  for (const [btn, on, name] of [
    [micBtn, micOn, "Mic"],
    [voiceBtn, voiceOn, "Voice"],
  ]) {
    btn.setAttribute("aria-checked", String(on));
    btn.querySelector(".switch-label").textContent = `${name} ${on ? "on" : "off"}`;
  }
  micBtn.title = micOn ? "She can hear you — click to turn your microphone off" : "She can't hear you — click to turn your microphone on";
  voiceBtn.title = voiceOn ? "She answers out loud — click to get text only" : "She answers in text only — click to hear her";
  micBtn.classList.toggle("listening", connected && micLive);
  if (connected && micLive && micSilent) dockHint.textContent = "No sound from your microphone — check which one the computer is using";
  else if (connected) dockHint.textContent = micLive ? "Listening — just talk" : "Microphone off — type your message";
  else dockHint.textContent = micWanted ? "Microphone access required · English or Portuguese" : "Text only · English or Portuguese";
}

async function attachMic() {
  micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
  const [track] = micStream.getAudioTracks();
  await micSender.replaceTrack(track);
  metaMic.textContent = track.label || "Default input";
  watchMicLevel(micStream);
}

// The mic button moves with the user's real voice, so it proves she is
// getting sound instead of just looking switched on.
const SILENT_MIC_MS = 6000;
let micCtx = null;
let micRaf = null;

function watchMicLevel(stream) {
  micCtx = new (window.AudioContext || window.webkitAudioContext)();
  micCtx.resume();
  const meter = micCtx.createAnalyser();
  meter.fftSize = 512;
  micCtx.createMediaStreamSource(stream).connect(meter);
  const wave = new Uint8Array(meter.fftSize);
  let level = 0;
  let lastSound = performance.now();

  const draw = (time) => {
    micRaf = requestAnimationFrame(draw);
    meter.getByteTimeDomainData(wave);
    let peak = 0;
    for (const v of wave) peak = Math.max(peak, Math.abs(v - 128) / 128);
    level = micLive ? Math.max(Math.min(1, peak * 3), level * 0.88) : 0; // up at once, down slowly
    micBtn.style.setProperty("--mic-level", level.toFixed(3));
    // Even a quiet room moves a working microphone; exactly nothing is a
    // muted or wrong input device.
    if (!micLive || peak > 0) lastSound = time;
    const silent = time - lastSound > SILENT_MIC_MS;
    if (silent !== micSilent) {
      micSilent = silent;
      refreshSwitches();
    }
  };
  micRaf = requestAnimationFrame(draw);
}

function stopMicLevel() {
  if (micRaf) cancelAnimationFrame(micRaf);
  if (micCtx) micCtx.close();
  micRaf = null;
  micCtx = null;
  micSilent = false;
  micBtn.style.removeProperty("--mic-level");
}

// ── Markdown ───────────────────────────────────────────────────────────
// Only what the agent writes: headings, lists, tables, bold, code, links.
// Everything is escaped before any tag is added — the text comes from a
// model reading notes, so it never reaches the page as HTML.
function inlineMarkdown(text) {
  return text
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;")
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[\s(])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
}

function renderMarkdown(source) {
  const html = [];
  const lists = []; // open lists, outermost first: { indent, tag }
  let paragraph = [];
  let table = false;
  const closeParagraph = () => {
    if (paragraph.length) html.push(`<p>${paragraph.join("<br>")}</p>`);
    paragraph = [];
  };
  const closeLists = (indent = -1) => {
    while (lists.length && lists.at(-1).indent > indent) html.push(`</li></${lists.pop().tag}>`);
  };
  const closeTable = () => {
    if (table) html.push("</tbody></table></div>");
    table = false;
  };

  // Models sometimes glue the first bullet to the end of the line above
  // ("### Title*   **Item**"): give it its own line.
  const lines = source.replace(/(\S)[ \t]*\*[ \t]{2,}(?=\*\*)/g, "$1\n*   ").split("\n");
  for (const line of lines) {
    const item = line.match(/^(\s*)([-*•]|\d+[.)])\s+(.*)$/);
    const heading = line.match(/^#{1,6}\s+(.*)$/);
    const row = line.match(/^\s*\|(.+)\|\s*$/);
    if (!row) closeTable();

    if (!line.trim()) {
      closeParagraph(); // lists stay open: models leave blank lines between items
    } else if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
      closeParagraph(); closeLists();
    } else if (heading) {
      closeParagraph(); closeLists();
      html.push(`<h4>${inlineMarkdown(heading[1])}</h4>`);
    } else if (row) {
      closeParagraph(); closeLists();
      const cells = row[1].split("|").map((c) => c.trim());
      if (cells.every((c) => /^:?-+:?$/.test(c))) continue;
      const tag = table ? "td" : "th";
      const cellsHtml = `<tr>${cells.map((c) => `<${tag}>${inlineMarkdown(c)}</${tag}>`).join("")}</tr>`;
      html.push(table ? cellsHtml : `<div class="md-table"><table><thead>${cellsHtml}</thead><tbody>`);
      table = true;
    } else if (item) {
      closeParagraph();
      const indent = item[1].length;
      const tag = /\d/.test(item[2]) ? "ol" : "ul";
      closeLists(indent);
      const current = lists.at(-1);
      if (current && current.indent === indent && current.tag === tag) {
        html.push("</li>");
      } else {
        if (current && current.indent === indent) html.push(`</li></${lists.pop().tag}>`);
        html.push(tag === "ol" ? `<ol start="${parseInt(item[2], 10)}">` : "<ul>");
        lists.push({ indent, tag });
      }
      html.push(`<li>${inlineMarkdown(item[3])}`);
    } else if (lists.length && /^\s/.test(line)) {
      html.push(`<br>${inlineMarkdown(line.trim())}`); // continuation of the item above
    } else {
      closeLists();
      paragraph.push(inlineMarkdown(line.trim()));
    }
  }
  closeParagraph(); closeLists(); closeTable();
  return html.join("");
}

// Written replies are redrawn whole on each piece: a piece can end in the
// middle of a "**", which only becomes bold once the rest arrives.
function appendWritten(bubble, text) {
  bubble._source = (bubble._source ?? "") + text;
  bubble.classList.add("md");
  bubble.innerHTML = renderMarkdown(bubble._source);
  scrollTranscriptToBottom();
}

// ── Icons (inline, one set, matched to the markup's stroke weight) ──────
const ICON = {
  vault:
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v6c0 1.66 3.58 3 8 3s8-1.34 8-3V5"/><path d="M4 11v6c0 1.66 3.58 3 8 3s8-1.34 8-3v-6"/></svg>',
  caret:
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 6 15 12 9 18"/></svg>',
};

// ── Shell: views, drawer, session meta ─────────────────────────────────
const VIEWS = {
  conversation: ["Conversation", "Speak, and read back what was heard and recalled"],
  recall: ["Recall log", "Every knowledge-base call made this session"],
  session: ["Connection", "What this browser is holding open right now"],
  about: ["How it works", "Voice to OpenAI, questions to your vault"],
};

const tabs = Array.from(document.querySelectorAll(".nav-item[data-view]"));

function showView(name) {
  tabs.forEach((tab) => tab.setAttribute("aria-selected", String(tab.dataset.view === name)));
  Object.keys(VIEWS).forEach((key) => {
    const section = document.getElementById(`view-${key}`);
    const isActive = key === name;
    section.classList.toggle("is-active", isActive);
    section.hidden = !isActive;
  });
  const [title, sub] = VIEWS[name];
  viewTitle.textContent = title;
  viewSub.textContent = sub;
}

tabs.forEach((tab) =>
  tab.addEventListener("click", () => {
    showView(tab.dataset.view);
    closeRail();
  })
);

function openRail() {
  document.body.classList.add("rail-open");
  menuBtn.setAttribute("aria-expanded", "true");
}
function closeRail() {
  document.body.classList.remove("rail-open");
  menuBtn.setAttribute("aria-expanded", "false");
}
menuBtn.addEventListener("click", () =>
  document.body.classList.contains("rail-open") ? closeRail() : openRail()
);
railScrim.addEventListener("click", closeRail);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeRail();
});

function formatDuration(ms) {
  const total = Math.max(0, Math.floor(ms / 1000));
  const mm = String(Math.floor(total / 60)).padStart(2, "0");
  const ss = String(total % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

function refreshUptime() {
  const text = connectedAt ? formatDuration(Date.now() - connectedAt) : "--:--";
  statUptime.textContent = text;
  metaUptime.textContent = connectedAt ? text : "—";
}

function bumpTurns() {
  turnCount += 1;
  statTurns.textContent = String(turnCount);
  metaTurns.textContent = String(turnCount);
}

function bumpRecalls() {
  recallTotal += 1;
  statRecalls.textContent = String(recallTotal);
  metaRecalls.textContent = String(recallTotal);
  recallCount.textContent = String(recallTotal);
}

function setStatus(text, state) {
  statusText.textContent = text;
  statusDot.className = "pulse" + (state ? ` ${state}` : "");
  metaState.textContent = text;
}

// state: "" (idle) | "connecting" | "active" (connected, listening)
//      | "thinking" (tool call in flight) | "speaking" (AI voice audio playing)
function setOrbState(state) {
  aiOrb.className = "orb-field" + (state ? ` ${state}` : "");
}

// Drives the orb's --speak-level from the real remote-audio volume (Web
// Audio AnalyserNode tapping the WebRTC track) while the AI is speaking —
// see startSpeakingAnalysis()/stopSpeakingAnalysis() below.
let audioCtx = null;
let analyser = null;
let levelData = null;
let speakingRaf = null;

function setupAudioAnalyser(stream) {
  audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  const source = audioCtx.createMediaStreamSource(stream);
  analyser = audioCtx.createAnalyser();
  analyser.fftSize = 256;
  analyser.smoothingTimeConstant = 0.6;
  source.connect(analyser); // not connected to destination — analysis only, no double playback
  levelData = new Uint8Array(analyser.frequencyBinCount);
}

function updateSpeakingLevel() {
  if (!analyser || !aiOrb.classList.contains("speaking")) {
    speakingRaf = null;
    return;
  }
  analyser.getByteFrequencyData(levelData);
  let sum = 0;
  for (let i = 0; i < levelData.length; i++) sum += levelData[i];
  aiOrb.style.setProperty("--speak-level", (sum / levelData.length / 255).toFixed(3));
  speakingRaf = requestAnimationFrame(updateSpeakingLevel);
}

function startSpeakingAnalysis() {
  setOrbState("speaking");
  voiceBtn.classList.add("speaking");
  if (audioCtx?.state === "suspended") audioCtx.resume();
  if (analyser && !speakingRaf) speakingRaf = requestAnimationFrame(updateSpeakingLevel);
}

function stopSpeakingAnalysis() {
  if (speakingRaf) cancelAnimationFrame(speakingRaf);
  speakingRaf = null;
  aiOrb.style.setProperty("--speak-level", "0");
  voiceBtn.classList.remove("speaking");
  setOrbState(toolCallInFlight ? "thinking" : connected ? "active" : "");
}

// ── Transcript ─────────────────────────────────────────────────────────
// A persistent conversation log, not floating captions. It scrolls inside
// its own pane instead of growing the page, so a long agent answer can
// never blow out the layout.
const STATUS_HOLD_MS = 5000;
const LINE_FADE_MS = 600;

// Only stick to the bottom if already close to it — called on every single
// typewriter tick (see below), so without this check it would fight anyone
// who scrolled up to reread something, yanking them back down constantly.
function scrollTranscriptToBottom() {
  const distanceFromBottom = transcriptEl.scrollHeight - transcriptEl.scrollTop - transcriptEl.clientHeight;
  if (distanceFromBottom < 80) transcriptEl.scrollTop = transcriptEl.scrollHeight;
}

function appendToTranscript(node) {
  if (emptyState.isConnected) emptyState.remove();
  transcriptInner.appendChild(node);
  scrollTranscriptToBottom();
  return node;
}

function addSystemLine(text, role = "system") {
  const p = document.createElement("p");
  p.className = `line-${role}`;
  p.textContent = text;
  appendToTranscript(p);
  if (role === "error") transcriptEl.scrollTop = transcriptEl.scrollHeight; // never off screen
  return p;
}

function scheduleFade(el) {
  setTimeout(() => {
    if (!el.isConnected) return;
    el.classList.add("line-out");
    setTimeout(() => el.remove(), LINE_FADE_MS);
  }, STATUS_HOLD_MS);
}

function addUserMessage(text) {
  const div = document.createElement("div");
  div.className = "msg msg-user";
  div.textContent = text;
  return appendToTranscript(div);
}

// Returns the inner .msg-bubble — callers keep writing into it as the
// spoken transcript streams in. The wrapper is stashed on the bubble so an
// unused reservation can be removed again (see response.done).
function addAssistantMessage() {
  const wrap = document.createElement("div");
  wrap.className = "msg msg-assistant";
  wrap.innerHTML =
    '<div class="msg-avatar"></div>' +
    '<div class="msg-bubble"><span class="typing-dots"><i></i><i></i><i></i></span></div>';
  appendToTranscript(wrap);
  const bubble = wrap.querySelector(".msg-bubble");
  bubble._wrap = wrap;
  return bubble;
}

// ── Recall entry — a knowledge-base lookup, in its own register ────────
// Holds: the request Mnemosyne made, a live list of the tools the LangGraph
// agent ran, and the full answer it returned, labelled as what it is —
// showing it as an assistant bubble made it read as a second, clumsier
// Mnemosyne. Collapsed: her own bubble already shows the answer.
function addRecall(request) {
  const el = document.createElement("div");
  el.className = "recall";
  el.dataset.state = "running";
  el.innerHTML =
    '<button class="recall-head" type="button" aria-expanded="false">' +
    ICON.vault +
    '<span class="recall-title">Knowledge base</span>' +
    '<span class="recall-status">Searching your vault…</span>' +
    '<span class="recall-tools"></span>' +
    '<span class="recall-time"></span>' +
    `<span class="recall-caret">${ICON.caret}</span>` +
    "</button>" +
    '<p class="recall-ask"></p>' +
    '<div class="recall-steps"></div>' +
    '<div class="recall-body">' +
    '<div class="recall-body-label">Full answer from your notes</div>' +
    '<div class="recall-answer md"></div>' +
    "</div>";

  el.querySelector(".recall-ask").textContent = request ? `“${request}”` : "(no request text)";

  const head = el.querySelector(".recall-head");
  head.addEventListener("click", () => {
    const open = el.classList.toggle("open");
    head.setAttribute("aria-expanded", String(open));
  });

  const timeEl = el.querySelector(".recall-time");
  const toolsEl = el.querySelector(".recall-tools");
  const startedAt = Date.now();
  let stepCount = 0;
  const tick = setInterval(() => {
    timeEl.textContent = `${((Date.now() - startedAt) / 1000).toFixed(1)}s`;
  }, 100);

  appendToTranscript(el);
  bumpRecalls();

  return {
    el,
    addStep(text) {
      const row = document.createElement("div");
      row.className = "step running";
      row.innerHTML = '<span class="step-dot"></span><span class="step-text"></span>';
      row.querySelector(".step-text").textContent = text;
      el.querySelector(".recall-steps").appendChild(row);
      stepCount += 1;
      scrollTranscriptToBottom();
      return row;
    },
    setAnswer(text) {
      el.querySelector(".recall-answer").innerHTML = renderMarkdown(text);
    },
    finish(ok, text) {
      clearInterval(tick);
      timeEl.textContent = `${((Date.now() - startedAt) / 1000).toFixed(1)}s`;
      el.dataset.state = ok ? "done" : "failed";
      el.querySelector(".recall-status").textContent = ok ? "Recalled" : "Lookup failed";
      toolsEl.textContent = stepCount ? `${stepCount} tool${stepCount > 1 ? "s" : ""}` : "";
      el.querySelectorAll(".step").forEach((s) => {
        s.classList.remove("running");
        s.classList.add(ok ? "done" : "failed");
      });
      if (text !== undefined) el.querySelector(".recall-answer").innerHTML = renderMarkdown(text);
      scrollTranscriptToBottom();
    },
  };
}

// ── Recall log panel ───────────────────────────────────────────────────
// Same events, different job: the transcript shows a lookup in context, the
// log lists every individual tool call with a timestamp so a slow or wrong
// lookup can be picked apart after the fact.
function addLogRow(toolCallText) {
  if (recallLogEmpty.isConnected) recallLogEmpty.remove();

  const sep = toolCallText.indexOf(" ");
  const tool = sep === -1 ? toolCallText : toolCallText.slice(0, sep);
  const args = sep === -1 ? "" : toolCallText.slice(sep + 1);

  const row = document.createElement("div");
  row.className = "log-row";
  row.innerHTML =
    '<span class="log-time"></span>' +
    '<span class="log-body"><span class="log-tool"></span><span class="log-args"></span></span>' +
    '<span class="log-state" data-state="running">Running</span>';
  row.querySelector(".log-time").textContent = new Date().toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  row.querySelector(".log-tool").textContent = tool;
  row.querySelector(".log-args").textContent = args;
  recallLog.appendChild(row);
  return row;
}

function finishLogRow(row, ok) {
  const state = row.querySelector(".log-state");
  state.dataset.state = ok ? "done" : "failed";
  state.textContent = ok ? "Done" : "Failed";
}

async function fetchEphemeralKey() {
  const res = await fetch("/realtime/new_session", { method: "POST" });
  if (!res.ok) {
    throw new Error(`new_session failed: ${res.status}`);
  }
  return await res.json();
}

// Calls our own backend, which runs the LangGraph agent (RAG search included).
// The backend streams NDJSON — one {"type": ..., "content": ...} object per
// line (see send_message_to_ai() in graph.py). "final_answer"/"error" chunks
// are the answer handed back to Mnemosyne. "thinking"/"tool_use" chunks are
// the agent's internal progress (covers every tool it calls along the way —
// search, read, write, ...), forwarded live via onProgress.
async function queryKnowledgeBase(request, turn, onAnswer, onProgress) {
  const res = await fetch("/realtime/query", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      message: request,
      session_id: sessionId,
      user_words: await exactWords(turn),
      turn_id: turn?.id ?? "",
    }),
  });
  if (!res.ok) {
    throw new Error(`query failed: ${res.status}`);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let finalAnswer = "";

  const consumeLine = (line) => {
    if (!line) return;
    let chunk;
    try {
      chunk = JSON.parse(line);
    } catch {
      return; // malformed/partial line — ignore rather than crash the stream
    }
    if (chunk.type === "final_answer" || chunk.type === "error") {
      finalAnswer += chunk.content;
      onAnswer?.(finalAnswer);
    } else if (chunk.type === "tool_use") {
      // "thinking" chunks are dropped here — always the same "Thinking..."
      // filler (Portuguese, no real content); tool_use carries actual
      // signal (which tool, which args), worth relaying.
      onProgress?.(chunk.content);
    }
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    // NDJSON lines don't line up with read() chunks — buffer until "\n"
    // and hold back whatever's left (may be a partial line) for next read.
    const lines = buffer.split("\n");
    buffer = lines.pop();
    lines.forEach(consumeLine);
  }
  consumeLine(buffer); // flush a final line with no trailing "\n", if any

  // The agent broke midway: the stream just ends. Left as an empty result she
  // would read it as "nothing in your notes", which is false.
  if (!finalAnswer.trim()) throw new Error("the search stopped before answering");

  return finalAnswer;
}

async function handleFunctionCall(name, callId, argsJson, turn) {
  if (name !== KNOWLEDGE_BASE_TOOL) {
    scheduleFade(addSystemLine(`Unknown tool requested: ${name}`, "error"));
    return;
  }

  let request = "";
  try {
    request = JSON.parse(argsJson).request ?? "";
  } catch {
    request = argsJson;
  }

  toolCallInFlight = true;
  setOrbState("thinking");
  setStatus("Recalling…", "thinking");

  // response.done (what triggers this) always fires after any spoken part
  // of the same response already streamed — appending here lands right
  // after that, which is correct DOM order for this response's own turn.
  const recall = addRecall(request);

  // One row per tool the agent calls along the way. The backend stream
  // doesn't say when an individual tool call finishes, only when the whole
  // request does, so every row opened during this call is marked
  // done/failed together at the end, not one by one.
  const logRows = [];

  // Relay every tool call into the Realtime conversation as it happens.
  // Without a response.create, none of this narrates out loud — a
  // conversation.item.create alone just adds silent context; nothing makes
  // the model actually generate speech to say it. The response that
  // decided to call this tool has already finished (response.done is what
  // triggers handleFunctionCall), so the slate's clear to prompt one new
  // reply here. Only do this for the first note in this lookup — one quick
  // "let me check..." is enough, forcing a fresh response.create per
  // subsequent tool would talk over itself. The "[AGENT PROGRESS]" tag is
  // explained once in openai_realtimeapi_prompt, not repeated per message.
  let narratedOnce = false;
  const sendProgressNote = (toolCallText) => {
    recall.addStep(toolCallText);
    logRows.push(addLogRow(toolCallText));
    if (!dc || dc.readyState !== "open") return;
    dc.send(
      JSON.stringify({
        type: "conversation.item.create",
        item: {
          type: "message",
          role: "system",
          content: [{ type: "input_text", text: `[AGENT PROGRESS] ${toolCallText}` }],
        },
      })
    );
    if (voiceOn && !narratedOnce) {
      narratedOnce = true;
      narrationRequested = true;
      requestResponse();
    }
  };

  let output;
  let ok = true;
  try {
    output = await queryKnowledgeBase(request, turn, (partial) => recall.setAnswer(partial), sendProgressNote);
  } catch (err) {
    ok = false;
    output = `Lookup failed: ${err.message}`;
  }
  recall.finish(ok, output);
  logRows.forEach((row) => finishLogRow(row, ok));

  toolCallInFlight = false;
  setOrbState(connected ? "active" : "");
  if (connected) setStatus("Connected", "connected");

  if (!dc || dc.readyState !== "open") return;

  // The result supersedes any narration still going. The cancelled
  // response still emits response.done, which releases the queued
  // response.create below — so the answer starts right after the cut.
  silenceFiller();
  if (ok && voiceOn) answersToShow.push(output);

  dc.send(
    JSON.stringify({
      type: "conversation.item.create",
      item: {
        type: "function_call_output",
        call_id: callId,
        output: JSON.stringify({ result: output }),
      },
    })
  );
  requestResponse();
}

// response.output_audio_transcript.delta chunks aren't paced to match the
// audio's actual playback speed, so dumping each delta straight into
// .textContent could land well ahead of or behind the voice depending on
// how fast a given response happens to generate — a fixed guessed rate
// (tried 2 different ones) got one direction wrong each time. Self-adjusting
// instead: reveal at a brisk fixed pace normally, but if incoming text is
// piling up faster than that (backlog growing), reveal more per tick to
// catch up — bounds the worst-case lag instead of drifting arbitrarily far
// behind regardless of the true rate for this particular response/voice.
const TYPEWRITER_TICK_MS = 50; // midpoint between the 70ms/char try (too slow) and 30ms (too fast)
const TYPEWRITER_CATCHUP_CHARS = 40; // backlog beyond this starts revealing >1 char/tick
function typewriterAppend(bubble, text) {
  bubble._twQueue = (bubble._twQueue ?? "") + text;
  if (bubble._twTimer) return; // already draining the queue
  bubble._twTimer = setInterval(() => {
    if (!bubble._twQueue) {
      clearInterval(bubble._twTimer);
      bubble._twTimer = null;
      return;
    }
    const chunkSize = Math.max(1, Math.ceil(bubble._twQueue.length / TYPEWRITER_CATCHUP_CHARS));
    bubble.textContent += bubble._twQueue.slice(0, chunkSize);
    bubble._twQueue = bubble._twQueue.slice(chunkSize);
    scrollTranscriptToBottom();
  }, TYPEWRITER_TICK_MS);
}

function failureText(error) {
  if (/insufficient_quota|credit/.test(`${error?.type} ${error?.code} ${error?.message}`)) {
    return "She can't answer: the OpenAI account is out of credits. Add credits at platform.openai.com → Billing.";
  }
  return `She couldn't answer: ${error?.message ?? "unknown error at OpenAI"}`;
}

function handleServerEvent(raw) {
  let event;
  try {
    event = JSON.parse(raw);
  } catch {
    return;
  }

  if (DEBUG) {
    console.log(`[EVT ${performance.now().toFixed(0)}ms]`, event.type, "response:", event.response?.id ?? event.response_id ?? "-");
  }

  switch (event.type) {
    // Fired when the model's spoken audio actually starts/stops playing —
    // distinct from response.done, which marks generation finishing, not
    // playback (the audio track can still be draining its buffer after).
    case "output_audio_buffer.started":
      // A cancelled response can still have flushed its first audio chunk.
      if (silencedResponses.has(event.response_id)) {
        dc.send(JSON.stringify({ type: "output_audio_buffer.clear" }));
        break;
      }
      audioPlaying = true;
      playingResponseId = event.response_id ?? null;
      startSpeakingAnalysis();
      break;
    case "output_audio_buffer.stopped":
      if (event.response_id) playedOut.add(event.response_id);
    // falls through
    case "output_audio_buffer.cleared": // cleared on interruption/barge-in
      audioPlaying = false;
      playingResponseId = null;
      stopSpeakingAnalysis();
      break;

    // VAD fires this the instant it detects the user starting to talk —
    // long before transcription (a separate, slower pipeline) finishes.
    // Reserve the bubble's slot here so it lands in true chronological
    // order; content backfills whenever the transcript actually arrives.
    case "input_audio_buffer.speech_started":
      pendingUserBubbles.push(addUserMessage("…"));
      pendingUserBubbles.at(-1)._turn = startTurn();
      bumpTurns();
      break;

    // Requires audio.input.transcription set in the session config
    // (openai_realtime.py) — without it this event never fires. Transcripts
    // complete in the same order their turns started, so the oldest pending
    // placeholder is always the right one to fill — no id matching needed.
    case "conversation.item.input_audio_transcription.completed": {
      if (!event.transcript) break;
      const bubble = pendingUserBubbles.shift();
      if (bubble) bubble.textContent = event.transcript;
      else addUserMessage(event.transcript); // fallback: nothing pending
      if (bubble?._turn) {
        bubble._turn.said = event.transcript;
        bubble._turn.resolveHeard();
        reportTurn(bubble._turn); // often lands after her reply was reported
      }
      scrollTranscriptToBottom();
      break;
    }

    // Fires the instant the model starts generating a reply — reserve the
    // bubble here (before any audio/text exists yet) so it lands in the
    // right chronological slot regardless of how long generation takes.
    case "response.created":
      responseActive = true; // also covers responses VAD starts on its own
      activeResponseId = event.response.id;
      if (cancelNextResponse) {
        cancelNextResponse = false;
        silencedResponses.add(event.response.id);
        dc.send(JSON.stringify({ type: "response.cancel", response_id: event.response.id }));
        break; // no bubble — she never says it
      }
      responseBubbles.set(event.response.id, addAssistantMessage());
      responseBubbles.get(event.response.id)._turn = currentTurn;
      if (narrationRequested) {
        narrationRequested = false;
        fillerBubbles.set(event.response.id, responseBubbles.get(event.response.id));
      } else {
        responseBubbles.get(event.response.id)._answer = answersToShow.splice(0).join("\n\n");
      }
      break;

    // Text version of what the assistant is speaking, streamed incrementally
    // into the bubble reserved by response.created.
    case "response.output_audio_transcript.delta": {
      if (silencedResponses.has(event.response_id)) break;
      let bubble = responseBubbles.get(event.response_id);
      if (!bubble) {
        bubble = addAssistantMessage(); // fallback: response.created never seen
        responseBubbles.set(event.response_id, bubble);
      }
      bubble._spoken = (bubble._spoken ?? "") + event.delta;
      if (!bubble._answer) typewriterAppend(bubble, event.delta);
      else if (!bubble._source) appendWritten(bubble, bubble._answer);
      break;
    }
    // Same reply with voice off: written text instead of a transcript.
    case "response.output_text.delta": {
      if (silencedResponses.has(event.response_id)) break;
      let bubble = responseBubbles.get(event.response_id);
      if (!bubble) {
        bubble = addAssistantMessage();
        responseBubbles.set(event.response_id, bubble);
      }
      appendWritten(bubble, event.delta);
      break;
    }
    case "response.done": {
      // Safety net: if the buffer events above never fired for some reason,
      // don't leave the orb stuck showing "speaking" forever.
      if (aiOrb.classList.contains("speaking")) stopSpeakingAnalysis();

      // A response whose only output is a function call never produces any
      // spoken transcript, so the bubble reserved at response.created would
      // sit there with the typing dots bouncing forever. Drop reservations
      // that never received a word.
      const reserved = responseBubbles.get(event.response?.id);
      const output = event.response?.output ?? [];
      const looksUpAgain = output.some((item) => item.type === "function_call");
      const failure = event.response?.status === "failed" ? failureText(event.response.status_details?.error) : "";
      if (reserved) {
        if (reserved._answer && looksUpAgain) {
          // Not the reply yet, only words on the way to another lookup: the
          // answer waits for the next one.
          answersToShow.unshift(reserved._answer);
          reserved._source = "";
          reserved.classList.remove("md");
          reserved.textContent = reserved._spoken ?? "";
        } else if (reserved._answer && !reserved._source) {
          appendWritten(reserved, reserved._answer); // she never got to speak it; it still shows
        }
        if (!reserved.textContent && !reserved._twQueue) {
          if (reserved._twTimer) clearInterval(reserved._twTimer);
          reserved._wrap?.remove();
        }
        responseBubbles.delete(event.response.id);
        const assistant = reserved._spoken || reserved._source || "";
        if (failure || (assistant && !looksUpAgain)) reportTurn(reserved._turn, { assistant, error: failure });
      }
      // Without this a failed reply is just silence. Stays on screen.
      if (failure) addSystemLine(failure, "error");

      responseActive = false;
      activeResponseId = null;
      if (responseQueued) {
        responseQueued = false;
        requestResponse();
      }

      for (const item of output) {
        if (item.type === "function_call") {
          // Whatever this response said aloud before calling the tool
          // ("let me check...") is filler too.
          if (reserved) fillerBubbles.set(event.response.id, reserved);
          handleFunctionCall(item.name, item.call_id, item.arguments, reserved?._turn ?? currentTurn);
        }
      }
      break;
    }
    case "error":
      // A VAD-started response can still slip in between our claim and the
      // server receiving the create — retry once that response finishes.
      if (event.error?.code === "conversation_already_has_active_response") {
        responseQueued = true;
        break;
      }
      // silenceFiller() can race the narration finishing on its own —
      // nothing left to cancel is fine, not an error worth showing.
      if (event.error?.code === "response_cancel_not_active") break;
      scheduleFade(addSystemLine(event.error?.message ?? "Unknown realtime error", "error"));
      break;
    default:
      break;
  }
}

// withMic=false starts without the microphone (no permission prompt). The
// audio line is still negotiated both ways, so the mic switch can plug a
// track into it later without a new connection.
async function connect({ withMic = micWanted } = {}) {
  connectBtn.disabled = true;
  micBtn.disabled = true; // its choice is already taken; back once the line is open
  setStatus("Connecting…", "connecting");
  setOrbState("connecting");

  try {
    sessionId = crypto.randomUUID();
    metaSession.textContent = sessionId;
    const ephemeralKey = await fetchEphemeralKey();

    pc = new RTCPeerConnection();
    pc.ontrack = (e) => {
      remoteAudio.srcObject = e.streams[0];
      setupAudioAnalyser(e.streams[0]);
    };

    micSender = pc.addTransceiver("audio", { direction: "sendrecv" }).sender;
    if (withMic) await attachMic();
    else metaMic.textContent = "Off";
    micLive = withMic;

    dc = pc.createDataChannel("oai-events");
    dc.addEventListener("message", (e) => handleServerEvent(e.data));
    dc.addEventListener("open", () => {
      connected = true;
      connectedAt = Date.now();
      refreshUptime();
      uptimeTimer = setInterval(refreshUptime, 1000);
      setStatus("Connected", "connected");
      setOrbState("active");
      connectLabel.textContent = "End session";
      connectBtn.classList.remove("btn-primary");
      connectBtn.classList.add("btn-danger");
      connectBtn.disabled = false;
      micBtn.disabled = false;
      applyOutputMode();
      refreshSwitches();
      if (withMic) scheduleFade(addSystemLine("Connected. Start talking."));
      if (pendingTypedText) {
        sendTypedMessage(pendingTypedText);
        pendingTypedText = null;
      }
    });
    dc.addEventListener("close", () => {
      if (connected) disconnect();
    });

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);

    const sdpResponse = await fetch("https://api.openai.com/v1/realtime/calls", {
      method: "POST",
      body: offer.sdp,
      headers: {
        Authorization: `Bearer ${ephemeralKey}`,
        "Content-Type": "application/sdp",
      },
    });
    if (!sdpResponse.ok) {
      const { error } = await sdpResponse.json().catch(() => ({}));
      throw new Error(failureText(error ?? { message: `connection refused (${sdpResponse.status})` }));
    }

    await pc.setRemoteDescription({
      type: "answer",
      sdp: await sdpResponse.text(),
    });
  } catch (err) {
    setStatus("Not connected", "error");
    addSystemLine(err.message, "error");
    cleanup();
    connectBtn.disabled = false;
  }
}

function cleanup() {
  connected = false;
  toolCallInFlight = false;
  responseActive = false;
  responseQueued = false;
  narrationRequested = false;
  activeResponseId = null;
  audioPlaying = false;
  playingResponseId = null;
  fillerBubbles.clear();
  playedOut.clear();
  cancelNextResponse = false;
  silencedResponses.clear();
  pendingTypedText = null;
  if (dc) dc.close();
  if (pc) pc.close();
  if (micStream) micStream.getTracks().forEach((t) => t.stop());
  stopMicLevel();
  if (speakingRaf) cancelAnimationFrame(speakingRaf);
  if (audioCtx) audioCtx.close();
  if (uptimeTimer) clearInterval(uptimeTimer);
  dc = null;
  pc = null;
  micStream = null;
  micSender = null;
  micLive = false;
  audioCtx = null;
  analyser = null;
  levelData = null;
  speakingRaf = null;
  uptimeTimer = null;
  connectedAt = 0;
  pendingUserBubbles.length = 0;
  responseBubbles.clear();
  answersToShow.length = 0;
  currentTurn = null;
  refreshUptime();
  metaMic.textContent = "—";
  micBtn.disabled = false;
  refreshSwitches();
  setOrbState("");
}

function disconnect() {
  cleanup();
  setStatus("Idle", "");
  connectLabel.textContent = "Connect";
  connectBtn.classList.remove("btn-danger");
  connectBtn.classList.add("btn-primary");
  connectBtn.disabled = false;
  scheduleFade(addSystemLine("Disconnected."));
}

connectBtn.addEventListener("click", () => {
  if (connected) {
    disconnect();
  } else {
    connect();
  }
});

// Typed turns go into the same Realtime conversation as spoken ones — a
// user message item plus a response request — so she answers out loud,
// with the same memory and the same tool.
// The composer is always usable: typing while disconnected opens a
// text-only session (no microphone) and sends the message once it's up.
let pendingTypedText = null;

function sendTypedMessage(text) {
  dc.send(
    JSON.stringify({
      type: "conversation.item.create",
      item: { type: "message", role: "user", content: [{ type: "input_text", text }] },
    })
  );
  addUserMessage(text);
  startTurn(text);
  bumpTurns();
  scrollTranscriptToBottom();
  requestResponse();
}

composer.addEventListener("submit", (e) => {
  e.preventDefault();
  const text = composerInput.value.trim();
  if (!text) return;
  composerInput.value = "";
  if (dc && dc.readyState === "open") {
    sendTypedMessage(text);
  } else {
    pendingTypedText = text; // sent by the data channel's open handler
    if (!pc) connect({ withMic: false });
  }
});

micBtn.addEventListener("click", async () => {
  if (!connected) {
    micWanted = !micWanted;
    refreshSwitches();
    return;
  }
  const turnOn = !micLive;
  if (turnOn && !micStream) {
    // Session started by typing: the browser asks for the microphone now.
    micBtn.disabled = true;
    try {
      await attachMic();
    } catch (err) {
      scheduleFade(addSystemLine(`Microphone: ${err.message}`, "error"));
      return;
    } finally {
      micBtn.disabled = false;
    }
    if (!connected) return; // session ended while the browser was asking
  }
  // Off sends silence rather than dropping the track, so a sentence cut in
  // half still ends for the server's voice detection.
  micStream?.getTracks().forEach((t) => (t.enabled = turnOn));
  micLive = turnOn;
  micWanted = turnOn;
  refreshSwitches();
});

voiceBtn.addEventListener("click", () => {
  voiceOn = !voiceOn;
  localStorage.setItem("mnemosyne-voice", voiceOn ? "on" : "off");
  applyOutputMode();
  refreshSwitches();
});

refreshUptime();
applyOutputMode();
refreshSwitches();
