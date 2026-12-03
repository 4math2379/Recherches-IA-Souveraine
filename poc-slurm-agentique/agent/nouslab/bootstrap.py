"""Agent de montage : la checklist d'administration, dans l'ordre des dépendances.

Le garde-fou central n'est pas ici mais dans l'outil : `fix_step` refuse de
corriger une étape dont les prérequis ne sont pas verts. C'est la différence
entre un agent utile et un script qui redémarre slurmctld avant munged.
"""
from __future__ import annotations

from .agent import RulePlanner
from .host import CHECK_CMD, CHECKS, Host
from .tools import Registry, ToolSpec

BY_ID = {c.id: c for c in CHECKS}


class HostRegistry(Registry):
    """Même exécuteur, d'autres outils : l'hôte à construire au lieu du cluster."""

    def __init__(self, host: Host, audit, **kw):
        super().__init__(host, audit, **kw)

    def _register_all(self) -> None:
        self._add(ToolSpec(
            "host_report", "Checklist complète : bloqueurs, avertissements, prêt ou non.",
            {}, False, lambda h, a, c: h.report()))

        self._add(ToolSpec(
            "host_check", "Évalue un contrôle précis et rend le diagnostic + la remédiation.",
            {"check": {"type": "string", "desc": "identifiant du contrôle",
                       "enum": [c.id for c in CHECKS], "required": True}},
            False, lambda h, a, c: {**h.check(a["check"]),
                                    "title": BY_ID[a["check"]].title,
                                    "learn": BY_ID[a["check"]].learn,
                                    "severity": BY_ID[a["check"]].severity}))

        self._add(ToolSpec(
            "host_explain", "Explique un contrôle : ce que la doc demande et pourquoi.",
            {"check": {"type": "string", "desc": "identifiant du contrôle",
                       "enum": [c.id for c in CHECKS], "required": True}},
            False, lambda h, a, c: {"check": a["check"], "title": BY_ID[a["check"]].title,
                                    "learn": BY_ID[a["check"]].learn,
                                    "depends_on": list(BY_ID[a["check"]].depends_on),
                                    "doc": "slurm.schedmd.com/quickstart_admin.html"}))

        self._add(ToolSpec(
            "fix_step", "Corrige un contrôle — refusé si ses prérequis ne sont pas verts.",
            {"check": {"type": "string", "desc": "identifiant du contrôle",
                       "enum": [c.id for c in CHECKS], "required": True}},
            True, _fix_step))


def _fix_step(host: Host, args: dict, ctx) -> dict:
    cid = args["check"]
    unmet = [d for d in BY_ID[cid].depends_on if not host.check(d)["ok"]]
    if unmet:
        raise ValueError(
            f"prérequis non satisfaits pour « {cid} » : {', '.join(unmet)}. "
            f"L'ordre des dépendances n'est pas négociable — corrige d'abord "
            f"{unmet[0]}."
        )
    out = host.fix(cid)
    out["verified"] = host.check(cid)["ok"]
    out["command"] = CHECK_CMD[cid]
    return out


class BuildPlanner(RulePlanner):
    """Déroule la checklist : rapport → premier bloqueur → correction → preuve."""

    def __init__(self):
        self.kind, self.p, self.stage = "build", {}, 0
        self.current: str | None = None
        self.phase = "fix"
        self.fixed: list[dict] = []

    def next(self, obs):
        self.stage += 1
        if self.stage == 1:
            return {"tool": "host_report", "args": {},
                    "why": "établir l'état réel avant de toucher à quoi que ce soit"}

        last = self._last(obs)

        if self.current is None:
            report = last["result"].get("data") or {}
            blockers = report.get("blockers", [])
            if not blockers:
                return self._done(
                    "SUCCESS", "cluster prêt : aucun bloqueur",
                    _narrative(self.fixed) if self.fixed else
                    "Tout était déjà conforme : rien à faire.")
            target = blockers[0]
            self.current, self.phase = target, "fix"
            return {"tool": "fix_step", "args": {"check": target},
                    "why": BY_ID[target].learn}

        if self.phase == "fix":
            res = last["result"]
            if not res.get("ok"):
                return self._done(
                    "ESCALATED", f"correction de « {self.current} » refusée ou impossible",
                    f"{res.get('error')}", escalation="intervention humaine sur "
                    + self.current)
            self.fixed.append({"check": self.current,
                               "detail": res.get("data", {}).get("fix")
                               or res.get("data", {}).get("action", "")})
            self.phase = "verify"
            return {"tool": "host_check", "args": {"check": self.current},
                    "why": "vérifier l'effet réel avant de passer au suivant"}

        data = last["result"].get("data") or {}
        if not data.get("ok"):
            return self._done(
                "ESCALATED", f"« {self.current} » toujours en échec après correction",
                data.get("detail", ""), escalation="diagnostic humain : " + data.get("fix", ""))
        self.current, self.phase = None, "fix"
        return {"tool": "host_report", "args": {},
                "why": "recalculer la checklist : le déblocage peut en révéler un autre"}


def _narrative(fixed: list[dict]) -> str:
    lines = [f"{len(fixed)} étape(s) corrigée(s), dans l'ordre des dépendances :"]
    lines += [f"  · {f['check']:<10} {f['detail']}" for f in fixed]
    lines.append("")
    lines.append("Le cluster est monté : slurmdbd → slurmctld → slurmd → fabric. "
                 "Prochaine étape logique : soumettre un job et vérifier le placement "
                 "topologique (`srun -N8 --switches=1`).")
    return "\n".join(lines)
