import io
import sqlite3
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import forza


class TelemetryTests(unittest.TestCase):
    @staticmethod
    def packet(index, *, racing=False, x=None, grounded=True):
        packet = bytearray(324)
        struct.pack_into('<iI', packet, 0, 1, 1000 + index * 100)
        struct.pack_into('<3f', packet, 244, index * 2 if x is None else x, 10, 0)
        struct.pack_into('<f', packet, 256, 25)
        if grounded:
            struct.pack_into('<4f', packet, 68, .5, .5, .5, .5)
        if racing:
            struct.pack_into('<f', packet, 308, 1 + index / 10)
            packet[314] = 1
        return bytes(packet)

    def run_packets(self, packets, *, enabled=False, map_name=''):
        uri = f'file:telemetry-{id(self)}?mode=memory&cache=shared'
        connection = sqlite3.connect(uri, uri=True)
        self.addCleanup(connection.close)
        game_token = forza.GAME.set('FH5')
        self.addCleanup(forza.GAME.reset, game_token)
        socket = Mock()
        socket.recvfrom.side_effect = [
            (packet, ('192.168.20.14', 5300)) for packet in packets
        ]
        stop = Mock()
        stop.is_set.side_effect = [False]*len(packets) + [True]

        with patch.object(forza, 'connect', side_effect=lambda: sqlite3.connect(uri, uri=True)):
            forza.init_db()
            recorder = forza.Recorder()
        with patch.multiple(
            forza, latest={}, sequence=0, active_maps={'FH5': map_name},
            map_generations={'FH5': 0}, recording={'FH5': enabled},
            record_generations={'FH5': 0},
        ):
            forza.receive_loop(socket, stop, recorder)
            published = forza.latest
        recorder.close()
        return published, connection

    def test_recognizes_race_without_automatically_recording(self):
        published, db = self.run_packets([self.packet(i, racing=True) for i in range(8)])
        self.assertEqual(published['mode'], 'Race')
        self.assertEqual(db.execute('SELECT count(*) FROM samples').fetchone()[0], 0)
        self.assertEqual(db.execute('SELECT count(*) FROM world_samples').fetchone()[0], 0)

    def test_one_racing_packet_does_not_confirm_race(self):
        published, _ = self.run_packets([self.packet(0, racing=True)])
        self.assertEqual(published['mode'], 'Unknown')

    def test_manual_recording_keeps_segments_in_one_session(self):
        published, db = self.run_packets(
            [self.packet(0), self.packet(1), self.packet(2, x=2000), self.packet(3, x=2002)],
            enabled=True,
        )
        rows = db.execute('SELECT session,payload FROM samples ORDER BY ts').fetchall()
        self.assertEqual(len(rows), 4)
        self.assertEqual(len({sid for sid, _ in rows}), 1)
        frames = [forza.decode_payload(payload) for _, payload in rows]
        self.assertNotEqual(frames[1]['segment'], frames[2]['segment'])
        self.assertEqual(frames[2]['boundary'], 'Position jump')
        self.assertEqual(frames[-1], published)
        self.assertNotIn('raw', {row[1] for row in db.execute('PRAGMA table_info(samples)')})

    def test_world_samples_stay_in_confirmed_map_and_skip_airborne_packets(self):
        _, db = self.run_packets(
            [self.packet(0), self.packet(1), self.packet(2, grounded=False),
             self.packet(3, x=2000), self.packet(4, x=2004)],
            map_name='Mexico',
        )
        self.assertEqual(db.execute(
            'SELECT game,map,gx FROM world_samples ORDER BY gx'
        ).fetchall(), [('FH5', 'Mexico', 0), ('FH5', 'Mexico', 501)])

    def test_world_correction_survives_new_samples_and_can_be_restored(self):
        uri = f'file:correction-{id(self)}?mode=memory&cache=shared'
        connection = sqlite3.connect(uri, uri=True)
        self.addCleanup(connection.close)
        with patch.object(forza, 'connect', side_effect=lambda: sqlite3.connect(uri, uri=True)):
            forza.init_db()
            rows = [('FH5', 'Mexico', 0, 0, 5, 10, 1),
                    ('FH5', 'Rally', 0, 0, 5, 10, 1)]
            with connection:
                connection.executemany('INSERT INTO world_samples VALUES (?,?,?,?,?,?,?)', rows)
            forza.update_world_exclusion('FH5', 'Mexico', 0, 10, 0, True)
            with connection:
                connection.execute("UPDATE world_samples SET n=2 WHERE map='Mexico'")
            self.assertEqual(forza.load_surface('FH5', 'Mexico')['nodes'], [])
            self.assertEqual(forza.load_surface('FH5', 'Rally')['nodes'], [(0, 10, 0)])
            forza.update_world_exclusion('FH5', 'Mexico', 0, 10, 0, False)
            self.assertEqual(forza.load_surface('FH5', 'Mexico')['nodes'], [(0, 10, 0)])

    def test_rejects_invalid_packets_without_publishing_or_recording(self):
        invalid_flag = bytearray(self.packet(0))
        struct.pack_into('<i', invalid_flag, 0, 2)
        invalid_speed = bytearray(self.packet(1))
        struct.pack_into('<f', invalid_speed, 256, float('nan'))
        published, db = self.run_packets([bytes(323), bytes(invalid_flag), bytes(invalid_speed)],
                                         enabled=True)
        self.assertEqual(published, {})
        self.assertEqual(db.execute('SELECT count(*) FROM samples').fetchone()[0], 0)

    def test_parse_active_packet_and_gear(self):
        packet = bytearray(324)
        struct.pack_into('<iI', packet, 0, 1, 1234)
        struct.pack_into('<f', packet, 256, 25)

        for raw, display in ((0, 'R'), (3, '3')):
            with self.subTest(raw=raw):
                packet[319] = raw
                telemetry = forza.parse(packet, ('192.168.20.14', 5300))
                self.assertTrue(telemetry['active'])
                self.assertEqual(telemetry['gameMs'], 1234)
                self.assertAlmostEqual(telemetry['speed'], 90)
                self.assertEqual(telemetry['gear'], display)
                self.assertEqual(telemetry['gearRaw'], raw)


class HomePageTests(unittest.TestCase):
    def render_home(self, wifi_ip, path='/'):
        token = forza.GAME.set('FH5')
        self.addCleanup(forza.GAME.reset, token)
        handler = object.__new__(forza.Handler)
        handler.path = path
        handler.wfile = io.BytesIO()
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()

        with patch.object(forza, 'wifi_ipv4', return_value=wifi_ip):
            handler.do_GET()

        handler.send_response.assert_called_once_with(200)
        return handler.wfile.getvalue().decode('utf-8')

    def test_shows_lan_destinations_and_only_display_gear(self):
        page = self.render_home('192.168.20.11')
        self.assertIn('FH5 UDP 192.168.20.11:5300', page)
        self.assertIn('FH4 UDP 192.168.20.11:5301', page)
        self.assertIn("$('gear').textContent=t.gear", page)
        self.assertNotIn('gearRaw', page)

    def test_reports_missing_wifi_address(self):
        page = self.render_home(None)
        self.assertIn('Wi-Fi IPv4 unavailable', page)
        self.assertNotIn('0.0.0.0:5300', page)

    def test_world_tab_replaces_the_learning_tab_and_extra_map_button(self):
        markup = self.render_home(None).split('<script>', 1)[0]
        self.assertIn('<button data-view="world">World</button>', markup)
        self.assertIn('id="worldStats"', markup)
        self.assertNotIn('data-view="learning"', markup)
        self.assertNotIn('id="world">World map', markup)

    def test_header_groups_primary_views_separately_from_controls(self):
        page = self.render_home(None)
        nav = page.split('<nav class="nav" aria-label="Views">', 1)[1].split('</nav>', 1)[0]
        tabs = nav.split('<div class="view-tabs">', 1)[1].split('</div>', 1)[0]
        for name in ('drive', 'history', 'world'):
            self.assertIn(f'data-view="{name}"', tabs)
        self.assertNotIn('id="game"', nav)
        tools = page.split('<div class="header-tools">', 1)[1]
        selection, actions = tools.split('<div class="header-actions">', 1)
        self.assertIn('id="game"', selection)
        self.assertIn('id="mapSelect"', selection)
        self.assertTrue(actions.startswith('<button id="record"'))

    def test_shows_only_the_selected_games_maps(self):
        with patch.object(forza, 'active_maps', {'FH5': 'Hot Wheels', 'FH4': 'LEGO Valley'}):
            fh5_page = self.render_home('192.168.20.11')
            fh4_page = self.render_home('192.168.20.11', '/?game=FH4')
        for page, current, other in (
            (fh5_page, 'Hot Wheels', 'LEGO Valley'),
            (fh4_page, 'LEGO Valley', 'Hot Wheels'),
        ):
            markup = page.split('<script>', 1)[0]
            self.assertEqual(markup.count('id="mapSelect"'), 1)
            self.assertIn(f'<option selected>{current}</option>', markup)
            self.assertNotIn(f'>{other}</option>', markup)

class MapSwitchTests(unittest.TestCase):
    def test_web_switch_only_confirms_selected_game(self):
        handler = object.__new__(forza.Handler)
        handler.path = '/select-map?game=FH4&map=LEGO+Valley'
        handler.headers = {'X-Map-Selection': '1'}
        handler.reply = Mock()
        with patch.multiple(
            forza, active_maps={'FH5': '', 'FH4': ''},
            map_generations={'FH5': 0, 'FH4': 0}, sequence=0, latest={'game': 'FH4'},
        ):
            handler.do_POST()
            self.assertEqual(forza.active_maps, {'FH5': '', 'FH4': 'LEGO Valley'})
            self.assertEqual(forza.map_generations, {'FH5': 0, 'FH4': 1})
            self.assertEqual(forza.latest, {})
        handler.reply.assert_called_once_with(b'OK', 'text/plain')

    def test_confirmed_map_can_be_cleared_without_stopping_recording(self):
        with patch.multiple(
            forza, active_maps={'FH5': 'Mexico'}, map_generations={'FH5': 0},
            latest={}, recording={'FH5': True},
        ):
            forza.select_map('FH5', '')
            self.assertEqual(forza.active_maps['FH5'], '')
            self.assertEqual(forza.map_generations['FH5'], 1)
            self.assertTrue(forza.recording['FH5'])

    def test_mesh_leaves_gaps_and_keeps_two_height_layers_separate(self):
        rows = [(x, z, level, level * 2)
                for x, z in ((0, 0), (1, 0), (0, 1), (5, 5)) for level in (0, 5)]
        mesh = forza.surface_mesh(rows)
        self.assertEqual(len(mesh['faces']), 2)
        for face in mesh['faces']:
            self.assertEqual(len({mesh['nodes'][i][1] for i in face}), 1)


class HistoryTests(unittest.TestCase):
    def test_delete_finished_session_only_removes_its_own_recording(self):
        uri = f'file:history-{id(self)}?mode=memory&cache=shared'
        connection = sqlite3.connect(uri, uri=True)
        self.addCleanup(connection.close)
        handler = object.__new__(forza.Handler)
        handler.headers = {'X-Map-Selection': '1'}
        handler.reply = Mock()
        handler.send_error = Mock()
        with patch.object(forza, 'connect', side_effect=lambda: sqlite3.connect(uri, uri=True)):
            forza.init_db()
            with connection:
                connection.execute("INSERT INTO sessions(game,map,started,ended) VALUES ('FH5','Mexico',1,2)")
                connection.execute("INSERT INTO sessions(game,map,started,ended) VALUES ('FH4','Britain',1,2)")
                connection.executemany('INSERT INTO samples VALUES (?,?,?)', [(1, 1, b'a'), (2, 1, b'b')])
                connection.execute("INSERT INTO world_samples VALUES ('FH5','Mexico',0,0,0,0,1)")
            handler.path = '/delete-session?game=FH4&id=1'
            handler.do_POST()
            handler.send_error.assert_called_once_with(404, 'Recording not found')
            handler.send_error.reset_mock()
            handler.path = '/delete-session?game=FH5&id=1'
            with patch.object(forza, 'open_sessions', {1}):
                handler.do_POST()
            handler.send_error.assert_called_once_with(409, 'Stop the recording before deleting it')
            handler.do_POST()
            handler.reply.assert_called_once_with(b'OK', 'text/plain')
        self.assertEqual(connection.execute('SELECT id FROM sessions').fetchall(), [(2,)])
        self.assertEqual(connection.execute('SELECT session FROM samples').fetchall(), [(2,)])
        self.assertEqual(connection.execute('SELECT count(*) FROM world_samples').fetchone(), (1,))


class ReloadTests(unittest.TestCase):
    def test_waits_through_atomic_save_then_returns_on_change(self):
        server = Mock()
        script = Mock()
        script.stat.side_effect = [
            SimpleNamespace(st_mtime_ns=10),
            FileNotFoundError(),
            SimpleNamespace(st_mtime_ns=11),
        ]

        forza.serve_until_script_changes(server, script, initial_mtime=10)

        self.assertEqual(server.handle_request.call_count, 3)


if __name__ == '__main__':
    unittest.main()
