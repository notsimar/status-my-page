#!/usr/bin/env python3
"""Initialize database for status-my-page."""

from statuspage.config import init_config_paths
from statuspage.db import init_db
from pathlib import Path

init_config_paths(Path('/home/ssahni/Developer/status-my-page'))
init_db()
print('Database initialized')