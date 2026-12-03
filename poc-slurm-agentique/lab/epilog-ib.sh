#!/bin/bash
# /etc/slurm/epilog-ib.sh — après le job : relâcher ce que le prolog a réservé.
#
# Ici, presque rien : c'est volontaire. Un epilog qui redémarre des services
# masque les pannes au lieu de les révéler. On se contente de tracer.
#
# En production, c'est l'endroit pour : nettoyer les fichiers temporaires,
# tuer les processus orphelins (avec EpilogSlurmctld), collecter les compteurs
# IB du job (perfquery) et les pousser vers la supervision.

set -u
logger -t epilog-ib "fin de job sur $(hostname) — port IB $(ibstat mlx5_0 2>/dev/null | awk '/State:/ {print $2; exit}')"
exit 0
