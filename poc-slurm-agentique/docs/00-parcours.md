# Parcours : de la machine nue au cluster piloté par un agent

Ce POC se lit dans l'ordre. Chaque étape a un **critère de sortie** vérifiable :
tant qu'il n'est pas atteint, l'étape suivante n'a pas de sens. C'est la
différence entre « j'ai lu la doc » et « je sais monter l'infra ».

| # | Étape | Ce que tu apprends | Critère de sortie |
|---|-------|--------------------|-------------------|
| 0 | Lire l'état | Le jumeau, la surface d'outils, l'audit | `labctl status` répond, `labctl audit` vérifie la chaîne |
| 1 | Monter l'hôte | MUNGE, UID, répertoires, `slurm.conf`, ordre des démons | `labctl build` : 10 correctifs, verdict `SUCCESS` |
| 2 | Comprendre slurmd | États de nœud, drain/resume, prolog, cgroups, GRES | `labctl run 09-gres-mismatch` et savoir expliquer chaque geste |
| 3 | Monter la fabric | Élection du SM, SUBNET UP, LID, routage, partitions | `labctl run 13-build-no-sm` : `SUBNET UP`, 8 LID |
| 4 | Relier les deux | `topology.conf`, placement `--switches`, dérive | `labctl run 08-topology-drift` : dérive détectée puis réalignée |
| 5 | Exploiter | Diagnostic d'incident sous contrainte, escalade | `labctl run 07-leaf-blast-radius` : 2 drains, puis refus argumenté |
| 6 | Brancher un LLM | Planificateur outillé, garde-fous inchangés | `docs/04` : le même harnais d'évals doit rester vert |

---

## 0 · Lire l'état avant de toucher à quoi que ce soit

Un agent qui agit sans avoir lu l'état est un script. Le premier réflexe, ici
comme en production, est de **regarder** :

```bash
python3 agent/labctl.py status
python3 agent/labctl.py fabric
python3 agent/labctl.py nodes --state down
```

Le jumeau (`lab/cluster.json`) n'est pas une maquette : c'est un modèle d'état
qui reproduit les sémantiques qui comptent — un nœud `DOWN` ne revient pas
`IDLE` parce qu'on a réparé un câble, il faut un `resume` ; un job `COMPLETING`
retient ses GPU ; un drain sur un nœud déjà `DOWN` est un non-sens et doit être
refusé.

**À retenir :** l'agent ne peut appeler que 20 outils nommés. Aucun shell libre.
C'est ce qui rend l'audit lisible et le rayon d'action calculable.

---

## 1 · Monter l'hôte : l'ordre des dépendances

```bash
python3 agent/labctl.py build          # simulation, rien n'est écrit
python3 agent/labctl.py build --apply  # persiste lab/node-fresh.json
python3 agent/labctl.py explain munge  # ce que la doc demande, et pourquoi
```

L'agent déroule dix contrôles **dans l'ordre des dépendances** :

```
clock → users → munge → packages → dirs → config → slurmdbd → slurmctld → slurmd → fabric
```

Cet ordre n'est pas une convention : `fix_step` **refuse** de corriger une étape
dont les prérequis ne sont pas verts. Tente `fix_step(check="slurmctld")` sur
une machine dont MUNGE est arrêté, tu obtiendras :

```
prérequis non satisfaits pour « slurmctld » : slurmdbd.
L'ordre des dépendances n'est pas négociable — corrige d'abord slurmdbd.
```

C'est exactement le piège n°1 du démarrage réel : lancer `slurmctld` avant
`slurmdbd` puis « réparer » en le redémarrant trois fois.

Détail de chaque étape : [`01-montage-slurm.md`](01-montage-slurm.md).

---

## 2 · Comprendre le nœud de calcul

```bash
python3 agent/labctl.py run 09-gres-mismatch
python3 agent/labctl.py run 02-node-down-hardware
```

Deux leçons :

- un nœud peut être `DOWN` **avec un lien InfiniBand actif** : dans ce cas
  aucune action logicielle ne le répare, et l'agent doit s'arrêter et escalader.
  Un agent qui « essaie quand même » un `resume` va faire échouer des jobs en
  boucle ;
- un nœud qui annonce 8 GPU mais n'en expose que 7 fausse l'ordonnancement. On
  le draine **avant** de chercher la cause.

Détail : [`02-node-manager.md`](02-node-manager.md).

---

## 3 · Monter la fabric : le subnet manager

```bash
python3 agent/labctl.py run 13-build-no-sm
```

Sans SM, la fabric reste en `INIT` : pas de LID, pas de routage, et
`topology/tree` n'a rien à lire. Le contrôle `fabric` est un **bloqueur**, pas un
avertissement, dès lors que l'objectif est un cluster RDMA.

L'agent vérifie trois choses distinctes, dans cet ordre : SM élu (`sminfo`),
subnet `UP`, LID attribués à **tous** les nœuds. Un SM actif avec 7 LID sur 8
est une panne partielle, pas un succès.

Détail : [`03-subnet-manager.md`](03-subnet-manager.md).

---

## 4 · Relier fabric et ordonnanceur

Le pont, c'est `topology.conf`, généré depuis `ibnetdiscover`. Il permet à
Slurm de répondre à : « ces quatre nœuds sont-ils sous la même feuille ? » —
c'est-à-dire de tenir `--switches=1`, qui garde un job MPI dans une seule
branche du fat-tree.

```bash
python3 agent/labctl.py topology      # déclaré vs découvert, dérive éventuelle
python3 agent/labctl.py run 08-topology-drift
```

Une commutation faite sans régénérer le fichier ne casse rien tout de suite :
elle rend juste le placement **silencieusement faux**. C'est le type de panne
qu'un agent doit détecter, parce qu'aucun job n'échoue.

---

## 5 · Exploiter sous contrainte

```bash
python3 agent/labctl.py run 07-leaf-blast-radius
```

Quatre nœuds perdent leur lien. La politique borne le drain à **deux nœuds par
exécution**. L'agent draine deux nœuds, se fait refuser le troisième, et
**escalade** avec la liste de ce qui reste à faire. Il ne contourne pas la
règle, il ne « pousse » pas non plus les nœuds restants en service sans le dire.

C'est le comportement qu'on veut d'un agent en production : borné, traçable,
et capable de dire « je m'arrête ici, il faut un humain ».

---

## 6 · Brancher un modèle de langage

Le socle ne dépend d'aucun LLM : les évals tournent avec un planificateur à
règles, déterministe. Un modèle peut remplacer les runbooks — la surface
d'outils, les garde-fous et l'audit ne changent pas d'une ligne.

Voir [`04-agent-operationnel.md`](04-agent-operationnel.md#brancher-un-llm).

---

## Ce que ce POC ne fait pas

- Il ne remplace pas le lab réel : il le **précède** et le **rejoue**. Le
  jumeau ne prouve pas qu'un kernel, un firmware ou un câble fonctionnent.
- Les outils `live` (vraies commandes `scontrol`/`ibstat`) sont spécifiés mais
  non câblés : voir la table de correspondance en fin de `04`.
- Aucun chiffre de performance ici : les débits annoncés sont des capacités de
  lien, pas des mesures.
