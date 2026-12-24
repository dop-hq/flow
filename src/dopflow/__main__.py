"""`python -m dopflow` runs the `dop` command line.

`dop run --detach` starts its scheduler this way, with `-P` so that the working directory stays off the
module search path.
"""

from dopflow.cli import app

app(prog_name="dop")
