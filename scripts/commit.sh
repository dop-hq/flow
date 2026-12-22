#!/bin/sh
# Commits a lane's change for dopflow-dev's commit modules: `commit.sh <task-id> <run-id> <message>`.
# Stages every change and adds one trailer line, `Dopflow: <task> | <run> | <joke>`
# (dop audit reads the first two fields); the joke is one line from the list below, picked by the task
# id's checksum, so a task always gets the same one.
set -eu
task=$1
run=$2
message=$3

set -- \
  '⚙️ Generated-by: dopflow; dop audit <sha> shows the run' \
  '🤖 Reviewed-by: an agent who read the diff, unlike some humans' \
  '🧪 Tested-by: the gate, which has no feelings to hurt' \
  '✅ Approved-by: exit code 0' \
  '🫵 Blame: dop audit <sha>' \
  '🕵️ Alibi: dop audit <sha>' \
  '🕵️ Paper-trail: dop audit <sha>' \
  '🧾 Witnesses: journal entries, timestamped' \
  '🔗 Chain-of-custody: dop audit <sha>' \
  '🎲 Deterministic-by: dopflow, the rest was stochastic' \
  '🦾 Signed-off-by: a state machine' \
  '👀 Supervised-by: dopflow, so nobody had to watch' \
  '💻 Works-on: every machine that ran the gate' \
  '☕ Coffee-consumed: 0 l' \
  '😐 Vibes: none, only exit codes' \
  '🧍 Human-involvement: optional, see dop audit'

sum=$(printf %s "$task" | cksum | cut -d' ' -f1)
eval "line=\${$((sum % $# + 1))}"

git add -A
git commit -q -m "$message" --trailer "Dopflow: $task | $run | $line"
