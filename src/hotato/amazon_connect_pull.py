"""Amazon Connect: list voice contacts and download each contact's stereo call
recording from S3.

API basis (Amazon Connect API Reference and Administrator Guide, read for
this build):

  * ``POST /search-contacts`` on ``connect.<region>.amazonaws.com`` with
    ``InstanceId``, ``TimeRange`` ``{Type, StartTime, EndTime}``,
    ``MaxResults`` (1-100) and ``NextToken`` returns ``{Contacts: [{Id,
    Channel, InitiationTimestamp, ...}], NextToken}``;
  * ``GET /contacts/{InstanceId}/{ContactId}`` returns ``{Contact: {...,
    Recordings: [{Location, StorageType, MediaStreamType, ParticipantType,
    Status, ...}]}}``. A recording appears once the contact has left After
    Contact Work;
  * call recordings are stereo: on an agent interaction the customer is on
    the LEFT channel and the agent on the RIGHT; on an IVR recording the
    customer is on the RIGHT and the system prompts on the LEFT.

An explicit recording kind sets the channel order. If it is missing or
ambiguous, listen to the file and set ``--caller-channel left`` (agent
interaction) or ``--caller-channel right`` (IVR).

Every request is signed with AWS Signature Version 4 (stdlib ``hmac``), the
recording is fetched with an S3 ``GetObject`` signed the same way, and the
file must have exactly two channels. The caller's IAM identity needs
``connect:SearchContacts``, ``connect:DescribeContact``, ``s3:GetObject`` on
the recordings bucket and ``kms:Decrypt`` on its key. ``TimeRange.Type`` is
sent as ``INITIATION_TIMESTAMP``. The recordings bucket is read in the same
region as the instance. Contact Lens transcripts are not pulled (see
docs/INTEGRATIONS-COVERAGE.md).
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse

STACK = "amazon-connect"
_DEFAULT_WINDOW_SEC = 7 * 86400
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


# --- SigV4 ------------------------------------------------------------------

def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sigv4_headers(method: str, url: str, *, region: str, service: str,
                  access_key: str, secret_key: str, body: bytes = b"",
                  session_token: Optional[str] = None,
                  extra: Optional[Dict[str, str]] = None,
                  now: Optional[datetime.datetime] = None) -> Dict[str, str]:
    """Headers (``Authorization``, ``X-Amz-Date``, ...) that sign one request
    with AWS Signature Version 4. ``url`` is the exact URL sent (path already
    percent-encoded once)."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = amz_date[:8]
    p = urlparse(url)
    payload_hash = hashlib.sha256(body).hexdigest()
    headers = {"host": p.netloc, "x-amz-date": amz_date}
    if service == "s3":
        headers["x-amz-content-sha256"] = payload_hash
    if session_token:
        headers["x-amz-security-token"] = session_token
    for k, v in (extra or {}).items():
        headers[k.lower()] = v
    path = p.path or "/"
    # S3 paths are encoded once; every other service encodes each segment twice.
    canon_path = path if service == "s3" else quote(path, safe="/~")
    query = sorted((quote(unquote(k), safe="-_.~"), quote(unquote(v), safe="-_.~")) for k, v in
                   (kv.split("=", 1) if "=" in kv else (kv, "")
                    for kv in (p.query.split("&") if p.query else [])))
    canon_query = "&".join(f"{k}={v}" for k, v in query)
    names = sorted(headers)
    canon_headers = "".join(f"{n}:{' '.join(str(headers[n]).split())}\n" for n in names)
    signed = ";".join(names)
    creq = "\n".join([method, canon_path, canon_query, canon_headers, signed, payload_hash])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         hashlib.sha256(creq.encode("utf-8")).hexdigest()])
    k = _hmac(("AWS4" + secret_key).encode("utf-8"), day)
    k = _hmac(_hmac(_hmac(k, region), service), "aws4_request")
    sig = hmac.new(k, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    out = {n: headers[n] for n in names if n != "host"}
    out["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                            f"SignedHeaders={signed}, Signature={sig}")
    return out


# --- requests ---------------------------------------------------------------

def _region(creds: dict) -> str:
    region = str(creds.get("region") or "").strip().lower()
    if not region or not all(c.isalnum() or c == "-" for c in region):
        raise ValueError("amazon-connect needs a valid AWS region (AWS_REGION), e.g. "
                         "us-east-1; set it or run `hotato connect amazon-connect`.")
    return region


def _endpoint(creds: dict) -> str:
    return f"https://connect.{_region(creds)}.amazonaws.com"


def _sign(creds: dict, method: str, url: str, service: str, body: bytes = b"",
          extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    return sigv4_headers(method, url, region=_region(creds), service=service,
                         access_key=creds["access_key_id"], secret_key=creds["secret_access_key"],
                         body=body, session_token=creds.get("session_token"), extra=extra)


def _connect_post(creds: dict, path: str, body: dict):
    from . import capture as _cap

    url = _endpoint(creds) + path
    data = json.dumps(body, separators=(",", ":")).encode("utf-8")
    headers = _sign(creds, "POST", url, "connect", data,
                    extra={"content-type": "application/json"})
    headers["Accept"] = "application/json"
    raw = _cap._http_post(url, data, headers=headers).decode("utf-8", "replace")
    return _cap._parse_json_response(raw, url)


def _connect_get(creds: dict, path: str):
    from . import capture as _cap

    url = _endpoint(creds) + path
    headers = _sign(creds, "GET", url, "connect")
    headers["Accept"] = "application/json"
    return _cap._http_get_json(url, headers=headers)


def list_calls(creds: dict, since: Optional[float], limit: int) -> List[Dict[str, Any]]:
    from . import capture as _cap

    end = time.time()
    start = since if since is not None else end - _DEFAULT_WINDOW_SEC
    by_id: Dict[str, Dict[str, Any]] = {}
    token = None
    for _ in range(100):  # hard bound on pages
        body: Dict[str, Any] = {
            "InstanceId": creds["instance_id"],
            "TimeRange": {"Type": "INITIATION_TIMESTAMP", "StartTime": int(start),
                          "EndTime": int(end)},
            "MaxResults": 100,  # contacts of every channel; only the voice ones are kept
        }
        if token:
            body["NextToken"] = token
        data = _connect_post(creds, "/search-contacts", body)
        rows = data.get("Contacts") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _cap._bad_payload(STACK, "Contacts[] array")
        for c in rows:
            if not isinstance(c, dict) or not c.get("Id"):
                continue
            if c.get("Channel") not in (None, "VOICE"):
                continue
            ident = str(c["Id"])
            created = _cap._as_epoch(c.get("InitiationTimestamp"))
            by_id.setdefault(ident, {"id": ident, "created": created})
        token = data.get("NextToken")
        if len(by_id) >= limit or not rows or not isinstance(token, str) or not token:
            break
    else:
        _cap._page_limit_note(STACK, 100, len(by_id))
    return list(by_id.values())


def describe_contact(ident: str, creds: dict) -> dict:
    from . import capture as _cap

    doc = _connect_get(creds, f"/contacts/{quote(str(creds['instance_id']), safe='')}/"
                              f"{quote(str(ident), safe='')}")
    doc = _cap._require_json_object(doc, f"Amazon Connect contact {ident!r}")
    return _cap._require_json_object(doc.get("Contact"), f"Amazon Connect contact {ident!r}")


def pick_recording(contact: dict) -> dict:
    """The contact's S3 audio recording (``Recordings[]``), or a clean error."""
    recs = contact.get("Recordings")
    for r in recs if isinstance(recs, list) else []:
        if not isinstance(r, dict) or not isinstance(r.get("Location"), str):
            continue
        if r.get("StorageType") not in (None, "S3"):
            continue
        if r.get("MediaStreamType") not in (None, "AUDIO"):
            continue
        if r.get("Status") == "DELETED":
            continue
        return r
    raise ValueError(
        "the contact has no S3 audio recording yet (Recordings[] is empty or "
        "holds no available AUDIO recording). Recording must be enabled in the "
        "contact flow, and the recording appears after After Contact Work ends.")


def split_location(location: str) -> Tuple[str, str]:
    """``bucket/prefix/.../name.wav`` (or ``s3://bucket/...``) -> (bucket, key)."""
    loc = location.strip()
    if loc.startswith("s3://"):
        loc = loc[5:]
    bucket, _, key = loc.partition("/")
    if not bucket or not key or not all(c.isalnum() or c in "-." for c in bucket):
        raise ValueError(f"cannot read the S3 bucket and key from Location {location!r}")
    return bucket, key


def fetch(ident: str, creds: dict, out_path: Optional[str] = None, *,
          allow_mono: bool = False, timeout: int = 60) -> str:
    from . import capture as _cap

    contact = describe_contact(ident, creds)
    rec = pick_recording(contact)
    bucket, key = split_location(rec["Location"])
    region, path = _region(creds), quote(key, safe="/-_.~")
    # A bucket name with a dot does not match the *.s3 wildcard certificate as a
    # virtual host, so it is addressed path-style.
    url = (f"https://s3.{region}.amazonaws.com/{bucket}/{path}" if "." in bucket
           else f"https://{bucket}.s3.{region}.amazonaws.com/{path}")
    dest = _cap._out_wav(out_path, "hotato-amazon-connect-")
    downloaded = _cap._download(
        url, dest, headers=_sign(creds, "GET", url, "s3"), timeout=max(timeout, 120),
        validate=None if allow_mono else (
            lambda tmp: _cap._require_two_channels(tmp, "Amazon Connect (S3 recording)")))
    # A second DescribeContact can return a different first recording after
    # a transfer. Keep only the projected record from this exact snapshot.
    record = to_call_record({**contact, "Id": ident}, audio_path=str(downloaded))
    if allow_mono and _cap._wav_channels(downloaded) == 1:
        record["audio"].update(channels="mono", caller_channel=None, agent_channel=None)
    path = _cap._RecordingPath(downloaded, record["audio"]["caller_channel"])
    path.record = record
    return path


def to_call_record(contact: dict, *, audio_path: Optional[str] = None) -> dict:
    from . import capture as _cap
    from .integrations.call_record import build_call_record, iso_utc

    cid = contact.get("Id")
    if not isinstance(cid, str) or not cid:
        raise ValueError("an Amazon Connect contact carries an Id; this one does not")
    start = _cap._as_epoch(contact.get("InitiationTimestamp"))
    end = _cap._as_epoch(contact.get("DisconnectTimestamp"))
    agent = contact.get("AgentInfo") if isinstance(contact.get("AgentInfo"), dict) else {}
    rec: Dict[str, Any] = {}
    try:
        rec = pick_recording(contact)
    except ValueError:
        pass

    def _s(d: dict, k: str) -> Optional[str]:
        v = d.get(k)
        return v.strip() if isinstance(v, str) and v.strip() else None

    record = build_call_record(
        stack=STACK, call_id=cid, authority="provider_reported",
        agent_id=_s(agent, "Id"), status=None, started_at=iso_utc(start),
        duration_sec=round(end - start, 3) if start is not None and end is not None
        and end >= start else None,
        audio_path=audio_path, audio_channels="dual",
        provider={"channel": _s(contact, "Channel"),
                  "initiation_method": _s(contact, "InitiationMethod"),
                  "recording_participant_type": _s(rec, "ParticipantType")},
    )
    # Amazon Connect Administrator Guide, "When, what, and where for contact
    # recordings": customer left for agent interactions, right for IVR.
    # https://docs.aws.amazon.com/connect/latest/adminguide/about-recording-behavior.html
    # Less certain which API versions expose an explicit IVR label. Never
    # infer IVR from absence of AgentInfo, SYSTEM, or the contact as a whole.
    kind = _s(rec, "ParticipantType")
    caller = {"AGENT": 0, "IVR": 1}.get(kind)
    record["audio"].update(caller_channel=caller,
                           agent_channel=None if caller is None else 1 - caller)
    return record


def call_record(ident: str, creds: dict, audio_path: Optional[str]) -> dict:
    return to_call_record(describe_contact(ident, creds), audio_path=audio_path)
