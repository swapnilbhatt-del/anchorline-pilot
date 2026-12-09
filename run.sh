#!/bin/sh
# Starts the dashboard (web) and the trading worker in one container.
# honcho stops both if either exits, so the platform restarts the whole service.
set -e
exec honcho start -f Procfile
