"""命令行入口:
  wxtwin / wxtwin start [--reconfigure] [--bg|--fg] [--dry-run]   傻瓜式一键启动(选微信 -> 扫码 -> 启动)
  wxtwin stop                                                     一键停止后台常驻服务
  wxtwin run [--dry-run]                                          非交互直接监听(供 launchctl/脚本使用)
  wxtwin login [--url ...]                                        单独扫码登录
  wxtwin status | doctor                                          状态与只读健康体检
  wxtwin plugin list|use / preset list|use                        高级插件与预设管理
"""
import argparse
import json
import sys
import time

from . import plugins
from .config import load_config, write_env
from .models import Chat
from .presets import PRESETS, get_preset


def main(argv=None):
    p = argparse.ArgumentParser(prog='wxtwin')
    p.add_argument('--preset')
    for kind in plugins.KINDS:
        p.add_argument(f'--{kind}')
    sub = p.add_subparsers(dest='cmd')

    st_cmd = sub.add_parser('start', help='傻瓜式一键启动(选微信 -> 扫码 -> 启动)')
    st_cmd.add_argument('--reconfigure', '-r', action='store_true', help='重新选择微信类型或重新扫码')
    st_cmd.add_argument('--bg', action='store_true', help='直接以后台常驻方式启动')
    st_cmd.add_argument('--fg', action='store_true', help='直接以前台方式启动')
    st_cmd.add_argument('--dry-run', action='store_true', help='试跑模式(只打日志不发送)')

    sub.add_parser('stop', help='一键停止后台常驻服务')

    r = sub.add_parser('run', help='非交互常驻监听(供 launchctl 使用)')
    r.add_argument('--dry-run', action='store_true')

    rp = sub.add_parser('replay', help='手动补跑指定消息')
    rp.add_argument('chat_id')
    rp.add_argument('msg_id')
    rp.add_argument('--dry-run', action='store_true')

    pl = sub.add_parser('plugin', help='查看/切换四维插件')
    ps = pl.add_subparsers(dest='action', required=True)
    ps.add_parser('list')
    use = ps.add_parser('use')
    for kind in plugins.KINDS:
        use.add_argument(f'--{kind}', dest=f'use_{kind}')

    pr = sub.add_parser('preset', help='查看/切换场景最佳实践预设')
    prs = pr.add_subparsers(dest='action', required=True)
    prs.add_parser('list')
    pru = prs.add_parser('use')
    pru.add_argument('name')

    sub.add_parser('status', help='查看最近任务')
    sub.add_parser('doctor', help='只读环境与插件健康体检(不发送任何消息)')

    lg = sub.add_parser('login', help='一步扫码登录当前所选微信/企业微信通道并自动保存会话凭证')
    lg.add_argument('--url', default='', help='协议网关地址(仅 wecom_gateway 需要)')
    lg.add_argument('--app-key', dest='app_key', default='', help='网关 AppKey(可选)')
    lg.add_argument('--app-secret', dest='app_secret', default='', help='网关 AppSecret(可选)')
    lg.add_argument('--callback-url', dest='callback_url', default='', help='网关回调地址(可选)')

    plugins.register_cli(sub)
    a = p.parse_args(argv)
    if a.cmd is None:
        a.cmd = 'start'
        a.reconfigure = False
        a.bg = False
        a.fg = False
        a.dry_run = False

    if a.cmd == 'stop':
        from .wizard import stop_background_service
        stop_background_service()
        return

    if a.cmd == 'plugin' and a.action == 'use':
        updates = {k: getattr(a, f'use_{k}') for k in plugins.KINDS if getattr(a, f'use_{k}')}
        if not updates:
            sys.exit('请至少指定一个维度: --transport / --comms / --memory / --agent')
        for kind, name in updates.items():
            plugins.plugin_class(kind, name)
        write_env(updates)
        print('已写入 .env, 重启服务生效:', updates)
        return

    if a.cmd == 'preset' and a.action == 'use':
        preset = get_preset(a.name)
        updates = {'preset': a.name, **preset['plugins']}
        write_env(updates)
        print(f'已切换预设 {a.name} ({preset["description"]}), 重启服务生效:', updates)
        return

    overrides = {'preset': a.preset, **{k: getattr(a, k) for k in plugins.KINDS}}
    cfg = load_config(**overrides)

    if a.cmd == 'preset' and a.action == 'list':
        for name, info in PRESETS.items():
            mark = '*' if cfg.get('preset') == name else ' '
            combo = ', '.join(f'{k}={v}' for k, v in info['plugins'].items())
            print(f'  {mark} {name:18} [{combo}]')
            print(f'      {info["description"]}')
        return

    if a.cmd == 'plugin' and a.action == 'list':
        for kind in plugins.KINDS:
            print(f'{plugins.LABEL[kind]} ({kind}):')
            for name in plugins.names(kind):
                cls = plugins.plugin_class(kind, name)
                mark = '*' if cfg[kind] == name else ' '
                print(f'  {mark} {name:16} {cls.description}')
        return

    if a.cmd == 'start':
        from .wizard import interactive_start
        bg = True if a.bg else (False if a.fg else None)
        interactive_start(cfg, reconfigure=a.reconfigure, dry_run=a.dry_run, background=bg)
        return

    if a.cmd == 'login':
        from .state import State
        st = State(cfg['data_dir'])
        try:
            tr = plugins.plugin_class('transport', cfg['transport'])(cfg)
            kwargs = {k: v for k, v in (
                ('url', a.url), ('app_key', a.app_key),
                ('app_secret', a.app_secret), ('callback_url', a.callback_url),
            ) if v}
            res = tr.login(state=st, **kwargs)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        finally:
            st.close()
        return

    if a.cmd == 'status':
        from .state import State
        st = State(cfg['data_dir'])
        try:
            for row in st.recent():
                msg_id, chat, mode, q, status, reply, files, err, upd = row
                print(time.strftime('%m-%d %H:%M', time.localtime(upd)), status, chat, mode, (q or '')[:40], files or '')
        finally:
            st.close()
        return

    if a.cmd == 'doctor':
        from .plugins.transport.auto import probe_all_transports
        from .state import State
        st = State(cfg['data_dir'])
        try:
            loaded = plugins.load(cfg)
            report = {
                'preset': cfg.get('preset'),
                'plugins': {k: cfg[k] for k in plugins.KINDS},
                'detected_channels': probe_all_transports(cfg),
                'safety': {
                    'inbox_max_age': cfg.get('inbox_max_age'),
                    'ack_enabled': cfg.get('ack_enabled'),
                    'quote_reply': cfg.get('quote_reply'),
                    'signature': cfg.get('signature'),
                    'db_journal_mode': st.db.execute('PRAGMA journal_mode').fetchone()[0],
                    'unfinished_tasks': len(st.unfinished()),
                },
                'plugin_status': {k: loaded[k].status(st) for k in plugins.KINDS},
            }
            print(json.dumps(report, ensure_ascii=False, indent=2))
        finally:
            st.close()
        return

    if hasattr(a, 'func'):
        a.func(a, cfg)
        return

    from .daemon import Daemon
    d = Daemon(cfg, dry_run=a.dry_run)
    if a.cmd == 'run':
        d.run_forever()
    elif a.cmd == 'replay':
        chats = d.transport.list_chats(200)
        chat = next((c for c in chats if c.id == a.chat_id), Chat(id=a.chat_id, name=a.chat_id))
        ids = [m.id for m in d.transport.list_messages(a.chat_id, 50) if m.id.endswith(a.msg_id)]
        if len(ids) != 1:
            sys.exit(f'消息 {a.msg_id} 匹配到 {len(ids)} 条')
        d.state.delete_task(ids[0])
        d.scan_chat(chat, force_ids=set(ids))
        d.pool.shutdown(wait=True)


if __name__ == '__main__':
    main()
