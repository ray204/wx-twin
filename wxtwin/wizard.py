"""傻瓜式一键启动向导(Layer 4 上层应用交互):
运行 `wxtwin` 或 `python3 -m wxtwin` 即可:
  1. 选微信(个人微信 / 企业微信本人号 / 企业微信官方机器人), 所有安全与模型默认最佳实践自动填好;
  2. 一键扫码登录(凭证据自动落库, 下次启动直接回车秒起);
  3. 选择前台运行或后台常驻(支持 `wxtwin stop` 一键停止)。
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import plugins
from .config import ROOT, load_config, write_env
from .plugins.transport.auto import probe_all_transports
from .presets import get_preset
from .state import State

PLIST_LABEL = 'local.wx-twin'
PLIST_PATH = Path.home() / 'Library' / 'LaunchAgents' / f'{PLIST_LABEL}.plist'

CHANNEL_CHOICES = (
    {
        'key': '1',
        'label': '个人微信（本人身份，本机直接扫码）',
        'transport': 'agent_wechat',
        'preset': 'recommended',
    },
    {
        'key': '2',
        'label': '企业微信（本人身份，多端并存扫码）',
        'transport': 'wecom_gateway',
        'preset': 'wecom_personal',
    },
    {
        'key': '3',
        'label': '企业微信（官方智能机器人，免公网IP）',
        'transport': 'wecom_aibot',
        'preset': 'wecom',
    },
)


def _badge(transport_name: str, probed: dict) -> str:
    info = probed.get(transport_name) or {}
    if info.get('ready'):
        return '已就绪'
    if transport_name == 'wecom_aibot' and (probed.get('wecom_cli') or {}).get('ready'):
        return 'wecom-cli 已就绪'
    if transport_name == 'agent_wechat':
        return '未安装 wx'
    return '待扫码/配置'


def _label_for_transport(name: str) -> str:
    for item in CHANNEL_CHOICES:
        if item['transport'] == name:
            return item['label']
    if name == 'wecom_cli':
        return '企业微信（官方 CLI）'
    return name


def _apply_preset_minimal(preset_name: str, env_path: Path = None):
    preset = get_preset(preset_name)
    updates = {'preset': preset_name, **preset['plugins']}
    write_env(updates, path=env_path)
    return updates


def _render_plist() -> str:
    src = ROOT / 'deploy' / f'{PLIST_LABEL}.plist'
    if src.exists():
        return src.read_text(encoding='utf-8')
    py = sys.executable or '/usr/bin/python3'
    log_path = Path.home() / '.local' / 'share' / 'wx-twin' / 'service.log'
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0"><dict>\n'
        f'\t<key>Label</key><string>{PLIST_LABEL}</string>\n'
        f'\t<key>ProgramArguments</key><array><string>{py}</string><string>-m</string><string>wxtwin</string><string>run</string></array>\n'
        f'\t<key>WorkingDirectory</key><string>{ROOT}</string>\n'
        f'\t<key>EnvironmentVariables</key><dict><key>PATH</key><string>{Path.home() / ".local" / "bin"}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>\n'
        '\t<key>RunAtLoad</key><true/>\n'
        '\t<key>KeepAlive</key><true/>\n'
        '\t<key>ThrottleInterval</key><integer>10</integer>\n'
        f'\t<key>StandardOutPath</key><string>{log_path}</string>\n'
        f'\t<key>StandardErrorPath</key><string>{log_path}</string>\n'
        '</dict></plist>\n'
    )


def start_background_service(print_fn=print) -> bool:
    """macOS LaunchAgent 后台常驻一键启动。"""
    if sys.platform != 'darwin' or not shutil.which('launchctl'):
        print_fn('当前系统不支持 launchctl 后台托管，请改用前台运行。')
        return False
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not PLIST_PATH.exists():
        PLIST_PATH.write_text(_render_plist(), encoding='utf-8')
    uid = os.getuid()
    subprocess.run(['launchctl', 'bootout', f'gui/{uid}', str(PLIST_PATH)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(['launchctl', 'enable', f'gui/{uid}/{PLIST_LABEL}'],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    res = subprocess.run(['launchctl', 'bootstrap', f'gui/{uid}', str(PLIST_PATH)],
                         capture_output=True, text=True)
    if res.returncode != 0:
        res2 = subprocess.run(['launchctl', 'load', '-w', str(PLIST_PATH)], capture_output=True, text=True)
        if res2.returncode != 0:
            print_fn(f'后台启动失败: {(res.stderr or res2.stderr).strip()}')
            return False
    subprocess.run(['launchctl', 'kickstart', '-k', f'gui/{uid}/{PLIST_LABEL}'],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print_fn(f'✅ 已在后台启动 ({PLIST_LABEL})，随时运行 `python3 -m wxtwin stop` 停止。')
    return True


def stop_background_service(print_fn=print) -> bool:
    """一键停止后台常驻服务。"""
    if sys.platform != 'darwin' or not shutil.which('launchctl'):
        print_fn('当前系统未使用 launchctl 后台服务。')
        return False
    uid = os.getuid()
    res = subprocess.run(['launchctl', 'bootout', f'gui/{uid}', str(PLIST_PATH)],
                         capture_output=True, text=True)
    if res.returncode != 0:
        subprocess.run(['launchctl', 'unload', str(PLIST_PATH)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print_fn(f'⏹ 已停止后台服务 ({PLIST_LABEL})。')
    return True


def _setup_channel(choice: dict, cfg: dict, st: State, *,
                   input_fn=input, print_fn=print, env_path: Path = None) -> dict:
    """按用户选中的微信类型自动落默认最佳实践并完成登录/扫码。"""
    tname = choice['transport']
    preset_name = choice['preset']
    _apply_preset_minimal(preset_name, env_path=env_path)
    new_cfg = load_config(preset=preset_name, transport=tname, data_dir=cfg['data_dir'])
    tr = plugins.plugin_class('transport', tname)(new_cfg)

    if tname == 'agent_wechat':
        print_fn('\n[个人微信] 正在检查登录状态（未登录将自动弹出扫码）...')
        res = tr.login(state=st)
        if not res.get('ok'):
            raise RuntimeError(f'个人微信登录未完成: {res}')
        if res.get('owner_id'):
            write_env({'owner_id': res['owner_id']}, path=env_path)
            new_cfg['owner_id'] = res['owner_id']
        print_fn(f'✅ 个人微信已就绪 ({res.get("detail")})')
        return new_cfg

    if tname == 'wecom_gateway':
        default_url = tr.base_url or 'http://127.0.0.1:8080'
        url = input_fn(f'请输入企微协议网关地址 [直接回车用 {default_url}]: ').strip() or default_url
        if tr.device_id and tr.base_url == url.rstrip('/'):
            reuse = input_fn(f'检测到已登录设备 ({tr.device_id})，直接复用？[Y/n]: ').strip().lower()
            if reuse in ('', 'y', 'yes'):
                print_fn('✅ 已复用上次企业微信扫码会话')
                return new_cfg
        print_fn('\n[企业微信本人号] 正在获取登录二维码，请用企业微信 App 扫码...')
        res = tr.login(state=st, url=url)
        print_fn(f'✅ 企业微信扫码成功 (device={res.get("device_id")}, uin={res.get("owner_uin")})')
        return load_config(preset=preset_name, transport=tname, data_dir=cfg['data_dir'])

    if tname == 'wecom_aibot':
        if tr.bot_id and tr.secret:
            reuse = input_fn(f'检测到已保存的企业微信机器人 ({tr.bot_id})，直接使用？[Y/n]: ').strip().lower()
            if reuse in ('', 'y', 'yes'):
                print_fn('✅ 已复用企业微信机器人配置')
                return new_cfg
        print_fn('\n[企业微信智能机器人] 企微后台 -> 工作台 -> 智能机器人 -> API模式 -> 使用长连接：')
        bot_id = input_fn('请粘贴 BotID: ').strip()
        secret = input_fn('请粘贴 Secret: ').strip()
        tr.login(state=st, bot_id=bot_id, secret=secret)
        print_fn('✅ 企业微信智能机器人凭证已自动保存（下次免填）')
        return load_config(preset=preset_name, transport=tname, data_dir=cfg['data_dir'])

    return new_cfg


def interactive_start(cfg: dict, *, reconfigure: bool = False, dry_run: bool = False,
                      background: bool = None, input_fn=input, print_fn=print,
                      env_path: Path = None, launcher_fn=None) -> dict:
    """一键交互式启动入口: 选微信 -> 扫码 -> 默认最佳实践 -> 启动。"""
    probed = probe_all_transports(cfg)
    current_t = cfg.get('transport', 'agent_wechat')
    if current_t == 'auto':
        from .plugins.transport.auto import detect_transport
        detected, _ = detect_transport(cfg)
        current_t = detected or 'agent_wechat'

    print_fn('\n================ wx-twin 一键启动 ================')
    print_fn('默认最佳实践已预填好（本人 /ai 走 AGY Gemini 降级链、群强门禁防自回），可随时在 .env 调整。')

    chosen_item = None
    if not reconfigure and (probed.get(current_t) or {}).get('ready'):
        print_fn(f'\n当前已配置通道：{_label_for_transport(current_t)}')
        ans = input_fn('直接回车立即启动，或输入 c 切换微信类型: ').strip().lower()
        if ans != 'c':
            chosen_item = next((c for c in CHANNEL_CHOICES if c['transport'] == current_t), CHANNEL_CHOICES[0])

    if chosen_item is None:
        print_fn('\n请选择要接入的微信：')
        for item in CHANNEL_CHOICES:
            badge = _badge(item['transport'], probed)
            print_fn(f"  {item['key']}) {item['label']}   [{badge}]")
        while chosen_item is None:
            pick = input_fn('\n请输入编号 [默认 1]: ').strip() or '1'
            chosen_item = next((c for c in CHANNEL_CHOICES if c['key'] == pick), None)
            if chosen_item is None:
                print_fn('请输入 1、2 或 3。')

    st = State(cfg['data_dir'])
    try:
        final_cfg = _setup_channel(chosen_item, cfg, st, input_fn=input_fn, print_fn=print_fn, env_path=env_path)
    finally:
        st.close()

    if background is None and not dry_run:
        run_mode = input_fn('\n运行方式: 1) 前台运行(看实时日志)  2) 后台常驻(关终端不退出) [默认 1]: ').strip() or '1'
        background = (run_mode == '2')

    if launcher_fn is not None:
        launcher_fn(final_cfg, background=bool(background), dry_run=dry_run)
        return final_cfg

    if background and not dry_run:
        start_background_service(print_fn=print_fn)
    else:
        from .daemon import Daemon
        print_fn('\n🚀 正在启动 wx-twin（按 Ctrl+C 停止）...\n')
        Daemon(final_cfg, dry_run=dry_run).run_forever()
    return final_cfg
