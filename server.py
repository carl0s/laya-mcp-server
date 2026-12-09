"""Laya MCP: an MCP server (plus a small REST API) for Laya typed-decision models.

Laya answers typed questions (choice, score, noul) about a state (text, email,
ticket, JSON) in a single forward pass, with probabilities and confidence.
This server exposes it to MCP clients such as Claude, and to plain HTTP clients
such as n8n.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import secrets
import shutil
import threading
import uuid
from collections import Counter
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

import uvicorn
from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse

__version__ = "0.3.0"
LAYA_VERSION = package_version("laya")

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("laya-mcp")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _env_list(name: str, default: str = "") -> list[str]:
    return [v.strip() for v in os.getenv(name, default).split(",") if v.strip()]


def _require(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))
AUTH_MODE = os.getenv("AUTH_MODE", "bearer").strip().lower()  # none | bearer | github | dual
DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
CHECKPOINTS = _env_list("LAYA_CHECKPOINTS", "multilingual")
LOW_CONFIDENCE = float(os.getenv("LOW_CONFIDENCE", "0.7"))
LOW_CONFIDENCE_FIELD = os.getenv("LOW_CONFIDENCE_FIELD", "answer_confidence")
MAX_ITEMS = int(os.getenv("MAX_ITEMS", "50"))
API_TOKENS = _env_list("API_TOKENS")
CALIBRATION_PATH = os.getenv("CALIBRATION_PATH", "").strip()
DESIGN_SYSTEM_MODEL_PATH = os.getenv("DESIGN_SYSTEM_MODEL_PATH", "").strip()
DESIGN_SYSTEM_MAX_ITEMS = int(os.getenv("DESIGN_SYSTEM_MAX_ITEMS", "100"))
DESIGN_SYSTEM_TRAINING_MAX_ROWS = int(os.getenv("DESIGN_SYSTEM_TRAINING_MAX_ROWS", "5000"))
DESIGN_SYSTEM_TRAINING_MAX_BYTES = int(os.getenv("DESIGN_SYSTEM_TRAINING_MAX_BYTES", str(25 * 1024 * 1024)))
DESIGN_SYSTEM_TRAINING_DIR = DATA_DIR / "design-system-training"
DESIGN_SYSTEM_FAMILIES = {
    "color", "fontFamily", "radius", "letterSpacing",
    "fontSize", "lineHeight", "spacing", "borderWidth", "shadow",
    "opacity", "duration", "easing", "zIndex",
    "documentationRule", "component", "componentVariant", "defaultTheme",
}

if AUTH_MODE not in {"none", "bearer", "github", "dual"}:
    raise SystemExit(f"AUTH_MODE must be none, bearer, github or dual, got '{AUTH_MODE}'")
if AUTH_MODE in {"bearer", "dual"} and not API_TOKENS:
    raise SystemExit(f"AUTH_MODE={AUTH_MODE} needs at least one token in API_TOKENS")
if AUTH_MODE == "bearer" and any(os.getenv(name, "").strip() for name in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET")):
    log.warning("AUTH_MODE=bearer disables GitHub OAuth and claude.ai custom connectors")
if AUTH_MODE == "none" and HOST not in {"127.0.0.1", "localhost"}:
    log.warning("AUTH_MODE=none while listening on %s: anyone who can reach this port can use the model", HOST)


# ---------------------------------------------------------------------------
# Calibration (temperature scaling, per question type and option count)
# ---------------------------------------------------------------------------

def _load_calibration() -> dict[str, float]:
    if not CALIBRATION_PATH:
        return {}
    data = json.loads(Path(CALIBRATION_PATH).read_text())
    temps = {str(k): float(v) for k, v in data.get("temperatures", {}).items()}
    log.info("Loaded %d calibration temperatures from %s", len(temps), CALIBRATION_PATH)
    return temps


CALIBRATION = _load_calibration()


def _temperature(qtype: str, n_options: int | None) -> float | None:
    keys = [f"{qtype}:{n_options}"] if n_options else []
    keys += [qtype, "default"]
    for key in keys:
        if key in CALIBRATION:
            return CALIBRATION[key]
    return None


def _calibrate(qtype: str, answer: dict[str, Any]) -> dict[str, Any]:
    """Add a `calibrated` block. Original fields are left untouched."""
    if not CALIBRATION:
        return answer
    if qtype == "choice" and isinstance(answer.get("probabilities"), dict):
        probs = answer["probabilities"]
        t = _temperature("choice", len(probs))
        if t:
            scaled = {k: max(float(p), 1e-12) ** (1.0 / t) for k, p in probs.items()}
            total = sum(scaled.values())
            scaled = {k: round(v / total, 4) for k, v in scaled.items()}
            answer["calibrated"] = {
                "temperature": t,
                "probabilities": scaled,
                "answer_confidence": max(scaled.values()),
            }
    elif qtype == "noul" and isinstance(answer.get("noul"), (int, float)):
        t = _temperature("noul", None)
        if t:
            p = min(max(float(answer["noul"]), 1e-6), 1 - 1e-6)
            q = 1 / (1 + math.exp(-math.log(p / (1 - p)) / t))
            answer["calibrated"] = {"temperature": t, "noul": round(q, 4), "answer_confidence": round(max(q, 1 - q), 4)}
    return answer


def _confidence(answer: dict[str, Any]) -> float | None:
    calibrated = answer.get("calibrated") or {}
    value = calibrated.get("answer_confidence", answer.get(LOW_CONFIDENCE_FIELD))
    return float(value) if isinstance(value, (int, float)) else None


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

_router = None
_lock = threading.Lock()  # one forward pass at a time: safer and faster on CPU
_design_agent = None
_design_lock = threading.Lock()
_design_policy: dict[str, Any] = {}
_design_error: str | None = None
_training_guard = threading.Lock()
_training_active_job: str | None = None


def load_model() -> None:
    global _router
    from laya import Router  # imported here so the rest of the module loads without torch

    log.info("Loading Laya checkpoints: %s (first run downloads the weights)", ", ".join(CHECKPOINTS))
    _router = Router(max_loaded=len(CHECKPOINTS))
    _router.preload(CHECKPOINTS)
    log.info("Model ready")


def load_design_model() -> None:
    """Load the optional vertical policy without changing the general router."""
    global _design_agent, _design_policy, _design_error
    if not DESIGN_SYSTEM_MODEL_PATH:
        log.info("Design-system policy not configured; vertical endpoint stays unavailable")
        return
    try:
        from laya import Agent

        log.info("Loading segregated design-system policy")
        agent = Agent()
        report = agent.load_calibration(DESIGN_SYSTEM_MODEL_PATH)
        heads = set(report.get("heads") or [])
        unexpected = heads - DESIGN_SYSTEM_FAMILIES
        if unexpected:
            raise ValueError(f"policy contains unsupported heads: {', '.join(sorted(unexpected))}")
        if not heads:
            raise ValueError("policy contains no design-system heads")
        _design_agent = agent
        _design_policy = {
            "name": Path(DESIGN_SYSTEM_MODEL_PATH).name,
            "families": sorted(heads),
            "calibrated": bool(report.get("calibrated")),
            "verified": (report.get("verified") or {}).get("status"),
        }
        _design_error = None
        log.info("Design-system policy ready: %s", ", ".join(sorted(heads)))
    except Exception as exc:
        _design_agent = None
        _design_policy = {}
        _design_error = type(exc).__name__
        log.exception("Design-system policy failed to load; general model remains available")


def _validate(questions: dict[str, Any]) -> None:
    if not isinstance(questions, dict) or not questions:
        raise ValueError("questions must be a non-empty object: {name: {type, instructions, criteria}}")
    for name, spec in questions.items():
        qtype = (spec or {}).get("type")
        if qtype not in {"choice", "score", "noul"}:
            raise ValueError(f"Question '{name}': type must be choice, score or noul")
        if qtype == "choice" and not isinstance(spec.get("criteria"), dict):
            raise ValueError(f"Question '{name}': choice needs criteria as an object {{option: description}}")
        if qtype == "score" and not isinstance(spec.get("criteria"), list):
            raise ValueError(f"Question '{name}': score needs criteria as a list of levels")


def _predict(state: dict[str, Any], questions: dict[str, Any], checkpoint: str | None = None) -> dict[str, Any]:
    if _router is None:
        raise RuntimeError("Model is still loading, retry in a moment")
    if checkpoint and checkpoint not in CHECKPOINTS:
        raise ValueError(f"Checkpoint '{checkpoint}' is not loaded. Available: {', '.join(CHECKPOINTS)}")
    model = checkpoint or (CHECKPOINTS[0] if len(CHECKPOINTS) == 1 else None)
    with _lock:
        result = _router.predict(state, questions, model=model) if model else _router.predict(state, questions)
    answers = {q: _calibrate(questions[q]["type"], dict(a)) for q, a in result["answers"].items()}
    return {
        "answers": answers,
        "model": (result.get("routing") or {}).get("model", model),
        "laya_version": LAYA_VERSION,
    }


def classify_one(state: dict, questions: dict, checkpoint: str | None = None) -> dict:
    _validate(questions)
    return _predict(state, questions, checkpoint)


def classify_batch(items: list[dict], questions: dict, checkpoint: str | None = None, include_all: bool = False) -> dict:
    _validate(questions)
    if not items:
        raise ValueError("items is empty")
    if len(items) > MAX_ITEMS:
        raise ValueError(f"At most {MAX_ITEMS} items per call, got {len(items)}. Split the batch.")

    counts = {q: Counter() for q in questions}
    sums = {q: 0.0 for q in questions}
    low, rows = [], []
    for i, state in enumerate(items):
        answers = _predict(state, questions, checkpoint)["answers"]
        item_id = state.get("id") if isinstance(state, dict) else None
        for q, a in answers.items():
            qtype = questions[q]["type"]
            if qtype == "choice":
                counts[q][a.get("choice")] += 1
            elif qtype == "score":
                sums[q] += float(a.get("score", 0))
            else:
                sums[q] += float((a.get("calibrated") or {}).get("noul", a.get("noul", 0)))
            conf = _confidence(a)
            if conf is not None and conf < LOW_CONFIDENCE:
                low.append({"index": i, "id": item_id, "question": q, "answer": a})
        if include_all:
            rows.append({"index": i, "id": item_id, "answers": answers})

    n = len(items)
    summary = {
        q: dict(counts[q]) if spec["type"] == "choice" else {"mean": round(sums[q] / n, 4)}
        for q, spec in questions.items()
    }
    out = {"n": n, "summary": summary, "low_confidence_threshold": LOW_CONFIDENCE, "low_confidence": low}
    if include_all:
        out["items"] = rows
    return out


def _validate_design_questions(questions: dict[str, Any]) -> str:
    _validate(questions)
    if len(questions) != 1:
        raise ValueError("design-system requests need exactly one question: the element's family")
    family = next(iter(questions))
    if family not in DESIGN_SYSTEM_FAMILIES:
        raise ValueError(f"unsupported design-system family '{family}'")
    loaded = set(_design_policy.get("families") or [])
    if family not in loaded:
        raise ValueError(f"design-system family '{family}' is not in the adopted policy")
    return family


def classify_design_system(items: list[dict], questions: dict[str, Any]) -> dict[str, Any]:
    if _design_agent is None:
        raise RuntimeError("Design-system model is not available")
    family = _validate_design_questions(questions)
    if not isinstance(items, list):
        raise ValueError("items must be an array of state objects")
    if not items:
        raise ValueError("items is empty")
    if any(not isinstance(item, dict) for item in items):
        raise ValueError("every design-system item must be a state object")
    if len(items) > DESIGN_SYSTEM_MAX_ITEMS:
        raise ValueError(f"At most {DESIGN_SYSTEM_MAX_ITEMS} design-system items per call, got {len(items)}")
    rows = []
    with _design_lock:
        for index, state in enumerate(items):
            result = _design_agent.predict(state, questions, mode="auto")
            answer = result["answers"][family]
            rows.append({
                "index": index,
                "id": state.get("id") if isinstance(state, dict) else None,
                "accepted": answer.get("route") == "auto",
                "answer": answer,
            })
    return {
        "scope": "design-system",
        "laya_version": LAYA_VERSION,
        "policy": _design_policy,
        "family": family,
        "n": len(rows),
        "accepted": sum(bool(row["accepted"]) for row in rows),
        "items": rows,
    }


class TrainingBusyError(RuntimeError):
    pass


def _job_dir(job_id: str) -> Path:
    return DESIGN_SYSTEM_TRAINING_DIR / job_id


def _job_path(job_id: str) -> Path:
    return _job_dir(job_id) / "job.json"


def _write_job(job: dict[str, Any]) -> None:
    directory = _job_dir(job["id"])
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = _job_path(job["id"])
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(job, ensure_ascii=False, indent=2, default=str) + "\n")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def _read_job(job_id: str) -> dict[str, Any] | None:
    if len(job_id) != 32 or any(ch not in "0123456789abcdef" for ch in job_id):
        return None
    path = _job_path(job_id)
    if not path.is_file():
        return None
    return json.loads(path.read_text())


def _validate_training_request(body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("request body must be an object")
    questions = body.get("questions")
    if not isinstance(questions, dict):
        raise ValueError("questions must be a non-empty object: {name: {type, instructions, criteria}}")
    _validate(questions)
    if len(questions) != 1:
        raise ValueError("design-system training needs exactly one question/family per job")
    family = next(iter(questions))
    if family not in DESIGN_SYSTEM_FAMILIES:
        raise ValueError(f"unsupported design-system family '{family}'")
    if questions[family]["type"] != "choice":
        raise ValueError("design-system training currently supports choice questions only")

    rows = body.get("rows")
    if not isinstance(rows, list) or not rows:
        raise ValueError("rows must be a non-empty array")
    if len(rows) > DESIGN_SYSTEM_TRAINING_MAX_ROWS:
        raise ValueError(
            f"At most {DESIGN_SYSTEM_TRAINING_MAX_ROWS} training rows per job, got {len(rows)}"
        )

    labels = set(questions[family]["criteria"])
    if not labels or any(not isinstance(label, str) or not label for label in labels):
        raise ValueError("design-system labels must be non-empty strings")
    counts = Counter()
    clean_rows = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("state"), dict):
            raise ValueError(f"row {index} needs a state object")
        gold = row.get("gold") if row.get("gold") is not None else row.get("expected")
        if not isinstance(gold, dict) or set(gold) != {family}:
            raise ValueError(f"row {index} needs gold exactly as {{{family!r}: <label>}}")
        label = gold[family]
        if label not in labels:
            raise ValueError(f"row {index}: unknown label {label!r} for family {family!r}")
        counts[str(label)] += 1
        clean_rows.append({"state": row["state"], "gold": {family: label}})

    folds = body.get("folds", 5)
    if isinstance(folds, bool) or not isinstance(folds, int) or not 2 <= folds <= 10:
        raise ValueError("folds must be an integer between 2 and 10")
    missing = {label: folds - counts[label] for label in labels if counts[label] < folds}
    if missing:
        detail = ", ".join(f"{label}: need {need} more" for label, need in sorted(missing.items()))
        raise ValueError(f"every label needs at least folds={folds} rows ({detail})")

    from laya import VegaAgent

    minimum = VegaAgent.min_rows(questions, folds=folds, calibrate=True)
    if len(clean_rows) < minimum:
        raise ValueError(f"training needs at least {minimum} labelled rows; got {len(clean_rows)}")

    target_precision = body.get("target_precision", 0.95)
    if isinstance(target_precision, bool) or not isinstance(target_precision, (int, float)):
        raise ValueError("target_precision must be a number")
    target_precision = float(target_precision)
    if not 0.5 <= target_precision <= 1.0:
        raise ValueError("target_precision must be between 0.5 and 1.0")

    dataset = body.get("dataset") or {}
    if not isinstance(dataset, dict):
        raise ValueError("dataset must be an object when provided")
    return {
        "family": family,
        "questions": questions,
        "rows": clean_rows,
        "folds": folds,
        "target_precision": target_precision,
        "dataset": dataset,
        "label_counts": dict(sorted(counts.items())),
    }


def _run_training_job(job_id: str, spec: dict[str, Any]) -> None:
    global _training_active_job
    job = _read_job(job_id) or {"id": job_id}
    try:
        from laya import Agent

        job.update({"status": "running", "error": None})
        _write_job(job)
        agent = Agent()
        report = agent.fit(
            spec["rows"],
            questions=spec["questions"],
            folds=spec["folds"],
            calibrate=True,
            target_precision=spec["target_precision"],
        )
        policy_dir = _job_dir(job_id) / "policy"
        policy_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (policy_dir / "questions.json").write_text(
            json.dumps(spec["questions"], ensure_ascii=False, indent=2) + "\n"
        )
        saved = agent.save_calibration(str(policy_dir))
        archive_base = str(_job_dir(job_id) / "policy")
        archive = Path(shutil.make_archive(archive_base, "zip", root_dir=policy_dir))
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        job.update({
            "status": "completed",
            "report": report,
            "saved": {k: v for k, v in saved.items() if k != "path"},
            "artifact_url": f"/v1/design-system/train/{job_id}/artifact",
            "artifact_sha256": digest,
            "activation": "manual-review-required",
        })
        _write_job(job)
    except Exception as exc:
        log.exception("Design-system training job %s failed", job_id)
        job.update({
            "status": "failed",
            "error": {"type": type(exc).__name__, "message": str(exc)},
        })
        _write_job(job)
    finally:
        with _training_guard:
            if _training_active_job == job_id:
                _training_active_job = None


def start_training_job(body: dict[str, Any]) -> dict[str, Any]:
    global _training_active_job
    spec = _validate_training_request(body)
    with _training_guard:
        if _training_active_job:
            active = _read_job(_training_active_job)
            if active and active.get("status") in {"queued", "running"}:
                raise TrainingBusyError(f"training job {_training_active_job} is already running")
            _training_active_job = None
        job_id = uuid.uuid4().hex
        job = {
            "id": job_id,
            "status": "queued",
            "scope": "design-system",
            "family": spec["family"],
            "n_rows": len(spec["rows"]),
            "label_counts": spec["label_counts"],
            "folds": spec["folds"],
            "target_precision": spec["target_precision"],
            "dataset": spec["dataset"],
            "activation": "manual-review-required",
        }
        _write_job(job)
        _training_active_job = job_id
        thread = threading.Thread(
            target=_run_training_job,
            args=(job_id, spec),
            name=f"laya-training-{job_id[:8]}",
            daemon=True,
        )
        thread.start()
        return job


def recover_interrupted_training_jobs() -> None:
    """A daemon thread cannot survive a restart; make that state explicit."""
    if not DESIGN_SYSTEM_TRAINING_DIR.is_dir():
        return
    for path in DESIGN_SYSTEM_TRAINING_DIR.glob("*/job.json"):
        try:
            job = json.loads(path.read_text())
            if job.get("status") in {"queued", "running"}:
                job.update({
                    "status": "failed",
                    "error": {"type": "Interrupted", "message": "server restarted during training"},
                })
                _write_job(job)
        except Exception:
            log.exception("Could not recover training job metadata at %s", path)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def _build_oauth():
    """GitHub OAuth, optionally accepting static API tokens too."""
    from cryptography.fernet import Fernet
    from fastmcp.server.auth.auth import AccessToken
    from fastmcp.server.auth.providers.github import GitHubProvider
    from key_value.aio.stores.disk import DiskStore
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

    secret = _require("APP_SECRET")
    fernet_key = base64.urlsafe_b64encode(hashlib.sha256(("fernet:" + secret).encode()).digest())
    (DATA_DIR / "oauth").mkdir(parents=True, exist_ok=True)
    class DualAuthGitHubProvider(GitHubProvider):
        async def verify_token(self, token: str) -> AccessToken | None:
            if AUTH_MODE == "dual" and any(secrets.compare_digest(token, item) for item in API_TOKENS):
                return AccessToken(
                    token=token,
                    client_id="api-token",
                    scopes=list(self.required_scopes),
                    expires_at=None,
                    claims={"auth_type": "api_token"},
                )
            return await super().verify_token(token)

    return DualAuthGitHubProvider(
        client_id=_require("GITHUB_CLIENT_ID"),
        client_secret=_require("GITHUB_CLIENT_SECRET"),
        base_url=_require("BASE_URL").rstrip("/"),
        jwt_signing_key=secret,
        # Client registrations and tokens survive restarts, encrypted at rest
        client_storage=FernetEncryptionWrapper(key_value=DiskStore(directory=str(DATA_DIR / "oauth")), fernet=Fernet(fernet_key)),
    )


ALLOWED_GITHUB_USERS = {u.lower() for u in _env_list("ALLOWED_GITHUB_USERS")}
if AUTH_MODE in {"github", "dual"} and not ALLOWED_GITHUB_USERS:
    raise SystemExit(f"AUTH_MODE={AUTH_MODE} needs ALLOWED_GITHUB_USERS: GitHub lets any account complete the login")


def _check_github_user() -> None:
    if AUTH_MODE not in {"github", "dual"}:
        return
    from fastmcp.server.dependencies import get_access_token

    token = get_access_token()
    claims = token.claims or {} if token else {}
    if claims.get("auth_type") == "api_token":
        return
    login = str(claims.get("login", "")).lower()
    if login not in ALLOWED_GITHUB_USERS:
        raise PermissionError(f"GitHub user '{login or 'unknown'}' is not allowed on this server")


def _token_ok(header: str) -> bool:
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    return bool(token) and any(secrets.compare_digest(token, t) for t in API_TOKENS)


class BearerAuth:
    """Plain ASGI middleware: every path except the open ones needs a valid bearer token."""

    def __init__(self, app, open_paths: set[str]):
        self.app = app
        self.open_paths = open_paths

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] not in self.open_paths:
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            if not _token_ok(headers.get("authorization", "")):
                response = JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

mcp = FastMCP("laya", auth=_build_oauth() if AUTH_MODE in {"github", "dual"} else None)

TOOL_HINTS = {"readOnlyHint": True, "idempotentHint": True}


@mcp.tool(annotations=TOOL_HINTS)
def laya_classify(state: dict, questions: dict, checkpoint: str | None = None) -> dict:
    """Answer typed questions about one state (text, email, ticket, or any JSON object).

    questions: {"name": {"type": "choice" | "score" | "noul", "instructions": "...", "criteria": ...}}
    - choice: criteria is an object {option: description}; returns choice, probabilities, confidence.
    - score: criteria is a list of ordered levels; returns a score on that scale.
    - noul: yes/no probability that the instruction is true for the state.
    Probabilities from the base model are overconfident: check `calibrated` when present.
    """
    _check_github_user()
    return classify_one(state, questions, checkpoint)


@mcp.tool(annotations=TOOL_HINTS)
def laya_classify_many(items: list[dict], questions: dict, checkpoint: str | None = None, include_all: bool = False) -> dict:
    """Classify up to MAX_ITEMS states with the same questions.

    Returns per-question aggregates (counts for choice, mean for score and noul) and the
    answers below the low-confidence threshold. Set include_all=true to also get every
    answer, which you need when measuring accuracy against labeled data.
    An optional "id" field in each item is echoed back.
    """
    _check_github_user()
    return classify_batch(items, questions, checkpoint, include_all)


@mcp.tool(annotations=TOOL_HINTS)
def laya_info() -> dict:
    """Server configuration: loaded checkpoints, limits, thresholds, calibration."""
    _check_github_user()
    return {
        "version": __version__,
        "laya_version": LAYA_VERSION,
        "checkpoints": CHECKPOINTS,
        "ready": _router is not None,
        "max_items": MAX_ITEMS,
        "low_confidence_threshold": LOW_CONFIDENCE,
        "low_confidence_field": "calibrated.answer_confidence" if CALIBRATION else LOW_CONFIDENCE_FIELD,
        "calibration": CALIBRATION,
        "design_system": {
            "configured": bool(DESIGN_SYSTEM_MODEL_PATH),
            "ready": _design_agent is not None,
            "policy": _design_policy or None,
            "error": _design_error,
            "max_items": DESIGN_SYSTEM_MAX_ITEMS,
            "training": {
                "endpoint": "/v1/design-system/train",
                "max_rows": DESIGN_SYSTEM_TRAINING_MAX_ROWS,
                "max_bytes": DESIGN_SYSTEM_TRAINING_MAX_BYTES,
                "active_job": _training_active_job,
                "activation": "manual-review-required",
            },
        },
    }


# ---------------------------------------------------------------------------
# HTTP routes (health check and REST API for non-MCP clients)
# ---------------------------------------------------------------------------

@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    ready = _router is not None
    return JSONResponse(
        {"status": "ok" if ready else "loading", "version": __version__, "laya_version": LAYA_VERSION},
        status_code=200 if ready else 503,
    )


@mcp.custom_route("/v1/classify", methods=["POST"])
async def rest_classify(request: Request) -> JSONResponse:
    """POST {"state": {...}} or {"items": [...]}, plus "questions", optional "checkpoint" and "include_all"."""
    if AUTH_MODE != "none" and not _token_ok(request.headers.get("authorization", "")):
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
    try:
        body = await request.json()
        questions = body.get("questions")
        checkpoint = body.get("checkpoint")
        if "items" in body:
            result = classify_batch(body["items"], questions, checkpoint, bool(body.get("include_all")))
        else:
            result = classify_one(body.get("state") or {}, questions, checkpoint)
        return JSONResponse(result)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)


@mcp.custom_route("/v1/design-system/classify", methods=["POST"])
async def rest_design_system_classify(request: Request) -> JSONResponse:
    """Use only the segregated, adopted design-system policy; never the general router."""
    if AUTH_MODE != "none" and not _token_ok(request.headers.get("authorization", "")):
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
    try:
        body = await request.json()
        items = body.get("items")
        if items is None:
            items = [body.get("state") or {}]
        result = classify_design_system(items, body.get("questions"))
        return JSONResponse(result)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)


@mcp.custom_route("/v1/design-system/train", methods=["POST"])
async def rest_design_system_train(request: Request) -> JSONResponse:
    """Start one isolated design-system training job; never activates its policy."""
    if AUTH_MODE != "none" and not _token_ok(request.headers.get("authorization", "")):
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
    try:
        chunks = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > DESIGN_SYSTEM_TRAINING_MAX_BYTES:
                return JSONResponse(
                    {"error": f"training request exceeds {DESIGN_SYSTEM_TRAINING_MAX_BYTES} bytes"},
                    status_code=413,
                )
            chunks.append(chunk)
        body = json.loads(b"".join(chunks))
        job = start_training_job(body)
        return JSONResponse(job, status_code=202, headers={"Location": f"/v1/design-system/train/{job['id']}"})
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except TrainingBusyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)


@mcp.custom_route("/v1/design-system/train/{job_id}", methods=["GET"])
async def rest_design_system_training_status(request: Request) -> JSONResponse:
    """Return metadata and report for a training job, never the submitted rows."""
    if AUTH_MODE != "none" and not _token_ok(request.headers.get("authorization", "")):
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
    job = _read_job(request.path_params.get("job_id", ""))
    if job is None:
        return JSONResponse({"error": "training job not found"}, status_code=404)
    return JSONResponse(job)


@mcp.custom_route("/v1/design-system/train/{job_id}/artifact", methods=["GET"])
async def rest_design_system_training_artifact(request: Request):
    """Download the immutable policy zip produced by a completed job."""
    if AUTH_MODE != "none" and not _token_ok(request.headers.get("authorization", "")):
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
    job_id = request.path_params.get("job_id", "")
    job = _read_job(job_id)
    if job is None:
        return JSONResponse({"error": "training job not found"}, status_code=404)
    if job.get("status") != "completed":
        return JSONResponse({"error": f"training job is {job.get('status', 'not ready')}"}, status_code=409)
    archive = _job_dir(job_id) / "policy.zip"
    if not archive.is_file():
        return JSONResponse({"error": "training artifact is missing"}, status_code=500)
    return FileResponse(
        archive,
        media_type="application/zip",
        filename=f"laya-design-system-{job_id}.zip",
        headers={"ETag": job.get("artifact_sha256", "")},
    )


def create_app():
    middleware = [Middleware(BearerAuth, open_paths={"/healthz"})] if AUTH_MODE == "bearer" else []
    # Stateless JSON responses work behind any reverse proxy, including ones that speak HTTP/1.0
    return mcp.http_app(path="/mcp", middleware=middleware, stateless_http=True, json_response=True)


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    recover_interrupted_training_jobs()
    load_model()
    load_design_model()
    log.info("Laya MCP %s on http://%s:%d/mcp (auth: %s)", __version__, HOST, PORT, AUTH_MODE)
    uvicorn.run(create_app(), host=HOST, port=PORT, proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
