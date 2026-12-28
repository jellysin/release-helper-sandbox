"""Read the literal steps of the sandbox release workflow for replay tests."""

import shutil
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / ".github" / "scripts"
BASH = shutil.which("bash")


def _find_step_start(lines, name):
    """Return the line index of a named step in a workflow file."""
    for index, line in enumerate(lines):
        if line.startswith("      - name:"):
            step_name = line.strip().removeprefix("- name:").strip().strip("'\"")
            if step_name == name:
                return index
    raise AssertionError(f"step not found: {name}")


def extract_step_run(content, name):
    """Extract a named workflow step's literal run block using indentation."""
    lines = content.splitlines()
    start = _find_step_start(lines, name)
    step_indent = len(lines[start]) - len(lines[start].lstrip())
    block, run_indent = [], None
    for line in lines[start + 1 :]:
        indent = len(line) - len(line.lstrip())
        if line.strip() and indent <= step_indent:
            break
        if run_indent is None:
            if line.strip() == "run: |":
                run_indent = indent
            elif line.strip().startswith("run:"):
                return line.strip().removeprefix("run:").strip()
        elif line.strip() and indent <= run_indent:
            break
        else:
            block.append(line)
    script = textwrap.dedent("\n".join(block))
    if run_indent is None or not script.strip():
        raise AssertionError(f"run block not found for step: {name}")
    return script
