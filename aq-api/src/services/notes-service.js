/* notes-service.js - lecture notes for a video: start them, follow progress, serve the files.

   What:  the Python worker generates the notes; this service remembers each job per video
          in the `notes_jobs` table so finished notes are reused (a cache shared by all users).
   How it fits: routes/notes.js calls status() / list() / start() / file().
   Rules:
     - one live job (queued / running / done) per video across all users
       (a partial unique index in the DB + an in-process lock);
     - start(): a ready video returns immediately (cached); a running one returns its progress;
       otherwise a new job is started in the worker;
     - worker job ids are lost when the worker restarts: a 404 from it marks the record
       "expired" (a new job may then be started);
     - a new job uses the user's provider + key for task "notes" (ai.resolve: user key, else the
       worker's server key, else 409 ai_key_required). Cached notes never need a key.
   States: DB status queued/running/done/error/expired -> UI state queued/running/ready/error/none.
   Read next: services/smart-service.js */
import { HttpError } from "../utils/http-errors.js";
import { JOB_ID_RE } from "../utils/validate.js";
import { nowIso, short, createKeyedLock, inProgressFields, startFailedError } from "./job-helpers.js";

const PUBLIC_STATE = { queued: "queued", running: "running", done: "ready", error: "error", expired: "none" };
const EXPIRED_MESSAGE = "Notes expired - generate again";

/** onChange(kind, ids, before, after) is called after every change (used by the dev tracker). */
export function createNotesService({ db, repo, py, ai, config, clock = Date.now, onChange = null }) {
  const timings = config.notes;
  const withLock = createKeyedLock();              // key: videoId

  // -------------------------------------------------------------------------
  // 1. Reading and writing notes_jobs rows
  // -------------------------------------------------------------------------

  const findLiveRow = (videoId) => db.prepare("SELECT * FROM notes_jobs WHERE video_id = ? AND status IN ('queued','running','done')").get(videoId) || null;
  const findLastRow = (videoId) => db.prepare("SELECT * FROM notes_jobs WHERE video_id = ? ORDER BY id DESC LIMIT 1").get(videoId) || null;
  const findRowById = (id) => db.prepare("SELECT * FROM notes_jobs WHERE id = ?").get(id);

  /** Updates the given columns (and updated_at) of one row, then tells onChange. */
  function updateRow(id, fields) {
    const columns = Object.keys(fields);
    const before = onChange && findRowById(id);
    db.prepare(`UPDATE notes_jobs SET ${columns.map((c) => c + " = ?").join(", ")}, updated_at = ? WHERE id = ?`)
      .run(...columns.map((c) => fields[c]), nowIso(), id);
    if (onChange) {
      const after = findRowById(id);
      onChange("notes", { videoId: after.video_id }, before, after);
    }
  }

  const markExpired = (row) => updateRow(row.id, { status: "expired", message: EXPIRED_MESSAGE, checked_at: clock() });

  /** Row -> what the UI sees. No row -> state "none". */
  function toPublic(videoId, row, extra = {}) {
    if (!row) return { videoId, state: "none", pct: 0, stage: "", message: "", error: "", jobId: null, pages: 0, ...extra };
    const state = PUBLIC_STATE[row.status];
    return {
      videoId, state, pct: state === "ready" ? 100 : row.pct, stage: row.stage, message: row.message,
      error: row.error, jobId: row.status === "expired" ? null : row.job_id,
      pages: state === "running" ? row.pages || 0 : 0,   // live preview pages (draft) while running
      ...extra
    };
  }

  // -------------------------------------------------------------------------
  // 2. Asking the worker
  // -------------------------------------------------------------------------

  /** Ask the worker how a queued/running job is doing (throttled). Network trouble keeps the record as it is. */
  async function refresh(row) {
    if (clock() - row.checked_at < timings.pollMinMs) return row;
    let answer;
    try { answer = await py.json(`/api/jobs/${row.job_id}`); } catch { return row; }
    if (answer.status === 404) { markExpired(row); return findRowById(row.id); }
    if (answer.status !== 200 || !answer.json) return row;

    const job = answer.json;
    if (job.status === "done") {
      updateRow(row.id, { status: "done", pct: 100, stage: "pdf", message: "Notes ready", error: "", checked_at: clock() });
    } else if (job.status === "error") {
      updateRow(row.id, { status: "error", error: short(job.error || "The notes engine reported an error."), message: short(job.error || "Error"), checked_at: clock() });
    } else {
      const pages = Number(job.pages);
      updateRow(row.id, { ...inProgressFields(row, job, clock),
        pages: Number.isFinite(pages) ? Math.max(row.pages || 0, Math.min(100, Math.round(pages))) : row.pages || 0 });
    }
    return findRowById(row.id);
  }

  /** A ready record: make sure the worker still has the files (definitive 404 -> expired). Checked at most every verifyMs. */
  async function verify(row, force = false) {
    if (!force && clock() - row.checked_at < timings.verifyMs) return row;
    try {
      const res = await py.raw(`/api/jobs/${row.job_id}/notes.html`, { method: "HEAD", timeout: timings.pyTimeoutMs });
      await res.body?.cancel();
      if (res.status === 404) markExpired(row);
      else updateRow(row.id, { checked_at: clock() });
      return findRowById(row.id);
    } catch {
      return row;
    }
  }

  /** The live row for a video, brought up to date (or null). */
  async function currentRow(videoId) {
    const row = findLiveRow(videoId);
    if (!row) return null;
    return row.status === "done" ? verify(row) : refresh(row);
  }

  // -------------------------------------------------------------------------
  // 3. Public functions (used by routes/notes.js)
  // -------------------------------------------------------------------------

  /** Status for the UI: {state: none|queued|running|ready|error, pct, stage, message, error, jobId}. */
  async function status(videoId) {
    const row = await currentRow(videoId);
    if (row) return toPublic(videoId, row);
    // Nothing live: show the last error/expiry so the UI can explain it.
    const last = findLastRow(videoId);
    return toPublic(videoId, last && (last.status === "error" || last.status === "expired") ? last : null);
  }

  /** Every record that is queued / running / ready (database only, no calls to the worker). */
  function list() {
    return db.prepare("SELECT * FROM notes_jobs WHERE status IN ('queued','running','done') ORDER BY id").all()
      .map((row) => toPublic(row.video_id, row));
  }

  /** Start notes for a video. -> {started: boolean, status}. `cached` is true when nothing new was started. */
  function start(user, videoId) {
    if (config.requireMembership && !repo.userHasVideo(user.id, videoId)) {
      return Promise.reject(new HttpError(403, "Add this video to one of your playlists first.", { code: "not_in_playlist" }));
    }
    return withLock(videoId, async () => {
      const existing = await currentRow(videoId);
      if (existing && existing.status !== "expired" && existing.status !== "error") {
        return { started: false, status: toPublic(videoId, existing, { cached: true }) };
      }
      const jobId = await startWorkerJob(user, videoId);
      const id = insertJobRow(videoId, jobId, user.id);
      if (onChange) onChange("notes", { videoId }, null, findRowById(id));
      return { started: true, status: toPublic(videoId, findRowById(id)) };
    });
  }

  /** The finished file for a video: a Response from the worker to stream through. Throws 404 when there is none.
      kind "draft" = the live preview of the pages finished so far (only while the job runs). */
  async function file(videoId, kind) {
    const row = findLiveRow(videoId);
    if (kind === "draft") {
      if (!row || row.status !== "running" || !row.pages) throw new HttpError(404, "No pages are ready yet.");
      const res = await py.raw(`/api/jobs/${row.job_id}/draft.html`);
      if (!res.ok) {
        await res.body?.cancel();
        throw new HttpError(404, "No pages are ready yet.");
      }
      return res;
    }
    if (!row || row.status !== "done") throw new HttpError(404, "Notes are not ready for this video.");
    const res = await py.raw(`/api/jobs/${row.job_id}/notes.${kind}`);
    if (res.status === 404) {
      await res.body?.cancel();
      markExpired(row);
      throw new HttpError(404, "These notes expired. Generate them again.");
    }
    if (!res.ok) {
      await res.body?.cancel();
      throw new HttpError(502, "The notes service could not provide the file.");
    }
    return res;
  }

  // -------------------------------------------------------------------------
  // 4. Starting a job (helpers for start())
  // -------------------------------------------------------------------------

  /** POST /api/jobs on the worker. Returns the new job id or throws an HttpError. */
  async function startWorkerJob(user, videoId) {
    const { provider, apiKey } = await ai.resolve(user, "notes");      // may throw 409 ai_key_required
    const body = { url: "https://www.youtube.com/watch?v=" + videoId, provider };
    if (apiKey) body.api_key = apiKey;                                   // decrypted just now, only for this request
    const answer = await py.json("/api/jobs", { method: "POST", timeout: timings.pyTimeoutMs, body });
    if (answer.status === 429) throw new HttpError(429, "The notes service is busy. Try again in a few seconds.", { retryAfter: 6 });
    if (answer.status !== 202 || !answer.json || !JOB_ID_RE.test(String(answer.json.job_id || ""))) {
      throw startFailedError(answer, `The notes service answered with status ${answer.status}.`);
    }
    return answer.json.job_id;
  }

  function insertJobRow(videoId, jobId, userId) {
    repo.ensureVideo({ id: videoId, title: "", channel: "", durationSec: 0 });
    const now = nowIso();
    return Number(db.prepare(
      "INSERT INTO notes_jobs (video_id, job_id, status, pct, message, requested_by, created_at, updated_at, checked_at) VALUES (?, ?, 'queued', 0, 'Queued...', ?, ?, ?, ?)"
    ).run(videoId, jobId, userId, now, now, clock()).lastInsertRowid);
  }

  return { status, list, start, file };
}
