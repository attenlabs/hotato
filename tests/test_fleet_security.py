"""Workspace isolation + secret scope (plan §7.1 / Wave 3 security).

What IS isolated, stated honestly: every REGISTRY row carries workspace_id, and
every registry query is workspace-scoped, so no workspace-scoped query, guessed
id, provider call id, or path reaches another workspace's rows. The
content-addressed ArtifactStore is a SHARED CAS keyed by digest (a digest is a
capability); its reads are not workspace-scoped by design. Isolation of blobs is
therefore enforced at the registry/reference layer that hands out digests, not at
the blob layer -- the tests below assert exactly that boundary, without
overclaiming blob-layer isolation. A scoring worker holds no provider secret."""
import json

from hotato.fleet.jobs import idempotency_key
from hotato.fleet.registry import Registry
from hotato.fleet.store import ArtifactStore


def test_no_cross_workspace_reads(tmp_path):
    reg = Registry(home=str(tmp_path))
    reg.add_agent("wsA", "a1", stack="vapi", external_ref="asst_secret_A")
    reg.add_connection("wsA", "conn", "vapi", secret_ref="ref-A")
    reg.add_candidate("wsA", "cand-A", agent_id="a1", severity=1.0)
    reg.add_contract("wsA", "con-A", agent_id="a1")
    # wsB is empty and must see NOTHING of wsA
    assert reg.list_agents("wsB") == []
    assert reg.list_candidates("wsB") == []
    assert reg.counts("wsB") == {k: 0 for k in reg.counts("wsB")}
    # even guessing wsA's ids from wsB returns nothing (scoped queries)
    assert reg._one("SELECT * FROM agents WHERE workspace_id=? AND agent_id=?",
                    ("wsB", "a1")) is None
    assert reg._one("SELECT * FROM contracts WHERE workspace_id=? AND contract_id=?",
                    ("wsB", "con-A")) is None
    reg.close()


def test_idempotency_key_is_workspace_scoped():
    """The same operation in two workspaces yields DISTINCT job ids: one
    workspace's webhook can never dedupe against another's work."""
    a = idempotency_key(workspace_id="wsA", agent_id="bot", operation="score",
                        source_pcm_hash="h")
    b = idempotency_key(workspace_id="wsB", agent_id="bot", operation="score",
                        source_pcm_hash="h")
    assert a != b


def test_idempotency_key_join_is_collision_free():
    """A field's contents can never be mistaken for a field boundary. Under a
    bare '|' join these two inputs BOTH produced 'a|b|c|score|...', so two
    DIFFERENT workspaces' jobs deduped to ONE global job_id (job_id is the
    primary key). The serialized join keeps them distinct."""
    k1 = idempotency_key(workspace_id="a|b", agent_id="c", operation="score")
    k2 = idempotency_key(workspace_id="a", agent_id="b|c", operation="score")
    assert k1 != k2
    # the same guarantee holds when the delimiter straddles the operation field
    k3 = idempotency_key(workspace_id="ws", agent_id="a|b", operation="c",
                         source_pcm_hash="")
    k4 = idempotency_key(workspace_id="ws", agent_id="a", operation="b|c",
                         source_pcm_hash="")
    assert k3 != k4


def test_isolation_is_registry_layer_not_blob_layer(tmp_path):
    """Honest scope of the guarantee: the content-addressed store is a SHARED CAS
    keyed by digest -- get_bytes takes no workspace_id, so identical bytes from
    two workspaces collapse to ONE blob that either can read given the digest.
    Workspace isolation lives at the REGISTRY/reference layer: the row that NAMES
    a digest is workspace-scoped, so a workspace that never received a digest
    cannot obtain it through any workspace-scoped query. We assert exactly this
    boundary and do NOT overclaim blob-layer isolation."""
    store = ArtifactStore(str(tmp_path / "art"))
    same = b"identical recording bytes across two workspaces"
    dA = store.put_bytes(same, kind="recording", workspace_id="wsA")
    dB = store.put_bytes(same, kind="recording", workspace_id="wsB")
    # CAS: identical content -> one shared blob (NOT isolated at the blob layer),
    # readable from the digest alone with no workspace scoping.
    assert dA == dB
    assert store.get_bytes(dA) == same

    reg = Registry(home=str(tmp_path / "reg"))
    reg.add_recording("wsA", "rec-A", artifact_digest=dA)
    # the REFERENCE (which digest belongs to which workspace) is scoped:
    row = reg._one("SELECT artifact_digest FROM recordings "
                   "WHERE workspace_id=? AND recording_id=?", ("wsA", "rec-A"))
    assert row["artifact_digest"] == dA
    # wsB never received the digest and cannot discover it via a scoped query
    assert reg._all("SELECT artifact_digest FROM recordings "
                    "WHERE workspace_id='wsB'") == []
    reg.close()


def test_artifact_reference_is_the_workspace_scoped_authorization_boundary(tmp_path):
    """The reference-edge/root-reachability primitive that gates every CAS
    evidence read. Identical bytes collapse to ONE shared blob, but authority to
    read it is scoped to the workspace that ROOTS the digest: a foreign workspace
    is refused, and deleting the last live root REVOKES access (CAS presence is
    never authority)."""
    store = ArtifactStore(str(tmp_path / "art"))
    same = b"one blob, two workspaces"
    dA = store.put_bytes(same, kind="conversation", workspace_id="wsA")
    dB = store.put_bytes(same, kind="conversation", workspace_id="wsB")
    assert dA == dB and store.has(dA)          # shared CAS: one physical blob

    reg = Registry(home=str(tmp_path / "reg"))
    reg.add_conversation("wsA", "conv-1", artifact_digest=dA)  # rooted in wsA only

    # authority is scoped to the workspace that named the digest
    assert reg.has_artifact_reference("wsA", dA) is True
    assert reg.has_artifact_reference("wsB", dA) is False
    assert dA in reg.list_root_digests("wsA")
    assert dA not in reg.list_root_digests("wsB")
    # a non-digest string is never a reference
    assert reg.has_artifact_reference("wsA", "not-a-digest") is False

    # a JSON evidence_refs root counts too (sha256:<hex> form), scoped to wsA
    reg.add_evaluation("wsA", "ev-1", conversation_id="conv-1", dimension="policy",
                       status="FAIL", evidence_refs=json.dumps(["sha256:" + ("ab" * 32)]))
    assert reg.has_artifact_reference("wsA", "ab" * 32) is True
    assert reg.has_artifact_reference("wsB", "ab" * 32) is False

    # deleting the ONLY live root revokes authority; the blob is orphaned, present
    reg.conn.execute("DELETE FROM conversations WHERE workspace_id=? AND conversation_id=?",
                     ("wsA", "conv-1"))
    reg.conn.commit()
    assert store.has(dA)                        # still physically present
    assert reg.has_artifact_reference("wsA", dA) is False
    assert dA not in reg.list_root_digests("wsA")
    reg.close()


