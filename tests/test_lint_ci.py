from pathlib import Path

from ple_arena.lint_ci import findings_in_source, findings_in_tree

_FLOATING = """
jobs:
  test:
    steps:
      - name: Checkout
        uses: actions/checkout@v6
      - name: Install uv
        uses: astral-sh/setup-uv@v7
"""

_PYTHON_ON_A_TAG = """
jobs:
  test:
    steps:
      - name: Install uv
        uses: astral-sh/setup-uv@v7
        with:
          python-version: "3.12"
"""

_SHA_WITHOUT_PYTHON = """
jobs:
  test:
    steps:
      - name: Checkout
        uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803
      - name: Install uv
        uses: astral-sh/setup-uv@37802adc94f370d6bfd71619e3f0bf239e1f3b78
"""

_PINNED = """
jobs:
  test:
    steps:
      - name: Checkout
        uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803
      - name: Install uv
        uses: astral-sh/setup-uv@37802adc94f370d6bfd71619e3f0bf239e1f3b78
        with:
          python-version: "3.12"
"""


def test_floating_tags_and_a_missing_python_pin_fail() -> None:
    found = findings_in_source(_FLOATING, path="ci.yml")
    assert any("floating action tag" in item for item in found)
    assert any('python-version: "3.12"' in item for item in found)


def test_a_python_pin_on_a_floating_tag_still_fails() -> None:
    found = findings_in_source(_PYTHON_ON_A_TAG, path="ci.yml")
    assert any("floating action tag" in item for item in found)
    assert all('python-version: "3.12"' not in item for item in found)


def test_commit_shas_without_python_312_fail() -> None:
    found = findings_in_source(_SHA_WITHOUT_PYTHON, path="ci.yml")
    assert any('python-version: "3.12"' in item for item in found)
    assert all("floating action tag" not in item for item in found)


def test_sha_and_python_312_pass() -> None:
    assert findings_in_source(_PINNED, path="ci.yml") == []


def test_the_workflow_is_pinned() -> None:
    root = Path(__file__).parents[1]
    assert findings_in_tree(root) == []
