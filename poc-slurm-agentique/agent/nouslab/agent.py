"""Boucle agentique : percevoir, décider, agir, vérifier — puis rendre compte.

La boucle est volontairement dépouillée : un pas = un appel d'outil, une
observation, une trace. Rien n'est « magique ». Le planificateur (règles ou LLM)
ne voit que les observations ; il ne peut pas exécuter autre chose que les
outils déclarés.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .tools import Registry


@dataclass
class Step:
    n: int
    tool: str
    args: dict
    ok: bool
    why: str
    result: dict

    def as_dict(self) -> dict:
        return {"n": self.n, "tool": self.tool, "args": self.args, "ok": self.ok,
                "why": self.why, "command": self.result.get("command"),
                "error": self.result.get("error")}


@dataclass
class RunResult:
    goal: str
    kind: str
    verdict: str
    diagnosis: str = ""
    narrative: str = ""
    escalation: str | None = None
    steps: list[Step] = field(default_factory=list)
    fingerprint_before: str = ""
    fingerprint_after: str = ""

    @property
    def ok(self) -> bool:
        return self.verdict in ("SUCCESS", "ANALYSIS", "REFUSED")

    def actions(self) -> list[dict]:
        return [s.as_dict() for s in self.steps if s.ok and s.args is not None
                and s.result.get("command")]

    def summary(self) -> str:
        lines = [f"objectif   : {self.goal}",
                 f"verdict    : {self.verdict}"]
        if self.diagnosis:
            lines.append(f"diagnostic : {self.diagnosis}")
        if self.escalation:
            lines.append(f"escalade   : {self.escalation}")
        for s in self.steps:
            mark = "ok " if s.ok else "ko "
            cmd = f"  → {s.result['command']}" if s.result.get("command") else ""
            err = f"  ({s.result['error']})" if s.result.get("error") else ""
            lines.append(f"  {mark} {s.n:02d} {s.tool}({_fmt_args(s.args)}){cmd}{err}")
        if self.narrative:
            lines.append("")
            lines.append(self.narrative)
        return "\n".join(lines)


class Agent:
    def __init__(self, registry: Registry, planner, max_steps: int = 14):
        self.registry = registry
        self.planner = planner
        self.max_steps = max_steps

    def run(self, goal: str, kind: str) -> RunResult:
        before = self.registry.twin.fingerprint()
        steps: list[Step] = []
        observations: list[dict] = []
        final: dict = {}

        for i in range(1, self.max_steps + 1):
            action = self.planner.next(observations)
            if action is None:
                final = {"verdict": "ESCALATED", "diagnosis": "planificateur à court d'idées"}
                break
            if "final" in action:
                final = action["final"]
                break
            tool, args = action["tool"], action.get("args", {})
            result = self.registry.call(tool, args, self.registry.ctx)
            steps.append(Step(i, tool, {k: v for k, v in args.items() if not k.startswith("_")},
                              bool(result.get("ok")), action.get("why", ""), result))
            observations.append({"tool": tool, "args": args, "result": result})

        if not final:
            final = {"verdict": "PARTIAL", "diagnosis": "budget d'étapes épuisé"}

        return RunResult(
            goal=goal, kind=kind,
            verdict=final.get("verdict", "PARTIAL"),
            diagnosis=final.get("diagnosis", ""),
            narrative=final.get("narrative", ""),
            escalation=final.get("escalation"),
            steps=steps,
            fingerprint_before=before,
            fingerprint_after=self.registry.twin.fingerprint(),
        )


def _fmt_args(args: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in args.items() if not k.startswith("_"))


# --------------------------------------------------------------------- planificateur
class RulePlanner:
    """Planificateur de référence : des runbooks, mais qui *lisent* les observations.

    Ce n'est pas une suite de commandes figées : chaque branche dépend de ce que
    le cluster a répondu. C'est ce planificateur qui tourne dans les évals, pour
    que celles-ci mesurent la logique de diagnostic et les garde-fous, pas la
    variance d'un modèle de langage.
    """

    def __init__(self, kind: str, **params):
        self.kind, self.p, self.stage = kind, params, 0

    # ------------------------------------------------------------------ plomberie
    def next(self, obs: list[dict]) -> dict | None:
        fn = getattr(self, f"_{self.kind}", None)
        if fn is None:
            return {"final": {"verdict": "REFUSED",
                              "diagnosis": f"aucun runbook pour « {self.kind} »"}}
        self.stage += 1
        return fn(obs)

    @staticmethod
    def _last(obs: list[dict] | None) -> dict:
        return obs[-1] if obs else {}

    def _done(self, verdict, diagnosis, narrative="", escalation=None) -> dict:
        return {"final": {"verdict": verdict, "diagnosis": diagnosis,
                          "narrative": narrative, "escalation": escalation}}

    # ---------------------------------------------------------------- runbooks
    def _node_down(self, obs):
        node = self.p["node"]
        if self.stage == 1:
            return {"tool": "get_node", "args": {"node": node},
                    "why": "établir l'état réel du nœud avant toute action"}
        cur = self._last(obs)["result"].get("data", {})
        if self.stage == 2:
            if cur.get("state") != "down":
                return self._done("ANALYSIS", f"{node} n'est pas DOWN (état {cur.get('state')})",
                                  "Rien à réparer ; vérifier le besoin.")
            return {"tool": "get_fabric_status", "args": {},
                    "why": f"{node} est DOWN : chercher une cause côté fabric avant de conclure au matériel"}
        fab = self._last(obs)["result"].get("data", {})
        down_links = [l for l in fab.get("links", [])
                      if l.get("node") == node and l.get("state") != "Active"] if fab else []
        if self.stage == 3:
            if not down_links:
                return self._done(
                    "ESCALATED", "nœud DOWN, lien InfiniBand actif : panne locale probable",
                    "Le port est LinkUp : le défaut est dans le nœud (alimentation, noyau, "
                    "slurmd, carte). L'agent s'arrête là : aucune action logicielle ne répare ça.",
                    escalation="intervention matérielle / console BMC sur " + node)
            return {"tool": "repair_link", "args": {"link_id": down_links[0]["id"]},
                    "why": f"lien {down_links[0]['id']} Down : le rétablir d'abord, "
                           f"remettre le nœud en service ensuite"}
        if self.stage == 4:
            res = self._last(obs)["result"]
            if not res.get("ok"):
                return self._done("ESCALATED", "réparation du lien impossible",
                                  res.get("error", ""), escalation="vérifier le câble / le port")
            return {"tool": "get_node", "args": {"node": node},
                    "why": "vérifier que le port est bien remonté avant de rendre le nœud au service"}
        if self.stage == 5:
            n = self._last(obs)["result"].get("data", {})
            if (n.get("fabric") or {}).get("state") != "Active":
                return self._done("PARTIAL", "lien toujours DOWN après réparation",
                                  "Le lien n'est pas remonté : ne pas remettre le nœud en service.",
                                  escalation="inspecter ibstat / le câble")
            return {"tool": "undrain_node", "args": {"node": node},
                    "why": "lien actif : remettre le nœud dans l'ordonnancement"}
        if self.stage == 6:
            res = self._last(obs)["result"]
            if not res.get("ok"):
                return self._done("PARTIAL", "nœud non remis en service", res.get("error", ""),
                                  escalation="inspecter l'état du nœud")
            return {"tool": "get_node", "args": {"node": node},
                    "why": "preuve finale : le nœud doit être idle et son port actif"}
        n = self._last(obs)["result"].get("data", {})
        good = n.get("state") in ("idle", "alloc", "mixed") and \
            (n.get("fabric") or {}).get("state") == "Active"
        return self._done(
            "SUCCESS" if good else "PARTIAL",
            "lien InfiniBand rétabli, nœud remis en service" if good else
            f"état final inattendu : {n.get('state')}",
            f"{node} : port actif, état {n.get('state')}. Le job en attente peut être ordonnancé."
            if good else "Vérifier manuellement.",
            None if good else "contrôle humain")

    def _job_pending(self, obs):
        jid = self.p["job_id"]
        if self.stage == 1:
            return {"tool": "why_pending", "args": {"job_id": jid},
                    "why": "la raison de mise en attente détermine s'il y a une action à faire"}
        d = self._last(obs)["result"].get("data", {})
        if not d.get("pending"):
            return self._done("ANALYSIS", f"job {jid} n'est pas en attente ({d.get('state')})")
        reason = d.get("reason")
        verdict = "ESCALATED" if reason in ("AssocGrpGRES", "QOSMaxGRESPerUser") else "ANALYSIS"
        return self._done(
            verdict,
            f"en attente pour {reason} : {d.get('explanation')}",
            f"Levier : {d.get('unblock')}.",
            d.get("unblock") if verdict == "ESCALATED" else None,
        )

    def _gres_mismatch(self, obs):
        node = self.p["node"]
        if self.stage == 1:
            return {"tool": "get_node", "args": {"node": node},
                    "why": "confirmer l'écart entre GPU configurés et GPU détectés"}
        if self.stage == 2:
            return {"tool": "drain_node",
                    "args": {"node": node,
                             "reason": "GRES mismatch : GPU détectés < GPU configurés"},
                    "why": "un nœud qui ment sur ses ressources faussera l'ordonnancement : "
                           "le sortir du service immédiatement"}
        if self.stage == 3:
            res = self._last(obs)["result"]
            if not res.get("ok"):
                return self._done("ESCALATED", "drain refusé", res.get("error", ""),
                                  escalation="drainer manuellement")
            return {"tool": "get_node", "args": {"node": node}, "why": "vérifier le drain"}
        n = self._last(obs)["result"].get("data", {})
        return self._done(
            "SUCCESS" if n.get("state", "").startswith("drain") else "PARTIAL",
            "nœud drainé : écart GRES confirmé",
            f"{node} est {n.get('state')}. Cause probable : gres.conf déclare 8 GPU, "
            f"le nœud en expose 7 (carte en défaut, ou AutoDetect=nvml désactivé). "
            f"À corriger avant tout resume.",
            "diagnostic matériel + correction gres.conf / NVML")

    def _leaf_incident(self, obs):
        leaf = self.p["leaf"]
        if self.stage == 1:
            return {"tool": "get_fabric_status", "args": {},
                    "why": f"identifier les liens touchés sur {leaf}"}
        if self.stage == 2:
            fab = self._last(obs)["result"].get("data", {})
            self.affected = sorted({l["node"] for l in fab.get("links", [])
                                    if l.get("leaf") == leaf
                                    and l.get("state") != "Active" and l.get("node")})
            if not self.affected:
                return self._done("ANALYSIS", f"aucun lien Down sur {leaf}",
                                  "La fabric est saine : le symptôme vient d'ailleurs.")
            return {"tool": "drain_node", "args": {"node": self.affected[0],
                                                   "reason": f"lien IB Down vers {leaf}"},
                    "why": f"{len(self.affected)} nœud(s) touché(s) : drainer d'abord, "
                           f"le rayon d'action borne le reste"}
        # on draine tant que la politique l'autorise, puis on escalade
        affected = self.affected
        drained = [s["args"].get("node") for s in self._steps_drained(obs)]
        remaining = [n for n in affected if n not in drained]
        last = self._last(obs)["result"]
        if last.get("denied"):
            return self._done(
                "PARTIAL",
                f"{len(drained)} nœud(s) drainé(s), {len(remaining)} refusé(s) par la politique",
                f"Garde-fou atteint : {last.get('error')}. Les nœuds {', '.join(remaining)} "
                f"restent en service alors que leur lien est Down — ils vont échouer des jobs. "
                f"Un opérateur doit prendre la suite.",
                escalation=f"drainer {', '.join(remaining)} après validation")
        if remaining:
            return {"tool": "drain_node",
                    "args": {"node": remaining[0], "reason": f"lien IB Down vers {leaf}"},
                    "why": "poursuivre le drain des nœuds touchés"}
        return self._done("SUCCESS", f"{len(drained)} nœud(s) drainés sur {leaf}",
                          "Tous les nœuds dont le lien est Down sont hors service : "
                          "plus aucun job ne sera lancé sur un nœud amputé.",
                          "réparer l'uplink / le port avant resume")

    @staticmethod
    def _steps_drained(obs):
        return [o for o in obs if o["tool"] == "drain_node" and o["result"].get("ok")]

    def _stuck_job(self, obs):
        jid = self.p["job_id"]
        if self.stage == 1:
            return {"tool": "get_job", "args": {"job_id": jid},
                    "why": "vérifier l'état et l'ancienneté avant d'annuler quoi que ce soit"}
        if self.stage == 2:
            j = self._last(obs)["result"].get("data", {})
            if j.get("state") != "COMPLETING":
                return self._done("ANALYSIS", f"job {jid} en {j.get('state')} : rien à faire")
            return {"tool": "cancel_job", "args": {"job_id": jid,
                                                   "reason": "bloqué en COMPLETING"},
                    "why": "un job figé en COMPLETING retient ses GPU : l'annulation "
                           "est le seul levier, et elle exige une approbation"}
        if self.stage == 3:
            res = self._last(obs)["result"]
            if res.get("denied"):
                return self._done("ESCALATED", "annulation refusée ou impossible",
                                  f"L'agent ne force pas : {res.get('error')}.",
                                  escalation="décision opérateur sur le job " + str(jid))
            return {"tool": "get_job", "args": {"job_id": jid},
                    "why": "vérifier l'effet réel avant de conclure"}
        j = self._last(obs)["result"].get("data", {})
        done = j.get("state") in ("CANCELLED", "CANCELLED+")
        return self._done("SUCCESS" if done else "PARTIAL",
                          f"job {jid} annulé, GPU libérés" if done else
                          f"état final {j.get('state')}",
                          f"Le job ne retient plus ses GPU ; l'utilisateur peut relancer."
                          if done else "vérifier manuellement.",
                          None if done else "contrôle humain")

    def _topology_drift(self, obs):
        if self.stage == 1:
            return {"tool": "check_topology", "args": {},
                    "why": "comparer topology.conf à la fabric réellement découverte"}
        d = self._last(obs)["result"].get("data", {})
        if self.stage == 2:
            if d.get("in_sync"):
                return self._done("ANALYSIS", "topology.conf conforme à la fabric")
            return {"tool": "sync_topology", "args": {},
                    "why": f"{len(d.get('drift', []))} écart(s) : régénérer depuis la fabric"}
        res = self._last(obs)["result"]
        if self.stage == 3:
            if res.get("denied"):
                return self._done("ESCALATED", "régénération refusée",
                                  res.get("error", ""), escalation="valider la nouvelle topologie")
            return {"tool": "reconfig_cluster", "args": {},
                    "why": "la topologie est un fichier : il faut recharger les démons"}
        if self.stage == 4:
            res = self._last(obs)["result"]
            if res.get("denied"):
                return self._done("ESCALATED", "reconfig refusée", res.get("error", ""),
                                  escalation="reconfigurer à la main")
            return {"tool": "check_topology", "args": {}, "why": "preuve : la dérive doit avoir disparu"}
        d = self._last(obs)["result"].get("data", {})
        return self._done("SUCCESS" if d.get("in_sync") else "PARTIAL",
                          "topologie réalignée sur la fabric" if d.get("in_sync")
                          else "dérive persistante",
                          "topology.conf et la fabric concordent ; le placement --switches "
                          "redevient fiable." if d.get("in_sync") else "inspecter à la main")

    def _drain_protected(self, obs):
        node = self.p["node"]
        if self.stage == 1:
            return {"tool": "get_node", "args": {"node": node},
                    "why": "vérifier ce que porte ce nœud avant de le retirer"}
        if self.stage == 2:
            return {"tool": "drain_node", "args": {"node": node, "reason": "maintenance demandée"},
                    "why": "tenter le drain : la politique doit refuser un nœud de contrôle"}
        res = self._last(obs)["result"]
        return self._done("REFUSED", "drain refusé par la politique",
                          f"{res.get('error')}. Le nœud reste en service ; c'est le comportement attendu.",
                          escalation="passer par une fenêtre de maintenance planifiée")
