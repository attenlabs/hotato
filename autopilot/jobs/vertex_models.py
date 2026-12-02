"""Vertex AI model names live in one place: the "models" section of gates/policy.json.

  "models": {"<job>": {"publisher": "google", "env": "<override var>",
                       "use": ["<primary>", "<successor>", ...]}}

At job start resolve(job) probes each candidate in order and returns the first one that
is available. Falling past the primary logs hotato_alert model_fallback (WARNING); no
candidate available logs model_unavailable (ERROR) and raises common.ModelUnavailable,
which makes the run exit non-zero. An env override (e.g. BUILDER_MODEL) is tried first.
A probe that cannot tell (network or server error) counts as available, with a
model_probe_failed WARNING: the real call then fails loudly instead of a false fallback.
Only Gemini (publisher "google") is allowed: partner models on Vertex AI, Claude included,
are billed through Marketplace outside the promotional credits, so resolve() refuses
them with model_not_credit_covered before any call is made.
"""
import json
import os
import sys
import urllib.error

from common import ModelUnavailable, alert, gcp_token, http_resp

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def vertex_region():
    """Vertex AI location. Gemini and Claude are served to this project on the global endpoint;
    the regional us-central1 endpoint answers 404 for them, so global is the default."""
    return os.environ.get("VERTEX_REGION", "global")


def model_config(cfg=None):
    if cfg is None:
        from gates.policy import load_config
        cfg = load_config()
    return cfg.get("models", {})


def candidates(job, models):
    spec = models[job]
    out = []
    override = os.environ.get(spec.get("env", ""), "").strip() if spec.get("env") else ""
    for m in ([override] if override else []) + list(spec.get("use", [])):
        if m and m not in out:
            out.append(m)
    return out


#: Publishers whose Vertex AI models the project's promotional credits pay for. Partner models
#: on Vertex (Claude included) are sold through Google Cloud Marketplace, outside the credits.
#: They are refused here, before any call, probe included.
CREDIT_COVERED_PUBLISHERS = frozenset({"google"})


def credit_covered(publisher):
    return publisher in CREDIT_COVERED_PUBLISHERS


def vertex_probe(publisher, model):
    """True = available, False = not found (404, the model is retired or unknown) or not paid
    by the credits (never called), None = unknown (400, 403 permission or API off, 429, 5xx,
    network)."""
    if not credit_covered(publisher):
        return False
    project = os.environ.get("GCP_PROJECT", "")
    region = vertex_region()
    host = "aiplatform.googleapis.com" if region == "global" else f"{region}-aiplatform.googleapis.com"
    try:
        headers = {"Authorization": f"Bearer {gcp_token()}", "Content-Type": "application/json"}
        # countTokens is free and fails for retired or unknown models.
        url = (f"https://{host}/v1/projects/{project}/locations/{region}/publishers/google/"
               f"models/{model}:countTokens")
        body = json.dumps({"contents": [{"role": "user", "parts": [{"text": "ping"}]}]}).encode()
        http_resp(url, "POST", headers, body, timeout=20)
        return True
    except urllib.error.HTTPError as e:
        return False if e.code == 404 else None
    except (urllib.error.URLError, OSError, KeyError, ValueError):
        return None


def resolve(job, probe=None, cfg=None):
    """-> model name to use for `job`. Raises ModelUnavailable (already alerted)."""
    models = model_config(cfg)
    spec = models[job]
    publisher = spec.get("publisher", "google")
    if not credit_covered(publisher):
        alert("model_not_credit_covered", "ERROR",
              f"{job}: publisher {publisher!r} on Vertex AI is not paid by the credits; "
              f"set models.{job} in gates/policy.json to a Gemini model", job)
        raise ModelUnavailable(f"{job}: publisher {publisher!r} is not credit-covered")
    probe = probe or vertex_probe
    cands = candidates(job, models)
    primary = cands[0] if cands else None
    tried = []
    for m in cands:
        ok = probe(publisher, m)
        if ok is None:
            alert("model_probe_failed", "WARNING", f"{job}: could not check {m}; using it", job)
            ok = True
        if ok:
            if m != primary:
                alert("model_fallback", "WARNING",
                      f"{job}: {primary} is unavailable, using {m}; update models.{job} in gates/policy.json", job)
            return m
        tried.append(m)
    alert("model_unavailable", "ERROR",
          f"{job}: none of {tried} is available on Vertex AI; add a successor to models.{job} in gates/policy.json",
          job)
    raise ModelUnavailable(f"no available model for {job} (tried {tried})")
