"""Run a notebook of notebooks/ on the extract, check its outputs, and keep it with them.

    python -m price_radar.analysis.notebook NOTEBOOK [--data FILE] [--out FILE] [--timeout SECONDS]
    python -m price_radar.analysis.notebook NOTEBOOK --check

The notebook runs in a fresh kernel, in its own directory, with RADAR_EDA_DATA set to FILE (default: the file
python -m price_radar.model.dataset extract writes). It is written with its outputs to --out, by default over itself,
but only once its outputs pass the check (K12, K22): no cell raised an error or wrote to stderr, no output names a
column that identifies a seller or an offer, and none holds an offer key. --check checks a notebook as it is, without
running it (CI checks the committed one). The kernel's timing metadata is left out, so a new run differs from the
last only where the figures do. The extract's path is not printed.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from price_radar.analysis import eda
from price_radar.analysis.run import IDENTIFYING
from price_radar.model import dataset

TIMEOUT = 600  # seconds a cell may run
TEXT_TYPES = ("text/plain", "text/html", "text/markdown", "text/latex")
NAMES = re.compile(r"\b(" + "|".join(sorted(map(re.escape, IDENTIFYING))) + r")\b")
OFFER_KEY = re.compile(re.escape(dataset.PLATFORM) + r":\S")


def texts(output: Any) -> Iterator[str]:
    """Every piece of text an output shows (images are not text)."""
    if output.get("output_type") == "stream":
        yield output.get("text", "")
    for kind in TEXT_TYPES:
        value = output.get("data", {}).get(kind)
        if value is not None:
            yield value if isinstance(value, str) else "".join(value)


def problems(notebook: Any) -> list[str]:
    """What is wrong with a notebook's outputs, one line each (empty when it may be kept)."""
    found = []
    for number, cell in enumerate(notebook.get("cells", []), start=1):
        for output in cell.get("outputs", []) if cell.get("cell_type") == "code" else []:
            if output.get("output_type") == "error":
                found.append(f"cell {number} raised {output.get('ename', 'an error')}")
            if output.get("output_type") == "stream" and output.get("name") == "stderr":
                found.append(f"cell {number} wrote to stderr")
            for text in texts(output):
                if names := sorted(set(NAMES.findall(text))):
                    found.append(f"cell {number} shows {', '.join(names)}")
                if OFFER_KEY.search(text):
                    found.append(f"cell {number} shows an offer key")
    return found


def execute(path: Path, data: Path, timeout: int = TIMEOUT) -> Any:
    """The notebook at path, run top to bottom on the extract at data (raises on the first cell that fails)."""
    import nbformat
    from nbclient import NotebookClient

    notebook = nbformat.read(path, as_version=4)
    client = NotebookClient(
        notebook,
        timeout=timeout,
        kernel_name="python3",
        record_timing=False,
        resources={"metadata": {"path": str(path.resolve().parent)}},
    )
    client.execute(env={**os.environ, eda.DATA_VARIABLE: str(data.resolve())})
    return notebook


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m price_radar.analysis.notebook")
    parser.add_argument("notebook", type=Path)
    parser.add_argument("--data", type=Path, default=eda.DEFAULT_DATA, help="the extract (default: data/model/...)")
    parser.add_argument("--out", type=Path, help="where to write the notebook run (default: over itself)")
    parser.add_argument("--timeout", type=int, default=TIMEOUT, help="seconds a cell may run")
    parser.add_argument("--check", action="store_true", help="only check the notebook's outputs as they are")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        import nbformat
    except ImportError:
        print("the notebook dependency group is not installed (uv sync --group notebook)")
        return 2
    if not args.notebook.exists():
        print(f"{args.notebook} not found")
        return 2

    if args.check:
        notebook = nbformat.read(args.notebook, as_version=4)
    else:
        if not args.data.exists():
            print("the extract was not found: python -m price_radar.model.dataset extract, or pass --data")
            return 2
        from nbclient.exceptions import CellExecutionError, CellTimeoutError

        try:
            notebook = execute(args.notebook, args.data, args.timeout)
        except (CellExecutionError, CellTimeoutError) as error:
            # the error's name and the first line of its message only: a traceback could show data
            first = str(getattr(error, "evalue", "") or "").splitlines()[:1]
            print(f"{args.notebook} failed: {getattr(error, 'ename', type(error).__name__)} {' '.join(first)[:300]}")
            return 1

    if found := problems(notebook):
        print(f"{args.notebook}: {len(found)} problem(s), nothing written")
        for line in found:
            print(f"  {line}")
        return 1
    if args.check:
        print(f"{args.notebook}: outputs pass the check")
        return 0
    out = args.out or args.notebook
    nbformat.write(notebook, out)
    images = sum("image/png" in o.get("data", {}) for c in notebook.cells for o in c.get("outputs", []))
    print(f"{out} written: {len(notebook.cells)} cells, {images} charts, outputs pass the check")
    return 0


if __name__ == "__main__":
    sys.exit(main())
