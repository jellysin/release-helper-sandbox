"""Read the literal steps of the sandbox release workflow for replay tests."""

import shlex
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


def cycle_steps(content):
    """Parse step blocks under cycle.yml into (name, raw_block) pairs."""
    steps = []
    current_name, current_lines = None, []
    for raw in content.splitlines():
        stripped = raw.strip()
        if raw.startswith("      - "):
            if current_name is not None:
                steps.append((current_name, "\n".join(current_lines)))
            if raw.startswith("      - name:"):
                current_name = stripped.removeprefix("- name:").strip().strip("'\"")
            else:
                current_name = stripped.removeprefix("- ").strip()
            current_lines = [raw]
        elif stripped and len(raw) - len(raw.lstrip()) < 6:
            if current_name is not None:
                steps.append((current_name, "\n".join(current_lines)))
            current_name = None
        elif current_name is not None:
            current_lines.append(raw)
    if current_name is not None:
        steps.append((current_name, "\n".join(current_lines)))
    return steps


def step_env(step_block):
    """Parse the env mapping of one cycle.yml step block."""
    env, in_env = {}, False
    for line in step_block.splitlines()[1:]:
        if not line.strip() or line.strip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 8:
            in_env = line.strip() == "env:"
        elif in_env and indent == 10 and ":" in line:
            key, value = line.strip().split(":", 1)
            env[key.strip()] = value.strip()
    return env


def step_keys(step_block):
    """Return only keys declared at the eight-space step level."""
    keys = {}
    for line in step_block.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if len(line) - len(line.lstrip()) != 8 or ":" not in line:
            continue
        key, value = line.strip().split(":", 1)
        keys[key.strip()] = value.strip()
    return keys


def step_dispatches(step_block):
    """Extract parsed (workflow, ref, inputs) tuples for dispatch-run.sh lines in a step."""
    calls = []
    for line in step_block.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "dispatch-run.sh" in stripped:
            tokens = shlex.split(stripped)
            if tokens[:1] != [".github/scripts/dispatch-run.sh"] or len(tokens) < 3:
                calls.append(("INVALID", stripped, ()))
            else:
                calls.append((tokens[1], tokens[2], tuple(tokens[3:])))
    return tuple(calls)
