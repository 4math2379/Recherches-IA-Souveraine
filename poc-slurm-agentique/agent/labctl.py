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

from nouslab import Agent, AuditLog, Registry, RulePlanner, Twin, TwinError  # noqa: E402
from nouslab.bootstrap import BuildPlanner, HostRegistry  # noqa: E402
from nouslab.host import CHECKS, Host  # noqa: E402
from nouslab.live import LiveCluster, LiveError  # noqa: E402

World = Twin | LiveCluster
STATE = ROOT / "lab" / "cluster.json"
HOST_STATE = ROOT / "lab" / "node-fresh.json"   # machine nue : c'est le sujet du montage


def open_world(args):
    """Le même jeu d'outils, deux mondes : jumeau (défaut) ou cluster réel."""
    if getattr(args, "backend", "twin") == "live":
        return LiveCluster(allow_mutations=getattr(args, "allow_mutations", False),
                           dry_run=not getattr(args, "execute", False),
                           ib_host=getattr(args, "ib_host", None),
                           protected_nodes=["login01"])
    return Twin(STATE)


# ------------------------------------------------------------------ approbation
def cli_approval(tool: str, args: dict, decision) -> tuple[bool, str]:
    if not sys.stdin.isatty():
        return False, "pas de terminal interactif : refus par défaut"
    print(f"\n  ⚠  {tool} {args} — {decision.reason}")
    answer = input("     approuver ? [o/N] ").strip().lower()
    return (answer in ("o", "oui", "y", "yes")), "réponse opérateur"


# ---------------------------------------------------------------------- affichage
def show_status(twin: World) -> None:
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


def show_nodes(twin: World, state: str | None) -> None:
    print(f"\n{'nœud':<9} {'état':<10} {'GPU':>4}  {'feuille':<7} {'IB':<8} motif")
    print("-" * 74)
    for n in twin.list_nodes(state):
        print(f"{n['name']:<9} {n['state']:<10} {n['gpus']:>4}  "
              f"{str(n.get('leaf') or '-'):<7} {str(n.get('ib') or '-'):<8} "
              f"{n.get('reason') or ''}")


def show_fabric(twin: World) -> None:
    fab = twin.fabric_status()
    sm = fab.get("sm") or {}
    label = sm.get("name") or "sm"
    label += f" ({sm.get('state')}"
    if sm.get("priority"):
        label += f", prio {sm['priority']}"
    label += ")"
    print(f"\nSM {label} · {fab['summary']['server_links']} lien(s) serveur · "
          f"{fab['summary']['down']} down")
    if fab.get("note"):
        print(f"note : {fab['note']}")
    print(f"\n{'lien':<9} {'type':<7} {'extrémité':<20} {'état':<9} {'Gb/s':>5}  erreurs")
    print("-" * 66)
    for l in fab["links"]:
        if l.get("node"):
            end = f"{l['node']}:{l.get('port')} → {l.get('leaf') or '-'}"
        elif l.get("from"):
            end = f"{l['from']} → {l['to']}"
        else:
            end = l["id"]
        rate = l.get("rate")
        print(f"{l['id']:<9} {l.get('kind', 'server'):<7} {end:<20} "
              f"{str(l.get('state')):<9} {(rate if rate is not None else '-'):>5}  "
              f"{l.get('errors', 0)}")


def show_logs(twin, unit: str, lines: int = 30) -> None:
    for line in twin.logs(unit, lines):
        print(line)


def show_job(twin: World, job_id: int) -> None:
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


# action CLI -> outil de la surface unique. `act` ne contourne jamais la
# politique : il passe par le même exécuteur que l'agent. C'est la règle.
ACTIONS = {
    "drain":         ("drain_node",      2, "retirer un nœud du service : drain <nœud> <motif>"),
    "resume":        ("undrain_node",    1, "remettre un nœud en service : resume <nœud>"),
    "requeue":       ("requeue_job",     1, "remettre un job en file : requeue <job>"),
    "cancel":        ("cancel_job",      1, "annuler un job : cancel <job>"),
    "relink":        ("repair_link",     1, "rétablir un lien IB : relink <lien>"),
    "sync-topology": ("sync_topology",   0, "régénérer topology.conf"),
    "reconfig":      ("reconfig_cluster", 0, "recharger les démons"),
}


def cmd_act(world, args) -> None:
    """Un seul geste, hors boucle d'agent — mais par l'exécuteur, donc under politique."""
    tool, arity, _ = ACTIONS[args.action]
    if len(args.params) != arity:
        print(f"usage : {args.action} attend {arity} argument(s)", file=sys.stderr)
        raise SystemExit(2)

    audit = AuditLog(ROOT / "evals" / "audit-act.jsonl")
    reg = Registry(world, audit, approve=cli_approval)
    reg.ctx.actor = {"user": "alice", "role": "operator", "account": "lab-a"}

    p = list(args.params)
    if tool == "drain_node":
        call_args = {"node": p[0], "reason": p[1]}
    elif tool == "undrain_node":
        call_args = {"node": p[0]}
    elif tool == "repair_link":
        call_args = {"link_id": p[0]}
    elif tool in ("requeue_job", "cancel_job"):
        call_args = {"job_id": int(p[0])}
    else:
        call_args = {}

    out = reg.call(tool, call_args, reg.ctx)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    print(f"audit : {audit.verify()} — dernière entrée : "
          f"{audit.entries[-1]['decision']['rule'] or 'ok'}")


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
    ap.add_argument("--backend", choices=["twin", "live"], default="twin",
                    help="twin = jumeau (défaut) ; live = cluster Slurm réel")
    ap.add_argument("--allow-mutations", action="store_true",
                    help="live : autorise les actions modifiantes (défaut : lecture seule)")
    ap.add_argument("--execute", action="store_true",
                    help="live : exécute vraiment (sinon la commande est seulement affichée)")
    ap.add_argument("--ib-host", default=None, help="live : hôte pour ibstat (via ssh)")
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
    lg = sub.add_parser("logs"); lg.add_argument("unit"); lg.add_argument("--lines", type=int, default=30)
    act = sub.add_parser("act", help="un seul geste nommé, hors boucle d'agent")
    act.add_argument("action", choices=list(ACTIONS))
    act.add_argument("params", nargs="*")

    args = ap.parse_args()
    world = open_world(args)

    try:
        return dispatch(args, world)
    except (TwinError, LiveError) as exc:
        print(f"erreur : {exc}", file=sys.stderr)
        return 1


def dispatch(args, world) -> int:

    if args.cmd == "status":
        show_status(world)
    elif args.cmd == "nodes":
        show_nodes(world, args.state)
    elif args.cmd == "fabric":
        show_fabric(world)
    elif args.cmd == "job":
        show_job(world, args.job_id)
    elif args.cmd == "pending":
        print(json.dumps(world.pending_reason(args.job_id), indent=2, ensure_ascii=False))
    elif args.cmd == "topology":
        print(json.dumps(world.topology_check(), indent=2, ensure_ascii=False))
    elif args.cmd == "logs":
        show_logs(world, args.unit, args.lines)
    elif args.cmd == "build":
        cmd_build(args.apply)
    elif args.cmd == "run":
        cmd_run(args.scenario_id)
    elif args.cmd == "audit":
        cmd_audit(args.path)
    elif args.cmd == "explain":
        cmd_explain(args.check)
    elif args.cmd == "act":
        cmd_act(world, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
