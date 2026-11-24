// Injected into the active tab on Start. Shows a live timer in the corner.
// Guards against double-injection.
if (!window.__immersionOverlayActive) {
  window.__immersionOverlayActive = true;

  // Konseki's Dark theme — src/ui.css :root, the same values popup.html copies.
  // Deliberately identical to the YouTube chip in yt-track.js: same palette,
  // same dot, same type, so change both together. tests/verify_popup.js checks
  // these against ui.css. Kept inside the guard: this file is re-injected on
  // resume, and a top-level const would throw on the second injection.
  const CHIP_COLORS = {
    card:    "#141518",
    grid:    "#24262B",
    text:    "#E7E8EB",
    dim:     "#8C9099",
    muted:   "#5D616A",
    success: "#6FCFAE",
    warn:    "#E9A86F",
    accent:  "#8EA6FF",
  };
  const C = CHIP_COLORS;
  const CHIP_FONT         = '"Segoe UI Variable Text", "Segoe UI Variable", "Segoe UI", "Yu Gothic UI", "Meiryo UI", system-ui, sans-serif';
  const CHIP_FONT_DISPLAY = '"Segoe UI Variable Display", "Segoe UI Variable", "Segoe UI", "Yu Gothic UI", system-ui, sans-serif';
  const withAlpha = (hex, a) => {
    const n = parseInt(hex.slice(1), 16);
    return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
  };
  // Running is the popup's green clock with the YouTube row's halo; paused is
  // the popup's amber; waiting (armed, nothing playing yet) is grey.
  const DOTS = {
    live:    { background: C.success, boxShadow: `0 0 0 3px ${withAlpha(C.success, 0.18)}` },
    stopped: { background: C.warn,    boxShadow: "none" },
    idle:    { background: C.muted,   boxShadow: "none" },
  };

  const overlay = document.createElement("div");
  overlay.id = "__immersion-overlay";
  Object.assign(overlay.style, {
    position:       "fixed",
    top:            "12px",
    right:          "12px",
    zIndex:         "2147483647",
    display:        "flex",
    alignItems:     "center",
    gap:            "7px",
    background:     C.card,
    color:          C.text,
    border:         `1px solid ${C.grid}`,
    borderRadius:   "999px",
    padding:        "5px 12px 5px 10px",
    fontFamily:     CHIP_FONT,
    fontSize:       "13px",
    lineHeight:     "18px",
    whiteSpace:     "nowrap",
    boxShadow:      "0 6px 18px rgba(0, 0, 0, 0.45)",
    pointerEvents:  "auto",
    userSelect:     "none",
    // Dragging is the only thing this chip does, so the hand stays.
    cursor:         "grab",
  });

  const dot = document.createElement("span");
  Object.assign(dot.style, {
    width: "7px", height: "7px", borderRadius: "50%", flex: "none",
    transition: "background 0.15s, box-shadow 0.15s",
  });
  const label = document.createElement("span");
  overlay.appendChild(dot);
  overlay.appendChild(label);
  document.documentElement.appendChild(overlay);

  // One look per state: which dot, what text, and whether it's the bright
  // figure or a dim one. The time uses the display face with tabular digits,
  // like the popup's clock, so it doesn't shuffle as it ticks.
  //
  // `const`, not a function declaration, for this and formatTime below. On a
  // YouTube tab this file shares one global scope with yt-track.js, and a
  // function declared inside a block in a non-strict script ALSO assigns a
  // global of the same name when the block runs — replacing yt-track.js's own
  // paint() and formatTime(), whose signatures differ.
  const paint = (kind, text, isTime, color) => {
    Object.assign(dot.style, DOTS[kind]);
    label.textContent = text;
    Object.assign(label.style, isTime
      ? { fontFamily: CHIP_FONT_DISPLAY, fontVariantNumeric: "tabular-nums",
          fontWeight: "500", letterSpacing: "-0.01em" }
      : { fontFamily: CHIP_FONT, fontVariantNumeric: "normal",
          fontWeight: "400", letterSpacing: "normal" });
    label.style.color = color;
  };

  // ── Drag-to-reposition (persists across page loads via storage) ─────────────
  function applyStoredPos(pos) {
    if (!pos || typeof pos.left !== "number" || typeof pos.top !== "number") return;
    const maxLeft = window.innerWidth  - overlay.offsetWidth;
    const maxTop  = window.innerHeight - overlay.offsetHeight;
    overlay.style.right = "auto";
    overlay.style.left  = Math.max(0, Math.min(maxLeft, pos.left)) + "px";
    overlay.style.top   = Math.max(0, Math.min(maxTop,  pos.top))  + "px";
  }
  browser.storage.local.get("overlayPos").then(({ overlayPos }) => applyStoredPos(overlayPos));

  let dragging = false;
  let offsetX = 0;
  let offsetY = 0;
  let didDrag = false;

  overlay.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    dragging = true;
    didDrag  = false;
    overlay.setPointerCapture(e.pointerId);
    const rect = overlay.getBoundingClientRect();
    offsetX = e.clientX - rect.left;
    offsetY = e.clientY - rect.top;
    overlay.style.cursor = "grabbing";
    e.preventDefault();
  });

  overlay.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    didDrag = true;
    const maxLeft = window.innerWidth  - overlay.offsetWidth;
    const maxTop  = window.innerHeight - overlay.offsetHeight;
    overlay.style.right = "auto";
    overlay.style.left  = Math.max(0, Math.min(maxLeft, e.clientX - offsetX)) + "px";
    overlay.style.top   = Math.max(0, Math.min(maxTop,  e.clientY - offsetY)) + "px";
  });

  async function endDrag(e) {
    if (!dragging) return;
    dragging = false;
    try { overlay.releasePointerCapture(e.pointerId); } catch {}
    overlay.style.cursor = "grab";
    if (didDrag) {
      const rect = overlay.getBoundingClientRect();
      await browser.storage.local.set({ overlayPos: { left: rect.left, top: rect.top } });
    }
  }
  overlay.addEventListener("pointerup",     endDrag);
  overlay.addEventListener("pointercancel", endDrag);

  // 12:34 under an hour, 1:02:03 over it — same as the YouTube chip. A const for
  // the shared-scope reason given at paint() above.
  const formatTime = (s) => {
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    const pad = v => String(v).padStart(2, "0");
    return h ? `${h}:${pad(m)}:${pad(sec)}` : `${m}:${pad(sec)}`;
  };

  let stopped = false;

  async function tick() {
    const cfg = await browser.storage.local.get(
      ["timerRunning", "timerPaused", "timerWaiting", "timerStart", "timerElapsed"]
    );

    if (cfg.timerWaiting) {
      paint("idle", "Waiting…", false, C.dim);
    } else if (cfg.timerRunning && cfg.timerStart) {
      const elapsed = (cfg.timerElapsed || 0) + Math.floor((Date.now() - cfg.timerStart) / 1000);
      paint("live", formatTime(elapsed), true, C.text);
    } else if (cfg.timerPaused) {
      paint("stopped", formatTime(cfg.timerElapsed || 0), true, C.dim);
    } else {
      // Session ended — clean up
      overlay.remove();
      stopped = true;
      window.__immersionOverlayActive = false;
    }
  }

  function scheduleTick() {
    const delay = 1000 - (Date.now() % 1000);
    setTimeout(async () => {
      if (stopped) return;
      await tick();
      if (!stopped) scheduleTick();
    }, delay);
  }

  tick();
  scheduleTick();
}
