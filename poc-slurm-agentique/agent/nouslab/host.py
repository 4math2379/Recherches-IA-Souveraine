"""Hôte à construire : le pendant « montage d'infrastructure » du jumeau.

L'agent d'exploitation (twin.py) répare un cluster qui tourne. Cet agent-ci
monte le cluster : il déroule la checklist de `quickstart_admin.html` dans
l'ordre des dépendances, vérifie chaque étape, la corrige si besoin, et refuse
d'inventer ce qu'il ne sait pas faire.

Chaque contrôle porte sa pédagogie (`learn`), parce que le but du POC est de
comprendre ce qu'on fait — pas de cliquer sur « suivant ».
"""
from __future__ import annotations

import copy
import json
import pathlib
from dataclasses import dataclass


@dataclass
class Check:
    id: str
    title: str
    severity: str          # blocker | warning
    learn: str
    depends_on: tuple = ()


CHECKS = [
    Check("clock", "Horloges synchronisées", "blocker",
          "MUNGE refuse un credential émis à plus de 5 min : sans NTP/chrony, "
          "l'authentification échoue de façon erratique. C'est la première chose "
          "que la doc demande, avant tout le reste."),
    Check("users", "UID/GID identiques partout", "blocker",
          "slurm et munge doivent avoir le même UID sur tous les nœuds, sinon "
          "les fichiers d'état et le socket MUNGE changent de propriétaire d'un "
          "nœud à l'autre et slurmd ne peut plus lire son spool."),
    Check("munge", "MUNGE installé, même clé, service actif", "blocker",
          "MUNGE est l'authentification par défaut de Slurm. Une seule clé pour "
          "tout le cluster, mode 0400, propriétaire munge. munged doit tourner "
          "AVANT slurmctld/slurmd.", ("clock", "users")),
    Check("packages", "Slurm installé", "blocker",
          "Paquets SchedMD (ou build --enable-multiple-slurmd pour le lab). "
          "Les paquets de distribution sont acceptables pour apprendre, pas pour "
          "produire.", ("munge",)),
    Check("dirs", "Répertoires d'état, spool et logs", "blocker",
          "Slurm ne crée pas ses répertoires parents. Ils doivent exister et "
          "appartenir à SlurmUser : /var/spool/slurmctld, /var/spool/slurmd, "
          "/var/log/slurm. Un répertoire world-writable est un défaut de sécurité.",
          ("packages",)),
    Check("config", "slurm.conf valide", "blocker",
          "Un slurm.conf invalide fait tomber slurmctld au démarrage, avec un "
          "message souvent laconique. `slurmctld -t` valide sans démarrer : "
          "c'est le geste à prendre avant chaque reconfiguration.", ("packages",)),
    Check("slurmdbd", "slurmdbd actif et joignable", "blocker",
          "La comptabilité passe par slurmdbd et MariaDB. Sans lui, pas de "
          "sacct, pas de quotas : le cluster tourne mais on ne peut ni facturer "
          "ni limiter.", ("dirs", "config")),
    Check("slurmctld", "slurmctld actif et enregistré", "blocker",
          "Le contrôleur s'enregistre auprès du DBD au démarrage ; s'il démarre "
          "avant, il perd la connexion et il faut le recharger.", ("slurmdbd",)),
    Check("slurmd", "slurmd actif sur tous les nœuds", "blocker",
          "Chaque nœud a son slurmd, qui parle au contrôleur sur son port. En lab "
          "multi-slurmd sur une machine, un port par nœud.", ("slurmctld",)),
    Check("fabric", "Subnet manager élu, SUBNET UP, LIDs attribués", "blocker",
          "Sans SM, la fabric reste en INIT : pas de LID, pas de routage, aucun "
          "job MPI ne démarre. Un seul SM maître (priorité la plus haute), les "
          "autres en secours.", ("slurmd",)),
]


# Commande réelle que l'agent exécuterait, par contrôle. Sert de trace pédagogique :
# on lit ce que l'agent fait, pas seulement ce qu'il dit.
CHECK_CMD = {
    "clock": "chronyc makestep && chronyc tracking",
    "users": "groupadd -g 64030 slurm; useradd -u 64030 -g 64030 slurm; "
             "groupadd -g 64031 munge; useradd -u 64031 -g 64031 munge",
    "munge": "dd if=/dev/urandom of=/etc/munge/munge.key bs=1k count=1 && "
             "chown munge:munge /etc/munge/munge.key && chmod 0400 /etc/munge/munge.key && "
             "systemctl restart munge",
    "packages": "apt-get install -y slurm-smd slurm-smd-slurmctld slurm-smd-slurmd "
                "slurm-smd-slurmdbd munge libmunge2",
    "dirs": "install -d -o slurm -g slurm -m 0750 /var/spool/slurmctld /var/spool/slurmd && "
            "install -d -o slurm -g slurm -m 0755 /var/log/slurm",
    "config": "install -m 0644 lab/slurm.conf /etc/slurm/slurm.conf && slurmctld -t",
    "slurmdbd": "systemctl start slurmdbd && systemctl status slurmdbd --no-pager",
    "slurmctld": "systemctl start slurmctld && scontrol ping",
    "slurmd": "systemctl start slurmd",
    "fabric": "systemctl start opensm && sminfo && ibnetdiscover | head",
}


class Host:
    """État d'un hôte en cours de montage, persisté en JSON."""

    def __init__(self, path: str | pathlib.Path, autosave: bool = False):
        self.path = pathlib.Path(path)
        self.autosave = autosave
        self.state = json.loads(self.path.read_text(encoding="utf-8"))
        self.events: list[dict] = []

    # ------------------------------------------------------------------ helpers
    def _save(self) -> None:
        if self.autosave:
            self.path.write_text(json.dumps(self.state, indent=2, ensure_ascii=False) + "\n",
                                 encoding="utf-8")

    def fingerprint(self) -> str:
        import hashlib
        return hashlib.sha256(
            json.dumps(self.state, sort_keys=True).encode()).hexdigest()[:12]

    def clone(self) -> "Host":
        other = Host.__new__(Host)
        other.path, other.autosave = self.path, False
        other.state = copy.deepcopy(self.state)
        other.events = []
        return other

    def event(self, kind: str, **kw) -> None:
        self.events.append({"kind": kind, **kw})

    # ------------------------------------------------------------------- lecture
    def check(self, check_id: str) -> dict:
        """Évalue un contrôle et rend un diagnostic actionnable."""
        s = self.state
        if check_id == "clock":
            skew = s["clock"]["skew_ms"]
            return self._verdict(check_id, s["clock"]["synced"] and skew < 100,
                                 f"chrony actif, dérive {skew} ms",
                                 f"activer chrony et forcer une synchro (`chronyc makestep`)")
        if check_id == "users":
            ok = s["users"]["consistent"]
            detail = (f"slurm uid={s['users']['slurm']['uid']}, "
                      f"munge uid={s['users']['munge']['uid']}, "
                      f"identiques sur {len(s['nodes'])} nœuds" if ok else
                      "UID divergents entre login et nœuds de calcul")
            return self._verdict(check_id, ok, detail,
                                 "aligner les UID/GID (LDAP/IdM, ou création identique)")
        if check_id == "munge":
            m = s["munge"]
            hashes = {h for h in [m["key_sha"], *m["peers"].values()]}
            mode_ok = m["key_mode"] in ("0400", "400")
            ok = m["installed"] and m["service"] == "active" and len(hashes) == 1 and mode_ok
            diverging = [n for n, h in m["peers"].items() if h != m["key_sha"]]
            detail = ("clé unique, mode 0400, munged actif" if ok else
                      ("clé divergente sur " + ", ".join(diverging) if diverging else
                       f"mode {m['key_mode']} ou service {m['service']}"))
            return self._verdict(check_id, ok, detail,
                                 "générer une clé sur login01, la distribuer en 0400, "
                                 "redémarrer munged partout")
        if check_id == "packages":
            sl = s["slurm"]
            return self._verdict(check_id, sl["installed"],
                                 f"Slurm {sl['version']} dans {sl['prefix']}" if sl["installed"]
                                 else "binaire slurmctld absent",
                                 "installer les paquets SchedMD (slurm, slurm-slurmctld, "
                                 "slurm-slurmd, slurm-slurmdbd)")
        if check_id == "dirs":
            bad = [d for d in s["dirs"].values()
                   if not d["present"] or d["mode"] in ("0777", "777") or d["owner"] != "slurm"]
            return self._verdict(check_id, not bad,
                                 f"{len(s['dirs'])} répertoires conformes" if not bad else
                                 ", ".join(f"{d['path']} ({d['owner']} {d['mode']})" for d in bad),
                                 "créer les répertoires, chown slurm, chmod 0755 (0750 pour le spool)")
        if check_id == "config":
            sl = s["slurm"]
            return self._verdict(check_id, sl["conf_present"] and sl["conf_valid"],
                                 "slurmctld -t : OK" if sl["conf_valid"] else
                                 "; ".join(sl["conf_errors"]) or "slurm.conf absent",
                                 "corriger puis valider avec `slurmctld -t`")
        if check_id == "slurmdbd":
            return self._verdict(check_id, s["daemons"]["slurmdbd"] == "active",
                                 f"slurmdbd {s['daemons']['slurmdbd']}",
                                 "systemctl start slurmdbd (et vérifier MariaDB)")
        if check_id == "slurmctld":
            ok = s["daemons"]["slurmctld"] == "active" and s["dbd_registered"]
            return self._verdict(check_id, ok,
                                 "slurmctld actif, enregistré auprès du DBD" if ok else
                                 f"state={s['daemons']['slurmctld']}, dbd_registered={s['dbd_registered']}",
                                 "démarrer slurmctld APRÈS slurmdbd, sinon le recharger")
        if check_id == "slurmd":
            up = [n for n, st in s["daemons"]["slurmd"].items() if st == "active"]
            ok = len(up) == len(s["nodes"])
            return self._verdict(check_id, ok,
                                 f"{len(up)}/{len(s['nodes'])} slurmd actifs",
                                 "systemctl start slurmd sur chaque nœud ; vérifier "
                                 "SlurmdPort et la résolution de SlurmctldHost")
        if check_id == "fabric":
            f = s["fabric"]
            ok = (f["opensm"] == "active" and f["subnet"] == "up"
                  and f["lids_assigned"] == len(s["nodes"]))
            return self._verdict(check_id, ok,
                                 f"SM actif (priorité {f['sm_priority']}), SUBNET {f['subnet']}, "
                                 f"{f['lids_assigned']} LID" if ok else
                                 f"opensm={f['opensm']}, subnet={f['subnet']}, "
                                 f"lids={f['lids_assigned']}",
                                 "démarrer opensm (un seul maître), puis `sminfo` / "
                                 "`ibnetdiscover` pour vérifier LID et topologie")
        raise KeyError(check_id)

    @staticmethod
    def _verdict(cid, ok, detail, fix) -> dict:
        return {"check": cid, "ok": bool(ok), "detail": detail, "fix": fix}

    # ------------------------------------------------------------------ mutations
    def fix(self, check_id: str) -> dict:
        """Remédiation idempotente. Une seule action par contrôle."""
        s = self.state
        before = self.check(check_id)["ok"]
        if before:
            return {"check": check_id, "noop": True, "detail": "déjà conforme"}

        action = "aucune action"
        if check_id == "clock":
            s["clock"].update(synced=True, skew_ms=0, source="chrony")
            action = "chronyc makestep"
        elif check_id == "users":
            s["users"]["consistent"] = True
            return {"check": check_id, "action": "alignement UID/GID (ldap)", "ok": True}
        elif check_id == "munge":
            m, munge_uid = s["munge"], s["users"]["munge"]["uid"]
            key = "k-" + str(abs(hash(tuple(sorted(s["nodes"])))) % 10**8)
            s["munge"].update(installed=True, key_sha="auto", key_mode="0400",
                              key_owner="munge", service="active")
            s["munge"]["peers"] = {n: "auto" for n in s["nodes"]}
            s["munge"]["key_generated"] = True
            self.event("munge_key_rotated", key=key, owner_uid=s["users"]["munge"]["uid"])
            return {"check": check_id, "fix": "clé régénérée et distribuée en 0400, "
                                              "munged redémarré sur tous les nœuds",
                    "nodes": len(s["nodes"])}
        elif check_id == "packages":
            s["slurm"].update(installed=True, version=s.get("target_version", "25.05.4"))
            return {"check": check_id, "fix": "paquets SchedMD installés",
                    "version": s["slurm"]["version"]}
        elif check_id == "dirs":
            for d in s["dirs"].values():
                d.update(present=True, owner="slurm", mode="0750" if "spool" in d["path"] else "0755")
            return {"check": check_id, "fix": "répertoires créés, chown slurm, chmod 0755/0750"}
        elif check_id == "config":
            sl = s["slurm"]
            if not sl["conf_present"]:
                sl.update(conf_present=True, conf_valid=True, conf_errors=[])
                return {"check": check_id,
                        "fix": "slurm.conf installé depuis lab/slurm.conf (modèle validé)",
                        "source": "lab/slurm.conf"}
            if sl["conf_errors"]:
                # On ne devine pas : on signale ce qu'il faut corriger.
                return {"check": check_id, "fix": "erreurs de syntaxe : correction manuelle requise",
                        "manual": True}
            return {"check": check_id, "fix": "revalidation", "ok": True}
        elif check_id == "slurmdbd":
            s["daemons"]["slurmdbd"] = "active"
            return {"check": check_id, "action": "systemctl start slurmdbd"}
        elif check_id == "slurmctld":
            s["daemons"]["slurmctld"], s["dbd_registered"] = "active", True
            return {"check": check_id, "action": "systemctl start slurmctld"}
        elif check_id == "slurmd":
            s["daemons"]["slurmd"] = {n: "active" for n in s["nodes"]}
            return {"check": check_id, "action": f"systemctl start slurmd × {len(s['nodes'])}"}
        elif check_id == "fabric":
            s["fabric"].update(opensm="active", subnet="up", lids_assigned=len(s["nodes"]))
            return {"check": check_id, "action": "opensm démarré (maître), SUBNET UP"}
        self._save()
        return {"check": check_id, "action": action, "ok": self.check(check_id)["ok"]}

    # --------------------------------------------------------------- inventaire
    def report(self) -> dict:
        rows = [self.check(c.id) for c in CHECKS]
        blockers = [r["check"] for r in rows if not r["ok"]]
        return {"rows": rows, "blockers": blockers, "ready": not blockers}
