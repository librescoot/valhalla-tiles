#!/usr/bin/env python3
"""Package regional extracts from one finished Valhalla 3.6.3 road graph."""
import io
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
import tarfile
import tempfile


MARKER = 'librescoot-graph-id'
INDEX_ENTRY = struct.Struct('<QII')  # valhalla_build_extract: offset, GraphId, size


def tile_id(path):
    level, number = path.removesuffix('.gph').split('/', 1)
    return (int(number.replace('/', '')) << 3) | int(level)


def coverage_ids(cells):
    # The road hierarchy shares an origin at (-180, -90). One local cell
    # (0.25 degrees) also needs its arterial (1) and highway (4) parents.
    ids = set()
    for cell in cells:
        row, col = divmod(cell, 1440)
        for level, scale in enumerate((16, 4, 1)):
            number = (row // scale) * (1440 // scale) + col // scale
            ids.add((number << 3) | level)
    return ids


def search_bin_owners(path):
    # Long edges (notably ferries) create search-only tiles even where no
    # source way has a node. Read the packed 3.6.3 GraphTileHeader: the last
    # bin offset counts GraphIds immediately before the forward restrictions.
    with path.open('rb') as f:
        header = f.read(272)
        counts = struct.unpack_from('<Q', header, 40)[0]
        if counts & ((1 << 42) - 1):  # 21 bits each for nodes and directed edges
            raise ValueError(f'{path}: road tile outside all source coverage')
        end = struct.unpack_from('<I', header, 96)[0]
        count = struct.unpack_from('<I', header, 212)[0]
        f.seek(end - count * 8)
        return {edge & ((1 << 25) - 1) for edge, in struct.iter_unpack('<Q', f.read(count * 8))}


def verify_archive(path, graph_id):
    with tarfile.open(path, 'r:') as tar:
        members = tar.getmembers()
        if members[0].name != 'index.bin' or any(not item.isfile() for item in members):
            raise ValueError(f'{path}: expected indexed Valhalla extract')
        markers = [m for m in members if m.name == MARKER]
        if len(markers) != 1 or tar.extractfile(markers[0]).read() != graph_id:
            raise ValueError(f'{path}: incompatible graph identifier')
        entries = [(m.offset_data, tile_id(m.name), m.size) for m in members if m.name.endswith('.gph')]
        index = tar.extractfile(members[0]).read()
        if not entries or len(entries) + 2 != len(members) or list(INDEX_ENTRY.iter_unpack(index)) != entries:
            raise ValueError(f'{path}: invalid tile index')
        if len({tile for _, tile, _ in entries}) != len(entries):
            raise ValueError(f'{path}: duplicate tile ID')


def package(tiles, output, graph_id):
    # Link only this region's tiles into the stock packer's input directory.
    # Hard links keep all shared tiles byte-identical without a staging copy.
    with tempfile.TemporaryDirectory(dir='.') as tmp:
        for tile in tiles:
            target = Path(tmp) / tile.relative_to('tiles')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.hardlink_to(tile)
        config = {'mjolnir': {'tile_dir': tmp, 'tile_extract': str(output)}}
        subprocess.run(['valhalla_build_extract', '-i', json.dumps(config)], check=True)
    # Append only: index.bin must stay first and its absolute offsets must not move.
    with tarfile.open(output, 'a:') as tar:
        marker = tarfile.TarInfo(MARKER)
        marker.size = len(graph_id)
        tar.addfile(marker, io.BytesIO(graph_id))
    verify_archive(output, graph_id)


def split_graph(graph_id):
    if not re.fullmatch(rb'[A-Za-z0-9._-]{1,128}', graph_id):
        raise ValueError('invalid graph identifier')
    tiles = {tile_id(str(p.relative_to('tiles'))): p for p in Path('tiles').rglob('*.gph')}
    regions = {}
    for coverage in sorted(Path('coverage').glob('*.cells')):
        ids = coverage_ids(map(int, coverage.read_text().split())) & tiles.keys()
        if not any(tile & 7 == 2 for tile in ids):
            raise ValueError(f'{coverage.stem}: no local road tiles')
        regions[coverage.stem] = ids
    covered = set().union(*regions.values())
    for tile in tiles.keys() - covered:
        owners = search_bin_owners(tiles[tile])
        if not owners or not owners <= covered:
            raise ValueError(f'{tiles[tile]}: invalid search bin references')
        for ids in regions.values():
            if owners & ids:
                ids.add(tile)
    for name, ids in regions.items():
        output = Path('artifacts') / f'valhalla_tiles_{name}.tar'
        package([tiles[tile] for tile in ids], output, graph_id)
        print(f'{output}: {len(ids)} tiles, {output.stat().st_size} bytes')


if __name__ == '__main__':
    split_graph(sys.argv[1].encode('ascii'))
