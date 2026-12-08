#!/usr/bin/env bash
# Resolves the code-level allow-list to IPv4 addresses and loads them into the
# nftables set. Run from cron every 10 minutes. Fails closed: on any resolver
# error the previous set is left untouched and the script exits non-zero.
set -euo pipefail

HOSTS=$(cd "$(dirname "$0")/../backend" && python -c \
  "from app.core.net_policy import allowed_hostnames; print(' '.join(allowed_hostnames()))")

ELEMENTS=""
for host in $HOSTS; do
  ips=$(getent ahostsv4 "$host" | awk '{print $1}' | sort -u) \
    || { echo "resolve failed: $host" >&2; exit 1; }
  [ -z "$ips" ] && { echo "no A record: $host" >&2; exit 1; }
  for ip in $ips; do ELEMENTS="$ELEMENTS, $ip"; done
done
ELEMENTS="${ELEMENTS#, }"

nft flush set inet cts_egress allowed_v4
nft add element inet cts_egress allowed_v4 "{ $ELEMENTS }"
logger -t cts_egress "allow-list reloaded: $ELEMENTS"
