"""
PICon Demo Backend — FastAPI server.

Both Experience Mode (human-in-the-loop) and Agent Test Mode use picon.run().

Experience Mode works by routing picon's agent calls through a bridge endpoint
on this server. When picon asks a "question" to the agent, it hits our bridge,
which holds the question until the human responds via the browser.

Agent Test Mode simply calls picon.run() with the user's external API endpoint.
"""

import asyncio
import datetime
import glob
import json
import tempfile
import re
import logging
import multiprocessing
import os
import sys
import queue
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Dict, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("picon-api")

# ---------------------------------------------------------------------------
# LLM gateway (Letsur, OpenAI-compatible)
# ---------------------------------------------------------------------------
# When LETSUR_API_KEY is set, every server-side LLM call (questioner, extractor,
# web search, evaluator) goes through the gateway with that one
# key instead of first-party OpenAI / Gemini keys. picon's agents call
# litellm.completion(model=...) and rely on the environment for credentials, so
# the switch is done by pointing litellm's "openai" provider at the gateway:
#   OPENAI_API_KEY  = LETSUR_API_KEY
#   OPENAI_API_BASE = https://gw.letsur.ai/v1   (litellm reads this)
#   OPENAI_BASE_URL = https://gw.letsur.ai/v1   (raw openai SDK reads this)
# Models that litellm would otherwise send to Google directly ("gemini/...")
# are renamed to "openai/<name>" so they also go through the gateway, which
# serves them under the same chat/completions API.
LETSUR_API_KEY = os.getenv("LETSUR_API_KEY", "")
LETSUR_API_BASE = os.getenv("LETSUR_API_BASE", "https://gw.letsur.ai/v1")
USE_LETSUR = bool(LETSUR_API_KEY)
_OPENAI_FIRST_PARTY_BASE = "https://api.openai.com/v1"


def _apply_llm_gateway_env():
    """Route litellm's openai provider (and the raw OpenAI SDK) through the gateway."""
    if not USE_LETSUR:
        return
    os.environ["OPENAI_API_KEY"] = LETSUR_API_KEY
    os.environ["OPENAI_API_BASE"] = LETSUR_API_BASE
    os.environ["OPENAI_BASE_URL"] = LETSUR_API_BASE


def _gateway_model(name: str) -> str:
    """Rewrite a litellm model name so it is served by the gateway."""
    if USE_LETSUR and name.startswith("gemini/"):
        return "openai/" + name[len("gemini/"):]
    return name


def _register_gateway_model_costs(models) -> None:
    """
    picon's agents call litellm.completion_cost() after every response and do
    not catch ModelNotMappedError, so a gateway model name such as
    "openai/gemini-2.5-flash" would crash the run. Register its price by
    copying litellm's entry for the first-party name ("gemini/gemini-2.5-flash",
    then the bare name).
    """
    if not USE_LETSUR:
        return
    import litellm
    for name in models:
        if not name.startswith("openai/") or name in litellm.model_cost:
            continue
        bare = name[len("openai/"):]
        src = litellm.model_cost.get(f"gemini/{bare}") or litellm.model_cost.get(bare)
        if not src:
            logger.warning("No litellm price entry found for %s; cost tracking will fail for it", name)
            continue
        entry = {k: src[k] for k in ("input_cost_per_token", "output_cost_per_token") if k in src}
        litellm.register_model({name: {**entry, "litellm_provider": "openai", "mode": "chat"}})


_apply_llm_gateway_env()
if USE_LETSUR:
    logger.info("LLM gateway enabled: openai-compatible calls go to %s", LETSUR_API_BASE)

# ---------------------------------------------------------------------------
# Vertex AI (Google Cloud) for "vertex_ai/..." models, e.g. the evaluator.
# ---------------------------------------------------------------------------
# litellm authenticates Vertex calls with Application Default Credentials, so
# the JSON credential in VERTEXAI_CREDENTIALS (service account or
# authorized_user) is written to a private file once and exposed to picon's
# worker through GOOGLE_APPLICATION_CREDENTIALS, together with the project and
# location. (Vertex "express mode" API keys are not supported by the installed
# litellm, so they are not used here.)
VERTEXAI_CREDENTIALS = os.getenv("VERTEXAI_CREDENTIALS", "")
VERTEXAI_PROJECT = os.getenv("VERTEXAI_PROJECT", "")
VERTEXAI_LOCATION = os.getenv("VERTEXAI_LOCATION") or os.getenv("VERTEXAI_REGION", "") or "global"
_VERTEX_CRED_FILE = ""
if VERTEXAI_CREDENTIALS:
    try:
        json.loads(VERTEXAI_CREDENTIALS)
        _cred_dir = os.path.join(tempfile.gettempdir(), "picon_vertex")
        os.makedirs(_cred_dir, exist_ok=True)
        _VERTEX_CRED_FILE = os.path.join(_cred_dir, "credentials.json")
        with open(_VERTEX_CRED_FILE, "w", encoding="utf-8") as _f:
            _f.write(VERTEXAI_CREDENTIALS)
        os.chmod(_VERTEX_CRED_FILE, 0o600)
        logger.info("Vertex AI credentials ready (project=%s, location=%s)", VERTEXAI_PROJECT, VERTEXAI_LOCATION)
    except Exception as _e:
        logger.error("VERTEXAI_CREDENTIALS is not valid JSON; vertex_ai/ models will fail: %s", _e)
        _VERTEX_CRED_FILE = ""
USE_VERTEX = bool(_VERTEX_CRED_FILE)


def _apply_vertex_env():
    """Point litellm's vertex_ai provider at the server's Google Cloud credentials."""
    if not USE_VERTEX:
        return
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = _VERTEX_CRED_FILE
    if VERTEXAI_PROJECT:
        os.environ["VERTEXAI_PROJECT"] = VERTEXAI_PROJECT
    os.environ["VERTEXAI_LOCATION"] = VERTEXAI_LOCATION

# ---------------------------------------------------------------------------
# SQLite for persistent storage (leaderboard + completed results)
# ---------------------------------------------------------------------------
SQLITE_PATH = os.getenv("SQLITE_PATH", "/tmp/picon_data.db")
_sqlite_lock = threading.Lock()


def _init_db():
    """Create tables if they don't exist."""
    with _sqlite_lock:
        conn = sqlite3.connect(SQLITE_PATH)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                model TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'community',
                arch TEXT NOT NULL DEFAULT 'Community',
                turns INTEGER NOT NULL DEFAULT 50,
                ic REAL NOT NULL DEFAULT 0,
                ec REAL NOT NULL DEFAULT 0,
                rc REAL NOT NULL DEFAULT 0,
                timestamp REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS completed_jobs (
                job_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                model TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                ic REAL,
                ec REAL,
                rc REAL,
                internal_responsiveness REAL,
                internal_consistency REAL,
                inter_session_stability REAL,
                intra_session_stability REAL,
                error TEXT,
                cost_usd REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cost_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                ip TEXT NOT NULL,
                cost REAL NOT NULL,
                date TEXT NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cost_log_ip_date ON cost_log (ip, date)"
        )
        conn.commit()
        conn.close()

# ---------------------------------------------------------------------------
# Concurrency control
# ---------------------------------------------------------------------------
MAX_CONCURRENT_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "60"))
# Soft deadline: at this point we log a warning and STOP counting fresh cost toward
# the user, but we keep reading messages from the subprocess so an almost-finished
# picon.run() can still deliver its result. Crucial for slow user backends (e.g. a
# single Ollama instance serving 4+ concurrent interrogation sessions).
JOB_TIMEOUT = int(os.getenv("JOB_TIMEOUT", "3600"))  # 60 minutes soft deadline
# Hard deadline: after this, we really terminate the subprocess. Must be >= JOB_TIMEOUT.
JOB_HARD_TIMEOUT = int(os.getenv("JOB_HARD_TIMEOUT", str(JOB_TIMEOUT + 7200)))  # +2h grace
# Once picon's evaluator actually starts (the worker reports it, see the
# "phase" message), the eval phase gets its OWN budget so a slow interview
# doesn't eat its time. A 50-turn interview produces ~70 Q/A pairs and the
# evaluator makes dozens of LLM calls, so this is generous on purpose.
EVAL_TIMEOUT = int(os.getenv("EVAL_TIMEOUT", "1800"))  # 30 min for eval after interview
# Experience Mode: if the browser stops polling for this many seconds, consider
# the session abandoned. The page sends a heartbeat every 15s and cancels the
# session explicitly when it is closed or refreshed, so this only has to catch
# crashed browsers; it must survive a laptop going to sleep, a background tab
# being throttled, or a few minutes of flaky network.
EXPERIENCE_ABANDON_TIMEOUT = int(os.getenv("EXPERIENCE_ABANDON_TIMEOUT", "1800"))  # 30 minutes
# Experience Mode: hard cap on the whole interview (human + picon). A 50-turn
# human interview typically takes 45-90 minutes; people take breaks.
EXPERIENCE_HARD_TIMEOUT = int(os.getenv("EXPERIENCE_HARD_TIMEOUT", "21600"))  # 6 hours
# Experience mode: how long one question may wait for the human's answer. picon
# calls the bridge like an LLM endpoint, and its default per-call timeout is
# 120s; a person who takes longer makes litellm time out and retry, which
# re-queues the same question and drops the answer that eventually arrives.
# The bridge therefore waits as long as the session itself may live (the
# abandon / hard-timeout checks end dead sessions), and picon's call timeout
# is raised to match (see run_kwargs["completion_kwargs"]). The bridge never
# fabricates an answer: a timeout ends the interview instead of silently
# recording "I'd rather not answer that." for a question the person never saw.
# How long /api/start holds the request waiting for the first question before
# telling the browser to poll /api/experience/status instead. Must stay below
# the frontend's 60s request deadline.
FIRST_QUESTION_WAIT = int(os.getenv("FIRST_QUESTION_WAIT", "40"))
# How long one /api/respond request is held waiting for picon's next question
# before returning {"pending": true}. Same constraint as above.
RESPOND_HOLD = int(os.getenv("RESPOND_HOLD", "40"))
# How long a finished session's results stay readable after the first read.
RESULTS_KEEP = int(os.getenv("RESULTS_KEEP", "1800"))
HUMAN_ANSWER_TIMEOUT = int(os.getenv("HUMAN_ANSWER_TIMEOUT", str(EXPERIENCE_HARD_TIMEOUT)))
# Manual interrogator (human asks the questions in Agent Test Mode): how long the
# picon subprocess blocks inside questioner.act() waiting for the human's next
# question before the job is failed.
MANUAL_QUESTION_TIMEOUT = int(os.getenv("MANUAL_QUESTION_TIMEOUT", "600"))  # 10 minutes


def _hard_kill(proc, grace: float = 5.0):
    """SIGTERM, then SIGKILL if the subprocess hasn't exited within `grace` seconds.
    picon workers can be wedged inside an LLM HTTP call and ignore SIGTERM."""
    if not proc or not proc.is_alive():
        return
    proc.terminate()
    proc.join(grace)
    if proc.is_alive():
        proc.kill()
        proc.join(grace)
_job_semaphore: Optional[asyncio.Semaphore] = None
_queued_job_ids: list = []  # ordered list of waiting job IDs for position tracking
_queue_lock: Optional[asyncio.Lock] = None


def _get_semaphore() -> asyncio.Semaphore:
    global _job_semaphore
    if _job_semaphore is None:
        _job_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
    return _job_semaphore


def _get_queue_lock() -> asyncio.Lock:
    global _queue_lock
    if _queue_lock is None:
        _queue_lock = asyncio.Lock()
    return _queue_lock


# ---------------------------------------------------------------------------
# API key pool — round-robin across multiple OpenAI keys
# ---------------------------------------------------------------------------
def _load_key_pool() -> list:
    """Load OpenAI keys from OPENAI_API_KEYS (comma-separated) or fall back to OPENAI_API_KEY."""
    if USE_LETSUR:
        # One gateway key serves every job; OPENAI_API_KEYS is ignored.
        return [LETSUR_API_KEY]
    multi = os.getenv("OPENAI_API_KEYS", "")
    if multi:
        keys = [k.strip() for k in multi.split(",") if k.strip()]
        if keys:
            return keys
    single = os.getenv("OPENAI_API_KEY", "")
    return [single] if single else []


_openai_key_pool: list = _load_key_pool()
_key_assignment_lock = threading.Lock()
# Track how many active jobs each key index has
_key_active_counts: Dict[int, int] = {i: 0 for i in range(len(_openai_key_pool))}


def _acquire_key() -> tuple:
    """Pick the least-loaded key. Returns (key_index, key_string)."""
    if not _openai_key_pool:
        return (-1, os.getenv("OPENAI_API_KEY", ""))
    with _key_assignment_lock:
        # Pick the key with fewest active jobs
        idx = min(_key_active_counts, key=_key_active_counts.get)
        _key_active_counts[idx] = _key_active_counts.get(idx, 0) + 1
        logger.info("Assigned key pool[%d] (%d active on this key)", idx, _key_active_counts[idx])
        return (idx, _openai_key_pool[idx])


def _release_key(idx: int):
    """Release a key slot back to the pool."""
    if idx < 0:
        return
    with _key_assignment_lock:
        _key_active_counts[idx] = max(0, _key_active_counts.get(idx, 1) - 1)
        logger.info("Released key pool[%d] (%d active on this key)", idx, _key_active_counts[idx])


# ---------------------------------------------------------------------------
# Server-paid Quick setup: the persona agent runs on our own first-party OpenAI
# keys when the user leaves the API key empty. Only SERVER_AGENT_MODELS are
# allowed then. These keys (OPENAI_API_KEYS) are separate from the gateway key
# above, which only serves PICon's own agents.
# ---------------------------------------------------------------------------
SERVER_AGENT_MODELS = tuple(
    m.strip() for m in os.getenv(
        "PICON_SERVER_AGENT_MODELS", "openai/gpt-6.1-terra,openai/gpt-6-luna,openai/gpt-6.2-sol"
    ).split(",") if m.strip()
)
_server_agent_keys: list = [k.strip() for k in os.getenv("OPENAI_API_KEYS", "").split(",") if k.strip()]
_server_key_counts: Dict[int, int] = {i: 0 for i in range(len(_server_agent_keys))}


def _server_agent_model(model: str) -> Optional[str]:
    """Return the canonical SERVER_AGENT_MODELS name for `model` (with or without
    the "openai/" prefix), or None if it is not one of them."""
    m = (model or "").strip()
    for allowed in SERVER_AGENT_MODELS:
        if m.lower() in (allowed.lower(), allowed.split("/", 1)[-1].lower()):
            return allowed
    return None


def _acquire_server_key() -> tuple:
    """Least-loaded key from OPENAI_API_KEYS. Returns (index, key)."""
    with _key_assignment_lock:
        idx = min(_server_key_counts, key=_server_key_counts.get)
        _server_key_counts[idx] += 1
        logger.info("Assigned server agent key[%d] (%d active)", idx, _server_key_counts[idx])
        return idx, _server_agent_keys[idx]


def _release_server_key(idx: int):
    if idx < 0:
        return
    with _key_assignment_lock:
        _server_key_counts[idx] = max(0, _server_key_counts.get(idx, 1) - 1)
        logger.info("Released server agent key[%d] (%d active)", idx, _server_key_counts[idx])

# picon uses the first 10 turns for pre-screening questions;
# the user-facing "num_turns" includes those, so subtract before calling picon.run().
# picon's max_turns already includes the 10 predefined get-to-know questions,
# so we pass the user's requested turns directly (no subtraction needed).
# The repeat phase (10 more turns) runs on top of max_turns automatically.


SUPPORTED_TURNS = (15, 30, 50)
DEFAULT_TURNS = 30


def _uses_seed_question(picon_turns: int) -> bool:
    """15 and 30 open with one random get-to-know question (of the 10 WVS); 50 keeps the 10 WVS questions."""
    return picon_turns < 50


def _normalize_turns(n: int) -> int:
    """Snap a requested turn count to the three supported protocols.

    15 (quick) and 30 (default) = one random get-to-know question + interrogation.
    50 = the original protocol (picon's bundled 10 WVS questions).
    Anything else (e.g. 75 from a stale cached frontend) snaps to the nearest
    supported protocol instead of running an undefined hybrid.
    """
    if n <= 15:
        return 15
    if n < 50:
        return 30
    return 50

# ---------------------------------------------------------------------------
# Usage / Budget tracking  (SQLite-backed, survives restarts)
# ---------------------------------------------------------------------------
# Hard cap per individual job (prevents a single runaway evaluation). 0 = off.
MAX_COST_PER_JOB = float(os.getenv("MAX_COST_PER_JOB", "3.0"))
# Daily per-IP budget — once an IP crosses this, new jobs are rejected. 0 = off.
MAX_COST_PER_IP_DAILY = float(os.getenv("MAX_COST_PER_IP_DAILY", "10.0"))
# In-memory cache for per-job totals (fast path; rebuilt from SQLite on restart isn't
# needed because per-job cost only matters while the job is running).
_cost_lock = threading.Lock()
job_costs: Dict[str, float] = {}  # job_id -> cumulative USD


class _QueueLogStream:
    """File-like object that forwards writes to a multiprocessing.Queue as ('log', line) tuples."""

    def __init__(self, q: multiprocessing.Queue):
        self._q = q
        self._buf = ""

    def write(self, s: str):
        if not s:
            return
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                try:
                    self._q.put(("log", line))
                except Exception:
                    pass

    def flush(self):
        if self._buf.strip():
            try:
                self._q.put(("log", self._buf))
            except Exception:
                pass
        self._buf = ""


def _picon_worker(result_queue: multiprocessing.Queue, run_kwargs: dict, openai_key: str = "", extra_env: Optional[dict] = None, manual_queue: Optional[multiprocessing.Queue] = None):
    """
    Runs inside a subprocess. Sets the assigned OpenAI key in the subprocess
    environment, then calls picon.run(). Used by both Agent Test and Experience modes.

    Captures stdout, stderr, and root logger output and forwards them as
    ('log', line) messages so the parent can expose them via /api/agent/logs.

    When manual_queue is given (manual interrogator mode), the questioner's
    act() is replaced: each main-interrogation question comes from the human
    via manual_queue instead of an LLM call. Everything else — get-to-know and
    repeat phases, extractor/web-search, confirmation questions (generated with
    questioner.model, still a real LLM), evaluator — runs unchanged.
    """
    if openai_key:
        os.environ["OPENAI_API_KEY"] = openai_key
    # Apply user-supplied env vars (already sanitized by the parent process).
    if extra_env:
        for k, v in extra_env.items():
            os.environ[k] = str(v)
    # Gateway routing for picon's own agents, applied AFTER extra_env so a
    # user-supplied OPENAI_API_KEY cannot redirect the server's calls.
    _apply_llm_gateway_env()
    _apply_vertex_env()
    _register_gateway_model_costs(list(PICON_AGENT_MODELS.values()))
    # Server-owned Azure creds for picon's evaluator (modified monitoring required
    # since Experience mode collects human data). Stored under PICON_AZURE_* on
    # Railway to avoid collision with any user-supplied AZURE_* and mapped to the
    # names litellm expects here, AFTER extra_env so server config always wins.
    for src, dst in (
        ("PICON_AZURE_API_KEY", "AZURE_API_KEY"),
        ("PICON_AZURE_API_BASE", "AZURE_API_BASE"),
        ("PICON_AZURE_API_VERSION", "AZURE_API_VERSION"),
    ):
        val = os.environ.get(src)
        if val:
            os.environ[dst] = val

    # Install log capture BEFORE importing picon so its module-level logger setup is intercepted.
    import logging as _logging
    stream = _QueueLogStream(result_queue)
    sys.stdout = stream
    sys.stderr = stream
    root = _logging.getLogger()
    handler = _logging.StreamHandler(stream)
    handler.setFormatter(_logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S"))
    root.addHandler(handler)
    root.setLevel(_logging.INFO)

    import picon

    # Report picon's real phase transitions to the parent: the retest
    # (finalize) and the evaluator (evaluate). The parent uses the latter to
    # start the eval timeout and to tell the browser the interview is over.
    # Installed before any other patch of these methods so the manual-mode
    # wrapper below builds on it.
    from picon.env.interrogation_env import InterrogationEnv as _EnvPhases

    _orig_finalize_phase = _EnvPhases.finalize
    _orig_evaluate_phase = _EnvPhases.evaluate

    def _finalize_with_phase(self, *a, **kw):
        result_queue.put(("phase", "repeat"))
        return _orig_finalize_phase(self, *a, **kw)

    def _evaluate_with_phase(self, *a, **kw):
        result_queue.put(("phase", "evaluating"))
        return _orig_evaluate_phase(self, *a, **kw)

    _EnvPhases.finalize = _finalize_with_phase
    _EnvPhases.evaluate = _evaluate_with_phase

    # The interview guideline (first message) ships inside picon-eval and still
    # describes the old 15/50 options. picon.run() never passes
    # instruction_path, so default it to this repo's copy.
    _orig_env_init = _EnvPhases.__init__

    def _env_init_with_instruction(self, *a, **kw):
        if not kw.get("instruction_path") and os.path.exists(INTERVIEW_INSTRUCTION_PATH):
            kw["instruction_path"] = INTERVIEW_INSTRUCTION_PATH
        return _orig_env_init(self, *a, **kw)

    _EnvPhases.__init__ = _env_init_with_instruction

    # Questioner prompt variant (human study pages). picon.run() hardcodes
    # get_prompt_path("questioner.txt") for the questioner, so swap the path at
    # the get_agent boundary, the same hook the manual interrogator uses below.
    # Must be installed BEFORE the manual patch so that wrapper builds on it.
    questioner_prompt_path = run_kwargs.pop("questioner_prompt_path", None)
    if questioner_prompt_path:
        import picon.api as _picon_api_mod

        _orig_get_agent_for_prompt = _picon_api_mod.get_agent

        def _get_agent_with_prompt(role, prompt_path, **agent_kwargs):
            if role == "questioner":
                prompt_path = questioner_prompt_path
            return _orig_get_agent_for_prompt(role, prompt_path, **agent_kwargs)

        _picon_api_mod.get_agent = _get_agent_with_prompt
        result_queue.put(("log", f"Questioner prompt: {os.path.basename(questioner_prompt_path)}"))

    if manual_queue is not None:
        import picon.api
        from picon.schemas import Action as _Action

        _orig_get_agent = picon.api.get_agent

        def _patched_get_agent(role, prompt_path, **agent_kwargs):
            agent = _orig_get_agent(role, prompt_path, **agent_kwargs)
            if role != "questioner":
                return agent
            turn_counter = {"n": 0}

            def _human_act():
                turn_counter["n"] += 1
                last_answer = next(
                    (m.get("content", "") for m in reversed(agent.memory) if m.get("role") == "user"),
                    "",
                )
                result_queue.put(("await_question", {
                    "turn": turn_counter["n"],
                    "last_answer": last_answer,
                }))
                try:
                    human_question = manual_queue.get(timeout=MANUAL_QUESTION_TIMEOUT)
                except queue.Empty:
                    raise RuntimeError(
                        f"Manual interrogator timed out: no question received "
                        f"within {MANUAL_QUESTION_TIMEOUT}s."
                    )
                human_question = str(human_question).strip()
                agent.update_memory(role="assistant", content=human_question)
                return _Action(agent=agent.role, action_type="respond", content=human_question)

            # Instance attribute shadows the bound method — only THIS agent's
            # act() is replaced; agent.model stays gpt-5 so the confirmation
            # questions in check_external keep using the real LLM.
            agent.act = _human_act
            return agent

        picon.api.get_agent = _patched_get_agent

        # Manual runs skip the predefined get-to-know phase entirely: the human
        # interrogates from turn 1. The retest still needs originals to repeat,
        # so finalize() re-asks the human's first questions (1 on 15/30-turn
        # runs, 10 on 50-turn ones) after relabeling those turns as get_to_know,
        # which is exactly the shape the evaluator's intra-session pairing
        # (zip(get_to_knows, repeats) + substring assert) expects.
        from picon.env.interrogation_env import InterrogationEnv as _Env

        _orig_reset = _Env.reset
        _orig_finalize = _Env.finalize

        def _manual_reset(self, reset_only=False):
            saved_questions = self.active_questions
            self.active_questions = []
            try:
                # Empty question list -> reset() sends only the interview
                # instruction; current_turn stays 0.
                return _orig_reset(self, reset_only=reset_only)
            finally:
                self.active_questions = saved_questions

        def _manual_finalize(self):
            n_repeat = 1 if _uses_seed_question(self.max_turns) else 10
            firsts = [t for t in self.state.history if t.type == "main_interrogation"][:n_repeat]
            for t in firsts:
                t.type = "get_to_know"
            self.active_questions = [
                {"id": f"manual_{i + 1}", "question": t.environment_observation[0].response.question}
                for i, t in enumerate(firsts)
            ]
            return _orig_finalize(self)

        _Env.reset = _manual_reset
        _Env.finalize = _manual_finalize

    # picon's AI check raises before the env logs "[RESPONSE] ...", so the answer
    # that tripped it never reached the UI and runs just ended with "AI detected".
    # Log it in the same format first so the user sees it, then re-raise.
    try:
        from picon.env.interviewee_simulator.base_interviewee_simulator import (
            BaseIntervieweeSimulator as _BIS,
        )
        _orig_ai_check = _BIS._ai_check

        def _ai_check_show_answer(self, message, response):
            try:
                return _orig_ai_check(self, message, response)
            except ValueError as e:
                if str(e) == "AI Detected":
                    logging.info("[RESPONSE] %s: %s", self.name or "Interviewee", response)
                raise

        _BIS._ai_check = _ai_check_show_answer
    except Exception as e:  # never block a run over a display tweak
        logging.warning("Could not patch AI check display: %s", e)

    # 15- and 30-turn runs open with ONE get-to-know question drawn at random from
    # picon's bundled 10-question WVS bank; 50-turn runs keep the original
    # protocol (all 10). picon picks the question with random.Random(question_seed)
    # (default 42, i.e. always the same one), so pass a fresh seed per run.
    # Manual-interrogator runs have no get-to-know phase (see _manual_reset above).
    if _uses_seed_question(run_kwargs.get("num_turns", 50)) and manual_queue is None:
        import random as _random
        run_kwargs = {**run_kwargs, "num_get_to_know_q": 1,
                      "question_seed": _random.SystemRandom().randrange(2**31)}

    try:
        result = picon.run(**run_kwargs)
        result_queue.put(("result", result))
    except Exception as e:
        import traceback
        result_queue.put(("log", f"ERROR: {e}"))
        result_queue.put(("log", traceback.format_exc()))
        result_queue.put(("error", str(e)))
    finally:
        try:
            stream.flush()
        except Exception:
            pass


def _client_ip(request: Request) -> str:
    """Best-effort client IP — respects X-Forwarded-For (Railway / reverse proxy)."""
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _get_ip_daily_cost(ip: str) -> float:
    """Read today's cumulative cost for an IP from SQLite."""
    today = time.strftime("%Y-%m-%d")
    try:
        with _sqlite_lock:
            conn = sqlite3.connect(SQLITE_PATH)
            row = conn.execute(
                "SELECT COALESCE(SUM(cost), 0) FROM cost_log WHERE ip = ? AND date = ?",
                (ip, today),
            ).fetchone()
            conn.close()
            return float(row[0]) if row else 0.0
    except Exception as e:
        logger.warning("_get_ip_daily_cost failed for %s: %s", ip, e)
        return 0.0


async def _check_ip_budget(ip: str):
    """Raise HTTP 429 if the IP has already exceeded its daily budget."""
    if MAX_COST_PER_IP_DAILY <= 0:
        return
    spent = await asyncio.to_thread(_get_ip_daily_cost, ip)
    if spent >= MAX_COST_PER_IP_DAILY:
        raise HTTPException(
            status_code=429,
            detail=f"Daily usage limit reached (${spent:.4f} of ${MAX_COST_PER_IP_DAILY:.2f}). Try again tomorrow.",
        )


def _add_job_cost(job_id: str, cost: float) -> float:
    """Accumulate cost for a job. Writes to in-memory cache + SQLite."""
    with _cost_lock:
        job_costs[job_id] = job_costs.get(job_id, 0.0) + cost
        job_total = job_costs[job_id]

    # Persist to SQLite
    job = agent_jobs.get(job_id) or sessions.get(job_id, {})
    ip = job.get("client_ip", "unknown")
    today = time.strftime("%Y-%m-%d")
    try:
        with _sqlite_lock:
            conn = sqlite3.connect(SQLITE_PATH)
            conn.execute(
                "INSERT INTO cost_log (job_id, ip, cost, date, created_at) VALUES (?, ?, ?, ?, ?)",
                (job_id, ip, cost, today, time.time()),
            )
            conn.commit()
            conn.close()
    except Exception as e:
        logger.warning("_add_job_cost SQLite write failed for job %s: %s", job_id, e)

    return job_total


def _cancel_job_over_budget(job_id: str, scope: str, total: float, limit: float):
    """Kill the subprocess and mark the job cancelled."""
    job = agent_jobs.get(job_id)
    if not job or job.get("is_complete"):
        return
    msg = f"Budget exceeded ({scope}): ${total:.4f} > limit ${limit:.2f}"
    job["status"] = "cancelled"
    job["is_complete"] = True
    job["error"] = msg
    _hard_kill(job.get("process"))
    logger.warning("Job %s cancelled — %s", job_id, msg)

# Agent model configuration for picon pipeline
# Questioner prompt variants for the human study pages (/demo/neutral/,
# /demo/privacy-preserving/). Files live next to this module in api/prompts/.
# A normal Experience run (no variant) keeps picon's bundled questioner.txt.
_PROMPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")
INTERVIEW_INSTRUCTION_PATH = os.path.join(_PROMPTS_DIR, "interview_instruct.txt")
QUESTIONER_VARIANTS = {
    "neutral": os.path.join(_PROMPTS_DIR, "neutral_questioner.txt"),
    "privacy_preserving": os.path.join(_PROMPTS_DIR, "privacy_preserving_questioner.txt"),
}
# Study sessions (any session started with a questioner_variant) are archived
# here as one JSON per session: transcript, scores, and picon's raw result.
# Empty = archiving off (the Download Eval button still works).
HUMAN_STUDY_DIR = os.getenv("HUMAN_STUDY_DIR", "")
# Successful non-study runs (plain Experience + both Agent Test modes) are kept
# as {DEMO_ARCHIVE_DIR}/{experience|agent_test}/{YYYYmmdd}/{YYYYmmdd_HHMMSS}_{name}_{id}.json
# (KST). Defaults to a "demo" folder next to HUMAN_STUDY_DIR.
DEMO_ARCHIVE_DIR = os.getenv("DEMO_ARCHIVE_DIR") or (
    os.path.join(os.path.dirname(HUMAN_STUDY_DIR.rstrip("/")), "demo") if HUMAN_STUDY_DIR else ""
)
_KST = datetime.timezone(datetime.timedelta(hours=9))

PICON_AGENT_MODELS = {
    "questioner_model": _gateway_model(os.getenv("PICON_QUESTIONER_MODEL", "gpt-5")),
    "extractor_model": _gateway_model(os.getenv("PICON_EXTRACTOR_MODEL", "gpt-5.1")),
    "web_search_model": _gateway_model(os.getenv("PICON_WEB_SEARCH_MODEL", "gpt-5")),
    "evaluator_model": _gateway_model(os.getenv("PICON_EVALUATOR_MODEL", "gemini/gemini-2.5-flash")),
}


# ---------------------------------------------------------------------------
# Completed job archive (SQLite-backed, survives restarts)
# ---------------------------------------------------------------------------

def _archive_job(job_id: str, data: dict):
    """Persist a completed job to SQLite."""
    scores = data.get("scores") or {}
    try:
        with _sqlite_lock:
            conn = sqlite3.connect(SQLITE_PATH)
            conn.execute(
                """INSERT OR REPLACE INTO completed_jobs
                   (job_id, name, model, status, ic, ec, rc,
                    internal_responsiveness, internal_consistency,
                    inter_session_stability, intra_session_stability,
                    error, cost_usd, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (job_id, data.get("name", ""), data.get("model", ""),
                 data.get("status", "unknown"),
                 scores.get("ic"), scores.get("ec"), scores.get("rc"),
                 scores.get("internal_responsiveness"),
                 scores.get("internal_consistency"),
                 scores.get("inter_session_stability"),
                 scores.get("intra_session_stability"),
                 data.get("error"), data.get("cost_usd", 0.0), time.time()),
            )
            conn.commit()
            conn.close()
    except Exception as e:
        logger.warning("Failed to archive job %s: %s", job_id, e)


def _get_archived_job(job_id: str) -> Optional[dict]:
    """Retrieve a completed job from SQLite."""
    try:
        with _sqlite_lock:
            conn = sqlite3.connect(SQLITE_PATH)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM completed_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            conn.close()
            if not row:
                return None
            row = dict(row)
        scores = {
            "ic": row["ic"], "ec": row["ec"], "rc": row["rc"],
            "internal_responsiveness": row["internal_responsiveness"],
            "internal_consistency": row["internal_consistency"],
            "inter_session_stability": row["inter_session_stability"],
            "intra_session_stability": row["intra_session_stability"],
        }
        return {
            "session_id": row["job_id"],
            "status": row["status"],
            "name": row["name"],
            "is_complete": True,
            "scores": scores,
            "error": row["error"],
            "cost_usd": row["cost_usd"],
        }
    except Exception as e:
        logger.warning("Failed to retrieve archived job %s: %s", job_id, e)
        return None


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Expand default thread pool so Experience Mode bridge doesn't starve
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=300))

    _init_db()
    logger.info("SQLite leaderboard initialized at %s", SQLITE_PATH)
    yield
    logger.info("Shutting down, %d active sessions", len(sessions))


app = FastAPI(title="PICon Demo API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

# ---------------------------------------------------------------------------
# Session store for Experience Mode bridge
# ---------------------------------------------------------------------------
# Each session holds queues for synchronizing picon <-> human
sessions: Dict[str, dict] = {}
# {
#   session_id: {
#     "question_queue": queue.Queue,  # picon puts question, browser reads
#     "response_queue": queue.Queue,  # browser puts response, picon reads
#     "task": asyncio.Task,           # background picon.run() task
#     "status": str,                  # "running", "complete", "error"
#     "progress": dict,               # latest progress info
#     "result": dict | None,          # final eval scores
#     "error": str | None,
#     "name": str,
#   }
# }

# Background jobs for Agent Test Mode
agent_jobs: Dict[str, dict] = {}


# ===========================================================================
# Pydantic models
# ===========================================================================

class ExperienceStartRequest(BaseModel):
    name: str
    num_turns: int = DEFAULT_TURNS
    # One of QUESTIONER_VARIANTS (human study pages); None = default questioner.
    questioner_variant: Optional[str] = None


class ExperienceRespondRequest(BaseModel):
    session_id: str
    response: str
    # 0-based index of this answer (number of answers the browser has already
    # had acknowledged). Lets the browser retry a failed POST without the
    # same answer being delivered to picon twice. Older pages omit it.
    turn: Optional[int] = None
    # Sent by pages that understand {"pending": true}; older cached pages keep
    # the old behaviour (request held until the next question, up to 10 min).
    accept_pending: bool = False


class AgentStartRequest(BaseModel):
    name: str
    mode: str = "quick"  # "external" or "quick"
    model: str = ""
    api_base: Optional[str] = None
    api_key: Optional[str] = None
    api_version: Optional[str] = None  # for Azure-style providers
    extra_env: Optional[dict] = None   # arbitrary env vars for litellm (e.g. AWS_*, AZURE_*)
    persona: Optional[str] = None
    num_turns: int = DEFAULT_TURNS
    num_sessions: int = 2
    interrogator: str = "picon"  # "picon" (automated) or "manual" (human asks)


class AgentQuestionRequest(BaseModel):
    session_id: str
    question: str


# Env var keys the user is NOT allowed to set — would collide with picon's
# evaluator auth or leak server-internal config.
_EXTRA_ENV_DENYLIST = {
    # Picon evaluator / search keys (server-owned)
    "OPENAI_API_KEY", "OPENAI_API_KEYS",
    "GEMINI_API_KEY",
    "SERPER_API_KEY", "TAVILY_API_KEY",
    "LETSUR_API_KEY", "LETSUR_API_BASE",
    "GOOGLE_APPLICATION_CREDENTIALS", "VERTEXAI_CREDENTIALS",
    "VERTEXAI_PROJECT", "VERTEXAI_LOCATION", "VERTEXAI_REGION",
    # Note: AZURE_API_KEY/BASE/VERSION are NOT denylisted — the server's own Azure
    # creds live under PICON_AZURE_* and are re-applied after extra_env in the
    # worker, so a user-supplied AZURE_* cannot overwrite them. Leech risk for
    # azure/azure_ai agents is closed by the leech-prefix check in agent_start.
    # Server config
    "BRIDGE_BASE_URL", "MAX_CONCURRENT_JOBS",
    "MAX_COST_PER_IP_DAILY", "MAX_COST_PER_JOB",
    "REDIS_URL", "SQLITE_PATH",
    # Runtime / shell (prevent hijacking)
    "PATH", "HOME", "PYTHONPATH", "LD_PRELOAD", "LD_LIBRARY_PATH",
    "OPENBLAS_NUM_THREADS",
}
_EXTRA_ENV_DENY_PREFIXES = ("PICON_",)


def _sanitize_extra_env(raw: Optional[dict]) -> dict:
    """Filter user-supplied env vars: reject denylisted keys, coerce to strings.

    Raises HTTPException(400) if a denied key is present.
    """
    if not raw:
        return {}
    clean: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k:
            continue
        key = k.strip()
        up = key.upper()
        if up in _EXTRA_ENV_DENYLIST or any(up.startswith(p) for p in _EXTRA_ENV_DENY_PREFIXES):
            raise HTTPException(
                status_code=400,
                detail=f"Env var '{key}' is not allowed (reserved by server).",
            )
        clean[key] = "" if v is None else str(v)
    return clean


# ===========================================================================
# Bridge endpoint — picon calls this as if it were an OpenAI-compatible agent
# ===========================================================================

@app.post("/bridge/{session_id}/v1/chat/completions")
async def bridge_chat_completions(session_id: str, request: Request):
    """
    OpenAI-compatible endpoint that picon.run() calls as the 'agent'.
    Extracts the latest question from the messages, sends it to the browser,
    and waits for the human to respond.
    """
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    body = await request.json()
    messages = body.get("messages", [])

    # Picon sends questions as the "user" role (picon is the interviewer).
    # Extract the last user message as the question to display.
    last_question = ""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            last_question = msg.get("content", "")
            break

    # Put the question in the queue for the browser to pick up
    question_item = {
        "question": last_question,
        "messages": messages,
        "turn": session.get("turn_count", 0),
    }
    # The latest question is also kept on the session so a retried
    # /api/respond can re-deliver it when the original response was lost on
    # the way to the browser (the queue entry is consumed only once).
    session["last_question_item"] = question_item
    session["question_queue"].put(question_item)
    if "transcript" in session:
        session["transcript"].append({
            "turn": session.get("turn_count", 0),
            "question": last_question,
            "asked_at": time.time(),
            "response": None,
            "answered_at": None,
        })
    session["turn_count"] = session.get("turn_count", 0) + 1

    # Wait for the human to respond (abandon detection is handled by the drain
    # loop). Poll in short slices so a cancelled / timed-out session releases
    # this call instead of holding the thread for hours.
    human_response = None
    wait_deadline = time.time() + HUMAN_ANSWER_TIMEOUT
    while time.time() < wait_deadline:
        try:
            human_response = await asyncio.to_thread(
                session["response_queue"].get, timeout=5
            )
            break
        except queue.Empty:
            if session["status"] not in ("running", "queued"):
                break
    if human_response is None:
        # Session ended (cancelled, abandoned, hard timeout) or the person never
        # answered: fail the picon call rather than invent an answer.
        raise HTTPException(status_code=503, detail="Session ended before the human answered")

    # Return as OpenAI chat completion format
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:8]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "human",
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant",
                "content": human_response,
            },
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


# ===========================================================================
# Experience Mode — human-in-the-loop via bridge
# ===========================================================================

@app.post("/api/start")
async def experience_start(req: ExperienceStartRequest, request: Request):
    """Start Experience Mode: launches picon.run() with bridge as the agent endpoint.

    If all concurrency slots are full the session enters 'queued' status and the
    response returns immediately so the browser can poll /api/experience/status.
    """
    ip = _client_ip(request)
    await _check_ip_budget(ip)

    variant = req.questioner_variant or None
    if variant and variant not in QUESTIONER_VARIANTS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown questioner_variant '{variant}'. Valid: {sorted(QUESTIONER_VARIANTS)}",
        )

    session_id = str(uuid.uuid4())

    # Determine the server's own URL for the bridge
    bridge_base = os.getenv("BRIDGE_BASE_URL", "http://localhost:8000")
    agent_api_base = f"{bridge_base}/bridge/{session_id}/v1"

    session = {
        "question_queue": queue.Queue(),
        "response_queue": queue.Queue(),
        "task": None,
        "status": "queued",
        "progress": {"phase": "init", "current": 0, "total": None},
        "result": None,
        "error": None,
        "name": req.name,
        "turn_count": -1,
        "client_ip": ip,
        "key_idx": -1,
        "last_poll_time": time.time(),
        "started_at": time.time(),
        "eval_started_at": None,
        # Human study bookkeeping. The transcript is recorded server-side as
        # questions pass through the bridge and answers through /api/respond,
        # so it survives even when picon's own result never materialises
        # (abandoned, timed out, or failed evaluation).
        "questioner_variant": variant,
        "num_turns_requested": req.num_turns,
        "transcript": [],
        "picon_result": None,
    }
    sessions[session_id] = session

    # Subtract pre-screening turns so picon gets pure interview turn count
    picon_turns = _normalize_turns(req.num_turns)
    session["picon_turns"] = picon_turns

    # Launch background task (will wait for semaphore if at capacity)
    task = asyncio.create_task(
        _run_experience_session(session_id, req.name, agent_api_base, picon_turns)
    )
    session["task"] = task

    # If a slot is available, wait briefly for the first question so the UX
    # stays snappy. Otherwise return immediately with queued status.
    sem = _get_semaphore()
    if sem._value > 0:
        # Slot likely available: wait briefly for the first question. Seed
        # generation plus picon start-up can take longer than this (e.g. when
        # Azure rate-limits and litellm backs off), so on timeout hand the
        # session to the status poll instead of failing: the browser's own
        # request deadline is 60s, and an error here used to orphan a session
        # that was still starting fine.
        try:
            first_q = await asyncio.to_thread(
                session["question_queue"].get, timeout=FIRST_QUESTION_WAIT
            )
        except queue.Empty:
            if session["status"] == "error":
                raise HTTPException(status_code=500, detail=session.get("error") or "Interview failed to start")
            return {
                "session_id": session_id,
                "status": "starting",
                "first_question": None,
                "progress": session["progress"],
            }

        if first_q.get("question") == "__COMPLETE__":
            error = session.get("error") or "Interview failed to start"
            raise HTTPException(status_code=500, detail=error)

        session["first_question_delivered"] = True
        return {
            "session_id": session_id,
            "status": "running",
            "first_question": first_q["question"],
            "progress": session["progress"],
        }

    # No slots — return queued status, frontend will poll
    return {
        "session_id": session_id,
        "status": "queued",
        "first_question": None,
        "progress": session["progress"],
    }


@app.post("/api/experience/cancel/{session_id}")
async def experience_cancel(session_id: str):
    """End an Experience session right away (the browser calls this when the
    page is refreshed or closed, instead of letting the 2-minute abandon timer
    expire). Only the interview phase is cancelled: once the human's last
    answer is in and evaluation has started, the run is left to finish so the
    result (and the study archive) is not lost."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    if session["status"] not in ("queued", "running"):
        return {"status": session["status"]}
    if session.get("eval_started_at") is not None:
        return {"status": session["status"], "note": "evaluation in progress; not cancelled"}
    proc = session.get("process")
    if proc and proc.is_alive():
        await asyncio.get_running_loop().run_in_executor(None, _hard_kill, proc)
    task = session.get("task")
    if task and not task.done():
        task.cancel()
    session["status"] = "cancelled"
    session["error"] = "Cancelled: page closed or refreshed"
    session["question_queue"].put({"question": "__COMPLETE__", "turn": -1})
    logger.info("Experience %s cancelled by the browser (page closed/refreshed)", session_id)
    return {"status": "cancelled"}


@app.get("/api/experience/status/{session_id}")
async def experience_status(session_id: str):
    """Poll experience session status — used when session was queued at start."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    session["last_poll_time"] = time.time()
    queue_position = None
    if session["status"] == "queued" and session_id in _queued_job_ids:
        queue_position = _queued_job_ids.index(session_id) + 1

    resp = {
        "session_id": session_id,
        "status": session["status"],
        "queue_position": queue_position,
        "max_concurrent": MAX_CONCURRENT_JOBS,
        "progress": session["progress"],
        "first_question": None,
    }

    # If it transitioned to running, try to grab the first question. Only
    # until it has been delivered once: the page keeps calling this endpoint as
    # a heartbeat for the whole interview, and popping the queue then would
    # steal the next question from the pending /api/respond.
    if session["status"] == "running" and not session.get("first_question_delivered"):
        try:
            first_q = session["question_queue"].get_nowait()
            if first_q.get("question") in ("__COMPLETE__", "__EVAL__"):
                session["question_queue"].put(first_q)
                resp["error"] = session.get("error") or "Interview failed to start"
            else:
                session["first_question_delivered"] = True
                resp["first_question"] = first_q["question"]
        except queue.Empty:
            pass  # not ready yet, keep polling

    if session["status"] == "error":
        resp["error"] = session.get("error")

    return resp


@app.post("/api/respond")
async def experience_respond(req: ExperienceRespondRequest):
    """Human sends a response; forward it to picon via the bridge queue."""
    session = sessions.get(req.session_id)
    if session:
        session["last_poll_time"] = time.time()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    # Put human's response in the queue for picon to pick up. A retried POST
    # (same `turn` as an answer already accepted) is not delivered again: it
    # just waits for the next question like the original request did.
    answers_received = session.get("answers_received", 0)
    if req.turn is not None and req.turn < answers_received:
        logger.info("Experience %s duplicate answer for turn %d ignored", req.session_id, req.turn)
    else:
        session["response_queue"].put(req.response)
        session["answers_received"] = answers_received + 1
        # Number of questions asked so far: the next question picon asks will
        # carry turn >= this mark. Stored on the session so a retry of this
        # answer waits for (or re-delivers) the same next question.
        session["answer_mark"] = session.get("turn_count", 0)
        transcript = session.get("transcript")
        if transcript and transcript[-1].get("response") is None:
            transcript[-1]["response"] = req.response
            transcript[-1]["answered_at"] = time.time()
    answer_mark = session.get("answer_mark", 0)

    # The eval phase is NOT inferred from the turn count here: picon asks extra
    # confirmation questions that are not counted as turns, and the repeat
    # (retest) questions come after the last counted turn, so the bridge's
    # question count reaches picon_turns while the interview is still going.
    # The worker reports the real phase transitions (see _picon_worker).

    # Wait for picon to process and produce the next question (or finish).
    # Under heavy load LLM calls can be slow, so we retry with a long total deadline
    # rather than giving up after a single timeout.
    # The next question is taken from session["last_question_item"] (set by the
    # bridge for every question) rather than only from question_queue: a queue
    # entry can be consumed by an earlier /api/respond whose response never
    # reached the browser (tunnel hiccup), and the retry must still get it.
    # The request is held at most RESPOND_HOLD seconds. If picon is still
    # working, the browser gets {"pending": true} and re-sends the same answer
    # (same `turn`, deduped above), which lands back in this loop. Keeping each
    # request short lets the browser notice a request the tunnel dropped within
    # its 60s deadline instead of after minutes of silence.
    next_q = None
    deadline = time.time() + (RESPOND_HOLD if req.accept_pending else 600)
    while time.time() < deadline:
        if session.get("eval_started_at") is not None or session["status"] in ("complete", "error", "cancelled"):
            return {
                "next_question": None,
                "is_complete": True,
                "progress": session["progress"],
            }
        latest = session.get("last_question_item")
        if latest and latest.get("turn", -1) >= answer_mark:
            next_q = latest
            # Drop the queue copies of questions up to this one so the status
            # endpoint does not hand a stale question to a later poll. Keep
            # sentinels.
            try:
                while True:
                    item = session["question_queue"].get_nowait()
                    if item.get("question") in ("__COMPLETE__", "__EVAL__"):
                        session["question_queue"].put(item)
                        break
                    if item.get("turn", -1) >= next_q.get("turn", -1):
                        break
            except queue.Empty:
                pass
            break
        await asyncio.sleep(0.5)

    if next_q is None and not req.accept_pending:
        # Old page, full 10 min elapsed: something is stuck.
        return {
            "next_question": None,
            "is_complete": True,
            "progress": session["progress"],
            "error": "Timed out waiting for next question",
        }
    if next_q is None:
        # picon has not produced the next question yet; the browser re-polls.
        return {
            "next_question": None,
            "is_complete": False,
            "pending": True,
            "progress": session["progress"],
        }

    # Check if it's a completion signal (interview over, or evaluator started)
    if next_q.get("question") in ("__COMPLETE__", "__EVAL__"):
        return {
            "next_question": None,
            "is_complete": True,
            "progress": session["progress"],
        }

    # next_q["turn"]: -1=instruction, 0=first question, 1=second, ...
    # Display as 1-based, skipping instruction
    turn = next_q.get("turn", 0)
    session["progress"]["current"] = turn + 1

    # Update phase. Turn count alone cannot decide the phase: confirmation
    # questions are interleaved into the main interrogation, so the human can
    # be past picon_turns questions while picon is still mid-interrogation.
    # - Predefined: one random get-to-know question on 15/30-turn runs, the original
    #   10 WVS questions on 50-turn runs (they always come first, in order).
    # - Repeat (retest): picon's finalize() always prefixes the retest with
    #   "Just to clarify, " and can only start once picon's internal turn
    #   counter reaches picon_turns, so require both signals.
    # - Everything else is the main interrogation.
    picon_turns = session.get("picon_turns", 30)
    num_predefined = 1 if _uses_seed_question(picon_turns) else 10
    if turn < num_predefined:
        session["progress"]["phase"] = "predefined"
    elif turn >= picon_turns and next_q["question"].startswith("Just to clarify"):
        session["progress"]["phase"] = "repeat"
    else:
        session["progress"]["phase"] = "main"

    return {
        "next_question": next_q["question"],
        "is_complete": False,
        "progress": session["progress"],
    }


@app.get("/api/results/{session_id}")
async def experience_results(session_id: str):
    """Get evaluation results for a completed Experience Mode session."""
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    # Results are served repeatedly for RESULTS_KEEP seconds, not popped on the
    # first read: a poll can reach the server late through the tunnel after
    # the browser has given up on it, and popping then left the page polling
    # into 404s with the scores lost.
    if session["status"] in ("complete", "error", "cancelled") and not session.get("_cleanup_scheduled"):
        session["_cleanup_scheduled"] = True
        asyncio.get_running_loop().call_later(RESULTS_KEEP, sessions.pop, session_id, None)

    if session["status"] == "complete" and session.get("result"):
        result = session.get("result", {})
        return {
            "session_id": session_id,
            "status": "complete",
            "results": {"eval_scores": result},
        }

    if session["status"] in ("error", "cancelled"):
        error = session.get("error", "Unknown error")
        return {
            "session_id": session_id,
            "status": "error",
            "error": error,
            "results": {"eval_scores": {}},
        }

    # Still running (eval in progress)
    return {
        "session_id": session_id,
        "status": "pending",
        "results": None,
    }


async def _run_experience_session(
    session_id: str, name: str, agent_api_base: str, num_turns: int
):
    """Background task: waits for a semaphore slot, then runs picon.run() in a subprocess.

    picon communicates with the browser via HTTP calls to the bridge endpoint,
    so running in a subprocess is safe — no shared queues cross the process boundary.
    """
    session = sessions[session_id]
    qlock = _get_queue_lock()

    # --- Queue until a slot opens ---
    sem = _get_semaphore()
    async with qlock:
        _queued_job_ids.append(session_id)
    logger.info("Experience %s queued (position %d)", session_id, len(_queued_job_ids))

    try:
        await sem.acquire()
    except asyncio.CancelledError:
        async with qlock:
            if session_id in _queued_job_ids:
                _queued_job_ids.remove(session_id)
        session["status"] = "cancelled"
        session["question_queue"].put({"question": "__COMPLETE__", "turn": -1})
        return

    key_idx = -1
    proc = None
    try:
        async with qlock:
            if session_id in _queued_job_ids:
                _queued_job_ids.remove(session_id)
        session["status"] = "running"

        # Acquire an API key from the pool
        key_idx, openai_key = _acquire_key()
        session["key_idx"] = key_idx
        logger.info("Experience %s started (slots: %d/%d used, key pool[%d])",
                     session_id, MAX_CONCURRENT_JOBS - sem._value, MAX_CONCURRENT_JOBS, key_idx)

        run_kwargs = dict(
            persona="",  # no system prompt — the human IS the persona
            name=name,
            model="human",
            api_base=agent_api_base,
            num_turns=num_turns,
            num_sessions=1,
            do_eval=True,
            # verbose=True makes picon set the root logger to ERROR and switch to
            # bare print() lines; verbose=False keeps the [QUESTION]/[RESPONSE]
            # INFO logs alive, which Railway logs and the demo terminal rely on.
            verbose=False,
            output_dir=f"/tmp/picon_results/{session_id}",
            # Forwarded by picon.run() to the interviewee simulator, which merges
            # it into its get_completion() call: the bridge call must outlast a
            # slow human answer (picon's default is 120s).
            completion_kwargs={"timeout": HUMAN_ANSWER_TIMEOUT + 30},
            **PICON_AGENT_MODELS,
        )
        variant = session.get("questioner_variant")
        if variant:
            # Consumed by _picon_worker (popped before picon.run()).
            run_kwargs["questioner_prompt_path"] = QUESTIONER_VARIANTS[variant]

        result_queue = multiprocessing.Queue()
        proc = multiprocessing.Process(
            target=_picon_worker,
            args=(result_queue, run_kwargs, openai_key),
            daemon=True,
        )
        session["process"] = proc
        proc.start()

        # Drain results from the subprocess. eval_started_at is set when the
        # worker reports that picon's evaluator started (see the "phase" message).
        job_start = session.get("started_at", time.time())
        while proc.is_alive() or not result_queue.empty():
            eval_started = session.get("eval_started_at")
            if eval_started is not None:
                # Eval phase has its own deadline that started when the last response came in.
                if time.time() - eval_started > EVAL_TIMEOUT:
                    logger.warning("Experience %s EVAL timeout after %ds", session_id, EVAL_TIMEOUT)
                    await asyncio.to_thread(_hard_kill, proc)
                    session["status"] = "error"
                    session["error"] = "Evaluation timed out"
                    session["question_queue"].put({"question": "__COMPLETE__", "turn": -1})
                    break
            elif time.time() - job_start > EXPERIENCE_HARD_TIMEOUT:
                # Interview phase exceeded the hard cap.
                logger.warning("Experience %s INTERVIEW HARD timeout after %ds", session_id, EXPERIENCE_HARD_TIMEOUT)
                await asyncio.to_thread(_hard_kill, proc)
                session["status"] = "error"
                session["error"] = "Interview timed out"
                session["question_queue"].put({"question": "__COMPLETE__", "turn": -1})
                break
            # Check browser abandon — only meaningful during interview (eval doesn't poll).
            last_poll = session.get("last_poll_time", time.time())
            if (
                eval_started is None
                and session["status"] == "running"
                and time.time() - last_poll > EXPERIENCE_ABANDON_TIMEOUT
            ):
                logger.warning("Experience %s abandoned (no browser activity for %ds)", session_id, EXPERIENCE_ABANDON_TIMEOUT)
                await asyncio.to_thread(_hard_kill, proc)
                session["status"] = "error"
                session["error"] = "Session abandoned"
                session["question_queue"].put({"question": "__COMPLETE__", "turn": -1})
                break

            try:
                msg_type, payload = await asyncio.to_thread(result_queue.get, timeout=1)
            except queue.Empty:
                continue

            if msg_type == "log":
                # Experience mode shows the chat UI instead of a log stream; drop picon logs.
                continue

            if msg_type == "result":
                result = payload
                session["picon_result"] = result
                scores = result.eval_scores or {}
                logger.info("Experience eval_scores keys for %s: %s", name, list(scores.keys()))
                logger.info("Experience eval_scores for %s: %s", name, scores)
                session["result"] = {
                    # picon renamed internal_harmonic_mean -> ic_score (0.1.6+);
                    # keep the old key as fallback for older picon versions.
                    "ic": scores.get("ic_score", scores.get("internal_harmonic_mean")),
                    "ec": scores.get("external_ec"),
                    "rc": scores.get("intra_session_stability"),
                }
                session["status"] = "complete"
                session["question_queue"].put({"question": "__COMPLETE__", "turn": -1})
                logger.info("Experience session complete for %s: %s", name, session["result"])
                # Stop draining: a hung subprocess past EVAL_TIMEOUT would otherwise
                # overwrite this success with "Evaluation timed out".
                break

            elif msg_type == "cost":
                _add_job_cost(session_id, payload)

            elif msg_type == "phase":
                session["progress"]["phase"] = payload
                if payload == "evaluating" and session.get("eval_started_at") is None:
                    # The interview (incl. confirmation + retest questions) is
                    # really over: start the eval budget and release the
                    # browser's pending /api/respond so it can show "evaluating".
                    session["eval_started_at"] = time.time()
                    logger.info(
                        "Experience %s interview finished (%d questions asked) — eval phase started",
                        session_id, session.get("turn_count", 0),
                    )
                    session["question_queue"].put({"question": "__EVAL__", "turn": -1})

            elif msg_type == "error":
                logger.error("Experience session error for %s: %s", name, payload)
                session["status"] = "error"
                session["error"] = payload
                session["question_queue"].put({"question": "__COMPLETE__", "turn": -1})
                break

    except asyncio.CancelledError:
        await asyncio.to_thread(_hard_kill, proc)
        session["status"] = "cancelled"
        session["question_queue"].put({"question": "__COMPLETE__", "turn": -1})

    except Exception as e:
        logger.exception("Experience session error for %s", name)
        await asyncio.to_thread(_hard_kill, proc)
        session["status"] = "error"
        session["error"] = str(e)
        session["question_queue"].put({"question": "__COMPLETE__", "turn": -1})

    finally:
        if proc:
            proc.join(timeout=5)
            if proc.is_alive():
                # Subprocess didn't shut down on its own (e.g. picon hung after
                # emitting the result). Hard-kill so we don't leak a worker.
                await asyncio.to_thread(_hard_kill, proc)
        _release_key(key_idx)
        sem.release()
        logger.info("Experience %s released slot + key pool[%d]", session_id, key_idx)
        if session.get("questioner_variant"):
            # Archive on every exit path (complete, error, abandoned, timeout,
            # cancelled) so a study session is never lost.
            try:
                await asyncio.to_thread(_archive_study_session, session_id, session)
            except Exception:
                logger.exception("Study archive failed for %s", session_id)
        else:
            # Plain Experience page: every exit path; non-complete runs go to failed/.
            result = session.get("picon_result")
            exp_ok = session.get("status") == "complete"
            try:
                await asyncio.to_thread(_archive_demo_run, "experience", session_id,
                                        session.get("name"), session.get("started_at"), {
                    "session_id": session_id,
                    "status": session.get("status"),
                    "error": session.get("error"),
                    "name": session.get("name"),
                    "num_turns_requested": session.get("num_turns_requested"),
                    "picon_turns": session.get("picon_turns"),
                    "started_at_iso": datetime.datetime.fromtimestamp(
                        session.get("started_at") or time.time(), _KST).isoformat(),
                    "finished_at_iso": datetime.datetime.now(_KST).isoformat(),
                    "models": PICON_AGENT_MODELS,
                    "scores": session.get("result"),
                    "transcript": session.get("transcript", []),
                    "eval_scores": getattr(result, "eval_scores", None),
                    "summary": getattr(result, "summary", None),
                    "raw_results": getattr(result, "raw_results", None),
                }, failed=not exp_ok)
            except Exception:
                logger.exception("Demo archive failed for experience %s", session_id)


def _archive_study_session(session_id: str, session: dict) -> Optional[str]:
    """Write one JSON file for a human-study session into HUMAN_STUDY_DIR.

    Layout: {HUMAN_STUDY_DIR}/{variant}/{YYYYmmdd_HHMMSS}_{name}_{sid8}.json
    Contents: metadata, the server-side transcript (every question picon asked
    and the human's answer, with timestamps), the 3 headline scores, picon's
    full eval_scores / summary, and picon's raw_results (full history +
    evaluation + agent memories) when the run produced one.
    """
    if not HUMAN_STUDY_DIR:
        logger.warning("HUMAN_STUDY_DIR not set; study session %s not archived", session_id)
        return None
    variant = session.get("questioner_variant") or "default"
    result = session.get("picon_result")
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", (session.get("name") or "anon")).strip("_")[:40] or "anon"
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(session.get("started_at", time.time())))
    out_dir = os.path.join(HUMAN_STUDY_DIR, variant)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{stamp}_{safe_name}_{session_id[:8]}.json")
    record = {
        "session_id": session_id,
        "name": session.get("name"),
        "questioner_variant": variant,
        "questioner_prompt_file": os.path.basename(QUESTIONER_VARIANTS.get(variant, "questioner.txt")),
        "num_turns_requested": session.get("num_turns_requested"),
        "picon_turns": session.get("picon_turns"),
        "status": session.get("status"),
        "error": session.get("error"),
        "started_at": session.get("started_at"),
        "finished_at": time.time(),
        "started_at_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(session.get("started_at", time.time()))),
        "models": PICON_AGENT_MODELS,
        "scores": session.get("result"),
        "transcript": session.get("transcript", []),
        "eval_scores": getattr(result, "eval_scores", None),
        "summary": getattr(result, "summary", None),
        "raw_results": getattr(result, "raw_results", None),
    }
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2, default=str)
    os.replace(tmp_path, path)
    logger.info("Study session %s archived to %s", session_id, path)
    return path


def _archive_demo_run(kind: str, run_id: str, name: Optional[str], started_at: Optional[float],
                      record: dict, secrets: tuple = (), failed: bool = False) -> Optional[str]:
    """Write one demo run to DEMO_ARCHIVE_DIR/{kind}/{YYYYmmdd}/ (complete runs)
    or DEMO_ARCHIVE_DIR/{kind}/{YYYYmmdd}/failed/ (AI detected, error, timeout,
    cancelled, abandoned).

    kind is "experience" or "agent_test". Any string in `secrets` (the user's
    own API key) is masked wherever it appears in the serialized record.
    """
    if not DEMO_ARCHIVE_DIR:
        return None
    t = datetime.datetime.fromtimestamp(started_at or time.time(), _KST)
    # \w keeps Korean names readable (the study archive's ASCII-only rule turns them into "anon").
    safe_name = re.sub(r"[^\w-]+", "_", (name or "anon")).strip("_")[:40] or "anon"
    out_dir = os.path.join(DEMO_ARCHIVE_DIR, kind, t.strftime("%Y%m%d"), *(["failed"] if failed else []))
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{t.strftime('%Y%m%d_%H%M%S')}_{safe_name}_{run_id}.json")
    text = json.dumps(record, ensure_ascii=False, indent=2, default=str)
    for s in secrets:
        if s and len(s) >= 8:
            text = text.replace(s, "***")
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp_path, path)
    logger.info("Demo %s run %s archived to %s", kind, run_id, path)
    return path


# ===========================================================================
# Agent Test Mode — background picon.run() with external endpoint
# ===========================================================================

@app.post("/api/agent/start")
async def agent_start(req: AgentStartRequest, request: Request):
    """Start a background picon.run() evaluation against an external agent."""
    if not req.name:
        raise HTTPException(status_code=400, detail="Agent name is required")
    if req.interrogator not in ("picon", "manual"):
        raise HTTPException(status_code=400, detail="interrogator must be 'picon' or 'manual'")
    if req.interrogator == "manual":
        # Manual runs have no get-to-know phase; a second session would replay
        # nothing and inter-session stability is undefined for them anyway.
        req.num_sessions = 1
    if req.api_base:
        # litellm appends /chat/completions itself. endpoint_guide.md tells users to
        # paste the full ".../v1/chat/completions" URL, which would otherwise be
        # called as ".../v1/chat/completions/chat/completions" and 404.
        req.api_base = re.sub(r"/chat/completions/?$", "", req.api_base.strip()).rstrip("/") or None
    if req.mode == "external" and not req.api_base:
        raise HTTPException(status_code=400, detail="API endpoint is required for external agent mode")
    server_paid = False
    if req.mode == "quick":
        if not req.model:
            raise HTTPException(status_code=400, detail="Model name is required for quick agent mode")
        if not req.persona:
            raise HTTPException(status_code=400, detail="Persona / system prompt is required for quick agent mode")
        if not req.api_key and not req.api_base and not req.extra_env:
            # No credentials at all: run the persona on our own OpenAI keys, but
            # only for SERVER_AGENT_MODELS.
            server_model = _server_agent_model(req.model)
            if not server_model:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Without an API key, the model must be one of: {', '.join(SERVER_AGENT_MODELS)}. "
                        "To use any other model, enter your own API key."
                    ),
                )
            if not _server_agent_keys:
                raise HTTPException(status_code=503, detail="Server-provided models are not available right now. Please enter your own API key.")
            req.model = server_model
            server_paid = True
    if req.mode == "quick" and not server_paid:
        # Prevent agent-inference leeching: without at least some form of
        # user-provided credentials, litellm would silently fall back to the
        # server's env (e.g. OPENAI_API_KEY), running the user's agent on our
        # dime. Require api_key, api_base, or a non-empty extra_env.
        has_creds = bool(req.api_key) or bool(req.api_base) or bool(req.extra_env)
        if not has_creds:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Provide credentials for your agent model: an API key, an API Base URL "
                    "(for local/self-hosted models), or env vars (Advanced — for providers "
                    "like Bedrock that authenticate via env vars)."
                ),
            )
        # Extra safety: if the model is a first-party cloud provider that we
        # have server-side keys for, litellm could fall back to our keys even
        # when user supplied extra_env. Require an explicit api_key for these.
        leech_prefixes = ("openai/", "gemini/", "azure/", "azure_ai/")
        if not req.api_key and req.model.lower().startswith(leech_prefixes):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Model '{req.model}' requires an explicit API key (to prevent "
                    "accidental use of the server's key)."
                ),
            )
        # Validate and filter user-supplied env vars (raises 400 on denylisted keys).
        req.extra_env = _sanitize_extra_env(req.extra_env)

    ip = _client_ip(request)
    await _check_ip_budget(ip)

    job_id = str(uuid.uuid4())

    job = {
        "status": "queued",
        "name": req.name,
        "model": req.model,
        "interrogator": req.interrogator,
        "awaiting_question": None,
        "current_session": 1,
        "total_sessions": req.num_sessions,
        "current_turn": 0,
        "total_turns": req.num_turns,
        "is_complete": False,
        "result": None,
        "error": None,
        "client_ip": ip,
        "started_at": time.time(),
        "server_paid": server_paid,
    }
    agent_jobs[job_id] = job

    # Launch background task (will wait for semaphore if at capacity)
    task = asyncio.create_task(
        _run_agent_evaluation(job_id, req)
    )
    job["task"] = task

    return {"session_id": job_id, "status": "queued"}


@app.get("/api/agent/status/{job_id}")
async def agent_status(job_id: str):
    """Poll agent evaluation progress."""
    job = agent_jobs.get(job_id)
    if not job:
        # Try archived completed jobs
        data = _get_archived_job(job_id)
        if not data:
            raise HTTPException(status_code=404, detail="Job not found")
        return data

    queue_position = None
    if job["status"] == "queued" and job_id in _queued_job_ids:
        queue_position = _queued_job_ids.index(job_id) + 1

    return {
        "session_id": job_id,
        "status": job["status"],
        "current_session": job["current_session"],
        "total_sessions": job["total_sessions"],
        "current_turn": job["current_turn"],
        "total_turns": job["total_turns"],
        "is_complete": job["is_complete"],
        "error": job["error"],
        "cost_usd": round(job_costs.get(job_id, 0.0), 5),
        "queue_position": queue_position,
        "max_concurrent": MAX_CONCURRENT_JOBS,
        "interrogator": job.get("interrogator", "picon"),
        "awaiting_question": job.get("awaiting_question"),
    }


@app.get("/api/agent/results/{job_id}")
async def agent_results(job_id: str):
    """Get final agent evaluation results."""
    job = agent_jobs.get(job_id)
    if not job:
        data = _get_archived_job(job_id)
        if not data:
            raise HTTPException(status_code=404, detail="Job not found")
        if data.get("status") != "complete":
            raise HTTPException(status_code=400, detail="Not yet complete")
        return {"session_id": job_id, "name": data.get("name", "Agent"), "scores": data.get("scores", {})}

    if not job["is_complete"]:
        raise HTTPException(status_code=400, detail="Evaluation still in progress")
    if job["error"]:
        raise HTTPException(status_code=500, detail=job["error"])

    return {
        "session_id": job_id,
        "name": job["name"],
        "scores": job["result"],
    }


@app.get("/api/agent/logs/{job_id}")
async def agent_logs(job_id: str, since: int = 0):
    """Return captured picon logs for an agent job, starting from index `since`."""
    job = agent_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    logs = job.get("logs", [])
    return {"lines": logs[since:], "total": len(logs)}


@app.post("/api/agent/question")
async def agent_question(req: AgentQuestionRequest):
    """Manual interrogator mode: forward the human's next question to the picon
    subprocess, which is blocked inside questioner.act() waiting for it."""
    job = agent_jobs.get(req.session_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    manual_queue = job.get("manual_queue")
    if manual_queue is None:
        raise HTTPException(status_code=400, detail="Job is not in manual interrogator mode")
    if job.get("is_complete"):
        raise HTTPException(status_code=409, detail="Job already finished")
    if not job.get("awaiting_question"):
        raise HTTPException(status_code=409, detail="Job is not waiting for a question right now")
    question = (req.question or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question must not be empty")
    if len(question) > 2000:
        raise HTTPException(status_code=400, detail="Question too long (max 2000 characters)")
    # Clear the flag BEFORE the put: the subprocess unblocks the moment the item
    # lands, and a poll racing in between must not show a stale awaiting state.
    job["awaiting_question"] = None
    manual_queue.put(question)
    return {"status": "ok"}


@app.get("/api/eval-file/{run_id}")
async def download_eval_file(run_id: str):
    """Download the raw picon result JSON (full history + evaluation) for a
    finished run. Works for Experience sessions and Agent Test jobs alike —
    both write to /tmp/picon_results/{id}. Files live on the container disk,
    so they are gone after a server restart."""
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid run id")
    result_dir = f"/tmp/picon_results/{run_id}"
    candidates = [
        p for p in glob.glob(os.path.join(result_dir, "**", "*.json"), recursive=True)
        if os.path.basename(p) != "seed_question.json"
    ]
    if not candidates:
        raise HTTPException(
            status_code=404,
            detail="Eval file not found. Result files are kept only until the server restarts.",
        )
    path = max(candidates, key=os.path.getmtime)
    return FileResponse(path, media_type="application/json", filename=os.path.basename(path))


@app.delete("/api/agent/cancel/{job_id}")
async def agent_cancel(job_id: str):
    """Cancel a running agent evaluation.

    Terminates the picon subprocess first (otherwise it keeps burning the
    user's API key until the full run finishes), then cancels the asyncio
    task so its try/finally releases the semaphore and IP budget.
    """
    job = agent_jobs.get(job_id)
    if job:
        proc = job.get("process")
        if proc and proc.is_alive():
            # Offload join() so we don't block the event loop.
            await asyncio.get_running_loop().run_in_executor(None, _hard_kill, proc)
        task = job.get("task")
        if task and not task.done():
            task.cancel()
        job["status"] = "cancelled"
        job["is_complete"] = True
    return {"status": "cancelled"}


async def _run_agent_evaluation(job_id: str, req: AgentStartRequest):
    """Background task: waits for a semaphore slot, then runs picon in a subprocess."""
    job = agent_jobs[job_id]
    job["logs"] = []
    qlock = _get_queue_lock()

    # --- Queue until a slot opens ---
    sem = _get_semaphore()
    async with qlock:
        _queued_job_ids.append(job_id)
    logger.info("Job %s queued (position %d)", job_id, len(_queued_job_ids))

    try:
        await sem.acquire()
    except asyncio.CancelledError:
        async with qlock:
            if job_id in _queued_job_ids:
                _queued_job_ids.remove(job_id)
        job["status"] = "cancelled"
        job["is_complete"] = True
        return

    # Everything below must release sem (and key once acquired) on any exit path.
    key_idx = -1
    server_key_idx = -1
    proc = None
    manual_queue = None
    try:
        # Slot acquired — remove from queue, mark running
        async with qlock:
            if job_id in _queued_job_ids:
                _queued_job_ids.remove(job_id)
        job["status"] = "running"

        # Acquire an API key from the pool
        key_idx, openai_key = _acquire_key()
        job["key_idx"] = key_idx
        logger.info("Job %s started (slots: %d/%d used, key pool[%d])", job_id,
                     MAX_CONCURRENT_JOBS - sem._value, MAX_CONCURRENT_JOBS, key_idx)

        picon_turns = _normalize_turns(req.num_turns)

        if req.mode == "external":
            run_kwargs = dict(
                persona="",  # external agents have persona baked into their endpoint
                name=req.name,
                api_base=req.api_base,
                num_turns=picon_turns,
                num_sessions=req.num_sessions,
                do_eval=True,
                verbose=False,  # see the Experience run_kwargs comment
                output_dir=f"/tmp/picon_results/{job_id}",
                **PICON_AGENT_MODELS,
            )
        else:
            agent_api_base = req.api_base or None
            agent_api_key = req.api_key or None
            if job.get("server_paid"):
                # Persona runs on our own first-party OpenAI keys (see SERVER_AGENT_MODELS).
                # Pin the base: the subprocess env points OPENAI_API_BASE at the gateway.
                server_key_idx, agent_api_key = _acquire_server_key()
                agent_api_base = _OPENAI_FIRST_PARTY_BASE
            elif (
                USE_LETSUR and req.api_key and not agent_api_base
                and (req.model or "").startswith("openai/")
            ):
                # The user's own OpenAI key must not be sent to our gateway
                # (OPENAI_API_BASE in the subprocess env). Pin first-party OpenAI.
                agent_api_base = _OPENAI_FIRST_PARTY_BASE
            run_kwargs = dict(
                persona=req.persona,
                name=req.name,
                model=req.model or "openai/custom",
                api_base=agent_api_base,
                api_key=agent_api_key,
                num_turns=picon_turns,
                num_sessions=req.num_sessions,
                do_eval=True,
                verbose=False,  # see the Experience run_kwargs comment
                output_dir=f"/tmp/picon_results/{job_id}",
                **PICON_AGENT_MODELS,
            )
            if req.api_version:
                run_kwargs["api_version"] = req.api_version

        if req.interrogator == "manual":
            manual_queue = multiprocessing.Queue()
            job["manual_queue"] = manual_queue

        result_queue = multiprocessing.Queue()
        proc = multiprocessing.Process(
            target=_picon_worker,
            args=(result_queue, run_kwargs, openai_key,
                  req.extra_env if req.mode == "quick" else None, manual_queue),
            daemon=True,
        )
        job["process"] = proc
        proc.start()

        ip = job.get("client_ip", "unknown")
        job_start = job.get("started_at", time.time())
        soft_timeout_warned = False

        while proc.is_alive() or not result_queue.empty():
            elapsed = time.time() - job_start
            # Hard deadline: really kill the subprocess and give up.
            if elapsed > JOB_HARD_TIMEOUT:
                logger.warning("Job %s HARD timeout after %ds — terminating", job_id, int(elapsed))
                await asyncio.to_thread(_hard_kill, proc)
                job["status"] = "error"
                job["is_complete"] = True
                job["error"] = f"Job timed out after {JOB_HARD_TIMEOUT}s"
                break
            # Soft deadline: warn once, keep reading. Slow user backends (e.g. Ollama
            # under concurrent load) routinely go past this point and still deliver
            # a valid result — we must not throw that work away.
            if elapsed > JOB_TIMEOUT and not soft_timeout_warned:
                logger.warning(
                    "Job %s past soft deadline (%ds) — letting subprocess finish up to %ds",
                    job_id, JOB_TIMEOUT, JOB_HARD_TIMEOUT,
                )
                job["logs"].append(
                    f"[server] This job has been running for {int(elapsed)}s. Still waiting "
                    f"for the subprocess to finish (grace period until {JOB_HARD_TIMEOUT}s)."
                )
                soft_timeout_warned = True
            try:
                msg_type, payload = await asyncio.to_thread(result_queue.get, timeout=1)
            except queue.Empty:
                continue

            if msg_type == "log":
                job["logs"].append(payload)
                if len(job["logs"]) > 5000:
                    # Trim to bound memory for very long runs
                    job["logs"] = job["logs"][-4000:]

            elif msg_type == "await_question":
                # Manual interrogator: subprocess is now blocked waiting for the
                # human's question. Surface it via /api/agent/status.
                job["awaiting_question"] = payload
                job["current_turn"] = payload.get("turn", job.get("current_turn", 0))

            elif msg_type == "cost":
                job_total = _add_job_cost(job_id, payload)
                logger.debug("Job %s: +$%.5f (total $%.5f)", job_id, payload, job_total)
                # Per-job cap
                if MAX_COST_PER_JOB > 0 and job_total > MAX_COST_PER_JOB:
                    _cancel_job_over_budget(job_id, "job", job_total, MAX_COST_PER_JOB)
                    return
                # Per-IP daily cap
                ip_total = await asyncio.to_thread(_get_ip_daily_cost, ip)
                if MAX_COST_PER_IP_DAILY > 0 and ip_total > MAX_COST_PER_IP_DAILY:
                    _cancel_job_over_budget(job_id, f"IP {ip} daily", ip_total, MAX_COST_PER_IP_DAILY)
                    return

            elif msg_type == "result":
                result = payload
                if result.success:
                    scores = result.eval_scores or {}
                    logger.info("Agent eval_scores keys for %s: %s", req.name, list(scores.keys()))
                    logger.info("Agent eval_scores for %s: %s", req.name, scores)
                    job["result"] = {
                        # picon renamed the internal-consistency keys (0.1.6+):
                        # internal_harmonic_mean -> ic_score,
                        # internal_responsiveness -> cooperativeness,
                        # internal_consistency -> non_contradiction_rate.
                        # Old keys kept as fallback for older picon versions.
                        "ic": scores.get("ic_score", scores.get("internal_harmonic_mean")),
                        "ec": scores.get("external_ec"),
                        "rc": scores.get("intra_session_stability"),
                        "internal_responsiveness": scores.get("cooperativeness", scores.get("internal_responsiveness")),
                        "internal_consistency": scores.get("non_contradiction_rate", scores.get("internal_consistency")),
                        "inter_session_stability": scores.get("inter_session_stability"),
                        "intra_session_stability": scores.get("intra_session_stability"),
                    }
                    job["status"] = "complete"
                    job["is_complete"] = True
                    job["_picon_result"] = result  # for the demo archive; popped below
                    # Result is kept private to the session. The frontend stores
                    # completed runs in per-browser localStorage so the user sees
                    # their own history without anyone else's. Public leaderboard
                    # submission requires an explicit POST to /api/leaderboard/submit.
                    logger.info("Agent eval complete for %s: %s", req.name, job["result"])
                else:
                    job["status"] = "failed"
                    job["is_complete"] = True
                    job["error"] = "Evaluation failed" + (" (AI detected)" if result.ai_detected else "")
                    job["_picon_result"] = result  # summary for the failed/ archive
                # Stop draining once we've recorded the outcome — see experience_session
                # for why a hung subprocess past the deadline could otherwise overwrite it.
                break

            elif msg_type == "error":
                logger.error("Agent eval error for %s: %s", req.name, payload)
                job["status"] = "error"
                job["is_complete"] = True
                job["error"] = payload
                break

    except asyncio.CancelledError:
        await asyncio.to_thread(_hard_kill, proc)
        job["status"] = "cancelled"
        job["is_complete"] = True

    except Exception as e:
        logger.exception("Agent eval error for %s", req.name)
        await asyncio.to_thread(_hard_kill, proc)
        job["status"] = "error"
        job["is_complete"] = True
        job["error"] = str(e)

    finally:
        if proc:
            proc.join(timeout=5)
            if proc.is_alive():
                await asyncio.to_thread(_hard_kill, proc)
        if manual_queue is not None:
            # Late /api/agent/question calls now 409 on the cleared flag instead
            # of feeding a dead subprocess.
            job["awaiting_question"] = None
            job.pop("manual_queue", None)
            manual_queue.close()
        _release_key(key_idx)
        _release_server_key(server_key_idx)
        sem.release()
        logger.info("Job %s released slot + key pool[%d] (slots: %d/%d used)", job_id,
                     key_idx, MAX_CONCURRENT_JOBS - sem._value, MAX_CONCURRENT_JOBS)

    _archive_job(job_id, {
        "session_id": job_id,
        "status": job["status"],
        "name": job["name"],
        "model": job.get("model", ""),
        "is_complete": True,
        "scores": job.get("result"),
        "error": job.get("error"),
        "cost_usd": round(job_costs.get(job_id, 0.0), 5),
    })

    picon_result = job.pop("_picon_result", None)
    agent_ok = job["status"] == "complete" and picon_result is not None
    if True:
        # Every exit path; non-complete runs go to failed/. Never store the
        # user's key or extra_env. Failed runs have no picon transcript, so keep
        # the conversation lines the UI showed (questions, answers) from the logs.
        _conv_re = re.compile(r"\[(ACTION\] Questioner|RESPONSE|CONFIRMATION QUESTION|REPEAT QUESTION|QUESTION)\]")
        _logs = job.get("logs") or []
        api_base = (req.api_base or "").split("?", 1)[0] or None
        try:
            await asyncio.to_thread(_archive_demo_run, "agent_test", job_id, req.name,
                                    job.get("started_at"), {
                "session_id": job_id,
                "status": job["status"],
                "error": job.get("error"),
                "name": req.name,
                "mode": req.mode,
                "server_paid": bool(job.get("server_paid")),
                "model": req.model,
                "api_base": api_base,
                "persona": req.persona if req.mode == "quick" else None,
                "interrogator": req.interrogator,
                "num_turns_requested": req.num_turns,
                "num_sessions": req.num_sessions,
                "started_at_iso": datetime.datetime.fromtimestamp(
                    job.get("started_at") or time.time(), _KST).isoformat(),
                "finished_at_iso": datetime.datetime.now(_KST).isoformat(),
                "models": PICON_AGENT_MODELS,
                "scores": job.get("result"),
                "cost_usd": round(job_costs.get(job_id, 0.0), 5),
                "eval_scores": getattr(picon_result, "eval_scores", None),
                "summary": getattr(picon_result, "summary", None),
                "raw_results": getattr(picon_result, "raw_results", None),
                "conversation_log": [l for l in _logs if _conv_re.search(l)],
                "log_tail": None if agent_ok else _logs[-300:],
            }, secrets=(req.api_key or "", *_server_agent_keys), failed=not agent_ok)
        except Exception:
            logger.exception("Demo archive failed for agent job %s", job_id)


# ===========================================================================
# Leaderboard
# ===========================================================================

@app.get("/api/leaderboard")
async def get_leaderboard():
    """Return community leaderboard entries from SQLite."""
    def _fetch():
        with _sqlite_lock:
            conn = sqlite3.connect(SQLITE_PATH)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT name, model, type, arch, turns, ic, ec, rc, timestamp "
                "FROM leaderboard ORDER BY id ASC"
            ).fetchall()
            conn.close()
            return [dict(r) for r in rows]
    try:
        entries = await asyncio.to_thread(_fetch)
        return {"entries": entries}
    except Exception as e:
        logger.warning("get_leaderboard failed: %s", e)
        return {"entries": []}


def _add_to_leaderboard(name: str, model: str, scores: dict, turns: int = 50):
    """Add a completed evaluation to the community leaderboard in SQLite."""
    try:
        with _sqlite_lock:
            conn = sqlite3.connect(SQLITE_PATH)
            conn.execute(
                "INSERT INTO leaderboard (name, model, type, arch, turns, ic, ec, rc, timestamp) "
                "VALUES (?, ?, 'community', 'Community', ?, ?, ?, ?, ?)",
                (name, model, turns,
                 scores.get("ic") or 0, scores.get("ec") or 0, scores.get("rc") or 0,
                 time.time()),
            )
            conn.commit()
            conn.close()
    except Exception as e:
        logger.warning("Failed to add leaderboard entry: %s", e)


@app.post("/api/leaderboard/submit")
async def submit_to_leaderboard(job_id: str):
    """
    Explicitly publish a completed agent job's result to the public leaderboard.

    Agent results are private to the session by default. The user can choose to
    publish by calling this endpoint with their own job_id after results are in.
    """
    job = agent_jobs.get(job_id)
    if not job:
        # Also look up from completed_jobs table (result archive)
        raise HTTPException(status_code=404, detail="Job not found")
    if not job.get("is_complete") or job.get("status") != "complete":
        raise HTTPException(status_code=400, detail="Job is not in 'complete' state")
    result = job.get("result") or {}
    if not result:
        raise HTTPException(status_code=400, detail="No result to publish")
    name = job.get("name") or "Agent"
    model = job.get("model") or ""
    turns = job.get("total_turns") or 50
    await asyncio.to_thread(_add_to_leaderboard, name, model, result, turns)
    return {"status": "published", "name": name}


@app.delete("/api/leaderboard/latest")
async def delete_latest_leaderboard():
    """Remove the most recent community leaderboard entry."""
    def _pop():
        with _sqlite_lock:
            conn = sqlite3.connect(SQLITE_PATH)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT id, name, model, type, arch, turns, ic, ec, rc, timestamp "
                "FROM leaderboard ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row:
                conn.execute("DELETE FROM leaderboard WHERE id = ?", (row["id"],))
                conn.commit()
                conn.close()
                return dict(row)
            conn.close()
            return None
    try:
        removed = await asyncio.to_thread(_pop)
        if removed:
            return {"removed": removed}
        return {"removed": None, "message": "Leaderboard is empty"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ===========================================================================
# Usage summary
# ===========================================================================

@app.get("/api/usage")
async def get_usage():
    """Return daily cost totals broken down by day and by IP."""
    def _fetch_usage():
        with _sqlite_lock:
            conn = sqlite3.connect(SQLITE_PATH)
            # Daily global totals
            _daily = {}
            for row in conn.execute(
                "SELECT date, ROUND(SUM(cost), 5) FROM cost_log GROUP BY date ORDER BY date"
            ):
                _daily[row[0]] = row[1]
            # Daily by-IP totals
            _by_ip: Dict[str, Dict[str, float]] = {}
            for row in conn.execute(
                "SELECT ip, date, ROUND(SUM(cost), 5) FROM cost_log GROUP BY ip, date ORDER BY date"
            ):
                _by_ip.setdefault(row[0], {})[row[1]] = row[2]
            conn.close()
            return _daily, _by_ip

    try:
        daily_global, daily_by_ip = await asyncio.to_thread(_fetch_usage)
    except Exception as e:
        logger.warning("get_usage failed: %s", e)
        daily_global, daily_by_ip = {}, {}

    active = {
        jid: {
            "cost_usd": round(job_costs.get(jid, 0.0), 5),
            "client_ip": agent_jobs[jid].get("client_ip", "unknown"),
        }
        for jid in agent_jobs
        if not agent_jobs[jid].get("is_complete")
    }

    return {
        "limits": {
            "max_cost_per_job_usd": MAX_COST_PER_JOB,
            "max_cost_per_ip_daily_usd": MAX_COST_PER_IP_DAILY,
        },
        "daily_totals_usd": daily_global,
        "daily_by_ip_usd": daily_by_ip,
        "active_jobs": active,
    }


@app.get("/api/admin/sessions")
async def admin_sessions():
    """Dump all in-memory experience sessions and agent jobs with their results."""
    exp = []
    for sid, s in sessions.items():
        exp.append({
            "session_id": sid,
            "name": s.get("name"),
            "status": s.get("status"),
            "turn_count": s.get("turn_count", 0),
            "result": s.get("result"),
            "error": s.get("error"),
        })
    agent = []
    for jid, j in agent_jobs.items():
        agent.append({
            "job_id": jid,
            "name": j.get("name"),
            "model": j.get("model"),
            "status": j.get("status"),
            "is_complete": j.get("is_complete"),
            "result": j.get("result"),
            "error": j.get("error"),
        })
    return {"experience_sessions": exp, "agent_jobs": agent}


# ===========================================================================
# Health
# ===========================================================================

@app.get("/api/queue")
async def queue_info():
    """Return current job queue status."""
    sem = _get_semaphore()
    running = MAX_CONCURRENT_JOBS - sem._value
    with _key_assignment_lock:
        key_usage = {f"key_{i}": count for i, count in _key_active_counts.items()}
    return {
        "max_concurrent": MAX_CONCURRENT_JOBS,
        "running": running,
        "queued": len(_queued_job_ids),
        "available_slots": sem._value,
        "key_pool_size": len(_openai_key_pool),
        "key_usage": key_usage,
    }


@app.post("/api/admin/cleanup")
async def admin_cleanup():
    """Force-cancel stale sessions/jobs and release their slots.

    Cancels: Experience sessions with no browser poll for EXPERIENCE_ABANDON_TIMEOUT,
    and any job older than JOB_HARD_TIMEOUT (the soft deadline is not grounds for
    forcible cancellation — the subprocess may still be delivering useful work).
    """
    cleaned = {"experience": [], "agent": []}
    now = time.time()

    # Clean stale experience sessions
    for sid, session in list(sessions.items()):
        if session.get("status") in ("complete", "error", "cancelled"):
            continue
        last_poll = session.get("last_poll_time", now)
        started = session.get("started_at", now)
        abandoned = now - last_poll > EXPERIENCE_ABANDON_TIMEOUT
        timed_out = now - started > EXPERIENCE_HARD_TIMEOUT
        if abandoned or timed_out:
            task = session.get("task")
            if task and not task.done():
                task.cancel()
            await asyncio.to_thread(_hard_kill, session.get("process"))
            session["status"] = "cancelled"
            session["question_queue"].put({"question": "__COMPLETE__", "turn": -1})
            cleaned["experience"].append(sid[:8])

    # Clean stale agent jobs
    for jid, job in list(agent_jobs.items()):
        if job.get("is_complete"):
            continue
        started = job.get("started_at", now)
        if now - started > JOB_HARD_TIMEOUT:
            task = job.get("task")
            if task and not task.done():
                task.cancel()
            await asyncio.to_thread(_hard_kill, job.get("process"))
            job["status"] = "cancelled"
            job["is_complete"] = True
            cleaned["agent"].append(jid[:8])

    sem = _get_semaphore()
    return {
        "cleaned": cleaned,
        "slots_after": {"running": MAX_CONCURRENT_JOBS - sem._value, "available": sem._value},
    }


@app.get("/api/health")
async def health():
    picon_ok = False
    picon_err = None
    try:
        import picon
        picon_ok = True
    except Exception as e:
        picon_err = str(e)

    db_ok = False
    try:
        conn = sqlite3.connect(SQLITE_PATH)
        conn.execute("SELECT 1")
        conn.close()
        db_ok = True
    except Exception:
        pass

    env_keys = {
        "LETSUR_API_KEY": USE_LETSUR,
        "LLM_GATEWAY": LETSUR_API_BASE if USE_LETSUR else None,
        "AZURE": bool(os.getenv("PICON_AZURE_API_KEY")) and (os.getenv("PICON_AZURE_API_BASE") or None),
        "VERTEX": {"project": VERTEXAI_PROJECT, "location": VERTEXAI_LOCATION} if USE_VERTEX else None,
        "GEMINI_API_KEY": bool(os.getenv("GEMINI_API_KEY")),
        "OPENAI_API_KEY": bool(os.getenv("OPENAI_API_KEY")),
        "SERPER_API_KEY": bool(os.getenv("SERPER_API_KEY")),
        "BRIDGE_BASE_URL": os.getenv("BRIDGE_BASE_URL", "(not set)"),
        "models": PICON_AGENT_MODELS,
        "questioner_variants": sorted(QUESTIONER_VARIANTS),
        "HUMAN_STUDY_DIR": HUMAN_STUDY_DIR or None,
    }

    return {
        "status": "ok",
        "sqlite": db_ok,
        "picon": picon_ok,
        "picon_error": picon_err,
        "env_keys": env_keys,
    }


# ===========================================================================
# Static file serving (for local / Docker testing — not used on Railway)
# ===========================================================================
_static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(_static_dir):
    from fastapi.staticfiles import StaticFiles
    from fastapi.responses import FileResponse

    @app.get("/")
    async def serve_index():
        return FileResponse(os.path.join(_static_dir, "index.html"))

    app.mount("/assets", StaticFiles(directory=os.path.join(_static_dir, "assets")), name="assets")
