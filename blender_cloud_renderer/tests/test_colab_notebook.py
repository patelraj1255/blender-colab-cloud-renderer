"""Static validation tests for the reusable Google Colab notebook."""

from __future__ import annotations

import ast
import json
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
NOTEBOOK_PATH = PACKAGE_ROOT / "colab" / "Blender_Cloud_Renderer.ipynb"


def test_colab_notebook_structure_and_valid_python_cells() -> None:
    assert NOTEBOOK_PATH.exists()
    nb = json.loads(NOTEBOOK_PATH.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4
    assert len(nb["cells"]) >= 7

    code_cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
    assert len(code_cells) == 7

    full_source = []
    for idx, cell in enumerate(code_cells):
        src = "".join(cell["source"])
        # Strip Colab magic if any, then verify pure Python AST syntax
        ast.parse(src, filename=f"colab_cell_{idx}")
        full_source.append(src)

    combined = "\n".join(full_source)
    assert "nvidia-smi" in combined
    assert "ALLOW_CPU_FALLBACK" in combined
    assert "OPTIX" in combined and "CUDA" in combined
    assert "BLENDER_EEVEE" in combined
    assert "download.blender.org/release" in combined
    assert "libx264" in combined
    assert "ffprobe" in combined
    assert "mcp-for-blender" not in combined
    assert "--python-exit-code" in combined
    assert "eff = json.loads(" in combined
    # Regression test: ensure JSON booleans/null in EFF never produce invalid Python syntax
    assert "eff = {json.dumps(EFF)}\n" not in combined

