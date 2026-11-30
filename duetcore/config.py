"""Settings: <state_dir>/duet/duet.json, overridden by cfg['duet'] (worker.json), mode from env LAMELLAR_DUET."""
import json, os

DEFAULTS = {
    'peer_url': '',              # the other machine's lamellar web entry, e.g. http://192.168.1.20:8104
    'key': '', 'key_file': 'peer_key',   # X-Lamellar-Key; key_file is relative to the duet dir
    'timeout': 600,              # seconds to wait for one peer answer
    'connect_timeout': 5,
    'retries': 1,                # retries after a connection error / 5xx (not after a timeout)
    'max_rounds': 2,             # debate: rounds of reviewing each other's reasoning
    'peer_model': 'duet-peer',
    'modes': {},                 # per-mode overrides, e.g. {"subagent": {"peer_model": "duet-peer-qwen", "peer_model_label": "..."}}
    'mode': [],                  # 'debate', 'subagent', 'checker'; normally set per job through LAMELLAR_DUET
    'check_files': 12,           # checker: changed files sent for review at most
    'review_chars': 1500,        # checker: how much of the problems / suggestions goes into the footer
    'excerpt_chars': 3000,       # how much of the other side's answer is shown in a revision round
    'delivery': 'files',         # subagent: 'files' = collect the real files (peer core 0.2.9+), 'paste' = old ===FILE=== blocks
    'files_wait': 240,           # seconds to keep asking while the peer is still finishing (409)
    'files_max_mb': 50,          # cap on what is unpacked from the peer
    'max_inflight': 1,           # subagent: pieces running on the peer at once (it runs one job at a time anyway)
    'max_files': 8,              # subagent: files per piece; more means the piece is too big, split it
    'max_task_chars': 6000,      # subagent: task text per piece
    'max_piece_minutes': 5,      # subagent: the host's own estimate for one piece; more must be split
    'max_wait_refusals': 3,      # subagent: times delegate_wait is refused while the piece runs and the host keeps working
    'idle_nudge': 6,             # subagent: own tool calls with the peer idle (and work handed out before) before one reminder
}
MODES = ('debate', 'subagent', 'checker', 'ensemble')   # checker = maker-checker; ensemble = parallel dual-solve + arbiter
MARK = '[duet:depth=1]'          # put on every task sent to the peer; a job carrying it never goes to a peer again


def duet_dir(cfg):
    return os.path.join(os.path.expanduser(cfg.get('state_dir') or '~/.lamellar'), 'duet')


def load(cfg, env=None):
    env = os.environ if env is None else env
    o = dict(DEFAULTS); d = duet_dir(cfg); p = os.path.join(d, 'duet.json')
    if os.path.isfile(p):
        with open(p, encoding='utf-8') as f: o.update(json.load(f))
    o.update(cfg.get('duet') or {})
    if not o['key'] and o.get('key_file'):
        kp = o['key_file'] if os.path.isabs(o['key_file']) else os.path.join(d, o['key_file'])
        if os.path.isfile(kp):
            with open(kp, encoding='utf-8') as f: o['key'] = f.read().strip()
    modes = env.get('LAMELLAR_DUET')
    raw = modes.split(',') if modes is not None else (o['mode'] if isinstance(o['mode'], list) else str(o['mode']).split(','))
    o['mode'] = [m.strip() for m in raw if m.strip() in MODES]
    o['dir'] = d
    return o


def is_peer_job(task):
    return MARK in (task or '')


def for_mode(o, mode):
    """Settings for one mode: o with that mode's overrides (peer_model, peer_model_label, ...) applied."""
    m = dict(o); m.update((o.get('modes') or {}).get(mode) or {})
    return m
