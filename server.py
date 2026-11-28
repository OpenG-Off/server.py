#!/usr/bin/env python3
"""Nova Strike — локальный сервер комнат.
Запустите на одном компьютере в сети (админ), остальные открывают http://IP_админа:8000
Сервер только передаёт служебные данные WebRTC; сама игра идёт напрямую между компьютерами.
Нужен только стандартный Python 3, ничего устанавливать не надо."""
import os, json, os, socket, threading, time, uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get('PORT', 8000))
OFFER_TTL = 90      # предложение живёт 90 с, если никто не подключился
ROOM_TTL = 15       # комната пропадает из списка, если админ молчит 15 с

lock = threading.Lock()
rooms = {}
# ---- очередь с таймером: набрали игроков или истёк таймер -> матч, недостающих заполнят боты ----
QUEUE_WAIT = 25
MODES = {'tdm': 10, 'ffa': 8}     # вместимость матча по режиму
queues = {m: {'players': [], 'deadline': None} for m in MODES}
matches = {}                      # mid -> {mode, players, bots, t}
qplayers = {}                     # qid -> {name, mode, mid}

def queue_tick(t):
    for mode, q in queues.items():
        if not q['players']:
            q['deadline'] = None
            continue
        full = len(q['players']) >= MODES[mode]
        if full or (q['deadline'] and t >= q['deadline']):
            mid = uuid.uuid4().hex[:8]
            names = [p['name'] for p in q['players']]
            matches[mid] = {'mode': mode, 'players': names, 'bots': MODES[mode] - len(names), 't': t}
            for p in q['players']:
                qplayers[p['qid']]['mid'] = mid
            q['players'] = []
            q['deadline'] = None
    for mid in list(matches):
        if t - matches[mid]['t'] > 6 * 3600:
            del matches[mid]
          # hid -> {name, players, seen, offers:[{oid,sdp,t}], answers:{oid:sdp}}

def prune(t):
    for hid in list(rooms):
        r = rooms[hid]
        if t - r['seen'] > ROOM_TTL:
            del rooms[hid]
            continue
        r['offers'] = [o for o in r['offers'] if t - o['t'] < OFFER_TTL]

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj=None, raw=None, ctype='application/json'):
        if raw is None:
            raw = json.dumps(obj if obj is not None else {}).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        n = int(self.headers.get('Content-Length') or 0)
        try:
            return json.loads(self.rfile.read(n) or b'{}')
        except Exception:
            return {}

    def do_GET(self):
        p = urlparse(self.path).path
        if p in ('/', '/index.html'):
            try:
                with open(os.path.join(HERE, 'index.html'), 'rb') as f:
                    return self._send(200, raw=f.read(), ctype='text/html; charset=utf-8')
            except OSError:
                return self._send(404, {'error': 'index.html не найден рядом с server.py'})
        if p == '/api/rooms':
            with lock:
                prune(time.time())
                out = [{'id': hid, 'name': r['name'], 'players': r['players'], 'free': len(r['offers'])}
                       for hid, r in rooms.items()]
            return self._send(200, out)
        parts = p.split('/')
        if len(parts) == 5 and parts[1] == 'api' and parts[2] == 'host' and parts[4] == 'answers':
            with lock:
                r = rooms.get(parts[3])
                if not r:
                    return self._send(404, {'error': 'нет комнаты'})
                r['seen'] = time.time()
                out = [{'oid': k, 'sdp': v} for k, v in r['answers'].items()]
                r['answers'] = {}
            return self._send(200, out)
        if p == '/api/queue/status':
            from urllib.parse import parse_qs
            qid = parse_qs(urlparse(self.path).query).get('qid', [''])[0]
            with lock:
                t = time.time()
                queue_tick(t)
                info = qplayers.get(qid)
                if not info:
                    return self._send(404, {'error': 'нет в очереди'})
                if info.get('mid') and info['mid'] in matches:
                    m = matches[info['mid']]
                    return self._send(200, {'state': 'started', 'mid': info['mid'], 'mode': m['mode'],
                                            'players': m['players'], 'bots': m['bots']})
                q = queues[info['mode']]
                left = max(0, int((q['deadline'] or t) - t))
                return self._send(200, {'state': 'waiting', 'count': len(q['players']),
                                        'cap': MODES[info['mode']], 'left': left})
        return self._send(404, {'error': 'не найдено'})

    def do_POST(self):
        p = urlparse(self.path).path
        parts = p.split('/')
        b = self._body()
        t = time.time()
        with lock:
            prune(t)
            queue_tick(t)
            if p == '/api/queue/join':
                mode = str(b.get('mode') or 'tdm')
                if mode not in MODES:
                    return self._send(400, {'error': 'неизвестный режим'})
                qid = uuid.uuid4().hex[:10]
                name = str(b.get('name') or 'Игрок')[:16]
                qplayers[qid] = {'name': name, 'mode': mode, 'mid': None}
                q = queues[mode]
                q['players'].append({'qid': qid, 'name': name})
                if q['deadline'] is None:
                    q['deadline'] = t + QUEUE_WAIT
                queue_tick(t)
                return self._send(200, {'qid': qid, 'mode': mode})
            if p == '/api/host':
                hid = uuid.uuid4().hex[:8]
                rooms[hid] = {'name': str(b.get('name') or 'Игра')[:30], 'players': 1,
                              'seen': t, 'offers': [], 'answers': {}}
                return self._send(200, {'id': hid})
            if len(parts) == 5 and parts[1] == 'api' and parts[2] == 'host' and parts[4] == 'offers':
                r = rooms.get(parts[3])
                if not r:
                    return self._send(404, {'error': 'нет комнаты'})
                r['seen'] = t
                try:
                    r['players'] = max(1, int(b.get('players') or 1))
                except (TypeError, ValueError):
                    pass
                oid = uuid.uuid4().hex[:10]
                r['offers'].append({'oid': oid, 'sdp': str(b.get('sdp', ''))[:300000], 't': t})
                return self._send(200, {'oid': oid})
            if len(parts) == 4 and parts[1] == 'api' and parts[2] == 'join':
                r = rooms.get(parts[3])
                if not r or not r['offers']:
                    return self._send(409, {'error': 'нет свободных мест'})
                o = r['offers'].pop(0)
                return self._send(200, {'oid': o['oid'], 'sdp': o['sdp']})
            if len(parts) == 5 and parts[1] == 'api' and parts[2] == 'answer':
                r = rooms.get(parts[3])
                if not r:
                    return self._send(404, {'error': 'нет комнаты'})
                r['answers'][parts[4]] = str(b.get('sdp', ''))
                return self._send(200, {'ok': 1})
            if len(parts) == 4 and parts[1] == 'api' and parts[2] == 'close':
                rooms.pop(parts[3], None)
                return self._send(200, {'ok': 1})
        return self._send(404, {'error': 'не найдено'})

def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('10.255.255.255', 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return socket.gethostbyname(socket.gethostname())

if __name__ == '__main__':
    srv = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    print('Nova Strike: сервер запущен.')
    print('Админ открывает:  http://localhost:%d' % PORT)
    print('Друзья открывают: http://%s:%d' % (local_ip(), PORT))
    print('Остановить: Ctrl+C')
    srv.serve_forever()
