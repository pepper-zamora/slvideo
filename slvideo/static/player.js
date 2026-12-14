// slvideo viewer: plays what the server says, at the position the server's
// clock says. Every viewer runs the same arithmetic, so they stay together,
// and a late joiner simply starts at the current position.
(() => {
  "use strict";

  const video = document.getElementById("video");
  const idle = document.getElementById("idle");
  const titleBox = document.getElementById("title");
  const msgBox = document.getElementById("msg");
  const unmuteBox = document.getElementById("unmute");

  // Display mode, from the page address (the screen script sets it):
  //   general  the title centred near the bottom (default)
  //   music    "Title" over "Artist" at the bottom right, like a music video channel
  const MODE = new URLSearchParams(location.search).get("mode") === "music" ? "music" : "general";
  document.body.classList.add("mode-" + MODE);

  function showSurfaces(on) {
    video.classList.toggle("hidden", !on);
  }

  // Every speed change or pause is an audible glitch, and browser clocks wobble by
  // tens of milliseconds (Firefox, Safari), so small errors are left alone: a
  // correction starts only past DRIFT and then runs at one speed until within FINE.
  const HARD_BEHIND = 1.0;  // seconds behind before we jump instead of speeding up
  const AHEAD_HOLD = 1.0;   // seconds ahead before we pause and wait
  // iPhone/iPad (iPadOS reports itself as a Mac with touch). hls.js there runs on
  // ManagedMediaSource, which stalls briefly at segment appends, so HLS goes to Safari's own
  // player. That one fetches nothing while paused (seeks included), so it is kept playing
  // while it seeks. Speed changes are visible hiccups on iOS: it tolerates more drift.
  const IOS = /iPhone|iPad|iPod/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const NATIVE_HLS = IOS && !!video.canPlayType("application/vnd.apple.mpegurl");
  const DRIFT = IOS ? 0.5 : 0.25;  // seconds off before we change speed at all
  const FINE = 0.04;        // a correction ends this close to the clock
  const RATE_ADJ = 0.05;    // ±5 % speed while correcting

  // ---- server clock ----------------------------------------------------
  // offset = server time - local time, from the ping with the lowest round trip.
  let offset = 0;
  let haveSample = false;
  const samples = [];
  const serverNow = () => Date.now() + offset;

  function addSample(t0, s, t1) {
    samples.push({ rtt: t1 - t0, off: s - (t0 + t1) / 2 });
    if (samples.length > 12) samples.shift();
    offset = samples.reduce((a, b) => (a.rtt <= b.rtt ? a : b)).off;
    haveSample = true;
  }

  // ---- diagnostics: what this browser can do, sent to the server's log ----
  const lastErrors = [];
  function noteError(what) {
    lastErrors.push(what);
    if (lastErrors.length > 5) lastErrors.shift();
    report("error");
  }
  function capabilities() {
    const ms = window.MediaSource;
    const mse = (t) => !!(ms && ms.isTypeSupported && ms.isTypeSupported(t));
    return {
      ua: navigator.userAgent,
      mse: !!ms,
      h264: mse('video/mp4; codecs="avc1.640028"'),
      aac: mse('audio/mp4; codecs="mp4a.40.2"'),
      h264File: video.canPlayType('video/mp4; codecs="avc1.42E01E, mp4a.40.2"'),
      vp9: mse('video/webm; codecs="vp9"'),
      av1: mse('video/mp4; codecs="av01.0.08M.08"'),
      opus: mse('audio/webm; codecs="opus"'),
      hlsjs: !!(window.Hls && Hls.isSupported()),
      ios: IOS,
      nativeHls: NATIVE_HLS,
    };
  }
  // Average brightness (0-255) of the current frame, to tell "the video is
  // dark" apart from "the frames don't reach the screen".
  const probe = document.createElement("canvas");
  probe.width = 32; probe.height = 18;
  function frameLuma() {
    if (video.readyState < 2) return null;
    try {
      const ctx = probe.getContext("2d", { willReadFrequently: true });
      ctx.drawImage(video, 0, 0, probe.width, probe.height);
      const d = ctx.getImageData(0, 0, probe.width, probe.height).data;
      let sum = 0;
      for (let i = 0; i < d.length; i += 4) sum += 0.2126 * d[i] + 0.7152 * d[i + 1] + 0.0722 * d[i + 2];
      return Math.round(sum / (d.length / 4));
    } catch (e) {
      return "error: " + e.name;
    }
  }

  function report(reason) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    const state = {
      luma: frameLuma(),
      // Whether the viewer is actually showing this page, and how big.
      page: `${document.visibilityState} ${window.innerWidth}x${window.innerHeight}`,
      volume: video.volume,
      mode: st && st.mode,
      currentTime: Math.round(video.currentTime * 10) / 10,
      readyState: video.readyState,
      paused: video.paused,
      muted: video.muted,
      w: video.videoWidth,
      h: video.videoHeight,
      mediaError: video.error && video.error.code,
      errors: lastErrors,
    };
    ws.send(JSON.stringify({ type: "report", reason, state, caps: reason === "hello" ? capabilities() : undefined }));
  }

  // ---- connection --------------------------------------------------------
  let ws = null;
  let pingCount = 0;
  let pollTimer = null;
  let leaving = false;

  // Leaving the page (a reload, or the face set to a new address): hang up now rather than
  // leave the server counting a page that may linger frozen in the browser's cache.
  window.addEventListener("pagehide", () => { leaving = true; if (ws) ws.close(); stopPolling(); });
  window.addEventListener("pageshow", (ev) => { if (ev.persisted) { leaving = false; if (!ws) connect(); } });

  function connect() {
    const url = new URL("ws", location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(url);
    ws.onopen = () => { stopPolling(); pingCount = 0; ping(); report("hello"); };
    ws.onmessage = (ev) => onMessage(JSON.parse(ev.data));
    ws.onclose = () => { ws = null; if (!leaving) { startPolling(); setTimeout(connect, 3000); } };
    ws.onerror = () => { try { ws.close(); } catch (e) { /* closing anyway */ } };
  }

  function ping() {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ type: "ping", t: Date.now() }));
    pingCount++;
    // Ping quickly at first to settle the clock, then occasionally.
    setTimeout(ping, pingCount < 8 ? 500 : 15000);
  }

  // Fallback if websockets don't get through: poll over plain HTTP.
  function startPolling() {
    if (pollTimer) return;
    const poll = async () => {
      try {
        const t0 = Date.now();
        const tr = await (await fetch("time?t=" + t0, { cache: "no-store" })).json();
        addSample(t0, tr.s, Date.now());
        onMessage(await (await fetch("state", { cache: "no-store" })).json());
      } catch (e) { /* server unreachable; keep the last state */ }
    };
    poll();
    pollTimer = setInterval(poll, 3000);
  }
  function stopPolling() { clearInterval(pollTimer); pollTimer = null; }

  let pageVersion = null;

  function onMessage(m) {
    if (m.type === "pong") {
      addSample(Number(m.t), m.s, Date.now());
    } else if (m.type === "state") {
      // A deploy changed the player: load the new one.
      if (pageVersion && m.page && m.page !== pageVersion) { location.reload(); return; }
      pageVersion = pageVersion || m.page;
      if (!haveSample) offset = m.now - Date.now();
      applyState(m);
    } else if (m.type === "message") {
      showMessage(m.header, m.text, m.timeout);
    }
  }

  // ---- state -----------------------------------------------------------
  let st = null;
  let loadedSrc = null;
  let hls = null;
  let ready = false;
  let holding = false;
  let holdTimer = null;
  let seekLead = 0.5;   // learned: how long a seek takes until playable
  let seekStart = 0;
  let correcting = 0;   // -1 slowing down, +1 speeding up, 0 normal speed

  function applyState(s) {
    st = s;
    if (s.mode !== "video") {
      unload();
      if (idle.getAttribute("src") !== s.idle) idle.src = s.idle;
      idle.classList.remove("hidden");
      return;
    }
    idle.classList.add("hidden");
    if (s.video.src !== loadedSrc) load(s.video); // (clears the old video, hiding it)
    showSurfaces(true);
    sync();
  }

  function target() {
    const v = st.video;
    return v.paused ? v.pos : v.pos + (serverNow() - v.at) / 1000;
  }

  // Where to jump to: a little ahead of the clock, to cover the load time.
  function seekPoint() {
    const v = st.video;
    let p = v.paused ? v.pos : Math.max(target() + seekLead, v.pos);
    if (v.duration) p = Math.min(p, Math.max(v.duration - 0.5, 0));
    return Math.max(p, 0);
  }

  function load(v) {
    unload();
    loadedSrc = v.src;
    seekLead = v.kind === "hls" ? 2.0 : 0.5;
    const start = seekPoint();
    video.addEventListener("loadedmetadata", () => {
      if (Math.abs(video.currentTime - start) > 0.5) seekTo(start);
      ready = true;
      sync();
    }, { once: true });
    if (v.kind === "hls" && !NATIVE_HLS && window.Hls && Hls.isSupported()) {
      hls = new Hls({ startPosition: start, maxBufferLength: 30, backBufferLength: 30 });
      hls.on(Hls.Events.ERROR, (_, data) => {
        if (!data.fatal) return;
        noteError(`hls ${data.type} ${data.details}`);
        if (data.type === Hls.ErrorTypes.MEDIA_ERROR) hls.recoverMediaError();
        else setTimeout(() => { if (st && st.video && st.video.src === v.src) { loadedSrc = null; applyState(st); } }, 3000);
      });
      hls.loadSource(v.src);
      hls.attachMedia(video);
    } else {
      video.src = v.src;
    }
    if (MODE === "music") setMusicTitle(v.title, v.artist);  // shown by musicTitleTick, by position
    else showTitle(v.title);
  }

  function unload() {
    clearHold();
    ready = false;
    loadedSrc = null;
    if (hls) { hls.destroy(); hls = null; }
    video.pause();
    video.removeAttribute("src");
    video.load();
    showSurfaces(false);
  }

  video.addEventListener("error", () => {
    noteError(`video error ${video.error && video.error.code} ${video.error && video.error.message}`);
    if (hls || !loadedSrc) return;
    const src = loadedSrc;
    setTimeout(() => { if (st && st.video && st.video.src === src) { loadedSrc = null; applyState(st); } }, 3000);
  });

  // ---- keeping in sync ---------------------------------------------------

  function seekTo(p) {
    clearHold();
    seekStart = performance.now();
    video.currentTime = p;
  }

  // Learn how long seeks take, so the next one lands closer to the clock.
  function learnSeek() {
    if (!seekStart) return;
    const took = (performance.now() - seekStart) / 1000;
    seekStart = 0;
    seekLead = Math.min(Math.max(0.7 * seekLead + 0.3 * took * 1.1, 0.2), 8);
  }
  video.addEventListener("canplay", learnSeek);

  function hold(seconds) {
    if (!video.paused) video.pause();
    holding = true;
    clearTimeout(holdTimer);
    holdTimer = setTimeout(() => { holding = false; sync(); }, seconds * 1000);
  }
  function clearHold() { holding = false; clearTimeout(holdTimer); }

  function setRate(r) {
    if (r === 1) correcting = 0;
    if (Math.abs(video.playbackRate - r) > 0.005) video.playbackRate = r;
  }

  function sync() {
    if (!st || st.mode !== "video" || !ready) return;
    const v = st.video;
    // Safari's own HLS player loads nothing while paused: a seek would never finish.
    if (NATIVE_HLS && !v.paused && video.paused && !holding) play();
    if (video.seeking) return;
    const ct = video.currentTime;

    if (v.paused) {
      clearHold();
      setRate(1);
      if (!video.paused) video.pause();
      if (Math.abs(ct - v.pos) > 0.3) seekTo(v.pos);
      return;
    }

    const t = target();
    if (v.duration && t >= v.duration) return; // the server will move on

    const err = ct - t; // > 0: we're ahead of the clock
    if (err > AHEAD_HOLD) {
      if (err > 15) seekTo(seekPoint());
      else hold(err);
      return;
    }
    clearHold();
    if (err < -HARD_BEHIND) { seekTo(seekPoint()); return; }
    if (video.paused) play();
    if (video.readyState < 3) return; // buffering
    if (!correcting && Math.abs(err) > DRIFT) correcting = err > 0 ? -1 : 1;
    if (correcting && (Math.abs(err) < FINE || correcting * err > 0)) correcting = 0;
    setRate(correcting ? 1 + correcting * RATE_ADJ : 1);
  }

  let playPending = false;
  function play() {
    if (playPending) return;
    const p = video.play();
    if (!p) return;
    playPending = true;
    p.then(() => { playPending = false; }, (e) => {
      playPending = false;
      if (e.name !== "NotAllowedError") { noteError(`play() ${e.name}`); return; }
      noteError("autoplay with sound blocked");
      // Autoplay with sound is blocked here: play muted, ask for a click.
      video.muted = true;
      unmuteBox.classList.remove("hidden");
      video.play().catch(() => {});
    });
  }

  document.addEventListener("click", () => {
    if (video.muted) { video.muted = false; unmuteBox.classList.add("hidden"); sync(); }
  });

  // ---- overlays ----------------------------------------------------------

  // "Artist - Title" -> ["Title", "Artist"]. Jellyfin's artist, when it has one, says where
  // the artist ends (artist names can contain " - " too); otherwise the first " - " does.
  function splitMusicTitle(text, artist) {
    if (artist && text.startsWith(artist + " - ")) return [text.slice(artist.length + 3), artist];
    const i = text.indexOf(" - ");
    if (i > 0) return [text.slice(i + 3), text.slice(0, i)];
    return [text, artist || ""];
  }

  function setMusicTitle(text, artist) {
    const [song, who] = splitMusicTitle(text || "", artist);
    const a = document.createElement("div"), b = document.createElement("div");
    a.className = "song"; a.textContent = song;
    b.className = "artist"; b.textContent = who;
    titleBox.replaceChildren(a, ...(who ? [b] : []));
  }

  // Music video mode, the way music channels do it: the title is on screen from 0:02 to
  // 0:14, and again from 14 s before the end to 2 s before the end (when the length is
  // known). Driven by the shared clock's position, so every viewer shows it together,
  // late joiners included, and it stays put while paused.
  const MV_START = [2, 14], MV_END = [14, 2];
  function musicTitleTick() {
    if (MODE !== "music") return;
    let on = false;
    if (st && st.mode === "video" && titleBox.textContent) {
      const p = target(), d = st.video.duration || 0;
      on = (p >= MV_START[0] && p < MV_START[1])
        || (d > MV_START[1] + MV_END[0] && p >= d - MV_END[0] && p < d - MV_END[1]);
    }
    titleBox.classList.toggle("hidden", !on);
  }

  let titleTimer = null;
  function showTitle(text) {
    if (!text) return;
    titleBox.textContent = text;
    titleBox.classList.remove("hidden");
    clearTimeout(titleTimer);
    titleTimer = setTimeout(() => titleBox.classList.add("hidden"), 6000);
  }

  let msgTimer = null;
  function showMessage(header, text, timeout) {
    msgBox.replaceChildren();
    if (header) { const b = document.createElement("b"); b.textContent = header; msgBox.append(b); }
    msgBox.append(document.createTextNode(text || ""));
    msgBox.classList.remove("hidden");
    clearTimeout(msgTimer);
    msgTimer = setTimeout(() => msgBox.classList.add("hidden"), timeout || 5000);
  }

  // For tests and troubleshooting from the browser console.
  window.slvideoDebug = () => ({
    mode: st && st.mode,
    visible: !video.classList.contains("hidden"),
    currentTime: video.currentTime,
    target: st && st.mode === "video" ? target() : null,
    rate: video.playbackRate,
    paused: video.paused,
    muted: video.muted,
    offset,
    seekLead,
  });

  setInterval(sync, 200);
  setInterval(musicTitleTick, 200);
  setInterval(() => report("periodic"), 15000);
  video.addEventListener("playing", () => report("playing"));
  connect();
})();
