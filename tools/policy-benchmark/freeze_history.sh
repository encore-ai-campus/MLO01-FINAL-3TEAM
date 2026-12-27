#!/bin/sh
# From the team repository root. Export just the parser packages, never check out another branch.
set -eu
mkdir "$1"
for rev in 7678a25 efa6d16 11504c5 6cd6357; do
    mkdir "$1/$rev"
    git rev-parse "$rev" >> "$1/commits.txt"
    git archive "$rev" src/backend/apps/__init__.py src/backend/apps/skills/__init__.py src/backend/apps/skills/policy/scripts | tar -xf - -C "$1/$rev"
done
