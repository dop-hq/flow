"""The bash, zsh, fish and pwsh completion protocols of `dop`, over Typer's completion classes.

They reach into Typer's private completion modules, so `dopflow.completion` imports this module
only inside a guard: with a Typer whose internals differ, `dop` keeps Typer's own completion.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Iterator
from typing import Any

from typer import _completion_classes, _completion_shared
from typer._completion_classes import BashComplete, FishComplete, PowerShellComplete, ZshComplete

from dopflow.completion import help_text
from dopflow.plain_console import printable

_LINE_ENV = "_DOPFLOW_COMP_LINE"
_WORDBREAKS_ENV = "_DOPFLOW_COMP_WORDBREAKS"
# set by the zsh script below, which reads the reply as data
_ZSH_ENV = "_DOPFLOW_COMP_ZSH"


BASH_SCRIPT = """
%(complete_func)s() {
    local reply
    COMPREPLY=()
    while IFS= read -r reply; do
        [[ -n $reply ]] && COMPREPLY+=("$reply")
    done < <(
        IFS=$'\\n'
        env COMP_WORDS="${COMP_WORDS[*]}" COMP_CWORD="$COMP_CWORD" \\
            _DOPFLOW_COMP_LINE="${COMP_LINE:0:COMP_POINT}" \\
            _DOPFLOW_COMP_WORDBREAKS="$COMP_WORDBREAKS" \\
            %(autocomplete_var)s=complete_bash "$1"
    )
    if [[ ${#COMPREPLY[@]} -eq 1 && ${COMPREPLY[0]} == *= ]]; then
        compopt -o nospace 2>/dev/null
    fi
    return 0
}

complete -o default -F %(complete_func)s %(prog_name)s
"""

# the candidates are data: compadd quotes what it inserts, and nothing is evaluated
ZSH_SCRIPT = """
#compdef %(prog_name)s

%(complete_func)s() {
  local line
  local -a values displays open opendisplays
  for line in "${(@f)$(env _DOPFLOW_COMP_ZSH=1 _TYPER_COMPLETE_ARGS="${words[1,$CURRENT]}" %(autocomplete_var)s=complete_zsh %(prog_name)s)}"; do
    [[ -n $line ]] || continue
    if [[ ${line%%%%$'\\t'*} == *= ]]; then
      open+=("${line%%%%$'\\t'*}")
      opendisplays+=("${line/$'\\t'/  -- }")
    else
      values+=("${line%%%%$'\\t'*}")
      displays+=("${line/$'\\t'/  -- }")
    fi
  done
  if (( $#values + $#open )); then
    (( $#values )) && compadd -V values -l -d displays -a values
    (( $#open )) && compadd -V open -S '' -l -d opendisplays -a open
  else
    [[ $PREFIX == -*=* ]] && compset -P '*='
    _files
  fi
}

if [[ $funcstack[1] == _%(prog_name)s ]]; then
  %(complete_func)s "$@"
else
  compdef %(complete_func)s %(prog_name)s
fi
"""


def _option_prefix(token: str) -> str:
    """`--name=` of a token that carries an option and its value, else nothing."""
    return token[: token.index("=") + 1] if token.startswith("-") and "=" in token else ""


def _lines(completer: Any, args: list[str], incomplete: str) -> Iterator[tuple[str, str]]:
    """`(value, help)` of each candidate; a value of `--name=<value>` comes with the `--name=`. A
    path candidate is left to the shell's own file completion."""
    prefix = _option_prefix(incomplete)
    for item in completer.get_completions(args, incomplete):
        if item.type in ("file", "dir"):
            continue
        value = str(item.value)
        if not value.startswith("-"):
            value = prefix + value
        yield printable(value), help_text(item.help or "")


def _split(line: str) -> tuple[list[str], str]:
    """The words of `line` as a POSIX shell reads them, and the quote left open at its end, which
    keeps what follows it in the last word; empty without one."""
    lexer = shlex.shlex(line, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    words: list[str] = []
    try:
        words.extend(lexer)
    except ValueError:  # the line ends inside a quote
        return [*words, lexer.token], str(vars(lexer)["state"])
    return words, ""


def _after_last_break(line: str, breaks: str) -> int:
    """The end of the last word break in the last word of `line` that is neither quoted nor
    escaped, as readline counts it; 0 without one."""
    quote, end, escaped = "", 0, False
    for i, c in enumerate(line):
        if escaped:
            escaped = False
        elif c == "\\" and quote != "'":
            escaped = True
        elif quote:
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote = c
        elif c in " \t\r\n":
            end = 0
        elif c in breaks:
            end = i + 1
    return end


def _before_quote(line: str, quote: str) -> str:
    """The last word of `line` up to where its open `quote` starts, as the shell reads it."""
    start = line.rfind(quote)
    # a quote inside the open one is escaped: what precedes it is still open
    while start > 0 and _split(line[:start] + "\x01")[1]:
        start = line.rfind(quote, 0, start)
    words, _ = _split(line[:start] + "\x01")
    return words[-1].removesuffix("\x01")


class _Bash(BashComplete):
    """Reads the words from the line itself: bash splits `COMP_WORDS` at `=` and `:` too, so its
    `COMP_CWORD` counts other words than the command line has."""

    source_template = BASH_SCRIPT

    def complete(self) -> str:
        line = os.environ.get(_LINE_ENV)
        if line is None:  # a script installed without the line
            return super().complete()
        # the marker keeps the word at the cursor, empty or in an open quote, as the last one
        words, quote = _split(line + "\x01")
        incomplete = words[-1].removesuffix("\x01") if words else ""
        args = words[1:-1]
        # bash replaces only what follows an open quote, else the last word break of the word
        if quote:
            cut = len(_before_quote(line, quote))
        else:
            breaks = os.environ.get(_WORDBREAKS_ENV, "")
            end = _after_last_break(line, "".join(c for c in "=:" if c in breaks))
            # as long as the shell reads the word up to there
            cut = len(_split(line[:end] + "\x01")[0][-1]) - 1 if end else 0
        return "\n".join(value[cut:] for value, _ in _lines(self, args, incomplete))


class _Zsh(ZshComplete):
    source_template = ZSH_SCRIPT

    def complete(self) -> str:
        if _ZSH_ENV not in os.environ:
            # the script Typer writes, still installed, evaluates the reply: it gets no outside text
            return "_files"
        lines = _lines(self, *self.get_completion_args())
        return "\n".join(f"{value}\t{text}" if text else value for value, text in lines)


class _Fish(FishComplete):
    def complete(self) -> str:
        lines = [
            f"{value}\t{text}" if text else value
            for value, text in _lines(self, *self.get_completion_args())
        ]
        if os.environ.get("_TYPER_COMPLETE_FISH_ACTION") == "is-args":
            raise SystemExit(0 if lines else 1)
        return "\n".join(lines)


class _PowerShell(PowerShellComplete):
    """PowerShell splits an argument at a comma: the word it passes is only what follows the last
    one, empty right after it, and only that part is replaced by a candidate."""

    def complete(self) -> str:
        args, word = self.get_completion_args()
        incomplete, cut = word, 0
        words, _ = _split(os.environ.get("_TYPER_COMPLETE_ARGS", ""))
        last = words[-1] if words else ""
        if last.endswith(word) and last[: len(last) - len(word)].endswith(","):
            args, incomplete, cut = words[1:-1], last, len(last) - len(word)
        lines = _lines(self, args, incomplete)
        return "\n".join(f"{value[cut:]}:::{text or ' '}" for value, text in lines)


def register_scripts() -> None:
    """Make `--show-completion` and `--install-completion` write the bash and zsh scripts above."""
    _completion_shared._completion_scripts.update(bash=BASH_SCRIPT, zsh=ZSH_SCRIPT)


def register_shells() -> None:
    """Answer completion requests with the classes above."""
    add = vars(_completion_classes)["add_completion_class"]
    for shell, cls in (
        ("bash", _Bash),
        ("zsh", _Zsh),
        ("fish", _Fish),
        ("powershell", _PowerShell),
        ("pwsh", _PowerShell),
    ):
        add(cls, shell)
