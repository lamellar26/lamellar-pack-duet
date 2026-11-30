"""Client for the other machine's lamellar web entry. Never raises: every failure comes back as a Result with a reason."""
import json, os, socket, time, urllib.error, urllib.parse, urllib.request


class Result:
    def __init__(self, ok, answer='', secs=0.0, why='', detail='', log=None):
        self.ok, self.answer, self.secs, self.why, self.detail = ok, answer, secs, why, detail   # why: timeout / down / bad / failed
        self.log = log or []                                                                    # the peer's work log lines (stream mode)
    def __repr__(self): return f'Result(ok={self.ok}, why={self.why!r}, secs={self.secs}, answer={self.answer[:60]!r})'


class Peer:
    def __init__(self, o):
        self.url = (o.get('peer_url') or '').rstrip('/'); self.key = o.get('key') or ''
        self.timeout = float(o.get('timeout') or 600); self.ct = float(o.get('connect_timeout') or 5)
        self.retries = int(o.get('retries') or 0); self.model = o.get('peer_model') or 'duet-peer'

    def _req(self, path, data=None, headers=None, timeout=None):
        h = {'X-Lamellar-Key': self.key, **(headers or {})}
        req = urllib.request.Request(self.url + path, data=data, headers=h, method='POST' if data is not None else 'GET')
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r: return r.status, r.read()

    def _call(self, fn):
        """Run fn() with retries on connection errors / 5xx. Returns (value, why, detail)."""
        last = ('down', 'no peer_url') if not self.url else None
        for attempt in range(self.retries + 1 if self.url else 0):
            try: return fn(), '', ''
            except urllib.error.HTTPError as e:
                last = ('bad', f'HTTP {e.code}')
                if e.code < 500: break
            except (socket.timeout, TimeoutError) as e:
                return None, 'timeout', str(e) or 'timed out'
            except urllib.error.URLError as e:
                if isinstance(e.reason, (socket.timeout, TimeoutError)): return None, 'timeout', str(e.reason)
                last = ('down', str(e.reason))
            except (ConnectionError, OSError) as e:
                last = ('down', f'{type(e).__name__}: {e}')
            if attempt < self.retries: time.sleep(1)
        return None, last[0], last[1]

    def health(self):
        v, why, detail = self._call(lambda: json.loads(self._req('/health', timeout=self.ct)[1]))
        return bool(v and v.get('ok')), (v or {}) if v else {'why': why, 'detail': detail}

    def upload(self, chat, path):
        """Send one local file into the peer conversation's uploads/. Returns (remote relative path or None, why)."""
        with open(path, 'rb') as f: data = f.read()
        hdr = {'X-Filename': urllib.parse.quote(os.path.basename(path)), 'X-Lamellar-Chat-Id': chat, 'Content-Type': 'application/octet-stream'}
        v, why, detail = self._call(lambda: json.loads(self._req('/v1/lamellar/upload', data, hdr, timeout=60)[1]))
        return ((v or {}).get('file'), why or ('' if (v or {}).get('file') else 'bad'))

    def files(self, chat, wait=240):
        """Collect the real files the peer's job created or changed (GET /v1/lamellar/files, core 0.2.9+).
        Returns (tar.gz bytes or None, why). Waits while the peer still says 409 (its worker is finishing a post-answer review)."""
        if not self.url: return None, 'down: no peer_url'
        t_end = time.time() + wait
        while True:
            try:
                st, b = self._req('/v1/lamellar/files', headers={'X-Lamellar-Chat-Id': chat}, timeout=120)
                return (b, '') if st == 200 else (None, f'HTTP {st}')
            except urllib.error.HTTPError as e:
                if e.code == 409 and time.time() < t_end: time.sleep(3); continue
                return None, f'HTTP {e.code}' + (' (peer core older than 0.2.9?)' if e.code == 404 else '')
            except (socket.timeout, TimeoutError, urllib.error.URLError, ConnectionError, OSError) as e:
                return None, f'down: {type(e).__name__}: {e}'

    def ask(self, chat, text, stream=False):
        """stream=True also returns the peer's work log (which files it read, which commands it ran) in Result.log."""
        t0 = time.time()
        body = json.dumps({'model': self.model, 'stream': bool(stream), 'messages': [{'role': 'user', 'content': text}]}).encode()
        hdr = {'Content-Type': 'application/json', 'X-Lamellar-Chat-Id': chat}
        v, why, detail = self._call(lambda: self._req('/v1/chat/completions', body, hdr)[1])
        secs = round(time.time() - t0, 1)
        if v is None: return Result(False, '', secs, why, detail)
        log = []
        try:
            if stream: ans, log = split_stream(v)
            else: ans = json.loads(v)['choices'][0]['message']['content']
            if not isinstance(ans, str): raise TypeError('content is not text')
        except (ValueError, KeyError, IndexError, TypeError) as e:
            return Result(False, '', secs, 'bad', f'{type(e).__name__}: {e}')
        if not ans.strip(): return Result(False, '', secs, 'bad', 'empty answer')
        if ans.lstrip().startswith('\u274c'): return Result(False, ans, secs, 'failed', ans[:200], log=log)     # the peer entry's "could not complete"
        return Result(True, ans, secs, log=log)


def split_stream(raw):
    """Server-sent events of a lamellar entry -> (answer, work log lines). The entry streams the log inside
    <details>...</details> first, then the answer."""
    if raw.lstrip()[:1] == b'{':                      # an entry that answered without streaming
        return json.loads(raw)['choices'][0]['message']['content'], []
    text = []
    for line in raw.decode('utf-8', 'replace').splitlines():
        if not line.startswith('data: ') or line[6:].strip() == '[DONE]': continue
        d = json.loads(line[6:])
        text.append(((d.get('choices') or [{}])[0].get('delta') or {}).get('content') or '')
    t = ''.join(text)
    if t.startswith('<details>') and '</details>' in t:
        head, ans = t.split('</details>', 1)
        log = [l.strip() for l in head.split('\n') if l.strip() and not l.strip().startswith(('<details>', '<summary>'))]
        return ans.strip(), log
    return t.strip(), []
