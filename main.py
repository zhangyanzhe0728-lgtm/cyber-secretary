"""启动本机工作台，装配来源、会话、工具和后台服务。"""
import argparse
from pathlib import Path
import secrets
import sqlite3
import sys
import threading

from configuration import ConfigStore
from events.runtime import EventRuntime
from inbox.notifications import DesktopNotifications, notification_sender
from integrations.dingtalk_messages import DingTalkMessages
from integrations.dingtalk_reactions import ReplyReferences
from integrations.dingtalk_streams import DingTalkStreams
from sessions.agents import AgentTasks
from sessions.codex import CodexSession
from web.server import make_server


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
    config = ConfigStore(args.config)
    secretary = CodexSession(config, args.config.parent)
    runtime = EventRuntime(config, secretary.enqueue, streams=[DingTalkStreams(ReplyReferences(config, secretary))],
                           services=[config.mailbox.maintain])
    agents = AgentTasks(config, args.config.parent)
    agents.secretary = secretary
    # 先绑定端口，防止重复启动页面时额外创建接收循环。
    token = secrets.token_urlsafe(32)
    messenger = DingTalkMessages(config, args.config.parent)
    server = make_server(config, runtime, args.port, secretary, agents, token, messenger)
    secretary.agent_bridge = {'url': f'http://127.0.0.1:{server.server_port}/api/agent-tools/call', 'token': token}
    agents.bridge_url = secretary.agent_bridge['url']
    sender = notification_sender(sys.platform)
    if sender:
        config.mailbox.notifications = DesktopNotifications(config.mailbox, server.server_port, sender)
    stopping = threading.Event()
    worker = threading.Thread(target=runtime.run, args=(stopping,), daemon=True)
    worker.start()
    secretary.start()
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
        server.server_close()
        config.setup.connections.close()
        worker.join(timeout=40)
        agents.close()
        secretary.close()
        if config.mailbox.notifications:
            config.mailbox.notifications.close()


if __name__ == '__main__':
    main()
