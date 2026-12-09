#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# RFC3927 selection/probing is Avahi's responsibility; this hook owns only
# its address and per-source routing table on the real guest L2 interface.
set -eu
event=$1
interface=$2
address=$3
case "$interface" in eth[0-9]*|en[0-9a-z]*) ;; *) exit 2 ;; esac
case "$address" in 169.254.*) ;; *) exit 2 ;; esac
index=$(ip -o link show dev "$interface" | awk -F ': ' 'NR==1 {print $1}')
case "$index" in ''|*[!0-9]*) exit 2;; esac
expected_index=${RMW_MULTIPATH_AUTOIP_IFINDEX:-$index}
case "$expected_index" in ''|*[!0-9]*) exit 2;; esac
table=$((60000+index))
priority=$((16000+index))
oif_priority=$((12000+index))
directory=${RMW_MULTIPATH_AUTOIP_STATE_DIRECTORY:-/var/run/multipath-autoip}
mkdir -p "$directory"
exec 9>"$directory/$interface.lock"
flock -x 9
previous=$(cat "$directory/$interface.address" 2>/dev/null || true)
old_index=$(cat "$directory/$interface.ifindex" 2>/dev/null || true)
old_omr_table=$(cat "$directory/$interface.omr-table" 2>/dev/null || true)
case "$old_index" in *[!0-9]*) exit 2;; esac
case "$old_omr_table" in *[!0-9]*) exit 2;; esac
cleanup_generation() {
    [ -n "$previous" ] && [ -n "$old_index" ] || return 0
    ip rule del pref "$((16000+old_index))" from "$previous/32" table "$((60000+old_index))" 2>/dev/null || true
    ip rule del pref "$((12000+old_index))" to 169.254.0.0/16 oif "$interface" table "$((60000+old_index))" 2>/dev/null || true
    ip route flush table "$((60000+old_index))" proto 186 2>/dev/null || true
    if [ -n "$old_omr_table" ]; then
        ip route del table "$old_omr_table" 169.254.0.0/16 dev "$interface" proto 186 2>/dev/null || true
    fi
    if [ "$old_index" = "$index" ]; then
        ip address del "$previous/16" dev "$interface" 2>/dev/null || true
    fi
    rm -f "$directory/$interface.address" "$directory/$interface.ifindex" "$directory/$interface.omr-table"
}
# A NIC re-created under the same name (a USB NIC unplugged and plugged in
# again) gets a new ifindex.  When it vanished, its STOP event could not be
# handled (the device was already gone), so rules of the earlier generation
# may remain and shadow the new table with their "unreachable" default.
cleanup_stale_generations() {
    ip -4 rule show | awk -v d="$interface" -v p="$oif_priority:" \
        '$1!=p && $2=="from" && $3=="all" && $4=="to" && $5=="169.254.0.0/16" && $6=="oif" && $7==d && $8=="lookup" && NF==9 {sub(":","",$1); print $1, $9}' |
    while read -r stale_pref stale_table; do
        case "$stale_table" in ''|*[!0-9]*) continue;; esac
        [ "$stale_table" -ge 60000 ] || continue
        ip rule del pref "$stale_pref" to 169.254.0.0/16 oif "$interface" table "$stale_table" 2>/dev/null || true
        ip -4 rule show | awk -v t="$stale_table" \
            '$2=="from" && $4=="lookup" && $5==t && NF==5 {sub(":","",$1); print $1, $3}' |
        while read -r source_pref source; do
            ip rule del pref "$source_pref" from "$source" table "$stale_table" 2>/dev/null || true
        done
        ip route flush table "$stale_table" proto 186 2>/dev/null || true
    done
}
if [ "$event" = RECONCILE ]; then
    [ "$(cat "$directory/$interface.address" 2>/dev/null || true)" = "$address" ] || exit 0
    [ "$(cat "$directory/$interface.ifindex" 2>/dev/null || true)" = "$index" ] || exit 0
    event=BIND
fi
case "$event" in
    BIND)
        [ "$expected_index" = "$index" ] || exit 0
        if [ "$previous" != "$address" ] || [ "$old_index" != "$index" ]; then
            cleanup_generation
        fi
        cleanup_stale_generations
        if ! ip -o -4 address show dev "$interface" | awk -v a="$address/16" '$4==a {found=1} END {exit !found}'; then
            ip address add "$address/16" scope link dev "$interface"
        fi
        ip route replace table "$table" 169.254.0.0/16 dev "$interface" src "$address" proto 186
        ip route replace unreachable default table "$table" metric 32767 proto 186
        source_rule=$(ip -4 rule show | awk -v p="$priority:" '$1==p')
        if [ -n "$source_rule" ]; then
            printf '%s\n' "$source_rule" | awk -v p="$priority:" -v a="$address" -v t="$table" \
                '$1==p && $2=="from" && $3==a && $4=="lookup" && $5==t && NF==5 {ok++} END {exit !(NR==1 && ok==1)}' || exit 2
        else
            ip rule add pref "$priority" from "$address/32" table "$table"
        fi
        # MQVPN pins UDP sockets with SO_BINDTODEVICE before choosing a
        # source IP. Source-only rules cannot route that initial lookup
        # after a carrier flap removes the kernel's connected prefix route.
        # Keep IPv4LL on this L2 endpoint through its own private table.
        existing=$(ip -4 rule show | awk -v p="$oif_priority:" '$1==p')
        if [ -n "$existing" ]; then
            printf '%s\n' "$existing" | awk -v p="$oif_priority:" -v d="$interface" -v t="$table" \
                '$1==p && $2=="from" && $3=="all" && $4=="to" && $5=="169.254.0.0/16" && $6=="oif" && $7==d && $8=="lookup" && $9==t && NF==9 {ok++} END {exit !(NR==1 && ok==1)}' || exit 2
        else
            ip rule add pref "$oif_priority" to 169.254.0.0/16 oif "$interface" table "$table"
        fi
        # OMR installs a priority-0 oif rule for each WAN before ordinary
        # policy rules.  Enrol only the RFC3927 prefix in that already-owned
        # table; otherwise its default gateway selects a stale DHCP/static
        # source and the direct peer never sees the authenticated endpoint.
        omr_table=$(ip -4 rule show priority 0 | awk -v d="$interface" \
            '$2=="from" && $3=="all" && $4=="oif" && $5==d && $6=="lookup" {print $7; exit}')
        case "$omr_table" in ''|*[!0-9]*) exit 2;; esac
        [ "$omr_table" -ge 1 ] && [ "$omr_table" -le 32765 ] || exit 2
        existing=$(ip -N -4 route show table "$omr_table" 169.254.0.0/16 2>/dev/null || true)
        if [ -n "$existing" ] && [ "$old_omr_table" != "$omr_table" ]; then
            exit 2
        fi
        ip route replace table "$omr_table" 169.254.0.0/16 dev "$interface" src "$address" proto 186
        printf '%s\n' "$address" > "$directory/$interface.address"
        printf '%s\n' "$index" > "$directory/$interface.ifindex"
        printf '%s\n' "$omr_table" > "$directory/$interface.omr-table"
        ;;
    UNBIND|CONFLICT|STOP)
        [ "$(cat "$directory/$interface.address" 2>/dev/null || true)" = "$address" ] || exit 0
        [ "$(cat "$directory/$interface.ifindex" 2>/dev/null || true)" = "$index" ] || exit 0
        [ "$expected_index" = "$index" ] || exit 0
        ip rule del pref "$priority" from "$address/32" table "$table" 2>/dev/null || true
        ip rule del pref "$oif_priority" to 169.254.0.0/16 oif "$interface" table "$table" 2>/dev/null || true
        ip route flush table "$table" proto 186
        if [ -n "$old_omr_table" ]; then
            ip route del table "$old_omr_table" 169.254.0.0/16 dev "$interface" proto 186 2>/dev/null || true
        fi
        ip address del "$address/16" dev "$interface" 2>/dev/null || true
        rm -f "$directory/$interface.address" "$directory/$interface.ifindex" "$directory/$interface.omr-table"
        ;;
    *) exit 2 ;;
esac
