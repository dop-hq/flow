#!/bin/sh
# Marks the files `scripts/commit.sh` will commit but git does not track yet, with
# `git add --intent-to-add`, so the gate's git-based checks (`git grep`, `git ls-files`) read the
# files the commit will hold. It stages the same set as the commit (`git add -A`: ignored files stay
# out) but no content: the index gets an empty entry per new file.
set -eu
git add -A --intent-to-add
