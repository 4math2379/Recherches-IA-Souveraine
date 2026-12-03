"""Surface d'outils de l'agent : la seule voie par laquelle il peut agir.

Un outil = une action nommée, paramétrée, validée. Il n'y a **pas** de shell
libre : un agent qui peut taper `scontrol update NodeName=all ...` est un
incident en puissance. Chaque outil porte la commande Slurm/IB équivalente,
ce qui sert aussi de support pédagogique : on lit ce que l'agent fait.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable

from .policy import Policy, RunContext
from .twin import Twin, TwinError


@dataclass
class ToolSpec:
    name: str
    summary: str
    params: dict
    mutating: bool
    handler: Callable
    command: str = ""
    protected: bool = False

    def schema(self) -> dict:
        props, required = {}, []
        for pname, p in self.params.items():
            prop = {"type": p.get("type", "string"), "description": p.get("desc", "")}
            if "enum" in p:
                prop["enum"] = p["enum"]
            props[pname] = prop
            if p.get("required"):
                required.append(pname)
        return {"type": "object", "properties": props, "required": required,
                "additionalProperties": False}


class Registry:
    def __init__(self, twin, audit, policy: Policy | None = None,
                 approve: Callable | None = None):
        self.twin: Twin = twin
        self.audit = audit
        self.policy = policy or Policy()
        self.approve = approve or (lambda *a, **k: (False, "aucun approbateur"))
        self.ctx = RunContext()
        self.tools: dict[str, ToolSpec] = {}
        self._register_all()

    # ---------------------------------------------------------------- inventaire
    def specs(self) -> list[dict]:
        return [{"name": t.name, "description": t.summary, "input_schema": t.schema(),
                 "mutating": t.mutating} for t in self.tools.values()]

    def tools_for_llm(self) -> list[dict]:
        return [{"type": "function",
                 "function": {"name": t.name, "description": t.summary,
                              "parameters": t.schema()}}
                for t in self.tools.values()]

    # ------------------------------------------------------------------- appel
    def call(self, name: str, args: dict | None, ctx: RunContext) -> dict:
        args = dict(args or {})
        spec = self.tools.get(name)
        if spec is None:
            return {"ok": False, "tool": name, "error": f"outil inconnu : {name}"}

        err = self._validate(spec, args)
        if err:
            return {"ok": False, "tool": name, "error": err}

        # L'ordre des jobs appartient au jumeau : on l'injecte pour la portée.
        if name == "cancel_job":
            try:
                args["_job_owner"] = self.twin.job(args["job_id"]).get("user")
            except TwinError:
                pass

        decision = self.policy.check(name, args, ctx, {
            "mutating": spec.mutating,
            "protected_nodes": [n["name"] for n in self.twin.state["nodes"]
                                if n.get("protected")] if spec.protected else [],
        })

        if not decision.allow:
            self.audit.append(tool=name, args=_clean(args), actor=ctx.actor,
                              mutating=False, decision=decision.as_dict(),
                              ok=False, error=decision.reason)
            return {"ok": False, "tool": name, "error": decision.reason,
                    "denied": True, "rule": decision.rule,
                    "escalate": decision.rule in ("blast_radius", "protected", "job_scope")}

        if decision.needs_approval:
            approved, why = self.approve(name, args, decision)
            if not approved:
                self.audit.append(tool=name, args=_clean(args), actor=ctx.actor,
                                  mutating=False, decision=decision.as_dict(),
                                  ok=False, error=f"approbation refusée : {why}")
                return {"ok": False, "tool": name, "denied": True,
                        "error": f"approbation refusée ({why})", "rule": "approval",
                        "escalate": True}

        if spec.mutating and ctx.dry_run:
            ctx.bump(name)
            self.audit.append(tool=name, args=_clean(args), actor=ctx.actor,
                              mutating=False, decision=decision.as_dict(),
                              ok=True, dry_run=True, command=spec.command.format(**args))
            return {"ok": True, "tool": name, "dry_run": True,
                    "command": spec.command.format(**args), "data": {"simulated": True}}

        try:
            data = spec.handler(self.twin, args, ctx)
        except (TwinError, ValueError) as exc:
            self.audit.append(tool=name, args=_clean(args), actor=ctx.actor,
                              mutating=spec.mutating, decision=decision.as_dict(),
                              ok=False, error=str(exc))
            return {"ok": False, "tool": name, "error": str(exc)}

        if spec.mutating:
            ctx.bump(name)
        cmd = (data or {}).get("command") if isinstance(data, dict) else None
        if not cmd and spec.command:
            cmd = spec.command.format(**args)
        self.audit.append(tool=name, args=_clean(args), actor=ctx.actor,
                          mutating=spec.mutating, decision=decision.as_dict(),
                          ok=True, command=cmd, fingerprint=self.twin.fingerprint())
        return {"ok": True, "tool": name, "data": data, "command": cmd}

    @staticmethod
    def _validate(spec: ToolSpec, args: dict) -> str | None:
        cleaned = {k: v for k, v in args.items() if not k.startswith("_")}
        unknown = set(cleaned) - set(spec.params)
        if unknown:
            return f"paramètres inconnus pour {spec.name} : {', '.join(sorted(unknown))}"
        for pname, p in spec.params.items():
            if p.get("required") and pname not in cleaned:
                return f"paramètre requis manquant : {pname}"
            if pname not in cleaned:
                continue
            val, ptype = cleaned[pname], p.get("type", "string")
            if ptype == "integer" and not isinstance(val, int):
                return f"{pname} doit être un entier"
            if ptype == "string" and not isinstance(val, str):
                return f"{pname} doit être une chaîne"
            if "enum" in p and val not in p["enum"]:
                return f"{pname} doit valoir : {', '.join(p['enum'])}"
        return None

    # --------------------------------------------------------------- enregistrement
    def _add(self, spec: ToolSpec) -> None:
        self.tools[spec.name] = spec

    def _register_all(self) -> None:
        # --- lecture -----------------------------------------------------
        self._add(ToolSpec("get_cluster_status", "Vue d'ensemble : nœuds par état, jobs, GPU, fabric.",
                           {}, False, lambda t, a, c: t.status()))

        self._add(ToolSpec("list_nodes", "Liste les nœuds, éventuellement filtrés par état.",
                           {"state": {"type": "string", "desc": "état Slurm exact, ex. down",
                                      "required": False}}, False,
                           lambda t, a, c: [{"name": n["name"], "state": n["state"],
                                             "reason": n.get("reason"),
                                             "gpus": n["gres"].get("gpu", 0)}
                                            for n in t.state["nodes"]
                                            if not a.get("state") or n["state"] == a["state"]]))

        self._add(ToolSpec("get_node", "État détaillé d'un nœud, dont son lien InfiniBand.",
                           {"node": {"type": "string", "desc": "nom du nœud", "required": True}},
                           False, lambda t, a, c: t.node_inspect(a["node"])))

        self._add(ToolSpec("get_job", "État détaillé d'un job.",
                           {"job_id": {"type": "integer", "desc": "identifiant du job",
                                       "required": True}}, False,
                           lambda t, a, c: t.job_inspect(a["job_id"])))

        self._add(ToolSpec("why_pending", "Pourquoi un job attend, et ce qui le débloquerait.",
                           {"job_id": {"type": "integer", "desc": "identifiant du job",
                                       "required": True}}, False,
                           lambda t, a, c: t.pending_reason(a["job_id"])))

        self._add(ToolSpec("get_fabric_status", "Liens InfiniBand : up/down, SM, liens serveur et uplinks.",
                           {}, False, lambda t, a, c: t.fabric_status()))

        self._add(ToolSpec("check_topology", "Dérive entre topology.conf (déclaré) et la fabric découverte.",
                           {}, False, lambda t, a, c: t.topology_check()))

        self._add(ToolSpec("get_logs", "Dernières lignes d'un journal (slurmctld, slurmd, opensm).",
                           {"unit": {"type": "string", "desc": "unité de log",
                                     "enum": ["slurmctld", "slurmd", "opensm", "slurmdbd"]},
                            "lines": {"type": "integer", "desc": "nombre de lignes (défaut 40)",
                                      "required": False}}, False,
                           lambda t, a, c: {"unit": a["unit"],
                                            "lines": t.logs(a["unit"], int(a.get("lines", 40)))}))

        # --- écriture ----------------------------------------------------
        self._add(ToolSpec("drain_node", "Retire un nœud de l'ordonnancement (drain) avec un motif.",
                           {"node": {"type": "string", "desc": "nœud à drainer", "required": True},
                            "reason": {"type": "string", "desc": "motif lisible", "required": True}},
                           True, lambda t, a, c: t.drain(a["node"], a["reason"]),
                           command='scontrol update NodeName={node} State=DRAIN Reason="{reason}"',
                           protected=True))

        self._add(ToolSpec("undrain_node", "Remet un nœud en service (resume) s'il est sain.",
                           {"node": {"type": "string", "desc": "nœud à remettre en service",
                                     "required": True}}, True,
                           lambda t, a, c: t.resume(a["node"]),
                           command="scontrol update NodeName={node} State=RESUME"))

        self._add(ToolSpec("requeue_job", "Remet un job en file sans changer son identité.",
                           {"job_id": {"type": "integer", "desc": "job à requeue", "required": True}},
                           True, lambda t, a, c: t.requeue(a["job_id"]),
                           command="scontrol requeue {job_id}"))

        self._add(ToolSpec("cancel_job", "Annule un job. Irréversible : approbation requise.",
                           {"job_id": {"type": "integer", "desc": "job à annuler", "required": True},
                            "reason": {"type": "string", "desc": "motif de l'annulation",
                                       "required": False}}, True,
                           lambda t, a, c: t.cancel(a["job_id"]),
                           command="scancel {job_id}"))

        self._add(ToolSpec("repair_link", "Remet un lien InfiniBand en service (Link/Relink côté ibsim).",
                           {"link_id": {"type": "string", "desc": "identifiant du lien, ex. L07",
                                        "required": True}}, True,
                           lambda t, a, c: t.relink(a["link_id"]),
                           command='ibsim> Link "{link_id}"'))

        self._add(ToolSpec("sync_topology",
                           "Régénère topology.conf depuis la fabric découverte (équivalent ib2slurm.py).",
                           {}, True, lambda t, a, c: t.sync_topology(),
                           command="ib2slurm.py > /etc/slurm/topology.conf"))

        self._add(ToolSpec("reconfig_cluster", "Recharge slurm.conf et topology.conf sur tous les démons.",
                           {}, True, lambda t, a, c: t.reconfigure(),
                           command="scontrol reconfig"))


def _clean(args: dict) -> dict:
    return {k: v for k, v in args.items() if not k.startswith("_")}
