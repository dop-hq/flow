"""`python -m dopflow` runs the `dop` command line; `dop run --detach` starts its scheduler this way."""

from dopflow.cli import app

app(prog_name="dop")
