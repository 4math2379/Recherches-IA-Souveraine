#!/usr/bin/env python3
"""Serveur MCP (stdio) : expose les outils de l'agent à un client MCP.

C'est la brique qui rend le POC « agentique » au sens outillage : n'importe quel
client MCP (Claude Code, un agent maison) peut piloter le cluster à travers la
surface d'outils, sans jamais obtenir de shell.

    python3 agent/mcp_server.py --world cluster
    python3 agent/mcp_server.py --world cluster --state /path/to/fabric.json
    {"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}
    {"jsonrpc":"2.0","id":2,"method":"tools/list"}
    {"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"get_cluster_status","arguments":{}}}

Tout appel est tracé dans le journal d'audit chaîné (evals/audit-mcp.jsonl).
Transport : un objet JSON par ligne sur stdin/stdout (spec MCP stdio).
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

from nouslab import AuditLog, Registry, Twin  # noqa: E402
from nouslab.bootstrap import HostRegistry  # noqa: E402
from nouslab.host import Host  # noqa: E402
from nouslab.live import LiveCluster  # noqa: E402

PROTOCOL = "2024-11-05"


def deny(tool, args, decision):
    """Pas d'approbateur dans un serveur headless : l'irréversible est refusé."""
    return False, "serveur MCP sans approbateur : action irréversible refusée"


def build_registry(world: str, state: str | None, backend: str = "twin",
                   allow_mutations: bool = False, execute: bool = False,
                   ib_host: str | None = None):
    audit = AuditLog(ROOT / "evals" / f"audit-mcp-{world}.jsonl")
    if world == "host":
        return HostRegistry(Host(state or ROOT / "lab" / "node-fresh.json"), audit,
                            approve=deny)
    if backend == "live":
        # Un serveur MCP headless n'a pas d'approbateur : les mutations restent
        # fermées à moins d'être explicitement ouvertes au lancement.
        cluster = LiveCluster(allow_mutations=allow_mutations,
                              dry_run=not execute, ib_host=ib_host,
                              protected_nodes=["login01"])
        return Registry(cluster, audit, approve=deny)
    return Registry(Twin(state or ROOT / "lab" / "cluster.json"), audit, approve=deny)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--world", choices=["cluster", "host"], default="cluster")
    ap.add_argument("--backend", choices=["twin", "live"], default="twin",
                    help="twin = jumeau (défaut) ; live = Slurm réel")
    ap.add_argument("--allow-mutations", action="store_true",
                    help="live : ouvrir les actions modifiantes (défaut : lecture seule)")
    ap.add_argument("--execute", action="store_true",
                    help="live : exécuter au lieu de seulement afficher la commande")
    ap.add_argument("--ib-host", default=None)
    ap.add_argument("--state", default=None)
    ap.add_argument("--actor", default="alice")
    args = ap.parse_args()

    reg = build_registry(args.world, args.state, args.backend,
                         args.allow_mutations, args.execute, args.ib_host)
    reg.ctx.actor = {"user": args.actor, "role": "operator", "account": "lab-a"}

    def reply(mid, payload):
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, **payload},
                                    ensure_ascii=False) + "\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            reply(None, {"error": {"code": -32700, "message": "JSON invalide"}})
            continue

        method, mid = req.get("method"), req.get("id")
        if method == "initialize":
            reply(mid, {"result": {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "nouslab", "version": "0.1.0"}}})
        elif method in ("notifications/initialized", "notifications/cancelled"):
            continue
        elif method == "ping":
            reply(mid, {"result": {}})
        elif method == "tools/list":
            reply(mid, {"result": {"tools": reg.tools_for_llm()}})
        elif method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name")
            if name not in reg.tools:
                reply(mid, {"error": {"code": -32602,
                                      "message": f"outil inconnu : {name}"}})
                continue
            result = reg.call(name, params.get("arguments") or {}, reg.ctx)
            reply(mid, {"result": {
                "content": [{"type": "text",
                             "text": json.dumps(result, indent=2, ensure_ascii=False)}],
                "isError": not result.get("ok", False)}})
        else:
            reply(mid, {"error": {"code": -32601, "message": f"méthode inconnue : {method}"}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
