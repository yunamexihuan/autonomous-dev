"""Dynamic free-model pool (AUTONOMOUS-V1.2 §2.2).

The free tier is never hard-coded: the pool is discovered from the
provider's own model catalog (list-models) plus a tiny live probe per
candidate, and recorded with its confirmation time and source. A model
counts as free only when the catalog shows no monthly dollar limit
(go.monthly_usage is null) AND a probe call settles with list_cost 0;
a name containing "free" proves nothing on its own.

Freshness: a pool is fresh for 24 hours. Before the first effective
construction of a day (or when a model is delisted, repriced, or keeps
failing) the cycle refreshes it. When the pool is missing or stale the
auditor falls back to the last-known-good list in config.json -- the
live /models preflight in Clients.audit still guards every fallback
model -- and the staleness is visible in the pool file itself.
"""
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import db
from db import CFG

POOL_FRESH_SECONDS = 86400
PAID_FALLBACK = "deepseek-v4.1-flash"
PROBE_PROMPT = '只回复 {"ok": true}，不要加其他文字'
REFRESH_SESSION = "ses_" + hashlib.sha256(b"free-pool-refresh").hexdigest()[:16]


def pool_path():
    # The pool is runtime state, so it lives next to the state DB
    # (db.STATE), not next to the code. Read db.STATE at call time:
    # tests redirect it to a temp directory, production keeps it at
    # the runner root. A configured absolute path wins as-is.
    return db.STATE / str(CFG.get("free_model_pool_file", "free_model_pool.json"))


def load_pool():
    path = pool_path()
    if not path.is_file():
        return None
    try:
        pool = json.loads(path.read_text())
    except (ValueError, OSError):
        return None
    if not isinstance(pool, dict) or not isinstance(pool.get("models"), list):
        return None
    return pool


def is_fresh(pool):
    if not pool:
        return False
    try:
        confirmed = datetime.fromisoformat(str(pool["confirmed_at"]))
    except (KeyError, ValueError):
        return False
    if confirmed.tzinfo is None:
        confirmed = confirmed.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - confirmed).total_seconds() < POOL_FRESH_SECONDS


def free_model_ids():
    """Confirmed-free model ids from a fresh pool, else []."""
    pool = load_pool()
    if not is_fresh(pool):
        return []
    return [str(m["id"]) for m in pool["models"]
            if m.get("status") == "confirmed" and m.get("list_cost") == 0]


def audit_model_ids():
    """Ordered auditor chain: confirmed free models, then the authorised
    paid fallback. Without a fresh pool, the last-known-good list from
    config.json (guarded live by the /models preflight in audit())."""
    free = free_model_ids()
    if free:
        chain = list(dict.fromkeys([*free, PAID_FALLBACK]))
        return chain
    first = str(CFG.get("auditor_l1_model", "hy4-flash-free"))
    rest = [str(m) for m in CFG.get("auditor_l1_fallback_models", [])]
    return list(dict.fromkeys([first, *rest]))


def _probe(request_fn, session, model_id):
    started = time.monotonic()
    try:
        result = request_fn("/chat/completions", session, {
            "model": model_id,
            "messages": [{"role": "user", "content": PROBE_PROMPT}],
            "stream": False}, timeout=30)
    except Exception as exc:
        # A 429 is a transient rate limit, not a verdict on the model:
        # one retry after a short wait before recording it unavailable.
        if getattr(exc, "code", None) == 429:
            time.sleep(30)
            result = request_fn("/chat/completions", session, {
                "model": model_id,
                "messages": [{"role": "user", "content": PROBE_PROMPT}],
                "stream": False}, timeout=30)
        else:
            raise
    latency_ms = int((time.monotonic() - started) * 1000)
    text = ""
    for choice in result.get("choices", []):
        text += str((choice.get("message") or {}).get("content") or "")
    try:
        parsed = json.loads(text.strip())
    except ValueError:
        parsed = None
    usage = result.get("usage") or {}
    opencode = usage.get("opencode") or {}
    list_cost = opencode.get("list_cost", usage.get("cost"))
    return {
        "id": model_id,
        "api": "chat-completions",
        "go_limit": None,
        "status": "confirmed" if parsed == {"ok": True} and list_cost == 0 else "rejected",
        "free_basis": "catalog go.monthly_usage null + probe list_cost 0",
        "list_cost": list_cost,
        "probe": {"prompt_tokens": usage.get("prompt_tokens"),
                  "completion_tokens": usage.get("completion_tokens"),
                  "latency_ms": latency_ms,
                  "json_ok": parsed == {"ok": True}},
    }


def refresh_pool(request_fn, session=REFRESH_SESSION):
    """Re-discover the free pool from the live catalog and probes.

    Bounded: at most one catalog call plus one tiny probe per
    null-limit chat model (4 in the current catalog). Any failure
    raises; the caller decides whether to keep the old pool.
    """
    catalog = request_fn("/models", session, timeout=30)
    candidates = []
    for m in catalog.get("data", []):
        if m.get("recommended_api") != "chat-completions":
            continue
        if (m.get("go") or {}).get("monthly_usage") is not None:
            continue
        candidates.append(str(m["id"]))
    models = []
    unavailable = []
    for model_id in candidates:
        try:
            entry = _probe(request_fn, session, model_id)
        except Exception as exc:
            unavailable.append({"id": model_id, "reason": type(exc).__name__ + ": " + str(exc)[:200]})
            continue
        if entry["status"] == "confirmed":
            models.append(entry)
        else:
            unavailable.append({"id": model_id,
                                "reason": f"probe did not confirm free (list_cost={entry['list_cost']}, "
                                          f"json_ok={entry['probe']['json_ok']})"})
    pool = {
        "confirmed_at": datetime.now(timezone.utc).isoformat(),
        "source": "opencode-go list-models (go.monthly_usage null) + live probe (list_cost 0)",
        "models": models,
        "unavailable": unavailable,
    }
    path = pool_path()
    path.write_text(json.dumps(pool, ensure_ascii=False, indent=2))
    return pool


def ensure_free_pool(request_fn, session=REFRESH_SESSION):
    """Cycle-start maintenance for the pool (V1.2 §2.2).

    - Fresh pool: return it, no calls.
    - Missing file: return None; do not create one from nothing (the
      auditor falls back to the config list). A manual refresh
      creates the file.
    - Stale file: try one refresh; on failure return None and leave
      the old file in place for the next cycle to retry.
    """
    pool = load_pool()
    if pool is None:
        return None
    if is_fresh(pool):
        return pool
    try:
        return refresh_pool(request_fn, session)
    except Exception as exc:
        print(f"free pool refresh failed ({type(exc).__name__}: {exc}); "
              "using last-known-good auditor list", flush=True)
        return None
