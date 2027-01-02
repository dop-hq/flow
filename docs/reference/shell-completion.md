# Shell completion

`dop` completes commands, options and values in bash, zsh, fish and PowerShell (`pwsh`).
It stays off until it is installed.

## Setup

`dop --install-completion` detects the shell it runs in, writes the completion script for it and names the file.
The next shell has it.
`dop --show-completion` prints the script instead, to read it or to install it by hand.

| Shell | `--install-completion` writes | Load it in the current shell |
|---|---|---|
| bash (4.4 or later) | `~/.bash_completions/dop.sh`, sourced from `~/.bashrc` | `eval "$(dop --show-completion)"` |
| zsh | `~/.zfunc/_dop`, and `fpath` and `compinit` in `~/.zshrc` | `eval "$(dop --show-completion)"` |
| fish | `~/.config/fish/completions/dop.fish` | `dop --show-completion \| source` |
| `pwsh` | the PowerShell profile; it also sets the current user's execution policy to `Unrestricted` | restart the shell |

A bash or zsh script that lacks values with `=` or `:`, or titles as help text, is replaced by running `dop --install-completion` again.
Until then a zsh script that an earlier `dop` installed completes file names only: it evaluates the reply it gets, so it gets no names from `dop`.

## What completes

| At | Suggests | Read from |
|---|---|---|
| `--only` of `dop run` and `dop plan`, `dop move`, `dop reset`, `dop wave add` | task ids, with titles | the board of the workflow, through its task provider |
| `dop wave drop`, `dop wave move` | the units of the running pool that have not started | the running wave's journal |
| `dop tail`, `dop report`, `dop report --since` | run ids, newest first, with status, workflow and task | the runs directory |
| `dop close` | the runs that have neither ended nor are in progress | the runs directory |
| `--harness`, `--allow-harness` | the installed harnesses | the installed adapters |
| `--prefer` | `order`, `least-busy`, `least-headroom`, `most-headroom` | |
| `--on-busy` | `wait`, `fallback` | |
| `--intake` of `dop run` and `dop plan` | the keys with their operator, then the board's values, clause by clause after each comma | the board of the workflow, through its task provider |
| `--route` | the route keys, then accounts, then preferences | `policy.yaml` |
| `--stop-at` | the accounts and `*`, then the windows `5h` and `7d` not named yet | `policy.yaml` |

A completer reads the `--workflow` (or the workflow argument), `--tasks`, `--policy`, `--repo` and `--runs-dir` already typed, with the same defaults as the command.
`dop wave add` without `--workflow` reads the workflow of the running wave.

Zsh, fish and `pwsh` show the help text; bash shows values only.
A run that a process owns or a live scheduler names shows as `running`.
The run id completers offer at most 50 runs, and those they have read when their time is up.
Of a journal over 1 MB they read only the run's first start and the last events.

## Limits

A completer writes nothing, starts nothing and asks no network.
It gives no candidates when a workflow, policy, board or journal is missing or invalid.
After one second of reading it gives what it has read by then, which for a board is nothing.
A Backlog.md board of a few hundred tasks reads well within that where PyYAML has libyaml.
The shell then falls back to its file completion.

Titles, ids and names come from boards and journals.
A value that holds anything but letters, digits and `_ . , : = + @ / -`, or starts with a character other than a letter, a digit or `_`, is not offered.
The one exception is the route key `*` of `--route`.
A value of `--intake` may also hold `!=`, and a key or value of the board that holds a comma is not offered, as a comma separates clauses.
Help text loses its control characters, and no shell script evaluates it.
