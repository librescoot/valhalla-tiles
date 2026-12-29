from contextlib import chdir
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from tools import split_graph


class SplitGraphTests(unittest.TestCase):
    def test_graph_identity_and_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'region.tar'
            with tarfile.open(archive, 'w') as tar:
                for name, data in [('index.bin', struct.pack('<QII', 1536, (827319 << 3) | 2, 4)),
                                   ('2/000/827/319.gph', b'tile'),
                                   ('librescoot-graph-id', b'graph-1')]:
                    member = tarfile.TarInfo(name)
                    member.size = len(data)
                    tar.addfile(member, io.BytesIO(data))
            split_graph.verify_archive(archive, b'graph-1')
            with self.assertRaisesRegex(ValueError, 'incompatible graph'):
                split_graph.verify_archive(archive, b'graph-2')
            with archive.open('r+b') as f:
                f.seek(512)
                f.write(struct.pack('<Q', 1537))
            with self.assertRaisesRegex(ValueError, 'invalid tile index'):
                split_graph.verify_archive(archive, b'graph-1')

    def test_regions_share_parents_and_keep_search_bins(self):
        # Two cells in one parent with a hole between them, plus a distant
        # region. A ferry crosses a fourth cell without any nodes in it.
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp), patch.object(split_graph, 'package') as package:
            Path('artifacts').mkdir()
            package.side_effect = lambda tiles, output, graph_id: output.touch()
            Path('coverage').mkdir()
            Path('coverage/a.cells').write_text('0\n2\n')
            Path('coverage/b.cells').write_text('1\n2\n')
            Path('coverage/c.cells').write_text('16\n')
            for name in ['0/000/000', '0/000/001', '1/000/000', '1/000/004',
                         '2/000/000/000', '2/000/000/001', '2/000/000/002', '2/000/000/016']:
                tile = Path(f'tiles/{name}.gph')
                tile.parent.mkdir(parents=True, exist_ok=True)
                tile.touch()
            ferry = Path('tiles/2/000/000/003.gph')
            data = bytearray(296)
            struct.pack_into('<I', data, 96, 296)
            struct.pack_into('<I', data, 212, 1)
            struct.pack_into('<Q', data, 288, (123 << 25) | (2 << 3) | 2)
            ferry.write_bytes(data)
            split_graph.split_graph(b'tiles-1.2_3')
            a, b, c = [set(call.args[0]) for call in package.call_args_list]
            self.assertEqual(a & b, {Path('tiles/0/000/000.gph'), Path('tiles/1/000/000.gph'),
                                     Path('tiles/2/000/000/002.gph'), ferry})
            self.assertEqual(a - b, {Path('tiles/2/000/000/000.gph')})
            self.assertEqual(b - a, {Path('tiles/2/000/000/001.gph')})
            self.assertEqual(len(c), 3)
            self.assertFalse((a | b) & c)
            struct.pack_into('<Q', data, 40, 1)
            ferry.write_bytes(data)
            with self.assertRaisesRegex(ValueError, 'outside all source coverage'):
                split_graph.split_graph(b'other')

    def test_invalid_graph_ids(self):
        for value in (b'', b'x' * 129, b'a/b', b'a\nb', b'\xff'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'invalid graph'):
                split_graph.split_graph(value)


@unittest.skipUnless(os.environ.get('COMMON_GRAPH_DIR'), 'Set COMMON_GRAPH_DIR to a Hamburg + Schleswig-Holstein build')
class CommonGraphRoutingTests(unittest.TestCase):
    def route(self, config, start, end):
        path = self.tmp / 'valhalla.json'
        path.write_text(json.dumps(config))
        query = {'costing': 'motor_scooter', 'locations': [
            {'lat': lat, 'lon': lon, 'search_cutoff': 500} for lat, lon in (start, end)]}
        run = subprocess.run(['valhalla_service', path, 'route', json.dumps(query)],
                             text=True, capture_output=True, timeout=60)
        self.assertIn(run.returncode, (0, 1), run.stderr)
        return json.loads(next(line for line in reversed(run.stdout.splitlines()) if line.startswith('{')))

    def test_standalone_and_combined_routing(self):
        work = Path(os.environ['COMMON_GRAPH_DIR']).resolve()
        config = json.loads((work / 'valhalla.json').read_text())
        south, central = (53.445, 9.9843), (53.5511, 9.9937)
        kiel, lubeck = (54.3233, 10.1228), (53.8655, 10.6866)
        with tempfile.TemporaryDirectory() as tmp:
            self.tmp = Path(tmp)
            joined = self.tmp / 'joined'
            shared = 0
            graph_ids = set()
            for name, start, end in [('hamburg', south, central), ('schleswig-holstein', kiel, lubeck)]:
                archive = work / 'artifacts' / f'valhalla_tiles_{name}.tar'
                # No loose tile fallback: each marked tar must work by itself.
                config['mjolnir'].update(tile_dir=str(self.tmp / 'absent'), tile_extract=str(archive))
                self.assertIn('trip', self.route(config, start, end))
                if name == 'hamburg':
                    self.assertEqual(self.route(config, south, kiel)['error_code'], 171)
                with tarfile.open(archive) as tar:
                    graph_ids.add(tar.extractfile('librescoot-graph-id').read())
                    for tile in tar:
                        if not tile.name.endswith('.gph'):
                            continue
                        output = joined / tile.name
                        if output.exists():
                            self.assertEqual(output.read_bytes(), tar.extractfile(tile).read(), tile.name)
                            shared += 1
                        else:
                            output.parent.mkdir(parents=True, exist_ok=True)
                            with output.open('wb') as f:
                                shutil.copyfileobj(tar.extractfile(tile), f)
            self.assertGreater(shared, 0)
            self.assertEqual(len(graph_ids), 1)
            config['mjolnir'].update(tile_dir=str(joined), tile_extract='')
            trip = self.route(config, south, kiel)['trip']
            self.assertEqual(len(trip['legs']), 1)
            self.assertGreater(trip['summary']['length'], 100)
            print(f"{shared} shared tiles, Hamburg to Kiel: {trip['summary']['length']} km")
