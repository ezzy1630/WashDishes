import { getFootageChunk } from "./api.js";
import { button, h, imageURL } from "./ui.js";

/** @typedef {Awaited<ReturnType<typeof getFootageChunk>>} Chunk */
/** @typedef {NonNullable<Awaited<ReturnType<typeof import('./api.js').getFootage>>['moments'][number]['track']>} Track */
/** @typedef {{chunk:Chunk,video:HTMLVideoElement,ready:Promise<void>,buffered:Promise<void>,expires:number,check:Promise<void>|null,controller:AbortController,release:()=>void}} Slot */
/** Filled transport glyphs on a 24-point grid, drawn like SF Symbols. @typedef {'play'|'pause'|'previous'|'next'|'back'|'forward'} Glyph */
/** @param {Glyph} name */
function glyph(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  for (const [key, value] of Object.entries({ viewBox: "0 0 24 24", width: "24", height: "24", "aria-hidden": "true" }))
    svg.setAttribute(key, value);
  /** @param {string} tag @param {Record<string,string>} attrs */
  const add = (tag, attrs) => {
    const el = document.createElementNS(svg.namespaceURI, tag);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
    svg.append(el);
    return el;
  };
  const filled = { fill: "currentColor" };
  if (name === "play") add("path", { ...filled, d: "M7.2 4.6c0-.8.9-1.3 1.6-.9l11.2 7.4c.6.4.6 1.4 0 1.8L8.8 20.3c-.7.4-1.6 0-1.6-.9z" });
  else if (name === "pause") add("path", { ...filled, d: "M6 5.2c0-.7.5-1.2 1.2-1.2h2.2c.7 0 1.2.5 1.2 1.2v13.6c0 .7-.5 1.2-1.2 1.2H7.2c-.7 0-1.2-.5-1.2-1.2zm7.4 0c0-.7.5-1.2 1.2-1.2h2.2c.7 0 1.2.5 1.2 1.2v13.6c0 .7-.5 1.2-1.2 1.2h-2.2c-.7 0-1.2-.5-1.2-1.2z" });
  else if (name === "previous") add("path", { ...filled, d: "M5 6.2c0-.6.5-1.2 1.2-1.2s1.1.6 1.1 1.2v11.6c0 .6-.5 1.2-1.1 1.2S5 18.4 5 17.8zm14 .1v11.4c0 .8-.9 1.3-1.6.9l-8.6-5.7a1.1 1.1 0 0 1 0-1.8l8.6-5.7c.7-.4 1.6.1 1.6.9" });
  else if (name === "next") add("path", { ...filled, d: "M19 6.2c0-.6-.5-1.2-1.2-1.2s-1.1.6-1.1 1.2v11.6c0 .6.5 1.2 1.1 1.2s1.2-.6 1.2-1.2zM5 6.3v11.4c0 .8.9 1.3 1.6.9l8.6-5.7c.6-.4.6-1.4 0-1.8L6.6 5.4C5.9 5 5 5.5 5 6.3" });
  else {
    // gobackward.10 / goforward.10: an open ring with its arrowhead at the top.
    const back = name === "back";
    add("path", { fill: "none", stroke: "currentColor", "stroke-width": "1.7", "stroke-linecap": "round", "stroke-linejoin": "round",
      d: back ? "M12 4.2a8.6 8.6 0 1 1-8.6 8.6M14.4 1.9 12 4.2l2.4 2.4" : "M12 4.2a8.6 8.6 0 1 0 8.6 8.6M9.6 1.9 12 4.2 9.6 6.6" });
    add("text", { ...filled, x: "12", y: "16.3", "text-anchor": "middle", "font-size": "7.6", "font-weight": "700",
      "font-family": "-apple-system, BlinkMacSystemFont, system-ui, sans-serif" }).textContent = "10";
  }
  return svg;
}
/** @param {string} className @param {string} label @param {Glyph} name @param {()=>void} run */
function control(className, label, name, run) {
  return h("button", { type: "button", class: `camera-ctl ${className}`, "aria-label": label, onclick: run }, glyph(name));
}
/** @param {{changed:(chunk:Chunk,at:number)=>void,clock:(at:number)=>string,status:(text:string)=>void}} callbacks */
export function recordedPlayer(callbacks) {
  let alive = true, generation = 0;
  /** @type {Slot|null} */ let active = null;
  /** @type {Slot|null} */ let previous = null;
  /** @type {{at:number,promise:Promise<Slot>}|null} */ let ahead = null;
  /** @type {AbortController|null} */ let selecting = null;
  /** @type {AbortController|null} */ let preparing = null;
  /** @type {Set<Slot>} */ const slots = new Set();
  /** @type {number|null} */ let selectedAt = null;
  const stage = h("div", { class: "footage-stage" });
  const overlay = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const outline = document.createElementNS(overlay.namespaceURI, "rect");
  overlay.setAttribute("class", "footage-outline");
  overlay.setAttribute("aria-hidden", "true");
  outline.setAttribute("vector-effect", "non-scaling-stroke");
  overlay.append(outline); stage.append(overlay);
  /** @type {Track|null} */ let track = null;
  /** @type {HTMLVideoElement|null} */ let following = null;
  /** @param {number} offset */
  function drawOutline(offset) {
    const v = active?.video;
    const marked = track && active && new URL(active.chunk.url).pathname.endsWith("/" + track.clip + ".mp4") ? track : null;
    const frame = marked?.frames.reduce((a, b) =>
      Math.abs(a.offset - offset) <= Math.abs(b.offset - offset) ? a : b, marked.frames[0]);
    if (!v?.videoWidth || !frame || Math.abs(frame.offset - offset) > .14) {
      overlay.removeAttribute("data-visible"); return;
    }
    const width = v.videoWidth, height = v.videoHeight;
    overlay.setAttribute("viewBox", `0 0 ${width} ${height}`);
    const [x, y, w, h] = frame.box;
    for (const [attr, value] of Object.entries({ x: x * width, y: y * height, width: w * width, height: h * height }))
      outline.setAttribute(attr, String(value));
    overlay.setAttribute("data-visible", "");
  }
  function followPlayback() {
    const video = active?.video;
    if (!track || !video || video === following || video.paused || !video.requestVideoFrameCallback) return;
    following = video;
    /** @param {number} now @param {VideoFrameCallbackMetadata} meta */
    function frame(now, meta) {
      if (!track || !alive || !video || video !== active?.video || video.paused) {
        if (following === video) following = null;
        return;
      }
      drawOutline(meta.mediaTime);
      if (meta.mediaTime <= track.frames[track.frames.length - 1]?.offset + .2)
        video.requestVideoFrameCallback(frame);
      else following = null;
    }
    video.requestVideoFrameCallback(frame);
  }
  const badge = h("span", { class: "footage-timebadge" }, "");
  const play = control("camera-play", "Play", "play", () => {
    if (active && !active.video.paused) active.video.pause();
    else void resume();
  });
  /** @param {boolean} playing */
  function setPlayGlyph(playing) {
    play.replaceChildren(glyph(playing ? "pause" : "play"));
    play.setAttribute("aria-label", playing ? "Pause" : "Play");
  }
  let speed = 1;
  const speedButton = h("button", { type: "button", class: "camera-speed",
    "aria-label": "Playback speed 1 times. Tap to change.", onclick: () => {
      speed = speed === 1 ? 2 : speed === 2 ? 4 : 1;
      if (active) active.video.playbackRate = speed;
      speedButton.textContent = `${speed}×`;
      speedButton.setAttribute("aria-label", `Playback speed ${speed} times. Tap to change.`);
    } }, "1×");
  const back = control("camera-skip", "Back 10 seconds", "back", () => skip(-10));
  const forward = control("camera-skip", "Forward 10 seconds", "forward", () => skip(10));
  const previousClip = control("camera-clip", "Previous clip", "previous", () => {
    if (active?.chunk.previous != null) void load(active.chunk.previous, false, true);
  });
  const nextClip = control("camera-clip", "Next clip", "next", () => {
    if (active?.chunk.next != null) void load(active.chunk.next, false, true);
  });
  previousClip.disabled = nextClip.disabled = true;
  stage.append(h("div", { class: "camera-overlay" }, badge, speedButton));
  const seek = h("input", { type: "range", class: "camera-scrub", min: 0, max: 1, step: 0.1, value: 0,
    "aria-label": "Seek within this recording" });
  const elapsed = h("span", { class: "footage-elapsed" }, "0:00"),
    remaining = h("span", { class: "footage-remaining" }, "−0:00");
  const retry = button("Try again", () => {
    if (selectedAt !== null) void load(selectedAt);
  }, "camera-retry");
  retry.hidden = true;
  play.disabled = seek.disabled = true;
  seek.addEventListener("input", () => {
    if (!active) return;
    active.video.currentTime = Number(seek.value);
    progress();
  });
  const element = h("div", { class: "camera-pin" }, stage, h("div", { class: "footage-transport" },
    seek,
    h("div", { class: "camera-times", "aria-hidden": "true" }, elapsed, remaining),
    h("div", { class: "camera-toolbar", role: "toolbar", "aria-label": "Playback" },
      previousClip, back, play, forward, nextClip),
    retry));
  /** Paints the played part of the scrubber; range inputs have no fill of their own. */
  function progress() {
    const max = Number(seek.max), value = Number(seek.value);
    seek.style.setProperty("--progress", `${max > 0 ? Math.min(100, value / max * 100) : 0}%`);
  }
  const now = () => Date.now() / 1000;
  /** @param {Chunk} chunk */
  const key = (chunk) => `${new URL(chunk.url).pathname}:${chunk.start}`;
  /** @param {number} seconds */
  const short = (seconds) => `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
  function update() {
    if (!active) return;
    const v = active.video;
    badge.textContent = callbacks.clock(active.chunk.start + v.currentTime) || "";
    if (track && (v.paused || !following)) drawOutline(v.currentTime);
    seek.value = String(v.currentTime);
    progress();
    const duration = Number.isFinite(v.duration) ? v.duration : 0;
    elapsed.textContent = short(v.currentTime);
    remaining.textContent = `−${short(Math.max(0, duration - v.currentTime))}`;
  }
  /** Jump within the clip, stepping into the neighbouring clip when it runs past an edge. @param {number} delta */
  function skip(delta) {
    if (!active) return;
    const video = active.video;
    if (video.readyState === 0) return;
    const duration = Number.isFinite(video.duration) ? video.duration : video.currentTime;
    const target = video.currentTime + delta;
    const playing = !video.paused;
    if (target < 0.15 && active.chunk.previous !== null) {
      void load(active.chunk.start + target, playing); return;
    }
    if (target > duration - 0.15 && active.chunk.next !== null) {
      void load(active.chunk.start + target, playing); return;
    }
    video.currentTime = Math.max(0, Math.min(duration, target));
    update();
  }
  /** @param {unknown} error */
  function failed(error) {
    if (!alive) return;
    callbacks.status(error instanceof Error ? error.message : "Couldn’t open this video. Try another time.");
    retry.hidden = false; retry.disabled = false;
    play.disabled = !active;
    seek.disabled = !active;
  }
  /** @param {Chunk|null} chunk */
  function paintClips(chunk) {
    previousClip.disabled = chunk?.previous == null;
    nextClip.disabled = chunk?.next == null;
  }
  function cancelAhead() {
    preparing?.abort(); preparing = null; ahead = null;
    for (const slot of slots) if (slot !== active && slot !== previous) {
      slot.release(); slots.delete(slot);
    }
  }
  /** @param {Slot} slot */
  async function validate(slot) {
    // HEAD is deliberately no-store: even a fully buffered recording must not
    // bypass the server's account/retention checks on a new selection.
    const response = await fetch(slot.chunk.url, { method: "HEAD", cache: "no-store",
      credentials: "omit", referrerPolicy: "no-referrer", signal: slot.controller.signal });
    if (!response.ok) throw new Error(response.status === 410
      ? "This video has been deleted. Pick another time."
      : "This video link expired. Tap Try again.");
  }
  /** @param {Chunk} chunk @returns {Slot} */
  function obtain(chunk) {
    const existing = [...slots].find((s) => !s.video.error && key(s.chunk) === key(chunk) && s.expires > now() + 20);
    if (existing) { existing.chunk = chunk; existing.check = null; return existing; }
    for (const slot of slots) if (slot !== active && slot !== previous) {
      slot.release(); slots.delete(slot);
    }
    const src = imageURL(chunk.url);
    if (!src) throw new Error("This video isn’t available.");
    const video = h("video", { playsinline: true, preload: "auto", crossorigin: "anonymous",
      "aria-label": "Recorded kitchen footage", "aria-hidden": "true" });
    video.muted = true;
    video.playbackRate = speed;
    const controller = new AbortController();
    let released = false;
    /** @type {()=>void} */ let cancelReady = () => {};
    /** @type {Promise<void>} */
    const ready = new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error("This video is taking too long. Try again or pick another time.")), 15000);
      const finish = () => { clearTimeout(timeout); resolve(); };
      video.addEventListener("loadeddata", finish, { once: true });
      video.addEventListener("error", () => { clearTimeout(timeout); reject(new Error("Couldn’t load this video. Try another time.")); }, { once: true });
      cancelReady = () => { clearTimeout(timeout); reject(new Error("Recording selection changed.")); };
    });
    /** @type {()=>void} */ let cancelBuffer = () => {};
    /** @type {Promise<void>} */
    const buffered = new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error("The next clip is still loading. Try again.")), 20000);
      video.addEventListener("canplaythrough", () => { clearTimeout(timeout); resolve(); }, { once: true });
      video.addEventListener("error", () => { clearTimeout(timeout); reject(new Error("Couldn’t load the next clip.")); }, { once: true });
      cancelBuffer = () => { clearTimeout(timeout); reject(new Error("Recording selection changed.")); };
    });
    void buffered.catch(() => {});
    // A cancelled preload can finish after navigation; it must not create an
    // unhandled rejection or replace the currently selected recording.
    void ready.catch(() => {});
    const slot = { chunk, video, ready, buffered, expires: chunk.expires, check: null, controller, release: () => {
      if (released) return;
      released = true; controller.abort(); cancelReady(); cancelBuffer(); video.pause();
      video.removeAttribute("src"); video.load(); video.remove();
    } };
    slots.add(slot); stage.append(video);
    video.addEventListener("timeupdate", () => {
      if (active !== slot) return;
      update();
      if (video.duration - video.currentTime < 3 && ahead) {
        void ahead.promise.then((next) => {
          if (!next.check) next.check = validate(next);
          return next.check;
        }).catch(() => {});
      }
    });
    video.addEventListener("seeked", () => { if (active === slot) update(); });
    video.addEventListener("click", () => {
      if (active !== slot || video.readyState === 0) return;
      if (video.paused) void resume();
      else video.pause();
    });
    video.addEventListener("play", () => {
      if (active !== slot) return;
      if (slot.expires <= now() + 15) { video.pause(); void resume(); return; }
      setPlayGlyph(true);
    });
    video.addEventListener("playing", () => {
      if (active === slot) {
        followPlayback();
        if (!ahead) prepareNext(slot);
      }
    });
    video.addEventListener("pause", () => { if (active === slot) setPlayGlyph(false); });
    video.addEventListener("error", () => {
      if (active === slot) {
        selectedAt = slot.chunk.start + video.currentTime;
        failed(new Error("This video stopped loading. Try again or pick another time."));
      }
    });
    video.addEventListener("ended", () => { if (active === slot) void advance(slot); });
    video.src = src; video.load();
    return slot;
  }
  /** @param {Slot} slot @param {number} offset @param {boolean} autoplay @param {boolean} [adjacent] */
  function activate(slot, offset, autoplay, adjacent = false) {
    const old = active;
    if (old !== slot) {
      if (old) { old.video.removeAttribute("data-active"); old.video.setAttribute("aria-hidden", "true"); old.video.pause(); }
      previous = old; active = slot;
    }
    slot.video.setAttribute("data-active", ""); slot.video.removeAttribute("aria-hidden");
    if (Math.abs(slot.video.currentTime - offset) > 0.05) slot.video.currentTime = offset;
    slot.video.playbackRate = speed;
    seek.max = String(slot.video.duration); play.disabled = seek.disabled = false;
    paintClips(slot.chunk);
    retry.hidden = true;
    setPlayGlyph(false); update();
    const gap = adjacent && old && old !== slot ? slot.chunk.start - old.chunk.end : 0;
    callbacks.status(gap > 2 ? `Nothing was recorded for ${short(gap)}, so it skipped ahead.` : "");
    callbacks.changed(slot.chunk, slot.chunk.start + offset);
    cancelAhead();
    if (autoplay) {
      const selected = generation;
      void start(slot, selected).catch((error) => {
        if (error instanceof DOMException && error.name === "AbortError") return;
        if (alive && active === slot && generation === selected) failed(error);
      });
    }
  }
  /** @param {Slot} slot @param {number} selected */
  async function start(slot, selected) {
    const nearEnd = slot.video.duration - slot.video.currentTime < 4;
    if (nearEnd && !ahead && slot.chunk.next !== null) prepareNext(slot);
    if (nearEnd && ahead) {
      // Exact time jumps can land just before a boundary. Buffer before motion
      // starts rather than playing a fraction of a second and then freezing.
      callbacks.status("Loading the next clip…");
      const next = await ahead.promise;
      if (!next.check) next.check = validate(next);
      await next.check;
    }
    if (!alive || selected !== generation || active !== slot) return;
    callbacks.status("");
    await slot.video.play();
  }

  /** @param {Slot} slot */
  function prepareNext(slot) {
    preparing?.abort(); preparing = null; ahead = null;
    for (const s of slots) if (s !== active && s !== previous) { s.release(); slots.delete(s); }
    if (slot.chunk.next === null) return;
    const controller = preparing = new AbortController();
    const at = slot.chunk.next;
    const promise = (async () => {
      const chunk = await getFootageChunk(at, controller.signal);
      if (!alive || active !== slot || controller.signal.aborted) throw new Error("Recording selection changed.");
      const next = obtain(chunk);
      await next.buffered;
      return next;
    })();
    ahead = { at, promise }; void promise.catch(() => {});
  }
  /** @param {Slot} ended */
  async function advance(ended) {
    if (ended.chunk.next === null) { callbacks.status("That’s the newest video saved so far."); return; }
    selectedAt = ended.chunk.next;
    const selected = generation;
    try {
      if (!ahead) prepareNext(ended);
      const prepared = ahead;
      if (!prepared) return;
      const slot = await prepared.promise;
      if (slot.expires <= now() + 15) { await load(ended.chunk.next, true, true); return; }
      if (!slot.check) slot.check = validate(slot);
      await slot.check;
      if (!alive || generation !== selected || active !== ended) return;
      activate(slot, 0, true, true);
    } catch (error) { if (alive && generation === selected) failed(error); }
  }
  /** @param {number} at @param {boolean} [autoplay] @param {boolean} [fromStart] */
  async function load(at, autoplay = false, fromStart = false) {
    selectedAt = at; retry.disabled = true;
    const selected = ++generation;
    selecting?.abort(); selecting = new AbortController(); cancelAhead();
    active?.video.pause(); play.disabled = seek.disabled = true;
    callbacks.status("Opening…");
    try {
      const chunk = await getFootageChunk(at, selecting.signal);
      if (!alive || selected !== generation) return;
      const slot = obtain(chunk);
      await slot.ready;
      if (!alive || selected !== generation) return;
      activate(slot, fromStart ? 0 : chunk.offset, autoplay, fromStart);
    } catch (error) { if (alive && selected === generation) failed(error); }
  }
  async function resume() {
    if (!active) return;
    if (active.video.ended && active.chunk.next !== null) {
      await load(active.chunk.next, true, true); return;
    }
    const slot = active, at = slot.chunk.start + slot.video.currentTime;
    selectedAt = at;
    const selected = ++generation;
    selecting?.abort(); selecting = new AbortController(); play.disabled = true;
    try {
      // Revalidate without discarding a useful preload on an ordinary pause.
      // Expired URLs reload through load(); buffered bytes alone cannot resume.
      const fresh = await getFootageChunk(at, selecting.signal);
      if (!alive || selected !== generation || active !== slot) return;
      if (key(fresh) !== key(slot.chunk) || slot.expires <= now() + 20) {
        await load(at, true); return;
      }
      slot.chunk = fresh;
      paintClips(fresh);
      if (ahead) void ahead.promise.then((next) => { next.check = null; }).catch(() => {});
      callbacks.changed(fresh, at);
      play.disabled = false;
      await start(slot, selected);
    } catch (error) { if (alive && selected === generation) failed(error); }
  }
  function stop() {
    alive = false; generation++; selecting?.abort(); preparing?.abort();
    for (const slot of slots) slot.release();
    slots.clear();
  }
  function snapshot() {
    const slot = active, video = slot?.video;
    if (!slot || !video || play.disabled || video.seeking || video.error ||
      video.readyState < HTMLMediaElement.HAVE_CURRENT_DATA || !video.videoWidth) return null;
    video.pause();
    const at = slot.chunk.start + video.currentTime;
    const canvas = h("canvas", { width: video.videoWidth, height: video.videoHeight });
    const drawing = canvas.getContext("2d");
    if (!drawing) return null;
    drawing.drawImage(video, 0, 0);
    return { at, canvas };
  }
  return { element, load, stop, snapshot, skip,
    /** @param {Track|null} selected */
    mark(selected) { track = selected; overlay.removeAttribute("data-visible"); },
    get current() { return active?.chunk || null; },
    get playing() { return Boolean(active && !active.video.paused); },
  };
}
