#!/usr/bin/env bash
set -euo pipefail
exec /usr/bin/systemctl --user restart hub-web.service
