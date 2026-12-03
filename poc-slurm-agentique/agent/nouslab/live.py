"""Backend réel : la même interface que le jumeau, mais branchée sur Slurm et la fabric.

Le harnais repose sur une règle : **un seul jeu d'outils pour les deux mondes**.
`Twin` (simulation) et `LiveCluster` (réel) exposent les mêmes lectures et les
mêmes mutations, donc `Registry`, `Policy`, `Agent` et les planificateurs ne
changent pas d'une ligne. Ce qui change, c'est ce qu'il y a dessous.

Deux garde-fous propres au réel :

  * les mutations sont **désactivées par défaut** (`allow_mutations=False`) —
    on branche d'abord en lecture, on regarde ce que l'agent propose, puis on
    l'autorise explicitement ;
  * deux actions n'ont pas d'équivalent honnête en ligne de commande et sont
    donc **refusées avec un message utile** : `relink` (rétablir un lien demande
    un accès au commutateur ou à UFM, pas une commande locale) et
    `sync_topology` (régénérer topology.conf demande `ibnetdiscover` sur le SM).

Tout passe par des sous-processus nommés, jamais par un shell : les arguments
sont donnés en liste.
"""
from __future__ import annotations

import hashlib
import os.path
import re
import shutil
import subprocess

from .twin import TwinError, explain_pending  # noqa: F401  (explain_pending réexporté)


class LiveError(TwinError):
    """Erreur d'exploitation côté réel (binaire absent, droit refusé, refus volontaire)."""


# --------------------------------------------------------------------------- outils
def _which(binary: str) -> str | None:
    return shutil.which(binary)


def _run(args: list[str], timeout: int = 20) -> tuple[int, str, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, "", f"{args[0]} introuvable"
    except subprocess.TimeoutExpired:
        return 124, "", f"{args[0]} : délai dépassé"


# --------------------------------------------------------------------------- analyse
KV_SPLIT = re.compile(r"\s+(?=[A-Za-z][A-Za-z0-9_]*=)")


def parse_scontrol_kv(line: str) -> dict:
    """`scontrol show … -o` : des `clé=valeur` séparés par des espaces.

    On ne coupe qu'avant un jeton `clé=`, sinon une valeur contenant des espaces
    (« Not responding ») serait tronquée.
    """
    out: dict[str, str] = {}
    for token in KV_SPLIT.split(line.strip()):
        if "=" in token:
            key, _, value = token.partition("=")
            out[key] = value
    return out


def _split_top_level(spec: str) -> list[str]:
    """Découpe sur les virgules *hors crochets* : `gpu[01,03-04]` est un seul item."""
    parts, depth, current = [], 0, ""
    for char in spec:
        if char == "[":
            depth += 1
        elif char == "]":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    parts.append(current)
    return parts


def expand_hostlist(spec: str) -> list[str]:
    """`gpu[01-04],gpu06` → gpu01..gpu04,gpu06. Écrit comme Slurm l'écrit."""
    names: list[str] = []
    for part in _split_top_level(spec):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"([^\[\]]*)\[([^\]]+)\]([^\[\]]*)", part)
        if not m:
            names.append(part)
            continue
        prefix, body, suffix = m.groups()
        for chunk in body.split(","):
            rng = re.fullmatch(r"(\d+)-(\d+)", chunk.strip())
            if rng:
                start, end = rng.groups()
                width = max(len(start), len(end))
                names += [f"{prefix}{i:0{width}d}{suffix}" for i in range(int(start), int(end) + 1)]
            else:
                names.append(f"{prefix}{chunk.strip()}{suffix}")
    return names


STATE_MAP = {
    "idle": "idle", "allocated": "alloc", "alloc": "alloc", "mixed": "mixed",
    "down": "down", "drain": "draining", "draining": "draining", "drained": "drained",
    "reserved": "reserved", "completing": "completing", "fail": "down",
}


def map_state(raw: str) -> tuple[str, str | None]:
    """État Slurm → vocabulaire du POC, avec le motif implicite éventuel."""
    raw = (raw or "").strip().lower()
    flag, reason = "", None
    if raw.endswith("*"):
        raw, flag = raw.rstrip("*"), "*"
    if raw.endswith("~"):
        raw, flag = raw.rstrip("~"), "~"
    state = STATE_MAP.get(raw, raw or "unknown")
    if flag == "*":
        state, reason = "down", "Not responding"
    elif flag == "~":
        state, reason = "drained", "Scheduled for reboot"
    return state, reason


def parse_sinfo_nodes(text: str) -> list[dict]:
    """`sinfo -h -N -o "%N|%T|%G|%C|%E"`."""
    nodes = []
    for line in text.strip().splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 4:
            continue
        name, raw_state, gres, cpus = parts[0], parts[1], parts[2], parts[3]
        reason = parts[4] if len(parts) > 4 else ""
        state, reason_hint = map_state(raw_state)
        alloc, idle, other, total = (int(x) if x.isdigit() else 0 for x in (cpus.split("/") + ["0"] * 4)[:4])
        gpu = 0
        for item in gres.split(","):
            m = re.search(r"gpu(?::[^:]+)?:(\d+)$", item.strip())
            if m:
                gpu = int(m.group(1))
        nodes.append({
            "name": name, "state": state,
            "reason": reason_hint or (None if reason in ("", "None") else reason),
            "gres": {"gpu": gpu},
            # sinfo ne dit pas combien de GPU sont pris ; on ne prétend pas le savoir.
            "gpu_alloc": gpu if state == "alloc" else 0,
            "cpus": total, "alloc_cpus": alloc, "raw_state": parts[1],
        })
    return nodes


def parse_scontrol_node(line: str) -> dict:
    kv = parse_scontrol_kv(line)
    state, hint = map_state(kv.get("State", ""))
    gpu = 0
    m = re.search(r"gres/gpu=(\d+)", kv.get("CfgTRES", "") + kv.get("Gres", ""))
    if m:
        gpu = int(m.group(1))
    elif kv.get("Gres", "").startswith("gpu:"):
        gpu = int(kv["Gres"].split(":")[-1] or 0)
    reason = kv.get("Reason")
    if reason in ("(null)", "None", ""):
        reason = None
    return {
        "name": kv.get("NodeName"), "state": state,
        "reason": hint or reason, "drain_reason": reason,
        "cpus": int(kv.get("CPUTot", 0) or 0),
        "memory_mb": int(kv.get("RealMemory", 0) or 0),
        "gres": {"gpu": gpu}, "gpu_alloc": gpu if state in ("alloc", "mixed") else 0,
        "partition": (kv.get("Partitions") or "").split(",")[0] or None,
        "raw_state": kv.get("State"),
    }


def parse_scontrol_job(line: str) -> dict:
    kv = parse_scontrol_kv(line)
    gpu = 0
    m = re.search(r"gres/gpu=(\d+)", kv.get("TRES", "") + kv.get("ReqTRES", ""))
    if m:
        gpu = int(m.group(1))
    tres = kv.get("TRES", "")
    if not gpu and "gres/gpu" in tres:
        m = re.search(r"gres/gpu=(\d+)", tres)
        gpu = int(m.group(1)) if m else 0
    state = (kv.get("JobState") or "").upper()
    return {
        "id": int(kv.get("JobId", 0) or 0),
        "name": kv.get("JobName") or "",
        "user": kv.get("UserId", "").split("(")[0] or None,
        "account": kv.get("Account") or None,
        "partition": kv.get("Partition") or None,
        "state": state,
        "nodes": [n for n in (kv.get("NodeList") or "").split(",") if n and n != "(null)"],
        "need_nodes": int(kv.get("NumNodes", 0) or 0),
        "gpus": gpu,
        "time_limit": kv.get("TimeLimit") or None,
        "reason": None if kv.get("Reason") in ("None", "(null)", "") else kv.get("Reason"),
        "switches": "Switches" in kv or kv.get("ReqNodeList") not in (None, "(null)"),
        "dependency": None if kv.get("Dependency") in (None, "(null)", "") else kv.get("Dependency"),
    }


def parse_ibstat(text: str) -> list[dict]:
    """`ibstat` : nom de HCA, puis un bloc par port."""
    hcas: list[dict] = []
    current = None
    port = None
    for raw in text.splitlines():
        if not raw.strip():
            continue
        if not raw.startswith((" ", "\t")):                 # ligne de HCA
            current = {"hca": raw.strip(), "ports": []}
            hcas.append(current)
            port = None
            continue
        line = raw.strip()
        m = re.match(r"Port (\d+):", line)
        if m and current is not None:
            port = {"port": int(m.group(1))}
            current["ports"].append(port)
            continue
        if port is None:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "state":
            port["state"] = value
        elif key == "rate":
            port["rate"] = int(value) if value.isdigit() else None
        elif key == "base lid":
            port["lid"] = int(value) if value.isdigit() else 0
        elif key == "sm lid":
            port["sm_lid"] = int(value) if value.isdigit() else 0
        elif key == "physical state":
            port["physical"] = value
    return hcas


def parse_sminfo(text: str) -> dict:
    """`sminfo` : état du subnet manager, tel que le SM le rapporte.

    La sortie varie selon les versions (majuscules, `state 3`, libellés en
    toutes lettres) : on cherche donc les mots-clés plutôt qu'un gabarit.
    """
    out = {"state": "inconnu", "sm_lid": None, "master": False}
    m = re.search(r"sm lid\s+(0x[0-9a-f]+|\d+)", text, re.I)
    if m:
        out["sm_lid"] = m.group(1)
    upper = text.upper()
    for word in ("MASTER", "STANDBY", "DISCOVERING", "DISCOVERY", "INIT", "DOWN"):
        if word in upper:
            out["state"] = "SUBNET_UP" if word == "MASTER" else word
            break
    out["master"] = "MASTER" in upper
    return out


def parse_topology_conf(text: str) -> dict[str, list[str]]:
    """topology.conf (ou `scontrol show topology`) → {commutateur: [nœuds]}."""
    switches: dict[str, list[str]] = {}
    for line in text.splitlines():
        line = line.split("#")[0].strip()
        if not line:
            continue
        kv = parse_scontrol_kv(line)
        names = expand_hostlist(kv.get("SwitchName", ""))
        nodes = expand_hostlist(kv.get("Nodes", ""))
        for name in names:
            switches.setdefault(name, [])
            if nodes:
                switches[name] = sorted(set(switches[name]) | set(nodes))
    return switches


# --------------------------------------------------------------------------- backend
class LiveCluster:
    """Même contrat que `Twin`, adossé à Slurm et à la fabric réels."""

    def __init__(self, allow_mutations: bool = False, dry_run: bool = True,
                 protected_nodes: list[str] | None = None,
                 topology_conf: str = "/etc/slurm/topology.conf",
                 ib_host: str | None = None):
        self.allow_mutations = allow_mutations
        self.dry_run = dry_run
        self.topology_conf = topology_conf
        self.ib_host = ib_host                 # ex. "gpu01" : ibstat via ssh
        self.protected = list(protected_nodes or [])
        # Le contrat attendu par la politique de nœuds protégés.
        self.state = {"nodes": [{"name": n, "protected": True} for n in self.protected]}
        self.events: list[dict] = []

    # ------------------------------------------------------------ plomberie
    def _mutation(self, binary: str, args: list[str], note: str = "") -> dict:
        """Refus explicite avant toute autre vérification, puis exécution tracée."""
        if not self.allow_mutations:
            raise LiveError(
                f"backend live en lecture seule : relancer avec --allow-mutations pour "
                f"exécuter « {binary} {' '.join(args)} »")
        return self._write([self._require(binary), *args], note)

    def _require(self, binary: str) -> str:
        path = _which(binary)
        if not path:
            raise LiveError(f"{binary} introuvable sur cet hôte : le backend live suppose "
                            f"l'outillage Slurm/InfiniBand installé (voir docs/04).")
        return path

    def _read(self, args: list[str]) -> str:
        rc, out, err = _run(args)
        if rc != 0:
            raise LiveError(f"{' '.join(args)} → code {rc} : {err.strip() or out.strip()}")
        return out

    def _write(self, args: list[str], reason: str = "") -> dict:
        """Toute mutation passe par ici : refus par défaut, trace obligatoire."""
        if not self.allow_mutations:
            raise LiveError(
                "backend live en lecture seule : relancer avec --allow-mutations "
                f"pour exécuter « {' '.join(args)} »")
        self.events.append({"action": args, "reason": reason})
        if self.dry_run:
            return {"dry_run": True, "command": " ".join(args), "reason": reason}
        rc, out, err = _run(args, timeout=40)
        if rc != 0:
            raise LiveError(f"{' '.join(args)} → code {rc} : {err.strip() or out.strip()}")
        return {"command": " ".join(args), "stdout": out.strip()}

    def fingerprint(self) -> str:
        try:
            blob = self.status()
        except LiveError:
            return "live-indisponible"
        return hashlib.sha256(str(sorted(blob.items())).encode()).hexdigest()[:12]

    # ------------------------------------------------------------- lectures
    def _nodes(self) -> list[dict]:
        return parse_sinfo_nodes(self._read([self._require("sinfo"), "-h", "-N",
                                             "-o", "%N|%T|%G|%C|%E"]))

    def status(self) -> dict:
        nodes = self._nodes()
        by_state: dict[str, int] = {}
        for n in nodes:
            by_state[n["state"]] = by_state.get(n["state"], 0) + 1
        jobs_raw = self._read([self._require("squeue"), "-h", "-o", "%T"])
        states = [ln.strip() for ln in jobs_raw.splitlines() if ln.strip()]
        gpus_total = sum(n["gres"]["gpu"] for n in nodes)
        return {
            "cluster": "live",
            "nodes": {"total": len(nodes), "by_state": by_state},
            "jobs": {
                "running": sum(1 for s in states if s == "RUNNING"),
                "pending": sum(1 for s in states if s == "PENDING"),
                "other": sum(1 for s in states if s not in ("RUNNING", "PENDING")),
            },
            "gpus": {"total": gpus_total,
                     "allocated": sum(n["gpu_alloc"] for n in nodes)},
            "partitions": [],
            "fabric": self.fabric_status()["summary"],
            "fingerprint": "live",
        }

    def list_nodes(self, state: str | None = None) -> list[dict]:
        """Même forme que le jumeau : leaf et ib restent None (sinon on inventerait)."""
        return [{"name": n["name"], "state": n["state"], "reason": n.get("reason"),
                 "gpus": n["gres"]["gpu"], "leaf": None, "ib": None}
                for n in self._nodes() if not state or n["state"] == state]

    def node_inspect(self, name: str) -> dict:
        out = self._read([self._require("scontrol"), "show", "node", name, "-o"])
        node = parse_scontrol_node(out.strip().splitlines()[0])
        node["fabric"] = self._local_fabric_view()
        return node

    def job_inspect(self, job_id: int) -> dict:
        out = self._read([self._require("scontrol"), "show", "job", str(job_id), "-o"])
        return parse_scontrol_job(out.strip().splitlines()[0])

    def job(self, job_id: int) -> dict:
        return self.job_inspect(int(job_id))

    def _jobs(self) -> dict[int, dict]:
        out = self._read([self._require("squeue"), "-h", "-o",
                          "%i|%T|%r|%u|%a|%D|%b|%P|%M|%l|%j"])
        jobs = {}
        for line in out.strip().splitlines():
            f = [p.strip() for p in line.split("|")]
            if len(f) < 11:
                continue
            gpu = 0
            m = re.search(r"gpu(?::[^:]+)?:(\d+)", f[6])
            if m:
                gpu = int(m.group(1))
            jobs[int(f[0])] = {
                "id": int(f[0]), "state": f[1], "reason": None if f[2] in ("None", "") else f[2],
                "user": f[3], "account": f[4], "need_nodes": int(f[5] or 0),
                "gpus": gpu, "partition": f[7], "nodes": [],
                "switches": False, "name": f[10],
            }
        return jobs

    def pending_reason(self, job_id: int) -> dict:
        jobs = self._jobs()
        job = jobs.get(int(job_id))
        if job is None:
            job = self.job_inspect(job_id)
        if job["state"] != "PENDING":
            return {"job": int(job_id), "pending": False, "state": job["state"]}
        idle = [n["name"] for n in self._nodes()
                if n["state"] == "idle" and n["gres"]["gpu"] > 0]
        return explain_pending(job, idle)

    def _local_fabric_view(self) -> dict:
        """Vue fabric locale : ce qu'on peut dire depuis cet hôte, sans mentir."""
        args = [self._require("ibstat")]
        if self.ib_host:
            args = ["ssh", self.ib_host, "ibstat"]
        text = self._read(args)
        ports = [p for h in parse_ibstat(text) for p in h["ports"]]
        if not ports:
            return {"link": None, "state": "inconnu", "rate": None, "detail": "aucun port HCA"}
        worst = next((p for p in ports if p.get("state") != "Active"), ports[0])
        return {"link": None, "state": worst.get("state"), "rate": worst.get("rate"),
                "detail": f"{len(ports)} port(s) HCA vus depuis {self.ib_host or 'cet hôte'}"}

    def fabric_status(self) -> dict:
        sm = {"state": "inconnu", "master": False, "sm_lid": None}
        if _which("sminfo"):
            try:
                sm = parse_sminfo(self._read(["sminfo"]))
            except LiveError as exc:
                sm = {"state": "indisponible", "master": False, "sm_lid": None,
                      "detail": str(exc)}
        hcas = []
        if _which("ibstat"):
            hcas = parse_ibstat(self._read(["ibstat"]))
        ports = [{"hca": h["hca"], **p} for h in hcas for p in h["ports"]]
        down = [p for p in ports if p.get("state") != "Active"]
        return {
            "summary": {"switches": None, "server_links": len(ports), "uplinks": None,
                        "down": len(down), "sm": sm.get("state")},
            "sm": sm,
            "hcas": hcas,
            "links": [{"id": f"{p['hca']}:{p['port']}", "kind": "local", "node": self.ib_host,
                       "state": p.get("state"), "status": p.get("physical"),
                       "rate": p.get("rate"), "errors": 0} for p in ports],
            "down_links": [],
            "note": ("vue partielle : ibstat ne montre que les HCAs de cet hôte. La carte "
                     "complète (commutateurs, liens serveur) demande ibnetdiscover côté SM."),
        }

    def topology_check(self) -> dict:
        declared: dict[str, list[str]] = {}
        path = self.topology_conf
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                declared = parse_topology_conf(fh.read())
        actual: dict[str, list[str]] = {}
        if _which("scontrol"):
            try:
                actual = parse_topology_conf(
                    self._read(["scontrol", "show", "topology"]))
            except LiveError:
                actual = {}
        drift = []
        for leaf, nodes in actual.items():
            if leaf not in declared:
                drift.append({"type": "switch_absent_declaration", "switch": leaf, "nodes": nodes})
            elif sorted(declared[leaf]) != sorted(nodes):
                drift.append({"type": "membership_mismatch", "switch": leaf,
                              "declared": sorted(declared[leaf]), "actual": sorted(nodes)})
        return {"declared": declared, "actual": actual, "drift": drift, "in_sync": not drift,
                "generated_by": "ib2slurm.py",
                "note": ("la comparaison porte sur topology.conf et la vue du contrôleur ; "
                         "confronter à la fabric découverte demande ibnetdiscover (ib2slurm.py)")}

    def logs(self, unit: str, lines: int = 40) -> list[str]:
        if _which("journalctl"):
            rc, out, _ = _run(["journalctl", "-u", unit, "-n", str(int(lines)), "--no-pager"])
            if rc == 0 and out.strip():
                return out.strip().splitlines()
        candidates = {"slurmctld": "/var/log/slurm/slurmctld.log",
                      "slurmdbd": "/var/log/slurm/slurmdbd.log",
                      "opensm": "/var/log/opensm.log"}
        path = candidates.get(unit)
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                return fh.read().splitlines()[-int(lines):]
        raise LiveError(f"journal {unit} illisible (ni journalctl, ni {path})")

    # ------------------------------------------------------------ mutations
    def drain(self, name: str, reason: str) -> dict:
        if not reason:
            raise LiveError("un drain sans motif est un drain que personne n'osera lever")
        return self._mutation("scontrol", ["update", f"NodeName={name}",
                                           "State=DRAIN", f"Reason={reason}"], note=reason)

    def resume(self, name: str) -> dict:
        return self._mutation("scontrol", ["update", f"NodeName={name}", "State=RESUME"])

    def requeue(self, job_id: int) -> dict:
        return self._mutation("scontrol", ["requeue", str(int(job_id))])

    def cancel(self, job_id: int) -> dict:
        return self._mutation("scancel", [str(int(job_id))])

    def relink(self, link_id: str) -> dict:
        raise LiveError(
            "relink n'a pas d'équivalent local honnête : rétablir un lien demande le "
            "commutateur (MLNX-OS / mlxlink) ou UFM. L'agent doit escalader, pas simuler.")

    def sync_topology(self) -> dict:
        raise LiveError(
            "sync_topology exige ibnetdiscover sur le SM : lancer votre ib2slurm.py sur "
            "l'hôte du SM, puis `scontrol reconfig`. L'agent n'invente pas topology.conf.")

    def reconfigure(self) -> dict:
        return self._mutation("scontrol", ["reconfig"])
