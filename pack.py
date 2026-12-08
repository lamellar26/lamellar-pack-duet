"""duet plate entry point. Does nothing unless a mode is on (LAMELLAR_DUET=debate|subagent|checker|ensemble or cfg duet.mode),
and never on a job that came from another duet machine (config.MARK)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from duetcore import config
from duetcore.debate import Debate
from duetcore.checker import Checker
from duetcore.ensemble import Ensemble
from lamellar.core import session as _session


def register(api):
    o = config.load(api.cfg)
    if not o['mode']: return

    def before_task(task, ctx):
        if config.is_peer_job(task): return None
        kal_seen = list(ctx.get('kal_seen') or [])
        if 'ensemble' in o['mode']:
            sid = ctx.get('session') or ''
            msgs = _session.load(ctx['cfg'], sid) if sid else []
            e = Ensemble(ctx['cfg'], config.for_mode(o, 'ensemble'), task, ctx['cwd'], session=sid, messages=msgs,
                         skills=api._r.skills_for(task), armor=ctx.get('armor'), kal=kal_seen)
            ctx['duet_debate'] = e; e.start()
            return None
        if 'checker' in o['mode'] and 'debate' not in o['mode']:     # both answer-time modes at once: debate wins
            sid = ctx.get('session') or ''
            msgs = _session.load(ctx['cfg'], sid) if sid else []
            ctx['duet_debate'] = Checker(ctx['cfg'], config.for_mode(o, 'checker'), task, ctx['cwd'], session=sid, messages=msgs,
                                         skills=api._r.skills_for(task), armor=ctx.get('armor'), kal=kal_seen)
        if 'debate' in o['mode']:
            sid = ctx.get('session') or ''
            msgs = _session.load(ctx['cfg'], sid) if sid else []
            d = Debate(ctx['cfg'], config.for_mode(o, 'debate'), task, ctx['cwd'], session=sid, messages=msgs,
                       skills=api._r.skills_for(task), armor=ctx.get('armor'), kal=kal_seen)
            ctx['duet_debate'] = d; d.start()
        return None

    def render_answer(answer, ctx):
        d = ctx.get('duet_debate')
        if not d: return None
        out = d.on_answer(answer)
        if out is None: return answer
        if getattr(d, 'footer', None):
            ctx['footer'] = (ctx['footer'] + '\n\n' + d.footer) if ctx.get('footer') else d.footer
        return out

    def before_delivery(answer, ctx):
        d = ctx.get('duet_debate')
        return d.take_bounce() if d else None

    def before_tool(name, args, ctx):                     # checker / ensemble: note tool usage
        d = ctx.get('duet_debate')
        if isinstance(d, (Checker, Ensemble)):
            try: d.note_tool(name, args)
            except Exception: pass
        return None

    def after_tool(out, name, args, ctx):                 # ensemble: capture host kal_search / kal_read evidence
        d = ctx.get('duet_debate')
        if isinstance(d, Ensemble):
            try: d.note_tool_result(name, args, out)
            except Exception: pass
        return None

    api.on('before_task', before_task); api.on('render_answer', render_answer); api.on('before_delivery', before_delivery)
    api.on('before_tool', before_tool); api.on('after_tool', after_tool)
    if 'subagent' in o['mode']:
        from duetcore import delegate
        delegate.register(api, config.for_mode(o, 'subagent'))
