"""Background jobs: what runs in a thread after POST /api/jobs or POST /api/smart.

What this file does
    ``run_note_job``   transcript (0-25 %) -> AI notes (25-85 %) -> HTML preview + PDF (85-100 %)
    ``run_smart_job``  smart playlist analysis (watch order + topics)

    Both write progress into the job dict via ``state.update`` (the browser polls it), and turn
    every failure into a safe, user-friendly message. API keys are never logged (see ``redact``)
    and the references to them are dropped when the job ends.

Read next
    ``routes.py`` (where these threads are started).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import traceback

from .helpers import format_duration, redact
from .settings import GENERIC_ERROR
from .state import State

log = logging.getLogger("lna")


def _missing_module_error(exc: ImportError) -> str:
    return ("The notes engine is not fully installed yet "
            f"(missing module: {getattr(exc, 'name', None) or 'unknown'}).")


# ----------------------------------------------------------------------------------------------
# 1. Progress
# ----------------------------------------------------------------------------------------------
def scaled_progress(state: State, job: dict, lo: float, hi: float, stage: str):
    """Map a module's stage-local progress callback (pct 0-100) into the job's global range.

    Example: with lo=25, hi=85 a module reporting 50 % moves the job to 55 %.
    Progress never goes backwards.
    """
    def callback(_stage=None, pct=None, message=None, *_a, **_k):
        try:
            local = max(0.0, min(100.0, float(pct if pct is not None else 0)))
            overall = int(round(lo + (hi - lo) * local / 100.0))
            fields = {"stage": stage}
            if overall > job.get("pct", 0):
                fields["pct"] = overall
            if message:
                fields["message"] = str(message)[:240]
            state.update(job, **fields)
        except Exception:  # a broken progress callback must never kill the job
            pass
    return callback


# ----------------------------------------------------------------------------------------------
# 2. Live preview (draft.html while the notes are still being written)
# ----------------------------------------------------------------------------------------------
def draft_writer(state: State, job: dict, job_dir, transcript: dict, llm, pdf, secrets: list):
    """Return an ``on_sections`` callback that renders the finished sections so far to draft.html.

    Drawing runs on its own background thread (only the newest set of sections is drawn), so the
    preview never slows down the AI calls.  The page is written to a temp file and swapped in, so a
    reader never gets half a file.  ``job['pages']`` tells the browser how many pages are ready.
    ``on_sections.close()`` stops the thread; failures only log a warning.
    """
    validate = getattr(llm, "validate_notes", None)
    cond = threading.Condition()
    box = {"latest": None, "closed": False}

    def draw(raw_sections: list) -> None:
        partial = validate({"sections": raw_sections}, transcript)
        n = len(partial.get("sections") or [])
        if n <= int(job.get("pages") or 0):
            return
        html = pdf.render_html(partial)
        if job.get("status") != "running":
            return
        job_dir.mkdir(parents=True, exist_ok=True)
        tmp = job_dir / "draft.html.tmp"
        tmp.write_text(html, encoding="utf-8")
        os.replace(tmp, job_dir / "draft.html")
        state.update(job, pages=n)

    def loop() -> None:
        while True:
            with cond:
                while box["latest"] is None and not box["closed"]:
                    cond.wait()
                if box["closed"]:
                    return
                raw, box["latest"] = box["latest"], None
            try:
                draw(raw)
            except Exception as e:  # the preview is optional: never fail the job for it
                log.warning("draft preview failed: %s", redact(e, secrets))

    def on_sections(raw_sections: list) -> None:
        if validate is None:
            return
        with cond:
            if not box["closed"]:
                box["latest"] = raw_sections
                cond.notify()

    def close() -> None:
        with cond:
            box["closed"] = True
            cond.notify()

    threading.Thread(target=loop, name="lna-draft", daemon=True).start()
    on_sections.close = close
    return on_sections


# ----------------------------------------------------------------------------------------------
# 3. Note job
# ----------------------------------------------------------------------------------------------
def run_note_job(state: State, job_id: str, url: str, provider: str, api_key: str,
                 model: str | None, groq_key: str | None):
    job = state.jobs[job_id]
    secrets = [api_key, groq_key]
    job_dir = state.output_dir / job_id
    on_sections = None   # live preview writer (see draft_writer)
    try:
        state.update(job, status="running", stage="transcript", pct=1, message="Fetching transcript...")
        try:
            ingest, llm, pdf = state.load_modules()
        except ImportError as e:
            log.error("module import failed: %s", redact(e, secrets))
            state.update(job, status="error", error=_missing_module_error(e))
            return
        PdfError = getattr(pdf, "PdfError", ())

        # Step 1: transcript (0-25 %)
        transcript = ingest.get_transcript(url, groq_key=groq_key,
                                           progress=scaled_progress(state, job, 0, 25, "transcript"))
        meta = {
            "title": str(transcript.get("title") or "Untitled lecture"),
            "channel": str(transcript.get("channel") or ""),
            "duration": format_duration(transcript.get("duration_sec")),
        }
        state.update(job, meta=meta, stage="notes", pct=max(job["pct"], 25),
                     message="Transcript ready. Writing notes...")

        # Step 2: notes (25-85 %)
        on_sections = draft_writer(state, job, job_dir, transcript, llm, pdf, secrets)
        try:
            notes = llm.generate_notes(transcript, provider=provider, api_key=api_key, model=model,
                                       progress=scaled_progress(state, job, 25, 85, "notes"),
                                       on_sections=on_sections)
        except TypeError as e:  # an engine without live preview support
            if "on_sections" not in str(e):
                raise
            notes = llm.generate_notes(transcript, provider=provider, api_key=api_key, model=model,
                                       progress=scaled_progress(state, job, 25, 85, "notes"))
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "notes.json").write_text(json.dumps(notes, ensure_ascii=False, indent=2), encoding="utf-8")
        try:  # prefer the notes' own title if the model produced a nicer one
            notes_title = (notes.get("meta") or {}).get("title")
            if notes_title:
                meta["title"] = str(notes_title)
        except AttributeError:
            pass
        state.update(job, meta=meta, stage="pdf", pct=max(job["pct"], 85), message="Drawing the notebook...")

        # Step 3: html preview + pdf (85-100 %). One of the two failing is only a warning.
        warnings: list[str] = []
        have_html = have_pdf = False
        try:
            html = pdf.render_html(notes)
            (job_dir / "notes.html").write_text(html, encoding="utf-8")
            have_html = True
            state.update(job, pct=max(job["pct"], 92))
        except Exception as e:
            log.error("render_html failed: %s\n%s", redact(e, secrets),
                      redact(traceback.format_exc(), secrets))
            warnings.append("The on-screen preview could not be drawn.")
        try:
            pdf.render_pdf(notes, str(job_dir / "notes.pdf"))
            have_pdf = (job_dir / "notes.pdf").is_file()
        except Exception as e:
            if PdfError and isinstance(e, PdfError):
                warnings.append(str(e))  # PdfError messages are written to be user-safe
            else:
                warnings.append("The PDF could not be drawn.")
            log.error("render_pdf failed: %s\n%s", redact(e, secrets),
                      redact(traceback.format_exc(), secrets))
        if not (have_html or have_pdf):
            state.update(job, status="error", error=warnings[-1] if warnings else GENERIC_ERROR)
            return

        base = f"/api/jobs/{job_id}"
        links = {"notes_json": f"{base}/notes.json"}
        if have_pdf:
            links["pdf"] = f"{base}/notes.pdf"
        if have_html:
            links["html"] = f"{base}/notes.html"
        state.update(job, status="done", stage="pdf", pct=100, message="Your notebook is ready.",
                     links=links, warning=" ".join(warnings) if warnings else None)
    except Exception as e:  # map every failure to a safe message
        # Our own error classes carry friendly messages; anything else is a crash.
        user_safe = False
        try:
            ingest_mod, llm_mod, pdf_mod = state.load_modules()
            safe_types = tuple(t for t in (getattr(ingest_mod, "IngestError", None),
                                           getattr(llm_mod, "LLMError", None),
                                           getattr(pdf_mod, "PdfError", None)) if isinstance(t, type))
            user_safe = bool(safe_types) and isinstance(e, safe_types)
        except Exception:
            pass
        if user_safe:
            msg = redact(str(e), secrets).strip() or GENERIC_ERROR
            log.warning("job %s failed (%s): %s", job_id, type(e).__name__, msg)
        else:
            msg = GENERIC_ERROR
            log.error("job %s crashed: %s: %s\n%s", job_id, type(e).__name__, redact(e, secrets),
                      redact(traceback.format_exc(), secrets))
        state.update(job, status="error", error=msg[:600])
    finally:
        if on_sections is not None:
            on_sections.close()
            try:  # the live preview is only for while the job runs
                (job_dir / "draft.html").unlink(missing_ok=True)
            except OSError:
                pass
        # drop references to the keys as soon as possible
        secrets.clear()


# ----------------------------------------------------------------------------------------------
# 4. Smart-playlist job
# ----------------------------------------------------------------------------------------------
def run_smart_job(state: State, job_id: str, goal: str, videos: list[dict], provider: str,
                  api_key: str, model: str | None):
    job = state.smart_jobs[job_id]
    secrets = [api_key]

    def progress(stage, pct, message):
        try:
            fields = {"stage": str(stage)}
            if int(pct) > job.get("pct", 0):
                fields["pct"] = max(0, min(99, int(pct)))  # 100 is reserved for "done"
            if message:
                fields["message"] = str(message)[:240]
            state.update(job, **fields)
        except Exception:  # a broken progress callback must never kill the job
            pass

    try:
        state.update(job, status="running", stage="transcripts", pct=1, message="Starting...")
        try:
            smart = state.load_smart()
        except ImportError as e:
            log.error("module import failed: %s", redact(e, secrets))
            state.update(job, status="error", error=_missing_module_error(e))
            return
        out = smart.analyze(goal, videos, provider, api_key, model, progress=progress)
        state.update(job, status="done", pct=100, message="Your learning path is ready.",
                     result=out["result"], usage=out["usage"])
    except Exception as e:  # map every failure to a safe message
        safe = ()
        try:
            safe = tuple(t for t in (getattr(state.load_smart(), "LLMError", None),
                                     getattr(state.load_ingest(), "IngestError", None)) if isinstance(t, type))
        except Exception:
            pass
        if safe and isinstance(e, safe):
            msg = redact(str(e), secrets).strip() or GENERIC_ERROR
            log.warning("smart job %s failed (%s): %s", job_id, type(e).__name__, msg)
        else:
            msg = GENERIC_ERROR
            log.error("smart job %s crashed: %s: %s\n%s", job_id, type(e).__name__, redact(e, secrets),
                      redact(traceback.format_exc(), secrets))
        state.update(job, status="error", error=msg[:600])
    finally:
        secrets.clear()
