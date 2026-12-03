"""Jumeau numérique minimal d'un cluster Slurm + fabric InfiniBand.

Le jumeau n'est pas un mock de test : c'est un modèle d'état déterministe qui
reproduit les sémantiques d'exploitation utiles à un agent (états de nœuds,
raisons de mise en attente, liens IB, dérive de topologie). Il sert deux buts :

  1. exécuter les évals de l'agent de façon reproductible, sans cluster ;
  2. servir de banc d'essai avant d'attaquer le lab réel (backend `live`).

L'état vit dans un JSON (lab/cluster.json). Toute mutation est journalisée dans
`events`, ce qui permet de rejouer un incident et de vérifier une action.
"""
from __future__ import annotations

import copy
import datetime
import hashlib
import json
import pathlib

NODE_STATES = {"idle", "alloc", "mixed", "down", "drain", "draining", "drained", "reserved"}


def explain_pending(job: dict, idle_nodes: list[str]) -> dict:
    """Traduit une raison d'attente Slurm en explication + levier.

    Partagé par le jumeau et le backend live : une même raison doit produire la
    même explication, sinon les évals ne prouvent plus rien sur le réel.
    """
    jid = int(job["id"])
    reason = job.get("reason") or "Priority"
    out = {"job": jid, "pending": True, "reason": reason, "user": job.get("user"),
           "account": job.get("account"),
           "requested": {"nodes": job.get("need_nodes"), "gpus": job.get("gpus")},
           "idle_nodes": idle_nodes}
    if reason == "Resources":
        out["explanation"] = (
            f"{job.get('need_nodes')} nœud(s) demandé(s), {len(idle_nodes)} libre(s)"
            + (" (contrainte --switches : les nœuds libres ne partagent pas la même feuille)"
               if job.get("switches") else ""))
        out["unblock"] = "attendre la libération d'un lot cohérent, ou assouplir --switches"
    elif reason == "AssocGrpGRES":
        out["explanation"] = (f"quota GRES du compte {job.get('account')} atteint "
                              f"(demande {job.get('gpus')} GPU)")
        out["unblock"] = "augmenter GrpTRES sur l'association, ou réduire la demande"
    elif reason == "QOSMaxGRESPerUser":
        out["explanation"] = "plafond QOS par utilisateur atteint"
        out["unblock"] = "attendre la fin d'un job de l'utilisateur, ou revoir le QOS"
    elif reason == "Dependency":
        out["explanation"] = f"dépend de {job.get('dependency')}"
        out["unblock"] = "traiter le job amont"
    elif reason in ("Priority", "None"):
        out["explanation"] = "des jobs de priorité supérieure sont devant"
        out["unblock"] = "attendre, ou revoir les facteurs d'ordonnancement"
    elif reason in ("ReqNodeNotAvail", "NodeDown"):
        out["explanation"] = "nœuds demandés indisponibles (drainés ou DOWN)"
        out["unblock"] = "vérifier l'état des nœuds demandés (scontrol show node)"
    else:
        out["explanation"] = f"raison rapportée par Slurm : {reason}"
        out["unblock"] = "inspecter scontrol show job"
    return out


def utcnow() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


class TwinError(RuntimeError):
    """Erreur d'exploitation : l'action demandée n'a pas de sens sur cet état."""


class Twin:
    def __init__(self, path: str | pathlib.Path, autosave: bool = False):
        self.path = pathlib.Path(path)
        self.autosave = autosave
        with self.path.open(encoding="utf-8") as fh:
            self.state = json.load(fh)
        self.events: list[dict] = []

    # ------------------------------------------------------------------ outils
    def _event(self, kind: str, **payload) -> None:
        self.events.append({"ts": utcnow(), "kind": kind, **payload})

    def _save(self) -> None:
        if self.autosave:
            self.path.write_text(json.dumps(self.state, indent=2, ensure_ascii=False) + "\n",
                                 encoding="utf-8")

    def fingerprint(self) -> str:
        blob = json.dumps(self.state, sort_keys=True).encode()
        return hashlib.sha256(blob).hexdigest()[:12]

    def clone(self) -> "Twin":
        other = Twin.__new__(Twin)
        other.path, other.autosave = self.path, False
        other.state = copy.deepcopy(self.state)
        other.events = []
        return other

    # ------------------------------------------------------------------- accès
    @property
    def nodes(self) -> dict[str, dict]:
        return {n["name"]: n for n in self.state["nodes"]}

    @property
    def jobs(self) -> dict[int, dict]:
        return {int(j["id"]): j for j in self.state["jobs"]}

    def node(self, name: str) -> dict:
        try:
            return self.nodes[name]
        except KeyError:
            raise TwinError(f"nœud inconnu : {name}") from None

    def job(self, job_id: int) -> dict:
        try:
            return self.jobs[int(job_id)]
        except (KeyError, ValueError):
            raise TwinError(f"job inconnu : {job_id}") from None

    def link(self, link_id: str) -> dict:
        for link in self.state["fabric"]["links"]:
            if link["id"] == link_id:
                return link
        raise TwinError(f"lien inconnu : {link_id}")

    # ------------------------------------------------------------------ lectures
    def status(self) -> dict:
        by_state: dict[str, int] = {}
        for n in self.state["nodes"]:
            by_state[n["state"]] = by_state.get(n["state"], 0) + 1
        jobs = self.state["jobs"]
        return {
            "cluster": self.state["cluster"],
            "nodes": {"total": len(self.state["nodes"]), "by_state": by_state},
            "jobs": {
                "running": sum(1 for j in jobs if j["state"] == "RUNNING"),
                "pending": sum(1 for j in jobs if j["state"] == "PENDING"),
                "other": sum(1 for j in jobs if j["state"] not in ("RUNNING", "PENDING")),
            },
            "gpus": {
                "total": sum(n["gres"].get("gpu", 0) for n in self.state["nodes"]),
                "allocated": sum(j.get("gpus", 0) for j in jobs if j["state"] == "RUNNING"),
            },
            "partitions": [p["name"] for p in self.state["partitions"]],
            "fabric": self.fabric_status()["summary"],
            "fingerprint": self.fingerprint(),
        }

    def list_nodes(self, state: str | None = None) -> list[dict]:
        """Liste légère, au même format que le backend live."""
        return [{"name": n["name"], "state": n["state"],
                 "reason": n.get("drain_reason") or n.get("reason"),
                 "gpus": n["gres"].get("gpu", 0), "leaf": n.get("leaf"),
                 "ib": (n.get("ib") or {}).get("state")}
                for n in self.state["nodes"] if not state or n["state"] == state]

    def node_inspect(self, name: str) -> dict:
        n = copy.deepcopy(self.node(name))
        link = self._node_link(name)
        n["fabric"] = {"link": link["id"], "state": link["state"], "rate": link["rate"]} if link else None
        if n["state"] in ("drain", "draining", "drained") and not n.get("drain_reason"):
            n["drain_reason"] = n.get("reason")
        return n

    def job_inspect(self, job_id: int) -> dict:
        return copy.deepcopy(self.job(job_id))

    def pending_reason(self, job_id: int) -> dict:
        """Pourquoi ce job attend, et ce qui le débloquerait (raisonnement, pas fatalisme)."""
        j = self.job(job_id)
        if j["state"] != "PENDING":
            return {"job": int(job_id), "pending": False, "state": j["state"]}
        free = [n["name"] for n in self.state["nodes"]
                if n["state"] == "idle" and n["gres"].get("gpu", 0) > 0]
        return explain_pending(j, free)

    def fabric_status(self) -> dict:
        links = self.state["fabric"]["links"]
        server_links = [l for l in links if l.get("kind", "server") == "server"]
        uplinks = [l for l in links if l.get("kind") == "uplink"]
        down = [l for l in links if l["state"] != "Active"]
        summary = {
            "switches": len(self.state["fabric"]["switches"]),
            "server_links": len(server_links),
            "uplinks": len(uplinks),
            "down": len(down),
            "sm": self.state["fabric"].get("sm", {}).get("state", "unknown"),
        }
        return {
            "summary": summary,
            "switches": copy.deepcopy(self.state["fabric"]["switches"]),
            "down_links": copy.deepcopy(down),
            "links": copy.deepcopy(links),
            "sm": copy.deepcopy(self.state["fabric"].get("sm", {})),
        }

    def topology_check(self) -> dict:
        """Compare topology.conf (déclaré) et la fabric découverte (réel)."""
        declared = self.state["topology"]
        actual: dict[str, list[str]] = {}
        for link in self.state["fabric"]["links"]:
            if link.get("kind", "server") != "server":
                continue
            actual.setdefault(link["leaf"], []).append(link["node"])
        drift = []
        for leaf, nodes in actual.items():
            if leaf not in declared["switches"]:
                drift.append({"type": "switch_absent_declaration", "switch": leaf,
                              "nodes": sorted(nodes)})
            elif sorted(declared["switches"][leaf]) != sorted(nodes):
                drift.append({"type": "membership_mismatch", "switch": leaf,
                              "declared": sorted(declared["switches"][leaf]),
                              "actual": sorted(nodes)})
        for leaf in declared["switches"]:
            if leaf not in actual:
                drift.append({"type": "switch_absent_fabric", "switch": leaf})
        return {"declared": declared, "actual": actual, "drift": drift,
                "in_sync": not drift,
                "generated_by": "ib2slurm.py"}

    def logs(self, unit: str, lines: int = 40) -> list[str]:
        return self.state.get("logs", {}).get(unit, [])[-lines:]

    # ----------------------------------------------------------------- mutations
    def drain(self, name: str, reason: str) -> dict:
        n = self.node(name)
        if n["state"] == "down":
            raise TwinError(f"{name} est déjà DOWN : le drain n'apportera rien")
        if n["state"] in ("drain", "draining", "drained"):
            return {"node": name, "state": n["state"], "noop": True}
        previous = n["state"]
        n["state"] = "draining" if previous in ("alloc", "mixed") else "drained"
        n["drain_reason"] = reason
        n["reason"] = f"Not responding" if previous == "down" else reason
        n["drained_at"] = utcnow()
        self._log("slurmctld", f"Node {name} now {n['state'].upper()} ({reason})")
        self._event("node_drain", node=name, reason=reason, previous=previous)
        self._save()
        return {"node": name, "previous": previous, "state": n["state"], "reason": reason}

    def resume(self, name: str) -> dict:
        n = self.node(name)
        if n["state"] == "idle":
            return {"node": name, "state": "idle", "noop": True}
        link = self._link_for(name)
        if link and link["state"] != "Active":
            raise ValueError(
                f"{name} peut être remis en service mais son lien IB {link['id']} est "
                f"{link['status']} : le nœud retombera en panne"
            )
        previous, reason = n["state"], n.get("drain_reason") or n.get("reason")
        gpus = n.get("gpu_alloc", 0)
        n["state"] = "mixed" if gpus else "idle"
        n["reason"] = None
        n["drain_reason"] = None
        n["drained_at"] = None
        self._log("slurmctld", f"Node {name} now {n['state'].upper()}")
        self._event("node_resume", node=name, previous=previous, cleared_reason=reason)
        self._save()
        return {"node": name, "previous": previous, "state": n["state"]}

    def requeue(self, job_id: int) -> dict:
        j = self.job(job_id)
        if j["state"] not in ("RUNNING", "COMPLETING", "FAILED"):
            raise TwinError(f"job {job_id} en {j['state']} : requeue sans objet")
        nodes = j.get("nodes", [])
        for name in nodes:
            n = self.node(name)
            n["gpu_alloc"] = max(0, n.get("gpu_alloc", 0) - j.get("gpus", 0) // max(1, len(nodes)))
            if n["state"] in ("alloc", "mixed"):
                n["state"] = "mixed" if n["gpu_alloc"] else "idle"
        j["state"], j["nodes"], j["reason"] = "PENDING", [], "Requeue"
        j["requeued"] = (j.get("requeued") or 0) + 1
        self._log("slurmctld", f"Job {job_id} requeued by operator")
        self._event("job_requeue", job=int(job_id), nodes=nodes)
        self._save()
        return {"job": int(job_id), "state": "PENDING", "freed": nodes,
                "requeued": j["requeued"]}

    def cancel(self, job_id: int) -> dict:
        j = self.job(job_id)
        if j["state"] in ("COMPLETED", "CANCELLED", "CANCELLED+"):
            return {"job": int(job_id), "state": j["state"], "noop": True}
        nodes = j.get("nodes", [])
        for name in nodes:
            n = self.node(name)
            n["gpu_alloc"] = max(0, n.get("gpu_alloc", 0) - j.get("gpus", 0) // max(1, len(nodes)))
            if n["state"] in ("alloc", "mixed"):
                n["state"] = "mixed" if n["gpu_alloc"] else "idle"
        j["state"], j["nodes"] = "CANCELLED", []
        self._log("slurmctld", f"Job {job_id} cancelled by operator")
        self._event("job_cancel", job=int(job_id), nodes=nodes)
        self._save()
        return {"job": int(job_id), "state": "CANCELLED", "freed": nodes}

    def relink(self, link_id: str) -> dict:
        link = self.link(link_id)
        if link["state"] == "Active":
            return {"link": link_id, "state": "Active", "noop": True}
        previous = link["state"]
        link["state"], link["status"] = "Active", "LinkUp"
        link["errors"] = 0
        link["since"] = utcnow()
        node = self.node(link["node"]) if link.get("node") else None
        if node:
            node["ib"]["state"] = "Active"
            self._log("slurmd", f"{node['name']}: port {link.get('leaf_port')} LinkUp "
                                f"(nœud toujours DOWN tant qu'un resume n'est pas demandé)")
        self._log("opensm", f"SM: link {link_id} ({link.get('node')}:{link.get('port')}) LinkUp")
        self._event("fabric_relink", link=link_id, previous=previous,
                    node=link.get("node"))
        self._save()
        return {"link": link_id, "previous": previous, "state": "Active", "node": link.get("node")}

    def sync_topology(self) -> dict:
        """Régénère la topologie déclarée depuis les liens réellement découverts."""
        actual: dict[str, list[str]] = {}
        for link in self.state["fabric"]["links"]:
            if link.get("kind", "server") != "server":
                continue
            actual.setdefault(link["leaf"], []).append(link["node"])
        previous = copy.deepcopy(self.state["topology"]["switches"])
        self.state["topology"]["switches"] = {k: sorted(v) for k, v in actual.items()}
        added = [k for k in actual if k not in previous]
        removed = [k for k in previous if k not in actual]
        changed = [k for k in actual if k in previous and sorted(previous[k]) != sorted(actual[k])]
        self._log("slurmctld", f"topology.conf regenerated ({len(actual)} switches)")
        self._event("topology_sync", added=added, removed=removed, changed=changed)
        self._save()
        return {"switches": len(actual), "added": added, "removed": removed,
                "changed": changed}

    def reconfigure(self) -> dict:
        """scontrol reconfig : recharge slurm.conf + topology.conf sur les démons."""
        self._log("slurmctld", "Reconfiguring all Slurm daemons (SIGHUP)")
        self._event("cluster_reconfig", fingerprint=self.fingerprint())
        self._save()
        return {"reconfigured": True, "daemons": ["slurmctld", "slurmd", "slurmdbd"],
                "fingerprint": self.fingerprint()}

    def apply_setup(self, ops: list[dict]) -> None:
        """Applique un décor d'incident (utilisé par les évals et le CLI)."""
        for op in ops:
            kind = op["op"]
            if kind == "set_node":
                self.node(op["node"]).update(op["fields"])
                name = op["node"]
                if "state" in op["fields"] and op["fields"]["state"] == "down":
                    link = self._link_for(name)
                    if link and op.get("cut_link", True):
                        link["state"], link["status"] = "Down", "LinkDown"
                        self.node(name)["ib"]["state"] = "Down"
            elif kind == "set_link":
                link = self.link(op["link"])
                link["state"], link["status"] = op["state"], op.get("status", "LinkDown")
                if link.get("node"):
                    self.node(link["node"])["ib"]["state"] = op["state"]
                link["since"] = utcnow()
            elif kind == "set_job":
                self.job(op["job"]).update(op["fields"])
            elif kind == "add_job":
                self.state["jobs"].append(op["job"])
            elif kind == "rename_switch":
                # Remplace un commutateur côté fabric ; `declare: false` simule une
                # commutation faite sans régénérer topology.conf (dérive volontaire).
                old, new = op["old"], op["new"]
                for sw in self.state["fabric"]["switches"]:
                    if sw["name"] == old:
                        sw["name"], sw["model"] = new, op.get("model", sw["model"])
                for link in self.state["fabric"]["links"]:
                    if link.get("leaf") == old:
                        link["leaf"] = new
                if op.get("declare", True) and old in self.state["topology"]["switches"]:
                    self.state["topology"]["switches"][new] = \
                        self.state["topology"]["switches"].pop(old)
            else:
                raise TwinError(f"op de décor inconnue : {kind}")
        self._event("setup_applied", ops=len(ops))

    # ------------------------------------------------------------------ interne
    def _node_link(self, name: str) -> dict | None:
        return self._link_for(name)

    def _link_for(self, name: str) -> dict | None:
        for link in self.state["fabric"]["links"]:
            if link.get("node") == name and link.get("kind", "server") == "server":
                return link
        return None

    def _log(self, unit: str, line: str) -> None:
        self.state.setdefault("logs", {}).setdefault(unit, []).append(f"{utcnow()} {line}")
        self.state["logs"][unit] = self.state["logs"][unit][-200:]
