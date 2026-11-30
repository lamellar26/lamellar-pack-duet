"""duet plate entry point (v0.1.0: ensemble mode).

Activates when LAMELLAR_DUET=ensemble (or cfg['duet']['mode'] includes 'ensemble'),
and never runs on jobs that already originated from another duet peer (config.MARK).
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from duetcore import config
from duetcore.ensemble import Ensemble
from lamellar.core import session as _session


def register(api):
    o = config.load(api.cfg)
    if 'ensemble' not in o['mode']:
        return

    def before_task(task, ctx):
        if config.is_peer_job(task):
            return None
        kal_seen = list(ctx.get('kal_seen') or [])
        sid = ctx.get('session') or ''
        msgs = _session.load(ctx['cfg'], sid) if sid else []
        verifiers = list(api._r.hooks.get('ensemble_verify') or ())
        e = Ensemble(
            ctx['cfg'], config.for_mode(o, 'ensemble'), task, ctx['cwd'],
            session=sid, messages=msgs, skills=api._r.skills_for(task),
            armor=ctx.get('armor'), kal=kal_seen, verifiers=verifiers,
        )
        ctx['duet_ensemble'] = e
        e.start()
        return None

    def render_answer(answer, ctx):
        e = ctx.get('duet_ensemble')
        if not e:
            return None
        out = e.on_answer(answer)
        if out is None:
            return answer
        if getattr(e, 'footer', None):
            ctx['footer'] = (ctx['footer'] + '\n\n' + e.footer) if ctx.get('footer') else e.footer
        return out

    def before_delivery(answer, ctx):
        e = ctx.get('duet_ensemble')
        return e.take_bounce() if e else None

    def before_tool(name, args, ctx):
        e = ctx.get('duet_ensemble')
        if e:
            try: e.note_tool(name, args)
            except Exception: pass
        return None

    def after_tool(out, name, args, ctx):
        e = ctx.get('duet_ensemble')
        if e:
            try: e.note_tool_result(name, args, out)
            except Exception: pass
        return None

    api.on('before_task', before_task)
    api.on('render_answer', render_answer)
    api.on('before_delivery', before_delivery)
    api.on('before_tool', before_tool)
    api.on('after_tool', after_tool)
