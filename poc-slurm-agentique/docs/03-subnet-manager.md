# Le subnet manager : ce qui rend la fabric utilisable

Une fabric InfiniBand n'est pas un réseau Ethernet : il n'y a pas de table de
routage dans les commutateurs. Quelqu'un doit **calculer** les tables et les
pousser dans chaque commutateur. Ce quelqu'un, c'est le subnet manager (SM).

Sans SM : la fabric reste en `INIT`, aucun LID n'est attribué, aucune route
n'existe. Les câbles sont branchés, les LEDs sont vertes, et rien ne fonctionne.

---

## Ce que fait le SM, concrètement

1. **Découverte** — parcourt la fabric et construit la carte des nœuds, ports
   et commutateurs (`ibnetdiscover` lit le résultat).
2. **Attribution des LID** — 16 bits par port, adressage local au subnet.
3. **Calcul des routes** — selon le moteur choisi (`minhop`, `updown`,
   `torus-2QoS`…), puis écriture des tables de commutation.
4. **Partitions (P_Key)** — cloisonnement logique, l'équivalent d'un VLAN.
5. **Surveillance** — détecte les changements de lien et re-route.

---

## Élection : un maître, des secours

Plusieurs SM peuvent tourner ; **un seul** est maître. L'élection se fait sur la
priorité (`sm_priority`), la plus haute gagne.

```ini
# /etc/opensm/opensm.conf — maître
sm_priority 15
routing_engine torus-2QoS
```

```bash
sminfo                 # "sm lid 0x1 ... state 3 (MASTER)"
```

**Piège classique :** deux SM à la même priorité → élection instable, re-routage
en boucle, latence qui s'effondre par intermittence. Un seul maître, les autres
en priorité 5 (secours), et on vérifie après chaque redémarrage.

Sur les commutateurs managés NVIDIA, le SM embarqué (MLNX-OS) peut être maître ;
UFM est la version « appliance » avec interface, télémétrie et haute
disponibilité. OpenSM reste la référence pour comprendre et pour le lab.

---

## Vérifier l'état, dans l'ordre

```bash
ibstat                     # par HCA : State: Active, Rate: 400, Physical state: LinkUp
sminfo                     # le SM répond, et on sait s'il est maître
ibnetdiscover | grep -c Switch
iblinkinfo                 # chaque lien : largeur, vitesse, état
ibdiagnet -r               # rapport complet : erreurs, drops, routage, firmware
```

**Ce qu'on doit voir :**

- `State: Active` sur **tous** les ports serveur ;
- `Rate: 400` (NDR) ou `200` (HDR) — un port `Active` à 100 Gb/s est une
  dégradation, pas une panne : c'est le pire cas, parce que rien n'échoue ;
- `SUBNET UP` et un LID par port ;
- `ibdiagnet -r` sans erreur de type `symbol errors` croissants.

---

## Partitions et P_Key : le cloisonnement

```ini
# partitions.conf
Default=0x7fff, ipoib : ALL=full ;
gpu   =0x8001, ipoib : ALL=full ;
lab-a =0x8002, ipoib : gpu[01-04]=full ;
```

Un port ne peut parler qu'aux ports qui partagent une P_Key. C'est ce qui isole
deux locataires sur la même fabric — et ce que Slurm ne sait pas faire à ta
place : côté ordonnanceur, on associe une partition à un job, côté SM on crée la
P_Key correspondante.

UFM automatise ce couplage (API) ; avec OpenSM, on édite `partitions.conf` et on
recharge (`sminfo: reconfig`).

---

## Du réseau à l'ordonnanceur : `topology.conf`

`ibnetdiscover` donne la carte ; `ib2slurm.py` la traduit en `topology.conf` :

```
SwitchName=leaf1  Switches=spine[1-2]  Nodes=gpu[01-04]
SwitchName=leaf2  Switches=spine[1-2]  Nodes=gpu[05-08]
SwitchName=spine[1-2]
```

Slurm s'en sert pour répondre à « ces nœuds sont-ils sous la même feuille ? »,
donc pour tenir `--switches=1` : un job MPI reste dans une branche du fat-tree
au lieu de traverser les épines.

```bash
scontrol show topology
srun -N8 --switches=1 hostname      # doit rester sous une seule feuille
```

**La panne sournoise :** une commutation faite sans régénérer `topology.conf`.
Rien n'échoue ; le placement devient simplement faux, et les collectifs
traversent la fabric sans raison. C'est exactement ce que détecte le scénario
`08-topology-drift` : le fichier dit `leaf2`, la fabric découvre `leaf3`.

---

## Sur une fabric simulée (niveau 0)

Le lab de ce dépôt s'appuie sur `ibsim` : un simulateur qui remplace
`/dev/umad` par une socket et permet de faire tourner OpenSM et les outils
`infiniband-diags` **sans matériel**.

```bash
./ibsim/ibsim -s fabric.net &                        # la fabric
LD_PRELOAD=./umad2sim/libumad2sim.so opensm -f - &   # le SM
LD_PRELOAD=./umad2sim/libumad2sim.so ibnetdiscover   # la carte
```

La console `ibsim` permet de couper un lien (`Unlink`) et de le remettre
(`Link`) : c'est ainsi qu'on rejoue une panne de câble, et c'est ce que fait
`repair_link` côté agent.

**Limite :** ibsim ne prouve rien sur le matériel (firmware, FEC, câbles,
température). Il prouve qu'on comprend le SM, les LID et le routage — ce qui est
déjà l'essentiel du métier.

---

## Ce que l'agent vérifie (et pourquoi dans cet ordre)

| Contrôle | Outil | Pourquoi avant le suivant |
|---|---|---|
| SM élu | `sminfo` | sans maître, aucun LID n'existe |
| Lien serveur `Up` | `ibstat` / `iblinkinfo` | un port `Down` ne peut pas recevoir de LID |
| `SUBNET UP` | `sminfo` | la découverte doit être terminée |
| LID sur **tous** les nœuds | `ibnetdiscover` | 7 LID sur 8 = panne partielle, pas succès |
| Topologie alignée | `scontrol show topology` | sinon le placement est faux sans échouer |

C'est cette séquence que déroule `13-build-no-sm`, et l'ordre n'est pas
décoratif : démarrer `opensm` sur une fabric dont un lien est coupé donne un
`SUBNET UP` partiel qui trompe tout le monde.
