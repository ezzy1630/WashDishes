import {
  learningFeed,
  learningAnswer,
  learningFeedback,
  learningPrompt,
} from "./learning-contracts.js";
import { HOUSE_API_ORIGIN } from "../config.js";
import { accessToken, mock } from "./auth.js";
import * as parse from "./contracts.js";
const origin = mock ? location.origin : HOUSE_API_ORIGIN;
const offlineMessage = "Can’t reach the kitchen right now.";
/** @typedef {{public?:boolean, body?:unknown, signal?:AbortSignal, jpeg?:boolean}} RequestOptions */
export class HouseError extends Error {
  /** @param {string} message @param {number} status */
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}
/** @param {string} path @param {RequestOptions} [options] @returns {Promise<unknown>} */
async function request(path, options = {}) {
  const started = Date.now();
  for (let attempt = 0; ; attempt++) {
    try {
      return await requestOnce(path, options);
    } catch (error) {
      const transient =
        error instanceof HouseError &&
        (error.status === 0 || error.status === 429 || error.status >= 500);
      if (
        !transient ||
        options.body !== undefined ||
        options.signal?.aborted ||
        attempt >= 2 ||
        Date.now() - started > 8000
      )
        throw error;
      await new Promise((resolve) => setTimeout(resolve, 500 + attempt * 1000));
    }
  }
}
/** @param {string} path @param {RequestOptions} [options] @returns {Promise<unknown>} */
async function requestOnce(path, options = {}) {
  const headers = new Headers({ Accept: options.jpeg ? "image/jpeg" : "application/json" });
  if (!options.public) {
    const token = await accessToken();
    if (!token) throw new HouseError("Please sign in again.", 401);
    headers.set("Authorization", `Bearer ${token}`);
  }
  if (options.body !== undefined)
    headers.set("Content-Type", "application/json");
  const controller = new AbortController();
  const abort = () => controller.abort();
  const timeout = setTimeout(abort, 15000);
  if (options.signal?.aborted) abort();
  else options.signal?.addEventListener("abort", abort, { once: true });
  let response, data;
  try {
    response = await fetch(`${origin}/house/api${path}`, {
      method: options.body === undefined ? "GET" : "POST",
      headers,
      body:
        options.body === undefined ? undefined : JSON.stringify(options.body),
      keepalive: options.body !== undefined,
      cache: "no-store",
      credentials: "omit",
      referrerPolicy: "no-referrer",
      signal: controller.signal,
    });
    if (options.jpeg && response.ok && response.headers.get("Content-Type") === "image/jpeg")
      return await response.blob();
    data = await response.json().catch(() => null);
  } catch {
    throw new HouseError(offlineMessage, 0);
  } finally {
    clearTimeout(timeout);
    options.signal?.removeEventListener("abort", abort);
  }
  if (!response.ok) {
    const detail =
      data &&
      typeof data === "object" &&
      "detail" in data &&
      typeof data.detail === "string"
        ? data.detail
        : "That didn’t go through. Please try again.";
    throw new HouseError(
      response.status >= 500 ? offlineMessage : detail,
      response.status,
    );
  }
  return data;
}
/** @template T @param {Promise<unknown>} response @param {(value:unknown)=>T} parser */
async function parsed(response, parser) {
  const value = await response;
  try {
    return parser(value);
  } catch {
    throw new HouseError("Something went wrong on our end. Try again.", 502);
  }
}
export const getMe = () => parsed(request("/me"), parse.me);
export const getFootage = () => parsed(request("/footage"), parse.footage);
/** @param {number} at @param {AbortSignal} [signal] */
export const getFootageChunk = (at, signal) =>
  parsed(request(`/footage/chunk?at=${encodeURIComponent(at)}`, { signal }), parse.footageChunk);
/** @param {string} [start] */
export const getWeek = (start = "") =>
  parsed(
    request(`/week?compact=true&include_guess=false${start ? `&start=${encodeURIComponent(start)}` : ""}`),
    parse.week,
  );
/** @param {string|number} dish @returns {Promise<import("./types.js").DishPresence>} */
export const getDishPresence = (dish) =>
  parsed(request(`/dishes/${encodeURIComponent(dish)}/prior-presence`), (value) => {
    if (!value || typeof value !== "object" || !("location" in value) || typeof value.location !== "string"
      || !("moments" in value) || !Array.isArray(value.moments))
      throw new Error("Invalid earlier camera activity");
    return { location: value.location, moments: value.moments.map((/** @type {unknown} */ moment) => {
      if (!moment || typeof moment !== "object" || !("start" in moment) || !("end" in moment)
        || !("at" in moment) || !("seconds" in moment) || !("thumbnail_url" in moment))
        throw new Error("Invalid activity moment");
      const { start, end, at, seconds, thumbnail_url } = moment;
      if (typeof start !== "number" || typeof end !== "number" || typeof at !== "number"
        || typeof seconds !== "number" || ![start, end, at, seconds].every(Number.isFinite)
        || start <= 0 || at < start || at > end || seconds < 0 || seconds > end - start
        || typeof thumbnail_url !== "string")
        throw new Error("Invalid activity moment");
      return { start, end, at, seconds, thumbnail_url };
    }) };
  });
/** @param {string|number} id @param {"pair"|"collage"} view @param {AbortSignal} [signal] */
export async function getProofJPEG(id, view, signal) {
  const image = await request(`/dishes/${encodeURIComponent(id)}/proof.jpg?view=${view}`, { jpeg: true, signal });
  if (!(image instanceof Blob) || !image.size)
    throw new HouseError("The proof photo couldn’t be loaded.", 502);
  return new File([image], `dish-${id}-proof.jpg`, { type: "image/jpeg" });
}
/** @param {string|number} dish @param {string} evidence @param {AbortSignal} signal */
export async function getCleanupPhoto(dish, evidence, signal) {
  const blob = await request(`/dishes/${encodeURIComponent(dish)}/cleanup-photos/${encodeURIComponent(evidence)}`, { jpeg: true, signal });
  if (!(blob instanceof Blob) || !blob.size) throw new HouseError("The cleanup photo couldn’t be loaded.", 502);
  return blob;
}
/** @param {string|number} dish @param {AbortSignal} signal */
export async function getPutDownPhoto(dish, signal) {
  const blob = await request(`/dishes/${encodeURIComponent(dish)}/put-down.jpg`, { jpeg: true, signal });
  if (!(blob instanceof Blob) || !blob.size) throw new HouseError("The put-down photo couldn’t be loaded.", 502);
  return blob;
}
/** @param {string|number} dish @param {AbortSignal} signal @param {'sightings'|'activity'|'sequence'} [view] */
export async function getSightings(dish, signal, view = "sightings") {
  const blob = await request(`/dishes/${encodeURIComponent(dish)}/sightings.jpg` + (view === "sightings" ? "" : `?view=${view}`), { jpeg: true, signal });
  if (!(blob instanceof Blob) || !blob.size) throw new HouseError("The sightings couldn’t be loaded.", 502);
  return blob;
}
/** @param {string} token @param {string} password */
export const redeem = (token, password) =>
  parsed(
    request("/join", { public: true, body: { token, password } }),
    parse.join,
  );
/** @param {string} token */
export const getJoinOptions = (token) =>
  parsed(request("/join-options", { public: true, body: { token } }), parse.joinOptions);
/** @param {string} token @param {number} residentId @param {string} password */
export const joinHouse = (token, residentId, password) =>
  parsed(request("/join-house", { public: true, body: { token, resident_id: residentId, password } }), parse.join);
/** @param {import('./types.js').Visit} visit @param {'name'|'split'|'dispute'|'settle'|'verdict'} action @param {unknown} body */
export const act = (visit, action, body) => {
  const resource = visit.item_id === null ? "visits" : "dishes";
  return parsed(request(`/${resource}/${encodeURIComponent(visit.item_id ?? visit.id)}/${action}`, { body }),
    (value) => visit.item_id === null ? parse.visit(value) : null);
};
/** @param {string|number} id @param {string} [start] */
export const getVisitGuess = (id, start) => parsed(
  request(`/visits/${encodeURIComponent(id)}/guess${start ? `?start=${encodeURIComponent(start)}` : ""}`),
  parse.visitGuess,
);
/** @param {string|number} id */
export const reportWashed = (id) => request(`/dishes/${encodeURIComponent(id)}/washed`, { body: {} });
/** @param {string|number} id */
export const reportNotDish = (id) => request(`/dishes/${encodeURIComponent(id)}/verdict`, { body: { verdict: "not_dish" } });
/** @param {string|number} dish @param {string} evidence */
export const flagSighting = (dish, evidence) =>
  parsed(request(`/dishes/${encodeURIComponent(dish)}/sightings/feedback`, { body: { evidence_id: evidence } }), learningFeedback);
/** @param {number} at @param {import('./types.js').InvestigationBox} box @param {AbortSignal} signal @param {()=>void} searching */
export async function investigateDish(at, box, signal, searching) {
  let result = await parsed(request("/investigations", { body: { at, box }, signal }), parse.investigation);
  for (let attempt = 0; result.status === "running" && !signal.aborted && attempt < 50; attempt++) {
    if (attempt === 0) searching();
    await new Promise((resolve) => setTimeout(resolve, 2000));
    if (signal.aborted) break;
    result = await parsed(request(`/investigations/${encodeURIComponent(result.job || "")}`, { signal }), parse.investigation);
  }
  return result;
}

export const getLearning = () => parsed(request("/learning"), learningFeed);
/** @param {number} id @param {string} answer @param {{box: import('./learning-contracts.js').LearningBox, kind:string}|null} value @param {string} [visit_id] */
export const answerLearning = (id, answer, value, visit_id) =>
  parsed(
    request(`/learning/${id}/answer`, { body: visit_id ? { answer, visit_id } : { answer, value } }),
    learningAnswer,
  );
/** @param {number} id */
export const undoLearning = (id) =>
  request(`/learning/labels/${id}/undo`, { body: {} });
/** @param {string|number} id */
export const feedbackLearning = (id) =>
  parsed(
    request(`/visits/${encodeURIComponent(id)}/feedback`, {
      body: { task: "missed" },
    }),
    learningFeedback,
  );
/** @param {string|number} id */
export const getCaseLearning = (id) =>
  parsed(request(`/visits/${encodeURIComponent(id)}/learning-prompt`, { body: {} }), learningPrompt);
/** @param {number} id @param {string} [visit_id] */
export const markLearningDisplayed = (id, visit_id) =>
  request(`/learning/${id}/displayed`, { body: { visit_id } });
