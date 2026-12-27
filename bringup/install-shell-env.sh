#!/usr/bin/env bash
# Make every new terminal of this user use rmw_multipath_cpp.
#
#   bash bringup/install-shell-env.sh [--overlay WORKSPACE]... [--remove | --refresh]
#
# Writes one managed block at the END of ~/.bashrc, between the markers below.
# Running it again replaces the block; --remove deletes it; --refresh only
# updates ROS_DOMAIN_ID in an existing block and keeps its overlays.  The previous
# ~/.bashrc is kept as ~/.bashrc.before-multipath-<time>.
#
# The block comes last on purpose: it overrides earlier ROS lines such as
# RMW_IMPLEMENTATION=rmw_zenoh_cpp, ZENOH_CONFIG_OVERRIDE or another
# ROS_DOMAIN_ID.  It sources, in this order,
#   1. bringup/activate-rmw.sh  (ROS 2 Humble + this RMW, clears raw Zenoh settings)
#   2. each --overlay workspace's install/local_setup.bash (e.g. ros_tcp_endpoint)
#   3. ROS_DOMAIN_ID from the node configuration (node.ros_domain_id)
set -euo pipefail
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
rc=${RMW_MULTIPATH_BASHRC:-$HOME/.bashrc}
begin='# >>> rmw_multipath_cpp (managed by ./multipath setup) >>>'
end='# <<< rmw_multipath_cpp <<<'

overlays=()
remove=false
refresh=false
while [[ $# -gt 0 ]]; do
  case $1 in
    --overlay)
      [[ $# -ge 2 ]] || { echo 'install-shell-env: --overlay needs a workspace path' >&2; exit 2; }
      given=$2; ws=$(realpath -m -- "$2"); shift 2
      # Accept the workspace, its install/ directory or local_setup.bash itself.
      for candidate in "$ws/install/local_setup.bash" "$ws/local_setup.bash" "$ws"; do
        if [[ -f $candidate && $candidate == */local_setup.bash ]]; then ws=$candidate; break; fi
      done
      [[ $ws == */local_setup.bash && -f $ws ]] || {
        echo "install-shell-env: no install/local_setup.bash in $given (build the workspace first)" >&2; exit 2; }
      overlays+=("$ws")
      ;;
    --remove) remove=true; shift ;;
    --refresh) refresh=true; shift ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "install-shell-env: unknown option $1" >&2; exit 2 ;;
  esac
done

domain=$(env PYTHONPATH="$project/control" python3 - <<'PY'
import os
from pathlib import Path
from multipath.config import config_search_paths, load
explicit = os.environ.get("RMW_MULTIPATH_CONFIG_FILE")
candidates = [Path(explicit)] if explicit else list(map(Path, config_search_paths()))
path = next((p for p in candidates if p.is_file()), None)
print(load(path)["node"]["ros_domain_id"] if path else "")
PY
)

touch "$rc"
lines=()
for ws in "${overlays[@]}"; do lines+=("source $(printf %q "$ws")"); done
# Rewrite exactly: the block is "\n<begin>...<end>\n" appended at the end of
# the file, so removing it gives back the file byte for byte.
status=$(BEGIN="$begin" END="$end" REMOVE="$remove" REFRESH="$refresh" DOMAIN="$domain" \
  ACTIVATE="source $(printf %q "$project/bringup/activate-rmw.sh")" \
  python3 - "$rc" "${lines[@]}" <<'PY'
import os, shutil, sys, time
from pathlib import Path
rc, overlays = Path(sys.argv[1]), sys.argv[2:]
begin, end = os.environ["BEGIN"], os.environ["END"]
current = rc.read_text()
text = current
# Written as <previous text>"\n"<begin>...<end>"\n", so the previous text
# is everything before the "\n" that starts the block.
b = text.find("\n" + begin + "\n")
if b >= 0:
    e = text.find("\n" + end + "\n", b)
    if e >= 0:
        if os.environ["REFRESH"] == "true":
            overlays = [line for line in text[b:e].splitlines()
                        if line.startswith("source ") and line != os.environ["ACTIVATE"]]
        text = text[:b] + text[e + len(end) + 2:]
if text == current and os.environ["REFRESH"] == "true":
    print("absent"); raise SystemExit       # setup --no-shell: leave the file alone
if os.environ["REMOVE"] != "true":
    rows = [begin, "# ROS 2 in every new terminal uses rmw_multipath_cpp. Edit with ./multipath shell.",
            os.environ["ACTIVATE"], *overlays]
    if os.environ["DOMAIN"]:
        rows.append("export ROS_DOMAIN_ID=" + os.environ["DOMAIN"])
    rows.append(end)
    if text and not text.endswith("\n"):
        text += "\n"
    text += "\n" + "\n".join(rows) + "\n"
if text == current:
    print("unchanged"); raise SystemExit
backup = Path(f"{rc}.before-multipath-{time.strftime('%Y%m%d%H%M%S')}")
shutil.copy2(rc, backup)
rc.write_text(text)
print(f"changed {backup}")
PY
)
case $status in
  absent) echo "note: ~/.bashrc has no rmw_multipath_cpp block; set ROS_DOMAIN_ID=$domain in your terminals yourself"
          exit 0 ;;
  unchanged) echo "~/.bashrc already up to date" ;;
  changed\ *) if $remove; then echo "removed the rmw_multipath_cpp block from $rc (previous: ${status#changed })"
              else echo "updated $rc (previous: ${status#changed })"; fi ;;
esac

$remove && exit 0

# Earlier lines are overridden by the block; list them so nobody is surprised.
notes=$(awk -v b="$begin" '$0 == b {exit} /^[^#]*(RMW_IMPLEMENTATION|ZENOH_CONFIG_OVERRIDE|ZENOH_ROUTER_CONFIG_URI|ROS_DOMAIN_ID|rmw_zenoh_config)/ {print "  line " NR ": " $0}' "$rc")
if [[ -n $notes ]]; then
  echo "note: these earlier ~/.bashrc lines are now overridden by the block:"
  echo "$notes"
fi

# A ros2 daemon started under another RMW or domain would keep answering
# `ros2 topic list` with stale results.  Stop it; the next ros2 call restarts it.
bash -c "source $(printf %q "$project/bringup/activate-rmw.sh") >/dev/null 2>&1; \
  ${domain:+export ROS_DOMAIN_ID=$domain;} ros2 daemon stop >/dev/null 2>&1" || true
echo "open a new terminal (or run: source ~/.bashrc) to use it"
