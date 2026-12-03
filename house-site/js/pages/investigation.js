import { investigateDish } from "../api.js";
import { button, closeSheet, h, openSheet } from "../ui.js";

/** @typedef {import("../types.js").InvestigationBox} Box */
/** @typedef {[number, number]} Point */

/** @param {{at:number, canvas:HTMLCanvasElement}} frame
 * @param {(result:Awaited<ReturnType<typeof investigateDish>>, at:number)=>void} results
 * @param {string} time */
export function selectDish(frame, results, time) {
  const canvas = frame.canvas;
  canvas.setAttribute("aria-label", "Paused kitchen frame");
  canvas.setAttribute("role", "img");
  const outline = h("div", { class: "dish-selection-outline", "aria-hidden": "true", hidden: true });
  const stage = h("div", { class: "dish-selection" }, canvas, outline);
  const help = h("p", { class: "help" }, `Paused at ${time}. Tap the dish or drag a box around it.`);
  const error = h("p", { role: "alert", class: "form-error" });
  const submit = h("button", { type: "submit", class: "primary", disabled: true }, "Find earlier sightings");
  let sending = false;
  /** @type {Box|null} */ let box = null;
  /** @type {{point:Point, id:number}|null} */ let start = null;
  const coordinates = ["Left", "Top", "Width", "Height"].map((label) => h("input", {
    type: "number", min: 0, max: 100, step: "any", inputmode: "decimal", "aria-label": `${label} percent`,
  }));
  /** @param {Box|null} value */
  function paint(value) {
    box = value && value.every(Number.isFinite) && value[0] >= 0 && value[1] >= 0
      && value[2] >= 0.005 && value[3] >= 0.005 && value[0] + value[2] <= 1.000001
      && value[1] + value[3] <= 1.000001 ? value : null;
    submit.disabled = !box;
    outline.hidden = !box;
    if (box) [outline.style.left, outline.style.top, outline.style.width, outline.style.height] = box.map((n) => `${n * 100}%`);
  }
  coordinates.forEach((input) => input.addEventListener("input", () => {
    const [x, y, w, h] = coordinates.map((field) => field.valueAsNumber / 100);
    paint([x, y, w, h]);
  }));
  /** @param {PointerEvent} event @returns {Point} */
  function point(event) {
    const r = canvas.getBoundingClientRect();
    const clamp = (/** @type {number} */ n) => Math.min(1, Math.max(0, n));
    return [clamp((event.clientX - r.left) / r.width), clamp((event.clientY - r.top) / r.height)];
  }
  /** @param {PointerEvent} event @param {boolean} [ended] */
  function move(event, ended = false) {
    if (start?.id !== event.pointerId) return;
    const [sx, sy] = start.point, [ex, ey] = point(event);
    const w = Math.abs(ex - sx), h = Math.abs(ey - sy);
    /** @type {Box} */
    const next = ended && Math.max(w, h) < 0.01
      ? [Math.max(0, Math.min(0.84, ex - 0.08)), Math.max(0, Math.min(0.84, ey - 0.08)), 0.16, 0.16]
      : [Math.min(sx, ex), Math.min(sy, ey), w, h];
    next.forEach((n, i) => { coordinates[i].value = String(Number((n * 100).toFixed(4))); });
    paint(next);
  }
  stage.addEventListener("pointerdown", (event) => {
    if (sending || !event.isPrimary || event.button !== 0) return;
    start = { point: point(event), id: event.pointerId };
    stage.setPointerCapture(event.pointerId);
  });
  stage.addEventListener("pointermove", (event) => move(event));
  stage.addEventListener("pointerup", (event) => {
    move(event, true);
    if (start?.id === event.pointerId) start = null;
  });
  stage.addEventListener("pointercancel", (event) => { if (start?.id === event.pointerId) start = null; });

  const controller = new AbortController();
  const progress = h("p", { role: "status", class: "help" });
  const form = h("form", { class: "investigation-form", onsubmit: async (/** @type {SubmitEvent} */ event) => {
    event.preventDefault();
    if (!box || sending) return;
    sending = true;
    for (const input of coordinates) input.disabled = true;
    submit.disabled = true;
    error.textContent = "";
    try {
      progress.textContent = "Submitting the selection…";
      const result = await investigateDish(frame.at, box, controller.signal, () => {
        progress.textContent = "Searching saved footage. This can take about a minute.";
      });
      if (controller.signal.aborted) return;
      results(result, frame.at);
      if (form.isConnected) closeSheet();
    } catch (problem) {
      error.textContent = problem instanceof Error ? problem.message : "Couldn’t search the footage.";
    } finally {
      sending = false;
      for (const input of coordinates) input.disabled = false;
      progress.textContent = "";
      submit.disabled = !box;
    }
  } },
    help, stage,
    h("details", { class: "learning-coordinates" },
      h("summary", {}, "Enter box coordinates"),
      h("p", { class: "help" }, "Use percentages of the frame. Keep the whole box inside it."),
      h("div", { class: "learning-box-fields" },
        ...coordinates.map((input, i) => h("label", {}, ["Left", "Top", "Width", "Height"][i], input)),
      ),
    ),
    error, progress, submit,
  );
  openSheet("Select the dish", form, { onclose: () => controller.abort() });
}
