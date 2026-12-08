#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Avahi owns RFC3927 probing/defence. This hook owns only its address/routes.
# All parameters are supplied by the root-owned service, never by a ROS node.
set -eu
event=${1:?}; iface=${2:?}; address=${3:-}
case "$iface" in ''|*[!a-zA-Z0-9_.:-]*) exit 2;; esac
case "$address" in 169.254.*) ;; *) exit 2;; esac
table=${RMW_MULTIPATH_LL_TABLE:?}
priority=${RMW_MULTIPATH_LL_RULE_PRIORITY:?}
directory=${RMW_MULTIPATH_LL_STATE_DIRECTORY:?}
case "$table:$priority" in *[!0-9:]*) exit 2;; esac
umask 077
mkdir -p "$directory"
state="$directory/$iface.addr"
# Serialize Avahi BIND/UNBIND with the manager's route/address repair.
# A queued repair must not resurrect an address Avahi just relinquished.
exec 9>"$directory/$iface.lock"
flock -x 9
# nsenter -n intentionally leaves the host mount namespace intact. Query
# rtnetlink rather than a sysfs mount belonging to another network namespace.
index=$(ip -o link show dev "$iface" 2>/dev/null | awk -F ': ' 'NR == 1 { print $1 }')
expected_index=${RMW_MULTIPATH_LL_IFINDEX:-}
case "$index:$expected_index" in *[!0-9:]*) exit 2;; esac
previous=''; old_index=''
if [ -r "$state" ]; then read -r previous old_index < "$state"; fi
routing="$directory/$iface.routing"
old_table=$table; old_priority=$priority
if [ -r "$routing" ]; then
    read -r recorded_address recorded_index old_table old_priority < "$routing"
    [ "$recorded_address" = "$previous" ] && [ "$recorded_index" = "$old_index" ] || exit 2
elif [ -n "$old_index" ] && [ -n "$index" ] && [ "${RMW_MULTIPATH_LL_INDEX_DERIVED:-0}" = 1 ]; then
    old_table=$((table-index+old_index))
    old_priority=$((priority-index+old_index))
fi
case "$old_table:$old_priority" in *[!0-9:]*) exit 2;; esac
case "$event" in
 BIND|RECONCILE)
    [ -n "$index" ] || exit 0
    [ -z "$expected_index" ] || [ "$index" = "$expected_index" ] || exit 0
    ;;
 CONFLICT|UNBIND|STOP)
    # A queued callback from an old Avahi process cannot remove the new
    # generation, even when both selected the same cached IPv4LL address.
    [ -z "$expected_index" ] || [ "$old_index" = "$expected_index" ] || exit 0
    [ "$table" = "$old_table" ] && [ "$priority" = "$old_priority" ] || exit 0
    ;;
esac
if [ "$event" = RECONCILE ]; then
    [ "$previous" = "$address" ] && [ "$old_index" = "$index" ] || exit 0
    event=BIND
fi
cleanup() {
    [ -n "$previous" ] || return 0
    ip -4 rule del priority "$old_priority" from "$previous/32" table "$old_table" 2>/dev/null || true
    if [ "$old_index" = "$index" ]; then
        ip -4 addr del "$previous/16" dev "$iface" 2>/dev/null || true
    fi
    ip -4 route flush table "$old_table" proto 186 2>/dev/null || true
    rm -f "$state" "$routing"
}
case "$event" in
 BIND)
    if [ "$previous" != "$address" ] || [ "$old_index" != "$index" ]; then
        cleanup
    fi
    if ! ip -o -4 address show dev "$iface" | awk -v a="$address/16" '$4==a {found=1} END {exit !found}'; then
        # Do not replace an existing static address, and do not install a
        # main-table prefix route or a default route.
        ip -4 addr add "$address/16" scope link noprefixroute dev "$iface"
    fi
    if [ "$previous" != "$address" ] || [ "$old_index" != "$index" ]; then
        printf '%s %s\n' "$address" "$index" > "$state.new"
        mv "$state.new" "$state"
    fi
    printf '%s %s %s %s\n' "$address" "$index" "$table" "$priority" > "$routing.new"
    mv "$routing.new" "$routing"
    ip -4 route replace table "$table" 169.254.0.0/16 dev "$iface" src "$address" scope link proto 186
    ip -4 route replace table "$table" 224.0.0.224/32 dev "$iface" src "$address" scope link proto 186
    ip -4 route replace unreachable default table "$table" metric 32760 proto 186
    if ! ip -4 rule show | awk -v p="$priority:" -v a="$address" -v t="$table" '$1==p && $3==a && $NF==t {found=1} END {exit !found}'; then
        ip -4 rule add priority "$priority" from "$address/32" table "$table"
    fi
    ;;
 CONFLICT|UNBIND|STOP)
    [ "$address" != "$previous" ] || cleanup
    ;;
 *) exit 2;;
esac
