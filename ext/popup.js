// ── Settings ──────────────────────────────────────────────────────────────────
// Host defaults to 127.0.0.1 (the tracker on this machine). Point it at the
// tracker's LAN address — or at the always-on inbox — to sync from a device that
// isn't the one running Konseki. Both speak the same paths and the same token.
const hostEl   = document.getElementById("host");
const portEl   = document.getElementById("port");
const tokenEl  = document.getElementById("token");
const deviceEl = document.getElementById("device");
const saveBtn  = document.getElementById("save");
const statusEl = document.getElementById("status");
const rolloverHintEl = document.getElementById("rollover-hint");

const DEFAULT_HOST = "127.0.0.1";

const FALLBACK_ACTIVITY_TYPES = ["Listening", "Reading", "Speaking", "Vocabulary", "Other"];

function populateActivitySelect(types) {
  const prev = activitySelect.value;
  activitySelect.innerHTML = "";
  for (const t of types) {
    const opt = document.createElement("option");
    opt.value = opt.textContent = t;
    activitySelect.appendChild(opt);
  }
  // Restore previous selection if still present
  if ([...activitySelect.options].some(o => o.value === prev)) {
    activitySelect.value = prev;
  }
}

async function fetchActivityTypes() {
  const cfg   = await browser.storage.local.get(["host", "port", "token"]);
  const host  = (cfg.host || "").trim() || DEFAULT_HOST;
  const port  = cfg.port  || 18463;
  const token = (cfg.token || "").trim();
  if (!token) return;
  try {
    const resp  = await fetch(`http://${host}:${port}/activity-types`, {
      headers: { "X-Tracker-Token": token },
    });
    if (resp.ok) {
      const types = await resp.json();
      if (Array.isArray(types) && types.length) populateActivitySelect(types);
    }
  } catch {
    // Tracker not running — keep fallback list
  }
}

browser.storage.local.get(["host", "port", "token", "deviceName"]).then(cfg => {
  hostEl.value   = cfg.host  || DEFAULT_HOST;
  portEl.value   = cfg.port  || 18463;
  tokenEl.value  = cfg.token || "";
  deviceEl.value = cfg.deviceName || "";
});

// The rollover hour is fetched from whichever host this device points at, never
// typed here — one source of truth, in the tracker's Settings. It's shown
// read-only because a stale copy is otherwise invisible: it silently files
// late-night viewing under the wrong logical day, and looks like nothing at all.
function showRolloverHint() {
  browser.storage.local.get(["rolloverHour"]).then(cfg => {
    const rh = parseInt(cfg.rolloverHour, 10);
    rolloverHintEl.textContent = Number.isFinite(rh)
      ? `Day rolls over at ${rh}:00 (from the tracker).`
      : "Day rollover not fetched yet — save a token and give it a minute.";
  });
}
showRolloverHint();

saveBtn.addEventListener("click", async () => {
  const host   = hostEl.value.trim() || DEFAULT_HOST;
  const port   = parseInt(portEl.value) || 18463;
  const token  = tokenEl.value.trim();
  const device = deviceEl.value.trim();

  if (!token) {
    statusEl.textContent = "Token cannot be empty.";
    statusEl.className   = "err";
    return;
  }
  if (port < 1024 || port > 65535) {
    statusEl.textContent = "Port must be between 1024 and 65535.";
    statusEl.className   = "err";
    return;
  }
  // Hostname or IP only — a pasted "http://host:port" would produce a URL like
  // http://http://host:port/import that fails with a confusing network error.
  if (/[:/\\ ]/.test(host)) {
    statusEl.textContent = "Host must be a bare name or IP (no http://, no port).";
    statusEl.className   = "err";
    return;
  }
  // The name is embedded in a `youtube:<device>:<date>` key, so keep it to
  // characters that stay readable in the row it produces.
  if (device && !/^[A-Za-z0-9_-]+$/.test(device)) {
    statusEl.textContent = "Device name: letters, numbers, dashes and underscores only.";
    statusEl.className   = "err";
    return;
  }

  await browser.storage.local.set({ host, port, token, deviceName: device });
  browser.action.setBadgeText({ text: "" });
  statusEl.textContent = "Saved.";
  statusEl.className   = "ok";

  // Dismiss the "paste your token" / "no token set" prompt if it's showing
  if (timerStatus.classList.contains("err") && /token/i.test(timerStatus.textContent)) {
    timerStatus.textContent = "";
    timerStatus.className   = "";
  }

  fetchActivityTypes();
  showRolloverHint();
  setTimeout(() => { statusEl.textContent = ""; }, 2000);
});

// ── Stopwatch ─────────────────────────────────────────────────────────────────
const swLabel        = document.getElementById("sw-label");
const timerDisplay   = document.getElementById("timer-display");
const activitySelect = document.getElementById("activity-select");
const pauseBtn       = document.getElementById("pause-btn");
const startStopBtn   = document.getElementById("start-stop-btn");
const timerStatus    = document.getElementById("timer-status");
const modeSeg            = document.getElementById("mode-seg");
const modeBtns           = Array.from(modeSeg.querySelectorAll(".seg-btn"));
const discardBtn         = document.getElementById("discard-btn");
const discardRow         = document.getElementById("discard-row");

function getSelectedMode() {
  return modeSeg.querySelector(".seg-btn.active")?.dataset.mode || "video";
}

modeBtns.forEach(btn => {
  btn.addEventListener("click", async () => {
    if (btn.disabled || btn.classList.contains("active")) return;
    const newMode = btn.dataset.mode;
    modeBtns.forEach(b => b.classList.remove("active"));
    btn.classList.add("active");

    // While a session is paused, persist the change so Resume picks up the new mode
    // and adjust the side-channels (audible listener flag, media-listener injection).
    const cfg = await browser.storage.local.get(["timerPaused", "timerTabId"]);
    if (!cfg.timerPaused) return;

    await browser.storage.local.set({ timerMode: newMode });
    if (newMode === "audio") {
      await browser.storage.local.set({ timerAudioDetect: true });
    } else {
      await browser.storage.local.remove("timerAudioDetect");
    }
    if (newMode === "video" && cfg.timerTabId) {
      try { await browser.scripting.executeScript({ target: { tabId: cfg.timerTabId }, files: ["media-listener.js"] }); } catch {}
    }
  });
});

let timerInterval = null;
let discardConfirmTimeout = null;

function resetDiscardBtn() {
  clearTimeout(discardConfirmTimeout);
  discardConfirmTimeout = null;
  discardBtn.dataset.confirming = "";
  discardBtn.classList.remove("confirm");
  discardBtn.textContent = "Discard";
}

function formatTime(totalSeconds) {
  const h = Math.floor(totalSeconds / 3600);
  const m = Math.floor((totalSeconds % 3600) / 60);
  const s = totalSeconds % 60;
  return [h, m, s].map(v => String(v).padStart(2, "0")).join(":");
}

// Every key a live session owns. Discard and a successful Log both wipe exactly
// this set; keeping one list means the two can't drift apart and strand a key
// that would resurrect a dead session.
const TIMER_STATE_KEYS = [
  "timerRunning", "timerPaused", "timerWaiting", "timerStart", "timerElapsed",
  "timerActivity", "timerAutoPaused", "timerAudioDetect", "timerTabId",
  "timerMode", "timerRecovered", "timerLastTick", "timerClientId",
];

function clearTimerState() {
  return browser.storage.local.remove(TIMER_STATE_KEYS);
}

// Idempotency key for /log-manual. A stopwatch session has no natural key on the
// server — two separate 30-minute sessions on one day look identical to one sent
// twice — so this is the only thing that lets a retry be distinguished from a
// second session.
//
// It MUST be minted once per session and persisted: generating one per request
// would give every retry a new id and buy nothing. Equally it must never be
// reused across sessions, or the server silently drops the second one.
function newClientId() {
  if (globalThis.crypto?.randomUUID) return crypto.randomUUID();
  return `k-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
}

function getElapsed(cfg) {
  const base = cfg.timerElapsed || 0;
  if (cfg.timerRunning && cfg.timerStart) {
    return base + Math.floor((Date.now() - cfg.timerStart) / 1000);
  }
  return base;
}

function tick(cfg) {
  timerDisplay.textContent = formatTime(getElapsed(cfg));
}

function applyState(cfg) {
  clearInterval(timerInterval);
  timerInterval = null;

  const active   = cfg.timerRunning || cfg.timerPaused || cfg.timerWaiting;
  const lockMode = cfg.timerRunning || cfg.timerWaiting;  // mode is editable while paused

  // Name the running session in the heading. Read off the select rather than
  // cfg.timerActivity: the select already holds the session's activity and is
  // disabled while one is live, and the storage listener that re-runs this
  // doesn't fetch timerActivity.
  if (swLabel) {
    swLabel.textContent = active ? `Stopwatch — ${activitySelect.value}` : "Stopwatch";
  }
  modeBtns.forEach(b => { b.disabled = !!lockMode; });
  if (active && cfg.timerMode) {
    modeBtns.forEach(b => b.classList.toggle("active", b.dataset.mode === cfg.timerMode));
  }
  discardRow.style.display = active ? "" : "none";
  if (!active) resetDiscardBtn();

  if (cfg.timerRunning) {
    // Running
    timerDisplay.classList.remove("paused");
    timerDisplay.classList.add("running");
    pauseBtn.textContent = "Pause";
    pauseBtn.style.display = "";
    startStopBtn.textContent = "Log";
    startStopBtn.className = "stop-btn";
    activitySelect.disabled = true;
    tick(cfg);
    timerInterval = setInterval(() => tick(cfg), 1000);

  } else if (cfg.timerPaused) {
    // Paused (or recovered from a closed/crashed browser)
    timerDisplay.classList.remove("running");
    timerDisplay.classList.add("paused");
    pauseBtn.textContent = "Resume";
    pauseBtn.style.display = cfg.timerRecovered ? "none" : "";
    startStopBtn.textContent = "Log";
    startStopBtn.className = "stop-btn";
    activitySelect.disabled = true;
    timerDisplay.textContent = formatTime(cfg.timerElapsed || 0);
    if (cfg.timerRecovered) {
      timerStatus.textContent = "Recovered session — log or discard?";
      timerStatus.className   = "";
    }

  } else if (cfg.timerWaiting) {
    // Armed — waiting for first play event
    timerDisplay.classList.remove("running", "paused");
    timerDisplay.textContent = formatTime(cfg.timerElapsed || 0);
    pauseBtn.style.display = "none";
    startStopBtn.textContent = "Log";
    startStopBtn.className = "stop-btn";
    activitySelect.disabled = true;
    timerStatus.textContent = "Waiting for playback…";
    timerStatus.className   = "";

  } else {
    // Idle
    timerDisplay.classList.remove("running", "paused");
    timerDisplay.textContent = "00:00:00";
    pauseBtn.style.display = "none";
    startStopBtn.textContent = "Start";
    startStopBtn.className = "";
    activitySelect.disabled = false;
    timerStatus.textContent = "";
  }
}

// Restore state and fetch activity types when popup opens
browser.storage.local.get(
  ["timerRunning", "timerPaused", "timerWaiting", "timerStart", "timerElapsed", "timerActivity", "timerMode", "timerRecovered", "token"]
).then(cfg => {
  if (cfg.timerActivity) activitySelect.value = cfg.timerActivity;
  applyState(cfg);
  if (!(cfg.token || "").trim()) {
    timerStatus.textContent = "Paste your token in Extension Settings below.";
    timerStatus.className   = "err";
  }
});

// Keep popup in sync when background.js mutates timer state (e.g. audio detect pause)
const TIMER_KEYS = ["timerRunning", "timerPaused", "timerWaiting", "timerStart", "timerElapsed", "timerAutoPaused", "timerRecovered", "timerMode"];
browser.storage.onChanged.addListener((changes, area) => {
  if (area !== "local") return;
  if (!TIMER_KEYS.some(k => k in changes)) return;
  browser.storage.local.get(TIMER_KEYS).then(applyState);
});

// Populate with fallback immediately, then overwrite with live list
populateActivitySelect(FALLBACK_ACTIVITY_TYPES);
fetchActivityTypes();

// ── Passive YouTube tracking (read-only) ──────────────────────────────────────
// The stopwatch above is manual and unrelated, so without this the popup looks
// idle while YouTube tracking is quietly running. The on-page chip is the live
// indicator; this is just today's total so the popup isn't silent about it.
//
// Deliberately placed here rather than at the end of the file: the `server`
// branch rewrites everything from ~line 487 down, and this region is untouched
// by it.
const ytTodayEl = document.getElementById("yt-today");
const ytRowEl   = document.getElementById("yt-row");
const ytStateEl = document.getElementById("yt-state-text");

// A credit reaches the background every FLUSH_MS (5s) while a video is actually
// playing, so anything fresher than this means it's counting right now. The
// background's timestamp resets when its event page unloads — which can only
// happen while nothing is accruing, so it reads idle exactly when it is.
const YT_LIVE_MS = 15000;

// Seconds are shown, not just minutes, so a short viewing session reads as
// something rather than "0m". Deliberately NOT smoothed: the figure is whatever
// the background actually holds, which advances in FLUSH_MS batches while a
// video plays and is exact the moment it stops. Interpolating between batches
// would look smoother but would have to give the seconds back when the page
// stops without a further credit.
function formatYtShort(total) {
  const t = Math.floor(total);
  const h = Math.floor(t / 3600);
  const m = Math.floor((t % 3600) / 60);
  const s = t % 60;
  if (h) return `${h}h ${m}m ${s}s`;
  if (m) return `${m}m ${s}s`;
  return `${s}s`;
}

async function refreshYtToday() {
  if (!ytTodayEl) return;
  try {
    const res  = await browser.runtime.sendMessage({ type: "yt-day-total" });
    const secs = (res && res.dayTotal) || 0;
    const live = !!(res && res.activeAt) && Date.now() - res.activeAt < YT_LIVE_MS;
    ytTodayEl.textContent = formatYtShort(secs);
    if (ytRowEl)   ytRowEl.classList.toggle("live", live);
    if (ytStateEl) {
      ytStateEl.textContent = live ? "Tracking now"
                            : secs > 0 ? "Idle"
                            : "Nothing yet today";
    }
  } catch {
    // The background is unreachable, which is not the same as "no viewing".
    if (ytRowEl)   ytRowEl.classList.remove("live");
    if (ytStateEl) ytStateEl.textContent = "Unavailable";
  }
}

refreshYtToday();
// Once a second, not once every five. A minutes-only figure could be five
// seconds stale without ever looking wrong; a seconds figure can't. The cost is
// a storage read in the background script, bounded by how long the popup is open.
setInterval(refreshYtToday, 1000);

// ── What counted, and taking it back ─────────────────────────────────────────
// The day's number is a single total, so when something counts that shouldn't
// have there is nothing to point at and nothing to remove. This list is that
// missing half: the background keeps a per-video ledger for today and yesterday
// (browser-local, never posted anywhere), and each entry can be taken back out.
//
// Two DISTINCT actions per entry, never folded together. Removing the time fixes
// what already happened; blocking the channel changes what happens next. A
// channel you do want can still have one video that counted by accident —
// autoplay while you were asleep — and blocking it then would be wrong.

const CACHE_KEY   = "ytChannelVerdicts";
const NAMES_KEY   = "ytChannelNames";
const NEVER       = "never";

const ytBreakdown = document.getElementById("yt-breakdown");
const ytListEl    = document.getElementById("yt-list");
const ytChannels  = document.getElementById("yt-channels");
const ytChanEl    = document.getElementById("yt-chan-list");

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls)  n.className   = cls;
  if (text) n.textContent = text;
  return n;
}

// A button that asks once before doing something irreversible. The popup has no
// dialog of its own, and window.confirm can take the popup down with it — so the
// question lives in the button, which also makes a mis-click harmless.
function confirmingBtn(label, confirmLabel, cls, onConfirm) {
  const b = el("button", "yt-act" + (cls ? " " + cls : ""), label);
  let armed = false;
  b.title = confirmLabel;
  b.addEventListener("click", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (!armed) {
      armed = true;
      b.textContent = confirmLabel;
      b.classList.add("danger");
      setTimeout(() => {
        if (!armed) return;
        armed = false;
        b.textContent = label;
      }, 4000);
      return;
    }
    b.disabled = true;
    await onConfirm();
  });
  return b;
}

function ytDayLabel(date, today) {
  if (date === today) return "Today";
  const d = new Date(today + "T00:00:00");
  d.setDate(d.getDate() - 1);
  const y = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  return date === y ? "Yesterday" : date;
}

async function setChannelRule(channelId, rule, name) {
  const got   = await browser.storage.local.get([CACHE_KEY, NAMES_KEY]);
  const cache = got[CACHE_KEY] || {};
  const names = got[NAMES_KEY] || {};
  if (rule === null) delete cache[channelId];
  else               cache[channelId] = rule;
  if (name) names[channelId] = name;
  // The content script watches this key, so an open YouTube tab picks the rule
  // up immediately rather than on its next navigation.
  await browser.storage.local.set({ [CACHE_KEY]: cache, [NAMES_KEY]: names });
}

// Rebuilding the list every second would fight with the pointer — a hovered
// button or a half-armed confirmation would be replaced under the cursor. So a
// tick only rewrites the seconds; the structure is rebuilt when the set of
// entries actually changes.
let ytListSig = null;

async function refreshYtBreakdown(force) {
  if (!ytListEl || !ytBreakdown || !ytBreakdown.open) return;
  let res;
  try {
    res = await browser.runtime.sendMessage({ type: "yt-ledger" });
  } catch {
    return;
  }
  if (!res) return;

  const days = res.days || [];
  const sig  = days.map(d => d.date + ":" + d.entries.map(e => e.videoId).join(",")).join("|");
  if (!force && sig === ytListSig) {
    for (const day of days) {
      for (const e of day.entries) {
        const n = ytListEl.querySelector(`[data-secs="${day.date}/${e.videoId}"]`);
        if (n) n.textContent = formatYtShort(e.secs || 0);
      }
    }
    return;
  }
  ytListSig = sig;
  ytListEl.textContent = "";

  const multi = days.length > 1;

  for (const day of days) {
    if (multi) ytListEl.appendChild(el("div", "yt-day-head", ytDayLabel(day.date, res.today)));
    if (!day.entries.length) {
      ytListEl.appendChild(el("div", "yt-empty", "Nothing counted."));
      continue;
    }

    for (const e of day.entries) {
      const unattributed = e.videoId === res.unattributed;
      const row  = el("div", "yt-item");
      const main = el("div", "yt-item-main");

      main.appendChild(el("div", "yt-item-title",
        unattributed ? "Unrecorded viewing"
                     : (e.title || "Untitled video")));

      const sub = unattributed
        ? "Counted before this list existed"
        : [e.channel, e.why].filter(Boolean).join(" · ");
      if (sub) main.appendChild(el("div", "yt-item-sub", sub));
      row.appendChild(main);

      const secs = el("span", "yt-item-secs", formatYtShort(e.secs || 0));
      secs.dataset.secs = `${day.date}/${e.videoId}`;
      row.appendChild(secs);

      if (e.channelId && !unattributed) {
        const block = el("button", "yt-act", "🚫");
        block.title = "Stop counting this channel, even when it is Japanese";
        block.addEventListener("click", async () => {
          block.disabled = true;
          await setChannelRule(e.channelId, NEVER, e.channel);
          await refreshYtChannels();
          if (!ytChannels.open) ytChannels.open = true;
        });
        row.appendChild(block);
      }

      row.appendChild(confirmingBtn("✕", "Remove?", "danger", async () => {
        await browser.runtime.sendMessage({
          type: "yt-remove-video", date: day.date, videoId: e.videoId,
        });
        await refreshYtToday();
        await refreshYtBreakdown(true);
      }));

      ytListEl.appendChild(row);
    }
  }

  if (!ytListEl.childNodes.length) {
    ytListEl.appendChild(el("div", "yt-empty", "Nothing counted."));
  }
}

async function refreshYtChannels() {
  if (!ytChanEl || !ytChannels.open) return;
  const got   = await browser.storage.local.get([CACHE_KEY, NAMES_KEY]);
  const cache = got[CACHE_KEY] || {};
  const names = got[NAMES_KEY] || {};
  const ids   = Object.keys(cache);

  ytChanEl.textContent = "";
  if (!ids.length) {
    ytChanEl.appendChild(el("div", "yt-empty", "No channels remembered yet."));
    return;
  }

  // Your rules first — they're the ones you came here to check.
  ids.sort((a, b) => {
    const ra = cache[a] === NEVER ? 0 : 1, rb = cache[b] === NEVER ? 0 : 1;
    if (ra !== rb) return ra - rb;
    return (names[a] || a).localeCompare(names[b] || b);
  });

  for (const id of ids) {
    const rule = cache[id];
    const row  = el("div", "yt-item");
    const main = el("div", "yt-item-main");
    main.appendChild(el("div", "yt-item-title", names[id] || id));
    // Only two values can be stored: your block, or a channel the tracker saw
    // was Japanese ("not Japanese" is never remembered — see yt-track.js).
    main.appendChild(el("div", "yt-item-sub",
      rule === NEVER ? "Never counts — your rule"
                     : "Japanese — counts when YouTube can't tell"));
    row.appendChild(main);

    if (rule === NEVER) {
      row.appendChild(el("span", "yt-tag off", "off"));
      const undo = el("button", "yt-act", "↺");
      undo.title = "Go back to deciding automatically";
      undo.addEventListener("click", async () => {
        undo.disabled = true;
        await setChannelRule(id, null);
        await refreshYtChannels();
      });
      row.appendChild(undo);
    } else {
      const block = el("button", "yt-act", "🚫");
      block.title = "Stop counting this channel, even when it is Japanese";
      block.addEventListener("click", async () => {
        block.disabled = true;
        await setChannelRule(id, NEVER);
        await refreshYtChannels();
      });
      row.appendChild(block);
      row.appendChild(confirmingBtn("✕", "Forget?", "danger", async () => {
        await setChannelRule(id, null);
        await refreshYtChannels();
      }));
    }

    ytChanEl.appendChild(row);
  }
}

// Both lists are built on open and refreshed only while open — a closed fold
// costs nothing.
if (ytBreakdown) {
  ytBreakdown.addEventListener("toggle", () => refreshYtBreakdown(true));
  setInterval(() => refreshYtBreakdown(false), 1000);
}
if (ytChannels) ytChannels.addEventListener("toggle", () => refreshYtChannels());

// ── Site access ───────────────────────────────────────────────────────────────
// Firefox MV3 treats everything in `host_permissions` as OPT-IN: listing
// youtube.com grants nothing at install, so the content script never runs and
// the tracker looks broken. Clicking the toolbar icon grants `activeTab` for
// that one tab, which is why it seems to work "sometimes" — the grant survives
// YouTube's SPA navigation (no document load) but dies on the next tab.
//
// So ask for it properly, once. Nothing else in the popup depends on the answer;
// the row simply disappears when access is held.
const YT_ORIGIN   = "https://www.youtube.com/*";
const ytPermRow   = document.getElementById("yt-perm");
const ytPermBtn   = document.getElementById("yt-perm-btn");

async function refreshYtPerm() {
  if (!ytPermRow) return;
  let granted = true;      // on error, assume granted — never nag on a false alarm
  try {
    granted = await browser.permissions.contains({ origins: [YT_ORIGIN] });
  } catch {}
  ytPermRow.style.display = granted ? "none" : "";
}

if (ytPermBtn) {
  ytPermBtn.addEventListener("click", () => {
    // request() must be called SYNCHRONOUSLY from the user gesture — awaiting
    // anything first (a storage read, a permissions.contains) spends the gesture
    // and Firefox rejects the call outright.
    browser.permissions.request({ origins: [YT_ORIGIN] })
      .then(() => refreshYtPerm())
      // Firefox usually closes the popup to show the prompt, so this often never
      // runs; the check on next open is what actually clears the row.
      .catch(() => {});
  });
}

refreshYtPerm();

// ── Pause / Resume ────────────────────────────────────────────────────────────
pauseBtn.addEventListener("click", async () => {
  const cfg = await browser.storage.local.get(
    ["timerRunning", "timerPaused", "timerStart", "timerElapsed", "timerMode", "timerTabId"]
  );

  if (cfg.timerRunning) {
    // → Pause: freeze elapsed, clear start
    const elapsed = getElapsed(cfg);
    await browser.storage.local.set({
      timerRunning: false,
      timerPaused:  true,
      timerElapsed: elapsed,
      timerStart:   null,
    });
    applyState({ timerRunning: false, timerPaused: true, timerElapsed: elapsed });
    return;
  }

  if (!cfg.timerPaused) return;

  // → Resume: behavior depends on the mode the session was started in
  const mode    = cfg.timerMode || "manual";
  let   tabId   = cfg.timerTabId;
  const elapsed = cfg.timerElapsed || 0;

  async function reinjectOverlay() {
    if (!tabId) return;
    try { await browser.scripting.executeScript({ target: { tabId }, files: ["timer-overlay.js"] }); } catch {}
  }

  async function resumeRunning() {
    const timerStart = Date.now();
    await browser.storage.local.set({
      timerRunning:    true,
      timerPaused:     false,
      timerWaiting:    false,
      timerAutoPaused: false,
      timerStart,
    });
    applyState({ timerRunning: true, timerStart, timerElapsed: elapsed });
    await reinjectOverlay();
  }

  async function resumeWaiting() {
    await browser.storage.local.set({
      timerRunning:    false,
      timerPaused:     false,
      timerWaiting:    true,
      timerAutoPaused: false,
      timerStart:      null,
    });
    applyState({ timerWaiting: true, timerElapsed: elapsed });
    await reinjectOverlay();
  }

  if (mode === "manual") {
    await resumeRunning();
    return;
  }

  if (mode === "audio") {
    let audible = false;
    if (tabId) {
      try {
        const tab = await browser.tabs.get(tabId);
        audible = tab?.audible || false;
      } catch {}
    }
    if (audible) await resumeRunning();
    else         await resumeWaiting();
    return;
  }

  // mode === "video": re-probe the page for an actively playing media element.
  // Re-query the active tab — the user may have moved to a different tab while
  // paused (e.g. opened a new video), and we want to track *that* one now.
  try {
    const [tab] = await browser.tabs.query({ active: true, currentWindow: true });
    if (tab?.id) tabId = tab.id;
  } catch {}
  if (tabId && tabId !== cfg.timerTabId) {
    await browser.storage.local.set({ timerTabId: tabId });
  }
  if (tabId) {
    try { await browser.scripting.executeScript({ target: { tabId }, files: ["media-listener.js"] }); } catch {}
  }
  let videoState = { found: false, playing: false };
  if (tabId) {
    try {
      const check = await browser.scripting.executeScript({
        target: { tabId },
        func: () => {
          const els = Array.from(document.querySelectorAll("video, audio"));
          return {
            found:   els.length > 0,
            playing: els.some(el => !el.paused && !el.ended && el.readyState > 2),
          };
        },
      });
      videoState = check?.[0]?.result ?? videoState;
    } catch {}
  }

  if (videoState.playing) await resumeRunning();
  else                    await resumeWaiting();
});

// ── Discard ───────────────────────────────────────────────────────────────────
discardBtn.addEventListener("click", async () => {
  const cfg = await browser.storage.local.get(
    ["timerRunning", "timerPaused", "timerWaiting", "timerStart", "timerElapsed"]
  );
  const elapsed = getElapsed(cfg);
  const trivial = elapsed <= 30;
  const confirming = discardBtn.dataset.confirming === "1";

  if (trivial || confirming) {
    resetDiscardBtn();
    timerStatus.onclick = null;
    await clearTimerState();
    applyState({});
    if (elapsed >= 1) {
      timerStatus.textContent = `Discarded ${formatTime(elapsed)}.`;
      timerStatus.className   = "ok";
      setTimeout(() => { timerStatus.textContent = ""; }, 2500);
    }
    return;
  }

  // First click on a non-trivial session — request confirmation
  discardBtn.dataset.confirming = "1";
  discardBtn.classList.add("confirm");
  discardBtn.textContent = `Discard ${formatTime(elapsed)}?`;
  discardConfirmTimeout = setTimeout(resetDiscardBtn, 4000);
});

// ── Start / Log ───────────────────────────────────────────────────────────────
startStopBtn.addEventListener("click", async () => {
  const cfg = await browser.storage.local.get(
    ["timerRunning", "timerPaused", "timerWaiting", "timerStart", "timerElapsed",
     "timerMode", "timerClientId", "host", "port", "token"]
  );

  if (!cfg.timerRunning && !cfg.timerPaused && !cfg.timerWaiting) {
    // → Start
    const activity = activitySelect.value;

    async function startRunning(tabId, mode) {
      const timerStart = Date.now();
      await browser.storage.local.set({
        timerRunning: true, timerPaused: false,
        timerStart, timerElapsed: 0, timerActivity: activity,
        timerMode: mode, timerTabId: tabId ?? null,
      });
      applyState({ timerRunning: true, timerStart, timerElapsed: 0 });
      if (tabId) {
        try { await browser.scripting.executeScript({ target: { tabId }, files: ["timer-overlay.js"] }); } catch {}
      }
    }

    async function startWaiting(tabId, mode) {
      await browser.storage.local.set({
        timerWaiting: true, timerRunning: false,
        timerPaused: false, timerElapsed: 0, timerActivity: activity,
        timerMode: mode, timerTabId: tabId ?? null,
      });
      applyState({ timerWaiting: true, timerElapsed: 0 });
      try { await browser.scripting.executeScript({ target: { tabId }, files: ["timer-overlay.js"] }); } catch {}
    }

    // Get current tab id (best-effort)
    let tabId = null;
    try {
      const [tab] = await browser.tabs.query({ active: true, currentWindow: true });
      tabId = tab?.id ?? null;
    } catch {}

    const mode = getSelectedMode();

    // Manual mode — skip detection entirely
    if (mode === "manual") {
      await startRunning(tabId, "manual");
      return;
    }

    // Audio mode — watch tab audible state instead of video elements
    if (mode === "audio" && tabId) {
      let currentlyAudible = false;
      try {
        const [tab] = await browser.tabs.query({ active: true, currentWindow: true });
        currentlyAudible = tab?.audible || false;
      } catch {}
      await browser.storage.local.set({ timerAudioDetect: true });
      if (currentlyAudible) {
        await startRunning(tabId, "audio");
      } else {
        await startWaiting(tabId, "audio");
      }
      return;
    }

    // Inject listener (best-effort — failures don't block detection)
    if (tabId) {
      try { await browser.scripting.executeScript({ target: { tabId }, files: ["media-listener.js"] }); } catch {}
    }

    // Detect video state: exists? already playing?
    let videoState = { found: false, playing: false };
    if (tabId) {
      try {
        const check = await browser.scripting.executeScript({
          target: { tabId },
          func: () => {
            const els = Array.from(document.querySelectorAll("video, audio"));
            return {
              found:   els.length > 0,
              playing: els.some(el => !el.paused && !el.ended && el.readyState > 2),
            };
          },
        });
        videoState = check?.[0]?.result ?? videoState;
      } catch {}
    }

    if (videoState.playing) {
      // Video already playing — start ticking immediately
      await startRunning(tabId, "video");
    } else if (videoState.found) {
      // Video exists but paused — wait for play event
      await startWaiting(tabId, "video");
    } else {
      // No video found — suggest audio mode (catches Web Audio / iframe / DRM cases
      // that the <video>/<audio> selector misses)
      timerStatus.textContent = "No video detected! Try audio mode?";
      timerStatus.className   = "prompt";
      timerStatus.onclick = async () => {
        timerStatus.onclick     = null;
        timerStatus.className   = "";
        timerStatus.textContent = "";
        modeBtns.forEach(b => b.classList.toggle("active", b.dataset.mode === "audio"));
        let currentlyAudible = false;
        if (tabId) {
          try {
            const tab = await browser.tabs.get(tabId);
            currentlyAudible = tab?.audible || false;
          } catch {}
        }
        await browser.storage.local.set({ timerAudioDetect: true });
        if (currentlyAudible) await startRunning(tabId, "audio");
        else                  await startWaiting(tabId, "audio");
      };
    }
    return;
  }

  // → Stop (from running, paused, or waiting)
  //
  // ORDER MATTERS: freeze, POST, and only discard the session once the server
  // has actually taken it. The old order cleared the timer FIRST and posted
  // after, so any failed post — tracker closed, wifi down, the always-on inbox
  // rebooting — destroyed the session with nothing to retry from. The elapsed
  // time existed only in storage we'd already deleted.
  timerStatus.onclick = null;
  const elapsed  = getElapsed(cfg);
  const activity = activitySelect.value;

  if (elapsed < 1) {                       // nothing worth keeping
    await clearTimerState();
    applyState({});
    return;
  }

  // Reuse the id from a previous failed attempt if there is one — that is what
  // makes the retry a retry rather than a second session.
  const clientId = cfg.timerClientId || newClientId();

  // Freeze into the paused state before going near the network. This stops the
  // clock at the instant Log was pressed (so a retry logs the same duration, not
  // a longer one) and means a popup closed mid-request leaves a recoverable
  // session rather than a running timer or a hole.
  async function freeze() {
    const frozen = {
      timerRunning: false, timerWaiting: false, timerAutoPaused: false,
      timerPaused: true, timerStart: null,
      timerElapsed: elapsed, timerActivity: activity,
      timerMode: cfg.timerMode || "manual",
      timerClientId: clientId,
    };
    await browser.storage.local.set(frozen);
    // timerRecovered would make applyState overwrite our status text, and this
    // session isn't "recovered" — it was just logged by hand.
    await browser.storage.local.remove("timerRecovered");
    applyState(frozen);
  }

  const host  = (cfg.host || "").trim() || "127.0.0.1";
  const port  = cfg.port  || 18463;
  const token = cfg.token || "";

  if (!token) {
    await freeze();
    timerStatus.textContent = "No token set — configure below, then press Log.";
    timerStatus.className   = "err";
    return;
  }

  await freeze();
  startStopBtn.disabled   = true;
  timerStatus.textContent = "Logging…";
  timerStatus.className   = "";

  // Don't sit on "Logging…" indefinitely if the host black-holes packets
  // (a refused connection fails instantly; an unreachable IP would not).
  const abort = new AbortController();
  const abortTimer = setTimeout(() => abort.abort(), 10000);

  let failure = "Couldn't reach the tracker — press Log to retry.";
  try {
    const resp = await fetch(`http://${host}:${port}/log-manual`, {
      method:  "POST",
      signal:  abort.signal,
      headers: {
        "Content-Type":    "application/json",
        "X-Tracker-Token": token,
      },
      body: JSON.stringify({
        activity_type: activity,
        time_seconds:  elapsed,
        // Pins the logical day at capture time. Without it, a session finished
        // at 01:00 that sits in the always-on inbox until morning would be dated
        // by whenever the tracker drained it, not by when you actually read.
        captured_at:   new Date().toISOString(),
        // Stable across retries — see newClientId().
        client_id:     clientId,
      }),
    });

    if (resp.ok) {
      // /log-manual answers 200 with {ok:true, error:"..."} for a rejected
      // payload, so the status code alone isn't proof it was stored.
      let body = {};
      try { body = await resp.json(); } catch {}
      if (!body.error) {
        await clearTimerState();
        applyState({});
        timerStatus.textContent = `Logged ${formatTime(elapsed)} of ${activity}`;
        timerStatus.className   = "ok";
        setTimeout(() => { timerStatus.textContent = ""; }, 4000);
        return;
      }
      failure = body.error;               // retrying won't help; Discard will
    } else if (resp.status === 403) {
      failure = "Rejected — check the token below.";
    } else {
      failure = `Tracker returned ${resp.status} — press Log to retry.`;
    }
  } catch {
    // Network error or the 10s abort. The session is still frozen in storage.
  } finally {
    clearTimeout(abortTimer);
    startStopBtn.disabled = false;
  }

  // If the server actually stored the session and only the response was lost —
  // most likely via the 10s abort above firing against a slow-but-working host —
  // the retry carries the same client_id and is discarded server-side instead of
  // logged twice.
  timerStatus.textContent = failure;
  timerStatus.className   = "err";
});
