"""Guards on the live (Vapi-verified) adapter ops: the vendor-URL download must
flow through capture's validated path, delete_clone must technically refuse a
production assistant, apply_variant must stamp the staging marker delete_clone
checks, dotted variant deltas must nest without clobbering, and every provider
request must carry the explicit hotato User-Agent (Cloudflare 403s urllib's
default UA before auth ever happens)."""
import io
import urllib.request

from hotato import inspectcfg

# --- _nest_dotted -----------------------------------------------------------


# --- delete_clone guards ----------------------------------------------------


def _receipt(clone_id, *, provider="vapi", nonce="nonce-1"):
    """A durable clone receipt that names THIS clone id + provider -- the PRIMARY
    authorization delete_clone now requires. A production assistant this tool
    never cloned has no such receipt."""
    return {"receipt_id": f"clonercpt-{clone_id}", "clone_id": clone_id,
            "provider": provider, "nonce": nonce, "trial_id": "t1"}


# --- capture_result download validation ---------------------------------------


# --- apply_variant marker + clone_id normalization ----------------------------


# --- explicit hotato User-Agent on provider requests ---------------------------

def _capture_request(monkeypatch, module):
    seen = {}
    def _fake_urlopen(req, timeout=None):
        seen["ua"] = req.get_header("User-agent")
        class _R(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return _R(b"{}")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    return seen


def test_inspectcfg_sends_hotato_user_agent(monkeypatch):
    seen = _capture_request(monkeypatch, inspectcfg)
    inspectcfg._http_get_json("https://api.vapi.ai/assistant/x",
                              headers={"Authorization": "Bearer k"})
    assert seen["ua"] and seen["ua"].startswith("hotato/")


