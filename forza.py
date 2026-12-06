import math
import zlib
import contextvars
import select
import argparse
import os
import socket
import subprocess
import sys
import struct
import threading
import json
import time
import sqlite3
import csv
import io
from contextlib import closing
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UDP_HOST = '0.0.0.0'
UDP_PORTS = {'FH5': 5300, 'FH4': 5301}
MAPS = {
    'FH5': ('Mexico', 'Rally', 'Hot Wheels'),
    'FH4': ('Britain', 'Fortune Island', 'LEGO Valley'),
}
EVENT_NAMES = json.loads(
    Path(__file__).with_name('forza_tracks.json').read_text(encoding='utf-8')
)['events']
active_maps = dict.fromkeys(MAPS, '')
map_generations = dict.fromkeys(MAPS, 0)
recording = dict.fromkeys(MAPS, False)
record_generations = dict.fromkeys(MAPS, 0)
open_sessions = set()
WORLD_CELL = 4
WORLD_LAYER = 2


def wifi_ipv4():
    try:
        output = subprocess.check_output(
            ['/sbin/ifconfig', 'en0'], text=True, stderr=subprocess.DEVNULL, timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in output.splitlines():
        if line.lstrip().startswith('inet '):
            return line.split()[1]
    return None


condition = threading.Condition()
latest = {}
sequence = 0
DB = Path(__file__).with_name('forza.sqlite3')
GAME = contextvars.ContextVar('game', default='FH5')


def select_map(game, map_name):
    global latest, sequence
    with condition:
        if map_name != active_maps[game]:
            active_maps[game] = map_name
            map_generations[game] += 1
            if latest.get('game') == game:
                latest = {}
                sequence += 1
                condition.notify_all()


def set_recording(game, enabled):
    with condition:
        if recording[game] != enabled:
            recording[game] = enabled
            record_generations[game] += 1


def decode_payload(value):
    return json.loads(zlib.decompress(value) if isinstance(value, bytes) else value)


def encode_payload(value):
    return zlib.compress(json.dumps(value, separators=(',', ':'), allow_nan=False).encode(), 3)


def connect():
    return sqlite3.connect(str(DB), timeout=10)


def init_db():
    with closing(connect()) as c, c:
        c.execute('PRAGMA journal_mode=WAL')
        c.executescript('''
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, game TEXT NOT NULL,
                map TEXT NOT NULL, event TEXT NOT NULL DEFAULT '',
                started REAL NOT NULL, ended REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS samples (
                session INTEGER NOT NULL, ts REAL NOT NULL, payload BLOB NOT NULL
            );
            CREATE INDEX IF NOT EXISTS samples_session ON samples(session, ts);
            CREATE TABLE IF NOT EXISTS world_samples (
                game TEXT, map TEXT, gx INTEGER, gz INTEGER, layer INTEGER,
                y REAL NOT NULL, n INTEGER NOT NULL,
                PRIMARY KEY(game, map, gx, gz, layer)
            );
            CREATE TABLE IF NOT EXISTS world_exclusions (
                game TEXT, map TEXT, gx INTEGER, gz INTEGER, layer INTEGER,
                PRIMARY KEY(game, map, gx, gz, layer)
            );
        ''')


class Recorder:
    def __init__(self):
        self.c = connect()
        self.game = GAME.get()
        self.sid = None
        self.record_generation = None
        self.session_map = ''
        self.pending = []
        self.world = []
        self.flush_at = time.monotonic()

    def flush(self):
        with self.c:
            if self.pending:
                self.c.executemany('INSERT INTO samples VALUES (?,?,?)', self.pending)
                self.c.execute('UPDATE sessions SET ended=? WHERE id=?',
                               (self.pending[-1][1], self.sid))
            self.c.executemany('''
                INSERT INTO world_samples VALUES (?,?,?,?,?,?,1)
                ON CONFLICT(game,map,gx,gz,layer) DO UPDATE SET
                    y=y+(excluded.y-y)/(n+1), n=n+1
            ''', self.world)
        self.pending.clear()
        self.world.clear()
        self.flush_at = time.monotonic()

    def tick(self, t=None, record_enabled=False, generation=None, map_name=''):
        if generation != self.record_generation:
            if self.pending:
                self.flush()
            with condition:
                open_sessions.discard(self.sid)
            self.sid = None
            self.record_generation = generation
        if t is not None and record_enabled:
            if self.sid is None:
                self.session_map = map_name
                with condition:
                    with self.c:
                        self.sid = self.c.execute(
                            'INSERT INTO sessions(game,map,started,ended) VALUES (?,?,?,?)',
                            (self.game, map_name, t['timestamp'], t['timestamp'])
                        ).lastrowid
                    open_sessions.add(self.sid)
            elif self.session_map and self.session_map != map_name:
                # A recording can span maps. Leave its label for the driver to assign.
                with self.c:
                    self.c.execute('UPDATE sessions SET map=? WHERE id=? AND map=?',
                                   ('', self.sid, self.session_map))
                self.session_map = ''
            self.pending.append((self.sid, t['timestamp'], encode_payload(t)))
        if time.monotonic()-self.flush_at >= 1 and (self.pending or self.world):
            self.flush()

    def close(self):
        try:
            self.flush()
        finally:
            self.c.close()
            with condition:
                open_sessions.discard(self.sid)


def surface_mesh(rows):
    # Keep different heights in the same horizontal cell as separate vertices.
    nodes = []
    columns = {}
    for gx, gz, layer, y in rows:
        columns.setdefault((gx, gz), []).append(len(nodes))
        nodes.append((gx * WORLD_CELL, y, gz * WORLD_CELL))

    faces = []
    for (gx, gz), indices in columns.items():
        for offsets in (((1, 0), (0, 1)), ((-1, 0), (0, -1))):
            first, second = (columns.get((gx+dx, gz+dz), ()) for dx, dz in offsets)
            for index in indices:
                y = nodes[index][1]
                nearby = [[i for i in column if abs(nodes[i][1]-y) <= WORLD_LAYER]
                          for column in (first, second)]
                if all(len(group) == 1 for group in nearby):
                    a, b = (group[0] for group in nearby)
                    heights = [nodes[i][1] for i in (index, a, b)]
                    if max(heights)-min(heights) <= WORLD_LAYER:
                        faces.append((index, a, b))
    return dict(nodes=nodes, faces=faces)


def load_surface(game, map_name):
    with closing(connect()) as c:
        rows = c.execute('''
            SELECT gx,gz,layer,y FROM world_samples AS w
            WHERE game=? AND map=? AND NOT EXISTS (
                SELECT 1 FROM world_exclusions AS e
                WHERE (e.game,e.map,e.gx,e.gz,e.layer)=(w.game,w.map,w.gx,w.gz,w.layer)
            )
            ORDER BY gx,gz,layer
        ''', (game, map_name)).fetchall()
    return surface_mesh(rows)


def update_world_exclusion(game, map_name, x, y, z, exclude):
    cell = (game, map_name, round(x/WORLD_CELL), round(z/WORLD_CELL), round(y/WORLD_LAYER))
    with closing(connect()) as c, c:
        if exclude:
            c.execute('INSERT OR IGNORE INTO world_exclusions VALUES (?,?,?,?,?)', cell)
        else:
            c.execute('DELETE FROM world_exclusions WHERE (game,map,gx,gz,layer)=(?,?,?,?,?)', cell)
    return cell


def i32(d,o): return struct.unpack_from("<i",d,o)[0]

def parse(d, addr):
    def f(offset):
        return struct.unpack_from('<f', d, offset)[0]
    gear = d[319]
    def i(o): return struct.unpack_from('<i',d,o)[0]
    def u(o): return struct.unpack_from('<I',d,o)[0]
    def b(o): return struct.unpack_from('<b',d,o)[0]
    return dict(active=i(0)==1, gameMs=u(4), car=i(212), carClass=i(216), pi=i(220), drivetrain=i(224), cylinders=i(228), idleRpm=f(12), velocity=[f(o) for o in (32,36,40)], angular=[f(o) for o in (44,48,52)], attitude=[f(o) for o in (56,60,64)], boost=f(284), fuel=f(288), bestLap=f(296), lastLap=f(300), currentLap=f(304), raceTime=f(308), lap=struct.unpack_from('<H',d,312)[0], racePosition=d[314], drivingLine=b(321), aiBrake=b(322), speed=f(256)*3.6, rpm=f(16), maxRpm=f(8),
                gear='R' if gear == 0 else str(gear), gearRaw=gear,
                power=f(260)/1000, torque=f(264), throttle=d[315]/255,
                brake=d[316]/255, clutch=d[317]/255,
                steering=max(-1, struct.unpack_from('<b',d,320)[0]/127),
                handbrake=d[318]/255, distance=f(292)/1000, x=f(244), y=f(248), z=f(252),
                gx=f(20)/9.81, gy=f(24)/9.81, gz=f(28)/9.81,
                tyres=[dict(temp=(f(268+i*4)-32)*5/9, slip=f(84+i*4),
                            suspension=f(68+i*4), wheelSpeed=f(100+i*4), rumbleStrip=i32(d,116+i*4), puddle=f(132+i*4), rumble=f(148+i*4), slipAngle=f(164+i*4), combinedSlip=f(180+i*4), travel=f(196+i*4)) for i in range(4)],
                source=addr[0], timestamp=time.time())


class DriveState:
    def __init__(self):
        self.prev = None
        self.segment = 0
        self.trip = 0.0
        self.mode = 'Unknown'
        self.race_seconds = 0.0
        self.explore_seconds = 0.0

    def reset(self):
        self.prev = None
        self.segment += 1
        self.race_seconds = self.explore_seconds = 0.0

    def process(self, t):
        prev = self.prev
        reason = ''
        if not t['active']:
            if prev is not None:
                self.reset()
            t.update(state='Inactive', mode=self.mode, segment=self.segment, trip=self.trip)
            return False
        if prev is not None:
            dt = ((t['gameMs']-prev['gameMs']) & 0xffffffff)/1000
            wall = t['timestamp']-prev['timestamp']
            distance = math.dist([t[k] for k in 'xyz'], [prev[k] for k in 'xyz'])
            speed = max(t['speed'], prev['speed'])/3.6
            if not 0 < dt < 0.5 or not 0 < wall < 0.8:
                reason = 'Timing gap'
            elif any(t[key] != prev[key] for key in ('car','pi','source')):
                reason = 'Vehicle/source change'
            elif distance > max(15, speed*dt*3+5):
                reason = 'Position jump'
            elif t['raceTime']+1 < prev['raceTime']:
                reason = 'Race clock reset'
            if reason:
                self.reset()
            else:
                self.trip += (t['speed']+prev['speed'])*dt/7200
                eligible = t['racePosition'] > 0 and t['raceTime'] > 0
                advance = t['raceTime']-prev['raceTime']
                self.race_seconds = self.race_seconds + dt if eligible and 0 < advance < 0.5 else 0
                self.explore_seconds = self.explore_seconds + dt if not eligible else 0
                if self.race_seconds >= 0.4 or self.explore_seconds >= 0.4:
                    self.mode = 'Race' if self.race_seconds >= 0.4 else 'Explore'
        t.update(state='Driving', mode=self.mode, segment=self.segment, trip=self.trip, boundary=reason)
        self.prev = t
        return prev is not None and not reason


def receive_loop(sock, stop, recorder):
    global latest, sequence
    sock.settimeout(0.5)
    drive = DriveState()
    game = GAME.get()
    map_generation = None
    last_cell = None
    last_progress = time.monotonic()
    suspended = False

    def publish(t):
        global latest, sequence
        with condition:
            latest = t
            sequence += 1
            condition.notify_all()

    while not stop.is_set():
        with condition:
            selected = active_maps[game]
            revision = map_generations[game]
            enabled = recording[game]
            generation = record_generations[game]
        if revision != map_generation:
            drive.reset()
            drive.mode = 'Unknown'
            last_cell = None
            map_generation = revision
        recorder.tick(generation=generation)
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            if not suspended and time.monotonic()-last_progress > 0.8:
                drive.reset()
                last_cell = None
                suspended = True
                if latest.get('game') == game:
                    publish(dict(latest, active=False, state='No telemetry', segment=drive.segment))
            continue
        if len(data) not in ((323,324) if game == 'FH4' else (324,)):
            continue
        try:
            t = parse(data, addr)
            json.dumps(t, allow_nan=False)
            if i32(data, 0) not in (0,1) or not 0 <= t['speed'] <= 1000:
                continue
        except (ValueError, struct.error):
            continue
        previous = drive.prev
        if t['active'] and previous and t['gameMs'] == previous['gameMs']:
            if not suspended and time.monotonic()-last_progress > 0.8:
                suspended = True
                last_cell = None
                publish(dict(previous, active=False, state='Frozen clock'))
            continue
        if suspended and t['active']:
            drive.reset()
        last_progress = time.monotonic()
        suspended = False
        continuous = drive.process(t)
        with condition:
            if revision != map_generations[game]:
                continue
            if generation != record_generations[game]:
                enabled = False
            t.update(game=game, map=selected, recording=enabled)
            if not continuous:
                last_cell = None
            elif selected and t['speed'] > 1 and sum(
                tyre['suspension'] > 0 for tyre in t['tyres']
            ) >= 2:
                cell = (round(t['x']/WORLD_CELL), round(t['z']/WORLD_CELL),
                        round(t['y']/WORLD_LAYER))
                if cell != last_cell:
                    recorder.world.append((game, selected, *cell, t['y']))
                    last_cell = cell
            else:
                last_cell = None
            publish(t)
        recorder.tick(t if t['active'] else None, enabled, generation, selected)


HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Forza Telemetry</title>
<style>
*{box-sizing:border-box}body{margin:0;padding:18px;background:#101418;color:#e6edf3;font:16px -apple-system,BlinkMacSystemFont,sans-serif;font-variant-numeric:tabular-nums}main{max-width:1050px;margin:auto}header,footer,.line{display:flex;justify-content:space-between;align-items:center;gap:12px}header,footer,.label{color:#9aa9b8;font-size:12px;letter-spacing:1.4px;text-transform:uppercase}header,footer{padding:12px 0}.panel{background:#192027;border:1px solid #303b45;border-radius:12px;padding:18px}.hero{display:grid;grid-template-columns:2fr 1fr 1fr;align-items:center;gap:20px}.speed{font-size:clamp(64px,11vw,128px);font-weight:700;line-height:1}.gear{font-size:80px;font-weight:650}.metric{font-size:28px;margin:4px 0 12px}.unit{font-size:14px;color:#9aa9b8}.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:14px}.track{height:13px;background:#303b45;border-radius:3px;overflow:hidden;margin:7px 0 15px}.fill{height:100%;width:0;background:#58ce92}.rpm{height:24px;position:relative}.rpm:after{content:'';position:absolute;inset:0;background:repeating-linear-gradient(to right,transparent 0,transparent calc(5% - 2px),#192027 calc(5% - 2px),#192027 5%);pointer-events:none}.steering{height:5px;background:#43505d;position:relative;margin:20px 8px}.steering:before{content:'';position:absolute;left:50%;height:15px;top:-5px;border-left:1px solid #aaa}#steerDot{position:absolute;left:50%;top:-5px;width:15px;height:15px;border-radius:50%;background:#68b8ee;transform:translateX(-50%)}canvas{display:block;width:100%;max-width:200px;margin:0 auto}.tyres{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-top:12px}.tyre{background:#101418;border-radius:8px;padding:12px}.temp{font-size:25px;margin:6px 0}.small{font-size:12px;color:#9aa9b8}@media(max-width:650px){.grid{grid-template-columns:1fr}.tyres{grid-template-columns:1fr 1fr}.gear{font-size:50px}.hero{gap:8px}.metric{font-size:20px}}

/* Full viewport workspace; compact screens use tabs rather than page scrolling. */
html,body{height:100%;overflow:hidden}body{padding:8px;font-size:clamp(11px,1.1vw,15px)}main{max-width:none;height:100%;height:calc(100dvh - 16px);display:grid;grid-template-rows:auto minmax(0,1fr) auto;gap:8px}header,footer{padding:3px 0;letter-spacing:.6px}header{flex-wrap:wrap}button,select{background:#26323d;color:#e6edf3;border:1px solid #43505d;border-radius:5px;padding:5px 8px;font:inherit}button{cursor:pointer}button[aria-pressed=true]{background:#38566b;border-color:#68b8ee}.workspace{display:grid;grid-template-columns:minmax(190px,1fr) minmax(0,2.2fr) minmax(190px,1fr);gap:8px;min-height:0}.stack{display:flex;flex-direction:column;gap:8px;min-width:0;min-height:0}.panel{padding:10px;border-radius:8px;min-width:0;min-height:0;overflow:auto;margin:0!important}.hero{gap:8px;grid-template-columns:1.4fr .7fr 1fr}.speed{font-size:clamp(30px,4.5vw,80px)}.gear{font-size:clamp(26px,3.2vw,60px)}.metric{font-size:clamp(14px,1.5vw,24px);margin:2px 0 5px}.unit,.small,.label{font-size:clamp(10px,.85vw,12px);letter-spacing:0}.track{height:8px;margin:4px 0 8px}.rpm{height:14px}.steering{margin:12px 8px}.tyres{gap:5px;margin-top:5px}.tyre{padding:6px}.temp{font-size:clamp(14px,1.6vw,23px);margin:3px 0}.routePanel{flex:1;display:flex;flex-direction:column;overflow:hidden;gap:5px}.routePanel .line{flex-wrap:wrap;gap:4px}.routeSlot{flex:1;min-height:0;position:relative}.elevSlot{height:clamp(45px,13vh,125px);position:relative;flex:none}.routeSlot canvas,.elevSlot canvas{position:absolute;inset:0;width:100%!important;height:100%!important;max-width:none}.gPanel{flex:1;display:flex;flex-direction:column;overflow:hidden}.gSlot{flex:1;min-height:0;position:relative;display:flex;align-items:center;justify-content:center}.gSlot canvas{width:auto;height:100%;max-width:100%;max-height:100%;object-fit:contain;aspect-ratio:1}.coachPanel{flex:1}.historyPanel{flex:1}.nav{display:flex;gap:4px;flex-wrap:wrap}.workspace[data-view=history] .left,.workspace[data-view=history] .right,.workspace[data-view=world] .left,.workspace[data-view=world] .right{display:none}.workspace[data-view=history],.workspace[data-view=world]{grid-template-columns:minmax(0,1fr) minmax(0,2fr)}.workspace[data-view=history] .historyPanel,.workspace[data-view=world] .worldPanel{display:block}.historyPanel,.worldPanel{display:none}.workspace[data-view=world] .worldPanel{overflow:auto}.workspace[data-view=history] .centre,.workspace[data-view=world] .centre{grid-column:2;grid-row:1}.workspace[data-view=history] .historyPanel,.workspace[data-view=world] .worldPanel{grid-column:1;grid-row:1}.compactNav{display:none}pre{font:inherit;overflow-wrap:anywhere}footer{white-space:nowrap;overflow:hidden}footer span{overflow:hidden;text-overflow:ellipsis}
@media(max-width:1050px),(max-height:650px){.compactNav{display:inline-block}.workspace[data-view=drive],.workspace[data-view=controls],.workspace[data-view=coach]{grid-template-columns:minmax(0,1fr) minmax(0,2fr)}.workspace[data-view=drive] .right,.workspace[data-view=controls] .right,.workspace[data-view=coach] .left{display:none}.workspace[data-view=coach] .right{grid-column:1;grid-row:1}.workspace[data-view=coach] .centre{grid-column:2;grid-row:1}.stack{gap:5px}.panel{padding:7px}.track{margin:3px 0 5px}.gPanel{min-height:75px}}
@media(max-width:650px){.workspace[data-view]{grid-template-columns:minmax(0,1fr)}.workspace[data-view=drive] .left,.workspace[data-view=drive] .right,.workspace[data-view=controls] .centre,.workspace[data-view=coach] .centre,.workspace[data-view=history] .centre{display:none}.workspace[data-view=coach] .right{grid-column:1}.workspace[data-view=drive] .centre{grid-column:1}.speed{font-size:52px}.gear{font-size:40px}.metric{font-size:22px}.label,.small{font-size:12px}.panel{padding:10px}}
.workspace[data-view=world] :is(#coachBanner,#resetRoute,.driveRouteDetail,.elevSlot){display:none}
@media(max-width:650px){
 .workspace[data-view=world]{grid-template-rows:auto minmax(0,1fr)}
 .workspace[data-view=world] .centre{grid-column:1;grid-row:2}
}

.header-controls,.header-tools,.header-selection,.header-actions,.nav,.view-tabs{display:flex;align-items:center;flex-wrap:wrap}
.header-controls{gap:12px}
.header-tools{gap:6px;border-left:1px solid #43505d;padding-left:12px}
.header-selection,.header-actions{gap:6px}
.header-actions{border-left:1px solid #43505d;padding-left:8px}
.view-tabs{gap:3px;padding:3px;background:#101418;border:1px solid #303b45;border-radius:8px}
.view-tabs button{background:transparent;border-color:transparent}
.view-tabs button[aria-pressed=true]{background:#38566b;border-color:#68b8ee}
@media(max-width:650px){
 .header-controls,.header-tools{width:100%}
 .header-controls{gap:8px}
 .header-tools{border-left:0;border-top:1px solid #43505d;padding:8px 0 0}
}
</style></head><body><main><header><span>FORZA / TELEMETRY</span><div class="header-controls">
<nav class="nav" aria-label="Views"><div class="view-tabs"><button data-view="drive" aria-pressed="true">Drive</button><button data-view="history">History</button><button data-view="world">World</button></div><button class="compactNav" data-view="controls">Controls</button><button class="compactNav" data-view="coach">Coach</button></nav>
<div class="header-tools"><div class="header-selection"><select id="game" aria-label="Game">{{GAME_OPTIONS}}</select><label>Map <select id="mapSelect">{{MAP_OPTIONS}}</select></label></div><div class="header-actions"><button id="record" type="button">Record</button><button id="fullscreen">Full screen</button></div></div>
</div><span id="status">WAITING</span></header><div class="workspace" data-view="drive"><div class="stack left"><section class="panel"><div class="hero"><div><div class="label">Speed</div><div class="speed" id="speed">--</div><span class="unit">km/h</span></div><div><div class="label">Gear</div><div class="gear" id="gear">--</div></div><div><div class="label">Power</div><div class="metric"><span id="power">--</span> <span class="unit">kW</span></div><div class="label">Torque</div><div class="metric"><span id="torque">--</span> <span class="unit">Nm</span></div></div></div><div class="line"><span class="label">Engine RPM</span><span id="rpm">--</span></div><div class="track rpm"><div class="fill" id="rpmBar"></div></div></section><section class="panel"><div class="label">Driver input</div><br><div id="inputs"></div><div class="line"><span>Steering</span><span id="steering">--</span></div><div class="steering"><div id="steerDot"></div></div></section><section class="panel" style="margin-top:14px"><div class="label">Tyres & suspension</div><div class="tyres" id="tyres"></div></section></div><div class="stack centre"><section class="panel routePanel" style="margin-top:14px"><div class="line"><span class="label" id="routeTitle">Driving route</span><div><button id="modeRoute">2D / 3D</button> <button id="fitRoute">Fit</button> <button id="resetRoute">Reset</button></div></div><div id="coachBanner" style="padding:8px;background:#26323d;border-radius:6px;font-weight:600">Waiting for telemetry</div><div class="routeSlot"><canvas id="route" width="1000" height="420" style="max-width:none;width:100%;height:auto;touch-action:none"></canvas></div><div class="line driveRouteDetail"><span id="trip">Trip: 0.00 km</span><span class="small">Blue: slow · Red: fast</span></div><div class="small" id="routeHint">Drag to rotate in 3D · Scroll to zoom</div><div class="line driveRouteDetail" style="margin-top:16px"><span class="label">Elevation profile</span><span id="elevStats" class="small">--</span></div><div class="elevSlot"><canvas id="elevation" width="1000" height="150" style="max-width:none;width:100%;height:auto"></canvas></div></section></div><div class="stack right"><section class="panel coachPanel" style="margin-bottom:14px"><div class="label">Driving status</div><div id="coachStatus" style="margin:10px 0">Waiting</div><div id="coachDetail" class="small"></div><div id="learnDetail" class="small"></div></section><section class="panel gPanel"><div class="label">G-force</div><div class="gSlot"><canvas id="gforce" width="300" height="300"></canvas></div><div class="line"><span id="lateral">--</span><span id="longitudinal">--</span></div></section></div><section class="panel historyPanel" style="margin-bottom:14px"><div class="label">Session recordings</div><div style="display:flex;gap:8px;flex-wrap:wrap;margin:12px 0"><select id="sessions" style="max-width:100%"></select><button id="refreshSessions">Refresh</button><button id="loadSession">Load</button><button id="liveMode">Live</button><button id="exportSession">CSV</button><button id="tagSession">Edit labels</button><button id="deleteSession">Delete recording</button></div><dialog id="sessionLabels"><form id="labelForm">
<label>Map <select id="sessionMap"></select></label>
<label>Event <input id="sessionEvent" list="eventNames" maxlength="150"></label><datalist id="eventNames"></datalist>
<button type="submit">Save</button><button type="button" id="cancelLabels">Cancel</button>
<div id="labelError" role="status"></div></form></dialog><div id="sessionStats" class="small">Select a recording to replay</div><div id="playControls" hidden style="margin-top:12px"><button id="play">Play</button> <select id="playSpeed"><option>0.5</option><option selected>1</option><option>2</option><option>4</option></select> × <span id="playTime"></span><input id="seek" type="range" min="0" max="1000" value="0" style="width:100%"></div></section><section class="panel worldPanel"><div class="label">Map coverage</div><p id="worldStats" role="status">Loading map…</p></section></div><footer><span id="source">Waiting for Xbox</span><span>{{UDP_LISTENERS}}</span><span id="rate">0 updates/s</span></footer></main>
<script>
const $=id=>document.getElementById(id), clamp=(x,a,b)=>Math.max(a,Math.min(b,x));
const inputs=['throttle','brake','clutch','handbrake'];
$('inputs').innerHTML=inputs.map((k,i)=>`<div class="line"><span>${k[0].toUpperCase()+k.slice(1)}</span><span id="${k}">--</span></div><div class="track"><div class="fill" id="${k}Bar" style="background:${['#58ce92','#ed6868','#8996a5','#e5b85c'][i]}"></div></div>`).join('');
$('tyres').innerHTML=['FRONT LEFT','FRONT RIGHT','REAR LEFT','REAR RIGHT'].map((n,i)=>`<div class="tyre"><div class="label">${n}</div><div class="temp" id="temp${i}">--</div><div class="line small"><span>Slip</span><span id="slip${i}">--</span></div><div class="track"><div class="fill" id="susp${i}" style="background:#68b8ee"></div></div><div class="small">Suspension</div></div>`).join('');
function bar(id,v){$(id).style.width=clamp(v*100,0,100)+'%'}
function drawG(x,z){const c=$('gforce').getContext('2d');c.clearRect(0,0,300,300);c.strokeStyle='#43505d';c.lineWidth=1;for(const r of [40,80,120]){c.beginPath();c.arc(150,150,r,0,Math.PI*2);c.stroke()}c.beginPath();c.moveTo(20,150);c.lineTo(280,150);c.moveTo(150,20);c.lineTo(150,280);c.stroke();const scale=80/Math.max(1,Math.hypot(x,z)/1.5),px=150-x*scale,py=150+z*scale;c.strokeStyle='#68b8ee';c.lineWidth=3;c.beginPath();c.moveTo(150,150);c.lineTo(px,py);c.stroke();c.fillStyle='#68b8ee';c.beginPath();c.arc(px,py,8,0,Math.PI*2);c.fill()}
let latest=null,rendered=null,count=0,rateTime=performance.now();
let replay=false, replaySession=null, frames=[], cursor=0, playing=false, playClock=0, playStart=0;
const stream=new EventSource('/stream');
const recordStates=JSON.parse('{{RECORD_STATES}}');
let sessionLabels=[];
function renderRecord(){ $('record').textContent=recordStates[game()]?'Stop recording':'Record'; }
const workspace=document.querySelector('.workspace');
const isWorldView=()=>workspace.dataset.view==='world';
let worldFaces=[], worldNodes=[];
const game=()=>$('game').value;
const api=(p)=>p+(p.includes('?')?'&':'?')+'game='+game();
async function loadWorld(){
 const g=game(), stats=$('worldStats');
 if(!selectedMaps[g]){
  stats.textContent='Choose a map to see its coverage.';
  return;
 }
 try{
  const response=await fetch(api('/map'));
  if(!response.ok)throw Error('Could not load the world map.');
  const data=await response.json();
  if(g!==game() || !isWorldView())return;
  worldFaces=data.faces;
  worldNodes=data.nodes.map(([x,y,z])=>({x,y,z}));
  stats.textContent=`${worldNodes.length} sampled cells · ${worldFaces.length} faces`;
  routeDirty=true;
 }catch(error){
  if(g===game() && isWorldView())stats.textContent=error.message;
 }
}
$('game').onchange=()=>{
 renderMapOptions();renderRecord();pause();replay=false;frames=[];clearRoute();
 worldFaces=[];worldNodes=[];$('playControls').hidden=true;refreshSessions();
 if(isWorldView()){$('worldStats').textContent='Loading map…';loadWorld()}
};
setInterval(()=>{if(isWorldView())loadWorld()},10000);
let path=[], lastPoint=null, tripBase=null, routeDirty=true;
let mode3D=true, driveMode3D=true,yaw=.65,pitch=.65,zoom=1,drag=null;
const routeCanvas=$('route');
$('modeRoute').onclick=()=>{mode3D=!mode3D;zoom=1;routeDirty=true};
$('fitRoute').onclick=()=>{zoom=1;yaw=.65;pitch=.65;routeDirty=true};
routeCanvas.onpointerdown=e=>{if(!mode3D)return;drag=[e.clientX,e.clientY];routeCanvas.setPointerCapture(e.pointerId)};
routeCanvas.onpointermove=e=>{if(!drag)return;yaw+=(e.clientX-drag[0])*.008;pitch=clamp(pitch+(e.clientY-drag[1])*.008,.05,1.57);drag=[e.clientX,e.clientY];routeDirty=true};
routeCanvas.onpointerup=routeCanvas.onpointercancel=()=>{drag=null};
routeCanvas.addEventListener('wheel',e=>{e.preventDefault();zoom=clamp(zoom*Math.exp(-e.deltaY*.001),.3,12);routeDirty=true},{passive:false});
function drawRoute(){
 const cv=routeCanvas,c=cv.getContext('2d'),w=cv.width,h=cv.height;c.clearRect(0,0,w,h);
 $('modeRoute').textContent=mode3D?'Switch to 2D':'Switch to 3D';
 const world=isWorldView(), extent=world?worldNodes:path;
 if(!extent.length){if(!world)drawElevation();return}
 let minX=Infinity,maxX=-Infinity,minY=Infinity,maxY=-Infinity,minZ=Infinity,maxZ=-Infinity;
 for(const p of extent){minX=Math.min(minX,p.x);maxX=Math.max(maxX,p.x);minY=Math.min(minY,p.y);maxY=Math.max(maxY,p.y);minZ=Math.min(minZ,p.z);maxZ=Math.max(maxZ,p.z)}
 const cx=(minX+maxX)/2,cy=(minY+maxY)/2,cz=(minZ+maxZ)/2;
 const project=p=>{const x=p.x-cx,y=p.y-cy,z=p.z-cz;if(!mode3D)return [x,-z];const u=x*Math.cos(yaw)-z*Math.sin(yaw),v=x*Math.sin(yaw)+z*Math.cos(yaw);return [u,-y*Math.cos(pitch)-v*Math.sin(pitch)]};
 const projected=extent.map(project);let loX=Infinity,hiX=-Infinity,loY=Infinity,hiY=-Infinity;
 for(const [x,y] of projected){loX=Math.min(loX,x);hiX=Math.max(hiX,x);loY=Math.min(loY,y);hiY=Math.max(hiY,y)}
 const scale=zoom*Math.min((w-48)/Math.max(30,hiX-loX),(h-48)/Math.max(30,hiY-loY));
 const screen=([x,y])=>[w/2+(x-(loX+hiX)/2)*scale,h/2+(y-(loY+hiY)/2)*scale];
 c.lineWidth=3;c.lineCap='round';
 if(mode3D){c.strokeStyle='#43505d';c.lineWidth=1;for(let i=0;i<=5;i++){const x=minX+(maxX-minX)*i/5,z=minZ+(maxZ-minZ)*i/5;for(const pair of [[{x,y:minY,z:minZ},{x,y:minY,z:maxZ}],[{x:minX,y:minY,z},{x:maxX,y:minY,z}]]){c.beginPath();c.moveTo(...screen(project(pair[0])));c.lineTo(...screen(project(pair[1])));c.stroke()}}}
 if(world){
  const vertices=worldNodes.map(p=>screen(project(p)));
  c.fillStyle='#42687a';c.strokeStyle='#577484';c.lineWidth=.5;
  for(const face of worldFaces){
   c.beginPath();c.moveTo(...vertices[face[0]]);c.lineTo(...vertices[face[1]]);
   c.lineTo(...vertices[face[2]]);c.closePath();c.fill();c.stroke();
  }
  c.fillStyle='#7eb6c9';
  for(const [x,y] of vertices)c.fillRect(x-1,y-1,2,2);
  return;
 }
 const pts=path.map(p=>screen(project(p)));

 c.lineWidth=3;for(let i=1;i<path.length;i++){if(path[i].gap)continue;c.strokeStyle=`hsl(${220*(1-clamp(path[i].speed/160,0,1))},85%,60%)`;c.beginPath();c.moveTo(...pts[i-1]);c.lineTo(...pts[i]);c.stroke()}
 if(!pts.length){drawElevation();return} const b=pts[pts.length-1];c.fillStyle='#fff';c.beginPath();c.arc(...b,6,0,Math.PI*2);c.fill();
 if(pts.length>1&&!path[path.length-1].gap){const a=pts[pts.length-2],angle=Math.atan2(b[1]-a[1],b[0]-a[0]);c.save();c.translate(...b);c.rotate(angle);c.beginPath();c.moveTo(15,0);c.lineTo(5,-5);c.lineTo(5,5);c.closePath();c.fill();c.restore()}
 drawElevation();
}
function drawElevation(){
 const cv=$('elevation'),c=cv.getContext('2d'),w=cv.width,h=cv.height;c.clearRect(0,0,w,h);if(!path.length){$('elevStats').textContent='--';return}
 let lo=Infinity,hi=-Infinity;for(const p of path){lo=Math.min(lo,p.y);hi=Math.max(hi,p.y)}
 const end=path[path.length-1],total=Math.max(1,end.dist),range=Math.max(1,hi-lo),pos=p=>[24+p.dist/total*(w-48),h-20-(p.y-lo)/range*(h-40)];
 c.strokeStyle='#68b8ee';c.lineWidth=2;c.beginPath();path.forEach((p,i)=>{if(!i||p.gap)c.moveTo(...pos(p));else c.lineTo(...pos(p))});c.stroke();
 let start=end;for(let i=path.length-1;i>0&&end.dist-start.dist<20;i--){if(path[i].gap)break;start=path[i-1]}
 const horizontal=end.dist-start.dist,grade=horizontal>=10?(100*(end.y-start.y)/horizontal).toFixed(1)+'%':'--';
 $('elevStats').textContent='Height '+end.y.toFixed(1)+' m · Range '+(hi-lo).toFixed(1)+' m · Grade '+grade;
}
$('resetRoute').onclick=()=>{path=[];lastPoint=null;tripBase=latest?latest.trip:null;routeDirty=true;$('trip').textContent='Trip: 0.00 km'};
function ingest(t){$('coachBanner').textContent=t.active?(t.mode||'Unknown')+' · '+(t.map||'Map unconfirmed'):t.state;
$('learnDetail').textContent='';if(latest&&t.segment!==latest.segment)lastPoint=null;latest=t;$('coachStatus').textContent=(t.mode||'Legacy')+' · '+(t.state||'Recorded');$('coachDetail').textContent=(t.coach||'')+(t.boundary?' · '+t.boundary:'');if(tripBase===null)tripBase=t.trip;$('trip').textContent='Trip: '+Math.max(0,t.trip-tripBase).toFixed(2)+' km';if(!t.active){lastPoint=null;return}const p={x:t.x,y:t.y,z:t.z,speed:t.speed,time:t.timestamp};const dist=lastPoint?Math.hypot(p.x-lastPoint.x,p.z-lastPoint.z):Infinity;if(dist>=2){p.gap=!lastPoint||dist>Math.max(50,(p.time-lastPoint.time)*Math.max(p.speed,lastPoint.speed)/3.6*3);p.dist=(path.length?path[path.length-1].dist:0)+(p.gap?0:dist);path.push(p);lastPoint=p;routeDirty=true}}
stream.onmessage=e=>{count++;if(!replay){const t=JSON.parse(e.data);if(t.game!==game()){$('game').value=t.game;$('game').onchange()}ingest(t)}};
setInterval(()=>{if(routeDirty){drawRoute();routeDirty=false}},200);
stream.onerror=()=>{if(!replay){latest=null;rendered=null;lastPoint=null}};
function update(now){requestAnimationFrame(update);if(now-rateTime>=1000){$('rate').textContent=Math.round(count*1000/(now-rateTime))+' updates/s';count=0;rateTime=now}const t=latest;if(!t||(!replay&&Date.now()/1000-t.timestamp>2)){$('status').textContent='WAITING · STALE DATA';$('coachBanner').textContent='Waiting for telemetry';$('status').style.color='#e5b85c';document.querySelectorAll('.left .panel,.right .panel').forEach(p=>p.style.opacity='.65');return}if(t.timestamp===rendered)return;rendered=t.timestamp;document.querySelectorAll('.left .panel,.right .panel').forEach(p=>p.style.opacity=t.active?'1':'.65');$('status').textContent=replay?'REPLAY':t.active?'LIVE':'INACTIVE';$('status').style.color=t.active?'#58ce92':'#8996a5';for(const k of ['speed','power','torque'])$(k).textContent=Math.round(t[k]);$('gear').textContent=t.gear;$('rpm').textContent=Math.round(t.rpm)+' / '+Math.round(t.maxRpm);const ratio=t.rpm/Math.max(1,t.maxRpm);bar('rpmBar',ratio);$('rpmBar').style.background=ratio>.9?'#ed6868':ratio>.75?'#e5b85c':'#58ce92';for(const k of inputs){$(k).textContent=Math.round(t[k]*100)+'%';bar(k+'Bar',t[k])}$('steering').textContent=t.steering.toFixed(2);$('steerDot').style.left=(50+clamp(t.steering,-1,1)*50)+'%';drawG(t.gx,t.gz);$('lateral').textContent='Lat '+t.gx.toFixed(2)+' G';$('longitudinal').textContent='Long '+t.gz.toFixed(2)+' G';t.tyres.forEach((v,i)=>{$('temp'+i).textContent=v.temp.toFixed(1)+' °C';$('slip'+i).textContent=v.slip.toFixed(3);bar('susp'+i,v.suspension)});$('source').textContent='Xbox / '+t.source+' · '+t.distance.toFixed(2)+' km'}
async function refreshSessions(){try{const g=game(),rows=await (await fetch(api('/sessions'))).json();if(game()!==g)return;const old=$('sessions').value;sessionLabels=rows;$('sessions').replaceChildren(...rows.map(r=>new Option([r.event,r.map,new Date(r.started*1000).toLocaleString()].filter(Boolean).join(' · '),r.id)));if(rows.some(r=>String(r.id)===old))$('sessions').value=old}catch(e){$('sessionStats').textContent=String(e)}}
function clearRoute(){path=[];lastPoint=null;tripBase=null;latest=null;rendered=null;routeDirty=true}
function seekTo(i){clearRoute();cursor=i;for(let j=0;j<=i;j++)ingest(frames[j]);syncSeek()}
function syncSeek(){if(!frames.length)return;const elapsed=frames[cursor].timestamp-frames[0].timestamp,total=frames[frames.length-1].timestamp-frames[0].timestamp;$('seek').value=total?elapsed/total*1000:0;$('playTime').textContent=elapsed.toFixed(1)+' / '+total.toFixed(1)+' s'}
function pause(){playing=false;$('play').textContent='Play'}
$('refreshSessions').onclick=refreshSessions;
$('loadSession').onclick=async()=>{const id=$('sessions').value;if(!id)return;pause();try{$('sessionStats').textContent='Loading…';const response=await fetch(api('/recording?id='+id));if(!response.ok)throw Error('Load failed');const data=await response.json();if(!data.frames.length)throw Error('No committed samples');frames=data.frames;replay=true;replaySession=Number(id);$('playControls').hidden=false;seekTo(0);const a=data.stats;$('sessionStats').textContent=`${a.distance.toFixed(2)} km · ${a.duration.toFixed(0)} s active · Avg ${a.average.toFixed(1)} km/h · Max ${a.max.toFixed(1)} km/h · Peak lateral ${a.lateral.toFixed(2)} G · ${frames.length} replay frames` }catch(e){$('sessionStats').textContent=String(e)}};
$('liveMode').onclick=()=>{pause();replay=false;frames=[];clearRoute();$('playControls').hidden=true;$('sessionStats').textContent='Select a recording to replay'};
$('exportSession').onclick=()=>{if($('sessions').value)location.href=api('/csv?id='+$('sessions').value)};
$('seek').oninput=()=>{pause();if(!frames.length)return;const target=frames[0].timestamp+(frames[frames.length-1].timestamp-frames[0].timestamp)*Number($('seek').value)/1000;let i=0;while(i+1<frames.length&&frames[i+1].timestamp<=target)i++;seekTo(i)};
$('play').onclick=()=>{if(!frames.length)return;if(playing){pause();return}if(cursor===frames.length-1)seekTo(0);playing=true;playClock=performance.now();playStart=frames[cursor].timestamp;$('play').textContent='Pause'};
$('playSpeed').onchange=()=>{playClock=performance.now();if(frames.length)playStart=frames[cursor].timestamp};
setInterval(()=>{if(!playing||!replay)return;const target=playStart+(performance.now()-playClock)/1000*Number($('playSpeed').value);while(cursor+1<frames.length&&frames[cursor+1].timestamp<=target)ingest(frames[++cursor]);syncSeek();if(cursor===frames.length-1)pause()},25);

function setView(view){
 const wasWorld=isWorldView();
 workspace.dataset.view=view;
 document.querySelectorAll('button[data-view]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.view===view)));
 if(view==='history')refreshSessions();
 if(view==='world'){
  if(!wasWorld){
   driveMode3D=mode3D;
   mode3D=true;
   $('worldStats').textContent='Loading map…';
  }
  loadWorld();
 }else if(wasWorld){
  mode3D=driveMode3D;
 }
 $('routeTitle').textContent=isWorldView()?'World map':'Driving route';
 routeDirty=true;
}
document.querySelectorAll('button[data-view]').forEach(b=>b.onclick=()=>setView(b.dataset.view));
$('fullscreen').onclick=async()=>{try{if(document.fullscreenElement)await document.exitFullscreen();else await document.documentElement.requestFullscreen()}catch(e){$('fullscreen').textContent='Unavailable'}};
document.addEventListener('fullscreenchange',()=>{$('fullscreen').textContent=document.fullscreenElement?'Exit full screen':'Full screen'});
const resizeCanvas=()=>{for(const id of ['route','elevation']){const c=$(id),r=c.getBoundingClientRect();if(r.width<1||r.height<1)continue;const w=Math.round(r.width),h=Math.round(r.height);if(c.width!==w||c.height!==h){c.width=w;c.height=h;routeDirty=true}}};
if(window.ResizeObserver){const ro=new ResizeObserver(resizeCanvas);ro.observe(document.querySelector('.routeSlot'));ro.observe(document.querySelector('.elevSlot'))}window.addEventListener('resize',resizeCanvas);resizeCanvas();

async function post(path, params){
 const response=await fetch(path+'?'+new URLSearchParams(params),{
  method:'POST',headers:{'X-Map-Selection':'1'}
 });
 if(!response.ok)throw Error(await response.text());
}
$('record').onclick=async()=>{
 const g=game(), enabled=!recordStates[g];
 $('record').disabled=true;
 try{
  await post('/record-control',{game:g,enabled:enabled?'1':'0'});
  recordStates[g]=enabled;renderRecord();
  if(!enabled)refreshSessions();
 }catch(error){$('routeHint').textContent=error.message}
 finally{$('record').disabled=false}
};
const eventCatalog = {{EVENT_NAMES}};
let labelTarget;
function suggestEvents(){
 const {game: g} = labelTarget, map = $('sessionMap').value;
 const published = map ? eventCatalog[g][map] : Object.values(eventCatalog[g]).flat();
 const previous = sessionLabels.filter(row=>!map || row.map===map).map(row=>row.event);
 $('eventNames').replaceChildren(...Array.from(new Set([...published,...previous].filter(Boolean))).sort()
  .map(name=>new Option(name,name)));
}
$('tagSession').onclick=()=>{
 const row=sessionLabels.find(r=>String(r.id)===$('sessions').value);
 if(!row)return;
 labelTarget={game:game(),id:row.id};
 $('sessionMap').replaceChildren(new Option('Unconfirmed',''),
  ...Object.keys(eventCatalog[labelTarget.game]).map(name=>new Option(name,name)));
 $('sessionMap').value=row.map;
 $('sessionEvent').value=row.event;
 $('labelError').textContent='';
 suggestEvents();
 $('sessionLabels').showModal();
};
$('sessionMap').onchange=suggestEvents;
$('cancelLabels').onclick=()=>$('sessionLabels').close();
$('labelForm').onsubmit=async e=>{
 e.preventDefault();
 try{
  await post('/session-labels',{...labelTarget,map:$('sessionMap').value,event:$('sessionEvent').value});
  $('sessionLabels').close();
  refreshSessions();
 }catch(error){$('labelError').textContent=error.message}
};
$('deleteSession').onclick=async()=>{
 const row=sessionLabels.find(r=>String(r.id)===$('sessions').value);
 if(!row)return;
 const name=row.event || new Date(row.started*1000).toLocaleString();
 if(!confirm('Permanently delete this recording? '+name))return;
 const g=game();
 try{
  await post('/delete-session',{game:g,id:row.id});
  if(game()===g){
   if(replaySession===row.id)$('liveMode').click();
   refreshSessions();
   $('sessionStats').textContent='Recording deleted';
  }
 }catch(error){$('sessionStats').textContent=error.message}
};
renderRecord();

const mapSelect = $('mapSelect');
const selectedMaps = {{SELECTED_MAPS}};
function renderMapOptions(){
 const g = game();
 mapSelect.replaceChildren(new Option('Unconfirmed', ''),
  ...Object.keys(eventCatalog[g]).map(name => new Option(name, name)));
 mapSelect.value = selectedMaps[g];
}
mapSelect.onchange = async () => {
 const g = game(), name = mapSelect.value;
 mapSelect.disabled = true;
 try {
  await post('/select-map', {game:g, map:name});
  selectedMaps[g] = name;
  if(game() === g)location.assign('/?game=' + g);
 } catch (error) {
  if(game() === g)renderMapOptions();
  $('routeHint').textContent = error.message;
 } finally {
  mapSelect.disabled = false;
 }
};
refreshSessions();drawG(0,0);requestAnimationFrame(update);
</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        url = urlparse(self.path)
        # A cross-origin form cannot set this header.
        if self.headers.get('X-Map-Selection') != '1':
            self.send_error(403)
            return
        params = parse_qs(url.query)
        game = params.get('game', [''])[0]
        map_name = params.get('map', [''])[0]
        if game not in MAPS:
            self.send_error(400, 'Unknown game')
            return
        if url.path == '/select-map':
            if map_name and map_name not in MAPS[game]:
                self.send_error(400, 'Unknown map')
                return
            select_map(game, map_name)
        elif url.path == '/record-control':
            enabled = params.get('enabled', [''])[0]
            if enabled not in ('0', '1'):
                self.send_error(400, 'Invalid recording state')
                return
            set_recording(game, enabled == '1')
        elif url.path in ('/session-labels', '/delete-session'):
            if map_name and map_name not in MAPS[game]:
                self.send_error(400, 'Unknown map')
                return
            try:
                sid = int(params['id'][0])
            except (KeyError, ValueError):
                self.send_error(400, 'Invalid session ID')
                return
            if url.path == '/delete-session':
                with condition:
                    if sid in open_sessions:
                        self.send_error(409, 'Stop the recording before deleting it')
                        return
                    with closing(connect()) as c, c:
                        updated = c.execute(
                            'DELETE FROM sessions WHERE id=? AND game=?', (sid, game)
                        ).rowcount
                        if updated:
                            c.execute('DELETE FROM samples WHERE session=?', (sid,))
            else:
                event = params.get('event', [''])[0].strip()
                with closing(connect()) as c, c:
                    updated = c.execute(
                        'UPDATE sessions SET map=?,event=? WHERE id=? AND game=?',
                        (map_name, event, sid, game)
                    ).rowcount
            if not updated:
                self.send_error(404, 'Recording not found')
                return
        else:
            self.send_error(404)
            return
        self.reply(b'OK', 'text/plain')

    def reply(self, body, content_type, filename=None):
        self.send_response(200)
        self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(body)))
        if filename: self.send_header('Content-Disposition','attachment; filename='+filename)
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        game=parse_qs(url.query).get('game',['FH5'])[0]
        if game not in MAPS: self.send_error(400); return
        GAME.set(game)
        if url.path == '/map':
            with condition:
                map_name = active_maps[game]
            self.reply(json.dumps(load_surface(game, map_name)).encode(), 'application/json')
            return
        if url.path == '/sessions':
            with closing(connect()) as c:
                c.row_factory = sqlite3.Row
                rows = [dict(row) for row in c.execute(
                    'SELECT id,map,event,started,ended FROM sessions WHERE game=? ORDER BY id DESC',
                    (game,)
                )]
            self.reply(json.dumps(rows).encode(), 'application/json')
            return
        if url.path in ('/recording','/csv'):
            try: sid = int(parse_qs(url.query)['id'][0])
            except (ValueError,KeyError,IndexError): self.send_error(400); return
            with closing(connect()) as c:
                session = c.execute('SELECT map,event FROM sessions WHERE id=? AND game=?',
                                    (sid, game)).fetchone()
                if session is None:
                    self.send_error(404, 'Recording not found')
                    return
                rows = c.execute('SELECT payload FROM samples WHERE session=? ORDER BY ts', (sid,))
                if url.path == '/csv':
                    out=io.StringIO(); writer=csv.writer(out); keys=None
                    for (payload,) in rows:
                        t=decode_payload(payload); t.setdefault('game',game); tyres=t.pop('tyres')
                        for i,v in enumerate(tyres):
                            for k,value in v.items(): t['tyre%d_%s'%(i,k)]=value
                        t['map'], t['event'] = session
                        if keys is None: keys=list(t); writer.writerow(keys)
                        writer.writerow([t.get(k,'') for k in keys])
                    self.reply(out.getvalue().encode(),'text/csv', 'session-%d.csv'%sid); return
                frames=[]; last=None; duration=distance=maximum=lateral=0; last_frame=-1; final=None
                for (payload,) in rows:
                    t=decode_payload(payload); t.setdefault('game',game); t['map'], t['event'] = session; final=t
                    if t['active']:
                        maximum=max(maximum,t['speed']); lateral=max(lateral,abs(t['gx']))
                        if last and last['active'] and t.get('segment')==last.get('segment'):
                            dt=t['timestamp']-last['timestamp']
                            if 0<dt<0.5: duration+=dt; distance+=(t['speed']+last['speed'])*dt/7200
                    if t['timestamp']-last_frame>=0.09 or (last and (t['active']!=last['active'] or t.get('segment')!=last.get('segment'))): frames.append(t); last_frame=t['timestamp']
                    last=t
                if final and (not frames or frames[-1]!=final): frames.append(final)
            self.reply(json.dumps(dict(frames=frames,stats=dict(distance=distance,duration=duration,average=distance*3600/duration if duration else 0,max=maximum,lateral=lateral))).encode(),'application/json'); return
        if self.path == '/stream':
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            seen = -1
            try:
                while not stop.is_set():
                    with condition:
                        changed = condition.wait_for(lambda: sequence != seen or stop.is_set(), timeout=5)
                        if stop.is_set():
                            break
                        seen = sequence
                        current = latest
                    if changed and current:
                        message = 'data: ' + json.dumps(current) + '\n\n'
                    else:
                        message = ': heartbeat\n\n'
                    self.wfile.write(message.encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if url.path != '/':
            self.send_error(404)
            return
        address = wifi_ipv4()
        destinations = ' · '.join(
            f'{game} UDP {address}:{port}' for game, port in UDP_PORTS.items()
        ) if address else 'Wi-Fi IPv4 unavailable'
        game_options = ''.join(
            f'<option{" selected" if name == game else ""}>{name}</option>'
            for name in MAPS
        )
        page = HTML.replace('{{UDP_LISTENERS}}', destinations).replace(
            '{{GAME_OPTIONS}}', game_options
        ).replace('{{EVENT_NAMES}}', json.dumps(EVENT_NAMES))
        with condition:
            selected_map = active_maps[game]
            map_options = '<option value="">Unconfirmed</option>' + ''.join(
                f'<option{" selected" if name == selected_map else ""}>{name}</option>'
                for name in MAPS[game]
            )
            page = page.replace('{{MAP_OPTIONS}}', map_options).replace(
                '{{SELECTED_MAPS}}', json.dumps(active_maps)
            ).replace('{{RECORD_STATES}}', json.dumps(recording))
        body = page.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def serve_until_script_changes(server, script, initial_mtime):
    server.timeout = 0.5
    while True:
        server.handle_request()
        try:
            if script.stat().st_mtime_ns != initial_mtime:
                return
        except FileNotFoundError:
            # An editor can briefly remove the file while replacing it.
            continue


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--http-port',type=int,default=8080)
    parser.add_argument('--reload',action='store_true',help='Restart when this Python script changes')
    parser.add_argument('--world-cell', nargs=6, metavar=('ACTION','GAME','MAP','X','Y','Z'),
                        help='Exclude or restore a world sample cell (action: exclude or restore)')
    for game, names in MAPS.items():
        parser.add_argument(f'--{game.lower()}-map', choices=names,
                            help=f'Confirm initial {game} map (default: unconfirmed)')
    args=parser.parse_args()
    if args.world_cell:
        action, game, name, *coordinates = args.world_cell
        try:
            x, y, z = map(float, coordinates)
            if action not in ('exclude', 'restore') or name not in MAPS.get(game, ()):
                raise ValueError
            if not all(map(math.isfinite, (x, y, z))):
                raise ValueError
        except ValueError:
            parser.error('Expected exclude|restore GAME MAP X Y Z with finite coordinates')
        init_db()
        cell = update_world_exclusion(game, name, x, y, z, action == 'exclude')
        print(f'{action}: {cell}')
        raise SystemExit(0)
    script = Path(__file__).resolve()
    initial_mtime = script.stat().st_mtime_ns if args.reload else None
    restart = False
    init_db()
    for game in MAPS:
        active_maps[game] = getattr(args, f'{game.lower()}_map') or ''
    stop=threading.Event(); workers=[]; sockets=[]
    def run_game(sock,game):
        GAME.set(game)
        recorder = Recorder()
        try:
            receive_loop(sock, stop, recorder)
        finally:
            recorder.close()
    try:
        for port in UDP_PORTS.values():
            sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); sockets.append(sock); sock.bind((UDP_HOST,port))
        with ThreadingHTTPServer(('127.0.0.1',args.http_port),Handler) as server:
            for sock,game in zip(sockets,UDP_PORTS):
                worker=threading.Thread(target=run_game,args=(sock,game)); workers.append(worker); worker.start()
            listeners = ' / '.join(
                f"{game} ({active_maps[game] or 'unconfirmed'}) UDP {port}"
                for game, port in UDP_PORTS.items()
            )
            print(f'{listeners} · http://localhost:{args.http_port}', flush=True)
            try:
                if args.reload:
                    serve_until_script_changes(server, script, initial_mtime)
                    restart = True
                else:
                    server.serve_forever()
            except KeyboardInterrupt: pass
    finally:
        stop.set()
        with condition: condition.notify_all()
        for worker in workers: worker.join()
        for sock in sockets: sock.close()
    if restart:
        print('Script changed. Restarting…', flush=True)
        os.execv(sys.executable, [sys.executable, *sys.argv])
