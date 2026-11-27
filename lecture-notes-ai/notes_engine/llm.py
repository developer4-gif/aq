"""Transcript -> study notes, using an AI model (plain ``requests``, no vendor SDKs).

Start here: ``generate_notes()`` at the bottom of this file.

The pipeline
------------
* short lecture  -> ONE call that returns the whole Notes JSON ("single pass");
                    on Gemini a longer "short" lecture is cut into a few time slices that are
                    written in parallel ("parallel single pass").
* long lecture   -> map-reduce:
    1. ``ingest.chunk_transcript`` -> N slices,
    2. one *digest* call per slice (compact facts only),
    3. digests are packed into batches; each batch is composed into 2-10 sections,
    4. one small final call writes subtitle / cover / glossary / recap from the outline,
    5. ``notes_schema.validate_notes`` coerces everything.
  Single pass falls back to map-reduce if the output is truncated or unusable.

How the file is organised
-------------------------
1. Re-exports       - names that now live in ``notes_engine/ai/`` (kept importable from here).
2. Tunables         - timeouts, retry counts, parallel-part sizes.
3. Sleeping/pacing  - ``_sleep`` and ``_Pacer`` (tests replace ``llm._sleep``).
4. ``_Client``      - builds requests, retries HTTP errors, extracts text, asks for JSON.
5. Pipeline helpers - single pass, parallel single pass, digest, compose, map-reduce.
6. ``generate_notes`` - the public entry point.
7. ``check_key``    - one tiny call to test a user's key (worker route POST /api/keys/test).

The API key is only ever put in a request header (never a URL) and is scrubbed from every error
message.  Size / token reasoning per provider is explained in ``ai/providers.py``.

Read next: ``ai/providers.py`` (limits), ``prompts.py`` (what we ask), ``notes_schema.py`` (what
we accept).

Note for maintainers: tests patch ``llm._sleep``, ``llm._get_chunker``, ``llm.random`` and
``llm.requests`` - so the code that *uses* those names must stay in this module.
"""
from __future__ import annotations

import json  # noqa: F401 - kept: older callers used llm.json
import math
import os  # noqa: F401 - kept for backward compatibility of ``llm.os``
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

import requests

from . import cache, prompts
from .ai.errors import LLMError, _BadJSON, _HTTPStatusError, _OutputTruncated
from .ai.json_repair import loads_lenient, outermost_json, parse_json, salvage_truncated_json, strip_code_fences
from .ai.key_safety import KEY_PATTERNS, clean_api_key, scrub_secrets
from .ai.providers import (BASE_PROFILES, CHARS_PER_TOKEN, ENDPOINTS, GEMINI_URL, PROVIDERS, SECTION_TOKENS,
                           colab_url, model_profile)
from .ai.responses import as_dict, as_str, failed_generation_text, is_daily_quota_error, parse_retry_delay
from .ai.sections import (STOP_WORDS, coverage_needed, find_sections, glossary_from_blocks, join_section_lists,
                          looks_like_section, pack_batches, title_words, usable_section_count)
from .notes_schema import format_duration, validate_notes

# --------------------------------------------------------------------------- #
# 1. Re-exports (old private names -> new homes in notes_engine/ai/)
#    smart_playlist.py, server.py and the tests import these from ``llm``.
# --------------------------------------------------------------------------- #

_ENDPOINTS = ENDPOINTS
_GEMINI_URL = GEMINI_URL
_colab_url = colab_url
_BASE_PROFILES = BASE_PROFILES
_profile = model_profile

_KEY_PATTERNS = KEY_PATTERNS
_scrub = scrub_secrets
_clean_key = clean_api_key

_parse_retry_delay = parse_retry_delay
_daily_quota_hit = is_daily_quota_error
_to_s = as_str
_dict = as_dict
_failed_generation = failed_generation_text

_strip_fences = strip_code_fences
_outermost = outermost_json
_loads = loads_lenient

_looks_like_section = looks_like_section
_as_section_list = find_sections
_STOP = STOP_WORDS
_title_words = title_words
_join_parts = join_section_lists
_pack_batches = pack_batches
_usable_count = usable_section_count
_coverage_needed = coverage_needed
_glossary_from_blocks = glossary_from_blocks

# progress(stage, percent, message) - the same callback shape the whole engine uses
Progress = Callable[[str, int, str], None]

# --------------------------------------------------------------------------- #
# 2. Tunables
# --------------------------------------------------------------------------- #

CONNECT_TIMEOUT = 15
READ_TIMEOUT = 240
MAX_ATTEMPTS = 5              # per HTTP call (429 / 5xx / network)
MAX_RETRY_WAIT = 75           # seconds we are willing to sleep for one retry
BACKOFF_BASE = 2.0

PART_TIMEOUT = 45      # s; a parallel part call normally takes 5-15 s, a stuck one is retried instead
SECTIONS_PER_PART = 5  # parallel single pass: sections one slice call writes (~4k output tokens, ~10 s)

# --------------------------------------------------------------------------- #
# 3. Sleeping and pacing
# --------------------------------------------------------------------------- #


def _sleep(sec: float) -> None:
    """Sleep ``sec`` seconds (never negative).  Tests replace this to run instantly."""
    time.sleep(max(0.0, sec))


class _Pacer:
    """Keeps estimated tokens in the trailing 60 s under ``tpm * 0.85`` (Groq free tier).

    Call ``before(n)`` right before a request (it may sleep) and ``after(n)`` once it is done.
    """

    def __init__(self, tpm: int | None):
        self.budget = int(tpm * 0.85) if tpm else None
        self.log: list[tuple[float, int]] = []  # (time sent, estimated tokens)

    def before(self, est_tokens: int) -> None:
        if not self.budget:
            return
        now = time.monotonic()
        self.log = [(t, n) for t, n in self.log if now - t < 60]
        while self.log and sum(n for _, n in self.log) + est_tokens > self.budget:
            oldest_time, _n = self.log[0]
            wait = oldest_time + 60 - time.monotonic()
            if wait > 0:
                _sleep(wait + 0.5)
            self.log.pop(0)  # explicit pop: terminates even when sleep is mocked

    def after(self, est_tokens: int) -> None:
        if self.budget:
            self.log.append((time.monotonic(), est_tokens))


# --------------------------------------------------------------------------- #
# 4. The HTTP client for one provider + model
# --------------------------------------------------------------------------- #


class _Client:
    """Talks to one provider/model.  The main method is ``ask_json()``.

    Some features are switched off automatically the first time a provider rejects them:
    ``json_mode`` (OpenAI-style JSON mode), ``reasoning_effort`` (Groq) and ``schema_ok``
    (Gemini structured output).
    """

    def __init__(self, provider: str, api_key: str, model: str):
        self.provider, self.key, self.model = provider, api_key, model
        self.label = PROVIDERS[provider]["label"]
        self.profile = _profile(provider, model)
        self.pacer = _Pacer(self.profile["tpm"])
        self.json_mode = True  # flips to False if an OpenAI-compatible provider rejects it
        self.reasoning_effort = self.profile["reasoning_effort"]  # flips to None if rejected
        self.schema_ok = provider == "gemini"  # Gemini structured output; flips to False if rejected

    # ---- 4a. request construction (kept separate so tests can assert on it) ----
    def build_request(self, system: str, user: str, max_tokens: int, temperature: float,
                      schema: dict | None = None) -> tuple[str, dict, dict]:
        """Return ``(url, headers, json_body)`` for one chat call."""
        if self.provider == "gemini":
            return self._build_gemini_request(system, user, max_tokens, temperature, schema)
        url = _ENDPOINTS.get(self.provider) or _colab_url()
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"}
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.reasoning_effort and self.provider == "groq":
            body["reasoning_effort"] = self.reasoning_effort
        return url, headers, body

    def _build_gemini_request(self, system: str, user: str, max_tokens: int, temperature: float,
                              schema: dict | None) -> tuple[str, dict, dict]:
        url = _GEMINI_URL.format(model=self.model)
        headers = {"x-goog-api-key": self.key, "Content-Type": "application/json"}
        gen = {"responseMimeType": "application/json", "temperature": temperature, "maxOutputTokens": max_tokens}
        if schema and self.schema_ok:
            gen["responseJsonSchema"] = schema  # structured output: always valid JSON, no repair call
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": gen,
        }
        return url, headers, body

    # ---- 4b. HTTP with retries ----
    def _post(self, url: str, headers: dict, body: dict, read_timeout: float | None = None) -> dict:
        """POST with retries on network errors, 429 and 5xx.  Returns the parsed JSON reply.

        Raises ``LLMError`` with a friendly message, or ``_HTTPStatusError`` for other HTTP errors
        (``complete()`` looks at those to switch features off).
        """
        last_status = None
        for attempt in range(MAX_ATTEMPTS):
            # (a) send; network problems are retried with exponential backoff
            try:
                resp = requests.post(url, headers=headers, json=body,
                                     timeout=(CONNECT_TIMEOUT, read_timeout or READ_TIMEOUT))
            except (requests.Timeout, requests.ConnectionError) as e:
                last_status = type(e).__name__
                if attempt + 1 >= MAX_ATTEMPTS:
                    raise LLMError(f"Could not reach {self.label} (network error or timeout) after "
                                   f"{MAX_ATTEMPTS} tries. Check your connection and try again.") from None
                _sleep(self._backoff(attempt))
                continue
            except requests.RequestException:
                raise LLMError(f"Network error while contacting {self.label}.") from None

            # (b) success
            status = resp.status_code
            if status == 200:
                try:
                    return resp.json()
                except ValueError:
                    raise LLMError(f"{self.label} returned a response that is not valid JSON.") from None

            # (c) errors: daily quota -> stop now; temporary -> wait and retry; others -> raise
            body_text = ""
            try:
                body_text = resp.text or ""
            except Exception:  # noqa: BLE001
                pass
            if status == 429 and _daily_quota_hit(body_text):
                raise LLMError(self._quota_message("daily quota"))
            if status in (408, 429, 500, 502, 503, 504, 529):
                last_status = status
                wait = _parse_retry_delay(resp)
                if wait is not None and wait > 90:  # too long to wait inside one job
                    raise LLMError(self._quota_message(f"limit (asks to wait {int(wait)} s)")) if status == 429 else \
                        LLMError(f"{self.label} is overloaded (HTTP {status}); try again later.")
                if attempt + 1 >= MAX_ATTEMPTS:
                    break
                _sleep(min(MAX_RETRY_WAIT, (wait + 0.5) if wait is not None else self._backoff(attempt)))
                continue
            raise self._http_error(status, resp, body_text)

        # (d) every attempt failed
        if last_status == 429:
            raise LLMError(self._quota_message("rate limit"))
        raise LLMError(f"{self.label} is temporarily unavailable (HTTP {last_status}) after "
                       f"{MAX_ATTEMPTS} tries. Please try again in a few minutes.")

    @staticmethod
    def _backoff(attempt: int) -> float:
        """Exponential backoff (2, 4, 8... s, capped) plus up to 1 s of random jitter."""
        return min(MAX_RETRY_WAIT, BACKOFF_BASE * (2 ** attempt)) + random.uniform(0, 1)

    def _quota_message(self, what: str) -> str:
        extra = {
            "gemini": "Free-tier Gemini keys allow only a few requests per minute and a limited number per day.",
            "groq": "Groq's free tier caps tokens per minute and per day.",
        }.get(self.provider, "Free-tier or low-credit keys have strict rate limits.")
        return (f"{self.label} {what} reached. {extra} Wait a minute (or until tomorrow for daily caps), "
                "pick a smaller/different model, or switch provider and retry.")

    def _http_error(self, status: int, resp: Any, body_text: str) -> _HTTPStatusError:
        """Turn a non-retryable HTTP error into a friendly, key-free ``_HTTPStatusError``."""
        payload = None
        try:
            payload = resp.json()
        except Exception:  # noqa: BLE001
            pass
        err = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(err, dict):
            detail = _to_s(err.get("message")) or body_text
        else:
            detail = _to_s(err) or body_text
        detail = _scrub(detail, self.key)

        if status in (401, 403):
            msg = (f"{self.label} rejected the API key (HTTP {status}). Check that the key is pasted correctly, "
                   f"is active, and belongs to {self.label}"
                   + (" (and that the Generative Language API is enabled for it)." if self.provider == "gemini" else ".")
                   + (f" Server said: {detail}" if detail else ""))
        elif status == 404:
            msg = (f"{self.label} does not know the model '{_scrub(self.model, self.key, 80)}' (HTTP 404). "
                   f"Pick a valid model id (default: {PROVIDERS[self.provider]['default_model']}).")
        elif status == 413:
            msg = (f"The request was too large for {self.label}'s limits (HTTP 413). Try a shorter video "
                   "or a model/provider with a bigger context window.")
        elif status == 402:
            msg = f"{self.label} says the account has no credits left (HTTP 402)."
        else:
            msg = f"{self.label} rejected the request (HTTP {status})." + (f" Server said: {detail}" if detail else "")
        code = _to_s(err.get("code")) + " " + _to_s(err.get("type")) if isinstance(err, dict) else ""
        return _HTTPStatusError(msg, status, (detail + " " + code).lower(), payload)

    # ---- 4c. one completion: returns (text, truncated) ----
    def complete(self, system: str, user: str, max_tokens: int, temperature: float = 0.3,
                 schema: dict | None = None, read_timeout: float | None = None) -> tuple[str, bool]:
        """Send one chat request and return ``(answer_text, was_truncated)``.

        If the provider rejects an optional feature (JSON schema, JSON mode, reasoning_effort),
        that feature is switched off for this client and the request is sent again.
        """
        est = int((len(system) + len(user)) / CHARS_PER_TOKEN) + max_tokens
        for _ in range(4):  # at most: normal, then without JSON mode / reasoning_effort / schema
            url, headers, body = self.build_request(system, user, max_tokens, temperature, schema)
            self.pacer.before(est)
            try:
                data = self._post(url, headers, body, read_timeout)
            except _HTTPStatusError as e:
                self.pacer.after(est)
                if self.provider == "gemini" and e.status == 400 and "responseJsonSchema" in body["generationConfig"] \
                        and any(t in e.detail for t in ("schema", "unknown name", "generation_config", "generationconfig")):
                    self.schema_ok = False  # model/API version without JSON-schema output: plain JSON mode
                    continue
                if self.provider != "gemini" and e.status in (400, 422):
                    failed = _failed_generation(e.payload)
                    if failed and "json_validate_failed" in e.detail:
                        return failed, False  # Groq hands back the invalid text: let the repair stage fix it
                    if self.reasoning_effort and "reasoning" in e.detail:
                        self.reasoning_effort = None
                        continue
                    if self.json_mode and any(t in e.detail for t in
                                              ("response_format", "json_object", "json mode", "json_schema", "json_validate")):
                        self.json_mode = False
                        continue
                raise
            self.pacer.after(est)
            return self._extract(data)
        raise LLMError(f"{self.label} did not accept the request.")

    def _extract(self, data: dict) -> tuple[str, bool]:
        """Pull ``(text, truncated)`` out of a provider reply; raise LLMError on blocked/empty answers."""
        if self.provider == "gemini":
            return self._extract_gemini(data)
        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"{self.label} returned no answer (empty response).")
        choice = _dict(choices[0])
        msg = _dict(choice.get("message"))
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(_to_s(p.get("text") if isinstance(p, dict) else p) for p in content)
        content = re.sub(r"<think>.*?</think>", "", content or "", flags=re.S)  # qwen-style reasoning
        finish = str(choice.get("finish_reason") or "")
        if finish == "content_filter" and not content:
            raise LLMError(f"{self.label}'s content filter blocked the answer. Try a different model or video.")
        return content or "", finish == "length"

    def _extract_gemini(self, data: dict) -> tuple[str, bool]:
        feedback = _dict(data.get("promptFeedback"))
        if feedback.get("blockReason"):
            raise LLMError(f"Gemini blocked the request for safety reasons ({feedback['blockReason']}). "
                           "Try a different video or model.")
        candidates = data.get("candidates") or []
        if not candidates:
            raise LLMError("Gemini returned no answer (empty response). Try again or choose another model.")
        first = _dict(candidates[0])
        finish = str(first.get("finishReason") or "")
        parts = _dict(first.get("content")).get("parts") or []
        # "thought" parts are the model's private reasoning, not the answer
        text = "".join(_to_s(p.get("text")) for p in parts if isinstance(p, dict) and not p.get("thought"))
        if finish in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION") and not text.strip():
            raise LLMError(f"Gemini's safety filter stopped the answer ({finish}). Try a different model or video.")
        return text, finish == "MAX_TOKENS"

    # ---- 4d. ask for JSON (with one repair attempt) ----
    def ask_json(self, messages: tuple[str, str], max_tokens: int, temperature: float = 0.3,
                 schema: dict | None = None, read_timeout: float | None = None) -> Any:
        """Ask the model and return its answer parsed as JSON.

        If the answer does not parse: raise ``_OutputTruncated`` when it was cut off, otherwise ask
        the model once to fix its JSON; raise ``_BadJSON`` if that also fails.
        """
        system, user = messages
        extra: dict = {"schema": schema} if schema and self.schema_ok else {}  # only Gemini uses a schema
        if read_timeout:
            extra["read_timeout"] = read_timeout
        text, truncated = self.complete(system, user, max_tokens, temperature, **extra)
        try:
            return parse_json(text)
        except ValueError as e:
            err = str(e)
        if truncated:
            raise _OutputTruncated("model output hit its token limit", text)
        fix_system, fix_user = prompts.fix_json_messages(text, err)
        fixed, fixed_truncated = self.complete(fix_system, fix_user, max_tokens, 0.0)
        try:
            return parse_json(fixed)
        except ValueError:
            if fixed_truncated:
                raise _OutputTruncated("model output hit its token limit", fixed) from None
            raise _BadJSON(f"{self.label} returned malformed JSON twice. Try again, or pick a different model.") from None


# --------------------------------------------------------------------------- #
# 5. Pipeline helpers
# --------------------------------------------------------------------------- #

# ---- 5a. small shared helpers ----


def _get_chunker() -> Callable[..., list[dict]]:
    """Return ``ingest.chunk_transcript`` (imported lazily; tests replace this function)."""
    from .ingest import chunk_transcript
    return chunk_transcript


class _Reporter:
    """Wraps the user's progress callback: clamps percent to 0-100 and swallows callback errors.

    ``sections(list)`` hands the finished sections so far (raw, in lecture order) to the optional
    ``on_sections`` callback, so the app can show pages while the rest is still being written.
    """

    def __init__(self, cb: Progress | None, on_sections: Callable[[list], None] | None = None):
        self.cb = cb
        self.on_sections = on_sections

    def sections(self, so_far: list) -> None:
        if self.on_sections and so_far:
            try:
                self.on_sections(list(so_far))
            except Exception:  # noqa: BLE001 - a broken preview must not kill the job
                pass

    def __call__(self, pct: int, msg: str) -> None:
        if self.cb:
            try:
                self.cb("notes", max(0, min(100, int(pct))), msg)
            except Exception:  # noqa: BLE001 - a broken progress callback must not kill the job
                pass


def _meta_for_prompt(transcript: dict) -> dict:
    """Title / channel / duration text that every prompt starts with."""
    return {"title": transcript.get("title") or "", "channel": transcript.get("channel") or "",
            "duration": format_duration(transcript.get("duration_sec")) if transcript.get("duration_sec") else ""}


# ---- 5b. single pass: the whole transcript in one call ----


def _single_pass(client: _Client, transcript: dict, text: str, meta: dict, report: _Reporter) -> dict:
    profile = client.profile
    n = prompts.target_section_count(transcript.get("duration_sec"), len(text))
    report(10, "Writing the notebook (single pass)...")
    obj = client.ask_json(prompts.compose_single_messages(meta, text, n), profile["out_single"],
                          schema=prompts.NOTES_SCHEMA)
    report(90, "Checking the notes...")
    if isinstance(obj, list):
        obj = {"sections": obj}
    return obj


# ---- 5c. parallel single pass (Gemini): time slices written at the same time ----


def _part_count(client: _Client, n_target: int) -> int:
    """How many parallel slice calls a single-pass-sized lecture gets (1 = classic single pass)."""
    parallel = client.profile["parallel"]
    if parallel <= 1 or n_target < 7:
        return 1
    return max(1, min(parallel, math.ceil(n_target / SECTIONS_PER_PART)))


def _parallel_single(client: _Client, transcript: dict, text_chars: int, meta: dict, parts: int,
                     report: _Reporter) -> dict:
    """Single pass split by time.

    ``parts`` slice calls (raw transcript -> sections) plus one front-matter call over the whole
    transcript, all at once.  Wall time ~ the slowest call instead of the sum.
    """
    profile = client.profile
    n_target = prompts.target_section_count(transcript.get("duration_sec"), text_chars)
    slices = _get_chunker()(transcript, max_chars=math.ceil(text_chars / parts) + 200, overlap_chars=0)
    if not slices:
        raise LLMError("The transcript is empty.")
    total = sum(len(s["text"]) for s in slices) or 1
    full_text = "\n".join(s["text"] for s in slices)

    # one job per slice: (slice number, slice text, sections wanted - proportional to its length)
    jobs = []
    for i, sl in enumerate(slices):
        n = max(1, min(profile["max_sections_per_call"], round(n_target * len(sl["text"]) / total)))
        jobs.append((i, sl["text"], n))
    done = {"n": 0}
    finished: dict[int, list] = {}   # slice number -> its sections (for the live preview)
    preview_lock = threading.Lock()
    report(10, f"Writing {len(jobs)} notebook parts in parallel...")

    def preview(i: int, part: list) -> None:
        """Hand the sections of the leading run of finished slices to the live preview."""
        with preview_lock:
            finished[i] = part
            if i != 0 and 0 not in finished:
                return
            joined: list = []
            k = 0
            while k in finished:
                joined = _join_parts(joined, finished[k]) if joined else list(finished[k])
                k += 1
            if i < k:   # this slice extended (or is inside) the leading run
                report.sections(joined)

    def tick() -> None:
        done["n"] += 1
        report(10 + int(80 * done["n"] / (len(jobs) + 1)), f"Notebook parts written: {done['n']}/{len(jobs) + 1}")

    def cap_out(n: int) -> int:  # ~1k tokens per section is plenty; a tight cap stops runaway output early
        return min(profile["out_batch"], 2000 + 1000 * n)

    def write_part(job: tuple[int, str, int]) -> list:
        """One slice -> sections.  Tries once more with a stricter instruction if too few came back."""
        i, txt, n = job
        best: list = []
        for strict in ("", f"IMPORTANT: return AT LEAST {n} separate sections covering the whole slice."):
            msgs = prompts.compose_part_messages(meta, txt, n, n, i + 1, len(jobs), strict)
            try:
                attempt = _as_section_list(client.ask_json(msgs, cap_out(n), schema=prompts.SECTIONS_SCHEMA,
                                                           read_timeout=PART_TIMEOUT))
            except _OutputTruncated as e:
                # usually a repetition loop: keep the complete sections, drop the runaway last one
                try:
                    attempt = _as_section_list(salvage_truncated_json(e.text))[:-1]
                except ValueError:
                    attempt = []
            except _BadJSON:
                attempt = []
            if _usable_count(attempt) > _usable_count(best):
                best = attempt
            if _usable_count(best) >= _coverage_needed(n):
                break
        tick()
        preview(i, best)
        return best

    def write_front() -> dict:
        """Subtitle / cover / glossary / recap from the whole transcript ({} on failure)."""
        try:
            obj = client.ask_json(prompts.compose_front_messages(meta, full_text), profile["final_out"] + 1500,
                                  schema=prompts.FRONT_SCHEMA, read_timeout=PART_TIMEOUT)
        except (_BadJSON, _OutputTruncated):
            obj = {}
        tick()
        return obj if isinstance(obj, dict) else {}

    with ThreadPoolExecutor(max_workers=min(len(jobs) + 1, profile["parallel"] + 1)) as pool:
        front_future = pool.submit(write_front)
        part_futures = [pool.submit(write_part, j) for j in jobs]
        per_part = [f.result() for f in part_futures]  # in lecture order; re-raises LLMError
        out = dict(front_future.result())

    sections = per_part[0] if per_part else []
    for next_part in per_part[1:]:
        sections = _join_parts(sections, next_part)
    report(90, "Checking the notes...")
    out["sections"] = sections
    if not out.get("glossary"):
        out["glossary"] = _glossary_from_blocks(sections)
    return out


# ---- 5d. map stage: one digest per slice ----


def _digest_chunks(client: _Client, chunks: list[dict], meta: dict, report: _Reporter) -> list[str]:
    """Digest every slice (in parallel when the profile allows) and drop empty digests."""
    profile = client.profile

    def one(i: int, chunk: dict) -> str:
        report(5 + int(40 * i / max(1, len(chunks))), f"Extracting key knowledge ({i + 1}/{len(chunks)})...")
        return _digest_one(client, chunk["text"], i, len(chunks), meta)

    if profile["parallel"] > 1 and len(chunks) > 1:
        with ThreadPoolExecutor(max_workers=profile["parallel"]) as pool:
            got = list(pool.map(lambda a: one(*a), enumerate(chunks)))  # keeps lecture order
    else:
        got = [one(i, chunk) for i, chunk in enumerate(chunks)]
    return [d for d in got if d.strip()]


def _digest_one(client: _Client, text: str, i: int, total: int, meta: dict) -> str:
    """One slice -> compact digest text ("" when the slice has nothing teachable)."""
    profile = client.profile
    msgs = prompts.digest_messages(text, i, total, meta, prompts.digest_word_budget(len(text)))
    # the prompt text is part of the key, so editing a prompt or switching model never reuses old digests
    cache_key = cache.make_key("digest", 1, client.provider, client.model, msgs,
                               profile["digest_out"], profile["digest_cap"])
    hit = cache.get("digest", cache_key)
    if isinstance(hit, dict) and str(hit.get("d", "")).strip():
        return str(hit["d"])

    from_model = True
    try:
        try:
            obj = client.ask_json(msgs, profile["digest_out"], 0.2)
        except _OutputTruncated as e:
            # keep what was produced before the cut-off rather than failing the whole job
            obj = salvage_truncated_json(e.text)
        digest = prompts.digest_to_text(obj, profile["digest_cap"]) if isinstance(obj, dict) else ""
    except (_BadJSON, _OutputTruncated, ValueError):
        digest = text[: profile["digest_cap"]]  # degrade: feed raw slice head instead of aborting
        from_model = False
    if digest.strip() and from_model:  # never cache the degraded fallback: a retry should get another chance
        cache.put("digest", cache_key, {"d": digest})
    return digest


# ---- 5e. reduce stage: digests -> sections ----


def _compose_covered(client: _Client, meta: dict, digs: list[str], n: int, cap: int,
                     prior: list[str], no: int, total: int) -> list:
    """Compose one batch asking for ``n`` sections.

    If the model returns < 70 % of that, retry once with a stricter instruction (one section per
    consecutive time group) and keep the better result.  Accepted answers are cached.
    """
    n = max(1, min(n, cap))
    n_max = min(cap, n + 1)
    first = prompts.compose_batch_messages(meta, "\n\n".join(digs), n, n_max, prior, no, total, "")
    cache_key = cache.make_key("compose", 1, client.provider, client.model, first, client.profile["out_batch"])
    hit = cache.get("compose", cache_key)
    if isinstance(hit, dict) and isinstance(hit.get("sections"), list) \
            and _usable_count(hit["sections"]) >= _coverage_needed(n):
        return hit["sections"]

    got = _compose_batch(client, meta, digs, n, n_max, prior, no, total)
    have = _usable_count(got)
    if have < _coverage_needed(n):
        strict = (f"IMPORTANT: your previous answer contained only {have} usable section(s). "
                  f"Return AT LEAST {n} sections: split the digests into {n} consecutive groups by their "
                  "[mm:ss] markers and write one separate section per group, so the whole span from the "
                  "first to the last marker is covered. Never merge the whole part into one section.")
        again = _compose_batch(client, meta, digs, n, n_max, prior, no, total, strict)
        if _usable_count(again) > have:
            got = again
    if _usable_count(got) >= _coverage_needed(n):  # only an accepted answer is remembered
        cache.put("compose", cache_key, {"sections": got})
    return got


def _compose_batch(client: _Client, meta: dict, digs: list[str], n_min: int, n_max: int,
                   prior: list[str], no: int, total: int, strict: str = "") -> list:
    """One compose call.  If the answer is cut off, split the input in half (or ask for fewer sections)."""
    text = "\n\n".join(digs)
    msgs = prompts.compose_batch_messages(meta, text, n_min, n_max, prior, no, total, strict)
    try:
        return _as_section_list(client.ask_json(msgs, client.profile["out_batch"], schema=prompts.SECTIONS_SCHEMA))
    except _OutputTruncated:
        if len(digs) > 1:  # too much for one reply: halve the input
            mid = len(digs) // 2
            a = _compose_batch(client, meta, digs[:mid], max(1, n_min // 2), max(1, n_max // 2), prior, no, total, strict)
            b = _compose_batch(client, meta, digs[mid:], max(1, n_min // 2), max(1, n_max // 2),
                               prior + [s.get("title", "") for s in a if isinstance(s, dict)], no, total, strict)
            return a + b
        if n_max > 1:
            return _compose_batch(client, meta, digs, 1, max(1, n_max - 1), prior, no, total, strict)
        raise LLMError(f"{client.label} could not fit the notes in its output limit. Try a model with a larger output limit.") from None


# ---- 5f. map-reduce: the full multi-step method ----


def _map_reduce(client: _Client, transcript: dict, meta: dict, report: _Reporter, text_chars: int) -> dict:
    """Slices -> digests -> composed sections -> front matter.  Returns raw (unvalidated) notes."""
    profile = client.profile
    target = prompts.target_section_count(transcript.get("duration_sec"), text_chars)
    cap = profile["max_sections_per_call"]

    # Step 1: slice.  Coverage by construction: every compose call covers one time slice and
    # writes <= cap sections, so reaching `target` needs >= ceil(target / cap) slices.
    slices_needed = max(1, math.ceil(target / cap))
    chunk_chars = min(profile["chunk_chars"], max(1200, math.ceil(text_chars / slices_needed)))
    chunks = _get_chunker()(transcript, max_chars=chunk_chars, overlap_chars=300)
    if not chunks:
        raise LLMError("The transcript is empty.")

    # Step 2: digest each slice
    digests = _digest_chunks(client, chunks, meta, report)
    if not digests:
        raise LLMError("This video has nothing to teach - it looks like a trailer, music video, promo or "
                       "entertainment clip rather than a lecture. Try a lecture, tutorial or talk video.")

    # Step 3: compose sections batch by batch, in lecture order
    batches = _pack_batches(digests, profile["batch_chars"], min(slices_needed, len(digests)))
    total_chars = sum(len(d) for d in digests)
    sections: list = []
    for b_i, batch in enumerate(batches):
        report(45 + int(40 * b_i / len(batches)), f"Writing notebook pages ({b_i + 1}/{len(batches)})...")
        share = target * sum(len(d) for d in batch) / max(1, total_chars)
        n = max(1, round(share))
        titles = [s.get("title", "") for s in sections if isinstance(s, dict)]
        sections += _compose_covered(client, meta, batch, n, cap, titles, b_i + 1, len(batches))
        report.sections(sections)
    if _usable_count(sections) < _coverage_needed(target):
        report(86, "Fewer pages than the lecture length suggests; the video may contain little teachable content.")

    # Step 4: cover / glossary / recap from the outline
    report(88, "Writing cover, glossary and recap...")
    out = dict(_write_front_matter(client, meta, sections))
    out["sections"] = sections
    if not out.get("glossary"):
        out["glossary"] = _glossary_from_blocks(sections)
    return out


def _write_front_matter(client: _Client, meta: dict, sections: list) -> dict:
    """The final small call of map-reduce.  Returns {} when the model's answer is unusable
    (``validate_notes`` then derives recap / big idea by itself)."""
    try:
        outline = validate_notes({"sections": sections})["sections"]
        terms = []
        for s in outline:
            for b in s["blocks"]:
                if b["type"] == "definition":
                    terms.append(f"{b['term']}: {b['text'][:140]}")
        obj = client.ask_json(_final_messages_fit(client, meta, outline, terms), client.profile["final_out"],
                              schema=prompts.FRONT_SCHEMA)
        front = obj if isinstance(obj, dict) else {}
        if not front.get("glossary"):
            front["glossary"] = [{"term": t.split(": ", 1)[0], "definition": t.split(": ", 1)[-1]} for t in terms[:20]]
        return front
    except (_BadJSON, _OutputTruncated):
        return {}


def _final_messages_fit(client: _Client, meta: dict, outline: list[dict], terms: list[str]) -> tuple[str, str]:
    """Build the final prompt, trimming terms / takeaways until it fits ~80 % of the TPM budget."""
    profile = client.profile
    limit = int(profile["tpm"] * 0.8) - profile["final_out"] if profile["tpm"] else None
    slim = [dict(s) for s in outline]
    msgs = prompts.compose_final_messages(meta, slim, terms)
    while limit and (len(msgs[0]) + len(msgs[1])) / CHARS_PER_TOKEN > limit:
        if len(terms) > 6:
            terms = terms[: len(terms) // 2]
        elif any(s.get("key_takeaways") for s in slim):
            for s in slim:
                s["key_takeaways"] = []
        else:
            break
        msgs = prompts.compose_final_messages(meta, slim, terms)
    return msgs


# --------------------------------------------------------------------------- #
# 6. Public entry point
# --------------------------------------------------------------------------- #


def _check_model_name(provider: str, model: str | None) -> str:
    """Default model if none given; reject names with characters that do not belong in a model id."""
    model = (model or "").strip() or PROVIDERS[provider]["default_model"]
    if provider == "gemini":
        model = model.removeprefix("models/")
        if not re.fullmatch(r"[A-Za-z0-9._\-]+", model):
            raise LLMError("Invalid Gemini model name.")
    elif not re.fullmatch(r"[A-Za-z0-9._\-/:]+", model):
        raise LLMError("Invalid model name.")
    return model


def _write_raw_notes(client: _Client, transcript: dict, meta: dict, report: _Reporter) -> dict:
    """Choose a strategy (parallel single / single pass / map-reduce) and return raw notes.

    The quick strategies are tried first when the lecture is small enough; if their answer is
    unusable or covers too few sections, we fall back to map-reduce.
    """
    profile = client.profile
    full = _get_chunker()(transcript, max_chars=10 ** 9, overlap_chars=0)
    text = "\n".join(c["text"] for c in full)
    n_target = prompts.target_section_count(transcript.get("duration_sec"), len(text))
    fits_output = n_target * SECTION_TOKENS + 1200 + profile["reasoning_reserve"] <= profile["out_single"] * 0.9
    small_enough = len(text) <= profile["single_chars"]
    parts = _part_count(client, n_target)

    raw = None
    if small_enough and parts > 1:
        try:
            raw = _parallel_single(client, transcript, len(text), meta, parts, report)
            have = len(validate_notes(raw, transcript)["sections"])
            if have < _coverage_needed(n_target):
                report(12, f"Only {have} of ~{n_target} sections came back; rewriting slice by slice...")
                raw = None
        except ValueError:
            report(12, "Parallel pass was not usable; switching to the multi-step method...")
            raw = None
    elif small_enough and fits_output:
        try:
            raw = _single_pass(client, transcript, text, meta, report)
            have = len(validate_notes(raw, transcript)["sections"])  # unusable -> ValueError
            if have < _coverage_needed(n_target):
                # models tend to under-deliver on section count; map-reduce covers every time slice
                report(12, f"Only {have} of ~{n_target} sections came back; rewriting slice by slice...")
                raw = None
        except (_OutputTruncated, _BadJSON, ValueError):
            report(12, "Single pass was not usable; switching to the multi-step method...")
            raw = None
    if raw is None:
        raw = _map_reduce(client, transcript, meta, report, len(text))
    return raw


def generate_notes(transcript: dict, *, provider: str, api_key: str, model: str | None = None,
                   progress: Progress | None = None,
                   on_sections: Callable[[list], None] | None = None) -> dict:
    """Transcript -> validated Notes dict. Raises LLMError (user-safe message) on failure.

    ``transcript`` is what ``ingest.get_transcript`` returns; ``progress(stage, pct, msg)`` is
    optional and is called with stage ``"notes"``.  ``on_sections(raw_sections)`` (optional) is
    called each time more finished sections are available, in lecture order (live preview).
    """
    # Step 1: check the inputs
    if provider not in PROVIDERS:
        raise LLMError(f"Unknown provider '{_scrub(provider, None, 40)}'. Choose one of: {', '.join(PROVIDERS)}.")
    key = _clean_key(api_key)
    model = _check_model_name(provider, model)
    if not isinstance(transcript, dict) or not transcript.get("segments"):
        raise LLMError("The transcript is empty, so there is nothing to summarise.")

    # Step 2: write the notes, turning every unexpected error into a safe message
    client = _Client(provider, key, model)
    report = _Reporter(progress, on_sections)
    meta = _meta_for_prompt(transcript)
    try:
        report(2, f"Preparing transcript for {client.label}...")
        raw = _write_raw_notes(client, transcript, meta, report)
        report(97, "Polishing notes...")
        notes = validate_notes(raw, transcript, model=f"{provider}/{model}")
    except LLMError:
        raise
    except ValueError as e:
        raise LLMError(f"The model's answer could not be turned into notes ({_scrub(e, key, 120)}). Please retry.") from None
    except Exception as e:  # noqa: BLE001 - never leak internals/keys
        raise LLMError(f"Unexpected error while generating notes ({type(e).__name__}). Please retry.") from None
    report(100, "Notes ready.")
    return notes


# --------------------------------------------------------------------------- #
# 7. Testing a user's key ("bring your own key")
# --------------------------------------------------------------------------- #

KEY_CHECK_TIMEOUT = 15        # seconds; one tiny request, no retries
KEY_CHECK_MAX_TOKENS = 8
_KEY_PROBLEM = re.compile(r"api[ _-]?key|api_key_invalid|incorrect.{0,20}key|invalid.{0,20}(key|token)"
                          r"|unauthori[sz]ed|authenticat|permission[ _]denied", re.I)


def check_key(provider: str, api_key: str, model: str | None = None,
              timeout: float = KEY_CHECK_TIMEOUT) -> dict:
    """Make the smallest possible real call with ``api_key`` and say whether the key works.

    Returns ``{"ok": True}`` or ``{"ok": False, "kind": "invalid"|"quota"|"network"|"other",
    "error": "<one friendly line>"}``.  One request, no retries, short timeout.  The key goes
    only into a request header and never into the returned text.  Raises ``LLMError`` for an
    unsupported provider (Colab), an empty/odd key or a bad model name.
    """
    if provider not in PROVIDERS or (provider != "gemini" and provider not in _ENDPOINTS):
        raise LLMError("Key testing is not available for this provider.")
    key = _clean_key(api_key)
    model = _check_model_name(provider, model)
    client = _Client(provider, key, model)
    client.json_mode = client.schema_ok = False   # plain text: JSON mode needs a "json" prompt
    client.reasoning_effort = None
    url, headers, body = client.build_request("Answer with one word.", "Say OK.", KEY_CHECK_MAX_TOKENS, 0.0)
    if provider == "gemini":
        body["generationConfig"].pop("responseMimeType", None)
    label = client.label

    def fail(kind: str, msg: str) -> dict:
        return {"ok": False, "kind": kind, "error": _scrub(msg, key, 300)}

    try:
        resp = requests.post(url, headers=headers, json=body, timeout=(min(5.0, timeout), timeout))
    except requests.RequestException:
        return fail("network", f"Couldn't reach {label} to test the key. Check your internet connection and try again.")

    status = resp.status_code
    if 200 <= status < 300:
        return {"ok": True}
    body_text = ""
    try:
        body_text = resp.text or ""
    except Exception:  # noqa: BLE001
        pass
    detail = client._http_error(status, resp, body_text).detail  # scrubbed, lower-cased
    if status in (401, 403) or (status == 400 and _KEY_PROBLEM.search(detail)):
        return fail("invalid", f"This key was rejected by {label}. Check you copied all of it.")
    if status in (402, 429):
        return fail("quota", f"{label} accepted the key but says its rate limit or quota is used up. "
                             "Wait a minute and try again, or check your plan.")
    if status in (408, 500, 502, 503, 504, 529):
        return fail("other", f"{label} is temporarily unavailable (HTTP {status}). Please try again in a minute.")
    if status == 404:
        return fail("other", f"{label} does not know the model '{_scrub(model, key, 80)}' (HTTP 404).")
    return fail("other", f"{label} could not test the key (HTTP {status}).")
