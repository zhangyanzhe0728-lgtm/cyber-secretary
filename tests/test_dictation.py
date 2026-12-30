"""临时语音凭据、合成 WAV 与模拟传输。测试不会访问麦克风或连接云端。"""
import base64
import io
import json
import os
from threading import BoundedSemaphore
import unittest
from unittest.mock import patch
import wave

import httpx
from web import transcribe


def sample(length=8000, channels=1, rate=16000):
    audio = io.BytesIO()
    with wave.open(audio, 'wb') as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b'\x00\x00' * length * channels)
    return base64.b64encode(audio.getvalue()).decode('ascii')


class DictationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(transcribe, '_connection', None))
        self.enterContext(patch.dict(os.environ, CYBER_SECRETARY_ASR_KEY='offline-only',
                                    CYBER_SECRETARY_ASR_WORKSPACE='fixture'))
        self.client = httpx.Client
        self.requests = []
        self.reply = httpx.Response(200, json={'choices': [{'finish_reason': 'stop',
                                                            'message': {'content': ' 中文结果。 '}}]})

        def respond(request):
            self.requests.append(request)
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

        def local(**options):
            self.assertFalse(options['trust_env'])
            self.assertFalse(options['follow_redirects'])
            return self.client(transport=httpx.MockTransport(respond), **options)

        self.enterContext(patch('httpx.Client', side_effect=local))
        self.payload = dict(action='transcribe', consent=True, wav=sample())

    def test_dedicated_settings_never_follow_agent_credentials(self):
        self.assertEqual(transcribe.handle(dict(action='status')), {'available': False})
        os.environ['DASHSCOPE_API_KEY'] = 'other-connection'
        os.environ['CYBER_SECRETARY_ASR_KEY'] = ''
        transcribe.load_environment()
        self.assertNotIn('CYBER_SECRETARY_ASR_KEY', os.environ)
        self.assertNotIn('CYBER_SECRETARY_ASR_WORKSPACE', os.environ)
        self.assertEqual(transcribe.handle(dict(action='status')), {'available': False})
        with self.assertRaises(ValueError):
            transcribe.handle(self.payload)
        for workspace in ('', 'a.b', '../host', 'https://example.invalid', 'a?', 'x@other'):
            os.environ.update(CYBER_SECRETARY_ASR_WORKSPACE=workspace, CYBER_SECRETARY_ASR_KEY='offline-only')
            transcribe.load_environment()
            self.assertEqual(transcribe.handle(dict(action='status')), {'available': False})
        self.assertEqual(self.requests, [])

    def test_consent_and_recording_validation_precede_upload(self):
        transcribe.load_environment()
        for data in (dict(self.payload, consent=1), dict(self.payload, consent=False),
                     dict(self.payload, sender='other'), dict(action='transcribe', wav=sample()),
                     dict(self.payload, url='https://example.invalid'), dict(action='status', text='unrelated')):
            with self.assertRaises(ValueError):
                transcribe.handle(data)
        for audio in ('', None, 13, 'https://example.invalid', '测试', sample(length=0),
                      sample(channels=2), sample(rate=44100), sample(length=320001),
                      sample()[:-8], sample()+'bytes', base64.b64encode(b'not-audio'*300).decode()):
            with self.assertRaises(ValueError):
                transcribe.handle(dict(self.payload, wav=audio))
        self.assertEqual(self.requests, [])

    def test_only_audio_and_dedicated_token_to_one_fixed_service(self):
        transcribe.load_environment()
        self.assertNotIn('CYBER_SECRETARY_ASR_KEY', os.environ)
        self.assertNotIn('CYBER_SECRETARY_ASR_WORKSPACE', os.environ)
        self.assertEqual(transcribe.handle(dict(action='status')), {'available': True})
        self.assertEqual(self.requests, [])
        audio = sample(length=320000)
        result = transcribe.handle(dict(self.payload, wav=audio))
        self.assertEqual(result, {'text': '中文结果。'})
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(str(request.url),
                         'https://fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions')
        self.assertEqual(request.headers['Authorization'], 'Bearer offline-only')
        self.assertEqual(json.loads(request.content), {
            'model': 'qwen3-asr-flash', 'stream': False, 'messages': [{'role': 'user',
                'content': [{'type': 'input_audio', 'input_audio': {'data': 'data:audio/wav;base64,' + audio}}]}]})

    def test_no_replay_or_provider_details_on_uncertain_delivery(self):
        transcribe.load_environment()
        for reply in (httpx.Response(307, headers={'Location': 'https://example.invalid/'}),
                      httpx.Response(401, text='private info'), httpx.Response(200, content=b'0'*70000),
                      httpx.Response(200, json={'choices': []}), httpx.ReadTimeout('offline-only'),
                      httpx.StreamError('offline-only'),
                      httpx.Response(200, json={'choices': [{'finish_reason': 'length',
                                                            'message': {'content': 'private info'}}]})):
            self.requests.clear()
            self.reply = reply
            with self.assertRaisesRegex(ValueError, '录音未重发') as exc:
                transcribe.handle(self.payload)
            self.assertNotIn('offline-only', str(exc.exception))
            self.assertNotIn('private info', str(exc.exception))
            self.assertEqual(len(self.requests), 1)
        self.requests.clear()
        with patch.object(transcribe, '_SLOTS', BoundedSemaphore(0)):
            with self.assertRaisesRegex(ValueError, '稍后'):
                transcribe.handle(self.payload)
        self.assertEqual(self.requests, [])
