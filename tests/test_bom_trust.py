"""TRUST BOUNDARY of /v1/bom and /v1/nesting: the request is the RAW graph and sizes are computed by the server.

Before contract 2 these two endpoints took client-resolved panels (width / height / thickness as the browser computed
them). Now a client that lies about a size gets the server's answer, exactly like /v1/joints, /v1/hardware-plan and
/v1/assembly."""
import copy

import pytest

from tests.golden_harness import designs, load


def _spans(node):
    return [c for c in node.get("constraints", []) if c["type"] == "spansBetween" and c["field"] in ("width", "height")]


def _clean_ids(raw):
    """Nodes the resolver resolved WITHOUT a warning. (In a cycle, or with a dangling reference, the resolver keeps
    the literal values on purpose, so those literals are legitimately part of the answer.)"""
    from app.schemas.panels import PanelSet
    from app.services.resolve import resolve_constraints

    return {r["id"] for r in resolve_constraints(PanelSet.model_validate({"panels": raw}).panels) if not r["warnings"]}


def _tampered(raw):
    """Same design, but every literal the resolver is supposed to override is replaced by a lie."""
    out, changed, clean = copy.deepcopy(raw), 0, _clean_ids(raw)
    if len(clean) != len(raw):  # any warning: dependants of a warned node keep literals too, skip the design
        return out, 0
    for node in out:
        for c in _spans(node):
            node[c["field"]] = 1
            changed += 1
    return out, changed


@pytest.mark.parametrize("path", ["/v1/bom", "/v1/nesting"])
def test_client_literal_sizes_cannot_change_the_answer(client, path):
    seen = 0
    for design in designs("raw"):
        raw = load(design, "raw")
        liar, changed = _tampered(raw)
        if not changed:
            continue
        seen += changed
        honest = client.post(path, json={"panels": raw})
        lying = client.post(path, json={"panels": liar})
        assert honest.status_code == lying.status_code == 200, design
        assert honest.json() == lying.json(), f"{design}: a client-supplied size leaked into {path}"
    assert seen > 0, "no golden design exercises a spansBetween constraint: the test proves nothing"


def test_client_resolved_fields_are_ignored(client):
    raw = load("box_door_right", "raw")
    base = client.post("/v1/bom", json={"panels": raw}).json()
    noisy = copy.deepcopy(raw)
    for n in noisy:
        n.update({"position": {"x": 99999, "y": 0, "z": 0}, "resolvedWidth": 1, "relations": [{"kind": "joint"}]})
    assert client.post("/v1/bom", json={"panels": noisy}).json() == base


def test_hidden_panels_are_not_in_the_cut_list(client):
    raw = load("box_door_right", "raw")
    full = client.post("/v1/bom", json={"panels": raw}).json()["materialSummary"]
    hidden = copy.deepcopy(raw)
    hidden[0]["hidden"] = True
    less = client.post("/v1/bom", json={"panels": hidden}).json()["materialSummary"]
    assert sum(r["quantity"] for r in less) == sum(r["quantity"] for r in full) - 1


def test_constraint_stretching_a_panel_beyond_limits_is_422_not_500(client):
    raw = load("box_shelf_door", "raw")
    for n in raw:
        if n["id"] in ("panel-1", "panel-2"):
            sign = -1 if n["id"] == "panel-1" else 1
            n["basePosition"] = {"x": sign * 9000, "y": sign * 9000, "z": sign * 9000}
    for path in ("/v1/bom", "/v1/nesting"):
        r = client.post(path, json={"panels": raw})
        assert r.status_code == 422, (path, r.status_code, r.text[:200])
        assert r.json()["code"] == "validation_error"


def test_resolved_only_payload_is_not_accepted_as_before(client):
    """An old client sending a bare resolved panel without material still fails validation (contract 2)."""
    assert client.post("/v1/bom", json={"panels": [{"id": "x"}]}).status_code == 422


def test_piece_codes_pass_through_from_the_raw_nodes(client):
    rows = client.post("/v1/bom", json={"panels": load("box_door_left", "raw")}).json()["rows"]
    assert any(code for r in rows for code in r["pieceCodes"])


def test_runtime_flags_count_in_the_cut_list(client):
    """Legs are hardware and drawer panels are labelled 'Drawer N' (what the modeller sent live)."""
    rows = client.post("/v1/bom", json={"panels": load("box_legs", "raw")}).json()["rows"]
    assert any(r["isHardware"] for r in rows)
    rows = client.post("/v1/bom", json={"panels": load("box_drawer_1", "raw")}).json()["rows"]
    assert any(r["assemblyKind"] == "drawer" for r in rows)
