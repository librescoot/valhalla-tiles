#!/bin/bash
# Run inside Valhalla 3.6.3, from the checkout. The work directory is per build.
set -euo pipefail
repo=$PWD
cd "$1"
graph_id=$2
export OSMIUM_POOL_THREADS=2
mkdir coverage tiles artifacts
sources=(input/*.osm.pbf)
for source in "${sources[@]}"; do
    name=$(basename "$source" .osm.pbf)
    echo "Mapping road coverage for $name"
    # Use the node references of ways considered by graph.lua, not the PBF
    # bounding box or the outlying nodes of complete admin relations.
    osmium tags-filter "$source" w/highway w/route=ferry,shuttle_train -f pbf |
        osmium cat -F pbf -t node -f opl - |
        LC_ALL=C awk '
            $(NF-1) !~ /^x-?[0-9]/ || $NF !~ /^y-?[0-9]/ { exit 1 }
            {
                x = int((substr($(NF-1), 2) + 180) * 4)
                y = int((substr($NF, 2) + 90) * 4)
                cells[y * 1440 + x] = 1
            }
            END { for (cell in cells) print cell }
        ' > "coverage/$name.cells"
    test -s "coverage/$name.cells"
done

# osmium merge deduplicates identical objects, but preserves *different*
# versions of an ID. Never feed two versions into the same Mjolnir run.
if (( ${#sources[@]} == 1 )); then
    ln "${sources[0]}" graph.osm.pbf
else
    osmium merge "${sources[@]}" -o graph.osm.pbf
fi
osmium fileinfo -e -j graph.osm.pbf | python3 -c '
import json, sys
data = json.load(sys.stdin)["data"]
if not data["objects_ordered"] or data["multiple_versions"]:
    sys.exit("Unsorted or conflicting OSM snapshots; retry with synchronized extracts")
print("Common graph input:", data["count"])
'

curl -fsSL --retry 3 -o default_speeds.json https://raw.githubusercontent.com/OpenStreetMapSpeeds/schema/master/default_speeds.json
curl -fsSL --retry 3 -o graph.lua https://raw.githubusercontent.com/valhalla/valhalla/3.6.3/lua/graph.lua
cat "$repo/lua/librescoot-surface.lua" >> graph.lua
# One graph can span several time zones. Use the image's pinned boundaries.
valhalla_build_timezones > timezones.sqlite
test "$(spatialite timezones.sqlite 'SELECT count(*) FROM tz_world;')" -gt 0
valhalla_build_config \
    --mjolnir-include-bicycle false --mjolnir-include-pedestrian false \
    --mjolnir-concurrency 4 --mjolnir-tile-dir "$PWD/tiles" \
    --mjolnir-admin "$PWD/admin.sqlite" --mjolnir-timezone "$PWD/timezones.sqlite" \
    --mjolnir-default-speeds-config "$PWD/default_speeds.json" \
    --mjolnir-graph-lua-name "$PWD/graph.lua" > valhalla.json
valhalla_build_admins -c valhalla.json "$repo/admin-overlays/west-europe.osm.pbf" graph.osm.pbf
valhalla_build_tiles -j 4 -c valhalla.json graph.osm.pbf
valhalla_assign_speeds -j 4 -c valhalla.json
python3 "$repo/tools/split_graph.py" "$graph_id"
for archive in artifacts/*.tar; do
    # Keep the 8 MB decoder window used by the dashboard.
    zstd -19 -T4 -q "$archive"
    zstd -dc "$archive.zst" | cmp - "$archive"
done
du -sh input graph.osm.pbf tiles artifacts
printf 'Peak container memory (bytes): '
cat /sys/fs/cgroup/memory.peak
