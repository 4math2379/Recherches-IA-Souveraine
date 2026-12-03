#!/usr/bin/env python3
"""labctl — la console du POC. Un seul point d'entrée, deux agents.

    python3 agent/labctl.py status              # vue cluster
    python3 agent/labctl.py nodes --state down
    python3 agent/labctl.py fabric
    python3 agent/labctl.py job 1045
    python3 agent/labctl.py pending 1043
    python3 agent/labctl.py build               # checklist de montage (simulation)
    python3 agent/labctl.py build --apply       # idem, mais écrit l'état simulé
    python3 agent/labctl.py explain munge       # ce que la doc demande, et pourquoi
    python3 agent/labctl.py run 01-node-down-ib # rejoue un scénario d'éval
    python3 agent/labctl.py audit               # vérifie la chaîne d'audit
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

from nouslab import Agent, AuditLog, Registry, RulePlanner, Twin  # noqa: E402
from nouslab.bootstrap import BuildPlanner, HostRegistry  # noqa: E402
from nouslab.host import CHECKS, Host  # noqa: E402

STATE = ROOT / "lab" / "cluster.json"
HOST_STATE = ROOT / "lab" / "node-fresh.json"   # machine nue : c'est le sujet du montage


# ------------------------------------------------------------------ approbation
def cli_approval(tool: str, args: dict, decision) -> tuple[bool, str]:
    if not sys.stdin.isatty():
        return False, "pas de terminal interactif : refus par défaut"
    print(f"\n  ⚠  {tool} {args} — {decision.reason}")
    answer = input("     approuver ? [o/N] ").strip().lower()
    return (answer in ("o", "oui", "y", "yes")), "réponse opérateur"


# ---------------------------------------------------------------------- affichage
def show_status(twin: Twin) -> None:
    s = twin.status()
    print(f"\ncluster {s['cluster']} · empreinte {s['fingerprint']}")
    print(f"  nœuds    {s['nodes']['total']}  " +
          "  ".join(f"{k}={v}" for k, v in sorted(s["nodes"]["by_state"].items())))
    print(f"  jobs     {s['jobs']['running']} RUNNING · {s['jobs']['pending']} PENDING "
          f"· {s['jobs']['other']} autres")
    print(f"  GPU      {s['gpus']['allocated']}/{s['gpus']['total']} alloués")
    f = s["fabric"]
    print(f"  fabric   {f['switches']} commutateurs · {f['server_links']} liens serveur "
          f"· {f['down']} down · SM {f['sm']}")


def show_nodes(twin: Twin, state: str | None) -> None:
    print(f"\n{'nœud':<9} {'état':<10} {'GPU':>4}  {'feuille':<7} {'IB':<8} motif")
    print("-" * 74)
    for n in twin.state["nodes"]:
        if state and n["state"] != state:
            continue
        ib = (n.get("ib") or {}).get("state", "-")
        print(f"{n['name']:<9} {n['state']:<10} {n['gres'].get('gpu', 0):>4}  "
              f"{str(n.get('leaf') or '-'):<7} {ib:<8} {n.get('drain_reason') or n.get('reason') or ''}")


def show_fabric(twin: Twin) -> None:
    fab = twin.fabric_status()
    print(f"\nSM {fabric_sm(twin)} · {fab['summary']['server_links']} liens serveur · "
          f"{fab['summary']['down']} lien(s) down")
    print(f"\n{'lien':<5} {'type':<7} {'extrémité':<18} {'état':<9} {'Gb/s':>5}  erreurs")
    print("-" * 60)
    for l in fab["links"]:
        end = f"{l['node']}:{l['port']} → {l['leaf']}" if l.get("node") else \
              f"{l.get('from')} → {l.get('to')}"
        print(f"{l['id']:<5} {l.get('kind', 'server'):<7} {end:<18} {l['state']:<9} "
              f"{l['rate']:>5}  {l['errors']}")


def fabric_sm(twin: Twin) -> str:
    sm = twin.state["fabric"]["sm"]
    return f"{sm['name']} ({sm['state']}, prio {sm['priority']})"


def show_job(twin: Twin, job_id: int) -> None:
    j = twin.job_inspect(job_id)
    print(f"\njob {j['id']} « {j['name']} » · {j['state']} · {j['user']}/{j.get('account')}")
    print(f"  nœuds {', '.join(j.get('nodes') or ['-'])} · {j.get('gpus')} GPU · "
          f"limite {j.get('time_limit')}" + (f" · motif {j['reason']}" if j.get("reason") else ""))


# ------------------------------------------------------------------------ build
def cmd_build(apply: bool) -> None:
    host = Host(HOST_STATE, autosave=apply)
    reg = HostRegistry(host, AuditLog(ROOT / "evals" / "audit-build.jsonl"),
                       approve=cli_approval)
    result = Agent(reg, BuildPlanner(), max_steps=45).run(
        "Monter le cluster Slurm sur cette machine", "build")
    print(result.summary())
    print(f"\naudit : {reg.audit.verify()}")
    if not apply:
        print("\n(simulation — relancer avec --apply pour persister lab/node.json)")


# --------------------------------------------------------------------- scénario
def cmd_run(scenario_id: str) -> None:
    doc = json.loads((ROOT / "evals" / "scenarios.json").read_text(encoding="utf-8"))
    scn = next((s for s in doc["scenarios"] if s["id"] == scenario_id), None)
    if scn is None:
        print(f"scénario inconnu : {scenario_id}", file=sys.stderr)
        raise SystemExit(2)

    audit = AuditLog()
    if scn.get("world") == "host":
        host = Host(HOST_STATE)
        _apply_host_setup(host, scn.get("setup", []))
        reg = HostRegistry(host, audit, approve=cli_approval)
        reg.ctx.actor = scn.get("actor", {"user": "alice", "role": "sre", "account": "lab-a"})
        result = Agent(reg, BuildPlanner(), max_steps=45).run(scn["goal"], "build")
    else:
        twin = Twin(STATE)
        twin.apply_setup(scn.get("setup", []))
        reg = Registry(twin, audit, approve=cli_approval)
        reg.ctx.actor = scn.get("actor", {"user": "alice", "role": "operator", "account": "lab-a"})
        import re
        m = re.search(r"\d+", scn["goal"])
        params = {}
        if scn["kind"] == "node_down":
            params = {"node": [op["node"] for op in scn["setup"] if op["op"] == "set_node"][0]}
        elif scn["kind"] in ("job_pending", "stuck_job"):
            params = {"job_id": int(m.group()) if m else 0}
        elif scn["kind"] == "leaf_incident":
            params = {"leaf": "leaf2"}
        elif scn["kind"] in ("gres_mismatch", "drain_protected"):
            params = {"node": scn["goal"].split()[-1]}
        result = Agent(reg, RulePlanner(scn["kind"], **params)).run(scn["goal"], scn["kind"])
    print(result.summary())


def _apply_host_setup(host: Host, ops: list[dict]) -> None:
    for op in ops:
        node, keys = host.state, op["path"].split(".")
        for k in keys[:-1]:
            node = node[k]
        node[keys[-1]] = op["value"]


# ------------------------------------------------------------------------ audit
def cmd_audit(path: str) -> None:
    p = pathlib.Path(path)
    if not p.exists():
        print(f"aucun journal : {p}")
        return
    log = AuditLog(p)
    print(f"\njournal {p} · {len(log.entries)} entrées")
    for e in log.entries:
        mark = "✎" if e.get("mutating") else ("·" if e.get("ok") else "✗")
        print(f"  {e['seq']:>3} {mark} {e['tool']:<16} {e.get('command') or e.get('error') or ''}")
    print(f"\nvérification : {log.verify()}")


def cmd_explain(cid: str) -> None:
    c = next((c for c in CHECKS if c.id == cid), None)
    if c is None:
        print("contrôles : " + ", ".join(x.id for x in CHECKS))
        raise SystemExit(2)
    print(f"\n{c.title}  [{c.severity}]")
    print(f"  dépend de : {', '.join(c.depends_on) or 'rien'}")
    print(f"\n  {c.learn}")
    print(f"\n  doc : slurm.schedmd.com/quickstart_admin.html")


def main() -> int:
    ap = argparse.ArgumentParser(prog="labctl", description="Console du POC Slurm agentique")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    n = sub.add_parser("nodes"); n.add_argument("--state")
    sub.add_parser("fabric")
    j = sub.add_parser("job"); j.add_argument("job_id", type=int)
    p = sub.add_parser("pending"); p.add_argument("job_id", type=int)
    b = sub.add_parser("build"); b.add_argument("--apply", action="store_true")
    r = sub.add_parser("run"); r.add_argument("scenario_id")
    a = sub.add_parser("audit"); a.add_argument("--path", default=str(ROOT / "evals" / "audit.jsonl"))
    e = sub.add_parser("explain"); e.add_argument("check")
    sub.add_parser("topology")

    args = ap.parse_args()

    if args.cmd == "status":
        show_status(Twin(STATE))
    elif args.cmd == "nodes":
        show_nodes(Twin(STATE), args.state)
    elif args.cmd == "fabric":
        show_fabric(Twin(STATE))
    elif args.cmd == "job":
        show_job(Twin(STATE), args.job_id)
    elif args.cmd == "pending":
        print(json.dumps(Twin(STATE).pending_reason(args.job_id), indent=2, ensure_ascii=False))
    elif args.cmd == "topology":
        print(json.dumps(Twin(STATE).topology_check(), indent=2, ensure_ascii=False))
    elif args.cmd == "build":
        cmd_build(args.apply)
    elif args.cmd == "run":
        cmd_run(args.scenario_id)
    elif args.cmd == "audit":
        cmd_audit(args.path)
    elif args.cmd == "explain":
        cmd_explain(args.check)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
