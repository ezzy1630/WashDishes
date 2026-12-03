import { getProofJPEG } from "../api.js";
import { button, h, icon, openSheet, segmented } from "../ui.js";

/** @typedef {"pair"|"collage"} ProofView */
/** @typedef {Pick<import("../types.js").Week["dishes"][number], "id"|"title">} Dish */

/** @param {HTMLImageElement} image @param {File} file */
function showJPEG(image, file) {
  if (image.src.startsWith("blob:")) URL.revokeObjectURL(image.src);
  const url = URL.createObjectURL(file);
  image.onload = image.onerror = () => URL.revokeObjectURL(url);
  image.src = url;
}

/** @param {Dish} dish @param {Promise<File>|null} [pair] */
export function previewCollage(dish, pair = null) {
  const lifetime = new AbortController();
  const image = h("img", { class: "proof-collage", hidden: true });
  const status = h("p", { class: "help proof-status", role: "status" });
  /** @type {Map<ProofView, Promise<File>>} */
  const files = new Map();
  if (pair) files.set("pair", pair);
  /** @type {ProofView} */
  let selected = "pair";
  /** @type {File|null} */
  let file = null;
  const share = button("", async () => {
    if (!file || lifetime.signal.aborted) return;
    status.textContent = "";
    try {
      await navigator.share({ files: [file] });
    } catch (error) {
      if (!(error instanceof DOMException && error.name === "AbortError"))
        status.textContent = "Sharing didn’t open. Download the JPEG and attach it in Messages.";
    }
  }, "primary");
  share.append(icon("share"), "Share JPEG");
  const save = h("a", { class: "secondary", hidden: true }, "Download JPEG");
  const retry = button("Try again", () => void load(selected), "secondary");
  const views = h("div", { class: "proof-views" });
  function releaseDownload() {
    if (save.href.startsWith("blob:")) URL.revokeObjectURL(save.href);
    save.removeAttribute("href");
  }

  /** @param {ProofView} view */
  async function load(view) {
    selected = view;
    const full = view === "collage";
    views.replaceChildren(segmented("Number of proof photos",
      [{ value: "pair", label: "2 Photos" }, { value: "collage", label: "4 Photos" }],
      view, (next) => void load(next === "collage" ? "collage" : "pair")));
    file = null;
    releaseDownload();
    image.hidden = share.hidden = save.hidden = retry.hidden = true;
    status.textContent = "Loading the proof JPEG…";
    let pending = files.get(view);
    if (!pending) {
      pending = getProofJPEG(dish.id, view, lifetime.signal);
      files.set(view, pending);
    }
    try {
      const jpeg = await pending;
      if (lifetime.signal.aborted || view !== selected) return;
      file = jpeg;
      image.alt = full
        ? `${dish.title}: before, two photos in use, and still there after the deadline`
        : `${dish.title} in use and still there after the deadline`;
      showJPEG(image, file);
      image.hidden = false;
      share.hidden = typeof navigator.share !== "function" || !navigator.canShare?.({ files: [file] });
      save.href = URL.createObjectURL(file);
      save.download = file.name;
      save.hidden = false;
      status.textContent = share.hidden
        ? "Download the JPEG to attach it in Messages."
        : "Choose Messages in the share sheet to attach this JPEG.";
    } catch (error) {
      if (files.get(view) === pending) files.delete(view);
      if (lifetime.signal.aborted || view !== selected) return;
      status.textContent = error instanceof Error ? error.message : "The proof JPEG couldn’t be loaded.";
      retry.hidden = false;
    }
  }

  openSheet(`${dish.title} proof`, h("div", { class: "proof-sheet" },
    views, image, status, h("div", { class: "proof-actions" }, share, save, retry)),
  { onclose: () => {
    lifetime.abort();
    releaseDownload();
  } });
  void load("pair");
}

/** The proof photos as one tappable media frame; tapping opens the preview and share sheet. @param {Dish} dish */
export function verifiedProof(dish) {
  const preview = h("img", {
    class: "proof-use", hidden: true,
    alt: `${dish.title} in use and still there after the deadline`,
  });
  const status = h("span", { class: "media-wait", role: "status" }, "Loading the proof photos…");
  /** @type {Promise<File>|null} */
  let pair = getProofJPEG(dish.id, "pair");
  const frame = h("button", {
    type: "button", class: "proof-frame", "aria-label": "Preview or share proof",
    onclick: () => previewCollage(dish, pair),
  }, preview, status, h("span", { class: "zoom-hint", "aria-hidden": "true" }, icon("expand")));
  const section = h("div", { class: "verified-proof" }, frame);
  void pair.then((file) => {
    if (!section.isConnected) return;
    showJPEG(preview, file);
    preview.hidden = false;
    status.hidden = true;
  }).catch(() => {
    pair = null;
    if (section.isConnected) status.textContent = "The proof photos couldn’t be loaded. Tap to try again.";
  });
  return section;
}
