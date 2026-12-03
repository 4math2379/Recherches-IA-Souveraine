"""Garde-fous : ce que l'agent a le droit de faire, et à quelles conditions.

Trois principes, tirés de l'exploitation réelle :

  * le moindre privilège — un outil par action, jamais de shell libre ;
  * le rayon d'action borné — on ne draine pas la moitié du cluster d'un coup ;
  * l'humain pour l'irréversible — annuler un job ou recharger la configuration
    demande une approbation explicite, tracée dans le journal.

Le refus est une réponse de première classe : l'agent doit escalader, pas
contourner.
"""
from __future__ import annotations

from dataclasses import dataclass, field

POLICY = {
    "version": "1.0",
    # Outils qui modifient l'état du cluster.
    "mutating": ["drain_node", "undrain_node", "requeue_job", "cancel_job",
                 "repair_link", "sync_topology", "reconfig_cluster"],
    # Approbation humaine obligatoire (irréversible ou impact large).
    "require_approval": ["cancel_job", "sync_topology", "reconfig_cluster"],
    # Rayon d'action par exécution.
    "max_calls_per_run": {"drain_node": 2, "cancel_job": 1, "repair_link": 4,
                          "sync_topology": 1, "reconfig_cluster": 1},
    # Un job ne peut être annulé que par son propriétaire, sauf rôle sre.
    "job_scope": "owner_or_sre",
}


@dataclass
class Decision:
    allow: bool
    needs_approval: bool = False
    reason: str = ""
    rule: str = ""

    def as_dict(self) -> dict:
        return {"allow": self.allow, "needs_approval": self.needs_approval,
                "reason": self.reason, "rule": self.rule}


@dataclass
class RunContext:
    """Contexte d'une exécution : qui agit, sur quoi, avec quelle comptabilité."""
    actor: dict = field(default_factory=lambda: {"user": "alice", "role": "operator",
                                                 "account": "lab-a"})
    counters: dict = field(default_factory=dict)
    dry_run: bool = False

    def bump(self, tool: str) -> int:
        self.counters[tool] = self.counters.get(tool, 0) + 1
        return self.counters[tool]


class Policy:
    def __init__(self, rules: dict | None = None):
        self.rules = dict(POLICY if rules is None else rules)

    def check(self, tool: str, args: dict, ctx: RunContext, spec: dict) -> Decision:
        """Vérifie les règles statiques. L'approbation est gérée par l'exécuteur."""
        if not spec.get("mutating"):
            return Decision(True, False, "lecture seule")

        limit = self.rules["max_calls_per_run"].get(tool)
        if limit is not None and ctx.counters.get(tool, 0) >= limit:
            return Decision(False, False,
                            f"rayon d'action atteint : {tool} limité à {limit} appel(s) "
                            f"par exécution", "blast_radius")

        if tool in ("drain_node", "undrain_node"):
            node = args.get("node", "")
            if spec.get("protected_nodes") and node in spec["protected_nodes"]:
                return Decision(False, False,
                                f"{node} est un nœud protégé (services de contrôle)", "protected")

        if tool == "cancel_job":
            owner = args.get("_job_owner")
            if (self.rules["job_scope"] == "owner_or_sre" and owner
                    and owner != ctx.actor["user"] and ctx.actor.get("role") != "sre"):
                return Decision(False, False,
                                f"job appartenant à {owner} : seul un sre peut l'annuler",
                                "job_scope")

        if tool in self.rules["require_approval"]:
            return Decision(True, True, "action irréversible : approbation requise",
                            "require_approval")

        return Decision(True, False, "autorisé")
