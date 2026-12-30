"""只监听回环的独立设备入口。远程浏览器由用户已有的私网 HTTPS 入口转入。"""
import base64
import io
import json
from pathlib import Path
import re
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore, Thread
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
PAGES = {'/': ('companion/index.html', 'text/html'),
         '/index.html': ('companion/index.html', 'text/html'),
         '/app.js': ('companion/app.js', 'text/javascript'),
         '/style.css': ('companion/style.css', 'text/css'),
         '/speech.js': ('static/speech.js', 'text/javascript'),
         '/dictation.css': ('static/dictation.css', 'text/css')}
BRIDGE = 'qwen'


def trusted_origin(origin, port):
    if origin in (BRIDGE, f'http://127.0.0.1:{port}'):
        return origin
    if not isinstance(origin, str) or not re.fullmatch(r'https://[a-z0-9.-]{1,253}(:[0-9]{1,5})?', origin):
        raise ValueError('请输入本机专用入口对应的私网 HTTPS 地址，不含路径或参数')
    url = urlsplit(origin)
    if url.port in (0, 443) or any(not label or len(label) > 63 for label in url.hostname.split('.')):
        raise ValueError('请核对私网 HTTPS 主机名，默认端口无需填写')
    return origin


def qr(url):
    # 链接含单次凭据，绝不调用远程绘码服务。
    try:
        import segno
    except ImportError:
        return ''
    buf = io.BytesIO()
    segno.make_qr(url, error='m').save(buf, kind='png', scale=6)
    return 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')


class DeviceServer(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = not hasattr(socket, 'SO_EXCLUSIVEADDRUSE')

    def __init__(self, portal, *, bridge=False):
        self.portal = portal
        self.bridge = bridge
        self.slots = BoundedSemaphore(12)
        super().__init__(('127.0.0.1', portal.bridge_port if bridge else portal.port), DeviceHandler)
        self.worker = Thread(target=self.serve_forever, args=(0.2,), name='voice-listener', daemon=True)
        self.worker.start()

    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            request.settimeout(10)
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def close(self):
        self.shutdown()
        self.server_close()
        self.worker.join()


class DeviceHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, value, code=200, mime='application/json'):
        raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Permissions-Policy', 'camera=(), microphone=(self)')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        try:
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            self.close_connection = True

    def allowed_host(self, origin=''):
        address = self.headers.get('Host', '')
        return (len(self.headers.get_all('Host', [])) == 1 and
                (address == '127.0.0.1:' + str(self.server.server_port)
                 or (not origin or origin == 'https://' + address)
                 and self.server.portal.accepts('https://' + address)))

    def do_GET(self):
        item = PAGES.get(self.path)
        if self.server.bridge or not item or not self.allowed_host():
            return self.reply({'error': '无此页面'}, 404)
        self.reply((ROOT / item[0]).read_bytes(), mime=item[1])

    def do_POST(self):
        portal = self.server.portal
        try:
            origin = self.headers.get('Origin')
            if self.server.bridge:
                if (self.path != '/api/bridge' or origin is not None
                        or self.headers.get('Host') != '127.0.0.1:' + str(self.server.server_port)
                        or self.headers.get('X-Voice-Bridge') != '1'):
                    raise PermissionError
                origin = BRIDGE
            elif (self.path != '/api/mobile' or self.headers.get('X-Voice-Client') != '1'
                  or len(self.headers.get_all('Origin', [])) != 1 or origin == BRIDGE
                  or self.headers.get('Sec-Fetch-Site', 'same-origin') != 'same-origin'):
                raise PermissionError
            if (not self.allowed_host(origin) or self.headers.get_content_type() != 'application/json'
                    or self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1
                    or len(self.headers.get_all('Authorization', [])) > 1):
                raise PermissionError
            size = int(self.headers.get('Content-Length'))
            if not 0 < size <= 1024 * 1024:
                return self.reply({'error': '消息过长，请缩短后再试'}, 413)
            payload = self.rfile.read(size)
            if len(payload) != size:
                raise ValueError
            data = json.loads(payload)
            if not isinstance(data, dict) or not isinstance(data.get('action'), str):
                raise ValueError
            auth = self.headers.get('Authorization', '')
            if data['action'] == 'pair':
                if auth:
                    raise PermissionError
                token = ''
            else:
                if not re.fullmatch(r'Bearer [\w-]{43}', auth, flags=re.ASCII):
                    raise PermissionError
                token = auth[7:]
            result = portal.mobile(origin, token, data)
        except PermissionError:
            return self.reply({'error': '设备未获授权或配对已失效，请回电脑核对'}, 403)
        except (json.JSONDecodeError, UnicodeError, TypeError, KeyError, RecursionError):
            return self.reply({'error': '请求格式不正确'}, 400)
        except ValueError as exc:
            # 只把产品定义的错误给用户，底层解析错误可能包含原始提交内容。
            from web.phone import DeviceError
            msg = str(exc) if isinstance(exc, DeviceError) else '请求已失效，请回电脑核对'
            return self.reply({'error': msg}, 409)
        except Exception:
            return self.reply({'error': '暂时无法核实结果，请按原请求查询'}, 503)
        self.reply(result)
