"""Root test configuration.

The Home Assistant pytest fixtures import POSIX-only modules such as
``fcntl``. Keeping this file independent of the plugin allows the portable
suites to run on Windows::

    PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest --ignore=tests/ha

The Home Assistant integration tests live under ``tests/ha/`` with their own
conftest.  ``pytest`` with no flags runs everything, which is what CI does.
"""

from __future__ import annotations

import pathlib
import sys

# The integration is imported as ``custom_components.sharesight``, which only
# resolves when the repository root is importable.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
