"""#3230 pin: edge schema is Alembic-owned; startup must not create_all.

``init_db`` used to run ``SQLModel.metadata.create_all`` at lifespan start.
The unit's ``ExecStartPre`` already runs ``alembic upgrade head`` first, so
the call was redundant on migrated databases — and on any start that preceded
the migration run it built alembic-owned tables outside migration tracking,
the pool-hub #3213 wedge pattern. The baseline revision ``0001b2c3d4e5``
``create_all``s the same metadata, so Alembic alone produces the schema
(``test_migrations.py`` pins that half).
"""

from __future__ import annotations

import inspect
import re


def test_init_db_does_not_call_create_all() -> None:
    from aitbc_edge import storage

    source = inspect.getsource(storage.init_db)
    assert not re.search(r"create_all\s*\(", source), (
        "edge init_db must not call SQLModel.metadata.create_all — schema is Alembic's job (#3230)"
    )
