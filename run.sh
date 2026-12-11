#!/bin/sh
# Starts the dashboard (web) and the trading worker in one container.
# honcho stops both if either exits, so the platform restarts the whole service.
set -e
# Restore state from Postgres first (free hosting has no disk). Fails -> container exits -> platform restarts.
python -m anchorline.statesync restore
exec honcho start -f Procfile
