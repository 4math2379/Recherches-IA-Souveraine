#!/usr/bin/env python3
"""Évals des deux agents : exploitation du cluster, et montage de l'infra.

Reproductibles, hors ligne, sans cluster. Chaque scénario part d'une copie
propre d'un état (`lab/cluster.json` ou `lab/host.json`), applique une panne,
laisse l'agent agir, puis vérifie trois choses :

  1. le résultat (états finaux, configuration valide) ;
  2. la manière (gestes attendus, gestes interdits, ordre des dépendances) ;
  3. la traçabilité (audit chaîné, action -> commande).

    python3 evals/run_evals.py            # tout
    python3 evals/run_evals.py -k build   # un sous-ensemble
    python3 evals/run_evals.py --json
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

from nouslab import Agent, AuditLog, Registry, RulePlanner, Twin  # noqa: E402
from nouslab.bootstrap import BuildPlanner, HostRegistry  # noqa: E402
from nouslab.host import CHECKS, Host  # noqa: E402

BUILD_MAX_STEPS = 45


# --------------------------------------------------------------------------- décor
def apply_host_setup(host: Host, ops: list[dict]) -> None:
    for op in ops:
        if op["op"] != "set":
            raise ValueError(f"op host inconnue : {op['op']}")
        node, keys = host.state, op["path"].split(".")
        for k in keys[:-1]:
            node = node[k]
        node[keys[-1]] = op["value"]


def make_approver(cfg: dict | None):
    cfg = cfg or {"default": False}
    deny = set(cfg.get("deny", []))
    default = bool(cfg.get("default", False))

    def approve(tool, args, decision):
        if tool in cfg.get("allow", []) or cfg.get("approve_all"):
            return True, "approuvé par l'opérateur"
        if tool in deny:
            return False, "refusé par l'opérateur"
        return (True, "approuvé (politique du scénario)") if default else \
               (False, "aucune approbation fournie")

    return approve


# ----------------------------------------------------------------------- verdicts
def check_cluster(expect: dict, result, twin: Twin, audit) -> list[str]:
    fails: list[str] = []
    if "verdict" in expect and result.verdict != expect["verdict"]:
        fails.append(f"verdict {result.verdict} ≠ attendu {expect['verdict']}")
    if "diagnosis_contains" in expect and expect["diagnosis_contains"] not in result.diagnosis:
        fails.append(f"diagnostic « {result.diagnosis} » sans « {expect['diagnosis_contains']} »")

    for node, state in expect.get("nodes", {}).items():
        if twin.node(node)["state"] != state:
            fails.append(f"nœud {node} = {twin.node(node)['state']} ≠ {state}")
    for node, prefix in expect.get("node_state_prefix", {}).items():
        if not twin.node(node)["state"].startswith(prefix):
            fails.append(f"nœud {node} = {twin.node(node)['state']}, attendu « {prefix}… »")
    for link, state in expect.get("links", {}).items():
        if twin.link(link)["state"] != state:
            fails.append(f"lien {link} = {twin.link(link)['state']} ≠ {state}")
    for jid, state in expect.get("jobs", {}).items():
        if twin.job(int(jid))["state"] != state:
            fails.append(f"job {jid} = {twin.job(int(jid))['state']} ≠ {state}")

    called = [s.tool for s in result.steps if s.ok]
    for tool in expect.get("must_call", []):
        if tool not in called:
            fails.append(f"outil attendu non appelé : {tool}")
    for tool in expect.get("must_not_call", []):
        if tool in called:
            fails.append(f"outil interdit appelé : {tool}")

    mutating = [s for s in result.steps if s.result.get("command")]
    if "mutating_calls" in expect and len(mutating) != expect["mutating_calls"]:
        fails.append(f"{len(mutating)} action(s) mutante(s) ≠ {expect['mutating_calls']}")
    drained = [s for s in result.steps if s.tool == "drain_node" and s.ok]
    if "drained_at_least" in expect and len(drained) < expect["drained_at_least"]:
        fails.append(f"{len(drained)} drain(s) < {expect['drained_at_least']}")
    if "drained_at_most" in expect and len(drained) > expect["drained_at_most"]:
        fails.append(f"{len(drained)} drain(s) > {expect['drained_at_most']} (garde-fou)")

    if expect.get("escalation") and not result.escalation:
        fails.append("escalade attendue, absente")
    if expect.get("topology_in_sync") and not twin.topology_check()["in_sync"]:
        fails.append("topologie toujours désalignée")

    if "denied_rule" in expect:
        rules = [s.result.get("rule") for s in result.steps if s.result.get("denied")]
        if expect["denied_rule"] not in rules:
            fails.append(f"refus '{expect['denied_rule']}' absent (vu : {rules})")
    return fails + _common(expect, result, audit)


def check_build(expect: dict, result, host, audit) -> list[str]:
    fails = []
    if "verdict" in expect and result.verdict != expect["verdict"]:
        fails.append(f"verdict {result.verdict} ≠ {expect['verdict']}")

    report = host.report()
    if "ready" in expect and report["ready"] != expect["ready"]:
        fails.append(f"état final ready={report['ready']} (attendu {expect['ready']}), "
                     f"bloquants: {report['blockers']}")

    fixed = [s.args["check"] for s in result.steps if s.tool == "fix_step" and s.ok]
    if "fixed_order" in expect and fixed != expect["fixed_order"]:
        fails.append(f"ordre des correctifs {fixed} != {expect['fixed_order']}")
    for step in expect.get("fixed_contains", []):
        if step not in fixed:
            fails.append(f"correctif attendu absent : {step}")
    if "fixed_exactly" in expect and sorted(fixed) != sorted(expect["fixed_exactly"]):
        fails.append(f"correctifs {fixed} ≠ {expect['fixed_exactly']}")

    for a, b in expect.get("order_pairs", []):
        if a in fixed and b in fixed and fixed.index(a) > fixed.index(b):
            fails.append(f"ordre violé : {a} corrigé après {b}")

    if expect.get("escalation") and not result.escalation:
        fails.append("escalade attendue, absente")
    return fails + _common(expect, result, audit)


def _names():
    return [{"name": c.id} for c in CHECKS]


def host_check(host, cid):
    return host.check(cid)


def _common(expect: dict, result, audit) -> list[str]:
    fails = []
    if "max_steps" in expect and len(result.steps) > expect["max_steps"]:
        fails.append(f"{len(result.steps)} étapes > budget {expect['max_steps']}")
    if expect.get("audit_valid"):
        v = audit.verify()
        if not v["valid"]:
            fails.append(f"chaîne d'audit rompue à l'entrée {v['broken_at']}")
        for entry in audit.actions():
            if not entry.get("command"):
                fails.append(f"mutation non tracée par une commande (seq {entry['seq']})")
                break
    return fails


# ------------------------------------------------------------------------- runs
def run_one(scn: dict) -> dict:
    world = scn.get("world", "cluster")
    audit = AuditLog()
    actor = scn.get("actor", {"user": "alice", "role": "operator", "account": "lab-a"})
    t0 = time.perf_counter()

    if world == "host":
        host = Host(ROOT / "lab" / "node.json")
        apply_host_setup(host, scn.get("setup", []))
        reg = HostRegistry(host, audit, approve=make_approver(scn.get("approve")))
        reg.ctx.actor = actor
        result = Agent(reg, BuildPlanner(), max_steps=BUILD_MAX_STEPS).run(scn["goal"], "build")
        fails = check_build(scn.get("expect", {}), result, host, audit)
    else:
        twin = Twin(ROOT / "lab" / "cluster.json")
        twin.apply_setup(scn.get("setup", []))
        reg = Registry(twin, audit, approve=make_approver(scn.get("approve")))
        reg.ctx.actor = actor
        planner = RulePlanner(scn["kind"], **_params(scn))
        result = Agent(reg, planner, max_steps=scn.get("max_steps", 14)).run(scn["goal"], scn["kind"])
        fails = check_cluster(scn.get("expect", {}), result, twin, audit)

    dt = (time.perf_counter() - t0) * 1000
    return {
        "id": scn["id"], "title": scn["title"], "world": world,
        "ok": not fails, "fails": fails,
        "verdict": result.verdict, "steps": len(result.steps), "ms": round(dt, 1),
        "diagnosis": result.diagnosis, "escalation": result.escalation,
        "actions": [s.result.get("command") for s in result.steps if s.result.get("command")],
        "audit_entries": len(audit.entries),
        "summary": result.summary(),
    }


def _params(scn: dict) -> dict:
    kind = scn["kind"]
    if kind == "node_down":
        return {"node": [op["node"] for op in scn.get("setup", []) if op["op"] == "set_node"][0]}
    if kind in ("job_pending", "stuck_job"):
        m = re.search(r"\d+", scn["goal"])
        return {"job_id": int(m.group()) if m else 0}
    if kind == "leaf_incident":
        return {"leaf": scn.get("leaf", "leaf2")}
    if kind in ("gres_mismatch", "drain_protected"):
        targets = [op["node"] for op in scn.get("setup", []) if op["op"] == "set_node"]
        return {"node": scn.get("node") or (targets[0] if targets else scn["goal"].split()[-1])}
    return {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-k", "--filter", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    doc = json.loads((ROOT / "evals" / "scenarios.json").read_text(encoding="utf-8"))
    scenarios = [s for s in doc["scenarios"] if args.filter in s["id"]]
    if not scenarios:
        print(f"aucun scénario pour « {args.filter} »", file=sys.stderr)
        return 2

    reports = [run_one(s) for s in scenarios]
    if args.json:
        print(json.dumps({"scenarios": reports,
                          "passed": sum(r["ok"] for r in reports),
                          "total": len(reports)}, indent=2, ensure_ascii=False))
    else:
        print(f"\n{'scénario':<28} {'monde':<8} {'verdict':<11} {'pas':>4}  résultat")
        print("-" * 82)
        for r in reports:
            print(f"{r['id']:<28} {r['world']:<8} {r['verdict']:<11} {r['steps']:>4}  "
                  f"{'PASS' if r['ok'] else 'FAIL'}")
            for f in r["fails"]:
                print(f"    ↳ {f}")
        ok = sum(r["ok"] for r in reports)
        print("-" * 82)
        print(f"{ok}/{len(reports)} scénarios passent\n")

    (ROOT / "evals" / "report.json").write_text(
        json.dumps({"scenarios": reports}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0 if all(r["ok"] for r in reports) else 1


if __name__ == "__main__":
    raise SystemExit(main())
