import { flagSighting, getCleanupPhoto, getProofJPEG, getPutDownPhoto, getSightings } from "../api.js";
import { button, h, icon, openSheet } from "../ui.js";

/** @typedef {import("../dishes.js").Item} Item */
/** @typedef {import("../dishes.js").Dish} Dish */
/** @typedef {{key:string, name:string, label:string, views?:[string,string,string][], view?:string, load:() => Promise<File>}} Proof */

/** @type {Map<string, Promise<File>>} */
const files = new Map();
/** @type {Map<string|number, string>} Which layout each dish shows (two or four photos). */
export const layouts = new Map();

export function clearProofs() {
  files.clear();
  layouts.clear();
}

/** @param {Item} item @param {Dish|undefined} dish */
function version(item, dish) {
  return JSON.stringify([item.resident_name || "", item.evidence_id || "", dish?.verified_proof || null,
    item.handling_at || "", item.put_down_at || "", item.sightings.map((s) => s.id)]);
}

/** @param {string} key @param {() => Promise<Blob>} load @param {string} name */
function cached(key, load, name) {
  let file = files.get(key);
  if (!file) {
    file = load().then((blob) => blob instanceof File ? blob : new File([blob], name, { type: "image/jpeg" }));
    file.catch(() => files.delete(key));
    files.set(key, file);
  }
  return file;
}

/** @param {{id:string|number, title:string, put_down_at:string|null}} dish @returns {Proof[]} */
export function putDownProofs({ id, title, put_down_at }) {
  if (!put_down_at) return [];
  const name = `dish-${id}-put-down.jpg`;
  const key = `putdown-${id}-${put_down_at}`;
  return [{ key, name, label: `${title} being put down, then still there later`,
    load: () => cached(key, () => getPutDownPhoto(id, new AbortController().signal), name) }];
}

/** @param {Item} item @param {Dish|undefined} dish @returns {Proof[]} */
export function proofsFor(item, dish) {
  const layout = layouts.get(item.id);
  const v = version(item, dish);
  /** @type {Proof[]} */
  const proofs = [];
  if (dish?.verified_proof) {
    const view = layout === "collage" ? "collage" : "pair";
    const name = `dish-${item.id}-${view}.jpg`;
    const key = `proof-${item.id}-${view}-${v}`;
    proofs.push({ key, name, view, label: `${item.title} in use and still out after the deadline`,
      views: [["pair", "2 Photos", "Two photos"], ["collage", "4 Photos", "Four photos"]],
      load: () => cached(key, () => getProofJPEG(item.id, view), name) });
  }
  proofs.push(...putDownProofs(item));
  if (item.handling_at) {
    const view = layout === "sequence" ? "sequence" : "activity";
    const name = `kitchen-${item.id}-${view}.jpg`;
    const key = `handling-${item.id}-${view}-${v}`;
    proofs.push({ key, name, view, label: `${item.title} being handled, then still out later`,
      views: [["activity", "2 Photos", "Two photos"], ["sequence", "4 Photos", "Four photos"]],
      load: () => cached(key, () => getSightings(item.id, new AbortController().signal, view), name) });
  }
  if (item.sightings.length === 2) {
    const name = `kitchen-sightings-${item.id}.jpg`;
    const key = `sightings-${item.id}-${v}`;
    proofs.push({ key, name, label: `${item.title} seen at ${item.location}, then still there after the deadline`,
      load: () => cached(key, () => getSightings(item.id, new AbortController().signal), name) });
  }
  if (item.evidence_id) {
    const evidence = item.evidence_id;
    const name = `kitchen-${item.id}-photo.jpg`;
    const key = `evidence-${item.id}-${v}`;
    proofs.push({ key, name, label: `${item.title} at ${item.location}`,
      load: () => cached(key, () => getCleanupPhoto(item.id, evidence, new AbortController().signal), name) });
  }
  return proofs;
}

/** @param {File} file @param {HTMLElement} status @param {string} [text] */
export async function send(file, status, text = "") {
  status.textContent = "";
  if (typeof navigator.share === "function" && navigator.canShare?.({ files: [file] })) {
    const linked = { files: [file], text };
    try {
      await navigator.share(text && navigator.canShare(linked) ? linked : { files: [file] });
      return;
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
    }
  }
  const url = URL.createObjectURL(file);
  const link = h("a", { href: url, download: file.name, hidden: true });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
  status.textContent = "Saved the JPEG. Attach it in Messages.";
}

/** @param {string} label @param {File} file @param {HTMLElement} status @param {string} [text] */
export function enlarge(label, file, status, text = "") {
  const url = URL.createObjectURL(file);
  const picture = h("img", { class: "proof-collage", src: url, alt: label });
  const share = button("", () => void send(file, status, text), "primary");
  share.append(icon("share"), "Send to House Chat");
  openSheet(label, [h("figure", { class: "proof-sheet" }, picture), h("div", { class: "proof-actions" }, share)],
    { onclose: () => URL.revokeObjectURL(url) });
}

/** @param {Item} item @param {HTMLElement} status */
export async function flagWrong(item, status) {
  const evidence = item.sightings[1]?.id;
  if (!evidence) return;
  try {
    await flagSighting(item.id, evidence);
    status.textContent = "Flag saved for camera review.";
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : "Couldn’t save. Try again.";
  }
}
