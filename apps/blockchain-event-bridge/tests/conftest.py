"""Test isolation: keep DATA_DIR (and the contract checkpoint file under it)
out of the real /var/lib/aitbc tree (#3748).

``contracts.py`` resolves ``_CHECKPOINT_PATH`` from ``DATA_DIR`` at import
time; without this, subscriber tests read and write the host's live
checkpoint file.
"""

from __future__ import annotations

import os
import tempfile

os.environ["AITBC_DATA_DIR"] = tempfile.mkdtemp(prefix="beb-test-data-")
