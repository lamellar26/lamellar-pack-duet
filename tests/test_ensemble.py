"""Unit tests for lamellar-pack-duet (v0.1.0: ensemble mode)."""
import os, shutil, sys, tempfile, unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
for p in (os.path.join(os.path.dirname(HERE), 'lamellar'), os.environ.get('LAMELLAR_CORE', '')):
    if p and os.path.isdir(p):
        sys.path.insert(0, p)

from duetcore import config, peer as _peer
from duetcore.ensemble import Ensemble


class _StubPeer:
    def __init__(self, answer='', ok=True, why=''):
        self.answer, self.ok, self.why = answer, ok, why
        self.asked = []

    def upload(self, chat, path):
        return True

    def ask(self, chat, text):
        self.asked.append((chat, text))
        return _peer.Result(self.ok, self.answer, 0.2, self.why, '' if self.ok else self.why)


class TestDuetEnsemble(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = {
            'model': 'host-model',
            'state_dir': self.tmp,
            'armor_db': os.path.join(self.tmp, 'armor.db'),
            'context': 32768,
            'max_output_tokens': 2048,
        }
        self.o = {
            **config.DEFAULTS,
            'peer_url': 'http://127.0.0.1:9999',
            'peer_model': 'peer-model',
            'mode': ['ensemble'],
            'timeout': 5,
        }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scalar_exact_agreement_no_judge_call(self):
        called = []
        def judge(cfg, msgs):
            called.append(msgs)
            return 'VERDICT: 1'

        e = Ensemble(self.cfg, self.o, 'What is 17 * 24?', self.tmp,
                     peer=_StubPeer('Step by step...\nANSWER: 408'), judge_chat=judge)
        e.start()
        out = e.on_answer('17 * 24 = 408\nANSWER: 408')
        self.assertIn('408', out)
        self.assertEqual(called, [])
        self.assertIn('agreed [number]', e.footer)

    def test_scalar_disagreement_uses_judge_and_delivers_verbatim(self):
        def judge(cfg, msgs):
            prompt = msgs[0]['content']
            # Pick whichever candidate contains 408 (handles anonymized ordering!)
            c1 = prompt.split('=== Candidate 1 ===')[1].split('=== Candidate 2 ===')[0]
            return '408 is correct.\nVERDICT: 1' if '408' in c1 else '408 is correct.\nVERDICT: 2'

        e = Ensemble(self.cfg, self.o, 'Compute 17 * 24.', self.tmp,
                     peer=_StubPeer('Peer exact derivation.\nANSWER: 408'), judge_chat=judge)
        e.start()
        out = e.on_answer('Host mistake.\nANSWER: 407')
        self.assertIn('Peer exact derivation.', out)
        self.assertNotIn('Host mistake.', out)

    def test_code_differential_testing_picks_passing_peer(self):
        task = (
            "Write a Python function `def add_one(x):` that returns x + 1.\n"
            ">>> add_one(2)\n3\n>>> add_one(-1)\n0"
        )
        bad_host = "```python\ndef add_one(x):\n    return x + 2\n```"
        good_peer = "```python\ndef add_one(x):\n    return x + 1\n```"
        e = Ensemble(self.cfg, self.o, task, self.tmp, peer=_StubPeer(good_peer), judge_chat=lambda c, m: '')
        e.start()
        out = e.on_answer(bad_host)
        self.assertIn('return x + 1', out)
        self.assertIn('code:doctest', e.footer)

    def test_peer_offline_graceful_fallback(self):
        e = Ensemble(self.cfg, self.o, 'Explain gravity briefly.', self.tmp,
                     peer=_StubPeer('', ok=False, why='down'), judge_chat=lambda c, m: '')
        e.start()
        out = e.on_answer('Gravity attracts mass.')
        self.assertIn('Gravity attracts mass.', out)
        self.assertIn('skipped', e.footer)

    def test_custom_domain_verifier_hook(self):
        def strict_json_verifier(task, host_ans, peer_ans, cfg):
            if 'STRICT_SCHEMA' not in task:
                return None
            if '"valid": true' in peer_ans and '"valid": true' not in host_ans:
                return {'pick': 'peer', 'how': 'custom:schema_gate', 'host_val': 'err=1', 'peer_val': 'err=0'}
            return None

        e = Ensemble(
            self.cfg, self.o, 'STRICT_SCHEMA: output valid JSON', self.tmp,
            peer=_StubPeer('{"valid": true}'), judge_chat=lambda c, m: '',
            verifiers=[strict_json_verifier],
        )
        e.start()
        out = e.on_answer('{"valid": false}')
        self.assertIn('"valid": true', out)
        self.assertIn('custom:schema_gate', e.footer)

    def test_pack_registers_through_lamellar_core(self):
        from lamellar.core import packs
        pdir = tempfile.mkdtemp()
        try:
            os.symlink(HERE, os.path.join(pdir, 'duet'))
            reg = packs.load({**self.cfg, 'packs': ['duet'], 'packs_dir': [pdir], 'duet': {'mode': 'ensemble'}})
            self.assertEqual(reg.errors, [])
            self.assertEqual([p['name'] for p in reg.packs], ['duet'])
            self.assertEqual(len(reg.hooks['before_task']), 1)
            self.assertEqual(len(reg.hooks['render_answer']), 1)
        finally:
            shutil.rmtree(pdir, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
