"use strict";

let ambientState = "";
const ambientRoot = document.querySelector(".ambient");
const composerRoot = document.querySelector(".composer");
function updateAmbient() {
  const narrating = window.Voice ? Voice.speaking : false;
  const toolActive = runningToolRow !== null;
  const next = narrating
    ? "tool"
    : !busy
      ? "idle"
      : toolActive
        ? "tool"
        : "thinking";
  if (next === ambientState) return;
  ambientState = next;
  document.body.setAttribute("data-ambient", next);
  if (ambientRoot) ambientRoot.setAttribute("data-ambient", next);
  if (composerRoot) composerRoot.setAttribute("data-ambient", next);
}

(function () {
  const root = document.querySelector(".ambient");
  const field = root.querySelector(".field");
  const cv = document.createElement("canvas");
  cv.className = "glow";
  field.appendChild(cv);
  const c = cv.getContext("2d");
  const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const TAU = Math.PI * 2,
    N = 180,
    L = 22;
  const FRAME_INTERVAL_IDLE_MS = 1000 / 8;
  const FRAME_INTERVAL_ACTIVE_MS = 1000 / 8;
  const PAL = {
    idle: [
      [167, 139, 250],
      [240, 160, 192],
      [124, 196, 255],
    ],
    thinking: [
      [255, 168, 96],
      [255, 207, 122],
      [255, 138, 122],
    ],
    tool: [
      [91, 155, 255],
      [127, 208, 255],
      [122, 124, 255],
    ],
  };
  const MODE = {
    idle: { gain: 1, speed: 1, amp: 0.4, spread: 1 },
    thinking: { gain: 2, speed: 2.4, amp: 0.8, spread: 1.15 },
    tool: { gain: 1.3, speed: 1.5, amp: 0.55, spread: 1.02 },
  };
  const layers = Array.from(root.querySelectorAll(".ambient-layer"));
  const coarse = matchMedia("(pointer: coarse)").matches;
  let pauseUntil = 0;
  if (coarse) {
    const markInteracting = () => {
      pauseUntil = performance.now() + 300;
    };
    for (const name of ["touchmove", "wheel"]) {
      window.addEventListener(name, markInteracting, {
        passive: true,
        capture: true,
      });
    }
  }
  const col = PAL.idle.map((x) => x.slice());
  const W = { idle: 1, thinking: 0, tool: 0 };
  const BG = { idle: 1, thinking: 0, tool: 0 };
  const cur = { gain: 1, speed: 1, amp: 0.4, spread: 1 };
  const SIN = [1, 2, 3, 5, 7, 10].map((k, i) => {
    const sinTable = new Float32Array(N);
    const cosTable = new Float32Array(N);
    for (let n = 0; n < N; n++) {
      const base = k * (n / N) * TAU;
      sinTable[n] = Math.sin(base);
      cosTable[n] = Math.cos(base);
    }
    return {
      k,
      i,
      a: 1 / k ** 0.7,
      w: (0.12 + Math.random() * 0.3) * (Math.random() < 0.5 ? -1 : 1),
      p: Math.random() * TAU,
      sinTable,
      cosTable,
    };
  });
  const POINT_COS = new Float32Array(N + 1);
  const POINT_SIN = new Float32Array(N + 1);
  for (let n = 0; n <= N; n++) {
    const angle = ((n % N) / N) * TAU;
    POINT_COS[n] = Math.cos(angle);
    POINT_SIN[n] = Math.sin(angle);
  }
  const RING_EDGE = new Float32Array(L);
  for (let j = 1; j <= L; j++) RING_EDGE[j - 1] = (j / L) ** 1.5;
  const norm = SIN.reduce((n, x) => n + x.a, 0);
  const d = new Float32Array(N);
  const g = (x, w) => Math.exp(-((x / w) ** 2));
  let ks = 0,
    kv = 0,
    t = 0,
    last = performance.now(),
    pulse = 0,
    drawCount = 0;

  function resize() {
    const scale = Math.max(
      0.26,
      200 / Math.max(1, Math.min(innerWidth, innerHeight)),
    );
    const width = Math.max(200, Math.round(innerWidth * scale));
    const height = Math.max(200, Math.round(innerHeight * scale));
    if (cv.width === width && cv.height === height) return;
    cv.width = width;
    cv.height = height;
    if (reduce) {
      draw(0.016);
      return;
    }
    last = performance.now();
    if (resizeFrame) return;
    resizeFrame = requestAnimationFrame((now) => {
      resizeFrame = 0;
      last = now;
      draw(0.016);
    });
  }
  addEventListener("resize", resize);

  function ring(s) {
    const r = document.createElement("div");
    r.className = "pulse-ring";
    root.appendChild(r);
    r.animate(
      [
        { transform: "scale(0.35)", opacity: 0.55 * s },
        { transform: "scale(1.9)", opacity: 0 },
      ],
      { duration: 1900, easing: "cubic-bezier(0.16, 1, 0.3, 1)" },
    ).onfinish = () => r.remove();
  }
  let lastRingAt = 0;
  const ringMinInterval = coarse ? 900 : 220;
  window.ambientKick = reduce
    ? () => {}
    : (k) => {
        kv += 4 * k;
        const now = performance.now();
        if (now - lastRingAt < ringMinInterval) return;
        lastRingAt = now;
        ring(k);
      };

  function draw(dt) {
    t += dt;
    const st = document.body.dataset.ambient || "idle";
    for (const k in W)
      W[k] += ((k === st ? 1 : 0) - W[k]) * Math.min(1, dt * 1.8);
    const m = MODE[st],
      ease = 1 - Math.exp(-dt * 1.2);
    for (const k in BG)
      BG[k] += ((k === st ? 1 : 0) - BG[k]) * ease;
    if ((drawCount++ & 1) === 0) {
      for (const layer of layers)
        layer.style.opacity = (BG[layer.dataset.state] || 0).toFixed(3);
    }
    for (const k in cur) cur[k] += (m[k] - cur[k]) * ease;
    PAL[st].forEach((tc, i) => {
      for (let j = 0; j < 3; j++) col[i][j] += (tc[j] - col[i][j]) * ease;
    });
    const ph = (t % 1.15) / 1.15;
    const idle = 0.5 + 0.5 * Math.sin((t * TAU) / 8);
    const think =
      (0.5 + 0.5 * Math.sin((t * TAU) / 2.4)) *
      (0.75 + 0.25 * Math.sin((t * TAU) / 5.3));
    const beat = Math.min(
      1,
      g(Math.min(ph, 1 - ph), 0.08) + 0.65 * g(ph - 0.22, 0.07),
    );
    pulse = W.idle * idle + W.thinking * think + W.tool * beat;
    kv += (-90 * ks - 9 * kv) * dt;
    ks += kv * dt;
    for (const h of SIN) h.p += h.w * cur.speed * dt;
    const W_ = cv.width,
      H_ = cv.height,
      cx = W_ / 2,
      cy = H_ / 2;
    const R = Math.min(W_, H_) * 0.2;
    const sp = cur.spread * (1 + 0.13 * pulse + 0.2 * ks);
    const alpha = 0.05 * (0.85 + 0.3 * pulse + 0.4 * ks);
    const rgb = (x) =>
      "rgb(" + (x[0] | 0) + "," + (x[1] | 0) + "," + (x[2] | 0) + ")";
    c.clearRect(0, 0, W_, H_);
    c.globalCompositeOperation = "lighter";
    c.globalAlpha = alpha;
    const ampD = cur.amp;
    for (let i = 0; i < 3; i++) {
      const tau = (i - 1) * 1.1,
        scl = 1 + (i - 1) * 0.12;
      d.fill(0);
      for (const h of SIN) {
        const amp =
          (h.a / norm) *
          (1 + (cur.gain - 1) * (h.i / 5)) *
          (1 + 0.4 * Math.sin(t * 0.2 + h.i * 1.7)) *
          1.6;
        const phs = h.p - h.w * cur.speed * tau;
        const phaseSin = Math.sin(phs);
        const phaseCos = Math.cos(phs);
        const waveSin = h.sinTable;
        const waveCos = h.cosTable;
        for (let n = 0; n < N; n++)
          d[n] += amp * (waveSin[n] * phaseCos + waveCos[n] * phaseSin);
      }
      c.fillStyle = rgb(col[i]);
      for (let j = 0; j < L; j++) {
        const edge = sp * scl * RING_EDGE[j];
        const baseR = R * (1 + edge);
        const scaleD = R * edge * ampD;
        c.beginPath();
        let radius = baseR + scaleD * d[0];
        c.moveTo(cx + radius * POINT_COS[0], cy + radius * POINT_SIN[0]);
        for (let n = 1; n < N; n++) {
          radius = baseR + scaleD * d[n];
          c.lineTo(cx + radius * POINT_COS[n], cy + radius * POINT_SIN[n]);
        }
        radius = baseR + scaleD * d[0];
        c.lineTo(cx + radius * POINT_COS[N], cy + radius * POINT_SIN[N]);
        c.fill();
      }
    }
    c.globalCompositeOperation = "source-over";
    c.globalAlpha = 1;
    const hot = col[0].map((v) => v + (255 - v) * 0.6);
    const rim = c.createRadialGradient(cx, cy, R * 0.96, cx, cy, R * 1.3);
    rim.addColorStop(
      0,
      "rgba(" +
        hot.map((v) => v | 0).join(",") +
        "," +
        (0.5 + 0.2 * pulse) +
        ")",
    );
    rim.addColorStop(0.3, "rgba(" + hot.map((v) => v | 0).join(",") + ",0.16)");
    rim.addColorStop(1, "rgba(" + hot.map((v) => v | 0).join(",") + ",0)");
    c.fillStyle = rim;
    c.beginPath();
    c.arc(cx, cy, R * 1.3, 0, TAU);
    c.fill();
    const coreA = 0.95 * (0.86 + 0.14 * pulse);
    const coreHi = col[0].map((v) => v + (255 - v) * 0.85);
    const coreLo = col[0].map((v) => v + (255 - v) * 0.4);
    const coreG = c.createRadialGradient(cx, cy, 0, cx, cy, R);
    coreG.addColorStop(
      0,
      "rgba(" + coreHi.map((v) => v | 0).join(",") + "," + coreA + ")",
    );
    coreG.addColorStop(
      0.4,
      "rgba(" + coreHi.map((v) => v | 0).join(",") + "," + coreA * 0.62 + ")",
    );
    coreG.addColorStop(
      0.75,
      "rgba(" + coreLo.map((v) => v | 0).join(",") + "," + coreA * 0.22 + ")",
    );
    coreG.addColorStop(1, "rgba(" + col[0].map((v) => v | 0).join(",") + ",0)");
    c.fillStyle = coreG;
    c.beginPath();
    c.arc(cx, cy, R, 0, TAU);
    c.fill();
  }
  let raf = 0,
    timer = 0,
    resizeFrame = 0;
  function nextDelay() {
    const st = document.body.dataset.ambient || "idle";
    const interval =
      st === "idle" ? FRAME_INTERVAL_IDLE_MS : FRAME_INTERVAL_ACTIVE_MS;
    return Math.max(4, interval - 16);
  }
  function schedule() {
    const now = performance.now();
    const wait =
      now < pauseUntil ? Math.max(16, pauseUntil - now) : nextDelay();
    timer = setTimeout(() => {
      timer = 0;
      raf = requestAnimationFrame(frame);
    }, wait);
  }
  function frame(now) {
    raf = 0;
    if (now < pauseUntil) {
      last = now;
      schedule();
      return;
    }
    const dt = Math.max(0.001, Math.min((now - last) / 1000, 0.1));
    last = now;
    draw(dt);
    schedule();
  }
  resize();
  if (!reduce) raf = requestAnimationFrame(frame);
  document.addEventListener("visibilitychange", () => {
    if (reduce) return;
    if (document.hidden) {
      if (raf) cancelAnimationFrame(raf);
      raf = 0;
      if (timer) clearTimeout(timer);
      timer = 0;
      if (resizeFrame) cancelAnimationFrame(resizeFrame);
      resizeFrame = 0;
    } else if (!raf && !timer) {
      last = performance.now();
      raf = requestAnimationFrame(frame);
    }
  });
})();
