"""Conformance check for ports.json — the connection-standard manifest.

Asserts three things, so the orchestrator can trust ports.json as the
machine-readable wiring contract for this organ:

  1. ports.json parses and has the declared shape
     ({"inputs":[{name,type,required}], "outputs":[{name,type}]}).
  2. Every `type` named in ports.json exists in the type vocabulary
     (types.json — vendored from the orchestrator until that repo
     publishes a fetchable types.json; see ports/types notes).
  3. decide() actually reads every declared input name from `state`
     (no more, no less) and writes every declared output name under
     `output` (no more, no less).

(3) is split:
  - inputs  → STATIC: AST scan of organ.py for `state.get("<literal>")`
    reads. The set of literal keys must equal the declared input names.
    `context.*` keys are deliberately NOT ports (they are caller-side
    prior-state / dedup config the connection standard does not wire), so
    they are excluded.
  - outputs → RUNTIME: run decide() across representative states and
    union the top-level keys of `result["output"]`. That union must equal
    the declared output names exactly. The envelope keys `rationale` /
    `self_metric` are NOT ports and are excluded. Nested keys inside
    `output["actions"][i]` / `output["needs_approval"][i]` are NOT ports
    either — only the top-level output keys are wired.

This organ is single-operation (no `op` discriminator), so exact-match is
the correct invariant: every declared output is produced on every call and
no call produces an undeclared output.

Pure-stdlib, no pytest dependency, exits non-zero on any violation so
it can gate CI as a plain `python check_ports.py` step.
"""
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _fail(msg):
    print("FAIL: " + msg)
    sys.exit(1)


def _load_json(name):
    path = ROOT / name
    if not path.exists():
        _fail("%s is missing" % name)
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        _fail("%s is not valid JSON: %s" % (name, exc))


def _vocab(types_doc):
    if not isinstance(types_doc, dict) or "types" not in types_doc:
        _fail("types.json must be an object with a 'types' key")
    types = types_doc["types"]
    if not isinstance(types, dict) or not types:
        _fail("types.json 'types' must be a non-empty object")
    return set(types.keys())


def _state_get_keys(source):
    """Static set of literal keys read via `state.get("<key>")` in organ.py."""
    tree = ast.parse(source)
    keys = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "get"):
            continue
        obj = func.value
        if not (isinstance(obj, ast.Name) and obj.id == "state"):
            continue
        if not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            keys.add(first.value)
    return keys


def _runtime_output_keys():
    """Union of top-level `output` keys produced by decide() over reps."""
    sys.path.insert(0, str(ROOT))
    from organ import decide

    cases = [
        ({}, {}),                    # fail-safe / empty snapshot
        ({"deployments": []}, {}),   # empty list
    ]
    samples_dir = ROOT / "samples"
    for sample_path in sorted(samples_dir.glob("*.json")):
        sample = json.loads(sample_path.read_text())
        cases.append((sample.get("state") or {}, sample.get("context") or {}))
    # Synthetic: a clean NEEDS_APPROVAL + a QUEUED sibling, deduped + not.
    needy = {"deployments": [
        {"id": "d1", "status": "NEEDS_APPROVAL", "createdAt": "t",
         "meta": {"commitMessage": "m", "commitAuthor": "a", "branch": "main"},
         "service": {"id": "s1", "name": "web"}},
        {"id": "q1", "status": "QUEUED", "service": {"id": "s1", "name": "web"}},
    ]}
    cases.append((needy, {}))
    cases.append((needy, {"surfaced_correlation_ids": ["d1"]}))
    # Synthetic: malformed node missing id (skipped) — still produces all keys.
    cases.append(({"deployments": [{"status": "NEEDS_APPROVAL"}]}, {}))

    keys = set()
    for state, context in cases:
        result = decide(state, context)
        out = result.get("output")
        if not isinstance(out, dict):
            _fail("decide() returned a non-dict 'output' for state=%r" % (state,))
        keys |= set(out.keys())
    return keys


def main():
    ports = _load_json("ports.json")
    vocab = _vocab(_load_json("types.json"))

    if not isinstance(ports, dict):
        _fail("ports.json must be a JSON object")
    for section in ("inputs", "outputs"):
        if section not in ports or not isinstance(ports[section], list):
            _fail("ports.json must have a list '%s'" % section)

    declared_inputs = set()
    for i, port in enumerate(ports["inputs"]):
        if not isinstance(port, dict):
            _fail("inputs[%d] is not an object" % i)
        for key in ("name", "type", "required"):
            if key not in port:
                _fail("inputs[%d] missing '%s'" % (i, key))
        if not isinstance(port["name"], str) or not port["name"]:
            _fail("inputs[%d].name must be a non-empty string" % i)
        if not isinstance(port["required"], bool):
            _fail("inputs[%d].required must be a boolean" % i)
        if port["type"] not in vocab:
            _fail("inputs[%d] type '%s' not in type vocabulary %s"
                  % (i, port["type"], sorted(vocab)))
        if port["name"] in declared_inputs:
            _fail("inputs has duplicate name '%s'" % port["name"])
        declared_inputs.add(port["name"])

    declared_outputs = set()
    for i, port in enumerate(ports["outputs"]):
        if not isinstance(port, dict):
            _fail("outputs[%d] is not an object" % i)
        for key in ("name", "type"):
            if key not in port:
                _fail("outputs[%d] missing '%s'" % (i, key))
        if not isinstance(port["name"], str) or not port["name"]:
            _fail("outputs[%d].name must be a non-empty string" % i)
        if port["type"] not in vocab:
            _fail("outputs[%d] type '%s' not in type vocabulary %s"
                  % (i, port["type"], sorted(vocab)))
        if port["name"] in declared_outputs:
            _fail("outputs has duplicate name '%s'" % port["name"])
        declared_outputs.add(port["name"])

    # (3a) inputs declared == state keys actually read (static).
    read_keys = _state_get_keys((ROOT / "organ.py").read_text())
    if declared_inputs != read_keys:
        missing = read_keys - declared_inputs
        extra = declared_inputs - read_keys
        parts = []
        if missing:
            parts.append("read by decide() but not declared: %s" % sorted(missing))
        if extra:
            parts.append("declared but never read from state: %s" % sorted(extra))
        _fail("input ports do not match state.get() reads — " + "; ".join(parts))

    # (3b) outputs declared == output keys actually written (runtime).
    written_keys = _runtime_output_keys()
    if declared_outputs != written_keys:
        missing = written_keys - declared_outputs
        extra = declared_outputs - written_keys
        parts = []
        if missing:
            parts.append("written under output but not declared: %s" % sorted(missing))
        if extra:
            parts.append("declared but never written: %s" % sorted(extra))
        _fail("output ports do not match decide() output keys — " + "; ".join(parts))

    print("ports.json conformance OK")
    print("  inputs  (%d): %s" % (len(declared_inputs), sorted(declared_inputs)))
    print("  outputs (%d): %s" % (len(declared_outputs), sorted(declared_outputs)))
    print("  type vocabulary: %s" % sorted(vocab))


if __name__ == "__main__":
    main()
