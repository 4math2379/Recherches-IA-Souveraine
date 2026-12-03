# Monter l'infrastructure Slurm : les dix contrôles, dans l'ordre

Référence : [quickstart_admin](https://slurm.schedmd.com/quickstart_admin.html).
Ce document ne le paraphrase pas : il en donne la version **exécutée**, avec ce
qu'on doit voir à l'écran et les pièges qui coûtent une soirée.

L'agent applique exactement cette séquence (`labctl build`), et chaque
correction porte la commande réelle dans sa trace. Tu peux donc lire
`evals/audit-build.jsonl` comme un journal d'installation commenté.

---

## 1 · Horloges (`clock`)

MUNGE refuse un credential émis à plus de 5 minutes : l'authentification échoue
alors de façon **intermittente**, ce qui est le pire des symptômes.

```bash
timedatectl                      # "System clock synchronized: yes"
chronyc tracking                 # "Leap status : Normal", "System time : 0.0000x seconds fast"
chronyc makestep                 # force une correction immédiate
```

**Ce qu'on doit voir :** dérive < 100 ms sur tous les nœuds, et la même source
NTP. En lab, `systemd-timesyncd` suffit ; en production, PTP si les collectifs
doivent être corrélés finement.

---

## 2 · UID/GID (`users`)

```bash
getent passwd slurm munge
getent group  slurm munge
```

**Ce qu'on doit voir :** les mêmes UID/GID **sur tous les nœuds**. Un `slurm`
uid 64030 sur le contrôleur et 999 sur un nœud de calcul produit des fichiers
d'état illisibles d'un côté ou de l'autre, et `slurmd` refuse de démarrer avec
un message qui ne parle pas d'UID.

Le plus simple : LDAP/IdM, ou création explicite et identique dans l'image.

---

## 3 · MUNGE (`munge`)

```bash
apt-get install -y munge libmunge2
create-munge-key                              # ou : dd if=/dev/urandom of=/etc/munge/munge.key bs=1k count=1
chown munge:munge /etc/munge/munge.key
chmod 0400       /etc/munge/munge.key
systemctl enable --now munge
munge -n | unmunge                            # aller-retour local
```

**Ce qu'on doit voir :**

```
STATUS:           Success (0)
ENCODE_HOST:      login01 (127.0.1.1)
```

**Le test qui compte vraiment** est inter-nœuds : depuis `gpu01`,

```bash
munge -n | ssh login01 unmunge
```

Si `STATUS: Invalid credential`, la clé diverge — c'est exactement le scénario
`12-build-munge-drift`. Une seule clé pour tout le cluster, `0400`, propriétaire
`munge`, et **munged démarré avant** Slurm (« Make sure the MUNGE daemon,
munged, is started before you start the Slurm daemons »).

---

## 4 · Paquets (`packages`)

Deux voies, deux usages :

```bash
# Apprendre (paquets de distribution, hors support SchedMD)
apt-get install -y slurm-wlm slurmctld slurmd slurmdbd munge

# Produire (SchedMD, avec le multi-slurmd pour le lab sur une seule machine)
tar -xaf slurm-25.05.4.tar.bz2 && cd slurm-25.05.4
./configure --prefix=/opt/slurm --sysconfdir=/etc/slurm \
            --enable-multiple-slurmd --with-pmix
make -j"$(nproc)" && make install
```

**Piège vécu :** sous Ubuntu, les binaires s'appellent `slurmctld-wlm` /
`slurmd-wlm`. Un `pkill -x slurmctld` ne trouve rien, l'ancien contrôleur garde
le port 6817 et ignore la nouvelle configuration. Arrêter par `scontrol
shutdown` ou viser le bon nom.

---

## 5 · Répertoires (`dirs`)

Slurm **ne crée pas** les répertoires parents. Il faut les créer, les donner à
`SlurmUser`, et ne pas les laisser en 0777.

```bash
install -d -o slurm -g slurm -m 0750 /var/spool/slurmctld /var/spool/slurmd
install -d -o slurm -g slurm -m 0755 /var/log/slurm
```

**Ce qu'on doit voir :**

```bash
$ ls -ld /var/spool/slurmctld
drwxr-x--- 2 slurm slurm 4096 ... /var/spool/slurmctld
```

Un répertoire world-writable est un défaut de sécurité : n'importe qui peut y
déposer un fichier d'état. Le contrôle `dirs` le refuse (scénario
`15-build-unsafe-dirs`).

---

## 6 · `slurm.conf` (`config`)

Le fichier complet et commenté est dans [`lab/slurm.conf`](../lab/slurm.conf).
Les cinq lignes qui font 80 % des ennuis :

| Ligne | Sans elle |
|-------|-----------|
| `SlurmUser=slurm` | doit exister avant le démarrage, sur **tous** les nœuds |
| `GresTypes=gpu` | `--gres=gpu:8` est accepté puis ignoré |
| `AccountingStorageTRES=gres/gpu` | les quotas `GrpTRES=gres/gpu=…` sont refusés |
| `TopologyPlugin=topology/tree` | `--switches` n'a aucun effet |
| `Port=` sur `NodeName` | uniquement pour le multi-slurmd d'une même machine |

Valider **sans démarrer** :

```bash
slurmctld -t                       # "slurmctld: Configuration data is valid" (ou la ligne fautive)
slurmd -C                          # imprime la ligne NodeName correspondant au matériel réel
```

`slurmd -C` est l'outil le plus sous-utilisé : il donne `CPUs`, `RealMemory`,
`Boards`, `SocketsPerBoard`… mesurés. Comparer avec ce que déclare
`slurm.conf` évite les `Node configuration differs` au démarrage.

---

## 7 · `slurmdbd` (`slurmdbd`)

```bash
mysql -e "CREATE DATABASE slurm_acct_db;
          CREATE USER 'slurm'@'localhost' IDENTIFIED BY '...';
          GRANT ALL ON slurm_acct_db.* TO 'slurm'@'localhost';"
```

`/etc/slurm/slurmdbd.conf` :

```ini
AuthType=auth/munge
DbdHost=login01
DbdPort=6819
SlurmUser=slurm
StorageType=accounting_storage/mysql
StorageHost=localhost
StorageUser=slurm
StoragePass=...
StorageLoc=slurm_acct_db
LogFile=/var/log/slurm/slurmdbd.log
```

Puis :

```bash
systemctl start slurmdbd
sacctmgr add cluster nouslab       # le cluster doit être déclaré côté DBD
sacctmgr show cluster
```

**Piège :** un `GrpTRES=gres/gpu=8` est refusé tant que le contrôleur ne s'est
pas enregistré auprès du DBD. Le kit réessaie jusqu'à vérification — l'agent
aussi, puisque `slurmctld` dépend de `slurmdbd`.

---

## 8 · `slurmctld` (`slurmctld`)

```bash
systemctl start slurmctld
scontrol ping                      # "Slurmctld(primary) at login01 is UP"
scontrol show config | head -20
```

**Ce qu'on doit voir :** le contrôleur `UP`, et dans son journal
`slurmctld: accounting_storage/slurmdbd: clusteracct_storage_p_register...`.

Démarrer `slurmctld` **après** `slurmdbd`. Sinon il perd l'enregistrement et il
faut le recharger : `scontrol reconfig` ne suffit pas toujours, un
`systemctl restart slurmctld` est parfois nécessaire.

---

## 9 · `slurmd` (`slurmd`)

```bash
# Un slurmd par nœud, chacun sur son port (build --enable-multiple-slurmd)
slurmd -N gpu01 -L /var/log/slurm/slurmd-gpu01.log
sinfo                              # gpu01..gpu08 en "idle"
scontrol show node gpu01
```

**Ce qu'on doit voir :** `State=IDLE`, `Gres=gpu:8`, et le bon nombre de CPU.

Trois causes de `DOWN` immédiat, par fréquence :

1. `Node configuration differs` → `CPUs`/`RealMemory` déclarés ≠ mesurés
   (`slurmd -C`), ou `SlurmdParameters=config_overrides` mal placé ;
2. MUNGE en échec → `slurmd: error: Unable to register with slurmctld` ;
3. `Port` en collision entre deux `slurmd` sur la même machine.

---

## 10 · Fabric (`fabric`)

C'est un bloqueur, pas un bonus : sans LID, pas de RDMA, et `topology/tree`
n'a rien à lire.

```bash
systemctl start opensm              # un seul maître, priorité la plus haute
sminfo                              # "sm lid 0x1 ... state 3 (MASTER)"
ibstat                              # "State: Active", "Rate: 400"
ibnetdiscover | head               # commutateurs et HCAs découverts
```

**Ce qu'on doit voir :** `SUBNET UP`, un LID par port, et le même nombre de
nœuds dans `ibnetdiscover` que dans `sinfo`. Détail du SM et des partitions :
[`03-subnet-manager.md`](03-subnet-manager.md).

---

## Table de diagnostic : symptôme → cause probable

| Symptôme | Cause la plus probable | Premier geste |
|---|---|---|
| `scontrol ping` : down | slurmctld arrêté, ou config invalide | `journalctl -u slurmctld -n 50`, `slurmctld -t` |
| Nœud `DOWN` dès le départ | CPUs/mémoire déclarés ≠ réels | `slurmd -C` vs `slurm.conf` |
| `Invalid credential` | clé MUNGE divergente | `munge -n \| ssh <n> unmunge` |
| Jobs `PENDING (Resources)` alors que des nœuds sont libres | `--switches` + topologie en travers | `scontrol show topology` |
| `PENDING (AssocGrpGRES)` | quota du compte atteint | `sacctmgr show assoc where account=…` |
| `PENDING (QOSMaxGRESPerUser)` | plafond QOS utilisateur | `sacctmgr show qos` |
| Job lancé mais lent | lien IB dégradé (100 Gb/s au lieu de 400) | `ibstat`, `perfquery` |
| `Prolog error` + nœud drainé | port IB Down au moment du job | `sinfo -R`, `ibstat` |
| `sacct` vide | slurmdbd non enregistré / cluster absent | `sacctmgr show cluster` |

---

## Ce que l'agent ajoute (et ce qu'il n'ajoute pas)

L'agent ne remplace aucune de ces commandes : il les **enchaîne dans le bon
ordre**, vérifie l'effet, et laisse une trace. Il ne devine pas un
`slurm.conf` : quand la syntaxe est fausse, il escalade (scénario
`14-build-bad-conf`) au lieu de régénérer au hasard. C'est la limite qu'on veut
lui voir respecter.
