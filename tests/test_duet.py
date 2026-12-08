import http.server, json, os, re, socket, sys, tempfile, threading, time, unittest
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, HERE)
sys.path.insert(0, os.environ.get('LAMELLAR_ROOT', os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))))
from duetcore import compare, config, log, peer as P
from duetcore.debate import Debate
from duetcore import checker as CK
from duetcore import ensemble as ENS


class FakePeer:
    """Fake lamellar web entry. behaviour: list of replies per call: str = answer, 'SLEEP' = hang, 'GARBAGE' = not json, 'E500' = server error."""
    def __init__(self, replies, key='k'):
        self.replies = list(replies); self.seen = []; self.uploads = []; me = self
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                b = json.dumps({'ok': True}).encode(); self.send_response(200); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)
            def do_POST(self):
                n = int(self.headers.get('Content-Length') or 0); data = self.rfile.read(n)
                if self.headers.get('X-Lamellar-Key') != key:
                    self.send_response(401); self.send_header('Content-Length', '0'); self.end_headers(); return
                if self.path == '/v1/lamellar/upload':
                    me.uploads.append((self.headers['X-Lamellar-Chat-Id'], self.headers['X-Filename'], data))
                    b = json.dumps({'file': 'uploads/' + self.headers['X-Filename']}).encode()
                    self.send_response(200); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b); return
                body = json.loads(data); me.seen.append((self.headers.get('X-Lamellar-Chat-Id'), body['messages'][-1]['content']))
                x = me.replies.pop(0) if me.replies else 'ANSWER: 0'
                if x == 'SLEEP': time.sleep(5); x = 'ANSWER: 1'
                if x == 'E500':
                    self.send_response(500); self.send_header('Content-Length', '0'); self.end_headers(); return
                log = []
                if isinstance(x, tuple): log, x = x                       # (work log lines, answer): streamed like a real entry
                if body.get('stream') and x != 'GARBAGE':
                    parts = (['<details>\n<summary>Work log</summary>\n\n'] + [l + '\n\n' for l in ['Received'] + log] + ['</details>\n\n', x])
                    b = ''.join('data: ' + json.dumps({'choices': [{'delta': {'content': c}}]}) + '\n\n' for c in parts).encode() + b'data: [DONE]\n\n'
                else:
                    b = b'<<not json>>' if x == 'GARBAGE' else json.dumps({'choices': [{'message': {'role': 'assistant', 'content': x}}]}).encode()
                self.send_response(200); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)
        self.srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H); self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f'http://127.0.0.1:{self.srv.server_port}'


def free_port():
    s = socket.socket(); s.bind(('127.0.0.1', 0)); p = s.getsockname()[1]; s.close(); return p


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.cfg = {'state_dir': self.tmp, 'armor_db': os.path.join(self.tmp, 'armor.db'), 'model': 'm'}

    def opts(self, url, **kw):
        return {**config.DEFAULTS, 'peer_url': url, 'key': 'k', 'timeout': 2, 'retries': 1, 'mode': ['debate'], **kw}


class TestConfigCompare(Base):
    def test_mode_from_env_and_key_file(self):
        d = os.path.join(self.tmp, 'duet'); os.makedirs(d)
        with open(d + '/duet.json', 'w') as f: json.dump({'peer_url': 'http://x'}, f)
        with open(d + '/peer_key', 'w') as f: f.write('secret\n')
        o = config.load(self.cfg, env={'LAMELLAR_DUET': 'debate,bogus'})
        self.assertEqual(o['mode'], ['debate']); self.assertEqual(o['key'], 'secret'); self.assertEqual(o['peer_url'], 'http://x')
        self.assertEqual(config.load(self.cfg, env={})['mode'], [])

    def test_numbers(self):
        v = compare.final_value
        self.assertEqual(str(v('blah 3\nANSWER: 142,350')), '142350'); self.assertIsNone(v('the answer is 5'))
        self.assertEqual(str(v('**ANSWER:** 12.5')), '12.5')
        self.assertTrue(compare.same_number(v('ANSWER: 142350'), v('ANSWER: 142350.00')))
        self.assertFalse(compare.same_number(v('ANSWER: 12.35'), v('ANSWER: 12.3456')))
        self.assertFalse(compare.same_number(v('ANSWER: 2701816'), v('ANSWER: 2701815.58')))      # 11-20 maths m10: host rounded too early
        self.assertTrue(compare.same_number(v('ANSWER: 0.1'), v('ANSWER: 0.10')))
        self.assertFalse(compare.same_number(v('ANSWER: 12.35'), v('ANSWER: 12.36')))
        self.assertFalse(compare.same_number(v('ANSWER: 231'), v('ANSWER: 232')))

    def test_text_judge(self):
        r = compare.compare(self.cfg, 't', 'yes it is', 'it is', chat=lambda c, m: 'SAME. both say yes')
        self.assertEqual((r['agree'], r['how']), (True, 'text'))
        self.assertFalse(compare.compare(self.cfg, 't', 'a', 'b', chat=lambda c, m: 'DIFFERENT: x')['agree'])
        self.assertIsNone(compare.compare(self.cfg, 't', 'a', 'b', chat=lambda c, m: 'maybe')['agree'])
        def boom(c, m): raise RuntimeError('down')
        self.assertIsNone(compare.compare(self.cfg, 't', 'a', 'b', chat=boom)['agree'])


    def test_per_mode_peer_model(self):
        o = {'peer_model': 'duet-peer', 'peer_model_label': 'Gemma', 'modes': {'subagent': {'peer_model': 'duet-peer-qwen', 'peer_model_label': 'Qwen'}}}
        self.assertEqual(config.for_mode(o, 'subagent')['peer_model'], 'duet-peer-qwen')
        self.assertEqual(config.for_mode(o, 'subagent')['peer_model_label'], 'Qwen')
        self.assertEqual(config.for_mode(o, 'debate')['peer_model'], 'duet-peer')
        self.assertEqual(P.Peer(config.for_mode(o, 'subagent')).model, 'duet-peer-qwen')
        self.assertEqual(o['peer_model'], 'duet-peer')                      # the base settings are not changed


class TestPeerFailures(Base):
    """The four fake-peer cases of task 3047: every one falls back to this machine alone, quickly, with a note."""
    def run_case(self, url, task='What is 2+2?'):
        d = Debate(self.cfg, self.opts(url), task, self.tmp); d.start(); t0 = time.time()
        out = d.on_answer('work\nANSWER: 4'); return d, out, time.time() - t0

    def test_normal_agree(self):
        fp = FakePeer(['ANSWER: 4.0']); d, out, _ = self.run_case(fp.url)
        self.assertIn('ANSWER: 4', out); self.assertIn('same answer', out); self.assertTrue(d.done)
        self.assertTrue(fp.seen[0][1].startswith(config.MARK))                  # the peer gets the depth mark
        self.assertEqual(log.rows(self.cfg)[0]['agreed'], 1)

    def test_timeout(self):
        fp = FakePeer(['SLEEP']); d, out, secs = self.run_case(fp.url)
        self.assertIn('timed out', out); self.assertLess(secs, 4.5); self.assertEqual(log.rows(self.cfg)[0]['peer_why'], 'timeout')

    def test_down(self):
        d, out, secs = self.run_case(f'http://127.0.0.1:{free_port()}')
        self.assertIn('could not be reached', out); self.assertLess(secs, 5); self.assertEqual(log.rows(self.cfg)[0]['peer_ok'], 0)

    def test_garbage_and_5xx(self):
        fp = FakePeer(['GARBAGE']); d, out, _ = self.run_case(fp.url); self.assertIn('malformed', out)
        fp = FakePeer(['E500', 'E500']); d, out, _ = self.run_case(fp.url); self.assertIn('malformed', out); self.assertEqual(len(fp.replies), 0)  # retried once
        fp = FakePeer(['❌ Could not complete this time.']); d, out, _ = self.run_case(fp.url); self.assertIn('could not do the job', out)

    def test_wrong_key(self):
        fp = FakePeer(['ANSWER: 4'], key='other'); d, out, _ = self.run_case(fp.url); self.assertIn('malformed', out)

    def test_chinese_footer(self):
        fp = FakePeer(['ANSWER: 4']); d, out, _ = self.run_case(fp.url, task='二加二係幾多？')
        self.assertIn(json.loads(open(os.path.join(HERE, 'words.json')).read())['zh']['agree'].split('：')[0], out)


class TestRounds(Base):
    def test_disagree_then_agree_after_one_round(self):
        fp = FakePeer(['ANSWER: 5', 'I was wrong\nANSWER: 4'])
        d = Debate(self.cfg, self.opts(fp.url), 'What is 2+2?', self.tmp); d.start()
        self.assertIsNone(d.on_answer('ANSWER: 4')); b = d.take_bounce()
        self.assertIn('ANSWER: 5', b); self.assertIsNone(d.take_bounce())
        out = d.on_answer('still\nANSWER: 4')
        self.assertIn('after 1 round', out); self.assertEqual(fp.seen[1][0], fp.seen[0][0])   # same peer conversation for the revision
        self.assertIn('ANSWER: 4', fp.seen[1][1]); r = log.rows(self.cfg)[0]
        self.assertEqual((r['rounds'], r['agreed'], r['host_first'], r['peer_first'], r['peer_final']), (1, 1, '4', '5', '4'))

    def test_always_disagree_stops_after_max_rounds(self):
        fp = FakePeer(['ANSWER: 5', 'ANSWER: 5', 'ANSWER: 5', 'ANSWER: 5'])
        d = Debate(self.cfg, self.opts(fp.url), 'What is 2+2?', self.tmp); d.start(); n = 0
        while True:
            out = d.on_answer('ANSWER: 4')
            if out is not None: break
            n += 1; self.assertIsNotNone(d.take_bounce()); self.assertLess(n, 5)
        self.assertEqual(n, 2); self.assertIn('no consensus', out); self.assertIn('Second machine: 5', out)
        self.assertEqual(len(fp.seen), 3)
        self.assertEqual(d.on_answer('ANSWER: 4 again'), d.with_footer('ANSWER: 4 again'))   # later calls (another pack bounced) keep the footer
        self.assertEqual(log.rows(self.cfg)[0]['agreed'], 0)

    def test_peer_dies_mid_debate(self):
        fp = FakePeer(['ANSWER: 5', 'SLEEP'])
        d = Debate(self.cfg, self.opts(fp.url), 'What is 2+2?', self.tmp); d.start()
        self.assertIsNone(d.on_answer('ANSWER: 4')); d.take_bounce()
        out = d.on_answer('ANSWER: 4'); self.assertIn('timed out', out)

    def test_uploads_go_to_peer(self):
        os.makedirs(self.tmp + '/uploads'); 
        with open(self.tmp + '/uploads/a.csv', 'w') as f: f.write('x,1\n')
        fp = FakePeer(['ANSWER: 1'])
        d = Debate(self.cfg, self.opts(fp.url), '[files: uploads/a.csv] sum it; also ../etc/passwd uploads/../../x', self.tmp); d.start(); d.on_answer('ANSWER: 1')
        self.assertEqual([(u[1], u[2]) for u in fp.uploads], [('a.csv', b'x,1\n')]); self.assertEqual(fp.uploads[0][0], fp.seen[0][0])


class TestInLoop(Base):
    """Through the real lamellar core loop: debate bounces the host once, and a peer job (MARK) never calls a peer."""
    def fake_model(self, script):
        sys.path.insert(0, os.path.join(os.environ.get('LAMELLAR_ROOT', os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))), 'tests'))
        from test_entry import FakeModel
        return FakeModel(script)

    def cfg_for(self, model, fp_url):
        os.makedirs(self.tmp + '/packs', exist_ok=True)
        if not os.path.exists(self.tmp + '/packs/duet'): os.symlink(HERE, self.tmp + '/packs/duet')
        from lamellar.core import config as C
        return C.load(None, model='m', endpoint=model.url, context=8192, packs=['duet'], packs_dir=[self.tmp + '/packs'], state_dir=self.tmp,
                      armor_db=self.tmp + '/armor.db', duet={'peer_url': fp_url, 'key': 'k', 'timeout': 3})

    def test_loop_debate_round(self):
        os.environ['LAMELLAR_DUET'] = 'debate'
        try:
            m = self.fake_model(['ANSWER: 5', 'rechecked\nANSWER: 4']); fp = FakePeer(['ANSWER: 4', 'ANSWER: 4'])
            from lamellar.core import loop
            d = loop.run(self.cfg_for(m, fp.url), 'What is 2+2?', self.tmp)
            self.assertTrue(d['ok']); self.assertIn('ANSWER: 4', d['answer']); self.assertIn('after 1 round', d['answer'])
            self.assertEqual(d['body'], 'rechecked\nANSWER: 4'); self.assertIn('after 1 round', d['footer'])
            self.assertIn('different final answer', m.seen[-1][-1]['content'])
        finally: os.environ.pop('LAMELLAR_DUET', None)

    def test_peer_job_does_not_forward(self):
        os.environ['LAMELLAR_DUET'] = 'debate'
        try:
            m = self.fake_model(['ANSWER: 4']); fp = FakePeer([])
            from lamellar.core import loop
            d = loop.run(self.cfg_for(m, fp.url), config.MARK + '\nWhat is 2+2?', self.tmp)
            self.assertEqual(d['answer'], 'ANSWER: 4'); self.assertEqual(fp.seen, [])
        finally: os.environ.pop('LAMELLAR_DUET', None)

    def test_mode_off_does_nothing(self):
        m = self.fake_model(['ANSWER: 4']); fp = FakePeer([])
        from lamellar.core import loop
        d = loop.run(self.cfg_for(m, fp.url), 'What is 2+2?', self.tmp)
        self.assertEqual(d['answer'], 'ANSWER: 4'); self.assertEqual(fp.seen, [])



class TestContext(Base):
    """debate background: the peer gets the conversation so far, files mentioned in it, and only what it has not seen yet."""
    def hist(self):
        return [{'role': 'user', 'content': 'Q1: a train goes 60 km in 1.5 h, speed?'},
                {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 't', 'function': {'name': 'bash', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': 't', 'content': 'SECRET TOOL OUTPUT'},
                {'role': 'assistant', 'content': 'ANSWER: 40 ' + 'x' * 2000},
                {'role': 'user', 'content': 'Q2 uses the file data/prices.csv'},
                {'role': 'assistant', 'content': 'ANSWER: 7'}]

    def test_peer_gets_history_trimmed_and_files(self):
        os.makedirs(self.tmp + '/data'); open(self.tmp + '/data/prices.csv', 'w').write('a,1\n')
        fp = FakePeer(['ANSWER: 80']); h = self.hist()
        d = Debate(self.cfg, self.opts(fp.url), 'Now the same for 120 km? also ../x.txt /etc/passwd.txt', self.tmp, session='bot-1', messages=h)
        d.start(); d.on_answer('ANSWER: 80'); sent = fp.seen[0][1]
        self.assertTrue(sent.startswith(config.MARK))
        self.assertIn('Q1: a train goes 60 km', sent); self.assertIn('Q2 uses the file', sent)
        self.assertIn('may be wrong', sent); self.assertIn('[...trimmed]', sent); self.assertNotIn('x' * 900, sent)
        self.assertNotIn('SECRET TOOL OUTPUT', sent)
        self.assertLess(sent.index('Q1'), sent.index('Q2')); self.assertTrue(sent.rstrip().endswith('/etc/passwd.txt'))
        self.assertIn('`data/prices.csv` = your `uploads/prices.csv`', sent)
        self.assertEqual([(u[1], u[2]) for u in fp.uploads], [('prices.csv', b'a,1\n')])
        self.assertEqual(fp.uploads[0][0], fp.seen[0][0])

    def test_same_peer_chat_and_only_new_turns(self):
        os.makedirs(self.tmp + '/data'); open(self.tmp + '/data/prices.csv', 'w').write('a,1\n')
        fp = FakePeer(['ANSWER: 80', 'ANSWER: 9']); h = self.hist()
        d = Debate(self.cfg, self.opts(fp.url), 'Q3: 120 km?', self.tmp, session='bot-1', messages=h); d.start(); d.on_answer('ANSWER: 80')
        h2 = h + [{'role': 'user', 'content': 'Q3: 120 km?'}, {'role': 'assistant', 'content': 'ANSWER: 80'}]
        d2 = Debate(self.cfg, self.opts(fp.url), 'Q4: and data/prices.csv doubled?', self.tmp, session='bot-1', messages=h2); d2.start(); d2.on_answer('ANSWER: 9')
        self.assertEqual(fp.seen[0][0], fp.seen[1][0]); second = fp.seen[1][1]
        self.assertNotIn('Q1:', second); self.assertNotIn('## User\nQ3: 120 km?', second)    # the peer had Q3 as its own task
        self.assertIn('The other AI answered', second); self.assertIn('ANSWER: 80', second)
        self.assertEqual(len(fp.uploads), 1)                       # unchanged file is not sent again

    def test_failed_send_is_sent_again(self):
        fp = FakePeer(['E500', 'E500', 'ANSWER: 1']); h = self.hist()
        d = Debate(self.cfg, self.opts(fp.url), 'Q3?', self.tmp, session='bot-1', messages=h); d.start(); d.on_answer('ANSWER: 1')
        d2 = Debate(self.cfg, self.opts(fp.url), 'Q3?', self.tmp, session='bot-1', messages=h); d2.start(); d2.on_answer('ANSWER: 1')
        self.assertIn('Q1:', fp.seen[-1][1])

    def test_reset_conversation_starts_new_peer_chat(self):
        fp = FakePeer(['ANSWER: 1', 'ANSWER: 1']); h = self.hist()
        d = Debate(self.cfg, self.opts(fp.url), 'Q3?', self.tmp, session='bot-1', messages=h); d.start(); d.on_answer('ANSWER: 1')
        d2 = Debate(self.cfg, self.opts(fp.url), 'fresh question', self.tmp, session='bot-1', messages=[]); d2.start(); d2.on_answer('ANSWER: 1')
        self.assertNotEqual(fp.seen[0][0], fp.seen[1][0]); self.assertTrue(fp.seen[1][0].endswith('-1'))


    def test_internal_messages_and_extras_left_out(self):
        from duetcore import context
        m = [{'role': 'user', 'content': '[The image(s) uploads/p.jpg are attached to this message and you can see them directly.]\n\nfix the font\n\n[kal] Material from the library LIBRARYTEXT'},
             {'role': 'assistant', 'content': 'first try'},
             {'role': 'user', 'content': '[Armor check failed] fix it'},
             {'role': 'assistant', 'content': 'second try'},
             {'role': 'user', 'content': '[lamellar] Earlier steps of this task were compacted. <tool_call>'},
             {'role': 'assistant', 'content': 'delivered answer'}]
        self.assertEqual(context.turns(m), [('user', 'fix the font'), ('assistant', 'delivered answer')])

    def test_budget_keeps_newest(self):
        from duetcore import context
        ts = [('user', 'old ' + 'a' * 500), ('user', 'mid ' + 'b' * 500), ('user', 'new ' + 'c' * 500)]
        txt, left = context.history_block(ts, 1100, 800)
        self.assertIn('new ', txt); self.assertIn('mid ', txt); self.assertNotIn('old ', txt); self.assertEqual(left, 1)
        txt, left = context.history_block([('user', 'z' * 5000)], 1000, 800); self.assertEqual((len(txt), left), (1000, 0))

    def test_no_session_keeps_old_behaviour(self):
        fp = FakePeer(['ANSWER: 1'])
        d = Debate(self.cfg, self.opts(fp.url), 'What is 2+2?', self.tmp); d.start(); d.on_answer('ANSWER: 1')
        self.assertEqual(fp.seen[0][1], config.MARK + '\nWhat is 2+2?')

    def test_disagree_logs_no_winner(self):
        fp = FakePeer(['ANSWER: 5'] * 3)
        d = Debate(self.cfg, self.opts(fp.url), 'What is 2+2?', self.tmp); d.max_rounds = 0; d.start()
        out = d.on_answer('ANSWER: 4'); self.assertIn('no consensus', out)
        self.assertEqual(log.rows(self.cfg)[0]['final_from'], 'none')

    def test_loop_sends_history(self):
        os.environ['LAMELLAR_DUET'] = 'debate'
        try:
            sys.path.insert(0, os.path.join(os.environ.get('LAMELLAR_ROOT', os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))), 'tests'))
            from test_entry import FakeModel
            m = FakeModel(['ANSWER: 4', 'ANSWER: 8']); fp = FakePeer(['ANSWER: 4', 'ANSWER: 8'])
            cfg = TestInLoop.cfg_for(self, m, fp.url)
            from lamellar.core import loop
            loop.run(cfg, 'What is 2+2?', self.tmp, 'bot-9'); loop.run(cfg, 'And double it?', self.tmp, 'bot-9')
            self.assertNotIn('What is 2+2?', fp.seen[1][1]); self.assertIn('ANSWER: 4', fp.seen[1][1])   # its own task is not sent again
            self.assertEqual(fp.seen[0][0], fp.seen[1][0])
        finally: os.environ.pop('LAMELLAR_DUET', None)

class TestDelegate(Base):
    def test_paths_outside_are_refused(self):
        from duetcore import delegate as D
        os.makedirs(self.tmp + '/src'); open(self.tmp + '/src/a.py', 'w').close()
        self.assertIsNotNone(D.safe_rel(self.tmp, 'src/a.py'))
        for bad in ('../x', '/etc/passwd', 'src/../../x', '', None, 'a\x00b'): self.assertIsNone(D.safe_rel(self.tmp, bad), bad)
        j = D.Jobs(self.cfg, self.opts('http://127.0.0.1:1'))
        ok, msg = j.start(self.tmp, 'do it', ['../etc/passwd'], minutes=2); self.assertFalse(ok); self.assertIn('Not sent', msg); self.assertEqual(j.jobs, {})
        self.assertEqual(D.clean_name('../../etc/pa ss'), 'etc/pa_ss')

    def test_roundtrip_files_and_unverified(self):
        from duetcore import delegate as D
        with open(self.tmp + '/spec.md', 'w') as f: f.write('spec')
        fp = FakePeer(['Done.\n===FILE: ../../evil.py===\nx=1\n===END===\n===FILE: lib/m.py===\ndef f():\n    return 2\n===END==='])
        j = D.Jobs(self.cfg, self.opts(fp.url)); ok, msg = j.start(self.tmp, 'write lib/m.py', ['spec.md'], minutes=2); self.assertTrue(ok)
        jid = re.search(r'job (\w+)', msg).group(1); j.note_own('bash'); j.jobs[jid]['thread'].join(10); ok, out = j.wait(self.tmp, jid)
        self.assertTrue(ok); self.assertIn('UNVERIFIED', out); self.assertNotIn('===FILE', out)
        self.assertEqual(open(self.tmp + f'/delegated/{jid}/lib/m.py').read(), 'def f():\n    return 2\n')
        self.assertTrue(os.path.isfile(self.tmp + f'/delegated/{jid}/evil.py')); self.assertFalse(os.path.exists(os.path.dirname(self.tmp) + '/evil.py'))
        self.assertEqual(fp.uploads[0][1], 'spec.md'); self.assertIn('spec.md (was spec.md)', fp.seen[0][1]); self.assertTrue(fp.seen[0][1].startswith(config.MARK))
        self.assertEqual(log.rows(self.cfg)[0]['mode'], 'subagent')

    def make_tar(self, files, tamper=None):
        import hashlib, io, tarfile
        man = {'files': [{'path': k, 'size': len(v), 'sha256': hashlib.sha256(v).hexdigest()} for k, v in files.items()],
               'skipped': [{'path': 'huge.bin', 'size': 99, 'why': 'over size limit'}], 'deleted': []}
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as tf:
            for name, data in [('.lamellar-manifest.json', json.dumps(man).encode())] + [(k, (tamper or {}).get(k, v)) for k, v in files.items()]:
                ti = tarfile.TarInfo(name); ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
        return buf.getvalue()

    def test_unpack_checks_sha_and_reports(self):
        from duetcore import delegate as D
        blob = self.make_tar({'lib/m.py': b'x=1\n', 'data.xlsx': b'\x00\x01bin', 'bad.py': b'ok'}, tamper={'bad.py': b'evil'})
        written, problems, man = D.unpack(self.tmp, 'j1', blob, 10 ** 6)
        self.assertEqual(sorted(written), ['delegated/j1/data.xlsx', 'delegated/j1/lib/m.py'])
        self.assertEqual(open(self.tmp + '/delegated/j1/data.xlsx', 'rb').read(), b'\x00\x01bin')
        self.assertTrue(any('bad.py: checksum mismatch' in p for p in problems)); self.assertTrue(any('huge.bin' in p for p in problems))
        self.assertFalse(os.path.exists(self.tmp + '/delegated/j1/bad.py'))
        self.assertRaises(ValueError, D.unpack, self.tmp, 'j2', b'not a tar', 10 ** 6)

    def test_collected_files_win_over_pasted(self):
        from duetcore import delegate as D
        blob = self.make_tar({'lib/m.py': b'real\n'})
        class TarPeer(P.Peer):
            def files(self, chat, wait=240): self.asked = chat; return blob, ''
        fp = FakePeer(['Done.\n===FILE: lib/m.py===\npasted\n===END==='])
        pr = TarPeer(self.opts(fp.url)); j = D.Jobs(self.cfg, self.opts(fp.url), peer=pr)
        ok, msg = j.start(self.tmp, 'write lib/m.py', minutes=2); jid = re.search(r'job (\w+)', msg).group(1); j.note_own('bash'); j.jobs[jid]['thread'].join(10); ok, out = j.wait(self.tmp, jid)
        self.assertTrue(ok); self.assertEqual(open(self.tmp + f'/delegated/{jid}/lib/m.py').read(), 'real\n')
        self.assertIn('sha256 checked', out); self.assertIn('ignored', out); self.assertEqual(pr.asked, 'duet-sub-' + jid)
        self.assertIn('do NOT paste', fp.seen[0][1])

    def test_peer_down_says_do_it_yourself(self):
        from duetcore import delegate as D
        j = D.Jobs(self.cfg, self.opts(f'http://127.0.0.1:{free_port()}')); ok, msg = j.start(self.tmp, 'x', minutes=2)
        jid = re.search(r'job (\w+)', msg).group(1); j.note_own('bash'); j.jobs[jid]['thread'].join(10); ok, out = j.wait(self.tmp, jid); self.assertFalse(ok); self.assertIn('Do this part yourself', out)
        self.assertFalse(j.wait(self.tmp, 'nope')[0])

    def test_one_piece_at_a_time_and_no_idle_wait(self):
        from duetcore import delegate as D
        fp = FakePeer(['SLEEP', 'ANSWER: 2'])
        j = D.Jobs(self.cfg, self.opts(fp.url, timeout=10, delivery='paste'))
        ok, msg = j.start(self.tmp, 'piece one', minutes=2); self.assertTrue(ok); jid = re.search(r'job (\w+)', msg).group(1)
        ok, out = j.start(self.tmp, 'piece two', minutes=2); self.assertFalse(ok); self.assertIn('still running', out)
        ok, out = j.wait(self.tmp, jid); self.assertFalse(ok); self.assertIn('Do not wait idle', out)
        self.assertIn('running', j.status()); self.assertEqual(j.notice(), '')
        j.note_own('bash')
        j.jobs[jid]['thread'].join(10)
        n = j.notice(); self.assertIn(f'Job {jid} has finished', n); self.assertEqual(j.notice(), '')   # announced once
        ok, out = j.start(self.tmp, 'piece two', minutes=2); self.assertFalse(ok); self.assertIn('not collected', out)
        ok, out = j.wait(self.tmp, jid); self.assertTrue(ok); self.assertIn('collected', j.status())
        ok, msg = j.start(self.tmp, 'piece two', minutes=2); self.assertTrue(ok)

    def test_piece_size_limits(self):
        from duetcore import delegate as D
        for i in range(3): open(os.path.join(self.tmp, f'p{i}.jpg'), 'w').write('x')
        j = D.Jobs(self.cfg, self.opts('http://127.0.0.1:1', max_files=2, max_task_chars=50))
        ok, out = j.start(self.tmp, 'read', ['p0.jpg', 'p1.jpg', 'p2.jpg'], minutes=2); self.assertFalse(ok); self.assertIn('Split it', out)
        ok, out = j.start(self.tmp, 'x' * 51, minutes=2); self.assertFalse(ok); self.assertIn('Split it', out)

    def test_idle_reminder_once(self):
        from duetcore import delegate as D
        fp = FakePeer(['ANSWER: 1']); j = D.Jobs(self.cfg, self.opts(fp.url, delivery='paste', idle_nudge=2))
        ok, msg = j.start(self.tmp, 'p', minutes=2); jid = re.search(r'job (\w+)', msg).group(1); j.note_own('bash')
        j.jobs[jid]['thread'].join(5); j.wait(self.tmp, jid); j.notice()
        for _ in range(3): j.note_own('bash')
        self.assertIn('idle', j.notice()); self.assertEqual(j.notice(), '')

    def test_minutes_estimate_required_and_capped(self):
        from duetcore import delegate as D
        j = D.Jobs(self.cfg, self.opts('http://127.0.0.1:1', max_piece_minutes=5))
        ok, out = j.start(self.tmp, 'x'); self.assertFalse(ok); self.assertIn('give minutes', out)
        ok, out = j.start(self.tmp, 'x', minutes='soon'); self.assertFalse(ok); self.assertIn('give minutes', out)
        ok, out = j.start(self.tmp, 'scan everything', minutes=10); self.assertFalse(ok); self.assertIn('too big', out); self.assertIn('Split', out)
        self.assertEqual(j.jobs, {})

    def test_paths_on_this_machine_are_refused(self):
        from duetcore import delegate as D
        home = self.tmp + '/home/u/kb'; os.makedirs(home + '/sub')
        for i in range(5): open(f'{home}/sub/n{i}.md', 'w').close()
        os.makedirs(self.tmp + '/work/data'); open(self.tmp + '/work/data/a.csv', 'w').close(); open(self.tmp + '/work/data/b.csv', 'w').close()
        w = self.tmp + '/work'
        real = D.LOCAL_ROOTS; D.LOCAL_ROOTS = (self.tmp + '/home/',)
        try:
            refs = D.local_refs(w, f'Scan {home}/ for all .md files, and /usr/share/fonts too.', [])
            self.assertEqual(refs, [(home + '/', 'dir', '5')])                         # system dirs are not counted
            self.assertEqual(D.local_refs(w, 'sum data/a.csv', ['data/a.csv']), [])    # sent files are fine
            self.assertEqual(D.local_refs(w, 'sum data/b.csv', ['data/a.csv']), [('data/b.csv', 'file', '1')])
            self.assertEqual(D.local_refs(w, 'write lib/new.py', []), [])              # not existing here: a new file
            j = D.Jobs(self.cfg, self.opts('http://127.0.0.1:1'))
            ok, out = j.start(w, f'Scan {home} and summarise', minutes=2); self.assertFalse(ok)
            self.assertIn('cannot see', out); self.assertIn('5 files', out); self.assertEqual(j.jobs, {})
        finally: D.LOCAL_ROOTS = real

    def test_wait_refused_while_host_keeps_working(self):
        from duetcore import delegate as D
        fp = FakePeer(['SLEEP']); j = D.Jobs(self.cfg, self.opts(fp.url, timeout=10, delivery='paste', max_wait_refusals=3))
        ok, msg = j.start(self.tmp, 'piece', minutes=2); jid = re.search(r'job (\w+)', msg).group(1)
        ok, out = j.wait(self.tmp, jid); self.assertFalse(ok); self.assertIn('none of your own work', out)
        j.note_own('bash'); j.note_own('bash')
        ok, out = j.wait(self.tmp, jid); self.assertFalse(ok); self.assertIn('2 step(s) of your own', out); self.assertIn('you estimated 2 min', out)
        j.note_own('bash')
        ok, out = j.wait(self.tmp, jid); self.assertFalse(ok); self.assertEqual(j.jobs[jid]['refusals'], 3)
        j.note_own('bash')
        t0 = time.time(); ok, out = j.wait(self.tmp, jid); self.assertTrue(ok)    # limit reached: waits
        self.assertGreater(time.time() - t0, 0.5)

    def test_wait_twice_in_a_row_means_nothing_else(self):
        from duetcore import delegate as D
        fp = FakePeer(['SLEEP']); j = D.Jobs(self.cfg, self.opts(fp.url, timeout=10, delivery='paste'))
        ok, msg = j.start(self.tmp, 'piece', minutes=2); jid = re.search(r'job (\w+)', msg).group(1)
        j.note_own('bash')
        ok, out = j.wait(self.tmp, jid); self.assertFalse(ok)
        ok, out = j.wait(self.tmp, jid); self.assertTrue(ok)                      # asked again with no own work: waits

    def test_unchecked_detection(self):
        from duetcore import delegate as D
        call = lambda n: {'role': 'assistant', 'tool_calls': [{'function': {'name': n}}]}
        self.assertTrue(D.unchecked([call('delegate'), call('delegate_wait')]))
        self.assertFalse(D.unchecked([call('delegate'), call('delegate_wait'), call('bash')]))
        self.assertTrue(D.unchecked([call('delegate_wait'), call('bash'), call('delegate_wait')]))
        self.assertFalse(D.unchecked([call('bash')]))

    def test_loop_subagent_must_check_before_delivery(self):
        os.environ['LAMELLAR_DUET'] = 'subagent'
        try:
            m = TestInLoop.fake_model(self, [('delegate', {'task': 'compute it', 'minutes': 2}), ('bash', {'command': 'echo own piece'}), ('delegate_wait', {'id': 'X0000000'}), 'final', ('bash', {'command': 'echo checked'}), 'final checked'])
            fp = FakePeer(['ANSWER: 4'])
            # the model cannot know the random id: patch uuid so the job id is predictable
            import uuid as U; real = U.uuid4; U.uuid4 = lambda: type('u', (), {'hex': 'X' + '0' * 31})()
            try:
                from lamellar.core import loop
                d = loop.run(TestInLoop.cfg_for(self, m, fp.url), 'Do the job', self.tmp)
            finally: U.uuid4 = real
            self.assertTrue(d['ok']); self.assertIn('final checked', d['answer']); self.assertIn('sub-task(s) were done by the second machine', d['answer'])
            self.assertIn('did not check it', m.seen[4][-1]['content']); self.assertIn('Second machine available', m.seen[0][1]['content'])
        finally: os.environ.pop('LAMELLAR_DUET', None)




class TestChecker(Base):
    """maker-checker: the peer reviews the maker's answer and changed files; must-fix problems bounce the maker."""
    PASS = 'VERDICT: PASS\nPROBLEMS:\nnone\nSUGGESTIONS:\n1. add a docstring'
    FIX = 'VERDICT: FIX\nPROBLEMS:\n1. [must-fix] calc.py - add() subtracts - use +\n2. [minor] naming\nSUGGESTIONS:\nnone'

    def test_parse(self):
        v = CK.parse(self.FIX); self.assertEqual((v['verdict'], v['must_fix'], v['suggestions']), ('fix', 1, ''))
        v = CK.parse(self.PASS); self.assertEqual((v['verdict'], v['problems']), ('pass', '')); self.assertIn('docstring', v['suggestions'])
        self.assertEqual(CK.parse('**Verdict:** pass')['verdict'], 'pass')
        self.assertIsNone(CK.parse('looks fine to me')['verdict'])
        self.assertEqual(CK.parse('PROBLEMS:\n1. [must-fix] x\nSUGGESTIONS:\nnone')['verdict'], 'fix')   # no verdict line: from must-fix

    def test_pass_sends_changed_files_and_shows_suggestions(self):
        fp = FakePeer([self.PASS]); open(self.tmp + '/old.txt', 'w').write('old')
        c = CK.Checker(self.cfg, self.opts(fp.url, mode=['checker']), 'Write add() in calc.py', self.tmp)
        os.makedirs(self.tmp + '/lib'); open(self.tmp + '/lib/calc.py', 'w').write('def add(a, b): return a + b\n')
        out = c.on_answer('Done: lib/calc.py')
        self.assertIn('found nothing that must be fixed', out); self.assertIn('add a docstring', out); self.assertIsNone(c.bounce)
        self.assertEqual([u[1] for u in fp.uploads], ['calc.py'])                       # only the new file, not old.txt
        self.assertTrue(fp.seen[0][1].startswith(config.MARK)); self.assertIn("`uploads/calc.py` (the maker's `lib/calc.py`)", fp.seen[0][1])
        self.assertIn('Done: lib/calc.py', fp.seen[0][1]); self.assertIn('VERDICT', fp.seen[0][1])
        r = log.rows(self.cfg)[0]; self.assertEqual((r['mode'], r['agreed'], r['peer_final']), ('checker', 1, 'pass'))

    def test_fix_round_then_pass(self):
        fp = FakePeer([self.FIX, (['\U0001f4c4 Reading uploads/calc.py'], self.PASS)])
        c = CK.Checker(self.cfg, self.opts(fp.url, mode=['checker']), 'Write add()', self.tmp)
        open(self.tmp + '/calc.py', 'w').write('def add(a, b): return a - b\n')
        self.assertIsNone(c.on_answer('v1')); b = c.take_bounce()
        self.assertIn('[must-fix] calc.py', b); self.assertIn('verify it yourself', b)
        time.sleep(0.01); open(self.tmp + '/calc.py', 'w').write('def add(a, b):  return a + b\n')
        out = c.on_answer('v2'); self.assertIn('after 1 round', out); self.assertIn('first found 1', out)
        self.assertIn('The maker revised', fp.seen[1][1]); self.assertEqual(len(fp.uploads), 2)   # changed file sent again
        self.assertEqual(fp.seen[0][0], fp.seen[1][0])

    def test_still_failing_lists_open_problems(self):
        fp = FakePeer([self.FIX] * 3)
        c = CK.Checker(self.cfg, self.opts(fp.url, mode=['checker'], max_rounds=1), 'Write add()', self.tmp)
        self.assertIsNone(c.on_answer('v1')); c.take_bounce()
        out = c.on_answer('v2'); self.assertIn('check not passed', out); self.assertIn('add() subtracts', out)
        self.assertEqual(log.rows(self.cfg)[0]['agreed'], 0)

    def test_peer_down_and_bad_format(self):
        c = CK.Checker(self.cfg, self.opts('http://127.0.0.1:%d' % free_port(), mode=['checker'], retries=0), 'Write add()', self.tmp)
        self.assertIn('unchecked', c.on_answer('v1'))
        fp = FakePeer(['it is fine i guess', 'still fine'])
        c = CK.Checker(self.cfg, self.opts(fp.url, mode=['checker']), 'Write add()', self.tmp)
        out = c.on_answer('v1'); self.assertIn('pass/fail is unknown', out); self.assertIn('fine i guess', out)
        self.assertIn('did not follow the format', fp.seen[1][1])
        fp = FakePeer(['cannot find the file', self.PASS])                     # the reminder fixes it
        c = CK.Checker(self.cfg, self.opts(fp.url, mode=['checker']), 'Write add()', self.tmp)
        self.assertIn('found nothing that must be fixed', c.on_answer('v1'))

    def test_loop_checker_bounces_maker(self):
        os.environ['LAMELLAR_DUET'] = 'checker'
        try:
            m = TestInLoop.fake_model(self, ['ANSWER: 5', 'fixed\nANSWER: 4']); fp = FakePeer([self.FIX, self.PASS])
            from lamellar.core import loop
            d = loop.run(TestInLoop.cfg_for(self, m, fp.url), 'What is 2+2?', self.tmp)
            self.assertTrue(d['ok']); self.assertIn('ANSWER: 4', d['answer']); self.assertIn('check passed', d['answer'])
            self.assertEqual(d['body'], 'fixed\nANSWER: 4'); self.assertIn('check passed', d['footer'])
            self.assertIn('A checker (a different model', m.seen[-1][-1]['content'])
            self.assertIn('ANSWER: 5', fp.seen[0][1]); self.assertIn('ANSWER: 4', fp.seen[1][1])
        finally: os.environ.pop('LAMELLAR_DUET', None)

    def test_checker_bounce_left_out_of_history(self):
        msgs = [{'role': 'user', 'content': 'Q1'}, {'role': 'assistant', 'content': 'bad'},
                {'role': 'user', 'content': CK.BOUNCE.format(review='x')}, {'role': 'assistant', 'content': 'good'}]
        from duetcore import context as X
        self.assertEqual(X.turns(msgs), [('user', 'Q1'), ('assistant', 'good')])

class TestCheckerSession(Base):
    def test_loop_with_session_sends_history_in_own_chat(self):
        os.environ['LAMELLAR_DUET'] = 'checker'
        try:
            m = TestInLoop.fake_model(self, ['ANSWER: 4', 'ANSWER: 8']); fp = FakePeer([TestChecker.PASS, TestChecker.PASS])
            cfg = TestInLoop.cfg_for(self, m, fp.url)
            from lamellar.core import loop
            loop.run(cfg, 'What is 2+2?', self.tmp, 'bot-9'); loop.run(cfg, 'And double it?', self.tmp, 'bot-9')
            self.assertEqual(fp.seen[0][0], fp.seen[1][0]); self.assertIn('the checker of the other AI', fp.seen[1][1])
            self.assertIn('ANSWER: 4', fp.seen[1][1]); self.assertIn('And double it?', fp.seen[1][1])
            from duetcore import context as X
            self.assertNotEqual(fp.seen[0][0], X.chat_id('bot-9', 0))                 # not the debate peer conversation
        finally: os.environ.pop('LAMELLAR_DUET', None)


class TestCheckerDepth(Base):
    """The checker gets the maker's source files, must open them, quotes evidence; the maker can rebut."""
    def test_sources_outside_cwd_are_sent(self):
        src = tempfile.mkdtemp(); open(src + '/bank.csv', 'w').write('date,amount\n1,39424.73\n')
        fp = FakePeer([(['\U0001f6e0 Running: python3 read uploads/bank.csv'], 'VERDICT: PASS\nPROBLEMS:\nnone\nSUGGESTIONS:\nnone')])
        c = CK.Checker(self.cfg, self.opts(fp.url, mode=['checker']), 'Make a balance sheet from ' + src + '/', self.tmp)
        c.note_tool('bash', {'command': f"python3 -c \"import pandas; pandas.read_csv('{src}/bank.csv')\""})
        c.note_tool('bash', {'command': 'ls /usr/bin/python3'})
        out = c.on_answer('done')
        self.assertEqual([u[1] for u in fp.uploads], ['bank.csv']); self.assertIn('# Source files', fp.seen[0][1])
        self.assertIn(f'the maker read `{src}/bank.csv`', fp.seen[0][1]); self.assertNotIn('without opening', out)

    def test_pass_without_opening_is_sent_back_once(self):
        fp = FakePeer([(['\U0001f4c4 Reading uploads/out.xlsx'], TestChecker.PASS),
                       (['\U0001f4c4 Reading uploads/build.py'], 'VERDICT: FIX\nPROBLEMS:\n1. [must-fix] build.py - plug figure - evidence: "x = 1"\nSUGGESTIONS:\nnone')])
        c = CK.Checker(self.cfg, self.opts(fp.url, mode=['checker']), 'Build it', self.tmp)
        open(self.tmp + '/build.py', 'w').write('x = 1\n')
        self.assertIsNone(c.on_answer('v1')); self.assertIn('did not open: build.py', fp.seen[1][1])
        self.assertIn('plug figure', c.take_bounce())

    def test_cut_log_line_still_counts(self):
        fp = FakePeer([(["\U0001f6e0 Running: sed -i 's|SRC = /x/build_long_name.p"], TestChecker.PASS)])
        c = CK.Checker(self.cfg, self.opts(fp.url, mode=['checker']), 'Build it', self.tmp)
        open(self.tmp + '/build_long_name.py', 'w').write('x = 1\n')
        self.assertNotIn('without opening', c.on_answer('v1')); self.assertEqual(len(fp.seen), 1)

    def test_still_shallow_is_flagged(self):
        fp = FakePeer([TestChecker.PASS, TestChecker.PASS])
        c = CK.Checker(self.cfg, self.opts(fp.url, mode=['checker']), 'Build it', self.tmp)
        open(self.tmp + '/build.py', 'w').write('x = 1\n')
        out = c.on_answer('v1'); self.assertIn('without opening: build.py', out)
        self.assertIn('shallow=build.py', log.rows(self.cfg)[0]['note'])

    def test_evidence_labels(self):
        w = json.load(open(os.path.join(HERE, 'words.json')))['en']
        sec = '1. total is 900,416 - evidence: "Total 900416"\n2. maker says it moved the files - evidence: "moved all files"\n3. add a note'
        out = CK.label(sec, CK.norm('Total: 900,416 at year end'), w).split('\n')
        self.assertNotIn('\u26a0', out[0]); self.assertIn('not in the answer', out[1]); self.assertIn('no evidence', out[2])

    def test_maker_rebuttal_in_footer(self):
        fp = FakePeer([TestChecker.FIX, TestChecker.PASS])
        c = CK.Checker(self.cfg, self.opts(fp.url, mode=['checker']), 'Write add()', self.tmp)
        self.assertIsNone(c.on_answer('v1')); self.assertIn('NOT REAL <number>', c.take_bounce())
        out = c.on_answer('v2\nNOT REAL 1: add() already uses +, see calc.py line 1')
        self.assertIn('the maker says these checker points are wrong'.lower(), out.lower()); self.assertIn('1. add() already uses +', out)

    def test_no_source_in_trace_forces_fix(self):
        v = CK.parse('TRACE:\n- Cash 83,737.16 = closing balance row 107\n- Receivables 900,416.67 = NO SOURCE (average monthly deposit)\n'
                     'VERDICT: PASS\nPROBLEMS:\nnone\nSUGGESTIONS:\nnone')
        self.assertEqual((v['verdict'], v['must_fix']), ('fix', 1)); self.assertIn('[must-fix] figure not computed', v['problems'])
        self.assertIn('Receivables 900,416.67', v['problems'])
        fp = FakePeer([(['\U0001f4c4 Reading uploads/x'], 'TRACE:\n- AR = NO SOURCE\nVERDICT: PASS\nPROBLEMS:\nnone\nSUGGESTIONS:\nnone')])
        c = CK.Checker(self.cfg, self.opts(fp.url, mode=['checker']), 'Build it', self.tmp)
        self.assertIsNone(c.on_answer('v1')); self.assertIn('figures with no source', c.take_bounce())
        self.assertIn('TRACE', fp.seen[0][1])
        # When there are no source files and no changed files, a PASS verdict is not overridden by TRACE: NO SOURCE
        fp2 = FakePeer(['TRACE:\n- [Your Name] = NO SOURCE\nVERDICT: PASS\nPROBLEMS:\nnone\nSUGGESTIONS:\nnone'])
        c2 = CK.Checker(self.cfg, self.opts(fp2.url, mode=['checker']), 'Write a letter', self.tmp)
        out2 = c2.on_answer('Dear Boss, [Your Name]')
        self.assertIsNotNone(out2); self.assertIsNone(c2.take_bounce()); self.assertIn('found nothing that must be fixed', out2)

    def test_split_stream(self):
        raw = ''.join('data: ' + json.dumps({'choices': [{'delta': {'content': c}}]}) + '\n\n'
                      for c in ['<details>\n<summary>Work log</summary>\n\n', 'a\n\n', '\U0001f4c4 Reading x\n\n', '</details>\n\n', 'ANSWER']).encode()
        self.assertEqual(P.split_stream(raw), ('ANSWER', ['a', '\U0001f4c4 Reading x']))
        self.assertEqual(P.split_stream(json.dumps({'choices': [{'message': {'content': 'plain'}}]}).encode()), ('plain', []))


class TestEnsemble(Base):
    def test_choice_extract(self):
        fc = compare.final_choice
        self.assertEqual(fc('Reasoning...\nANSWER: C', 'A) x\nB) y\nC) z'), 'C')
        self.assertEqual(fc('**Final Answer:** (B)', 'A. 1\nB. 2'), 'B')
        self.assertIsNone(fc('ANSWER: 42', 'A) 1\nB) 2'))
        self.assertIsNone(fc('ANSWER: Apple pie', 'Write a recipe'))

    def test_number_agree_no_judge(self):
        fp = FakePeer(['Steps...\nANSWER: 42'])
        called = []
        e = ENS.Ensemble(self.cfg, self.opts(fp.url, mode=['ensemble']), 'What is 6*7?', self.tmp,
                         judge_chat=lambda c, m: called.append(1) or 'VERDICT: 1')
        e.start()
        out = e.on_answer('6*7=42\nANSWER: 42')
        self.assertIn('ANSWER: 42', out); self.assertIn('agreed [number]', out); self.assertEqual(called, [])
        self.assertIsNone(e.take_bounce())

    def test_number_disagree_think_judge_picks_peer(self):
        fp = FakePeer(['Peer calc\nANSWER: 366'])
        seen_think = []
        def judge(c, m):
            seen_think.append(c.get('think'))
            # Identify which candidate contains 366 regardless of anonymization order
            txt = m[-1]['content']
            c1_part = txt.split('=== Candidate 2 ===')[0]
            return 'Checked.\nVERDICT: 1' if '366' in c1_part else 'Checked.\nVERDICT: 2'
        e = ENS.Ensemble(self.cfg, self.opts(fp.url, mode=['ensemble']), 'Add 60+180+126', self.tmp, judge_chat=judge)
        e.start()
        out = e.on_answer('Host calc\nANSWER: 266')
        self.assertIn('ANSWER: 366', out); self.assertNotIn('266', out); self.assertEqual(seen_think, [True])

    def test_choice_agree_and_disagree_override(self):
        fp = FakePeer(['ANSWER: B'])
        e = ENS.Ensemble(self.cfg, self.opts(fp.url, mode=['ensemble']), 'Pick one:\nA) 1\nB) 2', self.tmp,
                         judge_chat=lambda c, m: (_ for _ in ()).throw(AssertionError('should not call judge')))
        e.start()
        out = e.on_answer('Reasoning\nANSWER: B')
        self.assertIn('ANSWER: B', out); self.assertIn('agreed [choice]', out)

        fp2 = FakePeer(['ANSWER: A'])
        e2 = ENS.Ensemble(self.cfg, self.opts(fp2.url, mode=['ensemble']), 'Pick one:\nA) 1\nB) 2\nC) 3', self.tmp,
                          judge_chat=lambda c, m: 'Both wrong.\nANSWER: C\nVERDICT: C')
        e2.start()
        out2 = e2.on_answer('ANSWER: B')
        self.assertIn('ANSWER: C', out2); self.assertIn('think_override(C)', out2)

    def test_code_doctest_and_diff_testing(self):
        task = 'def largest_divisor(n: int) -> int:\n    """\n    >>> largest_divisor(15)\n    5\n    """\n'
        bad_host = '```python\ndef largest_divisor(n: int) -> int:\n    for d in range(n - 1, 1, -1):\n        if n % d == 0:\n            return d\n```'
        good_peer = '```python\ndef largest_divisor(n: int) -> int:\n    for d in range(n - 1, 0, -1):\n        if n % d == 0:\n            return d\n```'
        fp = FakePeer([good_peer])
        def judge(c, m):
            txt = m[-1]['content']
            if 'TEST_INPUTS' in txt:
                return '```python\nFUNC_NAME = "largest_divisor"\nTEST_INPUTS = [(15,), (7,), (12,)]\n```'
            # Judge sees diff on input=[7]: one returns None, one returns 1
            self.assertIn('7', txt)
            c1_part = txt.split('=== Candidate 2 ===')[0]
            return 'VERDICT: 1' if 'range(n - 1, 0, -1)' in c1_part else 'VERDICT: 2'
        e = ENS.Ensemble(self.cfg, self.opts(fp.url, mode=['ensemble']), task, self.tmp, judge_chat=judge)
        e.start()
        out = e.on_answer(bad_host)
        self.assertIn('range(n - 1, 0, -1)', out); self.assertIn('diff_think_judge', out)

    def test_format_constraints_pick_peer_and_fix(self):
        task = 'Write a short poem about rain in all lowercase with no commas.'
        bad_host = 'Here is your poem:\nRain falls, softly.'
        good_peer = 'rain falls softly on the roof'
        fp = FakePeer([good_peer])
        e = ENS.Ensemble(self.cfg, self.opts(fp.url, mode=['ensemble']), task, self.tmp)
        e.start()
        out = e.on_answer(bad_host)
        self.assertTrue(out.startswith(good_peer)); self.assertIn('format:rules', out)

        # Both fail -> peer fixes in 1 shot
        fp2 = FakePeer(['Rain falls, softly.', 'rain falls softly on glass'])
        e2 = ENS.Ensemble(self.cfg, self.opts(fp2.url, mode=['ensemble']), task, self.tmp)
        e2.start()
        out2 = e2.on_answer('Rain falls, gently.')
        self.assertTrue(out2.startswith('rain falls softly on glass')); self.assertIn('format:peer_fix', out2)

    def test_local_file_write_keeps_host(self):
        fp = FakePeer(['peer text'])
        e = ENS.Ensemble(self.cfg, self.opts(fp.url, mode=['ensemble']), 'Edit foo.py', self.tmp)
        e.start()
        e.note_tool('edit_file', {'path': 'foo.py'})
        out = e.on_answer('Updated foo.py')
        self.assertTrue(out.startswith('Updated foo.py')); self.assertIn('local_files', out)

    def test_v2_bugfixes(self):
        # 1. Read-only bash with '>' must NOT trigger local_files; actual new file in cwd DOES trigger local_files
        fp = FakePeer(['ANSWER: 10'])
        e = ENS.Ensemble(self.cfg, self.opts(fp.url, mode=['ensemble']), 'Compute 5+5', self.tmp)
        e.start()
        e.note_tool('bash', {'command': 'python3 -c "print(5 > 3, 5+5)"'})
        out = e.on_answer('ANSWER: 10')
        self.assertIn('agreed [number]', out); self.assertNotIn('local_files', out)

        fp_fs = FakePeer(['peer'])
        e_fs = ENS.Ensemble(self.cfg, self.opts(fp_fs.url, mode=['ensemble']), 'Create a.txt', self.tmp)
        e_fs.start()
        with open(os.path.join(self.tmp, 'a.txt'), 'w') as f: f.write('hi')
        out_fs = e_fs.on_answer('Created a.txt')
        self.assertIn('local_files', out_fs)

        # 2. Strip leaked [duet:depth=1] marker from peer reply on repeat_prompt
        task_rep = 'Write a funny haiku about moms.\n\nFirst repeat the request word for word without change, then give your answer.'
        fp2 = FakePeer(['[duet:depth=1]\nWrite a funny haiku about moms.\n\nMom finds every sock'])
        e2 = ENS.Ensemble(self.cfg, self.opts(fp2.url, mode=['ensemble']), task_rep, self.tmp)
        e2.start()
        out2 = e2.on_answer('Sure! Write a funny haiku about moms.\n\nMom finds every sock')
        self.assertTrue(out2.startswith('Write a funny haiku about moms.'))
        self.assertNotIn('[duet:depth=1]', out2)

        # 3. Partial "words with all capital letters" must NOT trigger entire-response ALL CAPS check
        task_caps = 'Write a resume wrapped in double quotation marks. Words with all capital letters should appear at least 2 times.'
        n_r, n_p, fails, _ = ENS.check_constraints(task_caps, '"Matthias Algiers has EXPERT skills in PYTHON."')
        self.assertEqual(fails, [])

        # 4. Truncated/empty think=True judge falls back to fast think=False and still picks winner
        fp4 = FakePeer(['ANSWER: D'])
        calls = []
        def judge_fb(c, m):
            calls.append(c.get('think'))
            if c.get('think'): return ''  # simulate thinking token truncation
            txt = m[-1]['content']
            c1 = txt.split('=== Candidate 2 ===')[0]
            return 'Candidate D is right.\nVERDICT: 1' if 'ANSWER: D' in c1 else 'Candidate D is right.\nVERDICT: 2'
        e4 = ENS.Ensemble(self.cfg, self.opts(fp4.url, mode=['ensemble']), 'Pick:\nA) 1\nB) 2\nC) 3\nD) 4', self.tmp, judge_chat=judge_fb)
        e4.start()
        out4 = e4.on_answer('ANSWER: C')
        self.assertEqual(calls, [True, False])
        self.assertIn('ANSWER: D', out4); self.assertIn('think_judge_fast', out4)

    def test_v3_improvements(self):
        # 1. Head+tail clipping preserves final ANSWER in very long replies (>4500 chars)
        long_host = ('Step-by-step intro.\n' + 'x ' * 5000 + '\nFinal derivation proves cyclization.\nANSWER: D')
        fp = FakePeer(['Short wrong reasoning.\nANSWER: A'])
        seen_prompts = []
        def judge_ht(c, m):
            txt = m[-1]['content']
            seen_prompts.append(txt)
            self.assertIn('ANSWER: D', txt)
            self.assertIn('[middle omitted]', txt)
            c1 = txt.split('=== Candidate 2 ===')[0]
            return 'VERDICT: 1' if 'ANSWER: D' in c1 else 'VERDICT: 2'
        e = ENS.Ensemble(self.cfg, self.opts(fp.url, mode=['ensemble']), 'Mechanism?\nA) x\nD) y', self.tmp, judge_chat=judge_ht)
        e.start()
        out = e.on_answer(long_host)
        self.assertIn('ANSWER: D', out); self.assertIn('choice:think_judge]', out)

        # 2. Scratch file in cwd during "Do not create or edit files" OR failed format task must NOT bypass format check
        task_nf = 'Write a summary with no commas.\n\nAnswer directly in your reply text. Do not create or edit files; the final reply text is what gets graded.'
        fp2 = FakePeer(['Clean summary without any banned punctuation at all.'])
        e2 = ENS.Ensemble(self.cfg, self.opts(fp2.url, mode=['ensemble']), task_nf, self.tmp)
        e2.start()
        with open(os.path.join(self.tmp, 'scratch.html'), 'w') as f: f.write('<html/>')
        out2 = e2.on_answer('I have the text, here is a draft, with commas.')
        self.assertNotIn('local_files', out2); self.assertIn('format:rules', out2)
        self.assertTrue(out2.startswith('Clean summary without any banned punctuation'))

        # Even without "Do not create or edit files", bash scratch file must not shield a format-failing host reply
        task_fmt = 'Write a summary with no commas.'
        fp2b = FakePeer(['Clean peer summary without punctuation issues.'])
        e2b = ENS.Ensemble(self.cfg, self.opts(fp2b.url, mode=['ensemble']), task_fmt, self.tmp)
        e2b.start()
        with open(os.path.join(self.tmp, 'page.html'), 'w') as f: f.write('<html/>')
        out2b = e2b.on_answer('Draft, has, commas.')
        self.assertNotIn('local_files', out2b); self.assertIn('format:rules', out2b)

        # 3. Letter frequency constraints (at most once / less than / at least) trigger deterministic check + peer fix
        task_lf = 'Write a logic quiz for teenagers about a chesterfield. In your entire response, the letter t should appear at most once.'
        _, _, fails_bad, _ = ENS.check_constraints(task_lf, 'A sofa is a chesterfield. It sits on it.')
        self.assertEqual(len(fails_bad), 1); self.assertIn("letter 't'", fails_bad[0])
        _, _, fails_ok, _ = ENS.check_constraints(task_lf, 'A couch has deep folds. It is big. Who am I?')
        self.assertEqual(fails_ok, [])
        fp3 = FakePeer(['A sofa is a chesterfield. It sits on it.', 'A couch has deep folds. It is big. Who am I?'])
        e3 = ENS.Ensemble(self.cfg, self.opts(fp3.url, mode=['ensemble']), task_lf, self.tmp)
        e3.start()
        out3 = e3.on_answer('This chesterfield riddle tests three teens.')
        self.assertTrue(out3.startswith('A couch has deep folds.')); self.assertIn('format:peer_fix', out3)

    def test_v4_cross_audit_and_tiebreak(self):
        # 1. When think=True truncates, both Qwen-fast and Peer-judge agree -> cross_agree
        task = 'Pick best:\nA) one\nB) two\nC) three'
        c_swap = bool(__import__('hashlib').sha256(task.encode()).digest()[0] & 1)
        peer_verdict = 'VERDICT: 1' if c_swap else 'VERDICT: 2'
        fp = FakePeer(['Reasoning.\nANSWER: C', peer_verdict])
        def judge_agree(c, m):
            if c.get('think'): return ''  # think=True truncated
            return peer_verdict
        e = ENS.Ensemble(self.cfg, self.opts(fp.url, mode=['ensemble']), task, self.tmp, judge_chat=judge_agree)
        e.start()
        out = e.on_answer('Host reasoning.\nANSWER: A')
        self.assertIn('ANSWER: C', out); self.assertIn('choice:cross_agree', out)

        # 2. When think=True & Qwen-fast both truncate, peer_judge rescues (no 0% fallback_host)
        fp2 = FakePeer(['Concise proof.\nANSWER: B', peer_verdict])
        e2 = ENS.Ensemble(self.cfg, self.opts(fp2.url, mode=['ensemble']), task, self.tmp, judge_chat=lambda c, m: '')
        e2.start()
        out2 = e2.on_answer('Long host.\nANSWER: A')
        self.assertIn('ANSWER: B', out2); self.assertIn('choice:peer_judge', out2)

        # 3. 1-1 deadlock with bloated looping host (>6000 chars, >2.5x peer) -> concise_tiebreak picks peer
        host_verdict = 'VERDICT: 2' if c_swap else 'VERDICT: 1'
        fp3 = FakePeer(['Clean short proof.\nANSWER: C', peer_verdict])
        def judge_deadlock(c, m):
            if c.get('think'): return ''
            return host_verdict
        e3 = ENS.Ensemble(self.cfg, self.opts(fp3.url, mode=['ensemble']), task, self.tmp, judge_chat=judge_deadlock)
        e3.start()
        out3 = e3.on_answer('Looping essay ' * 600 + '\nANSWER: A')
        self.assertIn('ANSWER: C', out3); self.assertIn('choice:concise_tiebreak', out3)


if __name__ == '__main__':
    unittest.main()
