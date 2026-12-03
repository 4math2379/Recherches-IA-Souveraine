#!/bin/bash
# /etc/slurm/prolog-ib.sh — contrôle de santé InfiniBand AVANT chaque job.
#
# Pourquoi dans le prolog : un nœud dont le port IB est Down peut encore
# accepter un job (slurmd répond), puis échouer au premier AllReduce, ou pire,
# tourner à 1/8 des performances sans que personne ne le voie. Le prolog
# transforme une panne silencieuse en échec immédiat et traçable.
#
# Sortie non nulle => le job passe en COMPLETING/FAILED, le nœud est drainé
# par Slurm (PrologFlags=Alloc) et `sinfo -R` affiche « Prolog error ».

set -u

PORT_STATE=$(ibstat mlx5_0 2>/dev/null | awk '/State:/ {print $2; exit}')
RATE=$(ibstat mlx5_0 2>/dev/null | awk '/Rate:/ {print $2; exit}')

if [ "${PORT_STATE}" != "Active" ]; then
    echo "prolog-ib: port IB ${PORT_STATE:-absent} sur $(hostname) — nœud retiré" >&2
    exit 1
fi

if [ "${RATE:-0}" -lt 400 ]; then
    echo "prolog-ib: lien à ${RATE} Gb/s au lieu de 400 — dégradation" >&2
    # Avertissement seulement : on laisse le job tourner, mais on trace.
    logger -t prolog-ib "lien dégradé ${RATE} Gb/s sur $(hostname)"
fi

exit 0
