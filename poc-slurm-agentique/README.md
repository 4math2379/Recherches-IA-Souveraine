# POC — agent de montage et d'exploitation d'un cluster Slurm sur fabric InfiniBand

Prolonge le rapport [Slurm pour clusters GPU souverains](../../rapports/slurm/slurm-clusters-gpu-souverains.html)
et le [lab InfiniBand niveau 0](../../rapports/nvidia-infiniband/lab-infiniband-local.html).

**L'idée :** un agent qui monte l'infrastructure (MUNGE → `slurm.conf` → démons →
subnet manager) et qui l'exploite (diagnostic d'incident, drain, remise en
service), avec des garde-fous dans le code — pas dans le prompt — et 16 évals
qui prouvent le comportement.

Tout tourne **sans cluster, sans root, sans réseau** : le jumeau reproduit les
sémantiques qui comptent (états de nœuds, raisons de mise en attente, liens IB,
dérive de topologie), ce qui permet de casser des choses sans risque et de
rejouer un incident à l'identique.

---

## En trois commandes

```bash
cd poc-slurm-agentique

python3 agent/labctl.py build          # monte un cluster depuis une machine nue
python3 agent/labctl.py run 01-node-down-ib   # rejoue une panne de lien IB
python3 evals/run_evals.py             # les 16 scénarios, avec assertions
python3 -m unittest discover -s tests  # analyseurs du backend réel

# sur le lab réel (0+) : lecture seule par défaut, mutations sous deux clés
python3 agent/labctl.py --backend live status
python3 agent/labctl.py --backend live --allow-mutations --execute drain ...
```

Aucune dépendance : Python 3.10+, bibliothèque standard uniquement.

---

## Ce que tu vois

```
objectif   : Monter le cluster Slurm sur cette machine
verdict    : SUCCESS
  ok  02 fix_step(check=clock)  → chronyc makestep && chronyc tracking
  ok  08 fix_step(check=munge)  → dd if=/dev/urandom of=/etc/munge/munge.key … &&
                                   chmod 0400 … && systemctl restart munge
  …
10 étape(s) corrigée(s), dans l'ordre des dépendances :
  · clock      chronyc makestep
  · users      alignement UID/GID (ldap)
  · munge      clé régénérée et distribuée en 0400, munged redémarré sur tous les nœuds
  · packages   paquets SchedMD installés
  · dirs       répertoires créés, chown slurm, chmod 0755/0750
  · config     slurm.conf installé depuis lab/slurm.conf (modèle validé)
  · slurmdbd   systemctl start slurmdbd
  · slurmctld  systemctl start slurmctld
  · slurmd     systemctl start slurmd × 8
  · fabric     opensm démarré (maître), SUBNET UP
```

Chaque ligne est une **commande réelle**, pas une intention. C'est le support
pédagogique : on lit ce que l'agent fait, et on peut le refaire à la main.

---

## Structure

```
poc-slurm-agentique/
├── docs/            le parcours, en six étapes (à lire dans l'ordre)
│   ├── 00-parcours.md              vue d'ensemble + critères de sortie
│   ├── 01-montage-slurm.md         les 10 contrôles de quickstart_admin, exécutés
│   ├── 02-node-manager.md          slurmd, états, drain, prolog, cgroups, GRES
│   ├── 03-subnet-manager.md        SM, élection, LID, routage, partitions, topology.conf
│   └── 04-agent-operationnel.md    outils, garde-fous, audit, évals, brancher un LLM
├── lab/             les états et les configurations réelles
│   ├── cluster.json                jumeau d'un cluster 8 nœuds / 64 GPU
│   ├── node.json                   hôte sain (référence des évals)
│   ├── node-fresh.json             machine nue (état de départ du montage)
│   ├── slurm.conf  topology.conf  gres.conf  cgroup.conf  opensm.conf
│   └── prolog-ib.sh  epilog-ib.sh  contrôle de santé IB avant chaque job
├── agent/
│   ├── nouslab/                    twin, live, host, outils, politique, audit, boucle
│   ├── labctl.py                   console (status, build, run, audit, explain)
│   └── mcp_server.py               serveur MCP stdio (19 outils)
├── evals/
│   ├── scenarios.json              16 scénarios (11 exploitation, 5 montage)
│   └── run_evals.py                harnais + assertions
└── tests/
    └── test_live_parsers.py         analyseurs du backend réel + garde-fous
```

---

## Les garde-fous, concrètement

| Règle | Effet observable |
|---|---|
| rayon d'action | `07-leaf-blast-radius` : 2 drains passent, le 3ᵉ est refusé, l'agent escalade |
| approbation | `06-stuck-job-denied` : `scancel` refusé → le job reste `COMPLETING`, l'agent n'insiste pas |
| portée | `06b-cancel-other-tenant` : annuler le job d'un autre locataire est refusé |
| protection | `10-drain-protected` : drainer `login01` est refusé |
| ordre des dépendances | `fix_step("slurmctld")` échoue si `slurmdbd` n'est pas vert |
| ne pas deviner | `14-build-bad-conf` : `slurm.conf` invalide → escalade, pas de régénération au hasard |

L'audit est **chaîné** (hash de l'entrée précédente) : `labctl audit` détecte
toute suppression ou réécriture.

---

## Brancher sur le vrai lab

Le backend `live` est en place : même surface d'outils, mêmes garde-fous, mais
les lectures viennent de `scontrol`/`sinfo`/`ibstat` et les écritures de
`scontrol update`/`scancel`. Détail, table de correspondance et refus
volontaires (`repair_link`, `sync_topology`) :
[`docs/04-agent-operationnel.md`](docs/04-agent-operationnel.md#le-backend-réel--livecluster).

---

## Limites

- Le jumeau ne prouve rien sur le matériel (firmware, câbles, FEC) : il prouve
  qu'on comprend les états, les raisons d'attente et le routage.
- Pas d'ordonnancement réel : `sched/backfill`, les priorités multifactorielles
  et les quotas ne sont pas simulés, seulement leurs **effets observables**.
- Les évals utilisent un planificateur à règles : c'est voulu, pour que
  l'échec soit reproductible. Un LLM se branche derrière la même interface, et
  doit passer les mêmes évals.

---

## Sources

- [Slurm — Quick Start Administrator Guide](https://slurm.schedmd.com/quickstart_admin.html)
- [Slurm — slurm.conf](https://slurm.schedmd.com/slurm.conf.html), [gres.conf](https://slurm.schedmd.com/gres.conf.html), [topology.conf](https://slurm.schedmd.com/topology.conf.html)
- [MUNGE](https://dun.github.io/munge/), [OpenSM / infiniband-diags](https://github.com/linux-rdma/opensm)
- [ibsim](https://github.com/linux-rdma/ibsim) — topologie au format `ibnetdiscover`
