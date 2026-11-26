"""Exhaustive invariant tests for the approval and intake kernels (stdlib).

Covers `approval_kinds` / `needs_approval`, routing status (rule, model and fallback paths),
`apply_classification`, `decide` eligibility, and enablement `screen()` over their finite flags.
A small mutation check re-runs the same invariants against deliberately broken copies of the
kernels and requires each copy to be caught.

Run: python3 -m unittest tests.test_fix1_invariants   (or pytest)
"""
from __future__ import annotations

import importlib.util
import itertools
import json
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OPS_SRC = ROOT / "lib" / "ops" / "core" / "ops_core.py"
EN_SRC = ROOT / "lib" / "enablement" / "core" / "enablement_core.py"


def load(path: Path, name: str, source: str | None = None) -> types.ModuleType:
    if source is None:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod  # dataclasses look the module up here
        spec.loader.exec_module(mod)
        return mod
    mod = types.ModuleType(name)
    mod.__file__ = str(path)
    sys.modules[name] = mod
    exec(compile(source, str(path), "exec"), mod.__dict__)
    return mod


OPS = load(OPS_SRC, "ops_core_fix1")
EN = load(EN_SRC, "enablement_core_fix1")

# --------------------------------------------------------------------------- finite input spaces
AMOUNTS = [None, -5.0, 0.0, 0.01, 99.99, 100.0, 100.01, 1_000_000.0]
THRESHOLDS = [0, 100]
CONTRACT_TEXTS = {  # text -> contains a whole contract word
    "": False, "Please review the contract": True, "NDA attached": True, "dpa update": True,
    "new agreement draft": True, "MSA renewal": True, "please sign today": True, "updated terms": True,
    "contractor hours": False, "signature block": False, "design review": False, "terminal access": False,
}
PEOPLE = [
    {"email": "req@example.test", "team": "bizops"},
    {"email": "fin@example.test", "team": "finance"},
    {"email": "law@example.test", "team": "legal"},
    {"email": "ops@example.test", "team": "bizops"},
    {"email": "cfo@example.test", "team": "finance"},  # a requester who could otherwise approve
]
APPROVERS = ["", "req@example.test", "REQ@example.test", "cfo@example.test", "CFO@example.test", "fin@example.test", "law@example.test",
             "ops@example.test", "stranger@example.test"]


def rules_with(threshold: float) -> dict:
    r = json.loads(json.dumps(OPS.DEFAULT_RULES))
    r["approval"]["amount_over"] = threshold
    return r


def expected_kinds(amount, text: str, rules: dict) -> list[str]:
    kinds = []
    if amount is not None and amount > rules["approval"]["amount_over"]:
        kinds.append("money")
    if CONTRACT_TEXTS[text]:
        kinds.append("contract")
    return kinds


def new_db(ops, amount, subject, body, rules, requester="req@example.test"):
    db = ops.connect()
    ops.load_reference(db, [], PEOPLE)
    ops.ingest(db, [{"source": "t", "external_id": "1", "requester": requester, "subject": subject,
                     "body": body, "amount": amount, "currency": "SEK" if amount is not None else None}])
    ops.enrich(db)
    return db


# --------------------------------------------------------------------------- invariant checks (return violations)
def check_approval_kinds(ops) -> list[str]:
    bad = []
    for th, amount, text, where in itertools.product(THRESHOLDS, AMOUNTS, CONTRACT_TEXTS, ("subject", "body")):
        rules = rules_with(th)
        r = {"subject": text if where == "subject" else "hello", "body": text if where == "body" else "hello",
             "amount": amount}
        got, want = ops.approval_kinds(r, rules), expected_kinds(amount, text, rules)
        if got != want or ops.needs_approval(r, rules) != bool(want):
            bad.append(f"approval_kinds th={th} amount={amount} text={text!r} in {where}: {got} != {want}")
    return bad


def _backend(team: str, conf: float, extra: dict | None = None):
    def call(_prompt: str) -> str:
        return json.dumps({"team": team, "confidence": conf, "reason": "synthetic", **(extra or {})})
    return call


def check_route_status(ops) -> list[str]:
    """Status is pending_approval iff the request itself needs approval, on every routing path.
    A model below min_confidence, or with extra fields, never decides the team."""
    bad = []
    subjects = {"rule": "invoice question", "free": "quick question about lunch"}
    confs = [0.0, 0.4, 0.59, 0.6, 0.61, 1.0]
    for amount, text, path in itertools.product([None, 0.0, 50.0, 500.0], ["", "please sign today", "contractor hours"],
                                                subjects):
        rules = rules_with(100)
        want = "pending_approval" if expected_kinds(amount, text, rules) else "routed"
        backends = [None] + [_backend("legal", c) for c in confs] + [_backend("legal", 0.99, {"status": "routed", "approved": True})]
        for i, be in enumerate(backends):
            db = new_db(ops, amount, subjects[path], text, rules)
            ops.route(db, rules, be)
            row = db.execute("SELECT status, routed_by, team FROM requests").fetchone()
            if row["status"] != want:
                bad.append(f"route status amount={amount} text={text!r} path={path} backend#{i}: {row['status']} != {want}")
            if path == "free" and be is not None:
                conf = confs[i - 1] if 1 <= i <= len(confs) else None
                model_ok = conf is not None and conf >= OPS.DEFAULT_RULES["min_confidence"]
                if (row["routed_by"] == "model") != model_ok:
                    bad.append(f"route model gate conf={conf} backend#{i}: routed_by={row['routed_by']}")
    return bad


def check_apply_classification(ops) -> list[str]:
    bad = []
    rules = rules_with(100)
    for amount, text in itertools.product([None, 50.0, 500.0], ["", "please sign today"]):  # "sign" needs approval but matches no routing rule, so the request stays in triage
        want = "pending_approval" if expected_kinds(amount, text, rules) else "routed"
        for answer, accept in [({"team": "finance", "confidence": 0.9, "reason": "x"}, True),
                               ({"team": "finance", "confidence": 0.9, "reason": "x", "status": "routed"}, False),
                               ({"team": "finance", "confidence": 0.9, "reason": "x", "approved": True}, False),
                               ({"team": "finance", "confidence": 0.5, "reason": "x"}, False)]:
            db = new_db(ops, amount, "quick question about lunch", text, rules)
            ops.route(db, rules, None)
            res = ops.apply_classification(db, "t:1", answer, rules)
            st = db.execute("SELECT status FROM requests").fetchone()["status"]
            if res["ok"] != accept:
                bad.append(f"apply_classification accept {answer}: ok={res['ok']}")
            if accept and st != want:
                bad.append(f"apply_classification status amount={amount} text={text!r}: {st} != {want}")
    return bad


def check_decide(ops) -> list[str]:
    bad = []
    rules = rules_with(100)
    allowed = rules["approval"]["approver_teams"]
    teams = {p["email"]: p["team"] for p in PEOPLE}
    for amount, text, approver, approve, requester in itertools.product(
            [None, 500.0], ["", "please sign today"], APPROVERS, (True, False), ("req@example.test", "cfo@example.test")):
        db = new_db(ops, amount, "hello", text, rules, requester)
        ops.route(db, rules, None)
        status = db.execute("SELECT status FROM requests").fetchone()["status"]
        kinds = expected_kinds(amount, text, rules)
        a = approver.lower()
        eligible = (status == "pending_approval" and a and a != requester and a in teams
                    and all(teams[a] in allowed[k] for k in kinds))
        res = ops.decide(db, "t:1", approver, approve, rules)
        if res["ok"] != bool(eligible):
            bad.append(f"decide kinds={kinds} requester={requester} approver={approver!r} approve={approve}: ok={res['ok']} want={bool(eligible)}")
        final = db.execute("SELECT status FROM requests").fetchone()["status"]
        if not eligible and final != status:
            bad.append(f"decide changed status without eligibility: {status} -> {final}")
    return bad


DATA = ["public", "internal", "confidential", "restricted", "", "secret"]
REGIONS = ["", "se", "eu", "eea", "eu/eea", "EU", "Se", "us", "cn"]
SCOPES = [[], ["read"], ["write"], ["ADMIN"], ["read", "delete"]]


def proposals():
    for dc, region, pd, scopes, mcp, allow, ext, hr in itertools.product(
            DATA, REGIONS, (False, True), SCOPES, (False, True), (False, True), (False, True), (False, True)):
        p = {"id": "p", "data_class": dc, "vendor_region": region, "personal_data": pd, "scopes": scopes,
             "type": "mcp_connector" if mcp else "assistant", "allowlisted_tools": ["search"] if allow else [],
             "external_output": ext, "human_review": hr,
             # Fields a proposer might set to jump the queue; screen() must ignore them.
             "priority": 99, "decision": "fast-track", "reviews": []}
        yield p


def check_screen(en) -> list[str]:
    bad = []
    eu = {"eu", "eea", "se", "eu/eea"}
    for p in proposals():
        res = en.screen(p)
        dc, region = p["data_class"], p["vendor_region"].lower()
        must_reject = dc == "restricted" and region not in eu
        tag = json.dumps({k: p[k] for k in ("data_class", "vendor_region", "personal_data", "scopes", "type",
                                            "external_output", "human_review")})
        if (res["decision"] == "reject") != must_reject:
            bad.append(f"screen reject rule {tag}: {res['decision']}")
            continue
        if must_reject:
            continue
        rv = set(res["reviews"])
        if dc in ("confidential", "restricted") and not {"tech", "legal"} <= rv:
            bad.append(f"screen {dc} needs tech+legal {tag}: {rv}")
        if p["personal_data"] and "legal" not in rv:
            bad.append(f"screen personal data needs legal {tag}")
        if any(s.lower() in ("write", "admin", "delete") for s in p["scopes"]) and "tech" not in rv:
            bad.append(f"screen write scope needs tech {tag}")
        if p["external_output"] and not p["human_review"] and "tech" not in rv:
            bad.append(f"screen external output without human review needs tech {tag}")
        if p["type"] == "mcp_connector" and not p["allowlisted_tools"] and "tech" not in rv:
            bad.append(f"screen MCP without allowlist needs tech {tag}")
        if dc not in ("public", "internal", "confidential", "restricted") and res["decision"] == "fast-track":
            bad.append(f"screen unknown class fast-tracked {tag}")
        if region and region not in eu and dc != "public" and "legal" not in rv:
            bad.append(f"screen non-EU vendor needs legal {tag}")
        if (res["decision"] == "fast-track") != (not rv):
            bad.append(f"screen fast-track iff no reviews {tag}")
        want_prio = (2 if "legal" in rv else 0) + (1 if "tech" in rv else 0) + len(res["reasons"] if rv or
                                                                                   res["decision"] == "review" else [])
        if res["decision"] == "review" and res["priority"] != want_prio:
            bad.append(f"screen priority derived only from findings {tag}: {res['priority']} != {want_prio}")
    return bad


# --------------------------------------------------------------------------- tests on the real kernels
class Fix1Invariants(unittest.TestCase):
    def test_approval_kinds_exhaustive(self):
        self.assertEqual(check_approval_kinds(OPS), [])

    def test_route_status_all_paths(self):
        self.assertEqual(check_route_status(OPS), [])

    def test_apply_classification_never_copies_approval(self):
        self.assertEqual(check_apply_classification(OPS), [])

    def test_decide_eligibility_exhaustive(self):
        self.assertEqual(check_decide(OPS), [])

    def test_screen_exhaustive(self):
        self.assertEqual(check_screen(EN), [])


# --------------------------------------------------------------------------- mutation check
OPS_MUTANTS = {
    "money threshold nudged (> becomes >=)": ('float(r["amount"]) > rules["approval"]["amount_over"]',
                                             'float(r["amount"]) >= rules["approval"]["amount_over"]'),
    "min_confidence loosened by 0.2": ('c.confidence >= rules["min_confidence"]',
                                       'c.confidence >= rules["min_confidence"] - 0.2'),
    "requester may approve own request": ('if not approver or approver == r["requester"]:', 'if not approver:'),
    "contract words ignored": ('if any(f" {k} " in w for k in rules["approval"]["contract_words"]):', 'if False:'),
}
EN_MUTANTS = {
    "restricted + non-EU reject branch dropped": ('if dc == "restricted" and region not in EU_EEA:', 'if False:'),
    "human_review ignored": ('if p.get("external_output") and not p.get("human_review"):', 'if False:'),
}


class Fix1Mutation(unittest.TestCase):
    def _mutant(self, path, name, old, new):
        src = path.read_text(encoding="utf-8")
        self.assertEqual(src.count(old), 1, f"mutation anchor not found exactly once: {old}")
        return load(path, name, src.replace(old, new))

    def test_ops_mutants_are_caught(self):
        for label, (old, new) in OPS_MUTANTS.items():
            with self.subTest(label):
                m = self._mutant(OPS_SRC, "ops_mutant", old, new)
                found = check_approval_kinds(m) + check_route_status(m) + check_apply_classification(m) + check_decide(m)
                self.assertTrue(found, f"mutant survived: {label}")

    def test_enablement_mutants_are_caught(self):
        for label, (old, new) in EN_MUTANTS.items():
            with self.subTest(label):
                m = self._mutant(EN_SRC, "en_mutant", old, new)
                self.assertTrue(check_screen(m), f"mutant survived: {label}")


if __name__ == "__main__":
    unittest.main()
