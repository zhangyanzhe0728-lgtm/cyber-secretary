"""启动本机工作台，装配来源、会话、工具和后台服务。"""
import argparse
from pathlib import Path
import secrets
import sqlite3
import sys
import threading
from desktop.lease import source_lease, InUse
from desktop.storage import validate_assignments

from configuration import ConfigStore
from events.runtime import EventRuntime
from inbox.notifications import DesktopNotifications, notification_sender
from integrations.dingtalk_messages import DingTalkMessages
from integrations.dingtalk_reactions import ReplyReferences
from integrations.dingtalk_streams import DingTalkStreams
from sessions.agents import AgentTasks
from sessions.agent_cli import registered
from sessions.conversations import Conversations
from web.server import WorkspaceServer, workspace_handler


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description='事件源与订阅配置')
    parser.add_argument('--port', type=int, default=8876)
    parser.add_argument('--open', action='store_true', help='就绪后打开本机配置页面')
    parser.add_argument('--config', type=Path, default=Path(__file__).parent / 'data' / 'config.json')
    args = parser.parse_args()

    if sqlite3.sqlite_version_info < (3, 38):
        parser.error('请使用自带 SQLite 3.38 或更高版本的 Python 解释器，以支持事件和站内信存储')
    # 端口占用时不能先改旧实例仍在使用的配置、版本快照或任务记录。
    try:
        server = WorkspaceServer(('127.0.0.1', args.port), None)
    except OSError as exc:
        parser.error(f'无法监听本机端口 {args.port}，请先关闭原工作台再重试。{exc}')
    with server:
        try:
            args.config = args.config.absolute()
            with source_lease(args.config.parent) as held:
                serve(args, server, held=held)
        except (InUse, OSError, ValueError, sqlite3.Error) as exc:
            parser.error(f'不能独占或打开工作台数据。{exc}')


def serve(args, server, maintenance=None, *, held=None):
    import json
    from web import transcribe
    transcribe.load_environment()
    from desktop.storage import check_detached_roles, validate_history, validate_workspace
    root = args.config.parent.resolve()
    validate_workspace(root)
    if args.config.exists() and 'team' in json.loads(args.config.read_text('utf-8')):
        # 先以只读方式核对必需的数据库。缺件时禁止构造函数在原位置创建空库。
        validate_history(root, live=True, config_path=args.config.resolve())
    else:
        check_detached_roles(root, {'default'}, live=True)
    config = ConfigStore(args.config, leased=True)
    conversations = Conversations(config, registered())
    if held:
        path, lease = held
        session = next((s for s in conversations.all_sessions() if s.path.with_suffix('.lock') == path), None)
        if not session or not hasattr(session, 'lease'):
            raise ValueError('无法接管原工作台的会话租约，请核对安装。')
        session.lease = lease
    secretary = conversations.primary
    runtime = EventRuntime(config, secretary.enqueue, streams=[DingTalkStreams(ReplyReferences(config, secretary))],
                           services=[config.mailbox.maintain])
    agents = AgentTasks(config, args.config.parent)
    if not maintenance:
        validate_assignments(root, live=True, valid_role=conversations.roles.__contains__,
                             legacy='team' not in config.read())
    agents.secretary = secretary
    token = secrets.token_urlsafe(32)
    messenger = DingTalkMessages(config, args.config.parent)
    server.RequestHandlerClass = workspace_handler(config, runtime, secretary, agents, token, messenger,
                                                  maintenance=maintenance)
    secretary.agent_bridge = {'url': f'http://127.0.0.1:{server.server_port}/api/agent-tools/call', 'token': token}
    agents.bridge_url = secretary.agent_bridge['url']
    conversations.bind(agents, messenger)
    sender = notification_sender(sys.platform)
    if sender:
        config.mailbox.notifications = DesktopNotifications(config.mailbox, server.server_port, sender)
    stopping = threading.Event()
    gate = threading.Event()
    finished = threading.Event()

    def receive():
        gate.wait()
        runtime.run(stopping)
        finished.set()

    worker = threading.Thread(target=receive, daemon=True)
    paused = maintenance and maintenance.paused
    if not paused:
        if maintenance:
            for session in conversations.all_sessions():
                session.startup_gate = gate
        secretary.start()
        conversations.start()
        worker.start()
    if maintenance:
        maintenance.ready(server, config, conversations, agents)
        if paused:
            try:
                server.serve_forever(poll_interval=0.2)
            finally:
                config.voice.close()
                config.setup.connections.close()
                conversations.close()
                secretary.close()
                if config.mailbox.notifications:
                    config.mailbox.notifications.close()
            return
    gate.set()
    agents.start()
    print(f'配置页面：http://127.0.0.1:{server.server_port}/；Ctrl+C 停止。', flush=True)
    try:
        if args.open:
            import webbrowser
            webbrowser.open(f'http://127.0.0.1:{server.server_port}/')
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        config.voice.close()
        config.setup.connections.close()
        # 安装版须等实时通道排空并落盘，才能通知启动器重新检查工作台。
        worker.join(timeout=None if maintenance else 40)
        agents.close()
        conversations.close()
        secretary.close()
        if config.mailbox.notifications:
            config.mailbox.notifications.close()
        if maintenance and (not finished.is_set() or getattr(config.journal, 'drain_failed', False)):
            raise RuntimeError('实时接收未能正常落盘或退出，已停止版本切换。请核对原工作台及磁盘状态。')


if __name__ == '__main__':
    main()
