# Le nœud de calcul : ce que fait vraiment slurmd

`slurmd` est le « node manager » de Slurm. Ce n'est pas un agent qui exécute des
ordres à distance : il **enregistre** le nœud auprès du contrôleur, il **rend
compte** de ses ressources, et il **lance** les tâches dans un contenant.

---

## Cycle de vie

```
slurmd démarre
   │  enregistrement (MUNGE) vers SlurmctldHost:6817
   ▼
IDLE ──── job ────► ALLOC ──── fin ────► IDLE
   │                   │
   │ DRAIN             │ DRAIN
   ▼                   ▼
DRAINED            DRAINING ──► DRAINED
```

| État | Signification | Qui le provoque |
|---|---|---|
| `IDLE` | enregistré, libre | slurmd |
| `ALLOC` | entièrement alloué | slurmctld |
| `MIXED` | partiellement alloué (certains GPU libres) | slurmctld |
| `DOWN` | ne répond pas | slurmd absent, réseau, config |
| `DRAINING` | finit ses jobs, n'en accepte plus | opérateur, prolog, health check |
| `DRAINED` | vide, hors service | opérateur |
| `FAIL` / `FAILING` | nœud défaillant détecté | `scontrol update state=FAIL` |

**Nuance qui piège tout le monde :** `DOWN` et `DRAINED` ne se réparent pas de
la même façon. `DOWN` = slurmd ne parle plus au contrôleur ; il faut d'abord
que le nœud redevienne joignable, puis `resume`. `DRAINED` = le nœud va bien,
c'est nous qui l'avons sorti ; un `resume` suffit.

```bash
scontrol show node gpu07              # état, motif, GRES, CPUs
scontrol show node gpu07 -d           # "details" : pourquoi il est dans cet état
scontrol update NodeName=gpu07 State=DRAIN Reason="ECC sur GPU3"
scontrol update NodeName=gpu07 State=RESUME
scontrol reboot ASAP gpu07            # drain + reboot + retour automatique
```

`Reason=` est **la** discipline d'exploitation : un nœud drainé sans motif est
un nœud que personne n'osera remettre en service. L'agent impose un motif
obligatoire dans l'outil `drain_node` — ce n'est pas cosmétique.

---

## Prolog / epilog : là où la fabric entre dans l'ordonnanceur

```ini
Prolog=/etc/slurm/prolog-ib.sh
PrologFlags=Alloc        # aussi pour salloc/srun, pas seulement sbatch
Epilog=/etc/slurm/epilog-ib.sh
```

Le prolog s'exécute **avant** le job, sur le nœud alloué. Une sortie non nulle
fait échouer le job (`Prolog error`) et, avec `PrologFlags=Alloc`, draine le
nœud. C'est le seul endroit où l'on peut refuser un nœud dont le lien
InfiniBand est tombé entre deux jobs.

Effet observable :

```bash
$ srun -N4 hostname
srun: Prolog failure on node gpu04
$ sinfo -R
REASON        USER  TIMESTAMP            NODELIST
Prolog error  root  2026-12-03T10:39:09  gpu04
```

Version complète : [`lab/prolog-ib.sh`](../lab/prolog-ib.sh).

---

## cgroups : confiner pour de vrai

```ini
ProctrackType=proctrack/cgroup
TaskPlugin=task/cgroup,task/affinity
```

Sans `task/cgroup` + `ConstrainDevices=yes`, un job qui demande 2 GPU en voit 8
et peut saturer la mémoire du nœud. Le confinement est ce qui rend
`--gres=gpu:2` **vrai**.

Vérifier :

```bash
scontrol show node gpu01 | grep -i tres      # GRES alloués vs totaux
systemd-cgls /sys/fs/cgroup/system.slice/slurmstepd.scope
```

Sur cgroup v2, `ConstrainDevices` exige `dbus` à la compilation ; sans lui, le
paramètre est ignoré silencieusement.

---

## GRES : déclarer les GPU

```ini
# slurm.conf
GresTypes=gpu
# gres.conf
NodeName=gpu[01-08] Name=gpu Type=h200 File=/dev/shm/fake-gpu%n.%d   # lab
# production :
NodeName=gpu[01-08] Name=gpu Type=h200                                # + AutoDetect=nvml
```

**Piège :** une ligne `gres.conf` sans `File=` (ou sans autodétection compilée)
est ignorée sans erreur — le nœud annonce `Gres=0`, et tous les jobs `--gres`
restent `PENDING (Resources)` alors que les nœuds sont `IDLE`. C'est le
scénario `09-gres-mismatch`, vu de l'autre côté : ici le nœud annonce 8 et n'en
expose que 7.

---

## Plusieurs slurmd sur une machine (lab)

Compiler avec `--enable-multiple-slurmd`, puis un démon par nœud simulé :

```bash
slurmd -N gpu01 -L /var/log/slurm/slurmd-gpu01.log
slurmd -N gpu02 -L /var/log/slurm/slurmd-gpu02.log
```

Chaque nœud a son port dans `slurm.conf` (`Port=170[01-08]`). Deux démons sur le
même port = le second meurt avec `Address already in use`, et le nœud reste
`DOWN` sans explication dans `sinfo`.

Limite honnête : ces nœuds partagent le même noyau, les mêmes CPU et la même
mémoire. C'est parfait pour apprendre l'ordonnancement, les états et la
comptabilité ; ce n'est pas une mesure de performance.

---

## Ce qu'un agent doit savoir ne pas faire

- `resume` un nœud dont le lien est encore `Down` : il retombera en panne au
  premier job (l'outil `undrain_node` le refuse explicitement) ;
- `drain` un nœud déjà `DOWN` : c'est un non-sens, le motif écraserait la vraie
  cause (`drain` lève alors une erreur) ;
- `resume` en masse après un incident : le rayon d'action est borné par la
  politique, pas par la bonne volonté de l'agent.
